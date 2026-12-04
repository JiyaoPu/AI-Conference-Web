"""Live verification, immutable bundle snapshotting, and version-locking helpers for finalized proposal handoffs.

Used by:
- `backend/proposal_loop/server.py` (to report accurate live readiness to the Proposal Loop UI),
- `backend/research.py` (to expose the same live readiness to the Real Project / APR Review UI), and
- `backend/commands.py` (to enforce the SAME gate for both Proposal first-round `experiments` and
  APR next-round `review` commands, freeze an immutable read-only `handoff-bundle/` at Plan time,
  and re-verify both the immutable snapshot and the live workspace before operator approval launches
  execution).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from proposal_loop.vendor.research_loop import proposal_handoff as _ph
except ImportError:  # pragma: no cover - package-qualified import path
    from backend.proposal_loop.vendor.research_loop import proposal_handoff as _ph


CORE_HANDOFF_FILES = ("proposal.md", "proposal-requirements.json")
BUNDLE_EXCLUDED_FILES = {"HANDOFF.jsonl"}
FINGERPRINT_FIELDS = ("draft_id", "version", "proposal_sha256", "requirements_sha256", "bundle_sha256")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _compute_bundle_sha256(
    *,
    draft_id: Any,
    version: Any,
    proposal_sha256: str | None,
    requirements_sha256: str | None,
    files_sha256: dict[str, str],
) -> str:
    payload = {
        "draft_id": str(draft_id) if draft_id is not None else "",
        "version": version,
        "proposal_sha256": proposal_sha256 or "",
        "requirements_sha256": requirements_sha256 or "",
        "files_sha256": files_sha256,
    }
    return _ph.text_sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def has_workspace_handoff(workspace: Path) -> bool:
    """Return True if the workspace contains finalized/candidate proposal handoff files."""
    ws = Path(workspace)
    return (ws / "proposal_finalization.json").exists() or (ws / _ph.FILENAME).exists()


def _resolve_within(workspace: Path, rel_path: str) -> Path | None:
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None
    p = Path(rel_path)
    if p.is_absolute():
        return None
    ws_resolved = workspace.resolve()
    try:
        candidate = (ws_resolved / p).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(ws_resolved):
        return None
    return candidate


def _summarize_unresolved(packet: dict[str, Any]) -> list[dict[str, Any]]:
    claims = packet.get("claims")
    if not isinstance(claims, list):
        return []
    out: list[dict[str, Any]] = []
    for row in claims:
        if not isinstance(row, dict):
            continue
        try:
            missing = _ph.missing_fields(row)
        except Exception:
            missing = []
        gap = str(row.get("gap") or "").strip()
        if missing or gap:
            out.append({
                "id": str(row.get("id") or ""),
                "claim_type": str(row.get("claim_type") or ""),
                "missing_fields": list(missing),
                "gap": gap,
            })
    return out


def _empty_report(
    *,
    present: bool,
    status: str,
    draft_id: str | None = None,
    missing_files: list[str] | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "present": present,
        "ready": False,
        "status": status,
        "draft_id": draft_id,
        "version": None,
        "proposal_sha256": None,
        "actual_proposal_sha256": None,
        "requirements_sha256": None,
        "actual_requirements_sha256": None,
        "bundle_sha256": None,
        "files_sha256": {},
        "requirements_status": None,
        "claims_count": 0,
        "confirmed_at": None,
        "artifacts": {},
        "autonomous_execution_authorized": False,
        "missing_files": list(missing_files or []),
        "unresolved_claims": [],
        "errors": list(errors or []),
        "fingerprint": None,
    }


def inspect_workspace_handoff(
    workspace: Path,
    *,
    expected_draft_id: str | None = None,
) -> dict[str, Any] | None:
    """Verify the current workspace handoff package live from disk.

    When `expected_draft_id` is given and `proposal_finalization.json` either does not exist
    or belongs to a different draft, returns `None` (matching UI per-draft summary semantics).
    Otherwise returns a structured verification report with `ready: bool`, `status`, `errors`,
    `missing_files`, `unresolved_claims`, `files_sha256`, `bundle_sha256`, and `fingerprint`
    (only populated when `ready=True`).
    """
    ws = Path(workspace)
    fin_path = ws / "proposal_finalization.json"
    req_path = ws / _ph.FILENAME

    if not fin_path.is_file():
        if expected_draft_id is not None:
            return None
        if not req_path.is_file():
            return _empty_report(
                present=False,
                status="missing",
                missing_files=["proposal_finalization.json"],
                errors=["proposal_finalization.json is missing"],
            )
        return _empty_report(
            present=True,
            status="missing_artifacts",
            missing_files=["proposal_finalization.json"],
            errors=["proposal_finalization.json is missing while proposal-requirements.json exists"],
        )

    try:
        fin = json.loads(fin_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _empty_report(
            present=True,
            status="invalid",
            draft_id=expected_draft_id,
            errors=[f"proposal_finalization.json is unreadable or invalid JSON: {exc}"],
        )

    if not isinstance(fin, dict):
        return None if expected_draft_id is not None else _empty_report(
            present=True,
            status="invalid",
            errors=["proposal_finalization.json must be a JSON object"],
        )

    draft_id = fin.get("draft_id")
    if expected_draft_id is not None and draft_id != expected_draft_id:
        return None

    version = fin.get("review_version") if fin.get("review_version") is not None else fin.get("version")
    expected_prop_sha = fin.get("proposal_sha256")
    expected_req_sha = fin.get("requirements_sha256")
    authorized = bool(fin.get("autonomous_execution_authorized"))
    artifacts = fin.get("artifacts") if isinstance(fin.get("artifacts"), dict) else {}

    errors: list[str] = []
    missing_files: list[str] = []
    unresolved: list[dict[str, Any]] = []
    files_sha256: dict[str, str] = {}
    actual_prop_sha: str | None = None
    actual_req_sha: str | None = None
    req_status: str | None = None
    claims_count = fin.get("claims_count") or 0

    if not draft_id:
        errors.append("proposal_finalization.json is missing draft_id")
    if version is None:
        errors.append("proposal_finalization.json is missing version")

    # Always include the finalization receipt itself in the immutable bundle digest
    files_sha256["proposal_finalization.json"] = _file_sha256(fin_path)

    # 1. Verify declared artifact files exist inside workspace (never follow escaping paths)
    seen_checked: set[str] = set()
    for rel in (*CORE_HANDOFF_FILES, *(str(v) for v in artifacts.values() if isinstance(v, str))):
        if not rel or rel in seen_checked:
            continue
        seen_checked.add(rel)
        resolved = _resolve_within(ws, rel)
        if resolved is None:
            errors.append(f"Artifact path escapes workspace or is absolute: {rel}")
        elif not resolved.is_file():
            missing_files.append(rel)
            errors.append(f"Missing required handoff file: {rel}")
        elif rel not in BUNDLE_EXCLUDED_FILES:
            files_sha256[rel] = _file_sha256(resolved)

    # 2. Verify proposal.md content hash matches receipt
    proposal_text = ""
    prop_file = ws / "proposal.md"
    if prop_file.is_file():
        try:
            proposal_text = prop_file.read_text(encoding="utf-8")
            actual_prop_sha = _ph.text_sha256(proposal_text)
            if not expected_prop_sha:
                errors.append("proposal_finalization.json is missing proposal_sha256")
            elif actual_prop_sha != expected_prop_sha:
                errors.append("proposal.md hash does not match proposal_finalization.json")
        except Exception as exc:
            errors.append(f"Failed to read proposal.md: {exc}")

    # 3. Verify proposal-requirements.json hash + strict schema-v2 confirmed validation
    if req_path.is_file():
        try:
            parsed_req = json.loads(req_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"proposal-requirements.json is invalid JSON: {exc}")
        else:
            if not isinstance(parsed_req, dict):
                errors.append("proposal-requirements.json must be a JSON object")
            else:
                req_status = str(parsed_req.get("status") or "")
                if isinstance(parsed_req.get("claims"), list):
                    claims_count = len(parsed_req["claims"])
                unresolved = _summarize_unresolved(parsed_req)
                actual_req_sha = _ph.packet_sha256(parsed_req)
                if not expected_req_sha:
                    errors.append("proposal_finalization.json is missing requirements_sha256")
                elif actual_req_sha != expected_req_sha:
                    errors.append("proposal-requirements.json hash does not match proposal_finalization.json")
                if proposal_text:
                    try:
                        _ph.validate_packet(parsed_req, proposal_text, confirmed=True)
                    except ValueError as exc:
                        errors.append(f"proposal-requirements.json is not executable: {exc}")

    if not authorized:
        errors.append("Finalized proposal is frozen without autonomous execution authorization")

    ready = (not errors) and (not missing_files) and authorized
    if ready:
        status = "ready"
    elif missing_files:
        status = "missing_artifacts"
    elif req_status == "candidate" or (not authorized and unresolved) or fin.get("handoff_status") == "frozen_incomplete":
        status = "frozen_incomplete"
    else:
        status = "invalid"

    bundle_sha256 = (
        _compute_bundle_sha256(
            draft_id=draft_id,
            version=version,
            proposal_sha256=actual_prop_sha,
            requirements_sha256=actual_req_sha,
            files_sha256=files_sha256,
        )
        if ready
        else None
    )

    fingerprint = (
        {
            "draft_id": str(draft_id),
            "version": version,
            "proposal_sha256": actual_prop_sha,
            "requirements_sha256": actual_req_sha,
            "bundle_sha256": bundle_sha256,
        }
        if ready
        else None
    )

    return {
        "present": True,
        "ready": ready,
        "status": status,
        "draft_id": draft_id,
        "version": version,
        "proposal_sha256": expected_prop_sha,
        "actual_proposal_sha256": actual_prop_sha,
        "requirements_sha256": expected_req_sha,
        "actual_requirements_sha256": actual_req_sha,
        "bundle_sha256": bundle_sha256,
        "files_sha256": files_sha256,
        "requirements_status": req_status,
        "claims_count": claims_count,
        "confirmed_at": fin.get("confirmed_at") or fin.get("finalized_at"),
        "artifacts": artifacts,
        "autonomous_execution_authorized": authorized,
        "missing_files": missing_files,
        "unresolved_claims": unresolved,
        "errors": errors,
        "fingerprint": fingerprint,
    }


def snapshot_handoff_bundle(workspace: Path, dest_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Freeze an immutable, read-only copy of every verified handoff bundle file into `dest_dir`.

    Plan, operator approval, and execution all reference this exact snapshot and its manifest.
    """
    if not state or not state.get("ready") or not state.get("fingerprint"):
        raise ValueError("Cannot snapshot an unverified or non-ready handoff package.")
    ws = Path(workspace).resolve()
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    files_sha256: dict[str, str] = dict(state.get("files_sha256") or {})
    for rel, expected_sha in sorted(files_sha256.items()):
        src = _resolve_within(ws, rel)
        if src is None or not src.is_file():
            raise ValueError(f"Handoff file disappeared during snapshot: {rel}")
        actual_sha = _file_sha256(src)
        if actual_sha != expected_sha:
            raise ValueError(f"Handoff file changed during snapshot: {rel}")
        target = (dest / rel).resolve()
        if not target.is_relative_to(dest):
            raise ValueError(f"Unsafe handoff relative path: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        os.chmod(target, 0o444)

    fp = dict(state["fingerprint"])
    manifest = {
        **fp,
        "files_sha256": files_sha256,
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    manifest_path = dest / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(manifest_path, 0o444)
    return {
        **fp,
        "files_sha256": files_sha256,
        "bundleDir": str(dest),
    }


def verify_handoff_bundle(bundle_dir: Path, locked: dict[str, Any]) -> list[str]:
    """Re-verify the immutable handoff snapshot on disk against `locked`."""
    errors: list[str] = []
    dest = Path(bundle_dir)
    manifest_path = dest / "manifest.json"
    if not manifest_path.is_file():
        return ["Immutable handoff bundle manifest.json is missing"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"Immutable handoff bundle manifest.json is unreadable: {exc}"]
    if not isinstance(manifest, dict):
        return ["Immutable handoff bundle manifest.json must be a JSON object"]
    diffs = fingerprint_mismatches(locked, manifest)
    if diffs:
        errors.append("Immutable bundle manifest mismatch (" + "; ".join(diffs) + ")")
    expected_files = locked.get("files_sha256")
    if isinstance(expected_files, dict):
        for rel, expected_sha in sorted(expected_files.items()):
            target = _resolve_within(dest, rel)
            if target is None or not target.is_file():
                errors.append(f"Immutable bundle file missing: {rel}")
                continue
            if _file_sha256(target) != expected_sha:
                errors.append(f"Immutable bundle file corrupted: {rel}")
    return errors


def fingerprint_mismatches(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Compare two handoff fingerprints and return human-readable mismatch descriptions."""
    diffs: list[str] = []
    for key in FINGERPRINT_FIELDS:
        exp_val = expected.get(key)
        act_val = actual.get(key)
        if exp_val is None and act_val is None:
            continue
        if str(exp_val) != str(act_val):
            exp_short = str(exp_val)[:12] if "sha256" in key and exp_val else str(exp_val)
            act_short = str(act_val)[:12] if "sha256" in key and act_val else str(act_val)
            diffs.append(f"{key}: expected {exp_short}, found {act_short}")
    return diffs
