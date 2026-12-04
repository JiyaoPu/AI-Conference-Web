"""Live verification and version-locking helpers for finalized proposal handoff packages.

Used by both:
- `backend/proposal_loop/server.py` (to report accurate live readiness to the UI instead of
  trusting stale `proposal_finalization.json` receipts when files are missing/tampered or
  when protocol requirements are incomplete), and
- `backend/commands.py` (to reject non-executable handoffs before planning and to lock the
  exact `draft_id`, `version`, `proposal_sha256`, and `requirements_sha256` from Plan through
  operator approval so a workspace swap between Plan and Approve cannot launch execution).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

try:
    from proposal_loop.vendor.research_loop import proposal_handoff as _ph
except ImportError:  # pragma: no cover - package-qualified import path
    from backend.proposal_loop.vendor.research_loop import proposal_handoff as _ph


CORE_HANDOFF_FILES = ("proposal.md", "proposal-requirements.json")
FINGERPRINT_FIELDS = ("draft_id", "version", "proposal_sha256", "requirements_sha256")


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


def inspect_workspace_handoff(
    workspace: Path,
    *,
    expected_draft_id: str | None = None,
) -> dict[str, Any] | None:
    """Verify the current workspace handoff package live from disk.

    When `expected_draft_id` is given and `proposal_finalization.json` either does not exist
    or belongs to a different draft, returns `None` (matching UI per-draft summary semantics).
    Otherwise returns a structured verification report with `ready: bool`, `status`, `errors`,
    `missing_files`, `unresolved_claims`, and `fingerprint` (only populated when `ready=True`).
    """
    ws = Path(workspace)
    fin_path = ws / "proposal_finalization.json"
    req_path = ws / _ph.FILENAME

    if not fin_path.is_file():
        if expected_draft_id is not None:
            return None
        if not req_path.is_file():
            return {
                "present": False,
                "ready": False,
                "status": "missing",
                "draft_id": None,
                "version": None,
                "proposal_sha256": None,
                "actual_proposal_sha256": None,
                "requirements_sha256": None,
                "actual_requirements_sha256": None,
                "requirements_status": None,
                "claims_count": 0,
                "confirmed_at": None,
                "artifacts": {},
                "autonomous_execution_authorized": False,
                "missing_files": ["proposal_finalization.json"],
                "unresolved_claims": [],
                "errors": ["proposal_finalization.json is missing"],
                "fingerprint": None,
            }
        return {
            "present": True,
            "ready": False,
            "status": "missing_artifacts",
            "draft_id": None,
            "version": None,
            "proposal_sha256": None,
            "actual_proposal_sha256": None,
            "requirements_sha256": None,
            "actual_requirements_sha256": None,
            "requirements_status": None,
            "claims_count": 0,
            "confirmed_at": None,
            "artifacts": {},
            "autonomous_execution_authorized": False,
            "missing_files": ["proposal_finalization.json"],
            "unresolved_claims": [],
            "errors": ["proposal_finalization.json is missing while proposal-requirements.json exists"],
            "fingerprint": None,
        }

    try:
        fin = json.loads(fin_path.read_text(encoding="utf-8"))
    except Exception as exc:
        if expected_draft_id is not None:
            return {
                "present": True,
                "ready": False,
                "status": "invalid",
                "draft_id": expected_draft_id,
                "version": None,
                "proposal_sha256": None,
                "actual_proposal_sha256": None,
                "requirements_sha256": None,
                "actual_requirements_sha256": None,
                "requirements_status": None,
                "claims_count": 0,
                "confirmed_at": None,
                "artifacts": {},
                "autonomous_execution_authorized": False,
                "missing_files": [],
                "unresolved_claims": [],
                "errors": [f"proposal_finalization.json is unreadable or invalid JSON: {exc}"],
                "fingerprint": None,
            }
        return {
            "present": True,
            "ready": False,
            "status": "invalid",
            "draft_id": None,
            "version": None,
            "proposal_sha256": None,
            "actual_proposal_sha256": None,
            "requirements_sha256": None,
            "actual_requirements_sha256": None,
            "requirements_status": None,
            "claims_count": 0,
            "confirmed_at": None,
            "artifacts": {},
            "autonomous_execution_authorized": False,
            "missing_files": [],
            "unresolved_claims": [],
            "errors": [f"proposal_finalization.json is unreadable or invalid JSON: {exc}"],
            "fingerprint": None,
        }

    if not isinstance(fin, dict):
        return None if expected_draft_id is not None else {
            "present": True,
            "ready": False,
            "status": "invalid",
            "draft_id": None,
            "version": None,
            "proposal_sha256": None,
            "actual_proposal_sha256": None,
            "requirements_sha256": None,
            "actual_requirements_sha256": None,
            "requirements_status": None,
            "claims_count": 0,
            "confirmed_at": None,
            "artifacts": {},
            "autonomous_execution_authorized": False,
            "missing_files": [],
            "unresolved_claims": [],
            "errors": ["proposal_finalization.json must be a JSON object"],
            "fingerprint": None,
        }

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
    actual_prop_sha: str | None = None
    actual_req_sha: str | None = None
    req_status: str | None = None
    claims_count = fin.get("claims_count") or 0

    if not draft_id:
        errors.append("proposal_finalization.json is missing draft_id")
    if version is None:
        errors.append("proposal_finalization.json is missing version")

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
    req_pkt: dict[str, Any] | None = None
    if req_path.is_file():
        try:
            parsed_req = json.loads(req_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"proposal-requirements.json is invalid JSON: {exc}")
        else:
            if not isinstance(parsed_req, dict):
                errors.append("proposal-requirements.json must be a JSON object")
            else:
                req_pkt = parsed_req
                req_status = str(req_pkt.get("status") or "")
                if isinstance(req_pkt.get("claims"), list):
                    claims_count = len(req_pkt["claims"])
                unresolved = _summarize_unresolved(req_pkt)
                actual_req_sha = _ph.packet_sha256(req_pkt)
                if not expected_req_sha:
                    errors.append("proposal_finalization.json is missing requirements_sha256")
                elif actual_req_sha != expected_req_sha:
                    errors.append("proposal-requirements.json hash does not match proposal_finalization.json")
                if proposal_text:
                    try:
                        _ph.validate_packet(req_pkt, proposal_text, confirmed=True)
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

    fingerprint = (
        {
            "draft_id": str(draft_id),
            "version": version,
            "proposal_sha256": actual_prop_sha,
            "requirements_sha256": actual_req_sha,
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
