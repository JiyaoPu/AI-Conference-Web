"""Project-scoped proxy to the local Proposal Loop service (proposal-loop-service.py).

Security contract:
- Never accepts an arbitrary filesystem ``cwd`` from the browser. Every request
  names a registered ``project`` id from ``config/projects.json``, resolved to
  a workspace directory strictly inside ``AICONF_RESEARCH_ROOT``.
- Any ``existing_path`` passed to create_proposal is resolved and confined to that
  project's workspace directory.
- ``GET`` endpoints are read-only; ``POST`` endpoints require the gateway's
  existing CSRF header + Operator authorization.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import settings

_DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_PAGE_RE = re.compile(r"^[1-9][0-9]{0,3}$")


class ProposalProxyError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def project_workspace(project_id: str, root: Path | None = None) -> Path:
    pid = (project_id or "").strip()
    if not pid:
        raise ProposalProxyError(400, "Missing project parameter")
    cfg = settings.project_map().get(pid)
    if not cfg:
        raise ProposalProxyError(404, f"Unknown project: {pid}")
    ws_rel = cfg.get("workspace")
    if not ws_rel:
        raise ProposalProxyError(400, f"Project {pid} has no registered workspace")
    base = (root if root is not None else settings.research_root()).resolve()
    ws = (base / ws_rel).resolve()
    if not ws.is_relative_to(base) or not ws.is_dir():
        raise ProposalProxyError(404, f"Workspace unavailable for project: {pid}")
    return ws


class ProposalProxy:
    def __init__(self, base_url: str | None = None, root: Path | None = None):
        self.base_url = (base_url if base_url is not None else settings.proposal_service_url() or "").rstrip("/")
        self.root = root

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _require_enabled(self) -> None:
        if not self.base_url:
            raise ProposalProxyError(503, "Proposal Loop service is not configured (set AICONF_PROPOSAL_SERVICE_URL)")

    def _forward(self, method: str, upstream_path: str, *, query: dict[str, str] | None = None,
                 json_body: dict | None = None, timeout: float = 180.0) -> tuple[int, bytes, str]:
        self._require_enabled()
        url = self.base_url + upstream_path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None
        headers = {"Accept": "*/*"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = resp.headers.get("Content-Type") or "application/json; charset=utf-8"
                return resp.status, resp.read(), ctype
        except urllib.error.HTTPError as exc:
            body = exc.read()
            ctype = exc.headers.get("Content-Type") or "application/json; charset=utf-8"
            return exc.code, body, ctype
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProposalProxyError(502, f"Proposal Loop service unreachable: {exc}") from exc

    def _check_draft_id(self, draft_id: str) -> str:
        if not _DRAFT_ID_RE.fullmatch(draft_id or ""):
            raise ProposalProxyError(400, "Invalid proposal draft id")
        return draft_id

    def list_proposals(self, project_id: str) -> tuple[int, bytes, str]:
        ws = project_workspace(project_id, self.root)
        return self._forward("GET", "/api/proposals", query={"cwd": str(ws)}, timeout=30.0)

    def get_proposal(self, project_id: str, draft_id: str) -> tuple[int, bytes, str]:
        ws = project_workspace(project_id, self.root)
        did = self._check_draft_id(draft_id)
        return self._forward("GET", f"/api/proposals/{did}", query={"cwd": str(ws)}, timeout=60.0)

    def get_original(self, project_id: str, draft_id: str) -> tuple[int, bytes, str]:
        ws = project_workspace(project_id, self.root)
        did = self._check_draft_id(draft_id)
        return self._forward("GET", f"/api/proposals/{did}/original", query={"cwd": str(ws)}, timeout=60.0)

    def get_page(self, project_id: str, draft_id: str, page: str) -> tuple[int, bytes, str]:
        ws = project_workspace(project_id, self.root)
        did = self._check_draft_id(draft_id)
        if not _PAGE_RE.fullmatch(page or ""):
            raise ProposalProxyError(400, "Invalid page number")
        return self._forward("GET", f"/api/proposals/{did}/page/{page}", query={"cwd": str(ws)}, timeout=60.0)

    def create_proposal(self, project_id: str, body: dict) -> tuple[int, bytes, str]:
        ws = project_workspace(project_id, self.root)
        payload = dict(body or {})
        payload["cwd"] = str(ws)
        if payload.get("existing_path"):
            raw_rel = str(payload["existing_path"]).strip()
            candidate = (ws / raw_rel).resolve() if not Path(raw_rel).is_absolute() else Path(raw_rel).resolve()
            if not candidate.is_relative_to(ws) or not candidate.is_file():
                raise ProposalProxyError(400, "existing_path must reference a file inside the project workspace")
            payload["existing_path"] = str(candidate.relative_to(ws))
        return self._forward("POST", "/api/proposals", json_body=payload, timeout=180.0)

    def apply_decision(self, project_id: str, draft_id: str, body: dict) -> tuple[int, bytes, str]:
        ws = project_workspace(project_id, self.root)
        did = self._check_draft_id(draft_id)
        payload = dict(body or {})
        payload["cwd"] = str(ws)
        return self._forward("POST", f"/api/proposals/{did}/decision", json_body=payload, timeout=300.0)
