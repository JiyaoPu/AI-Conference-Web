"""Read-only enrichment of the dashboard catalog with real project records.

Everything here is derived from files that already exist: the job database,
version archives, LaTeX sources, APR review bindings, experiment logs and the
exported result tables.  Nothing is written, nothing is executed, and missing
records are reported as missing instead of being inferred.
"""
from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import tarfile
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import settings
try:
    import handoff_contract
except ImportError:  # pragma: no cover - package-qualified import
    from backend import handoff_contract

HERE = Path(__file__).resolve().parent
TEXT_SUFFIXES = {".tex", ".bib", ".sty", ".cls", ".bst"}
MAX_TEXT_BYTES = 2_000_000
MAX_DOC_BYTES = 5_000_000

_cache: dict = {}
_cache_lock = threading.Lock()


def _stamp(path: Path):
    st = path.stat()
    return (str(path), st.st_size, st.st_mtime_ns)


def _cached(kind: str, path: Path, fn):
    key = (kind,) + _stamp(path)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    value = fn(path)
    with _cache_lock:
        _cache[key] = value
    return value


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iso(value) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
    raw = str(value).replace(" UTC", "+00:00").replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _safe_member(name: str) -> bool:
    parts = Path(name).parts
    return bool(parts) and not name.startswith("/") and ".." not in parts


def _tar_index(path: Path) -> dict:
    out = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            if (member.isfile() and _safe_member(member.name)
                    and Path(member.name).suffix in TEXT_SUFFIXES and member.size <= MAX_TEXT_BYTES):
                data = archive.extractfile(member).read()
                out[member.name] = {"sha256": _sha_bytes(data), "size": len(data)}
    return out


def _file_entry(path: Path) -> dict:
    data = path.read_bytes()
    return {"sha256": _sha_bytes(data), "size": len(data)}


class SourceSet:
    """One retained set of LaTeX sources for one paper version."""

    def __init__(self, kind: str, path: Path, label: str, note: str, max_mtime: float | None = None):
        self.kind, self.path, self.label, self.note, self.max_mtime = kind, path, label, note, max_mtime

    def index(self) -> dict:
        if self.kind == "archive":
            return _cached("tar", self.path, _tar_index)
        out = {}
        for child in sorted(self.path.iterdir()):
            if not child.is_file() or child.is_symlink() or child.suffix not in TEXT_SUFFIXES:
                continue
            st = child.stat()
            if st.st_size > MAX_TEXT_BYTES or (self.max_mtime is not None and st.st_mtime > self.max_mtime):
                continue
            out[child.name] = _cached("file", child, _file_entry)
        return out

    def read(self, name: str) -> bytes:
        index = self.index()
        if name not in index:
            raise KeyError(name)
        if self.kind == "archive":
            with tarfile.open(self.path, "r:gz") as archive:
                data = archive.extractfile(archive.getmember(name)).read()
        else:
            data = (self.path / name).read_bytes()
        if _sha_bytes(data) != index[name]["sha256"]:
            raise ValueError("source changed since it was indexed")
        return data

    def hashes_by_name(self) -> dict:
        """Map plain file names (as recorded by APR bindings) to hashes."""
        index = self.index()
        if self.kind == "archive":
            return {name.removeprefix("draft/"): entry["sha256"] for name, entry in index.items() if name.startswith("draft/")}
        return {name: entry["sha256"] for name, entry in index.items()}

    def describe(self, root: Path) -> dict:
        try:
            count = len(self.index())
        except (OSError, tarfile.TarError):
            count = 0
        return {"kind": self.kind, "label": str(self.path.relative_to(root)), "title": self.label,
                "note": self.note, "fileCount": count}


def _csv_summary(path: Path) -> dict:
    with path.open(newline="", encoding="utf-8", errors="replace") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        rows = list(reader)
    groups = Counter()
    if "group" in header:
        column = header.index("group")
        groups.update(row[column] for row in rows if len(row) > column)
    return {"columns": header, "rows": len(rows), "groups": [{"name": g, "rows": n} for g, n in sorted(groups.items())]}


