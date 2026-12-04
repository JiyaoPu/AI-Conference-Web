#!/usr/bin/env python3
"""Local HTTP service powering Pi Web's embedded Proposal Loop interactive UI.

Runs unmodified `proposal` v3 closed-loop workflow (`AI-Research-Loop/research_loop`)
with:
  - Per-workspace (`cwd`) SQLite persistence (`<cwd>/.proposal_loop_state`)
  - Raw uploaded file archival & inline serving (`.md`, `.pdf`, `.docx`, `.txt`)
  - Single-round execution (`stepwise=True` internally) that ALWAYS pauses after
    each complete round (revision + independent acceptance scoring) for human
    confirmation
  - Full version timeline (`v0` original + every reviewed/edited version) for
    frontend diff highlighting & comparison
  - Human decisions: approve_continue (with text note), edit_rescore, revert,
    and finalize/freeze
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import http.server
import json
import mimetypes
import os
import re
import secrets
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from statistics import mean
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_RESEARCH_LOOP_ROOT = Path(__file__).resolve().parent / "vendor"
APR_CMD_SHIM = Path(__file__).resolve().parent / "apr_llm_cmd.py"
APR_MERIT_MODEL = os.environ.get("APR_PROPOSAL_MODEL", "claude-opus-5-5")
_ACTIVE_ENV_FILE: Path | None = None


def _bootstrap_env_files(explicit: str = "") -> list[Path]:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_var = os.environ.get("AICONF_ENV_FILE", "").strip()
    if env_var:
        candidates.append(Path(env_var).expanduser())
    candidates.append(REPO_ROOT / ".env")
    ws = os.environ.get("WORKSPACE_ROOT") or os.environ.get("AICONF_RESEARCH_ROOT") or ""
    if ws.strip():
        wp = Path(ws).expanduser()
        candidates.append(wp / ".env")
        candidates.append(wp / ".env.dev")
    seen: list[Path] = []
    for p in candidates:
        rp = p.resolve() if p.exists() else p
        if rp not in seen:
            seen.append(rp)
    return seen


def resolve_runtime_paths(env_file: str = "") -> dict[str, Path | None]:
    """Resolve bundled research_loop and optional external AI-Research-Loop / AutoPaperReview paths."""
    global _ACTIVE_ENV_FILE, APR_MERIT_MODEL
    if env_file:
        _ACTIVE_ENV_FILE = None
    for cand in _bootstrap_env_files(env_file):
        if cand.is_file():
            load_env_file(cand)
            if _ACTIVE_ENV_FILE is None:
                _ACTIVE_ENV_FILE = cand
    APR_MERIT_MODEL = os.environ.get("APR_PROPOSAL_MODEL", APR_MERIT_MODEL)

    ws_raw = os.environ.get("WORKSPACE_ROOT") or os.environ.get("AICONF_RESEARCH_ROOT") or ""
    ws = Path(ws_raw).expanduser().resolve() if ws_raw.strip() else REPO_ROOT.parent

    loop_raw = os.environ.get("AICONF_AI_RESEARCH_LOOP_DIR", "").strip()
    if loop_raw:
        loop_dir = Path(loop_raw).expanduser().resolve()
    elif (BUNDLED_RESEARCH_LOOP_ROOT / "research_loop").is_dir():
        loop_dir = BUNDLED_RESEARCH_LOOP_ROOT
    else:
        loop_dir = ws / "AI-Research-Loop"

    apr_raw = os.environ.get("AICONF_APR_SRC_DIR", "").strip()
    if apr_raw:
        apr_src = Path(apr_raw).expanduser().resolve()
    else:
        rubric = os.environ.get("AICONF_APR_RUBRIC", "").strip()
        if rubric and Path(rubric).expanduser().is_file():
            # .../AutoPaperReview/src/autopaperreview/rubrics.py -> .../AutoPaperReview/src
            apr_src = Path(rubric).expanduser().resolve().parents[1]
        else:
            apr_src = ws / "AutoPaperReview" / "src"

    for extra in (loop_dir, apr_src):
        if extra.is_dir() and str(extra) not in sys.path:
            sys.path.insert(0, str(extra))

    return {
        "repo_root": REPO_ROOT,
        "workspace_root": ws,
        "bundled_research_loop_dir": BUNDLED_RESEARCH_LOOP_ROOT if (BUNDLED_RESEARCH_LOOP_ROOT / "research_loop").is_dir() else None,
        "ai_research_loop_dir": loop_dir if loop_dir.is_dir() else None,
        "apr_src_dir": apr_src if apr_src.is_dir() else None,
        "apr_cmd_shim": APR_CMD_SHIM,
        "env_file": _ACTIVE_ENV_FILE,
    }


def text_sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def run_unmodified_apr_merit(text: str, cache_dir: Path, model: str = APR_MERIT_MODEL) -> dict[str, Any]:
    """Run UNMODIFIED AutoPaperReview outcome_screen + 6-dim merit + 4-dim review + conditional priority.

    Uses APR's exact native PROMPTS, run_command, strict_model_value, validate, outcome_screen,
    merit_features, and rank_predict directly (never modifying AutoPaperReview), while allowing
    live prospective user proposals that legitimately contain arXiv references, CamelCase tool
    names (e.g. CyberBattleSim, AgentCyberRange), and numbered markdown lists.
    """
    from autopaperreview.proposal import data as pdata
    from autopaperreview.proposal import merit, outcome_screen
    from autopaperreview.proposal.overall_rank import features as merit_features
    from autopaperreview.proposal.overall_rank import predict as rank_predict
    from autopaperreview.proposal import stages as apr_stages

    raw_text = (text or "").strip()
    if not raw_text:
        raise ValueError("Proposal text is empty.")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cmd_argv = [sys.executable, str(APR_CMD_SHIM), "--model", "{model}", "--system-file", "{system_file}"]
    if _ACTIVE_ENV_FILE and _ACTIVE_ENV_FILE.is_file():
        cmd_argv.extend(["--env-file", str(_ACTIVE_ENV_FILE)])

    def _run_apr_stage(stage: str, payload_obj: Any, stage_model: str, timeout: int = 300) -> dict[str, Any]:
        prompt_str = json.dumps(payload_obj, ensure_ascii=False)
        system_prompt = apr_stages.PROMPTS[stage]
        descriptor = {
            "stage": stage,
            "system_sha256": pdata.digest(system_prompt),
            "input_sha256": pdata.digest(prompt_str),
            "model": stage_model,
            "command_sha256": pdata.digest(cmd_argv),
            "mode": "prospective_live",
        }
        cpath = cache_dir / stage / f"{pdata.digest(descriptor)}.json"
        if cpath.exists():
            cached = pdata.read(cpath)
            if isinstance(cached, dict) and isinstance(cached.get("output"), dict):
                return cached
        feedback = ""
        last_exc: Exception | None = None
        for attempt in range(3):
            cur_prompt = prompt_str + feedback
            raw_reply, latency = apr_stages.run_command(
                cmd_argv,
                system=system_prompt,
                prompt=cur_prompt,
                model=stage_model,
                timeout=timeout,
                strict=True,
            )
            try:
                parsed_val = apr_stages.strict_model_value(raw_reply)
                validated = apr_stages.validate(stage, parsed_val, payload_obj)
            except (KeyError, TypeError, ValueError) as exc:
                last_exc = exc
                feedback = "\nGenerate the complete JSON again, following the required schema."
                continue
            record = {
                "request": descriptor,
                "output": validated,
                "attempts": attempt + 1,
                "latency_sec": latency,
            }
            pdata.write(cpath, record)
            return record
        raise ValueError(f"{stage} invalid after three calls: {last_exc}")

    packet = {"proposal": raw_text}
    t0 = time.monotonic()

    # 1. Native APR outcome_screen (+ attribution & lexical context verification)
    source_units = outcome_screen.units(packet)
    first_out = _run_apr_stage("outcome_screen", source_units, "claude-sonnet-5-5")["output"]
    screened_packet, screen_detail = outcome_screen.filter_units(packet, source_units, first_out)
    lex_matches = [item["unit"] for item in screen_detail["removed"] if item["kind"] == "reported_result"]
    attr_req = outcome_screen.attribution_request(source_units, {item["unit"] for item in screen_detail["removed"]})
    findings = list(first_out["exclude"])
    if attr_req:
        confirmed = _run_apr_stage("outcome_attribution", attr_req, model)["output"]
        outcome_screen.validate_attribution(confirmed, attr_req)
        findings.extend(confirmed["exclude"])
    if lex_matches:
        ctx_req = {"context": source_units, "candidates": lex_matches}
        confirmed = _run_apr_stage("outcome_context", ctx_req, model)["output"]
        outcome_screen.validate_attribution(confirmed, ctx_req)
        findings.extend(confirmed["exclude"])
    if attr_req or lex_matches:
        screened_packet, screen_detail = outcome_screen.filter_units(
            packet, source_units, {"exclude": findings}, cleared=lex_matches
        )
    excluded = screen_detail.get("removed") or []
    eval_packet = screened_packet if any(screened_packet.values()) else packet

    # 2. Native APR 6-dim merit + 3-seat holistic + conditional priority
    merit_out = _run_apr_stage("merit", eval_packet, model)["output"]
    feats = merit_features(merit_out)
    cond_spec = {
        "method": "conditional",
        "advance": ["novelty", "importance"],
        "value": ["conditional_value", "reach"],
        "credibility": ["mechanism", "testability"],
    }
    cond_score = round(rank_predict(feats, cond_spec), 3)
    six_vals = [feats[d] for d in merit.AXES if feats.get(d) is not None]
    six_mean = round(mean(six_vals), 3) if six_vals else None

    # 3. Native APR 4-dim review (1..5 integer scores; resilient if validator rejects basis key)
    rev_scores: dict[str, Any] = {}
    rev_mean = None
    rev_rationales: dict[str, Any] = {}
    try:
        rev_rec = _run_apr_stage("review", eval_packet, model)
        rev_out = apr_stages.scored(rev_rec)
        rev_scores = {k: v.get("score") for k, v in rev_out.items()}
        rev_vals = [v for v in rev_scores.values() if v is not None]
        rev_mean = round(mean(rev_vals), 3) if rev_vals else None
        rev_rationales = {k: v.get("rationale") for k, v in rev_out.items()}
    except Exception as rev_exc:
        print(f"[proposal-service] APR 4-dim review warning (keeping 6-dim merit): {rev_exc}", file=sys.stderr, flush=True)

    result = {
        "model": model,
        "sha256": text_sha256(raw_text),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "outcome_screen": {
            "total_units": len(source_units),
            "excluded_count": len(excluded),
            "excluded_units": [
                {"unit": x["unit"], "kind": x.get("kind"), "text": (source_units.get(x["unit"]) or {}).get("text", "")[:240]}
                for x in excluded[:10]
            ],
        },
        "review_4dim": {
            "scores": rev_scores,
            "mean": rev_mean,
            "rationales": rev_rationales,
        } if rev_mean is not None else None,
        "axes": {d: feats.get(d) for d in merit.AXES},
        "six_dim_mean": six_mean,
        "seats": {
            "specialist": round(feats["specialist"], 3),
            "neighbor": round(feats["neighbor"], 3),
            "chair": round(feats["chair"], 3),
            "holistic": round(feats["holistic"], 3),
        },
        "conditional_priority": cond_score,
        "strength": merit_out.get("strength") or "",
        "objection": merit_out.get("objection") or "",
        "dimension_reasons": {d: (merit_out["dimensions"][d].get("why") or "") for d in merit.AXES},
    }
    from research_loop import proposal_apr_elevation as pae
    result["composite_j"] = pae.composite_apr_score(result)
    print(
        f"[proposal-service] APR merit+rev4 ({model}) OK in {result['elapsed_seconds']}s | "
        f"J={result['composite_j']:.3f} holistic={result['seats']['holistic']:.3f} cond={cond_score:.3f} rev4={rev_mean} "
        f"axes={result['axes']} removed={len(excluded)}",
        file=sys.stderr,
        flush=True,
    )
    return result


def load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def call_calmabacus_stream(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 32000,
    reasoning_effort: str = "low",
    timeout_seconds: int = 300,
    max_retries: int = 6,
) -> tuple[str, dict[str, Any]]:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "stream": True,
        "max_tokens": max_tokens,
        "reasoning_effort": reasoning_effort,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    encoded = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    last_error = "Unknown gateway error"
    for attempt in range(1, max_retries + 1):
        started = time.monotonic()
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        try:
            chunks: list[str] = []
            finish_reason = None
            stream_error = None
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if line.startswith("data:"):
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event, dict) and event.get("error"):
                            stream_error = str(event["error"])
                            break
                        choices = event.get("choices") or []
                        if choices:
                            delta = choices[0].get("delta") or {}
                            content = delta.get("content")
                            if isinstance(content, str) and content:
                                chunks.append(content)
                            if choices[0].get("finish_reason"):
                                finish_reason = choices[0]["finish_reason"]
                    else:
                        try:
                            event = json.loads(line)
                            if isinstance(event, dict) and event.get("error"):
                                stream_error = str(event["error"])
                                break
                        except json.JSONDecodeError:
                            pass
            text = "".join(chunks).strip()
            if stream_error:
                raise RuntimeError(f"Stream error: {stream_error}")
            if not text:
                raise RuntimeError(f"Empty text returned (finish_reason={finish_reason})")
            return text, {
                "elapsed_seconds": round(time.monotonic() - started, 2),
                "attempts": attempt,
                "finish_reason": finish_reason,
                "output_chars": len(text),
            }
        except urllib.error.HTTPError as exc:
            body = exc.read(1000).decode("utf-8", errors="replace")
            last_error = f"HTTP {exc.code}: {body}"
            retryable = exc.code in {408, 429, 500, 502, 503, 504} or "concurrency" in body.lower()
            if not retryable or attempt == max_retries:
                raise RuntimeError(last_error) from exc
        except Exception as exc:
            last_error = str(exc)
            if attempt == max_retries:
                raise RuntimeError(last_error) from exc
        delay = min(30, 3 * (2 ** (attempt - 1)))
        print(f"[proposal-service] Retry {attempt}/{max_retries} in {delay}s: {last_error[:180]}", file=sys.stderr, flush=True)
        time.sleep(delay)
    raise RuntimeError(last_error)


class ReusableTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_runtime_shim(token: str, base_url: str, api_key: str, reasoning_effort: str = "low") -> tuple[ReusableTCPServer, str]:
    from research_loop import proposal_finalizer as finalizer
    from research_loop import proposal_judge as pj

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            if self.path != "/api/research/runtime":
                self.send_error(404)
                return
            if self.headers.get("Authorization", "") != f"Bearer {token}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            action = body.get("action", "proposal_complete")
            provider = body.get("provider", "calmabacus-claude")
            model_id = body.get("modelId", "claude-sonnet-5-5")
            prompt = body.get("prompt", "")
            timeout_s = int(body.get("modelTimeoutSeconds", 300))
            system = finalizer.SYSTEM if action == "proposal_revise" else pj.MODEL_SYSTEM
            try:
                text, stats = call_calmabacus_stream(
                    base_url=base_url,
                    api_key=api_key,
                    model=model_id,
                    system_prompt=system,
                    user_prompt=prompt,
                    max_tokens=32000,
                    reasoning_effort=reasoning_effort,
                    timeout_seconds=timeout_s,
                )
                print(
                    f"[proposal-service] LLM {action} ({model_id}) OK in {stats['elapsed_seconds']}s ({stats['output_chars']} chars)",
                    file=sys.stderr,
                    flush=True,
                )
                payload = {
                    "text": text,
                    "model_metadata": {
                        "provider": provider,
                        "model": model_id,
                        "response_model": model_id,
                        "requested_model": model_id,
                        "source": "pi-sdk",
                    },
                }
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
            except Exception as exc:
                err = json.dumps({"error": str(exc)}).encode("utf-8")
                print(f"[proposal-service] LLM {action} FAILED: {exc}", file=sys.stderr, flush=True)
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)

    server = ReusableTCPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}"


class WorkspaceRegistry:
    """Manages per-cwd ProposalJudge instances and single-round background runners."""

    def __init__(self, shim_url: str, token: str, *, base_url: str, api_key: str, reasoning_effort: str = "low"):
        self.shim_url = shim_url
        self.token = token
        self.base_url = base_url
        self.api_key = api_key
        self.reasoning_effort = reasoning_effort
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._services: dict[str, Any] = {}
        self._active_runs: dict[str, dict[str, Any]] = {}  # key: f"{cwd}::{draft_id}"
        self._apr_inflight: set[str] = set()  # key: f"{cwd}::{draft_id}::{sha256}"
        # Serialises meta.json read-modify-write across worker threads (parallel APR / RQ-fidelity scoring).
        self._meta_lock = threading.RLock()

    def _llm_call(self, system_prompt: str, user_prompt: str, model: str = "claude-opus-5-5") -> str:
        text, stats = call_calmabacus_stream(
            base_url=self.base_url,
            api_key=self.api_key,
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=32000,
            reasoning_effort=self.reasoning_effort,
            timeout_seconds=300,
        )
        print(
            f"[proposal-service] PhaseA LLM ({model}) OK in {stats['elapsed_seconds']}s ({stats['output_chars']} chars)",
            file=sys.stderr,
            flush=True,
        )
        return text

    def _resolve_cwd(self, raw_cwd: str) -> Path:
        if not raw_cwd or not isinstance(raw_cwd, str):
            raise ValueError("cwd is required")
        path = Path(raw_cwd).expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f"Workspace directory does not exist: {raw_cwd}")
        return path

    def get_service(self, raw_cwd: str):
        from research_loop.service import Service

        cwd = self._resolve_cwd(raw_cwd)
        key = str(cwd)
        with self._lock:
            svc = self._services.get(key)
            if svc is None:
                state_home = cwd / ".proposal_loop_state"
                state_home.mkdir(parents=True, exist_ok=True)
                svc = Service(state_home, pi_url=self.shim_url, token=self.token)
                svc.proposals.recover()
                self._services[key] = svc
            return cwd, svc

    def _meta_dir(self, cwd: Path, draft_id: str) -> Path:
        d = cwd / ".proposal-ui" / draft_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _load_meta(self, cwd: Path, draft_id: str) -> dict[str, Any]:
        meta_path = cwd / ".proposal-ui" / draft_id / "meta.json"
        if meta_path.is_file():
            try:
                return json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_meta(self, cwd: Path, draft_id: str, meta: dict[str, Any]) -> None:
        # Atomic replace: a concurrent reader must never observe a half-written file (it would parse-fail,
        # `_load_meta` would return {}, and the next save would wipe apr_by_sha / original_uploaded_text).
        d = self._meta_dir(cwd, draft_id)
        with self._meta_lock:
            tmp = d / f"meta.json.{threading.get_ident()}.tmp"
            tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(d / "meta.json")

    def _update_meta(self, cwd: Path, draft_id: str, fn) -> dict[str, Any]:
        """Locked read-modify-write of meta.json."""
        with self._meta_lock:
            meta = self._load_meta(cwd, draft_id)
            fn(meta)
            self._save_meta(cwd, draft_id, meta)
            return meta

    def _load_lit_registry(self, cwd: Path) -> list[dict[str, Any]]:
        """Load per-workspace cumulative deduplicated literature registry (stable S1..SN across rounds)."""
        from research_loop import proposal_citations as pc

        reg_path = cwd / ".proposal-ui" / "literature_registry.json"
        sources: list[dict[str, Any]] = []
        if reg_path.is_file():
            try:
                loaded = json.loads(reg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("sources"), list):
                    sources = loaded["sources"]
            except Exception:
                sources = []
        # Backfill from proposal-literature.json if registry doesn't exist yet
        lit_path = cwd / "proposal-literature.json"
        if lit_path.is_file():
            try:
                lit_obj = json.loads(lit_path.read_text(encoding="utf-8"))
                if isinstance(lit_obj, dict) and isinstance(lit_obj.get("sources"), list):
                    sources = pc.deduplicate_sources(lit_obj["sources"], existing_registry=sources, preserve_existing_ids=True)
            except Exception:
                pass
        return sources

    def _merge_lit_registry(self, cwd: Path, new_sources: list[dict[str, Any]], search_meta: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Merge newly retrieved literature into the workspace's canonical deduplicated registry with stable S-IDs."""
        from research_loop import proposal_citations as pc

        existing = self._load_lit_registry(cwd)
        merged = pc.deduplicate_sources(new_sources or [], existing_registry=existing, preserve_existing_ids=True)
        try:
            reg_path = cwd / ".proposal-ui" / "literature_registry.json"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps({"sources": merged, "search": search_meta or {}, "updated_at": time.time()}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (cwd / "proposal-literature.json").write_text(
                json.dumps({"sources": merged, "search": search_meta or {}}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        return merged

    def _sync_workspace_files(self, cwd: Path, draft: dict[str, Any], *, finalize: bool = False) -> None:
        """Write current proposal version into <cwd>/proposals/v<N>.md, <cwd>/proposal.md, and unified handoff artifacts."""
        from research_loop import proposal_apr_elevation as pae

        proposals_dir = cwd / "proposals"
        proposals_dir.mkdir(parents=True, exist_ok=True)
        v = draft.get("version", 0)
        cur_text = draft.get("text", "")
        prop_sha = hashlib.sha256(cur_text.encode("utf-8")).hexdigest()
        norm_sha = text_sha256(cur_text)
        (proposals_dir / f"v{v}.md").write_text(cur_text, encoding="utf-8")
        if not (proposals_dir / "v0.md").exists():
            (proposals_dir / "v0.md").write_text(draft.get("original_text", ""), encoding="utf-8")
        (cwd / "proposal.md").write_text(cur_text, encoding="utf-8")
        try:
            ui_root = cwd / ".proposal-ui"
            ui_root.mkdir(parents=True, exist_ok=True)
            (ui_root / "active_draft.json").write_text(
                json.dumps(
                    {"draft_id": draft["id"], "last_synced_sha256": norm_sha, "version": v, "updated_at": time.time()},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

        review = draft.get("review") or {}
        if review:
            lit = {
                "proposal_sha256": prop_sha,
                "sources": review.get("sources") or [],
                "search": review.get("search") or {},
            }
            (cwd / "proposal-literature.json").write_text(json.dumps(lit, ensure_ascii=False, indent=2), encoding="utf-8")
            if review.get("handoff") and not finalize:
                pkt = {**review["handoff"]}
                if draft.get("finalization"):
                    pkt["status"] = "confirmed"
                (cwd / "proposal-requirements.json").write_text(json.dumps(pkt, ensure_ascii=False, indent=2), encoding="utf-8")

        if finalize:
            from datetime import datetime, timezone
            from research_loop import proposal_handoff as ph
            from research_loop import proposal_preflight as preflight_mod

            meta = self._load_meta(cwd, draft["id"])
            apr_by_sha = meta.get("apr_by_sha") or {}
            apr_cur = apr_by_sha.get(prop_sha) or draft.get("apr_merit")
            confirmed_ts = time.time()

            # 0. Ensure proposal-literature.json always carries proposal_sha256 binding
            lit_path = cwd / "proposal-literature.json"
            lit_sources = list(review.get("sources") or [])
            lit_search = dict(review.get("search") or {})
            if not lit_sources:
                lit_sources = self._load_lit_registry(cwd)
            lit_payload = {
                "proposal_sha256": prop_sha,
                "sources": lit_sources,
                "search": lit_search,
            }
            lit_path.write_text(json.dumps(lit_payload, ensure_ascii=False, indent=2), encoding="utf-8")

            # 1. Always write workspace-capabilities.json
            caps = pae.detect_workspace_capabilities(cwd)
            (cwd / "workspace-capabilities.json").write_text(json.dumps(caps, ensure_ascii=False, indent=2), encoding="utf-8")

            # 2. Load execution-protocol.json ONLY if it belongs to this exact draft_id (prevent cross-draft leakage!)
            proto_path = cwd / "execution-protocol.json"
            exec_proto: dict[str, Any] = {}
            if proto_path.is_file():
                try:
                    loaded = json.loads(proto_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and loaded.get("draft_id") == draft["id"]:
                        exec_proto = loaded
                except Exception:
                    exec_proto = {}
            if not exec_proto and isinstance(meta.get("execution_protocol"), dict) and meta["execution_protocol"].get("draft_id") == draft["id"]:
                exec_proto = dict(meta["execution_protocol"])
            if not exec_proto:
                # Fallback to saved Phase A candidate protocol in meta/revision_cycle if present
                cand_proto = (draft.get("revision_cycle") or {}).get("candidate_execution_protocol")
                seed_proto = cand_proto if isinstance(cand_proto, dict) else {}
                exec_proto = pae.merge_phase_b_into_execution_protocol(
                    seed_proto,
                    draft_id=draft["id"],
                    proposal_version=v,
                    proposal_sha256=prop_sha,
                    phase_b_review=review,
                    apr_protected=bool((meta.get("phase_b_guard") or {}).get("apr_protected")),
                )

            # 3. Export schema-v2 `planned_protocol` proposal-requirements.json honestly.
            #    Only mark `status == "confirmed"` & executable when every required protocol
            #    field has grounded excerpts and zero unresolved gaps; otherwise freeze as
            #    `status == "candidate"` with autonomous_execution_authorized=False.
            req_pkt = pae.build_confirmed_requirements_packet(
                draft_id=draft["id"],
                title=draft.get("title", "Untitled Proposal"),
                proposal_sha256=prop_sha,
                execution_protocol=exec_proto,
                apr_merit=apr_cur,
                existing_handoff=review.get("handoff"),
                capabilities=caps,
                proposal_text=cur_text,
            )
            is_executable = False
            if req_pkt.get("status") == "confirmed":
                try:
                    ph.validate_packet(req_pkt, cur_text, confirmed=True)
                    is_executable = True
                except ValueError:
                    req_pkt = {**req_pkt, "status": "candidate"}
                    ph.validate_packet(req_pkt, cur_text, confirmed=False)
            else:
                ph.validate_packet(req_pkt, cur_text, confirmed=False)
            unresolved_claims = [
                {
                    "id": str(row.get("id") or ""),
                    "claim_type": str(row.get("claim_type") or ""),
                    "missing_fields": list(ph.missing_fields(row)),
                    "gap": str(row.get("gap") or "").strip(),
                }
                for row in ph.unresolved_claims(req_pkt)
            ]
            requirements_sha256 = ph.packet_sha256(req_pkt)
            (cwd / "proposal-requirements.json").write_text(json.dumps(req_pkt, ensure_ascii=False, indent=2), encoding="utf-8")

            # Attach rich Phase A/B metadata onto execution-protocol.json (never mutating req_pkt!)
            apr_summary = {
                "review_4dim_mean": ((apr_cur or {}).get("review_4dim") or {}).get("mean"),
                "review_4dim_scores": ((apr_cur or {}).get("review_4dim") or {}).get("scores"),
                "conditional_priority": (apr_cur or {}).get("conditional_priority"),
                "holistic": ((apr_cur or {}).get("seats") or {}).get("holistic"),
                "seats": (apr_cur or {}).get("seats"),
                "composite_j": (apr_cur or {}).get("composite_j"),
                "axes": (apr_cur or {}).get("axes"),
                "strength": (apr_cur or {}).get("strength"),
                "objection": (apr_cur or {}).get("objection"),
            } if apr_cur else None
            exec_proto = {
                **exec_proto,
                "draft_id": draft["id"],
                "version": v,
                "proposal_sha256": prop_sha,
                "requirements_sha256": requirements_sha256,
                "requirements_status": req_pkt.get("status"),
                "hardware_summary": caps.get("hardware") or {},
                "apr_proposal_review": apr_summary,
            }
            proto_path.write_text(json.dumps(exec_proto, ensure_ascii=False, indent=2), encoding="utf-8")

            # Optional preflight receipt (only attach when valid so Service.create() verification stays green)
            preflight_sha256: str | None = None
            dev_preflight: dict[str, Any] | None = None
            raw_preflight = review.get("preflight")
            if isinstance(raw_preflight, dict):
                computed_pf = preflight_mod.receipt(draft, review)
                if computed_pf:
                    preflight_sha256 = computed_pf
                    dev_preflight = raw_preflight

            # 4. Write unified proposal_finalization.json (compatible with BOTH Service.create() receipt and UI v2)
            rel_artifacts: dict[str, str] = {
                "proposal_md": "proposal.md",
                "execution_protocol": "execution-protocol.json",
                "proposal_requirements": "proposal-requirements.json",
                "workspace_capabilities": "workspace-capabilities.json",
                "proposal_literature": "proposal-literature.json",
                "handoff_log": "HANDOFF.jsonl",
            }
            if (cwd / "proposal_apr_review.json").is_file():
                rel_artifacts["proposal_apr_review"] = "proposal_apr_review.json"
            if (cwd / "rq-contract.json").is_file():
                rel_artifacts["rq_contract"] = "rq-contract.json"

            fin_record = draft.get("finalization") or meta.get("human_finalization")
            if isinstance(fin_record, dict):
                fin_record = {**fin_record, "autonomous_execution_authorized": is_executable}
                if meta.get("human_finalization") is not None:
                    meta["human_finalization"] = fin_record
                    self._save_meta(cwd, draft["id"], meta)

            summary: dict[str, Any] = {
                "schema_version": 2,
                "draft_id": draft["id"],
                "title": draft["title"],
                "version": draft["version"],
                "review_version": draft["version"],
                "phase": meta.get("phase") or "phase_a_elevation",
                "status": "finalized",
                "handoff_status": "ready" if is_executable else "frozen_incomplete",
                "autonomous_execution_authorized": is_executable,
                "requirements_status": req_pkt.get("status"),
                "unresolved_claims": unresolved_claims,
                "proposal_sha256": prop_sha,
                "requirements_sha256": requirements_sha256,
                "claims_count": len(req_pkt.get("claims") or []),
                "confirmed_at": confirmed_ts,
                "finalized_at": confirmed_ts,
                "apr_proposal_review": apr_summary,
                "artifacts": rel_artifacts,
                "finalization": fin_record,
                "legacy_phase_b_snapshot": {
                    "note": (
                        "Informational Phase B audit snapshot only; superseded by confirmed schema-v2 protocol."
                        if is_executable
                        else "Proposal frozen for archive; downstream execution remains blocked until protocol requirements are complete."
                    ),
                    "scores": {d["id"]: d.get("score") for d in (review.get("dimensions") or [])} if review else None,
                    "apr_non_regression_protected": bool((meta.get("phase_b_guard") or {}).get("apr_protected")),
                },
            }
            if preflight_sha256 and dev_preflight is not None:
                summary["preflight_sha256"] = preflight_sha256
                summary["development_preflight"] = dev_preflight
            (cwd / "proposal_finalization.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

            # 5. Append an idempotent record to HANDOFF.jsonl for downstream tracking & dashboard.
            #    Only mark kind="proposal_finalized" & seal_ok=True when protocol requirements are confirmed.
            handoff_log = cwd / "HANDOFF.jsonl"
            existing_entries: list[dict[str, Any]] = []
            if handoff_log.is_file():
                for line in handoff_log.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        row = json.loads(line)
                        if isinstance(row, dict):
                            existing_entries.append(row)
                    except ValueError:
                        continue
            entry_kind = "proposal_finalized" if is_executable else "proposal_frozen"
            prev_prop = [r for r in existing_entries if r.get("kind") == entry_kind]
            already_recorded = bool(
                prev_prop
                and prev_prop[-1].get("protocol_sha") == requirements_sha256
                and bool(prev_prop[-1].get("seal_ok")) == is_executable
            )
            if not already_recorded:
                apr_bits = []
                if apr_summary and apr_summary.get("composite_j") is not None:
                    apr_bits.append(f"J={apr_summary['composite_j']:.3f}")
                if apr_summary and apr_summary.get("review_4dim_mean") is not None:
                    apr_bits.append(f"4-dim={apr_summary['review_4dim_mean']:.2f}/5")
                apr_note = f" ({', '.join(apr_bits)})" if apr_bits else ""
                handoff_entry: dict[str, Any] = {
                    "ts": datetime.fromtimestamp(confirmed_ts, tz=timezone.utc).isoformat(timespec="seconds"),
                    "identity": f"proposal-v{v}-{prop_sha[:8]}",
                    "kind": entry_kind,
                    "protocol_sha": requirements_sha256,
                    "seal_ok": is_executable,
                    "summary": (
                        f"Finalized proposal v{v}: {draft.get('title', 'Untitled Proposal')}{apr_note}; {len(req_pkt.get('claims') or [])} verified claims ready for downstream execution."
                        if is_executable
                        else f"Frozen proposal v{v} (not executable): {draft.get('title', 'Untitled Proposal')}{apr_note}; {len(unresolved_claims)} claim(s) missing grounded protocol requirements."
                    ),
                    "claims": [c.get("id") for c in (req_pkt.get("claims") or []) if c.get("id")],
                    "export": rel_artifacts,
                    "supersedes": prev_prop[-1].get("identity") if prev_prop else None,
                }
                if not is_executable:
                    handoff_entry["unresolved_claims"] = unresolved_claims
                with handoff_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(handoff_entry, ensure_ascii=False) + "\n")

    def _ensure_apr_merit(self, cwd: Path, draft_id: str, text: str) -> dict[str, Any] | None:
        raw = (text or "").strip()
        if len(raw) < 20:
            return None
        sha = text_sha256(raw)
        meta = self._load_meta(cwd, draft_id)
        apr_by_sha = meta.get("apr_by_sha") or {}
        if sha in apr_by_sha and apr_by_sha[sha].get("review_4dim") and apr_by_sha[sha].get("composite_j") is not None:
            return apr_by_sha[sha]
        cache_dir = self._meta_dir(cwd, draft_id) / "apr_cache"
        try:
            scored = run_unmodified_apr_merit(raw, cache_dir, model=APR_MERIT_MODEL)
        except Exception as exc:
            print(f"[proposal-service] APR merit failed for {draft_id}: {exc}", file=sys.stderr, flush=True)
            return None
        self._update_meta(cwd, draft_id, lambda m: m.setdefault("apr_by_sha", {}).__setitem__(sha, scored))
        try:
            (cwd / "proposal_apr_review.json").write_text(json.dumps(scored, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return scored

    # ------------------------------------------------------------------
    # Hard Guard D: Research-Question fidelity contract (anti-RQ-drift)
    # ------------------------------------------------------------------
    def _original_anchor_text(self, meta: dict[str, Any], draft: dict[str, Any]) -> str:
        return (meta.get("original_uploaded_text") or draft.get("original_text", "") or "").strip()

    def _write_rq_contract_file(self, cwd: Path, record: dict[str, Any]) -> None:
        try:
            (cwd / "rq-contract.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _ensure_rq_contract(self, cwd: Path, draft_id: str, *, regenerate: bool = False) -> dict[str, Any] | None:
        """Return the persisted RQ contract record, extracting it once from the ORIGINAL upload (never from a drifted version)."""
        from research_loop import proposal_apr_elevation as pae

        meta = self._load_meta(cwd, draft_id)
        rec = meta.get("rq_contract")
        if isinstance(rec, dict) and rec.get("contract") and not regenerate:
            return rec
        _, svc = self.get_service(str(cwd))
        draft = svc.proposals.get(draft_id)
        orig = self._original_anchor_text(meta, draft)
        if len(orig) < 40:
            return None
        try:
            contract = pae.extract_rq_contract(self._llm_call, original_text=orig, model=APR_MERIT_MODEL)
        except Exception as exc:
            print(f"[proposal-service] RQ contract extraction failed for {draft_id}: {exc}", file=sys.stderr, flush=True)
            return None
        rec = {
            "status": "auto_extracted",
            "contract": contract,
            "fingerprint": pae.rq_contract_fingerprint(contract),
            "source_sha256": text_sha256(orig),
            "extracted_at": time.time(),
            "confirmed_at": None,
        }
        self._update_meta(cwd, draft_id, lambda m: m.__setitem__("rq_contract", rec))
        self._write_rq_contract_file(cwd, rec)
        return rec

    def _ensure_rq_fidelity(
        self, cwd: Path, draft_id: str, text: str, contract_rec: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """LLM fidelity judgement of `text` vs. the contract, cached per (text sha, contract fingerprint)."""
        from research_loop import proposal_apr_elevation as pae

        raw = (text or "").strip()
        if not contract_rec or not contract_rec.get("contract") or len(raw) < 40:
            return None
        key = f"{text_sha256(raw)}:{contract_rec.get('fingerprint')}"
        meta = self._load_meta(cwd, draft_id)
        cached = (meta.get("rq_fidelity_by_key") or {}).get(key)
        if cached:
            return cached
        _, svc = self.get_service(str(cwd))
        orig = self._original_anchor_text(meta, svc.proposals.get(draft_id))
        if raw == orig:
            fid = {
                "elements": [], "answers_core_rq": "fully", "fidelity_score": 5.0, "verdict": "preserved",
                "drift_summary": "Original proposal (anchor).", "repair_instructions": [],
            }
        else:
            try:
                fid = pae.judge_rq_fidelity(
                    self._llm_call,
                    rq_contract=contract_rec["contract"],
                    original_text=orig,
                    candidate_text=raw,
                    model=APR_MERIT_MODEL,
                )
            except Exception as exc:
                print(f"[proposal-service] RQ fidelity judge failed for {draft_id}: {exc}", file=sys.stderr, flush=True)
                return None
        passed, reason = pae.rq_fidelity_gate(fid)
        fid = {**fid, "gate_passed": passed, "gate_reason": reason, "contract_fingerprint": contract_rec.get("fingerprint"), "judged_at": time.time()}
        self._update_meta(cwd, draft_id, lambda m: m.setdefault("rq_fidelity_by_key", {}).__setitem__(key, fid))
        return fid

    def _cached_rq_fidelity(self, meta: dict[str, Any], text: str) -> dict[str, Any] | None:
        rec = meta.get("rq_contract") or {}
        if not rec.get("fingerprint") or not (text or "").strip():
            return None
        return (meta.get("rq_fidelity_by_key") or {}).get(f"{text_sha256(text.strip())}:{rec['fingerprint']}")

    def _build_version_timeline(self, cwd: Path, draft: dict[str, Any], meta: dict[str, Any]) -> list[dict[str, Any]]:
        versions: list[dict[str, Any]] = []
        seen_versions: set[int] = set()
        apr_by_sha = meta.get("apr_by_sha") or {}
        orig_text = meta.get("original_uploaded_text") or draft.get("original_text", "")

        # v0: always original uploaded proposal
        versions.append({
            "version": 0,
            "label": "v0 (原稿)",
            "kind": "original",
            "text": orig_text,
            "created_at": meta.get("created_at") or draft.get("updated_at"),
            "scores": None,
            "apr_merit": apr_by_sha.get(text_sha256(orig_text)),
            "readiness": None,
            "blockers": [],
            "changes": [],
            "summary": "原始上传版本",
            "note": "",
            "can_finalize": False,
        })
        seen_versions.add(0)

        for idx, turn in enumerate(draft.get("history") or [], start=1):
            v = turn.get("version")
            if not isinstance(v, int):
                v = idx
            rev = turn.get("review") or {}
            scores = {d["id"]: d.get("score") for d in (rev.get("dimensions") or [])}
            dim_details = rev.get("dimensions") or []
            readiness = rev.get("readiness") or {}
            turn_text = turn.get("text", "")
            raw_changes = turn.get("changes") or turn.get("finalizer_changes") or []
            norm_changes = [
                f"{c.get('id')}: {c.get('description')}" if isinstance(c, dict) else str(c)
                for c in raw_changes
            ]
            entry = {
                "version": v,
                "label": f"v{v}" + (" (初评)" if not norm_changes and v == 1 else f" (Round {idx})"),
                "kind": "reviewed",
                "text": turn_text,
                "created_at": turn.get("reviewed_at") or turn.get("updated_at") or draft.get("updated_at"),
                "scores": scores if scores else None,
                "apr_merit": apr_by_sha.get(text_sha256(turn_text)),
                "dimensions": dim_details,
                "readiness": readiness.get("criteria"),
                "blockers": readiness.get("blockers") or [],
                "changes": norm_changes,
                "summary": turn.get("summary") or rev.get("summary") or "",
                "next_question": turn.get("next_question") or rev.get("next_question") or "",
                "note": turn.get("note") or "",
                "preflight": rev.get("preflight"),
                "sources_count": len(rev.get("sources") or []),
                "can_finalize": bool(rev.get("can_finalize")),
            }
            if v in seen_versions:
                versions = [item for item in versions if item["version"] != v]
            versions.append(entry)
            seen_versions.add(v)

        cur_v = draft.get("version", 0)
        # Backfill any missing intermediate proposals/v<k>.md files on disk so version timeline never has gaps
        proposals_dir = cwd / "proposals"
        if cur_v > 1 and proposals_dir.is_dir():
            for k in range(1, cur_v):
                if k in seen_versions:
                    continue
                p_k = proposals_dir / f"v{k}.md"
                if p_k.is_file():
                    try:
                        txt_k = p_k.read_text(encoding="utf-8")
                        if len(txt_k.strip()) >= 50:
                            versions.append({
                                "version": k,
                                "label": f"v{k}",
                                "kind": "reviewed",
                                "text": txt_k,
                                "created_at": p_k.stat().st_mtime,
                                "scores": None,
                                "apr_merit": apr_by_sha.get(text_sha256(txt_k)),
                                "readiness": None,
                                "blockers": [],
                                "changes": [],
                                "summary": f"工作区历史版本 proposals/v{k}.md",
                                "note": "",
                                "can_finalize": False,
                            })
                            seen_versions.add(k)
                    except Exception:
                        pass
        if cur_v not in seen_versions:
            rev = draft.get("review") or {}
            scores = {d["id"]: d.get("score") for d in (rev.get("dimensions") or [])}
            readiness = rev.get("readiness") or {}
            cur_text = draft.get("text", "")
            versions.append({
                "version": cur_v,
                "label": f"v{cur_v} (当前)",
                "kind": "current",
                "text": cur_text,
                "created_at": draft.get("updated_at"),
                "scores": scores if scores else None,
                "apr_merit": apr_by_sha.get(text_sha256(cur_text)),
                "dimensions": rev.get("dimensions") or [],
                "readiness": readiness.get("criteria"),
                "blockers": readiness.get("blockers") or [],
                "changes": [],
                "summary": rev.get("summary") or "",
                "next_question": rev.get("next_question") or "",
                "note": draft.get("note") or "",
                "preflight": rev.get("preflight"),
                "sources_count": len(rev.get("sources") or []),
                "can_finalize": bool(rev.get("can_finalize")),
            })

        versions.sort(key=lambda item: item["version"])
        for item in versions:
            item["rq_fidelity"] = self._cached_rq_fidelity(meta, item.get("text") or "")
        return versions

    def format_draft(self, cwd: Path, draft: dict[str, Any]) -> dict[str, Any]:
        from research_loop import proposal_judge as pj

        draft_id = draft["id"]
        meta = self._load_meta(cwd, draft_id)
        apr_by_sha = meta.get("apr_by_sha") or {}
        run_key = f"{cwd}::{draft_id}"
        with self._lock:
            run_info = dict(self._active_runs.get(run_key) or {})

        wf = draft.get("proposal_workflow") or {}
        wf_status = wf.get("status")
        review = draft.get("review") or {}
        # Never get stuck in running_round if the active worker has exited or workflow reached a terminal/paused state
        is_running = bool(run_info.get("running")) or (
            draft.get("status") in {"reviewing", "revising"} and wf_status == "running"
        )

        orig_text = meta.get("original_uploaded_text") or draft.get("original_text", "")
        cur_text = draft.get("text", "")
        cur_apr = apr_by_sha.get(text_sha256(cur_text)) or draft.get("apr_merit")
        base_apr = apr_by_sha.get(text_sha256(orig_text))
        phase = meta.get("phase") or ("phase_b_preregistration" if review else "phase_a_elevation")

        if is_running:
            ui_state = "running_round"
        elif draft.get("status") in {"finalized", "launched"} or meta.get("human_finalized"):
            ui_state = "finalized"
        elif draft.get("status") == "review_failed" or wf_status == "failed" or run_info.get("error"):
            ui_state = "error"
        elif (review or cur_apr) and (draft.get("version", 0) > 0 or bool(meta.get("elevation_reports"))):
            ui_state = "awaiting_confirmation"
        else:
            ui_state = "draft"

        original_rel = meta.get("original_file")
        original_path = (cwd / original_rel) if original_rel else None
        has_original_file = bool(original_path and original_path.is_file())
        original_ext = Path(draft.get("filename", "proposal.md")).suffix.lower()
        pdf_page_count = 0
        if has_original_file and original_ext == ".pdf" and original_path is not None:
            pdf_page_count = int(meta.get("pdf_page_count") or 0)
            if pdf_page_count <= 0:
                try:
                    import fitz
                    with fitz.open(original_path) as doc:
                        pdf_page_count = len(doc)
                    meta["pdf_page_count"] = pdf_page_count
                    self._save_meta(cwd, draft_id, meta)
                except Exception:
                    pdf_page_count = 0

        can_strict_finalize = bool(review.get("can_finalize")) and pj.ProposalJudge.ready(draft, review)
        versions = self._build_version_timeline(cwd, draft, meta)

        # Surface pending candidate revision when acceptance paused with needs_decision
        rev_cycle = draft.get("revision_cycle") or {}
        cand_text = rev_cycle.get("candidate") or ""
        pending_candidate = None
        if wf_status == "needs_decision" and cand_text and cand_text.strip() != cur_text.strip():
            cand_rev = rev_cycle.get("candidate_review") or {}
            cand_changes = []
            for ho in reversed(wf.get("handoffs") or []):
                if ho.get("stage") == "revision":
                    raw_ch = (ho.get("output") or {}).get("changes") or []
                    cand_changes = [
                        f"{c.get('id')}: {c.get('description')}" if isinstance(c, dict) else str(c)
                        for c in raw_ch
                    ]
                    break
            cand_apr = apr_by_sha.get(text_sha256(cand_text))
            cur_j_val = (cur_apr or {}).get("composite_j")
            cand_j_val = (cand_apr or {}).get("composite_j")
            cur_pri_val = (cur_apr or {}).get("conditional_priority")
            cand_pri_val = (cand_apr or {}).get("conditional_priority")
            apr_regressed = bool(
                (isinstance(cur_j_val, (int, float)) and isinstance(cand_j_val, (int, float)) and cand_j_val < cur_j_val - 0.02)
                or (isinstance(cur_pri_val, (int, float)) and isinstance(cand_pri_val, (int, float)) and cand_pri_val < cur_pri_val - 0.05)
            )
            pending_candidate = {
                "text": cand_text,
                "reason": wf.get("reason") or rev_cycle.get("reason") or "",
                "question": rev_cycle.get("question") or cand_rev.get("next_question") or "",
                "changes": cand_changes,
                "scores": {d["id"]: d.get("score") for d in (cand_rev.get("dimensions") or [])} if cand_rev else None,
                "blockers": ((cand_rev.get("readiness") or {}).get("blockers") or []) if cand_rev else [],
                "apr_merit": cand_apr,
                "apr_regressed": apr_regressed,
                "rq_fidelity": self._cached_rq_fidelity(meta, cand_text),
            }

        from research_loop import proposal_citations as pc

        lit_registry = self._load_lit_registry(cwd)
        citation_audit = pc.audit_proposal_citations(cur_text, sources=lit_registry)

        return {
            "id": draft_id,
            "cwd": str(cwd),
            "title": draft.get("title", "Untitled Proposal"),
            "filename": draft.get("filename", "proposal.md"),
            "original_ext": original_ext,
            "has_original_file": has_original_file,
            "pdf_page_count": pdf_page_count,
            "purpose": draft.get("purpose", "original_research"),
            "status": draft.get("status"),
            "ui_state": ui_state,
            "version": draft.get("version", 0),
            "updated_at": draft.get("updated_at"),
            "text": cur_text,
            "original_text": orig_text,
            "note": draft.get("note", ""),
            "search_terms": draft.get("search_terms", ""),
            "last_error": run_info.get("error") or draft.get("last_error"),
            "can_strict_finalize": can_strict_finalize,
            "finalization": draft.get("finalization") or meta.get("human_finalization"),
            "phase": phase,
            "apr_merit": cur_apr,
            "baseline_apr_merit": base_apr,
            "elevation_report": (meta.get("elevation_reports") or [None])[-1],
            "rq_contract": meta.get("rq_contract"),
            "rq_fidelity": self._cached_rq_fidelity(meta, cur_text),
            "phase_b_guard": meta.get("phase_b_guard"),
            "pending_candidate": pending_candidate,
            "citation_audit": citation_audit,
            "literature_sources": [
                {
                    "id": s.get("id"),
                    "canonical_id": s.get("canonical_id"),
                    "arxiv_id": s.get("arxiv_id"),
                    "doi": s.get("doi"),
                    "url": s.get("url"),
                    "title": s.get("title"),
                    "year": s.get("year"),
                    "provider": s.get("provider"),
                }
                for s in lit_registry[:40]
            ],
            "workflow": {
                "status": wf_status,
                "round": wf.get("round", 0),
                "next_stage": wf.get("next_stage"),
                "model_calls": wf.get("model_calls", 0),
                "max_model_calls": wf.get("max_model_calls", 28),
                "reason": wf.get("reason") or "",
                "stages": [{"stage": h["stage"], "round": h["round"]} for h in (wf.get("handoffs") or [])],
                "current_stage": run_info.get("current_stage") or wf.get("next_stage"),
                "started_at": run_info.get("started_at"),
            },
            "review": {
                "summary": review.get("summary") or "",
                "next_question": review.get("next_question") or "",
                "dimensions": review.get("dimensions") or [],
                "scores": {d["id"]: d.get("score") for d in (review.get("dimensions") or [])},
                "readiness": review.get("readiness"),
                "scientific_audit": review.get("scientific_audit"),
                "preflight": review.get("preflight"),
                "sources": [
                    {
                        "id": s.get("id"),
                        "title": s.get("title"),
                        "url": s.get("url"),
                        "year": s.get("year"),
                        "provider": s.get("provider"),
                    }
                    for s in (review.get("sources") or [])[:15]
                ],
                "can_finalize": can_strict_finalize,
            } if review else None,
            "versions": versions,
            "human_history": meta.get("human_history") or [],
            "handoff_summary": self._read_handoff_summary(cwd, draft_id),
        }

    def _read_handoff_summary(self, cwd: Path, draft_id: str) -> dict[str, Any] | None:
        try:
            from backend.handoff_contract import inspect_workspace_handoff
        except ImportError:
            backend_dir = str(Path(__file__).resolve().parents[1])
            if backend_dir not in sys.path:
                sys.path.insert(0, backend_dir)
            from handoff_contract import inspect_workspace_handoff
        return inspect_workspace_handoff(cwd, expected_draft_id=draft_id)

    def _schedule_background_apr_eval(self, cwd: Path, svc: Any, draft_id: str, text: str) -> None:
        raw = (text or "").strip()
        if len(raw) < 40:
            return
        sha = text_sha256(raw)
        meta = self._load_meta(cwd, draft_id)
        rq_rec = meta.get("rq_contract") if (meta.get("rq_contract") or {}).get("contract") else None
        need_fid = bool(rq_rec) and self._cached_rq_fidelity(meta, raw) is None
        if sha in (meta.get("apr_by_sha") or {}) and not need_fid:
            return
        inflight_key = f"{cwd}::{draft_id}::{sha}"
        with self._lock:
            if inflight_key in self._apr_inflight:
                return
            self._apr_inflight.add(inflight_key)

        def worker():
            try:
                if rq_rec:
                    # Externally synced / canonicalized versions also get an RQ-drift check against the anchor.
                    self._ensure_rq_fidelity(cwd, draft_id, raw, rq_rec)
                apr_res = self._ensure_apr_merit(cwd, draft_id, raw)
                if apr_res:
                    cur = svc.proposals.get(draft_id)
                    if text_sha256(cur.get("text", "")) == sha:
                        svc.proposals.change(draft_id, lambda s: s.__setitem__("apr_merit", apr_res))
            except Exception as exc:
                print(f"[proposal-service] Background APR eval failed for {draft_id}: {exc}", file=sys.stderr, flush=True)
            finally:
                with self._lock:
                    self._apr_inflight.discard(inflight_key)

        threading.Thread(target=worker, daemon=True).start()

    def _reconcile_external_workspace_edits(self, cwd: Path, svc: Any, requested_draft_id: str | None = None) -> None:
        """Bidirectional sync: detect proposal.md / proposals/v<N>.md written by the left chat Agent and import into SQLite."""
        prefix = f"{cwd}::"
        with self._lock:
            if any(k.startswith(prefix) and (v or {}).get("running") for k, v in self._active_runs.items()):
                return

        with self._sync_lock:
            drafts = svc.proposals.list()
            draft_ids = {row["id"] for row in drafts}
            proposal_md = cwd / "proposal.md"
            proposals_dir = cwd / "proposals"

            # Case 0: workspace has a chat-authored proposal.md but 0 drafts in SQLite yet
            if not drafts:
                if proposal_md.is_file():
                    try:
                        disk_text = proposal_md.read_text(encoding="utf-8").strip()
                    except Exception:
                        disk_text = ""
                    if len(disk_text) >= 50:
                        seed_path = proposals_dir / "v0.md" if (proposals_dir / "v0.md").is_file() else proposal_md
                        try:
                            seed_bytes = seed_path.read_bytes()
                            seed_text = seed_bytes.decode("utf-8", errors="replace").strip()
                            heading = next((ln.lstrip("#").strip() for ln in seed_text.splitlines() if ln.strip().startswith("#")), "")
                            title = heading[:120] or cwd.name
                            created = self.create_proposal({
                                "cwd": str(cwd),
                                "filename": "proposal.md",
                                "title": title,
                                "content_base64": base64.b64encode(seed_bytes).decode("ascii"),
                                "purpose": "original_research",
                            })
                            drafts = svc.proposals.list()
                            draft_ids = {row["id"] for row in drafts}
                            requested_draft_id = created["id"]
                        except Exception:
                            return
                else:
                    return

            # Identify which draft currently owns <cwd>/proposal.md
            active_info_path = cwd / ".proposal-ui" / "active_draft.json"
            active_info: dict[str, Any] = {}
            if active_info_path.is_file():
                try:
                    loaded_info = json.loads(active_info_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_info, dict):
                        active_info = loaded_info
                except Exception:
                    active_info = {}

            target_id: str | None = None
            if active_info.get("draft_id") in draft_ids:
                target_id = active_info["draft_id"]
            if not target_id:
                for ref_name in ("execution-protocol.json", "proposal_finalization.json"):
                    ref_path = cwd / ref_name
                    if ref_path.is_file():
                        try:
                            ref_obj = json.loads(ref_path.read_text(encoding="utf-8"))
                            cand_id = ref_obj.get("draft_id")
                            if cand_id in draft_ids:
                                target_id = cand_id
                                break
                        except Exception:
                            pass
            if not target_id:
                if len(drafts) == 1:
                    target_id = drafts[0]["id"]
                elif requested_draft_id in draft_ids:
                    target_id = requested_draft_id
                else:
                    return

            draft = svc.proposals.get(target_id)
            cur_v = int(draft.get("version") or 0)
            cur_text = draft.get("text") or ""
            cur_sha = text_sha256(cur_text)
            last_synced_sha = active_info.get("last_synced_sha256") if active_info.get("draft_id") == target_id else None

            # Collect any proposals/v<N>.md files with N > cur_v
            higher_files: list[tuple[int, Path, str]] = []
            if proposals_dir.is_dir():
                for p in proposals_dir.iterdir():
                    if not p.is_file():
                        continue
                    m = re.fullmatch(r"v(\d+)\.md", p.name)
                    if not m:
                        continue
                    vnum = int(m.group(1))
                    if vnum > cur_v:
                        try:
                            txt = p.read_text(encoding="utf-8").strip()
                            if len(txt) >= 50:
                                higher_files.append((vnum, p, txt))
                        except Exception:
                            pass
            higher_files.sort(key=lambda item: item[0])

            disk_text = ""
            disk_sha = ""
            if proposal_md.is_file():
                try:
                    disk_text = proposal_md.read_text(encoding="utf-8").strip()
                    if len(disk_text) >= 50:
                        disk_sha = text_sha256(disk_text)
                except Exception:
                    disk_text = ""

            proposal_md_changed = bool(
                disk_sha
                and disk_sha != cur_sha
                and (last_synced_sha is None or disk_sha != last_synced_sha)
            )

            if not higher_files and not proposal_md_changed:
                # Initialize active_draft.json if absent so future edits are tracked cleanly
                if not active_info_path.is_file():
                    try:
                        active_info_path.parent.mkdir(parents=True, exist_ok=True)
                        active_info_path.write_text(
                            json.dumps(
                                {"draft_id": target_id, "last_synced_sha256": cur_sha, "version": cur_v, "updated_at": time.time()},
                                ensure_ascii=False,
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass
                return

            new_versions: list[tuple[int, str, str, float]] = []
            max_v = cur_v
            for vnum, p, txt in higher_files:
                try:
                    mtime = p.stat().st_mtime
                except Exception:
                    mtime = time.time()
                new_versions.append((vnum, txt, f"proposals/{p.name}", mtime))
                max_v = max(max_v, vnum)

            # Check whether proposal.md itself is newer/different from the highest imported v<N>.md
            if disk_sha and (not new_versions or text_sha256(new_versions[-1][1]) != disk_sha):
                if disk_sha != cur_sha:
                    next_v = max_v + 1
                    try:
                        proposals_dir.mkdir(parents=True, exist_ok=True)
                        (proposals_dir / f"v{next_v}.md").write_text(disk_text, encoding="utf-8")
                    except Exception:
                        pass
                    try:
                        mtime = proposal_md.stat().st_mtime
                    except Exception:
                        mtime = time.time()
                    new_versions.append((next_v, disk_text, "proposal.md", mtime))
                    max_v = next_v

            if not new_versions:
                return

            latest_v, latest_text, latest_src, latest_mtime = new_versions[-1]
            # Hard Guard C on externally synced chat edits: auto-deduplicate & renumber citations if malformed
            from research_loop import proposal_citations as pc

            lit_reg = self._load_lit_registry(cwd)
            pre_audit = pc.audit_proposal_citations(latest_text, sources=lit_reg)
            if not pre_audit.get("ok"):
                canon_text, canon_rep = pc.canonicalize_proposal_citations(
                    latest_text,
                    sources=lit_reg,
                    cache_path=cwd / ".proposal-ui" / "citation_resolve_cache.json",
                    allow_online_resolve=True,
                )
                if canon_text.strip() and canon_text.strip() != latest_text.strip():
                    latest_text = canon_text
                    new_versions[-1] = (latest_v, latest_text, latest_src, latest_mtime)
                    try:
                        proposal_md.write_text(latest_text, encoding="utf-8")
                        (proposals_dir / f"v{latest_v}.md").write_text(latest_text, encoding="utf-8")
                    except Exception:
                        pass
                    print(
                        f"[proposal-service] Canonicalized citations on external sync v{latest_v}: merged={len(canon_rep.get('merged_duplicates') or [])}, refs={canon_rep.get('reference_count')}",
                        file=sys.stderr,
                        flush=True,
                    )
            latest_sha = text_sha256(latest_text)
            meta = self._load_meta(cwd, target_id)
            if not meta.get("original_uploaded_text"):
                v0_file = proposals_dir / "v0.md"
                if v0_file.is_file():
                    try:
                        meta["original_uploaded_text"] = v0_file.read_text(encoding="utf-8")
                    except Exception:
                        meta["original_uploaded_text"] = draft.get("original_text", "")
                else:
                    meta["original_uploaded_text"] = draft.get("original_text", "")

            apr_cached = (meta.get("apr_by_sha") or {}).get(latest_sha)

            def apply_external_sync(state):
                hist = list(state.get("history") or [])
                existing_vs = {h.get("version") for h in hist if isinstance(h, dict)}
                # Preserve current version in history before jumping ahead if it wasn't recorded yet
                if cur_v > 0 and cur_v not in existing_vs and cur_text.strip():
                    hist.append({
                        "version": cur_v,
                        "text": cur_text,
                        "note": state.get("note") or "",
                        "summary": (state.get("review") or {}).get("summary") or f"v{cur_v}",
                        "next_question": "",
                        "review": state.get("review"),
                        "reviewed_at": state.get("updated_at") or time.time(),
                        "changes": [],
                    })
                    existing_vs.add(cur_v)
                for vnum, txt, src_label, mtime in new_versions:
                    if vnum in existing_vs:
                        hist = [h for h in hist if not (isinstance(h, dict) and h.get("version") == vnum)]
                    hist.append({
                        "version": vnum,
                        "text": txt,
                        "note": f"已自动同步左侧对话写入的 {src_label}",
                        "summary": f"左侧对话迭代已同步至 v{vnum}（来源：{src_label}）",
                        "next_question": "",
                        "review": None,
                        "reviewed_at": mtime,
                        "changes": [f"chat_iteration: 左侧对话写入 {src_label}"],
                    })
                    existing_vs.add(vnum)
                state["history"] = hist
                state["text"] = latest_text
                state["version"] = latest_v
                state["updated_at"] = latest_mtime
                state["note"] = f"已自动同步左侧对话迭代的 v{latest_v}（来源：{latest_src}）"
                state["status"] = "reviewed"
                state["finalization"] = None
                state["last_error"] = None
                if apr_cached:
                    state["apr_merit"] = apr_cached
                else:
                    state["apr_merit"] = None
                if state.get("revision_cycle"):
                    state["revision_cycle"].pop("candidate", None)
                    state["revision_cycle"].pop("candidate_review", None)
                    state["revision_cycle"]["status"] = "paused"
                wf = state.get("proposal_workflow") or {}
                wf.update(
                    status="paused",
                    next_stage=None,
                    reason=f"检测到左侧对话已迭代至 v{latest_v}（{latest_src}），右侧 Proposal 面板已自动同步。",
                )
                state["proposal_workflow"] = wf

            svc.proposals.change(target_id, apply_external_sync)
            meta.pop("human_finalized", None)
            meta.setdefault("human_history", []).append({
                "action": "external_workspace_sync",
                "versions_imported": [v for v, _, _, _ in new_versions],
                "latest_version": latest_v,
                "source": latest_src,
                "at": time.time(),
            })
            self._save_meta(cwd, target_id, meta)
            try:
                active_info_path.parent.mkdir(parents=True, exist_ok=True)
                active_info_path.write_text(
                    json.dumps(
                        {"draft_id": target_id, "last_synced_sha256": latest_sha, "version": latest_v, "updated_at": time.time()},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass
            print(
                f"[proposal-service] Auto-synced external workspace edit for {cwd.name} ({target_id}): v{cur_v} -> v{latest_v} ({latest_src})",
                file=sys.stderr,
                flush=True,
            )
            if not apr_cached:
                self._schedule_background_apr_eval(cwd, svc, target_id, latest_text)

    def list_proposals(self, raw_cwd: str) -> dict[str, Any]:
        cwd, svc = self.get_service(raw_cwd)
        self._reconcile_external_workspace_edits(cwd, svc)
        items = []
        for row in svc.proposals.list():
            draft = svc.proposals.get(row["id"])
            formatted = self.format_draft(cwd, draft)
            items.append({
                "id": formatted["id"],
                "title": formatted["title"],
                "filename": formatted["filename"],
                "original_ext": formatted["original_ext"],
                "ui_state": formatted["ui_state"],
                "version": formatted["version"],
                "updated_at": formatted["updated_at"],
                "scores": (formatted["review"] or {}).get("scores") if formatted["review"] else None,
                "versions_count": len(formatted["versions"]),
            })
        return {"cwd": str(cwd), "proposals": items}

    def create_proposal(self, body: dict[str, Any]) -> dict[str, Any]:
        cwd, svc = self.get_service(body.get("cwd", ""))
        filename = str(body.get("filename") or "proposal.md").replace("\\", "/").split("/")[-1]
        if body.get("existing_path"):
            src = Path(body["existing_path"]).expanduser()
            if not src.is_absolute():
                src = (cwd / src).resolve()
            else:
                src = src.resolve()
            if not src.is_file():
                raise ValueError(f"File not found: {body['existing_path']}")
            filename = src.name
            raw_bytes = src.read_bytes()
            content_b64 = base64.b64encode(raw_bytes).decode("ascii")
        else:
            content_b64 = str(body.get("content_base64") or "")
            raw_bytes = base64.b64decode(content_b64, validate=True)

        purpose = body.get("purpose") or "original_research"
        model = body.get("model") or "claude-sonnet-5-5"
        title = str(body.get("title") or Path(filename).stem).strip() or Path(filename).stem

        created = svc.proposals.create(
            {
                "title": title,
                "filename": filename,
                "content_base64": content_b64,
                "purpose": purpose,
                "config": {
                    "executor": "pi",
                    "provider": "calmabacus-claude",
                    "model_id": model,
                    "paper_workflow": "journal",
                    "max_rounds": 2,
                    "min_rounds": 1,
                    "compile_pdf": True,
                },
            },
            enhance=True,
        )
        draft_id = created["id"]
        ext = Path(filename).suffix.lower() or ".md"
        meta_dir = self._meta_dir(cwd, draft_id)
        orig_file = meta_dir / f"original{ext}"
        orig_file.write_bytes(raw_bytes)

        draft = svc.proposals.get(draft_id)
        meta = {
            "created_at": time.time(),
            "phase": "phase_a_elevation",
            "original_file": str(orig_file.relative_to(cwd)),
            "original_filename": filename,
            "original_uploaded_text": draft.get("original_text", ""),
            "apr_by_sha": {},
            "elevation_reports": [],
            "human_history": [],
        }
        self._save_meta(cwd, draft_id, meta)
        self._sync_workspace_files(cwd, draft)
        return self.format_draft(cwd, draft)

    def get_proposal(self, raw_cwd: str, draft_id: str) -> dict[str, Any]:
        cwd, svc = self.get_service(raw_cwd)
        self._reconcile_external_workspace_edits(cwd, svc, draft_id)
        draft = svc.proposals.get(draft_id)
        return self.format_draft(cwd, draft)

    def get_original_file(self, raw_cwd: str, draft_id: str) -> tuple[Path, str]:
        cwd, svc = self.get_service(raw_cwd)
        draft = svc.proposals.get(draft_id)
        meta = self._load_meta(cwd, draft_id)
        rel = meta.get("original_file")
        if rel:
            path = (cwd / rel).resolve()
            if path.is_file():
                return path, draft.get("filename", path.name)
        # Fallback: write original_text into cache file for legacy drafts (like loop-002)
        meta_dir = self._meta_dir(cwd, draft_id)
        fallback = meta_dir / "original.md"
        if not fallback.is_file():
            fallback.write_text(draft.get("original_text", ""), encoding="utf-8")
        return fallback, draft.get("filename", "proposal.md")

    def render_pdf_page_png(self, raw_cwd: str, draft_id: str, page_number: int) -> bytes:
        file_path, _ = self.get_original_file(raw_cwd, draft_id)
        if file_path.suffix.lower() != ".pdf":
            raise ValueError("Original file is not a PDF.")
        import fitz
        with fitz.open(file_path) as doc:
            idx = page_number - 1
            if idx < 0 or idx >= len(doc):
                raise ValueError(f"Page {page_number} out of range (1..{len(doc)}).")
            pix = doc[idx].get_pixmap(dpi=150)
            return pix.tobytes("png")

    def _run_single_round_worker(
        self,
        cwd: Path,
        svc: Any,
        draft_id: str,
        *,
        note: str,
        search_terms: str,
        start_fresh: bool,
    ) -> None:
        from research_loop import proposal_workflow as pw

        run_key = f"{cwd}::{draft_id}"
        judge = svc.proposals
        try:
            draft = judge.get(draft_id)
            wf = draft.get("proposal_workflow") or {}
            can_resume_paused = (
                not start_fresh
                and wf.get("status") in {"paused", "failed"}
                and wf.get("next_stage") in {"candidates", "discussion", "revision", "acceptance", "measured_acceptance", "literature", "evidence_design"}
            )

            if can_resume_paused:
                def prep_resume(state):
                    state["note"] = note
                    if search_terms:
                        state["search_terms"] = search_terms
                    state["proposal_workflow"]["status"] = "running"
                    state["proposal_workflow"]["reason"] = ""
                    state["status"] = "reviewing"
                    state["last_error"] = None
                draft = judge.change(draft_id, prep_resume)
            else:
                def prep_start(state):
                    state.update(
                        note=note,
                        search_terms=search_terms or state.get("search_terms", ""),
                        status="reviewing",
                        version=state["version"] + 1,
                        finalization=None,
                        last_error=None,
                        revision_cycle={"status": "running", "rounds": 0, "first_version": state["version"] + 1},
                        proposal_workflow=pw.new_cycle(stepwise=True),
                    )
                    # Keep max_model_calls generous for multi-round interactive sessions
                    state["proposal_workflow"]["max_model_calls"] = 48
                draft = judge.change(draft_id, prep_start)

            target_round = (draft.get("proposal_workflow") or {}).get("round", 1)

            # 0. Ensure unmodified APR baseline merit is scored & attached BEFORE candidates/revision
            with self._lock:
                self._active_runs[run_key] = {
                    "running": True,
                    "current_stage": "apr_baseline",
                    "started_at": self._active_runs.get(run_key, {}).get("started_at", time.time()),
                    "error": None,
                }
            from research_loop import proposal_apr_elevation as pae

            pre_phase_b_text = draft.get("text", "")
            meta_cur = self._load_meta(cwd, draft_id)
            orig_uploaded = meta_cur.get("original_uploaded_text") or draft.get("original_text", "")
            if orig_uploaded and orig_uploaded.strip() != pre_phase_b_text.strip():
                self._ensure_apr_merit(cwd, draft_id, orig_uploaded)
            apr_cur = self._ensure_apr_merit(cwd, draft_id, pre_phase_b_text)
            pre_j = pae.composite_apr_score(apr_cur)
            pre_pri = float((apr_cur or {}).get("conditional_priority") or 0.0)
            if apr_cur:
                def attach_apr(state):
                    state["apr_merit"] = apr_cur
                draft = judge.change(draft_id, attach_apr)

            # Execute sub-stages sequentially until ONE full round finishes (`acceptance` or terminal outcome)
            max_stages = 12
            for _ in range(max_stages):
                draft = judge.get(draft_id)
                wf = draft.get("proposal_workflow") or {}
                stage = wf.get("next_stage")
                if not stage:
                    break
                with self._lock:
                    self._active_runs[run_key] = {
                        "running": True,
                        "current_stage": stage,
                        "started_at": self._active_runs.get(run_key, {}).get("started_at", time.time()),
                        "error": None,
                    }
                # Ensure running status before execute_stage
                if wf.get("status") == "paused":
                    def mark_running(state):
                        state["proposal_workflow"]["status"] = "running"
                        state["status"] = "reviewing"
                    draft = judge.change(draft_id, mark_running)

                # Execute stage with 1 automatic retry on transient ValueError (matching proposal_workflow.run)
                for attempt in range(2):
                    try:
                        draft = pw.execute_stage(judge, draft)
                        break
                    except ValueError as err:
                        if attempt == 1:
                            raise
                        print(f"[proposal-service] Stage {stage} ValueError retry: {err}", file=sys.stderr, flush=True)
                        draft = judge.get(draft_id)

                wf_after = draft.get("proposal_workflow") or {}
                status_after = wf_after.get("status")
                # Sync files after review/revision stages so Explorer stays live
                self._sync_workspace_files(cwd, draft)

                # Stop right after acceptance (or measured_acceptance) or any terminal outcome!
                if status_after not in {"running", "paused"}:
                    break
                if stage in {"acceptance", "measured_acceptance"}:
                    # If measured_acceptance is queued right after acceptance, run it too before pausing
                    if stage == "acceptance" and wf_after.get("next_stage") == "measured_acceptance":
                        continue
                    # Pause cleanly for human confirmation!
                    def pause_for_human(state):
                        state["proposal_workflow"]["status"] = "paused"
                        state["proposal_workflow"]["reason"] = f"Round {target_round} 修订与独立评分已完成，等待人类确认。"
                        state["status"] = "reviewed"
                    draft = judge.change(draft_id, pause_for_human)
                    self._sync_workspace_files(cwd, draft)
                    break

            # Post-round unmodified APR merit evaluation + Monotonic APR Non-Regression Gate + Protocol-Layer Sync
            draft = judge.get(draft_id)
            with self._lock:
                self._active_runs[run_key] = {
                    "running": True,
                    "current_stage": "apr_review",
                    "started_at": self._active_runs.get(run_key, {}).get("started_at", time.time()),
                    "error": None,
                }
            post_text = draft.get("text", "")
            apr_post = self._ensure_apr_merit(cwd, draft_id, post_text)
            post_j = pae.composite_apr_score(apr_post)
            post_pri = float((apr_post or {}).get("conditional_priority") or 0.0)

            cand_text = ((draft.get("revision_cycle") or {}).get("candidate") or "").strip()
            apr_cand = None
            if cand_text and cand_text != post_text.strip():
                apr_cand = self._ensure_apr_merit(cwd, draft_id, cand_text)

            # Collect Phase B revision descriptions for execution-protocol.json
            phase_b_changes: list[str] = []
            for ho in reversed((draft.get("proposal_workflow") or {}).get("handoffs") or []):
                if ho.get("stage") == "revision":
                    raw_ch = (ho.get("output") or {}).get("changes") or []
                    phase_b_changes = [
                        f"{c.get('id')}: {c.get('description')}" if isinstance(c, dict) else str(c)
                        for c in raw_ch
                    ]
                    break

            apr_protected = False
            candidate_regressed = False
            guard_msg = ""

            # Gate 1: If Phase B mutated proposal.md AND regressed APR, automatically freeze/restore high-scoring proposal.md!
            if (
                apr_cur
                and apr_post
                and post_text.strip() != pre_phase_b_text.strip()
                and (post_j < pre_j - 0.02 or post_pri < pre_pri - 0.05)
            ):
                apr_protected = True
                candidate_regressed = True
                guard_msg = (
                    f"Phase B 预注册细则已写入 execution-protocol.json；检测到候选正文使 APR 回落"
                    f"（J {pre_j:.2f}→{post_j:.2f}, Priority {pre_pri:.2f}→{post_pri:.2f}），"
                    f"APR 单调保护门禁已自动保留高分 proposal.md（候选正文仅作可选预览）。"
                )
                regressed_review = draft.get("review")

                def protect_proposal_md(state):
                    state["text"] = pre_phase_b_text
                    state["apr_merit"] = apr_cur
                    state["status"] = "reviewed"
                    rc = state.get("revision_cycle") or {}
                    rc.update(status="needs_decision", reason=guard_msg, candidate=post_text, candidate_review=regressed_review)
                    state["revision_cycle"] = rc
                    wf_s = state.get("proposal_workflow") or {}
                    wf_s.update(status="needs_decision", reason=guard_msg)
                    state["proposal_workflow"] = wf_s

                draft = judge.change(draft_id, protect_proposal_md)
                self._sync_workspace_files(cwd, draft)
            else:
                if apr_post:
                    judge.change(draft_id, lambda s: s.__setitem__("apr_merit", apr_post))
                if apr_cur and apr_cand:
                    cand_j = pae.composite_apr_score(apr_cand)
                    cand_pri = float((apr_cand or {}).get("conditional_priority") or 0.0)
                    if cand_j < pre_j - 0.02 or cand_pri < pre_pri - 0.05:
                        apr_protected = True
                        candidate_regressed = True
                        guard_msg = (
                            f"Phase B 预注册细则已写入 execution-protocol.json；候选正文会拉低 APR"
                            f"（J {pre_j:.2f}→{cand_j:.2f}, Priority {pre_pri:.2f}→{cand_pri:.2f}），"
                            f"已默认保留高分 proposal.md，无需强行采纳正文改动。"
                        )
                if not guard_msg:
                    guard_msg = "Phase B 预注册审计与控制细则已同步至 execution-protocol.json，且 proposal.md 保持 APR 非回落。"

            # Always distill Phase B rigor into decoupled <cwd>/execution-protocol.json (scoped strictly to draft_id!)
            proto_path = cwd / "execution-protocol.json"
            existing_proto: dict[str, Any] = {}
            if proto_path.is_file():
                try:
                    loaded_pb = json.loads(proto_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_pb, dict) and loaded_pb.get("draft_id") == draft_id:
                        existing_proto = loaded_pb
                except Exception:
                    existing_proto = {}
            draft = judge.get(draft_id)
            cand_rev_obj = (draft.get("revision_cycle") or {}).get("candidate_review")
            merged_proto = pae.merge_phase_b_into_execution_protocol(
                existing_proto,
                draft_id=draft_id,
                proposal_version=draft.get("version", 0),
                proposal_sha256=text_sha256(draft.get("text", "")),
                phase_b_review=draft.get("review"),
                candidate_review=cand_rev_obj if isinstance(cand_rev_obj, dict) else None,
                phase_b_changes=phase_b_changes,
                apr_protected=apr_protected,
            )
            proto_path.write_text(json.dumps(merged_proto, ensure_ascii=False, indent=2), encoding="utf-8")

            pb_sec = merged_proto.get("phase_b_preregistration") or {}
            meta_pb = self._load_meta(cwd, draft_id)
            meta_pb["execution_protocol"] = merged_proto
            meta_pb["phase_b_guard"] = {
                "at": time.time(),
                "apr_protected": apr_protected,
                "candidate_regressed": candidate_regressed,
                "pre_j": pre_j,
                "post_j": pae.composite_apr_score(apr_cand) if apr_cand else post_j,
                "pre_priority": pre_pri,
                "post_priority": float((apr_cand or apr_post or {}).get("conditional_priority") or 0.0),
                "protocol_path": str(proto_path),
                "protocol_claims_count": len(pb_sec.get("claim_verification_matrix") or []),
                "protocol_checks_count": len((pb_sec.get("preflight_plan") or {}).get("checks") or []),
                "protocol_blockers_count": len(pb_sec.get("open_blockers") or []),
                "message": guard_msg,
            }
            self._save_meta(cwd, draft_id, meta_pb)

            with self._lock:
                self._active_runs[run_key] = {"running": False, "current_stage": None, "error": None}
        except Exception as exc:
            err_msg = str(exc)[:700]
            print(f"[proposal-service] Round worker error for {draft_id}: {err_msg}", file=sys.stderr, flush=True)
            try:
                def mark_err(state):
                    state["last_error"] = err_msg
                    if state.get("proposal_workflow"):
                        state["proposal_workflow"]["status"] = "failed"
                        state["proposal_workflow"]["reason"] = err_msg
                    state["status"] = "reviewed" if state.get("review") else "review_failed"
                judge.change(draft_id, mark_err)
            except Exception:
                pass
            with self._lock:
                self._active_runs[run_key] = {"running": False, "current_stage": None, "error": err_msg}

    def _run_phase_a_elevation_worker(
        self,
        cwd: Path,
        svc: Any,
        draft_id: str,
        *,
        note: str,
        search_terms: str,
    ) -> None:
        """Phase A: APR-driven unlocked elevation (Mechanism Audit + Conceptual Delta + Dual Orthogonal Candidates + Monotonic Hill-Climbing)."""
        from research_loop import proposal_apr_elevation as pae
        from research_loop import proposal_judge as pj

        run_key = f"{cwd}::{draft_id}"
        judge = svc.proposals

        def set_stage(stage: str) -> None:
            with self._lock:
                self._active_runs[run_key] = {
                    "running": True,
                    "current_stage": stage,
                    "started_at": self._active_runs.get(run_key, {}).get("started_at", time.time()),
                    "error": None,
                }

        try:
            draft = judge.get(draft_id)
            meta = self._load_meta(cwd, draft_id)
            round_num = len(meta.get("elevation_reports") or []) + 1
            if search_terms:
                judge.change(draft_id, lambda s: s.update(search_terms=search_terms))
                draft = judge.get(draft_id)

            # 1. Baseline unmodified APR merit + 4-dim review
            set_stage("apr_baseline")
            orig_uploaded = meta.get("original_uploaded_text") or draft.get("original_text", "")
            cur_text = draft.get("text", "")
            if orig_uploaded and orig_uploaded.strip() != cur_text.strip():
                self._ensure_apr_merit(cwd, draft_id, orig_uploaded)
            apr_cur = self._ensure_apr_merit(cwd, draft_id, cur_text)
            prev_j = pae.composite_apr_score(apr_cur)
            if apr_cur:
                judge.change(draft_id, lambda s: s.__setitem__("apr_merit", apr_cur))

            # 1.5 Hard Guard D: RQ fidelity contract anchored on the ORIGINAL upload (not the drifting current version)
            set_stage("rq_contract")
            anchor_text = (orig_uploaded or "").strip()
            rq_rec = self._ensure_rq_contract(cwd, draft_id)
            rq_contract = (rq_rec or {}).get("contract")
            cur_fid = self._ensure_rq_fidelity(cwd, draft_id, cur_text, rq_rec) if rq_contract else None
            prev_sel = pae.fidelity_adjusted_score(prev_j, cur_fid)

            # 2. Multi-query resilient literature search + persistent canonical workspace registry
            set_stage("literature")
            eff_terms = search_terms or draft.get("search_terms", "")
            try:
                raw_sources, search_meta = pj.literature_search(eff_terms, cur_text)
            except Exception as lit_exc:
                print(f"[proposal-service] PhaseA literature_search warning: {lit_exc}", file=sys.stderr, flush=True)
                raw_sources, search_meta = [], {"status": "no_evidence", "queries": [], "notes": [str(lit_exc)[:200]]}
            sources = self._merge_lit_registry(cwd, raw_sources, search_meta)

            # 2.5 Detect and persist live local hardware/software/API capabilities so Phase A stays 100% locally executable
            env_caps = pae.detect_workspace_capabilities(cwd)
            try:
                (cwd / "workspace-capabilities.json").write_text(json.dumps(env_caps, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass

            # 3. Mechanism & Trust-Boundary Stress-Test + Structural Conceptual Delta Audit (grounded in local env_caps)
            set_stage("mechanism_audit")
            audit = pae.run_mechanism_audit_and_delta(
                self._llm_call,
                proposal_text=cur_text,
                apr_merit=apr_cur,
                literature_sources=sources,
                environment_capabilities=env_caps,
                human_note=note,
                model=APR_MERIT_MODEL,
                rq_contract=rq_contract,
                original_text=anchor_text,
            )
            # Resilience fallback: if initial retrieval got 0 sources, retry with audit-recommended queries
            if not raw_sources and audit.get("recommended_search_queries"):
                rec_terms = "\n".join(str(q) for q in audit["recommended_search_queries"][:3])
                try:
                    sources2, search_meta2 = pj.literature_search(rec_terms, cur_text)
                    if sources2:
                        search_meta = search_meta2
                        sources = self._merge_lit_registry(cwd, sources2, search_meta2)
                except Exception:
                    pass

            # 4. Generate 2 orthogonal Phase A candidates in parallel (Mechanism Hardened vs Conceptual Elevation)
            set_stage("candidates_ab")
            from research_loop import proposal_citations as pc

            strategies = ["mechanism_hardened", "conceptual_elevation"]
            candidates: list[dict[str, Any]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                futs = {
                    pool.submit(
                        pae.generate_elevation_candidate,
                        self._llm_call,
                        strategy=strat,
                        proposal_text=cur_text,
                        apr_merit=apr_cur,
                        audit=audit,
                        literature_sources=sources,
                        environment_capabilities=env_caps,
                        human_note=note,
                        model=APR_MERIT_MODEL,
                        polish_model="claude-sonnet-5-5",
                        rq_contract=rq_contract,
                        original_text=anchor_text,
                    ): strat
                    for strat in strategies
                }
                for fut in concurrent.futures.as_completed(futs):
                    strat = futs[fut]
                    try:
                        cand_obj = fut.result()
                        # Enforce Hard Guard C with persistent registry + cached online arXiv resolution
                        c_md, c_rep = pc.canonicalize_proposal_citations(
                            cand_obj["proposal_md"],
                            sources=sources,
                            cache_path=cwd / ".proposal-ui" / "citation_resolve_cache.json",
                            allow_online_resolve=True,
                        )
                        cand_obj["proposal_md"] = c_md
                        cand_obj["citation_report"] = c_rep
                        candidates.append(cand_obj)
                    except Exception as c_exc:
                        print(f"[proposal-service] PhaseA candidate {strat} failed: {c_exc}", file=sys.stderr, flush=True)

            if not candidates:
                raise RuntimeError("Phase A failed to generate any valid elevation candidates.")

            # 5. Score BOTH candidates with UNMODIFIED APR proposal-review (outcome_screen + 6-dim merit + 4-dim review)
            #    and, in parallel, judge RQ fidelity against the contract (Hard Guard D).
            set_stage("apr_candidates_score")
            scored_candidates: list[dict[str, Any]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = {
                    pool.submit(self._ensure_apr_merit, cwd, draft_id, cand["proposal_md"]): cand
                    for cand in candidates
                }
                fid_futs = {
                    cand["strategy"]: pool.submit(self._ensure_rq_fidelity, cwd, draft_id, cand["proposal_md"], rq_rec)
                    for cand in candidates
                } if rq_contract else {}
                for fut in concurrent.futures.as_completed(futs):
                    cand = futs[fut]
                    apr_res = fut.result()
                    cand_j = pae.composite_apr_score(apr_res)
                    scored_candidates.append({**cand, "apr_merit": apr_res, "composite_j": cand_j})
                for cand in scored_candidates:
                    fid = fid_futs[cand["strategy"]].result() if cand["strategy"] in fid_futs else None
                    gate_ok = True if not rq_contract else bool(fid and fid.get("gate_passed"))
                    cand["rq_fidelity"] = fid
                    cand["rq_gate_passed"] = gate_ok
                    cand["selection_score"] = pae.fidelity_adjusted_score(cand["composite_j"], fid)

            # Selection: only RQ-faithful candidates are eligible; rank by fidelity-adjusted J, compare against
            # the CURRENT version's fidelity-adjusted J (so a candidate that repairs earlier drift can win).
            scored_candidates.sort(key=lambda c: (c["rq_gate_passed"], c["selection_score"]), reverse=True)
            winner = scored_candidates[0]
            winner_j = winner["composite_j"]
            rq_blocked = bool(rq_contract) and not winner["rq_gate_passed"]
            rolled_back = rq_blocked or winner["selection_score"] <= prev_sel

            comparison_rows = [
                {
                    "strategy": c["strategy"],
                    "title": c.get("title") or "",
                    "composite_j": c["composite_j"],
                    "holistic": ((c.get("apr_merit") or {}).get("seats") or {}).get("holistic"),
                    "chair": ((c.get("apr_merit") or {}).get("seats") or {}).get("chair"),
                    "conditional_priority": (c.get("apr_merit") or {}).get("conditional_priority"),
                    "review4_mean": ((c.get("apr_merit") or {}).get("review_4dim") or {}).get("mean"),
                    "axes": (c.get("apr_merit") or {}).get("axes") or {},
                    "outcome_screen_removed": ((c.get("apr_merit") or {}).get("outcome_screen") or {}).get("excluded_count", 0),
                    "architectural_moves": c.get("architectural_moves") or [],
                    "resolved_ticket_ids": c.get("resolved_ticket_ids") or [],
                    "words": c.get("words") or 0,
                    "is_winner": c["strategy"] == winner["strategy"],
                    "selection_score": c.get("selection_score"),
                    "rq_gate_passed": c.get("rq_gate_passed"),
                    "rq_fidelity": c.get("rq_fidelity"),
                }
                for c in scored_candidates
            ]

            report = {
                "round": round_num,
                "at": time.time(),
                "prev_j": prev_j,
                "winner_strategy": winner["strategy"],
                "winner_j": winner_j,
                "delta_j": round(winner_j - prev_j, 4),
                "rolled_back": rolled_back,
                "rq_guard": {
                    "enabled": bool(rq_contract),
                    "contract_status": (rq_rec or {}).get("status"),
                    "contract_fingerprint": (rq_rec or {}).get("fingerprint"),
                    "current_fidelity": cur_fid,
                    "prev_selection_score": prev_sel,
                    "winner_selection_score": winner.get("selection_score"),
                    "blocked_by_rq_gate": rq_blocked,
                },
                "sources_count": len(sources),
                "search_status": search_meta.get("status"),
                "candidates": comparison_rows,
                "audit": {
                    "apr_objection_tickets": audit.get("apr_objection_tickets") or [],
                    "trust_boundary_audit": audit.get("trust_boundary_audit") or [],
                    "conceptual_delta_table": audit.get("conceptual_delta_table") or [],
                    "reach_strategy": audit.get("reach_strategy") or {},
                    "rq_drift_findings": audit.get("rq_drift_findings") or [],
                },
            }

            meta = self._load_meta(cwd, draft_id)
            meta.setdefault("elevation_reports", []).append(report)
            meta["phase"] = "phase_a_elevation"
            self._save_meta(cwd, draft_id, meta)

            # Save literature JSON
            try:
                (cwd / "proposal-literature.json").write_text(
                    json.dumps({"sources": sources, "search": search_meta}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass

            if not rolled_back:
                # Commit winning elevated proposal (Dual-Artifact: proposal.md + execution-protocol.json)
                win_text = winner["proposal_md"]
                win_apr = winner["apr_merit"]
                win_moves = winner.get("architectural_moves") or []
                win_title = winner.get("title") or draft.get("title", "Untitled Proposal")
                summary_line = (
                    f"Phase A 升维 Round {round_num} 胜出（{winner['strategy']}）："
                    f"J {prev_j:.2f} → {winner_j:.2f}（+{winner_j - prev_j:.2f}），"
                    f"Holistic {((win_apr or {}).get('seats') or {}).get('holistic', 0):.2f}，"
                    f"Priority {(win_apr or {}).get('conditional_priority', 0):.2f}，"
                    f"4维 Review {((win_apr or {}).get('review_4dim') or {}).get('mean', 0):.2f}。"
                )

                def commit_winner(state):
                    new_v = state["version"] + 1
                    state["text"] = win_text
                    state["version"] = new_v
                    state["title"] = win_title or state.get("title", "")
                    state["note"] = note
                    state["status"] = "reviewed"
                    state["last_error"] = None
                    state["finalization"] = None
                    if win_apr:
                        state["apr_merit"] = win_apr
                    state.setdefault("history", []).append({
                        "version": new_v,
                        "text": win_text,
                        "note": note,
                        "summary": summary_line,
                        "next_question": "",
                        "review": state.get("review") or {},
                        "changes": [f"phase_a_{winner['strategy']}: {m}" for m in win_moves],
                    })
                    wf = state.get("proposal_workflow") or {}
                    wf.update(
                        status="paused",
                        round=round_num,
                        next_stage=None,
                        reason=summary_line,
                    )
                    state["proposal_workflow"] = wf
                    if state.get("revision_cycle"):
                        state["revision_cycle"].pop("candidate", None)
                        state["revision_cycle"].pop("candidate_review", None)

                draft = judge.change(draft_id, commit_winner)
                # Write separate execution-protocol.json (Dual-Artifact Decoupling)
                if winner.get("execution_protocol"):
                    win_proto = {
                        "draft_id": draft_id,
                        "version": draft["version"],
                        "strategy": winner["strategy"],
                        "proposal_sha256": text_sha256(win_text),
                        **winner["execution_protocol"],
                    }
                    (cwd / "execution-protocol.json").write_text(
                        json.dumps(win_proto, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    meta["execution_protocol"] = win_proto
                    self._save_meta(cwd, draft_id, meta)
                self._sync_workspace_files(cwd, draft)
            else:
                # Monotonic rollback: keep best version, expose best candidate for optional manual inspection
                if rq_blocked:
                    rb_reason = (
                        f"Phase A Round {round_num} 触发 RQ 保真门回滚：所有候选都偏离了原稿核心研究问题"
                        f"（最佳候选 {winner['strategy']}：{(winner.get('rq_fidelity') or {}).get('gate_reason') or '保真判定不可用'}），已保留当前版本。"
                        "候选仅供预览；如确属有意改题，请先在 rq-contract 中修改并确认研究问题。"
                    )
                else:
                    rb_reason = (
                        f"Phase A Round {round_num} 触发单调保护回滚：候选最高 J={winner_j:.2f}（保真调整后 {winner['selection_score']:.2f}）"
                        f"未超越当前 J={prev_j:.2f}（保真调整后 {prev_sel:.2f}），已保留原最优版本。"
                        "你仍可预览候选改写 Diff 或补充指导后继续。"
                    )

                def record_rollback(state):
                    state["status"] = "reviewed"
                    state["last_error"] = None
                    wf = state.get("proposal_workflow") or {}
                    wf.update(status="needs_decision", round=round_num, next_stage=None, reason=rb_reason)
                    state["proposal_workflow"] = wf
                    rc = state.get("revision_cycle") or {}
                    rc.update(
                        status="needs_decision",
                        reason=rb_reason,
                        candidate=winner["proposal_md"],
                        candidate_review=None,
                        candidate_execution_protocol=winner.get("execution_protocol") or {},
                    )
                    state["revision_cycle"] = rc

                judge.change(draft_id, record_rollback)

            with self._lock:
                self._active_runs[run_key] = {"running": False, "current_stage": None, "error": None}
        except Exception as exc:
            err_msg = str(exc)[:700]
            print(f"[proposal-service] Phase A worker error for {draft_id}: {err_msg}", file=sys.stderr, flush=True)
            try:
                def mark_err(state):
                    state["last_error"] = err_msg
                    wf = state.get("proposal_workflow") or {}
                    wf.update(status="failed", reason=err_msg)
                    state["proposal_workflow"] = wf
                    state["status"] = "reviewed" if (state.get("review") or state.get("apr_merit")) else "review_failed"
                judge.change(draft_id, mark_err)
            except Exception:
                pass
            with self._lock:
                self._active_runs[run_key] = {"running": False, "current_stage": None, "error": err_msg}

    def start_round(self, raw_cwd: str, draft_id: str, body: dict[str, Any]) -> dict[str, Any]:
        cwd, svc = self.get_service(raw_cwd)
        run_key = f"{cwd}::{draft_id}"
        with self._lock:
            if (self._active_runs.get(run_key) or {}).get("running"):
                raise ValueError("A proposal round is already running for this draft.")
            self._active_runs[run_key] = {"running": True, "current_stage": "starting", "started_at": time.time(), "error": None}

        note = str(body.get("note") or "").strip()
        search_terms = str(body.get("search_terms") or "").strip()
        start_fresh = bool(body.get("start_fresh", False))

        meta = self._load_meta(cwd, draft_id)
        draft_cur = svc.proposals.get(draft_id)
        phase = body.get("phase") or meta.get("phase") or ("phase_b_preregistration" if draft_cur.get("review") else "phase_a_elevation")
        if note:
            meta.setdefault("human_history", []).append({
                "action": "approve_continue" if not start_fresh else "start_round",
                "phase": phase,
                "note": note,
                "at": time.time(),
            })
            meta.pop("human_finalized", None)
            self._save_meta(cwd, draft_id, meta)

        if phase == "phase_a_elevation":
            t = threading.Thread(
                target=self._run_phase_a_elevation_worker,
                args=(cwd, svc, draft_id),
                kwargs={"note": note, "search_terms": search_terms},
                daemon=True,
            )
        else:
            t = threading.Thread(
                target=self._run_single_round_worker,
                args=(cwd, svc, draft_id),
                kwargs={"note": note, "search_terms": search_terms, "start_fresh": start_fresh},
                daemon=True,
            )
        t.start()
        draft = svc.proposals.get(draft_id)
        return self.format_draft(cwd, draft)

    def apply_decision(self, raw_cwd: str, draft_id: str, body: dict[str, Any]) -> dict[str, Any]:
        cwd, svc = self.get_service(raw_cwd)
        action = str(body.get("action") or "")
        note = str(body.get("note") or "").strip()
        search_terms = str(body.get("search_terms") or "").strip()
        judge = svc.proposals

        if action in {"switch_to_phase_b", "lock_phase_b"}:
            draft = judge.get(draft_id)
            meta = self._load_meta(cwd, draft_id)
            if not meta.get("original_uploaded_text"):
                meta["original_uploaded_text"] = draft.get("original_text", "")
            meta["phase"] = "phase_b_preregistration"
            meta.setdefault("human_history", []).append({
                "action": "switch_to_phase_b",
                "locked_version": draft["version"],
                "note": note,
                "at": time.time(),
            })
            self._save_meta(cwd, draft_id, meta)

            def lock_for_phase_b(state):
                # Lock current human-approved elevated proposal as protected_scope baseline for Phase B
                state["original_text"] = state["text"]
                state["status"] = "reviewed"
                state["last_error"] = None
                wf = state.get("proposal_workflow") or {}
                wf.update(status="paused", next_stage=None, reason="已锁定当前升维方案为 protected_scope，进入 Phase B 预注册严谨环。")
                state["proposal_workflow"] = wf

            draft = judge.change(draft_id, lock_for_phase_b)
            if body.get("start_immediately"):
                return self.start_round(raw_cwd, draft_id, {"note": note, "search_terms": search_terms, "start_fresh": True, "phase": "phase_b_preregistration"})
            return self.format_draft(cwd, draft)

        if action == "canonicalize_citations":
            from research_loop import proposal_citations as pc

            draft = judge.get(draft_id)
            lit_reg = self._load_lit_registry(cwd)
            cur_text = draft.get("text", "")
            canon_text, rep = pc.canonicalize_proposal_citations(
                cur_text,
                sources=lit_reg,
                cache_path=cwd / ".proposal-ui" / "citation_resolve_cache.json",
                allow_online_resolve=True,
            )
            if canon_text.strip() and canon_text.strip() != cur_text.strip():
                meta = self._load_meta(cwd, draft_id)
                if not meta.get("original_uploaded_text"):
                    meta["original_uploaded_text"] = draft.get("original_text", "")
                merged_n = len(rep.get("merged_duplicates") or [])

                def do_canon(state):
                    new_v = state["version"] + 1
                    state["text"] = canon_text
                    state["version"] = new_v
                    state["updated_at"] = time.time()
                    state["note"] = f"引用规范化：合并重复文献 {merged_n} 篇，重排 [1..{rep.get('reference_count', 0)}] 顺序编号"
                    state["finalization"] = None
                    state["last_error"] = None
                    state.setdefault("history", []).append({
                        "version": new_v,
                        "text": canon_text,
                        "note": state["note"],
                        "summary": state["note"],
                        "next_question": "",
                        "review": state.get("review"),
                        "reviewed_at": time.time(),
                        "changes": [f"citation_canonicalize: 合并重复 {merged_n} 篇并按首次出现顺序重排编号"],
                    })

                draft = judge.change(draft_id, do_canon)
                meta.setdefault("human_history", []).append({
                    "action": "canonicalize_citations",
                    "version": draft["version"],
                    "merged_duplicates": rep.get("merged_duplicates") or [],
                    "reference_count": rep.get("reference_count", 0),
                    "at": time.time(),
                })
                meta.pop("human_finalized", None)
                self._save_meta(cwd, draft_id, meta)
                self._sync_workspace_files(cwd, draft)
                self._schedule_background_apr_eval(cwd, svc, draft_id, canon_text)
            return self.format_draft(cwd, judge.get(draft_id))

        if action in {"rq_contract_extract", "rq_contract_regenerate"}:
            rec = self._ensure_rq_contract(cwd, draft_id, regenerate=(action == "rq_contract_regenerate"))
            if not rec:
                raise ValueError("Failed to extract the RQ contract from the original proposal.")
            draft = judge.get(draft_id)
            self._ensure_rq_fidelity(cwd, draft_id, draft.get("text", ""), rec)
            return self.format_draft(cwd, judge.get(draft_id))

        if action == "rq_contract_confirm":
            from research_loop import proposal_apr_elevation as pae

            meta = self._load_meta(cwd, draft_id)
            rec = meta.get("rq_contract") or {}
            edited = body.get("contract")
            if isinstance(edited, dict):
                contract = pae.normalize_rq_contract(edited)
                if not contract["core_rq"]:
                    raise ValueError("rq_contract.core_rq must not be empty.")
                status = "human_edited"
            elif rec.get("contract"):
                contract = pae.normalize_rq_contract(rec["contract"])
                status = "human_confirmed"
            else:
                raise ValueError("No RQ contract to confirm; extract it first.")
            rec = {
                **rec,
                "status": status,
                "contract": contract,
                "fingerprint": pae.rq_contract_fingerprint(contract),
                "confirmed_at": time.time(),
                "note": note,
            }
            meta["rq_contract"] = rec
            meta.setdefault("human_history", []).append({
                "action": "rq_contract_confirm", "status": status, "fingerprint": rec["fingerprint"], "note": note, "at": time.time(),
            })
            self._save_meta(cwd, draft_id, meta)
            self._write_rq_contract_file(cwd, rec)
            draft = judge.get(draft_id)
            self._ensure_rq_fidelity(cwd, draft_id, draft.get("text", ""), rec)
            return self.format_draft(cwd, judge.get(draft_id))

        if action == "rq_fidelity_check":
            rec = self._ensure_rq_contract(cwd, draft_id)
            if not rec:
                raise ValueError("No RQ contract available.")
            draft = judge.get(draft_id)
            targets = [draft.get("text", "")]
            if body.get("all_versions"):
                meta = self._load_meta(cwd, draft_id)
                targets = [v.get("text") or "" for v in self._build_version_timeline(cwd, draft, meta)]
            cand = ((draft.get("revision_cycle") or {}).get("candidate") or "").strip()
            if cand:
                targets.append(cand)
            seen: set[str] = set()
            uniq = [t for t in targets if t.strip() and not (text_sha256(t.strip()) in seen or seen.add(text_sha256(t.strip())))]
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda t: self._ensure_rq_fidelity(cwd, draft_id, t, rec), uniq))
            return self.format_draft(cwd, judge.get(draft_id))

        if action == "switch_to_phase_a":
            meta = self._load_meta(cwd, draft_id)
            meta["phase"] = "phase_a_elevation"
            self._save_meta(cwd, draft_id, meta)
            return self.format_draft(cwd, judge.get(draft_id))

        if action in {"start", "approve_continue"}:
            draft_cur = judge.get(draft_id)
            wf_cur = draft_cur.get("proposal_workflow") or {}
            can_resume_stage = (
                wf_cur.get("status") in {"paused", "failed"}
                and wf_cur.get("next_stage") in {"candidates", "discussion", "revision", "acceptance", "measured_acceptance", "literature", "evidence_design"}
            )
            need_fresh = action == "start" or not can_resume_stage
            return self.start_round(raw_cwd, draft_id, {
                "note": note,
                "search_terms": search_terms,
                "start_fresh": need_fresh,
            })

        if action == "accept_candidate":
            draft = judge.get(draft_id)
            rev_cycle = draft.get("revision_cycle") or {}
            cand_text = (rev_cycle.get("candidate") or "").strip()
            cand_rev = rev_cycle.get("candidate_review")
            if not cand_text:
                raise ValueError("No pending candidate revision to accept.")
            meta = self._load_meta(cwd, draft_id)
            if not meta.get("original_uploaded_text"):
                meta["original_uploaded_text"] = draft.get("original_text", "")

            apr_cand = (meta.get("apr_by_sha") or {}).get(text_sha256(cand_text))

            # Hard Guard D: a human accepting a candidate must see (and explicitly override) RQ drift.
            rq_rec = meta.get("rq_contract") or {}
            if rq_rec.get("contract"):
                cand_fid = self._ensure_rq_fidelity(cwd, draft_id, cand_text, rq_rec)
                if cand_fid and not cand_fid.get("gate_passed") and not body.get("override_rq_drift"):
                    raise ValueError(
                        "候选稿未通过 RQ 保真门（" + str(cand_fid.get("gate_reason") or "") + "）："
                        + str(cand_fid.get("drift_summary") or "")
                        + " 如确认要改变研究问题，请先修改并确认 rq-contract，或带 override_rq_drift=true 重新提交。"
                    )
                if cand_fid and not cand_fid.get("gate_passed"):
                    self._update_meta(
                        cwd,
                        draft_id,
                        lambda m: m.setdefault("human_history", []).append({
                            "action": "override_rq_drift",
                            "gate_reason": cand_fid.get("gate_reason"),
                            "note": note,
                            "at": time.time(),
                        }),
                    )

            def do_accept(state):
                new_v = state["version"] + 1
                state["text"] = cand_text
                # Researcher explicitly authorized this candidate's elevated scope for subsequent rounds
                state["original_text"] = cand_text
                state["version"] = new_v
                state["note"] = note or "人类已确认并授权采纳候选升维改写稿"
                state["status"] = "reviewed"
                state["finalization"] = None
                state["last_error"] = None
                if apr_cand:
                    state["apr_merit"] = apr_cand
                if isinstance(cand_rev, dict):
                    state["review"] = {**cand_rev, "version": new_v}
                    state.setdefault("history", []).append({
                        "version": new_v,
                        "text": cand_text,
                        "note": state["note"],
                        "summary": cand_rev.get("summary") or "",
                        "next_question": cand_rev.get("next_question") or "",
                        "review": state["review"],
                        "changes": ["human_accepted_candidate: 人工授权采纳本轮候选改写稿"],
                    })
                if state.get("revision_cycle"):
                    state["revision_cycle"].pop("candidate", None)
                    state["revision_cycle"].pop("candidate_review", None)
                    state["revision_cycle"]["status"] = "paused"
                if state.get("proposal_workflow"):
                    state["proposal_workflow"]["status"] = "paused"
                    state["proposal_workflow"]["next_stage"] = "candidates"
                    state["proposal_workflow"]["reason"] = "已授权采纳候选改写稿，等待继续优化或定稿。"

            draft = judge.change(draft_id, do_accept)
            cand_proto = rev_cycle.get("candidate_execution_protocol")
            if isinstance(cand_proto, dict) and cand_proto:
                acc_proto = {
                    "draft_id": draft_id,
                    "version": draft["version"],
                    "proposal_sha256": text_sha256(cand_text),
                    **cand_proto,
                }
                (cwd / "execution-protocol.json").write_text(
                    json.dumps(acc_proto, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                meta["execution_protocol"] = acc_proto
            meta.setdefault("human_history", []).append({
                "action": "accept_candidate",
                "new_version": draft["version"],
                "note": note,
                "at": time.time(),
            })
            meta.pop("human_finalized", None)
            self._save_meta(cwd, draft_id, meta)
            self._sync_workspace_files(cwd, draft)
            if body.get("continue_next_round"):
                return self.start_round(raw_cwd, draft_id, {"note": note, "search_terms": search_terms, "start_fresh": True})
            return self.format_draft(cwd, draft)

        if action == "run_apr_eval":
            draft = judge.get(draft_id)
            run_key = f"{cwd}::{draft_id}"
            with self._lock:
                if (self._active_runs.get(run_key) or {}).get("running"):
                    raise ValueError("A proposal round is currently running.")
                self._active_runs[run_key] = {"running": True, "current_stage": "apr_review", "started_at": time.time(), "error": None}

            def apr_worker():
                try:
                    cur = judge.get(draft_id)
                    meta_local = self._load_meta(cwd, draft_id)
                    orig_u = meta_local.get("original_uploaded_text") or cur.get("original_text", "")
                    if orig_u and orig_u.strip() != (cur.get("text") or "").strip():
                        self._ensure_apr_merit(cwd, draft_id, orig_u)
                    apr_res = self._ensure_apr_merit(cwd, draft_id, cur.get("text", ""))
                    if apr_res:
                        judge.change(draft_id, lambda s: s.__setitem__("apr_merit", apr_res))
                    with self._lock:
                        self._active_runs[run_key] = {"running": False, "current_stage": None, "error": None}
                except Exception as exc:
                    with self._lock:
                        self._active_runs[run_key] = {"running": False, "current_stage": None, "error": str(exc)[:500]}

            threading.Thread(target=apr_worker, daemon=True).start()
            return self.format_draft(cwd, judge.get(draft_id))

        if action == "revert":
            target_version = body.get("target_version")
            draft = judge.get(draft_id)
            meta = self._load_meta(cwd, draft_id)
            versions = self._build_version_timeline(cwd, draft, meta)
            if not isinstance(target_version, int):
                # Default to previous version
                prev_candidates = [v for v in versions if v["version"] < draft["version"]]
                if not prev_candidates:
                    raise ValueError("No earlier version available to revert to.")
                target_version = prev_candidates[-1]["version"]
            match = next((v for v in versions if v["version"] == target_version), None)
            if not match:
                raise ValueError(f"Version v{target_version} not found.")

            def do_revert(state):
                state["text"] = match["text"]
                state["version"] = state["version"] + 1
                state["note"] = note
                state["status"] = "draft" if target_version == 0 else "reviewed"
                state["finalization"] = None
                if state.get("proposal_workflow"):
                    state["proposal_workflow"]["status"] = "paused"
                    state["proposal_workflow"]["next_stage"] = "candidates" if state.get("review") else "research_intent"
                    state["proposal_workflow"]["reason"] = f"已由人工回退至 v{target_version}。"

            draft = judge.change(draft_id, do_revert)
            meta.setdefault("human_history", []).append({
                "action": "revert",
                "target_version": target_version,
                "new_version": draft["version"],
                "note": note,
                "at": time.time(),
            })
            meta.pop("human_finalized", None)
            self._save_meta(cwd, draft_id, meta)
            self._sync_workspace_files(cwd, draft)
            if body.get("rerun_immediately"):
                return self.start_round(raw_cwd, draft_id, {"note": note, "search_terms": search_terms, "start_fresh": True})
            return self.format_draft(cwd, draft)

        if action == "edit_rescore":
            new_text = str(body.get("text") or "").strip()
            if len(new_text) < 20:
                raise ValueError("Edited proposal text is too short.")
            run_key = f"{cwd}::{draft_id}"
            with self._lock:
                if (self._active_runs.get(run_key) or {}).get("running"):
                    raise ValueError("A proposal round is currently running.")
                self._active_runs[run_key] = {"running": True, "current_stage": "rescore", "started_at": time.time(), "error": None}

            def save_edit(state):
                state["text"] = new_text
                # Treat explicit manual edit by researcher as authorized baseline scope while v0 stays in meta
                state["original_text"] = new_text
                state["version"] = state["version"] + 1
                state["note"] = note or "人类手动微调正文并请求重新评分"
                state["status"] = "reviewing"
                state["finalization"] = None
                state["last_error"] = None
                if state.get("proposal_workflow"):
                    state["proposal_workflow"]["status"] = "paused"
                    state["proposal_workflow"]["next_stage"] = None
                    state["proposal_workflow"]["reason"] = "人工已微调正文，重新评分中。"

            prev_orig_text = judge.get(draft_id).get("original_text", "")
            draft = judge.change(draft_id, save_edit)
            meta = self._load_meta(cwd, draft_id)
            if not meta.get("original_uploaded_text"):
                meta["original_uploaded_text"] = prev_orig_text
            meta.setdefault("human_history", []).append({
                "action": "edit_rescore",
                "version": draft["version"],
                "note": note,
                "at": time.time(),
            })
            meta.pop("human_finalized", None)
            self._save_meta(cwd, draft_id, meta)
            self._sync_workspace_files(cwd, draft)

            def rescore_worker():
                try:
                    cur = judge.get(draft_id)
                    rev = cur.get("review") or {}
                    sources = rev.get("sources") or []
                    search = rev.get("search") or {}
                    if not sources:
                        from research_loop.proposal_judge import literature_search
                        sources, search = literature_search(cur.get("search_terms", ""), cur["text"])
                    new_review = judge.evaluate(cur, sources, search, check_scope=False)
                    cur = judge.record_review(cur, new_review)
                    apr_res = self._ensure_apr_merit(cwd, draft_id, cur["text"])
                    def finish_edit(state):
                        state["status"] = "reviewed"
                        if apr_res:
                            state["apr_merit"] = apr_res
                        if state.get("proposal_workflow"):
                            state["proposal_workflow"]["status"] = "paused"
                            state["proposal_workflow"]["next_stage"] = None
                            state["proposal_workflow"]["reason"] = "人工微调正文重评完成，等待确认。"
                    cur = judge.change(draft_id, finish_edit)
                    self._sync_workspace_files(cwd, cur)
                    with self._lock:
                        self._active_runs[run_key] = {"running": False, "current_stage": None, "error": None}
                except Exception as exc:
                    err_msg = str(exc)[:700]
                    judge.change(draft_id, lambda s: s.update(status="reviewed" if s.get("review") else "review_failed", last_error=err_msg))
                    with self._lock:
                        self._active_runs[run_key] = {"running": False, "current_stage": None, "error": err_msg}

            threading.Thread(target=rescore_worker, daemon=True).start()
            return self.format_draft(cwd, judge.get(draft_id))

        if action == "finalize":
            draft = judge.get(draft_id)
            review = draft.get("review") or {}
            meta = self._load_meta(cwd, draft_id)
            strict_ok = False
            try:
                judge.finalize(draft_id, {"version": draft["version"], "confirmed": True})
                strict_ok = True
                draft = judge.get(draft_id)
            except (ValueError, AttributeError, KeyError) as err:
                # Allow explicit human override freeze if user confirms freezing current version
                if not body.get("allow_human_freeze", True):
                    raise
                meta["human_finalized"] = True
                meta["human_finalization"] = {
                    "version": draft["version"],
                    "proposal_sha256": hashlib.sha256(draft["text"].encode("utf-8")).hexdigest(),
                    "confirmed_at": time.time(),
                    "strict_gate": False,
                    "autonomous_execution_authorized": False,
                    "strict_gate_note": str(err),
                }
            meta.setdefault("human_history", []).append({
                "action": "finalize",
                "version": draft["version"],
                "strict_gate": strict_ok,
                "note": note,
                "at": time.time(),
            })
            self._save_meta(cwd, draft_id, meta)
            self._sync_workspace_files(cwd, draft, finalize=True)
            return self.format_draft(cwd, judge.get(draft_id))

        raise ValueError(f"Unknown decision action: {action}")


def make_handler(registry: WorkspaceRegistry):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _reply(self, payload: Any, status: int = 200):
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 20_000_000:
                raise ValueError("Invalid request body length.")
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _handle(self):
            parsed = urllib.parse.urlsplit(self.path)
            parts = [p for p in parsed.path.strip("/").split("/") if p]
            qs = urllib.parse.parse_qs(parsed.query)
            cwd = (qs.get("cwd") or [""])[0]

            try:
                if self.command == "GET" and parts == ["health"]:
                    self._reply({"ok": True, "service": "proposal-loop-service"})
                    return

                if parts == ["api", "proposals"]:
                    if self.command == "GET":
                        self._reply(registry.list_proposals(cwd))
                        return
                    if self.command == "POST":
                        self._reply(registry.create_proposal(self._body()), 201)
                        return

                if len(parts) == 3 and parts[:2] == ["api", "proposals"] and self.command == "GET":
                    self._reply(registry.get_proposal(cwd, parts[2]))
                    return

                if len(parts) == 4 and parts[:2] == ["api", "proposals"]:
                    draft_id, action = parts[2], parts[3]
                    if action == "original" and self.command == "GET":
                        file_path, download_name = registry.get_original_file(cwd, draft_id)
                        mime = mimetypes.guess_type(download_name)[0] or "application/octet-stream"
                        data = file_path.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", mime)
                        self.send_header("Content-Disposition", f'inline; filename="{download_name}"')
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    if action == "decision" and self.command == "POST":
                        body = self._body()
                        self._reply(registry.apply_decision(body.get("cwd") or cwd, draft_id, body))
                        return

                if len(parts) == 5 and parts[:2] == ["api", "proposals"] and parts[3] == "page" and self.command == "GET":
                    draft_id = parts[2]
                    page_num = int(parts[4])
                    png_bytes = registry.render_pdf_page_png(cwd, draft_id, page_num)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(png_bytes)))
                    self.end_headers()
                    self.wfile.write(png_bytes)
                    return

                self._reply({"error": "Not found"}, 404)
            except KeyError as exc:
                self._reply({"error": f"Proposal not found: {exc}"}, 404)
            except ValueError as exc:
                self._reply({"error": str(exc)}, 400)
            except Exception as exc:
                print(f"[proposal-service] Unhandled error: {exc}", file=sys.stderr, flush=True)
                self._reply({"error": str(exc)}, 500)

        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Proposal Loop HTTP service for AI-Conference-Web.")
    parser.add_argument("--host", default=os.environ.get("AICONF_PROPOSAL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AICONF_PROPOSAL_PORT") or os.environ.get("PROPOSAL_SERVICE_PORT") or "30158"))
    parser.add_argument("--reasoning-effort", default=os.environ.get("AICONF_PROPOSAL_REASONING", "low"), choices=["low", "medium", "high"])
    parser.add_argument("--env-file", default="", help="Optional path to .env file containing LLM API credentials")
    args = parser.parse_args(argv)

    paths = resolve_runtime_paths(args.env_file)
    api_key = os.environ.get("CALMABACUS_CHAT_API_KEY") or os.environ.get("AUTOPAPERDRAFT_LLM_API_KEY", "")
    base_url = os.environ.get("AUTOPAPERDRAFT_LLM_BASE_URL", "https://api.calmabacus.com:8443/v1")
    if not api_key:
        print("ERROR: CALMABACUS_CHAT_API_KEY is not set.", file=sys.stderr)
        return 1

    token = secrets.token_urlsafe(24)
    shim_server, shim_url = start_runtime_shim(token, base_url, api_key, args.reasoning_effort)
    registry = WorkspaceRegistry(shim_url, token, base_url=base_url, api_key=api_key, reasoning_effort=args.reasoning_effort)
    server = ReusableTCPServer((args.host, args.port), make_handler(registry))
    print(
        f"[proposal-service] Listening on http://{args.host}:{args.port} "
        f"(runtime shim: {shim_url}, research_loop: {paths.get('ai_research_loop_dir')})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        shim_server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
