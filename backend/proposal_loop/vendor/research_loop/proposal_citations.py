"""Canonical Literature Identity, Multi-Signal Deduplication, and Sequential Citation Canonicalizer.

Solves two fatal failure modes in iterative proposal refinement:
  1. Duplicate citations of the same paper under different names/venues/IDs
     (e.g., "[5] Angelopoulos et al., Conformal Risk Control, ICLR 2024" vs.
     "[S2] Conformal Risk Control, 2022" — both arXiv:2208.02814).
     Identity is resolved using authoritative identifiers & content hashes first
     (version-stripped arXiv ID, normalized DOI, OpenAlex/OpenReview/ACL ID,
     local file/excerpt SHA-256 hash), supplemented by cross-linking against
     retrieved sources and optional cached arXiv/Crossref lookup.
  2. Disordered, gapped, or mixed citation numbering (e.g., [1, 2, 4, 12, 23, 6, 5, S2]
     with missing [10], [11], [14] and crammed multi-ref lines).
     Deterministically merges duplicate entries, eliminates leftover [S*] tags,
     expands/remaps ranges, collapses duplicate citations inside brackets ([5, S2] -> [4]),
     and renumbers strictly in order of first appearance [1], [2], ..., [N]
     while preserving mathematical intervals such as [0, 1].
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Matches modern arXiv IDs (e.g., 2208.02814, 2208.02814v4) and legacy IDs (e.g., astro-ph/0611030v1)
ARXIV_URL_RE = re.compile(
    r"arxiv\.org/(?:abs|pdf|html)/([a-z-]+(?:\.[a-z-]+)?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?",
    re.I,
)
ARXIV_TEXT_RE = re.compile(
    r"\barxiv\s*[:\s#-]*(?:abs/)?([a-z-]+(?:\.[a-z-]+)?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?\b",
    re.I,
)
DOI_URL_RE = re.compile(r"(?:https?://)?(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s,;)\]>\"']+)", re.I)
DOI_TEXT_RE = re.compile(r"\bdoi\s*[:\s]+(10\.\d{4,9}/[^\s,;)\]>\"']+)", re.I)
OPENALEX_RE = re.compile(r"openalex\.org/(W\d+)", re.I)
OPENREVIEW_RE = re.compile(r"openreview\.net/(?:forum|pdf)\?id=([A-Za-z0-9_-]+)", re.I)
YEAR_RE = re.compile(r"\b(19[7-9]\d|20[0-3]\d)\b")
URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)

REF_HEADING_RE = re.compile(
    r"^(#{1,3}\s*(?:References|Bibliography|参考文献)\b[^\n]*)$",
    re.M | re.I,
)
REF_KEY_TOKEN_RE = re.compile(r"\[(S?\d+)\]")
# Matches bracketed citation groups like [1], [1, 2], [5, S2], [28-31], [28–31], [S7, 32]
CITE_BRACKET_RE = re.compile(
    r"\[(\s*(?:S?\d+(?:\s*[-–—]\s*\d+)?)(?:\s*,\s*(?:S?\d+(?:\s*[-–—]\s*\d+)?))*\s*)\]"
)

STOP_TITLE_WORDS = {
    "a", "an", "the", "of", "for", "in", "on", "to", "with", "via", "and", "or",
    "by", "from", "using", "under", "toward", "towards", "at", "as", "into",
}


def normalize_arxiv_id(raw: str | None) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    m = ARXIV_URL_RE.search(text) or ARXIV_TEXT_RE.search(text)
    if not m:
        # Bare arXiv ID check
        m2 = re.fullmatch(r"([a-z-]+(?:\.[a-z-]+)?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?", text, re.I)
        if not m2:
            return None
        return m2.group(1).lower()
    return m.group(1).lower()


def normalize_doi(raw: str | None) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    m = DOI_URL_RE.search(text) or DOI_TEXT_RE.search(text)
    if not m:
        m2 = re.fullmatch(r"(10\.\d{4,9}/[^\s,;)\]>\"']+)", text, re.I)
        if not m2:
            return None
        doi = m2.group(1)
    else:
        doi = m.group(1)
    doi = doi.rstrip(".,;:)]}>")
    return doi.lower() if doi else None


def normalize_url(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip().rstrip(".,;:)]}>")
    if not s:
        return None
    parsed = urlsplit(s)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    path = re.sub(r"/+$", "", parsed.path or "")
    # Canonicalize arXiv URLs by stripping vN and .pdf
    ax = normalize_arxiv_id(s)
    if ax:
        return f"https://arxiv.org/abs/{ax}"
    doi = normalize_doi(s)
    if doi:
        return f"https://doi.org/{doi}"
    q = f"?{parsed.query}" if parsed.query else ""
    return f"https://{host}{path}{q}"


def normalize_title(raw: str | None) -> str:
    if not raw:
        return ""
    # Strip markdown/quotes and fold whitespace & punctuation
    s = re.sub(r"[*_`\"'“”‘’]+", " ", str(raw))
    words = re.findall(r"[a-z0-9]+", s.casefold())
    return " ".join(words)


def title_sig_tokens(raw: str | None) -> set[str]:
    norm = normalize_title(raw)
    if not norm:
        return set()
    toks = [w for w in norm.split() if len(w) > 1 and w not in STOP_TITLE_WORDS]
    return set(toks) if len(toks) >= 2 else set(norm.split())


def content_hash(text: str | None, *, file_path: Path | None = None) -> str | None:
    """Compute canonical SHA-256 over a real local file (if supplied) or normalized abstract/body excerpt."""
    if file_path and file_path.is_file():
        try:
            return "file_sha256:" + hashlib.sha256(file_path.read_bytes()).hexdigest()[:32]
        except Exception:
            pass
    raw = (text or "").strip()
    if len(raw) < 120:
        return None
    norm = " ".join(re.findall(r"[a-z0-9]+", raw.casefold()))
    if len(norm) < 100:
        return None
    return "excerpt_sha256:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def extract_source_identity(source: dict[str, Any]) -> dict[str, Any]:
    """Extract all authoritative identifiers (arXiv ID, DOI, OpenAlex/OpenReview ID, URL, content hash) for a source."""
    title = str(source.get("title") or "").strip()
    url = str(source.get("url") or "").strip()
    excerpt = str(source.get("excerpt") or "").strip()
    raw_blob = " ".join(x for x in (url, str(source.get("doi") or ""), str(source.get("arxiv_id") or ""), title, excerpt[:400]) if x)

    arxiv_id = normalize_arxiv_id(source.get("arxiv_id")) or normalize_arxiv_id(url) or normalize_arxiv_id(raw_blob)
    doi = normalize_doi(source.get("doi")) or normalize_doi(url) or normalize_doi(raw_blob)
    norm_url = normalize_url(url)

    openalex_id = None
    m_oa = OPENALEX_RE.search(url)
    if m_oa:
        openalex_id = m_oa.group(1).upper()

    openreview_id = None
    m_or = OPENREVIEW_RE.search(url)
    if m_or:
        openreview_id = m_or.group(1)

    local_path = Path(source["local_path"]) if source.get("local_path") else None
    chash = content_hash(excerpt, file_path=local_path)

    keys: list[str] = []
    if arxiv_id:
        keys.append(f"arxiv:{arxiv_id}")
    if doi:
        keys.append(f"doi:{doi}")
    if openreview_id:
        keys.append(f"openreview:{openreview_id}")
    if openalex_id:
        keys.append(f"openalex:{openalex_id}")
    if chash:
        keys.append(chash)
    if norm_url:
        keys.append(f"url:{norm_url}")

    norm_t = normalize_title(title)
    if norm_t:
        keys.append(f"title:{norm_t}")

    canonical_id = keys[0] if keys else f"hash:{hashlib.sha256(raw_blob.encode('utf-8')).hexdigest()[:16]}"
    return {
        "canonical_id": canonical_id,
        "arxiv_id": arxiv_id,
        "doi": doi,
        "openalex_id": openalex_id,
        "openreview_id": openreview_id,
        "canonical_url": norm_url,
        "content_sha256": chash,
        "norm_title": norm_t,
        "title_tokens": title_sig_tokens(title),
        "identity_keys": keys,
    }


def _ids_conflict(info_a: dict[str, Any], info_b: dict[str, Any]) -> bool:
    """Hard disjointness invariant: never merge two entries that carry conflicting authoritative identifiers."""
    if info_a.get("arxiv_id") and info_b.get("arxiv_id") and info_a["arxiv_id"] != info_b["arxiv_id"]:
        return True
    if info_a.get("doi") and info_b.get("doi") and info_a["doi"] != info_b["doi"]:
        return True
    if info_a.get("openreview_id") and info_b.get("openreview_id") and info_a["openreview_id"] != info_b["openreview_id"]:
        return True
    if info_a.get("openalex_id") and info_b.get("openalex_id") and info_a["openalex_id"] != info_b["openalex_id"]:
        return True
    return False


def _titles_match(norm_a: str, toks_a: set[str], norm_b: str, toks_b: set[str], year_a: int | None = None, year_b: int | None = None) -> bool:
    if not norm_a or not norm_b:
        return False
    # Only allow match when years are absent or within 3 years (arXiv preprint -> published venue gap)
    if year_a and year_b and abs(int(year_a) - int(year_b)) > 3:
        return False
    if norm_a == norm_b:
        return True
    if len(toks_a) >= 4 and len(toks_b) >= 4 and abs(len(toks_a) - len(toks_b)) <= 2:
        inter = len(toks_a & toks_b)
        union = len(toks_a | toks_b)
        if union > 0 and (inter / union) >= 0.88:
            return True
    return False


def _merge_source_records(base: dict[str, Any], incoming: dict[str, Any], base_id_info: dict[str, Any], inc_id_info: dict[str, Any]) -> dict[str, Any]:
    merged = {**base}
    merged["query_ids"] = list(dict.fromkeys([*(base.get("query_ids") or []), *(incoming.get("query_ids") or [])]))
    if len(str(incoming.get("excerpt") or "")) > len(str(base.get("excerpt") or "")):
        merged["excerpt"] = incoming.get("excerpt")
    if len(str(incoming.get("title") or "")) > len(str(base.get("title") or "")) and not base.get("title"):
        merged["title"] = incoming.get("title")
    # Prefer arXiv / DOI canonical URL over generic OpenAlex landing page
    arxiv_id = base_id_info["arxiv_id"] or inc_id_info["arxiv_id"]
    doi = base_id_info["doi"] or inc_id_info["doi"]
    if arxiv_id:
        merged["arxiv_id"] = arxiv_id
        merged["url"] = f"https://arxiv.org/abs/{arxiv_id}"
    elif doi:
        merged["doi"] = doi
        if not merged.get("url") or "openalex.org" in str(merged.get("url")):
            merged["url"] = f"https://doi.org/{doi}"
    if doi:
        merged["doi"] = doi
    if base_id_info["content_sha256"] or inc_id_info["content_sha256"]:
        merged["content_sha256"] = base_id_info["content_sha256"] or inc_id_info["content_sha256"]
    # Keep earliest/most-specific canonical_id
    merged["canonical_id"] = (
        f"arxiv:{arxiv_id}" if arxiv_id
        else (f"doi:{doi}" if doi else (base_id_info["canonical_id"] or inc_id_info["canonical_id"]))
    )
    aliases = list(dict.fromkeys([
        *(base.get("aliases") or []),
        *(incoming.get("aliases") or []),
        *[x for x in (base.get("url"), incoming.get("url"), base.get("title"), incoming.get("title")) if x],
    ]))
    merged["aliases"] = aliases[:8]
    return merged


def deduplicate_sources(
    sources: list[dict[str, Any]],
    *,
    existing_registry: list[dict[str, Any]] | None = None,
    preserve_existing_ids: bool = True,
) -> list[dict[str, Any]]:
    """Deduplicate retrieved literature using arXiv ID, DOI, URL, content SHA-256, and normalized title.

    When `existing_registry` is provided with `preserve_existing_ids=True`, existing S-IDs
    (S1, S2, ...) stay permanently bound to their canonical paper across rounds so IDs
    never shift or collide with a different paper in later rounds.
    """
    merged: list[dict[str, Any]] = []
    identities: list[dict[str, Any]] = []
    key_index: dict[str, int] = {}
    used_ids: set[str] = set()

    def register_item(item: dict[str, Any], *, keep_id: bool) -> None:
        id_info = extract_source_identity(item)
        match_idx: int | None = None
        # 1. Authoritative key match (arXiv, DOI, OpenReview, OpenAlex, content hash, canonical URL, exact title)
        for k in id_info["identity_keys"]:
            if k in key_index:
                cand_idx = key_index[k]
                if not _ids_conflict(id_info, identities[cand_idx]):
                    match_idx = cand_idx
                    break
        # 2. Strict title match when authoritative IDs do not conflict and years are compatible
        if match_idx is None:
            for idx, existing_id in enumerate(identities):
                if _ids_conflict(id_info, existing_id):
                    continue
                if _titles_match(
                    id_info["norm_title"],
                    id_info["title_tokens"],
                    existing_id["norm_title"],
                    existing_id["title_tokens"],
                    item.get("year"),
                    merged[idx].get("year"),
                ):
                    match_idx = idx
                    break

        if match_idx is not None:
            merged[match_idx] = _merge_source_records(merged[match_idx], item, identities[match_idx], id_info)
            updated_id = extract_source_identity(merged[match_idx])
            identities[match_idx] = updated_id
            for k in (*id_info["identity_keys"], *updated_id["identity_keys"]):
                key_index[k] = match_idx
            return

        rec = {
            **item,
            "canonical_id": id_info["canonical_id"],
            "arxiv_id": id_info["arxiv_id"],
            "doi": id_info["doi"],
            "content_sha256": id_info["content_sha256"],
        }
        if id_info["arxiv_id"]:
            rec["url"] = f"https://arxiv.org/abs/{id_info['arxiv_id']}"
        if keep_id and item.get("id") and item["id"] not in used_ids:
            rec["id"] = str(item["id"])
        else:
            n = 1
            while f"S{n}" in used_ids:
                n += 1
            rec["id"] = f"S{n}"
        used_ids.add(rec["id"])
        new_idx = len(merged)
        merged.append(rec)
        identities.append(id_info)
        for k in id_info["identity_keys"]:
            key_index[k] = new_idx

    for reg_item in (existing_registry or []):
        if isinstance(reg_item, dict) and (reg_item.get("title") or reg_item.get("url")):
            register_item(reg_item, keep_id=preserve_existing_ids)

    for src in (sources or []):
        if isinstance(src, dict) and (src.get("title") or src.get("url")):
            register_item(src, keep_id=False)

    return merged


def _split_crammed_ref_lines(refs_body: str) -> list[str]:
    """Split lines containing multiple inline references like '[28] Foo. [29] Bar.' into one entry per line."""
    raw_lines: list[str] = []
    for line in refs_body.splitlines():
        s = line.strip()
        if not s:
            continue
        # Split before any [key] that follows whitespace/punctuation inside the same line
        parts = re.split(r"(?<=\s)(?=\[(?:S?\d+)\]\s)", s)
        for p in parts:
            p_clean = p.strip()
            if p_clean:
                raw_lines.append(p_clean)
    return raw_lines


def _extract_ref_title_guess(ref_text: str) -> str:
    """Extract the most likely paper title segment from a free-form reference string."""
    # Strip leading [key]
    body = re.sub(r"^\s*\[(?:S?\d+)\]\s*", "", ref_text).strip()
    # 1. Quoted title ("Conformal risk control,")
    m_q = re.search(r"[\"“]([^\"”]{8,240})[\"”]", body)
    if m_q:
        return m_q.group(1).strip(" .,;:")
    # 2. Strip URLs, arXiv tags, DOIs, and trailing years/venues
    cleaned = URL_RE.sub(" ", body)
    cleaned = re.sub(r"\barxiv\s*[:\s#-]*[^\s,;]+", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\bdoi\s*[:\s]+[^\s,;]+", " ", cleaned, flags=re.I)
    segments = [seg.strip(" .,;:") for seg in re.split(r",\s*|\.\s+", cleaned) if seg.strip(" .,;:")]
    # Skip leading author segments like "Angelopoulos et al." or "A. N. Angelopoulos" or "Ou et al."
    candidates: list[str] = []
    for seg in segments:
        if re.search(r"\bet\s+al\b", seg, re.I):
            continue
        if re.fullmatch(r"(?:[A-Z]\.\s*)+[A-Z][a-z-]+", seg):
            continue
        if re.fullmatch(r"(?:in\s+Proc\.\s*)?(?:ICLR|ICML|NeurIPS|AAAI|USENIX\s+Security|CCS|IEEE\s+S&P|TDSC|KDD|JASA|PNAS|CVPR|ECCV|ACL|EMNLP|TPAMI)?\s*(?:19|20)\d{2}", seg, re.I):
            continue
        if len(seg) >= 6:
            candidates.append(seg)
    if candidates:
        # Prefer longest informative title-like segment
        return max(candidates, key=lambda s: len(s.split()))
    return body


def _online_resolve_arxiv_or_doi(title_guess: str, cache: dict[str, Any], *, timeout: float = 2.5) -> dict[str, str | None]:
    """Optional fast, cached lookup against arXiv API to canonicalize a title-only venue ref to its arXiv ID."""
    norm = normalize_title(title_guess)
    if len(norm.split()) < 3:
        return {"arxiv_id": None, "doi": None}
    if norm in cache:
        return cache[norm]
    res: dict[str, str | None] = {"arxiv_id": None, "doi": None}
    try:
        q = urllib.parse.quote(f'ti:"{title_guess[:120]}"')
        url = f"https://export.arxiv.org/api/query?search_query={q}&max_results=3"
        req = urllib.request.Request(url, headers={"User-Agent": "proposal-citation-canonicalizer/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml = resp.read().decode("utf-8", errors="replace")
        entries = re.findall(r"<entry>(.*?)</entry>", xml, re.S)
        target_toks = title_sig_tokens(title_guess)
        for ent in entries:
            m_id = re.search(r"<id>(.*?)</id>", ent, re.S)
            m_ti = re.search(r"<title>(.*?)</title>", ent, re.S)
            if not (m_id and m_ti):
                continue
            cand_title = " ".join(m_ti.group(1).split())
            if _titles_match(norm, target_toks, normalize_title(cand_title), title_sig_tokens(cand_title)):
                ax = normalize_arxiv_id(m_id.group(1))
                if ax:
                    res["arxiv_id"] = ax
                    break
    except Exception:
        pass
    cache[norm] = res
    return res


def _match_entry_to_source(
    ref_body: str,
    title_guess: str,
    arxiv_id: str | None,
    doi: str | None,
    norm_url: str | None,
    year: int | None,
    sources: list[dict[str, Any]],
    source_ids: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    ent_probe = {"arxiv_id": arxiv_id, "doi": doi}
    # 1. Exact authoritative identifier match
    for src, sid in zip(sources, source_ids):
        if _ids_conflict(ent_probe, sid):
            continue
        if arxiv_id and sid["arxiv_id"] == arxiv_id:
            return src, sid
        if doi and sid["doi"] == doi:
            return src, sid
        if norm_url and sid["canonical_url"] == norm_url:
            return src, sid
    # 2. Strict extracted-title match (never match conflicting arXiv/DOI or loose substring containment)
    norm_guess = normalize_title(title_guess)
    toks_guess = title_sig_tokens(title_guess)
    for src, sid in zip(sources, source_ids):
        if _ids_conflict(ent_probe, sid):
            continue
        st = sid["norm_title"]
        if not st:
            continue
        if _titles_match(norm_guess, toks_guess, st, sid["title_tokens"], year, src.get("year")):
            return src, sid
    return None, None


def _parse_cite_tokens(inner: str, known_keys: set[str]) -> list[str] | None:
    """Parse bracket interior like '1, 2', '5, S2', '28–31' ONLY if every token is a known citation key or S-ID.
    Returns None for non-citation brackets like math intervals '[0, 1]' or '[0, T]'."""
    parts = [p.strip() for p in inner.split(",") if p.strip()]
    if not parts:
        return None
    expanded: list[str] = []
    for part in parts:
        m_range = re.fullmatch(r"(\d+)\s*[-–—]\s*(\d+)", part)
        if m_range:
            lo, hi = int(m_range.group(1)), int(m_range.group(2))
            if lo < 1 or hi < lo or (hi - lo) > 25:
                return None
            rng_keys = [str(n) for n in range(lo, hi + 1)]
            # Require at least one endpoint to exist in known_keys so math intervals like [1-2] aren't mangled
            if not any(k in known_keys for k in rng_keys):
                return None
            expanded.extend(rng_keys)
            continue
        if re.fullmatch(r"S\d+", part):
            expanded.append(part)
            continue
        if re.fullmatch(r"\d+", part):
            if int(part) < 1:
                return None
            if part not in known_keys:
                return None
            expanded.append(part)
            continue
        return None
    return expanded if expanded else None


def _format_cite_numbers(nums: list[int]) -> str:
    """Format deduplicated sorted citation numbers cleanly, compressing runs of >=3 into ranges like '4–6'."""
    uniq = sorted(set(nums))
    if not uniq:
        return ""
    out: list[str] = []
    i = 0
    while i < len(uniq):
        j = i
        while j + 1 < len(uniq) and uniq[j + 1] == uniq[j] + 1:
            j += 1
        if j - i >= 2:
            out.append(f"{uniq[i]}–{uniq[j]}")
        elif j - i == 1:
            out.append(f"{uniq[i]}, {uniq[j]}")
        else:
            out.append(str(uniq[i]))
        i = j + 1
    return "[" + ", ".join(out) + "]"


_AUTO_LINK_MD_RE = re.compile(
    r"\s*\[(?:arXiv:[^\]]+|doi:[^\]]+|Link\s*↗?|GitHub\s*↗?|Scholar\s*↗?)\]\((https?://[^)\s]+)\)",
    re.I,
)
_SCHOLAR_URL_RE = re.compile(r"^https?://scholar\.google\.com/scholar\?", re.I)


def _strip_auto_ref_links(body: str) -> str:
    """Remove previously formatted auto-links so canonical formatting & identity extraction stay idempotent."""
    def _repl(m: re.Match[str]) -> str:
        full = m.group(0)
        url = m.group(1)
        if _SCHOLAR_URL_RE.match(url):
            return ""
        # Restore bare arXiv/DOI/URL tokens cleanly so identity detection still sees them
        m_lbl = re.search(r"\[(arXiv:[^\]]+|doi:[^\]]+)\]", full, re.I)
        if m_lbl:
            return " " + m_lbl.group(1)
        return " " + url
    cleaned = _AUTO_LINK_MD_RE.sub(_repl, body)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _extract_non_scholar_url(text: str) -> str | None:
    for m in URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(".,;:")
        if not _SCHOLAR_URL_RE.match(u):
            return u
    return None


def _format_canonical_ref_line(new_num: int, record: dict[str, Any]) -> str:
    """Render a clean single-line reference entry with a verified clickable web hyperlink."""
    body = _strip_auto_ref_links(record["best_body"]).strip()
    arxiv_id = record.get("arxiv_id")
    doi = record.get("doi")
    raw_url = record.get("raw_url") or _extract_non_scholar_url(body)
    if not raw_url:
        cu = record.get("canonical_url")
        if cu and not cu.startswith("scholar.google.com/"):
            raw_url = cu if cu.startswith("http") else f"https://{cu}"

    # 1. Authoritative arXiv link
    if arxiv_id:
        arxiv_url = f"https://arxiv.org/abs/{arxiv_id}"
        arxiv_link = f"[arXiv:{arxiv_id}]({arxiv_url})"
        # Replace bare arXiv URL or bare arXiv text token in-place to avoid duplication
        body_no_url = re.sub(
            r"https?://arxiv\.org/(?:abs|pdf|html)/[^\s,;)\]>\"']+",
            "",
            body,
            flags=re.I,
        ).strip()
        if ARXIV_TEXT_RE.search(body_no_url):
            body = ARXIV_TEXT_RE.sub(arxiv_link, body_no_url, count=1)
        else:
            body = body_no_url.rstrip(".,; ") + f", {arxiv_link}."
        return f"[{new_num}] {re.sub(r'\s{2,}', ' ', body).strip()}"

    # 2. Authoritative DOI link
    if doi:
        doi_url = f"https://doi.org/{doi}"
        doi_link = f"[doi:{doi}]({doi_url})"
        body_no_url = DOI_URL_RE.sub("", body).strip()
        if DOI_TEXT_RE.search(body_no_url):
            body = DOI_TEXT_RE.sub(doi_link, body_no_url, count=1)
        else:
            body = body_no_url.rstrip(".,; ") + f", {doi_link}."
        return f"[{new_num}] {re.sub(r'\s{2,}', ' ', body).strip()}"

    # 3. Direct verified URL (e.g., GitHub repo, OpenReview, ACL, USENIX, IEEE, ACM)
    if raw_url:
        label = "GitHub ↗" if "github.com/" in raw_url.lower() else "Link ↗"
        md_link = f"[{label}]({raw_url})"
        if raw_url in body:
            body = body.replace(raw_url, md_link, 1)
        else:
            body = body.rstrip(".,; ") + f". {md_link}"
        return f"[{new_num}] {re.sub(r'\s{2,}', ' ', body).strip()}"

    # 4. Transparent Google Scholar lookup link (never fabricates arXiv/DOI)
    q_text = re.sub(r"\([^)]*to be completed[^)]*\)", "", body, flags=re.I)
    q_text = re.sub(r"\s+", " ", q_text).strip(" .,;:")[:140]
    scholar_url = "https://scholar.google.com/scholar?q=" + urllib.parse.quote_plus(q_text)
    body = body.rstrip(" ")
    if not body.endswith("."):
        body += "."
    return f"[{new_num}] {body} [Scholar ↗]({scholar_url})"


def canonicalize_proposal_citations(
    markdown: str,
    *,
    sources: list[dict[str, Any]] | None = None,
    cache_path: Path | None = None,
    allow_online_resolve: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Deterministically deduplicate references (by arXiv/DOI/URL/hash/title) and renumber [1..N] in first-appearance order.

    Returns `(canonical_markdown, report)`.
    """
    raw = markdown or ""
    dedup_sources = deduplicate_sources(sources or [])
    source_ids = [extract_source_identity(s) for s in dedup_sources]
    source_by_sid = {str(s["id"]): (s, sid) for s, sid in zip(dedup_sources, source_ids) if s.get("id")}

    m_ref = REF_HEADING_RE.search(raw)
    if not m_ref:
        # No # References section — check if body has leftover [S*] citations that need a References section
        s_tokens = list(dict.fromkeys(re.findall(r"\[(S\d+)\]", raw)))
        if not s_tokens:
            return raw, {
                "has_references": False,
                "merged_duplicates": [],
                "renumbered": False,
                "reference_count": 0,
                "issues": [],
            }
        body = raw.rstrip()
        ref_heading = "## References"
        ref_lines = []
        for st in s_tokens:
            if st in source_by_sid:
                src, sid = source_by_sid[st]
                yr = f", {src['year']}" if src.get("year") else ""
                ax = f", arXiv:{sid['arxiv_id']}" if sid["arxiv_id"] else (f", {sid['canonical_url']}" if sid["canonical_url"] else "")
                ref_lines.append(f"[{st}] {src.get('title', st)}{yr}{ax}.")
    else:
        body = raw[:m_ref.start()].rstrip()
        ref_heading = m_ref.group(1).strip()
        refs_after = raw[m_ref.end():]
        # Preserve any trailing section after References if another heading follows
        m_next = re.search(r"^#{1,3}\s+\S+", refs_after, re.M)
        if m_next:
            refs_chunk = refs_after[:m_next.start()]
            trailing_after = "\n\n" + refs_after[m_next.start():].lstrip()
        else:
            refs_chunk = refs_after
            trailing_after = ""
        ref_lines = _split_crammed_ref_lines(refs_chunk)
    if not m_ref:
        trailing_after = ""

    # Load optional online-resolution cache
    resolve_cache: dict[str, Any] = {}
    if cache_path and cache_path.is_file():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                resolve_cache = loaded
        except Exception:
            resolve_cache = {}
    cache_dirty = False

    # Parse every reference entry in # References
    entries: list[dict[str, Any]] = []
    seen_old_keys: set[str] = set()
    for line in ref_lines:
        m_k = re.match(r"^\s*\[(S?\d+)\]\s*(.+)$", line)
        if not m_k:
            continue
        old_key = m_k.group(1)
        ref_body = m_k.group(2).strip()
        seen_old_keys.add(old_key)

        clean_body = _strip_auto_ref_links(ref_body)
        arxiv_id = normalize_arxiv_id(clean_body)
        doi = normalize_doi(clean_body)
        raw_url = _extract_non_scholar_url(clean_body)
        norm_url = normalize_url(raw_url) if raw_url else None
        m_y = YEAR_RE.search(clean_body)
        year = int(m_y.group(1)) if m_y else None
        title_guess = _extract_ref_title_guess(clean_body)

        # Cross-link against retrieved sources (both by direct S-ID if matching and by ID/title!)
        matched_src, matched_sid = _match_entry_to_source(
            clean_body, title_guess, arxiv_id, doi, norm_url, year, dedup_sources, source_ids
        )
        if matched_src is None and old_key in source_by_sid:
            # Verify the S-ID actually matches this entry's title/ID (guard against stale reshuffled S-IDs!)
            cand_src, cand_sid = source_by_sid[old_key]
            if _titles_match(normalize_title(title_guess), title_sig_tokens(title_guess), cand_sid["norm_title"], cand_sid["title_tokens"], year, cand_src.get("year")):
                matched_src, matched_sid = cand_src, cand_sid

        if matched_sid:
            arxiv_id = arxiv_id or matched_sid["arxiv_id"]
            doi = doi or matched_sid["doi"]
            raw_url = raw_url or (str(matched_src.get("url") or "").strip() or None)
            norm_url = norm_url or matched_sid["canonical_url"]
            chash = matched_sid["content_sha256"]
        else:
            chash = None

        if allow_online_resolve and not arxiv_id and not doi and len(normalize_title(title_guess).split()) >= 3:
            before = len(resolve_cache)
            resolved = _online_resolve_arxiv_or_doi(title_guess, resolve_cache)
            if len(resolve_cache) != before:
                cache_dirty = True
            arxiv_id = arxiv_id or resolved.get("arxiv_id")
            doi = doi or resolved.get("doi")

        id_keys: list[str] = []
        if arxiv_id:
            id_keys.append(f"arxiv:{arxiv_id}")
        if doi:
            id_keys.append(f"doi:{doi}")
        if chash:
            id_keys.append(chash)
        if norm_url:
            id_keys.append(f"url:{norm_url}")
        norm_t = normalize_title(title_guess)
        if norm_t:
            id_keys.append(f"title:{norm_t}")

        entries.append({
            "old_key": old_key,
            "body": clean_body,
            "title_guess": title_guess,
            "norm_title": norm_t,
            "title_tokens": title_sig_tokens(title_guess),
            "year": year,
            "arxiv_id": arxiv_id,
            "doi": doi,
            "raw_url": raw_url,
            "canonical_url": norm_url,
            "content_sha256": chash,
            "id_keys": id_keys,
        })

    # Also add any [S*] cited in body that wasn't listed in # References yet
    for m in CITE_BRACKET_RE.finditer(body):
        for st in re.findall(r"S\d+", m.group(1)):
            if st not in seen_old_keys and st in source_by_sid:
                src, sid = source_by_sid[st]
                yr = f", {src['year']}" if src.get("year") else ""
                ref_body = f"{src.get('title', st)}{yr}."
                entries.append({
                    "old_key": st,
                    "body": ref_body,
                    "title_guess": str(src.get("title") or st),
                    "norm_title": sid["norm_title"],
                    "title_tokens": sid["title_tokens"],
                    "year": src.get("year"),
                    "arxiv_id": sid["arxiv_id"],
                    "doi": sid["doi"],
                    "canonical_url": sid["canonical_url"],
                    "content_sha256": sid["content_sha256"],
                    "id_keys": sid["identity_keys"],
                })
                seen_old_keys.add(st)

    if cache_dirty and cache_path:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(resolve_cache, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    if not entries:
        return raw, {
            "has_references": bool(m_ref),
            "merged_duplicates": [],
            "renumbered": False,
            "reference_count": 0,
            "issues": [],
        }

    # Merge duplicate reference entries by authoritative ID / hash / title
    groups: list[dict[str, Any]] = []
    group_key_map: dict[str, int] = {}
    old_key_to_group: dict[str, int] = {}
    merged_duplicates: list[dict[str, Any]] = []

    for ent in entries:
        g_idx: int | None = None
        match_reason = ""
        for k in ent["id_keys"]:
            if k in group_key_map:
                cand_g = group_key_map[k]
                if not _ids_conflict(ent, groups[cand_g]):
                    g_idx = cand_g
                    match_reason = k
                    break
        if g_idx is None:
            for idx, grp in enumerate(groups):
                if _ids_conflict(ent, grp):
                    continue
                if _titles_match(ent["norm_title"], ent["title_tokens"], grp["norm_title"], grp["title_tokens"], ent["year"], grp["year"]):
                    g_idx = idx
                    match_reason = f"title:{ent['norm_title']}"
                    break

        if g_idx is not None:
            grp = groups[g_idx]
            grp["old_keys"].append(ent["old_key"])
            old_key_to_group[ent["old_key"]] = g_idx
            # Prefer richer citation body (longer non-S entry with author/venue info)
            if len(ent["body"]) > len(grp["best_body"]) and not ent["old_key"].startswith("S"):
                grp["best_body"] = ent["body"]
            grp["arxiv_id"] = grp["arxiv_id"] or ent["arxiv_id"]
            grp["doi"] = grp["doi"] or ent["doi"]
            grp["raw_url"] = grp.get("raw_url") or ent.get("raw_url")
            grp["canonical_url"] = grp["canonical_url"] or ent["canonical_url"]
            grp["content_sha256"] = grp["content_sha256"] or ent["content_sha256"]
            for k in ent["id_keys"]:
                group_key_map[k] = g_idx
            merged_duplicates.append({
                "kept_key": grp["old_keys"][0],
                "merged_key": ent["old_key"],
                "reason": match_reason,
                "canonical_id": f"arxiv:{grp['arxiv_id']}" if grp["arxiv_id"] else (f"doi:{grp['doi']}" if grp["doi"] else match_reason),
            })
        else:
            g_idx = len(groups)
            groups.append({
                "old_keys": [ent["old_key"]],
                "best_body": ent["body"],
                "norm_title": ent["norm_title"],
                "title_tokens": ent["title_tokens"],
                "year": ent["year"],
                "arxiv_id": ent["arxiv_id"],
                "doi": ent["doi"],
                "raw_url": ent.get("raw_url"),
                "canonical_url": ent["canonical_url"],
                "content_sha256": ent["content_sha256"],
            })
            old_key_to_group[ent["old_key"]] = g_idx
            for k in ent["id_keys"]:
                group_key_map[k] = g_idx

    known_keys = set(old_key_to_group.keys())

    # Pass 1: Walk body text left-to-right to assign [1..M] strictly in order of first appearance!
    group_to_new_num: dict[int, int] = {}
    next_num = 1
    cited_groups: list[int] = []

    for m in CITE_BRACKET_RE.finditer(body):
        tokens = _parse_cite_tokens(m.group(1), known_keys)
        if not tokens:
            continue
        for tok in tokens:
            g_idx = old_key_to_group.get(tok)
            if g_idx is None:
                continue
            if g_idx not in group_to_new_num:
                group_to_new_num[g_idx] = next_num
                cited_groups.append(g_idx)
                next_num += 1

    # Assign remaining uncited groups sequentially at the end [M+1..K] (contiguous, zero gaps)
    uncited_groups: list[int] = []
    for g_idx in range(len(groups)):
        if g_idx not in group_to_new_num:
            group_to_new_num[g_idx] = next_num
            uncited_groups.append(g_idx)
            next_num += 1

    # Pass 2: Rewrite body citations cleanly using group_to_new_num (deduped & sorted inside each bracket)
    def replace_cite(match: re.Match[str]) -> str:
        tokens = _parse_cite_tokens(match.group(1), known_keys)
        if not tokens:
            return match.group(0)
        nums = [group_to_new_num[old_key_to_group[t]] for t in tokens if t in old_key_to_group]
        if not nums:
            return match.group(0)
        return _format_cite_numbers(nums)

    new_body = CITE_BRACKET_RE.sub(replace_cite, body)

    # Pass 3: Rebuild strictly sequential, one-paragraph-per-entry References section [1]..[K]
    ordered_groups = sorted(range(len(groups)), key=lambda g: group_to_new_num[g])
    new_ref_lines = [_format_canonical_ref_line(group_to_new_num[g], groups[g]) for g in ordered_groups]
    canonical_md = new_body + "\n\n" + ref_heading + "\n\n" + "\n\n".join(new_ref_lines) + trailing_after + "\n"

    key_remap = {ok: group_to_new_num[g_idx] for ok, g_idx in old_key_to_group.items()}
    renumbered = any(ok != str(new_n) for ok, new_n in key_remap.items()) or len(merged_duplicates) > 0
    audit = audit_proposal_citations(canonical_md, sources=dedup_sources)
    return canonical_md, {
        "has_references": True,
        "merged_duplicates": merged_duplicates,
        "renumbered": renumbered,
        "key_remap": key_remap,
        "reference_count": len(ordered_groups),
        "cited_count": len(cited_groups),
        "uncited_count": len(uncited_groups),
        "audit": audit,
    }


def audit_proposal_citations(markdown: str, *, sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Verify the 5 hard citation integrity invariants on a proposal markdown document."""
    raw = markdown or ""
    m_ref = REF_HEADING_RE.search(raw)
    if not m_ref:
        s_leftover = sorted(set(re.findall(r"\[(S\d+)\]", raw)))
        issues = [{"code": "leftover_s_id", "detail": f"Uncanonicalized retrieval IDs in body: {s_leftover}"}] if s_leftover else []
        return {
            "ok": len(issues) == 0,
            "has_references": False,
            "reference_count": 0,
            "duplicate_count": 0,
            "gaps": [],
            "out_of_order": [],
            "leftover_s_ids": s_leftover,
            "broken_cites": [],
            "issues": issues,
        }

    body = raw[:m_ref.start()]
    refs_after = raw[m_ref.end():]
    m_next = re.search(r"^#{1,3}\s+\S+", refs_after, re.M)
    refs_chunk = refs_after[:m_next.start()] if m_next else refs_after

    dedup_sources = deduplicate_sources(sources or [])
    source_ids = [extract_source_identity(s) for s in dedup_sources]

    ref_keys: list[str] = []
    crammed_lines: list[str] = []
    for ln in refs_chunk.splitlines():
        s = ln.strip()
        if not s:
            continue
        found_keys = REF_KEY_TOKEN_RE.findall(s)
        if len(found_keys) > 1:
            crammed_lines.append(s[:100])
        for k in found_keys:
            ref_keys.append(k)

    split_lines = _split_crammed_ref_lines(refs_chunk)
    seen_identities: dict[str, str] = {}
    duplicates: list[dict[str, str]] = []
    multi_work_refs: list[dict[str, Any]] = []
    for line in split_lines:
        m_k = re.match(r"^\s*\[(S?\d+)\]\s*(.+)$", line)
        if not m_k:
            continue
        k, rb = m_k.group(1), _strip_auto_ref_links(m_k.group(2).strip())
        all_arxivs = sorted({
            a.lower().split("v")[0]
            for a in re.findall(r"(?:arxiv\.org/(?:abs|pdf)/|arxiv[:\s]+)([0-9]{4}\.[0-9]{4,5}(?:v\d+)?|[a-z\-]+/[0-9]{7}(?:v\d+)?)", rb, re.I)
        })
        all_dois = sorted({
            d.rstrip(".,;:)").lower()
            for d in re.findall(r"\b(10\.\d{4,9}/[^\s\"<>\]\)]+)", rb, re.I)
        })
        if len(all_arxivs) > 1 or len(all_dois) > 1:
            multi_work_refs.append({"key": k, "arxiv_ids": all_arxivs, "dois": all_dois, "text": rb[:140]})
        ax = normalize_arxiv_id(rb)
        doi = normalize_doi(rb)
        raw_u = _extract_non_scholar_url(rb)
        nu = normalize_url(raw_u) if raw_u else None
        m_y = YEAR_RE.search(rb)
        yr = int(m_y.group(1)) if m_y else None
        tg = _extract_ref_title_guess(rb)
        ms, msid = _match_entry_to_source(rb, tg, ax, doi, nu, yr, dedup_sources, source_ids)
        if msid:
            ax = ax or msid["arxiv_id"]
            doi = doi or msid["doi"]
        keys = [x for x in (f"arxiv:{ax}" if ax else None, f"doi:{doi}" if doi else None, f"title:{normalize_title(tg)}" if normalize_title(tg) else None) if x]
        dup_of = None
        dup_key = ""
        for ik in keys:
            if ik in seen_identities and seen_identities[ik] != k:
                dup_of = seen_identities[ik]
                dup_key = ik
                break
        if dup_of:
            duplicates.append({"first": dup_of, "duplicate": k, "matched_on": dup_key})
        for ik in keys:
            seen_identities.setdefault(ik, k)

    leftover_s = sorted(set(k for k in ref_keys if k.startswith("S")) | set(re.findall(r"\[(S\d+)\]", body)))
    int_keys = [int(k) for k in ref_keys if k.isdigit()]
    expected = list(range(1, len(int_keys) + 1))
    gaps = sorted(set(range(1, (max(int_keys) if int_keys else 0) + 1)) - set(int_keys))
    ref_order_bad = int_keys != expected

    known_key_set = set(ref_keys)
    first_seen: list[int] = []
    broken_cites: list[str] = []
    for m in CITE_BRACKET_RE.finditer(body):
        toks = _parse_cite_tokens(m.group(1), known_key_set)
        if not toks:
            # Also catch explicit [S*] or out-of-range numeric cites if numeric
            for st in re.findall(r"S\d+", m.group(1)):
                if st not in known_key_set:
                    broken_cites.append(st)
            continue
        for tok in toks:
            if tok not in known_key_set:
                broken_cites.append(tok)
            elif tok.isdigit():
                n = int(tok)
                if n not in first_seen:
                    first_seen.append(n)

    out_of_order = []
    if first_seen != list(range(1, len(first_seen) + 1)):
        out_of_order = first_seen

    issues: list[dict[str, Any]] = []
    if duplicates:
        issues.append({"code": "duplicate_reference", "detail": f"{len(duplicates)} duplicate paper(s): {duplicates[:5]}"})
    if leftover_s:
        issues.append({"code": "leftover_s_id", "detail": f"Mixed retrieval IDs: {leftover_s}"})
    if gaps or ref_order_bad:
        issues.append({"code": "gapped_or_unordered_references", "detail": f"Gaps={gaps}, ref_keys={int_keys[:20]}"})
    if out_of_order:
        issues.append({"code": "out_of_order_inline_citations", "detail": f"Body first-seen order={out_of_order[:20]}"})
    if crammed_lines:
        issues.append({"code": "crammed_reference_lines", "detail": f"{len(crammed_lines)} multi-ref line(s)"})
    if multi_work_refs:
        issues.append({"code": "multi_work_single_ref", "detail": f"{len(multi_work_refs)} reference(s) cram multiple papers into one number: {[m['key'] for m in multi_work_refs]}"})
    if broken_cites:
        issues.append({"code": "broken_citations", "detail": f"Dangling citations: {sorted(set(broken_cites))}"})

    return {
        "ok": len(issues) == 0,
        "has_references": True,
        "reference_count": len(ref_keys),
        "duplicate_count": len(duplicates),
        "duplicates": duplicates,
        "gaps": gaps,
        "out_of_order": out_of_order,
        "leftover_s_ids": leftover_s,
        "broken_cites": sorted(set(broken_cites)),
        "crammed_lines_count": len(crammed_lines) + len(multi_work_refs),
        "multi_work_refs": multi_work_refs,
        "issues": issues,
    }