def _documents(catalog, root: Path, workspace: Path, patterns: list[str]) -> list[dict]:
    seen, docs = set(), []
    for pattern in patterns:
        base = root if pattern.startswith("@root/") else workspace
        pattern = pattern.removeprefix("@root/")
        for path in sorted(base.glob(pattern)):
            path = path.resolve()
            if path in seen or not path.is_file() or path.stat().st_size > MAX_DOC_BYTES:
                continue
            seen.add(path)
            asset = catalog.asset(path, "source")
            if asset:
                docs.append({"title": str(path.relative_to(base.resolve())), "asset": asset, "bytes": path.stat().st_size,
                             "modified": _iso(path.stat().st_mtime)})
    return docs


def _handoffs(path: Path) -> list[dict]:
    out = []
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        out.append({"time": _iso(row.get("ts")), "identity": row.get("identity"), "kind": row.get("kind"),
                    "protocolSha": row.get("protocol_sha"), "sealOk": row.get("seal_ok"), "summary": row.get("summary"),
                    "claims": row.get("claims") or [], "export": row.get("export"), "supersedes": row.get("supersedes")})
    return out


def _jobs(root: Path, paper: Path) -> list[dict]:
    path = settings.jobs_db()
    if not path.is_file():
        return []
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5) as db:
            rows = db.execute("SELECT id, request_id, kind, status, created, finished FROM jobs WHERE project = ? ORDER BY created",
                              (str(paper),)).fetchall()
    except sqlite3.Error:
        return []
    return [{"id": r[0], "request": r[1], "kind": r[2], "status": r[3], "created": _iso(r[4]), "finished": _iso(r[5])} for r in rows]


def _binding(review: dict, root: Path, sets: list[SourceSet]) -> dict:
    label = (review.get("source") or {}).get("label")
    if not label:
        return {"status": "unverifiable", "note": "No review package path recorded."}
    recorded = _load_json((root / label).with_name("review_binding.json"), {}) or {}
    hashes = {k: v for k, v in (recorded.get("artifact_hashes") or {}).items() if isinstance(v, str)}
    if not hashes:
        return {"status": "unverifiable", "note": "APR did not record reviewed-text hashes for this review."}
    if not sets:
        return {"status": "unverifiable", "total": len(hashes),
                "note": "APR recorded reviewed-text hashes, but no LaTeX sources were retained for the associated build."}
    best = None
    for source in sets:
        try:
            available = source.hashes_by_name()
        except (OSError, tarfile.TarError):
            continue
        matched = sum(available.get(name) == digest for name, digest in hashes.items())
        result = {"matched": matched, "total": len(hashes), "sourceSet": source.label}
        if matched == len(hashes):
            result.update(status="verified", note=f"All {len(hashes)} reviewed files match {source.label} by SHA-256.")
            return result
        if best is None or matched > best["matched"]:
            best = result
    if best is None:
        return {"status": "unverifiable", "total": len(hashes), "note": "Retained sources could not be read."}
    best.update(status="mismatch", note=f"Only {best['matched']} of {best['total']} reviewed files match the retained sources of this build.")
    return best


def enrich(catalog, snapshot: dict, root: Path) -> dict:
    """Add a ``real`` section to every registered project; return the LaTeX registry."""
    config = settings.project_map()
    registry: dict = {}
    for project in snapshot.get("projects", []):
        cfg = config.get(project.get("id"))
        if not cfg or not cfg.get("workspace"):
            continue
        workspace = (root / cfg["workspace"]).resolve()
        paper = workspace / "paper"
        warnings = []

        # ---- paper versions and their retained LaTeX sources
        sets_by_version: dict[str, list[SourceSet]] = {}
        latex = cfg.get("latex") or {}
        if latex.get("mode") == "manifest-archive":
            # <archive>/manifest.json + versions/<tag>/<prefix><tag>.tar.gz (LaTeX bundle per version)
            archive = root / latex["archive"]
            bundle = latex.get("bundlePattern", "versions/{tag}/source_{tag}.tar.gz")
            manifest = {v["version"]: v for v in (_load_json(archive / "manifest.json", {}) or {}).get("versions", [])}
            for version in project["versions"]:
                item = manifest.get(version["id"], {})
                version["origin"] = item.get("source")
                version["apdInternalReview"] = item.get("apd_internal_review") or []
                tag = item.get("tag")
                tar = archive / bundle.format(tag=tag) if tag else None
                if tar is not None and tar.is_file():
                    sets_by_version[version["id"]] = [SourceSet(
                        "archive", tar, "Archived source bundle",
                        "Archived in the same version directory as the hash-verified PDF. The bundle itself has no recorded hash.")]
        elif latex.get("mode") == "build-directories":
            # Archived build folders next to their paper.pdf, plus the current build directory.
            archive_rel = latex["archive"]
            archive = root / archive_rel
            current_pdf = paper / "build/paper.pdf"
            for version in project["versions"]:
                pdf_label = (version.get("pdf") or {}).get("label") or ""
                sets = []
                if pdf_label.startswith(archive_rel + "/") and pdf_label.endswith("/paper.pdf"):
                    directory = root / pdf_label.removesuffix("/paper.pdf")
                    sets.append(SourceSet("directory", directory, "Archived LaTeX files",
                                          "Archived in the same directory as this hash-verified PDF."))
                    reviewed = archive / f"{version['id']}_reviewed_text"
                    if reviewed.is_dir():
                        sets.append(SourceSet("directory", reviewed, "APR-reviewed uncompiled text",
                                              "The text APR actually reviewed; it differs from the PDF sources."))
                elif current_pdf.is_file() and pdf_label == str(current_pdf.relative_to(root)):
                    sets.append(SourceSet("directory", paper / "build", "Current build sources",
                                          "Files in the current build directory not modified after the hash-verified PDF.",
                                          max_mtime=current_pdf.stat().st_mtime))
                if sets:
                    sets_by_version[version["id"]] = sets
        for version in project["versions"]:
            sets = sets_by_version.get(version["id"], [])
            version["latex"] = [s.describe(root) for s in sets]
            registry[(project["id"], version["id"])] = sets

        # ---- APR reviews: verify reviewed text against retained sources
        for review in project["reviews"]:
            review["textBinding"] = _binding(review, root, sets_by_version.get(review.get("version"), []))
            review["meanIsDerived"] = True

        # ---- experiments: structured hand-offs, logs and exported result tables
        tables = []
        for path in sorted((paper / "data").glob("*.csv")):
            asset = catalog.asset(path, "source")
            if not asset:
                continue
            summary = _cached("csv", path, _csv_summary)
            tables.append({"name": path.name, "asset": asset, "modified": _iso(path.stat().st_mtime), **summary})
        docs = cfg.get("documents", {})
        handoff_path = (workspace / cfg["handoffs"]) if cfg.get("handoffs") else (workspace / "HANDOFF.jsonl")
        handoffs = _handoffs(handoff_path) if handoff_path.is_file() else []
        if not handoffs:
            warnings.append("No structured experiment hand-off file is registered; experiment chronology comes from the logs below.")

        # ---- recorded jobs and status markers
        jobs = _jobs(root, paper)
        counts = Counter(f"{j['kind']}:{j['status']}" for j in jobs)
        running = [j for j in jobs if j["status"] == "running"]
        reviews_valid = [r for r in project["reviews"] if r.get("score") is not None]
        project["real"] = {
            "workspace": str(workspace.relative_to(root)),
            "handoff": handoff_contract.inspect_workspace_handoff(workspace),
            "documents": {name: _documents(catalog, root, workspace, patterns) for name, patterns in docs.items()},
            "handoffs": handoffs,
            "tables": tables,
            "jobs": jobs,
            "jobCounts": dict(sorted(counts.items())),
            "runningJobs": running,
            "stats": {
                "versions": len(project["versions"]),
                "pdfRetained": sum(bool(v.get("pdf")) for v in project["versions"]),
                "latexRetained": sum(bool(v["latex"]) for v in project["versions"]),
                "reviews": len(project["reviews"]),
                "reviewsScored": len(reviews_valid),
                "reviewsDuplicate": sum(bool(r.get("duplicateOf")) for r in project["reviews"]),
                "bindingsVerified": sum(r["textBinding"]["status"] == "verified" for r in project["reviews"]),
                "bindingsMismatch": sum(r["textBinding"]["status"] == "mismatch" for r in project["reviews"]),
                "handoffs": len(handoffs),
                "resultTables": len(tables),
                "resultRows": sum(t["rows"] for t in tables),
                "writeJobs": sum(j["kind"] == "write" for j in jobs),
                "reviewJobs": sum(j["kind"] == "review" for j in jobs),
            },
            "warnings": warnings,
        }
    return registry
