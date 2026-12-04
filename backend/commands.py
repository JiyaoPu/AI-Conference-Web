"""Research Command adapter: AI Conference frontend -> Pi Web ("PiWeb") agents.

Nothing here re-implements an agent or calls a model.  Commands are executed by
real Pi Web sessions through Pi Web's own HTTP API; their progress is read from
Pi Web's run registry and the session transcripts Pi Web writes.

Two-phase execution, enforced by this gateway:

1. **Plan** – a Pi Web session started with an empty tool allow-list
   (``toolNames: []``).  Pi Web registers *no* tools for such a session
   (no shell, files, MCP/APD/APR, sub-agents or experiments), so it can only
   reason over the real research context this gateway injects.  Its answer is
   saved as a command artifact.
2. **Execute** – only after an operator approves the plan.  A second Pi Web
   session with the normal tool set carries out exactly the approved plan.

Pi Web's ``toolNames`` cannot remove extension tools from a session that has
any tools, which is why planning uses an empty allow-list rather than a
"read-only" tool set.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import settings
try:
    import handoff_contract
except ImportError:  # pragma: no cover - package-qualified import
    from backend import handoff_contract

STATE_DIR = settings.state_dir() / "commands"
PIWEB_URL = settings.piweb_url()
PIWEB_SESSIONS = settings.piweb_sessions()

STAGES = ("proposal", "experiments", "paper", "review", "general")
TERMINAL = {"completed", "failed", "cancelled", "rejected", "submit_failed"}
MAX_TEXT = 4000
MAX_ACTIVE_PER_PROJECT = 2
MAX_ACTIVE_TOTAL = 3
MAX_PER_HOUR = 20
STARTUP_GRACE = 180  # seconds a new session may take before its first transcript entry
CONFIRM_RE = re.compile(r"```aiconf-confirm\s*\n(.*?)```", re.S)
JOB_ID_RE = re.compile(r"\b[0-9a-f]{32}\b")


class CommandError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso_ms(value) -> str | None:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat(timespec="seconds")
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            return None
    return None


def _clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f"\n… [truncated, {len(text) - limit} more characters]"


# --------------------------------------------------------------------------- Pi Web client
class PiWebError(Exception):
    pass


class PiWeb:
    def __init__(self, base: str = PIWEB_URL, sessions_dir: Path = PIWEB_SESSIONS):
        self.base = base.rstrip("/")
        self.sessions_dir = Path(sessions_dir)
        self._running = (0.0, set(), set())
        self._paths: dict[str, Path] = {}
        self._lock = threading.Lock()

    def _request(self, method: str, path: str, body=None, timeout: float = 90):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            try:
                detail = json.loads(detail).get("error", detail)
            except ValueError:
                pass
            raise PiWebError(f"PiWeb returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PiWebError(f"PiWeb is unreachable: {exc}") from exc
        try:
            return json.loads(raw or b"{}")
        except ValueError as exc:
            raise PiWebError("PiWeb returned a non-JSON response") from exc

    def new_session(self, cwd: str, message: str, tool_names: list[str] | None) -> str:
        body = {"cwd": cwd, "type": "prompt", "message": message}
        if tool_names is not None:
            body["toolNames"] = tool_names
        result = self._request("POST", "/api/agent/new", body, timeout=180)
        if not result.get("success") or not result.get("sessionId"):
            raise PiWebError(result.get("error") or "PiWeb did not accept the command")
        return str(result["sessionId"])

    def prompt(self, session_id: str, message: str):
        result = self._request("POST", f"/api/agent/{session_id}", {"type": "prompt", "message": message}, timeout=180)
        if not result.get("success"):
            raise PiWebError(result.get("error") or "PiWeb did not accept the message")

    def abort(self, session_id: str):
        self._request("POST", f"/api/agent/{session_id}", {"type": "abort"}, timeout=30)

    def running(self) -> tuple[set, set]:
        with self._lock:
            stamp, running, awaiting = self._running
            if time.monotonic() - stamp < 1.0:
                return running, awaiting
        data = self._request("GET", "/api/agent/running", timeout=10)
        running = set(data.get("runningSessionIds") or [])
        awaiting = set(data.get("awaitingInputSessionIds") or [])
        with self._lock:
            self._running = (time.monotonic(), running, awaiting)
        return running, awaiting

    def session_file(self, session_id: str) -> Path | None:
        if not re.fullmatch(r"[0-9a-f-]{8,64}", session_id):
            return None
        cached = self._paths.get(session_id)
        if cached and cached.is_file():
            return cached
        matches = sorted(self.sessions_dir.glob(f"*/*_{session_id}.jsonl"))
        if matches:
            self._paths[session_id] = matches[0]
            return matches[0]
        return None


# --------------------------------------------------------------------------- transcript parsing
def agent_role(tool: str, args: dict) -> str:
    inner = str(args.get("tool") or args.get("name") or "") if tool == "mcp" else tool
    name = inner.lower()
    if name.startswith("apd_") or "draw_figures" in name or "prepare_contracts" in name:
        return "APD writing agent"
    if name.startswith("apr_") or "review_digest" in name:
        return "APR review agent"
    if "gemcp" in name or "experiment" in name:
        return "Experiment agent"
    if name.startswith("style") or name.startswith("manuscript_") or name.startswith("corpus"):
        return "Style agent"
    if tool in {"read", "grep", "find", "ls", "ffgrep", "fffind"}:
        return "Reading research records"
    if tool in {"bash", "edit", "write"}:
        return "Execution (shell & files)"
    if tool in {"web_search", "fetch_content", "source_check", "get_search_content"}:
        return "Literature search"
    if tool == "Agent" or tool.startswith("subagent"):
        return "Sub-agent"
    if tool == "ask_user":
        return "Waiting for you"
    if tool.startswith("remote_"):
        return "Remote fleet worker"
    if tool == "mcp":
        return f"MCP {inner}" if inner else "MCP gateway"
    return tool


def _brief_args(tool: str, args: dict) -> str:
    if not isinstance(args, dict):
        return ""
    if tool == "mcp":
        inner = args.get("tool") or args.get("search") or args.get("describe") or args.get("server") or ""
        return f"{inner}"
    for key in ("command", "path", "pattern", "query", "url", "question", "description", "prompt"):
        if key in args and args[key]:
            return _clip(str(args[key]).replace("\n", " "), 160)
    return ""


def parse_transcript(path: Path) -> dict:
    events, texts, job_ids = [], [], set()
    model, cost, tokens = None, 0.0, 0
    started = None
    last_assistant = None
    pending_ask = None
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            kind = row.get("type")
            if kind == "session":
                started = row.get("timestamp")
            elif kind == "model_change":
                model = f"{row.get('provider')}/{row.get('modelId')}"
            elif kind != "message":
                continue
            message = row.get("message") or {}
            role = message.get("role")
            when = _iso_ms(message.get("timestamp")) or _iso_ms(row.get("timestamp"))
            if role == "user":
                events.append({"time": when, "kind": "prompt", "title": "Instruction delivered to the agent"})
                pending_ask = None
            elif role == "assistant":
                last_assistant = message
                usage = message.get("usage") or {}
                tokens += int(usage.get("totalTokens") or 0)
                cost += float(((usage.get("cost") or {}).get("total")) or 0)
                if message.get("model"):
                    model = f"{message.get('provider')}/{message.get('model')}"
                for part in message.get("content") or []:
                    if part.get("type") == "text" and part.get("text", "").strip():
                        job_ids.update(JOB_ID_RE.findall(part["text"]))
                        events.append({"time": when, "kind": "message", "title": "Agent update",
                                       "detail": _clip(part["text"].strip(), 600)})
                    elif part.get("type") == "toolCall":
                        args = part.get("arguments") if isinstance(part.get("arguments"), dict) else {}
                        name = part.get("name") or "tool"
                        events.append({"time": when, "kind": "tool", "id": part.get("id"), "tool": name,
                                       "role": agent_role(name, args), "title": f"{name} · {agent_role(name, args)}",
                                       "detail": _brief_args(name, args)})
                        job_ids.update(JOB_ID_RE.findall(json.dumps(args)))
                        if name == "ask_user":
                            pending_ask = {"question": str(args.get("question") or ""),
                                           "options": [str(o) for o in (args.get("options") or [])][:6],
                                           "multi": bool(args.get("multi_select"))}
                stop = message.get("stopReason")
                if stop in {"error", "aborted", "length"}:
                    events.append({"time": when, "kind": "error", "title": f"Run ended: {stop}",
                                   "detail": _clip(str(message.get("errorMessage") or ""), 400)})
            elif role == "toolResult":
                text = " ".join(p.get("text", "") for p in message.get("content") or [] if p.get("type") == "text")
                job_ids.update(JOB_ID_RE.findall(text))
                events.append({"time": when, "kind": "result", "tool": message.get("toolName"),
                               "error": bool(message.get("isError")),
                               "title": f"{message.get('toolName')} {'failed' if message.get('isError') else 'finished'}",
                               "detail": _clip(text.strip(), 300)})
    final_text = ""
    stop_reason = None
    if last_assistant:
        stop_reason = last_assistant.get("stopReason")
        final_text = "\n\n".join(p.get("text", "") for p in last_assistant.get("content") or []
                                 if p.get("type") == "text").strip()
    return {"started": _iso_ms(started), "model": model, "cost": round(cost, 4), "tokens": tokens,
            "events": events, "finalText": final_text, "stopReason": stop_reason,
            "errorMessage": (last_assistant or {}).get("errorMessage"),
            "pendingAsk": pending_ask, "jobIds": sorted(job_ids),
            "hasAssistant": last_assistant is not None}


def parse_confirmation(text: str) -> dict | None:
    match = CONFIRM_RE.search(text or "")
    if not match:
        return None
    raw = match.group(1).strip()
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        data = {"summary": _clip(raw, 800), "unparsed": True}
    return {"summary": str(data.get("summary") or ""), "actions": [str(a) for a in data.get("actions") or []][:12],
            "tools": [str(a) for a in data.get("tools") or []][:12], "estimatedCost": str(data.get("estimated_cost") or ""),
            "risk": str(data.get("risk") or ""), "modifies": [str(a) for a in data.get("modifies") or []][:12],
            "unparsed": bool(data.get("unparsed"))}


# --------------------------------------------------------------------------- prompts
PLAN_PROTOCOL = """You are the planning step of an AI Conference research command, running inside Pi Web.
In this step you have NO tools: you cannot read files, run code, call APD/APR, launch experiments or
contact anyone. Work only from the real research records quoted below (each excerpt names its source).

Rules
- Never invent results, scores, citations or file contents that are not in the excerpts. If something
  needed is missing, say exactly what is missing.
- Write your deliverable in Markdown, concise and specific to this project.
- If fulfilling the instruction requires ANY action (running or extending experiments, calling APD to
  write or revise the paper, running an APR review, editing proposal/paper/source files, spending GPU or
  model budget), do not claim it was done. Give the plan, then end your answer with exactly one block:

```aiconf-confirm
{"summary": "one sentence", "actions": ["step 1", "step 2"], "tools": ["e.g. apd_write_paper"],
 "estimated_cost": "honest estimate, e.g. model calls / GPU hours", "risk": "what could change or break",
 "modifies": ["records or paths that would be created or changed"]}
```

  A human must approve that block before anything runs. If no action is needed, do not include the block.
"""

EXEC_PROTOCOL = """You are executing an APPROVED AI Conference research command inside Pi Web.
A human operator approved the plan below. Use your normal tools (APD/APR through the apd-apr MCP tools,
experiments through Gemcp, which has its own owner confirmation) to carry out exactly that plan.

Hard rules
- Do only the approved actions. Anything else, or any extra cost beyond the approved estimate, requires
  the ask_user tool first; stop and wait for the answer.
- Respect project controls you find (WRITE_HOLD, EXP_PAUSE, LOOP_CONTROL.md, AGENTS.md). If one forbids an
  approved action, stop and report instead of working around it.
- Never delete, overwrite or rewrite historical records, archived versions, reviews or experiment logs.
- The research project lives in {workspace} (your working folder is separate). Read its control files
  there first (LOOP_CONTROL.md, AGENTS.md, WRITE_HOLD, EXP_PAUSE) and pass absolute project paths to tools.
- When an immutable Verified Handoff Bundle is pinned below (`bundle_dir` + `manifest.json`), treat that
  read-only bundle as the single authoritative source of truth for `proposal.md`, `proposal_finalization.json`,
  `proposal-requirements.json`, `execution-protocol.json`, `rq-contract.json`, `workspace-capabilities.json`,
  and `proposal-literature.json`, and follow its confirmed claims, baselines, falsification rules and hardware
  constraints. Do not modify or deviate from that locked protocol without operator authorization.
- For APD/APR downstream handoff: export clean long-format CSV tables
  (`group,method,dataset,metric,value,std,n,unit,higher_is_better,uncertainty,protocol`) into
  `{workspace}/paper/data/` aligned 1:1 with `paper/paper.yaml` `presentation.chart_requests`, append a sealed
  experiment hand-off JSONL line to `{workspace}/HANDOFF.jsonl` carrying `protocol_sha` from
  `proposal_finalization.json`, and do NOT list a custom `execution-record.json` in `writing.material_files`
  unless it matches APD's per-arm evidence ledger schema (otherwise APD's `executed_method_audit` will block APR).
- Put new files you create for this command in {outputs} unless the approved plan names another path.
- Finish with a short report: what was done, created files (absolute paths), APD/APR/Gemcp job ids,
  and anything still pending.
"""


# --------------------------------------------------------------------------- command store
class CommandStore:
    def __init__(self, projects: dict, snapshot, piweb: PiWeb | None = None, state_dir: Path = STATE_DIR,
                 root: Path | None = None):
        """``projects``: id -> config (workspace path); ``snapshot``: callable returning the catalog."""
        self.projects = projects
        self.snapshot = snapshot
        self.piweb = piweb or PiWeb()
        self.dir = Path(state_dir)
        self.root = Path(root) if root is not None else settings.research_root()
        self.lock = threading.RLock()
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)

    # ---- persistence
    def _path(self, cid: str) -> Path:
        if not re.fullmatch(r"cmd-\d{8}-\d{6}-[0-9a-f]{6}", cid):
            raise CommandError(404, "Unknown command")
        return self.dir / cid

    def _load(self, cid: str) -> dict:
        try:
            return json.loads((self._path(cid) / "command.json").read_text())
        except (OSError, ValueError) as exc:
            raise CommandError(404, "Unknown command") from exc

    def _save(self, record: dict):
        folder = self._path(record["id"])
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / "command.json.tmp"
        tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False))
        tmp.replace(folder / "command.json")

    def _all(self) -> list[dict]:
        out = []
        for child in sorted(self.dir.glob("cmd-*/command.json")):
            try:
                out.append(json.loads(child.read_text()))
            except (OSError, ValueError):
                continue
        return out

    def _cwd(self, pid: str) -> str:
        """Pi Web working folder for a project's command sessions.

        Kept outside the research workspace so Pi Web's per-folder state (session grouping,
        project memory such as .pi/dreaming) never lands among the research records.
        """
        folder = self.dir.parent / "piweb-cwd" / pid
        folder.mkdir(parents=True, exist_ok=True)
        return str(folder)

    # ---- context
    def _project(self, pid: str) -> dict:
        if pid not in self.projects:
            raise CommandError(404, "Unknown real project")
        for project in self.snapshot().get("projects", []):
            if project.get("id") == pid:
                return project
        raise CommandError(503, "Project records are not available")

    def _read(self, asset, limit: int) -> str:
        label = (asset or {}).get("label")
        if not label:
            return "(not available)"
        try:
            path = (self.root / label).resolve()
            if not path.is_relative_to(self.root):
                return "(not available)"
            return _clip(path.read_text(encoding="utf-8", errors="replace"), limit)
        except OSError:
            return "(could not be read)"

    def _findings(self, asset) -> list[str]:
        label = (asset or {}).get("label")
        if not label:
            return []
        try:
            data = json.loads((self.root / label).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        out = []
        for f in (data.get("findings") or [])[:40]:
            title = f.get("title"); action = f.get("required_action")
            title = title.get("primary") if isinstance(title, dict) else title
            action = action.get("primary") if isinstance(action, dict) else action
            out.append(f"- {f.get('id')} [{f.get('severity')}, {f.get('disposition')}, {f.get('location')}] {title} — required: {_clip(str(action or ''), 300)}")
        return out

    def _workspace_dir(self, pid: str) -> Path | None:
        cfg = self.projects.get(pid) or {}
        rel = cfg.get("workspace")
        if not rel:
            return None
        try:
            ws = (self.root / rel).resolve()
            root = self.root.resolve()
            if not ws.is_relative_to(root) or not ws.is_dir():
                return None
            return ws
        except OSError:
            return None

    def _read_ws_file(self, workspace: Path | None, rel_path: str, limit: int) -> str | None:
        if workspace is None:
            return None
        try:
            path = (workspace / rel_path).resolve()
            if not path.is_relative_to(workspace) or not path.is_file():
                return None
            return _clip(path.read_text(encoding="utf-8", errors="replace"), limit)
        except OSError:
            return None

    def _read_ws_literature_brief(self, workspace: Path | None, limit: int = 4000) -> str | None:
        if workspace is None:
            return None
        try:
            path = (workspace / "proposal-literature.json").resolve()
            if not path.is_relative_to(workspace) or not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        sources = data.get("sources") if isinstance(data, dict) else None
        if not isinstance(sources, list) or not sources:
            return None
        lines = [f"proposal_sha256: {data.get('proposal_sha256') or 'unrecorded'} · {len(sources)} verified references"]
        for s in sources[:30]:
            if not isinstance(s, dict):
                continue
            sid = s.get("id") or ""
            year = s.get("year") or ""
            title = str(s.get("title") or "").strip()
            url = str(s.get("url") or "").strip()
            lines.append(f"- [{sid}] ({year}) {title}" + (f" — {url}" if url else ""))
        return _clip("\n".join(lines), limit)

    def context(self, pid: str, stage: str, *, handoff_bundle_dir: Path | None = None) -> str:
        p = self._project(pid)
        real = p.get("real") or {}
        workspace = self._workspace_dir(pid)
        handoff_source = handoff_bundle_dir if (handoff_bundle_dir is not None and handoff_bundle_dir.is_dir()) else workspace
        parts = [f"# Project {p.get('name')} — {p.get('title')}",
                 f"Status marker: {p.get('status')} ({p.get('statusNote')}). Running jobs: "
                 + (", ".join(f"{j['kind']} {j['request']}" for j in real.get("runningJobs", [])) or "none"),
                 f"Records: {len(p.get('versions', []))} APD builds, {len(p.get('reviews', []))} APR reviews, "
                 f"{len(real.get('handoffs', []))} experiment hand-offs, {len(real.get('tables', []))} result tables."]
        parts.append("## Core contributions (paper.yaml)\n" + "\n".join(
            f"- {i.get('title')}: {i.get('evidence') if isinstance(i.get('evidence'), str) else (i.get('evidence') or {}).get('primary', '')}"
            for i in p.get("innovations", [])))
        proposal_limit = 20000 if stage in {"proposal", "experiments", "general"} else 8000
        bundle_proposal = self._read_ws_file(handoff_bundle_dir, "proposal.md", proposal_limit) if handoff_bundle_dir else None
        if bundle_proposal is not None:
            parts.append(f"## Research proposal {p.get('proposalVersion')} (immutable handoff bundle: {handoff_bundle_dir / 'proposal.md'})\n"
                         + bundle_proposal)
        else:
            parts.append(f"## Research proposal {p.get('proposalVersion')} (source: {(p.get('proposal') or {}).get('label')})\n"
                         + self._read(p.get("proposal"), proposal_limit))

        # Inject finalized Proposal Loop handoff package so PiWeb Plan (no tools) sees the exact upstream/downstream contract
        # across proposal, experiments, paper, review (APR -> next-round iteration), and general stages.
        # When an immutable `handoff_bundle_dir` was snapshotted for this command, read strictly from that snapshot.
        if handoff_source is not None and stage in {"proposal", "experiments", "paper", "review", "general"}:
            if handoff_bundle_dir is not None:
                manifest_text = self._read_ws_file(handoff_bundle_dir, "manifest.json", 4000)
                if manifest_text:
                    parts.append(f"## Immutable handoff bundle manifest ({handoff_bundle_dir / 'manifest.json'})\n```json\n{manifest_text}\n```")
            handoff_specs = [
                ("proposal_finalization.json", "Finalized proposal receipt (proposal_finalization.json)", 4000),
                ("proposal-requirements.json", "Confirmed protocol requirements (proposal-requirements.json)", 9000 if stage == "experiments" else 5000),
                ("execution-protocol.json", "Execution protocol, baselines & falsification rules (execution-protocol.json)", 8000 if stage == "experiments" else 4000),
                ("rq-contract.json", "Locked Research Question Contract (rq-contract.json)", 4000),
                ("workspace-capabilities.json", "Workspace hardware & software capabilities (workspace-capabilities.json)", 3000),
            ]
            for fname, heading, lim in handoff_specs:
                content = self._read_ws_file(handoff_source, fname, lim)
                if content:
                    parts.append(f"## {heading}\n```json\n{content}\n```")
            if stage != "review":
                lit_brief = self._read_ws_literature_brief(handoff_source, 4000)
                if lit_brief:
                    parts.append(f"## Verified proposal literature registry (proposal-literature.json)\n{lit_brief}")
        versions = sorted(p.get("versions", []), key=lambda v: v.get("date") or "")[-5:]
        parts.append("## Latest APD builds\n" + "\n".join(
            f"- {v['id']} · {v.get('date')} · {v.get('kind')} · pages {v.get('pages')} · inputs: {'; '.join(v.get('reasons') or []) or 'none recorded'}"
            for v in versions))
        review = p.get("latestReview")
        if review:
            parts.append(f"## Latest APR review of {review.get('version')} ({review.get('date')}), seven dimensions: "
                         + ", ".join(f"{k} {v}" for k, v in (review.get("dimensions") or {}).items())
                         + f"\nSource: {(review.get('report') or {}).get('label')}\n"
                         + self._read(review.get("report"), 30000 if stage == "review" else 14000 if stage in {"paper", "general"} else 4000))
            findings = self._findings(review.get("findingsSource"))
            if findings:
                parts.append(f"## All {len(findings)} structured findings of that review (findings.json)\n" + "\n".join(findings))
        handoffs = sorted(real.get("handoffs", []), key=lambda h: h.get("time") or "")[-8:]
        if handoffs:
            parts.append("## Latest experiment hand-offs (HANDOFF.jsonl)\n" + "\n".join(
                f"- {h.get('time')} {h.get('identity')} ({h.get('kind')}, seal_ok={h.get('sealOk')}): {_clip(h.get('summary') or '', 700)}"
                for h in handoffs))
        tables = real.get("tables", [])
        if tables:
            parts.append("## Exported result tables (paper/data)\n" + "\n".join(
                f"- {t['name']}: {t['rows']} rows; groups {', '.join(g['name'] for g in t.get('groups', [])[:6])}" for t in tables[:80]))
        if stage == "experiments":
            for doc in (real.get("documents", {}).get("experiments") or [])[:2]:
                parts.append(f"## {doc['title']} (excerpt)\n" + self._read(doc.get("asset"), 6000))
        return _clip("\n\n".join(parts), 90000)

    # ---- state
    def _phase_view(self, record: dict, index: int) -> dict:
        phase = record["phases"][index]
        sid = phase.get("sessionId")
        path = self.piweb.session_file(sid) if sid else None
        parsed = parse_transcript(path) if path else None
        try:
            running, awaiting = self.piweb.running()
            reachable = True
        except PiWebError:
            running, awaiting, reachable = set(), set(), False
        if sid in running:
            state = "running"
        elif parsed and (sid in awaiting or (parsed["pendingAsk"] and parsed["stopReason"] == "toolUse")):
            state = "awaiting_input"
        elif parsed and parsed["stopReason"] in {"error", "aborted", "length"}:
            state = "failed"
        elif parsed and parsed["hasAssistant"] and parsed["stopReason"] == "stop":
            state = "finished"
        elif not reachable:
            state = "unknown"
        else:
            age = time.time() - datetime.fromisoformat(phase["startedAt"]).timestamp()
            state = "starting" if age < STARTUP_GRACE else "failed"
        return {"phase": phase, "state": state, "parsed": parsed, "piwebReachable": reachable}

    def _materialize(self, record: dict, index: int, view: dict) -> bool:
        """Save a finished phase's final answer as a command artifact (once)."""
        phase = record["phases"][index]
        if phase.get("artifact") or view["state"] != "finished" or not view["parsed"]["finalText"]:
            return False
        name = f"{index + 1:02d}-{phase['kind']}-report.md"
        folder = self._path(record["id"]) / "outputs"
        folder.mkdir(parents=True, exist_ok=True)
        header = (f"<!-- AI Conference command {record['id']} · phase {index + 1} ({phase['kind']}) · "
                  f"PiWeb session {phase['sessionId']} · model {view['parsed']['model']} · saved {_now()} -->\n\n")
        (folder / name).write_text(header + view["parsed"]["finalText"] + "\n", encoding="utf-8")
        phase["artifact"] = name
        return True

    def view(self, cid: str, detail: bool = False) -> dict:
        with self.lock:
            record = self._load(cid)
            views = [self._phase_view(record, i) for i in range(len(record["phases"]))]
            changed = any(self._materialize(record, i, v) for i, v in enumerate(views))
            confirmation = None
            last = views[-1] if views else None
            status = record.get("status") or "submitting"
            decision = (record.get("decision") or {}).get("status")
            awaiting_exec = decision == "approved" and not any(ph["kind"].startswith("execute") for ph in record["phases"])
            if status not in TERMINAL and awaiting_exec:
                # Approved; Pi Web is still creating the execution session.
                status = "executing"
            elif status not in TERMINAL and decision == "approval_failed":
                status = "failed"
                if record.get("status") != status:
                    record.update(status=status, finishedAt=_now(), error=(record.get("decision") or {}).get("executionError"))
                    changed = True
            elif status not in TERMINAL and last:
                kind = last["phase"]["kind"]
                if last["state"] in {"starting", "running"}:
                    status = "planning" if kind in {"plan", "plan-reply"} else "executing"
                elif last["state"] == "awaiting_input":
                    status = "awaiting_input"
                elif last["state"] == "failed":
                    status = "failed"
                elif last["state"] == "finished":
                    confirmation = parse_confirmation(last["parsed"]["finalText"]) if kind in {"plan", "plan-reply"} else None
                    status = "awaiting_confirmation" if confirmation and (record.get("decision") or {}).get("status") != "approved" else "completed"
                else:
                    status = "unknown"
                if status in TERMINAL and record.get("status") != status:
                    record["status"], record["finishedAt"] = status, _now()
                    changed = True
            if changed:
                self._save(record)
            if status == "awaiting_confirmation" or record.get("status") == "rejected":
                for v in reversed(views):
                    if v["phase"]["kind"] in {"plan", "plan-reply"} and v["parsed"]:
                        confirmation = parse_confirmation(v["parsed"]["finalText"])
                        break
            current = {"tool": "starting", "role": "PiWeb is starting the execution session", "detail": ""} if awaiting_exec and status == "executing" else None
            if not current and last and last["parsed"] and status in {"planning", "executing"}:
                tools = [e for e in last["parsed"]["events"] if e["kind"] == "tool"]
                if tools:
                    current = {"tool": tools[-1]["tool"], "role": tools[-1]["role"], "detail": tools[-1]["detail"]}
            events, cost, tokens, models, job_ids = [], 0.0, 0, [], set()
            for i, v in enumerate(views):
                if not v["parsed"]:
                    continue
                cost += v["parsed"]["cost"]
                tokens += v["parsed"]["tokens"]
                if v["parsed"]["model"] and v["parsed"]["model"] not in models:
                    models.append(v["parsed"]["model"])
                if v["phase"]["kind"] in {"execute", "execute-reply"}:
                    job_ids.update(v["parsed"]["jobIds"])
                for e in v["parsed"]["events"]:
                    events.append({**e, "phase": i + 1, "phaseKind": v["phase"]["kind"]})
            outputs = self._path(cid) / "outputs"
            artifacts = []
            if outputs.is_dir():
                for f in sorted(outputs.rglob("*")):
                    if f.is_file() and not f.is_symlink():
                        rel = str(f.relative_to(outputs))
                        artifacts.append({"name": rel, "bytes": f.stat().st_size, "modified": _iso_ms(f.stat().st_mtime * 1000),
                                          "url": f"/api/commands/{cid}/artifact?name={urllib.request.quote(rel)}"})
            ask = last["parsed"]["pendingAsk"] if last and last["parsed"] and status == "awaiting_input" else None
            out = {"id": cid, "project": record["project"], "stage": record["stage"], "text": record["text"],
                   "createdAt": record["createdAt"], "finishedAt": record.get("finishedAt"), "status": status,
                   "decision": record.get("decision"), "confirmation": confirmation, "ask": ask, "current": current,
                   "handoff": record.get("handoff"),
                   "phases": [{"index": i + 1, "kind": v["phase"]["kind"], "sessionId": v["phase"]["sessionId"],
                               "toolMode": v["phase"]["toolMode"], "startedAt": v["phase"]["startedAt"], "state": v["state"],
                               "model": (v["parsed"] or {}).get("model"), "artifact": v["phase"].get("artifact")}
                              for i, v in enumerate(views)],
                   "agent": "PiWeb agent" + (f" · {models[-1]}" if models else ""),
                   "cost": round(cost, 4), "tokens": tokens, "jobIds": sorted(job_ids), "artifacts": artifacts,
                   "error": record.get("error") or (views[-1]["parsed"] or {}).get("errorMessage") if views and status == "failed" else record.get("error"),
                   "recent": [e for e in events if e["kind"] in {"tool", "result", "error"}][-6:],
                   "piwebReachable": all(v["piwebReachable"] for v in views) if views else True}
            if detail:
                out["events"] = events
            return out

    def list(self, pid: str) -> list[dict]:
        records = [r for r in self._all() if r.get("project") == pid]
        records.sort(key=lambda r: r["createdAt"], reverse=True)
        return [self.view(r["id"]) for r in records[:30]]

    def active(self, pid: str | None = None) -> list[dict]:
        out = []
        for r in self._all():
            if r.get("status") in TERMINAL or (pid and r.get("project") != pid):
                continue
            out.append(r)
        return out

    def _workspace_path(self, pid: str) -> Path:
        return self.root / self.projects[pid]["workspace"]

    def _validate_handoff_gate(
        self,
        pid: str,
        stage: str,
        *,
        expected_handoff: dict | None = None,
        require_handoff: bool = False,
    ) -> dict | None:
        """Unified handoff validation gate shared by Proposal first-round (`experiments`),
        APR next-round (`review`), and `paper` commands."""
        ws = self._workspace_path(pid)
        present = handoff_contract.has_workspace_handoff(ws)
        require_ready = bool(require_handoff) or bool(expected_handoff) or (
            stage in {"experiments", "review", "paper"} and present
        )
        if not require_ready and not (present and stage != "proposal"):
            return None
        state = handoff_contract.inspect_workspace_handoff(ws)
        if not state or not state.get("ready"):
            if require_ready:
                detail = "; ".join((state or {}).get("errors") or ["Handoff package is missing or invalid"])
                raise CommandError(409, f"Cannot start {stage} command: handoff package is not executable ({detail}).")
            return None
        fp = dict(state["fingerprint"])
        if isinstance(expected_handoff, dict):
            subset = {
                k: expected_handoff.get(k)
                for k in handoff_contract.FINGERPRINT_FIELDS
                if expected_handoff.get(k) is not None
            }
            if subset:
                diffs = handoff_contract.fingerprint_mismatches(subset, {k: fp.get(k) for k in subset})
                if diffs:
                    raise CommandError(
                        409,
                        "Workspace handoff package changed before planning (" + "; ".join(diffs) + "). Reload and try again.",
                    )
        return state

    def _verify_handoff_before_approval(self, record: dict) -> None:
        ws = self._workspace_path(record["project"])
        locked = record.get("handoff")
        if locked:
            bundle_dir_raw = locked.get("bundleDir")
            if bundle_dir_raw:
                bundle_errs = handoff_contract.verify_handoff_bundle(Path(bundle_dir_raw), locked)
                if bundle_errs:
                    raise CommandError(
                        409,
                        "Cannot approve execution: immutable handoff bundle failed integrity check ("
                        + "; ".join(bundle_errs)
                        + "). Create a new plan.",
                    )
            state = handoff_contract.inspect_workspace_handoff(ws)
            if not state or not state.get("ready"):
                detail = "; ".join((state or {}).get("errors") or ["Handoff package is missing or invalid"])
                raise CommandError(
                    409,
                    f"Cannot approve execution: workspace handoff package is no longer valid ({detail}). Fix the package and create a new plan.",
                )
            diffs = handoff_contract.fingerprint_mismatches(locked, state["fingerprint"])
            if diffs:
                raise CommandError(
                    409,
                    "Cannot approve execution: workspace handoff package changed after planning ("
                    + "; ".join(diffs)
                    + "). Create a new plan for the updated proposal.",
                )
            return
        if record.get("stage") in {"experiments", "review", "paper"} and handoff_contract.has_workspace_handoff(ws):
            raise CommandError(
                409,
                "Cannot approve execution: a proposal handoff package was added to the workspace after this plan was created. Create a new plan.",
            )

    # ---- actions
    def create(
        self,
        pid: str,
        stage: str,
        text: str,
        *,
        expected_handoff: dict | None = None,
        require_handoff: bool = False,
    ) -> dict:
        text = (text or "").strip()
        if stage not in STAGES:
            raise CommandError(400, "Unknown stage")
        if not text or len(text) > MAX_TEXT:
            raise CommandError(400, f"Instruction must be 1-{MAX_TEXT} characters")
        project = self._project(pid)
        handoff_state = self._validate_handoff_gate(
            pid,
            stage,
            expected_handoff=expected_handoff,
            require_handoff=require_handoff,
        )
        bundle_dir: Path | None = None
        with self.lock:
            live = [self.view(r["id"]) for r in self.active()]
            live = [v for v in live if v["status"] not in TERMINAL]
            if sum(v["project"] == pid for v in live) >= MAX_ACTIVE_PER_PROJECT or len(live) >= MAX_ACTIVE_TOTAL:
                raise CommandError(429, "Too many commands are still active. Wait for one to finish or cancel it.")
            hour_ago = time.time() - 3600
            if sum(datetime.fromisoformat(r["createdAt"]).timestamp() > hour_ago for r in self._all()) >= MAX_PER_HOUR:
                raise CommandError(429, "Hourly command limit reached")
            cid = f"cmd-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
            handoff_lock = None
            if handoff_state is not None:
                ws = self._workspace_path(pid)
                bundle_dir = self._path(cid) / "handoff-bundle"
                try:
                    snap = handoff_contract.snapshot_handoff_bundle(ws, bundle_dir, handoff_state)
                except (OSError, ValueError) as exc:
                    raise CommandError(409, f"Failed to snapshot immutable handoff bundle: {exc}") from exc
                handoff_lock = {**snap, "lockedAt": _now()}
            record = {"id": cid, "project": pid, "stage": stage, "text": text, "createdAt": _now(), "phases": [],
                      "status": None, "decision": None, "handoff": handoff_lock,
                      "baseline": {"versions": [v["id"] for v in project.get("versions", [])],
                                   "reviews": [r["id"] for r in project.get("reviews", [])]}}
            self._save(record)
        message = (PLAN_PROTOCOL + f"\n# Command {cid} · stage: {stage}\n\n## Instruction from the researcher\n{text}\n\n"
                   + "# Real research records (excerpts, read-only)\n\n"
                   + self.context(pid, stage, handoff_bundle_dir=bundle_dir))
        cwd = self._cwd(pid)
        try:
            sid = self.piweb.new_session(cwd, message, tool_names=[])
        except PiWebError as exc:
            with self.lock:
                record = self._load(cid)
                record.update(status="submit_failed", error=str(exc), finishedAt=_now())
                self._save(record)
            raise CommandError(502, f"Command saved but PiWeb did not accept it: {exc}") from exc
        with self.lock:
            record = self._load(cid)
            record["phases"].append({"kind": "plan", "sessionId": sid, "toolMode": "none", "startedAt": _now()})
            self._save(record)
        return self.view(cid)

    def decide(self, cid: str, approve: bool, note: str, execution_blocked: str | None) -> dict:
        with self.lock:
            current = self.view(cid)
            if current["status"] != "awaiting_confirmation":
                raise CommandError(409, "This command is not waiting for confirmation")
            record = self._load(cid)
            note = (note or "").strip()[:1000]
            if not approve:
                record["decision"] = {"status": "rejected", "at": _now(), "note": note}
                record.update(status="rejected", finishedAt=_now())
                self._save(record)
                return self.view(cid)
            if execution_blocked:
                raise CommandError(409, execution_blocked)
            self._verify_handoff_before_approval(record)
            record["decision"] = {"status": "approved", "at": _now(), "note": note}
            record["status"] = None
            record.pop("finishedAt", None)
            self._save(record)
            plan_view = next(v for v in reversed([self._phase_view(record, i) for i in range(len(record["phases"]))])
                             if v["phase"]["kind"] in {"plan", "plan-reply"})
        outputs = self._path(cid) / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        locked = record.get("handoff") or {}
        handoff_banner = (
            f"\n## Verified Handoff Bundle (Immutable · Plan/Approve/Execute Locked)\n"
            f"- bundle_dir: {locked.get('bundleDir')}\n"
            f"- manifest: {Path(locked['bundleDir']) / 'manifest.json' if locked.get('bundleDir') else 'n/a'}\n"
            f"- draft_id: {locked.get('draft_id')}\n"
            f"- version: {locked.get('version')}\n"
            f"- proposal_sha256: {locked.get('proposal_sha256')}\n"
            f"- requirements_sha256: {locked.get('requirements_sha256')}\n"
            f"- bundle_sha256: {locked.get('bundle_sha256')}\n"
            if locked
            else ""
        )
        message = (EXEC_PROTOCOL.replace("{outputs}", str(outputs)).replace("{workspace}", str(self.root / self.projects[record["project"]]["workspace"]))
                   + f"\n# Command {cid} · project {record['project']} · stage {record['stage']}{handoff_banner}\n\n## Original instruction\n{record['text']}\n\n"
                   + f"## Approved plan (from the planning step)\n{plan_view['parsed']['finalText']}\n\n"
                   + f"## Operator note\n{note or '(none)'}\n")
        cwd = self._cwd(record["project"])
        try:
            sid = self.piweb.new_session(cwd, message, tool_names=None)
        except PiWebError as exc:
            with self.lock:
                record = self._load(cid)
                record["decision"]["executionError"] = str(exc)
                record["decision"]["status"] = "approval_failed"
                self._save(record)
            raise CommandError(502, f"Approval recorded but PiWeb did not start execution: {exc}") from exc
        with self.lock:
            record = self._load(cid)
            record["phases"].append({"kind": "execute", "sessionId": sid, "toolMode": "full", "startedAt": _now()})
            self._save(record)
        return self.view(cid)

    def reply(self, cid: str, message: str) -> dict:
        message = (message or "").strip()
        if not message or len(message) > MAX_TEXT:
            raise CommandError(400, f"Reply must be 1-{MAX_TEXT} characters")
        with self.lock:
            view = self.view(cid)
            if view["status"] not in {"awaiting_input", "awaiting_confirmation", "completed"} or not view["phases"]:
                raise CommandError(409, "This command cannot take a reply now")
            record = self._load(cid)
            last = record["phases"][-1]
        base = "plan" if last["kind"].startswith("plan") else "execute"
        if view["status"] == "completed" and base == "execute":
            raise CommandError(409, "Execution finished. Submit a new command instead.")
        self.piweb.prompt(last["sessionId"], message)
        with self.lock:
            record = self._load(cid)
            record["phases"].append({"kind": f"{base}-reply", "sessionId": last["sessionId"], "toolMode": last["toolMode"],
                                     "startedAt": _now(), "reply": message[:1000]})
            record["status"] = None
            record.pop("finishedAt", None)
            self._save(record)
        return self.view(cid)

    def cancel(self, cid: str) -> dict:
        with self.lock:
            view = self.view(cid)
            if view["status"] in TERMINAL:
                raise CommandError(409, "Command already finished")
            record = self._load(cid)
            sid = record["phases"][-1]["sessionId"] if record["phases"] else None
        if sid and view["status"] in {"planning", "executing"}:
            try:
                self.piweb.abort(sid)
            except PiWebError as exc:
                raise CommandError(502, f"PiWeb could not abort the run: {exc}") from exc
        with self.lock:
            record = self._load(cid)
            record.update(status="cancelled", finishedAt=_now())
            self._save(record)
        return self.view(cid)

    def artifact(self, cid: str, name: str) -> tuple[bytes, str]:
        outputs = (self._path(cid) / "outputs").resolve()
        target = (outputs / name).resolve()
        if not target.is_relative_to(outputs) or not target.is_file() or target.stat().st_size > 20_000_000:
            raise CommandError(404, "Artifact unavailable")
        suffix = target.suffix.lower()
        mime = {".pdf": "application/pdf", ".png": "image/png", ".svg": "text/plain; charset=utf-8",
                ".json": "application/json; charset=utf-8"}.get(suffix, "text/plain; charset=utf-8")
        return target.read_bytes(), mime


# --------------------------------------------------------------------------- change detection
def fingerprint(root: Path, workspace: str, extra: list[Path], jobs_db: Path) -> str:
    """Cheap signature of a project's research records; changes when new records appear."""
    ws = root / workspace
    paths = [ws / "HANDOFF.jsonl", ws / "WRITE_HOLD", ws / "paper/data", ws / "paper/build/paper.pdf",
             ws / "paper/evidence/mcp", ws / "paper/evidence/feedback", ws / "paper/paper.yaml", *extra]
    parts = []
    for p in paths:
        try:
            st = p.stat()
            parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{p.name}:-")
    try:
        with sqlite3.connect(f"file:{jobs_db}?mode=ro", uri=True, timeout=2) as db:
            row = db.execute("SELECT count(*), max(created), max(finished), group_concat(status) FROM jobs WHERE project = ?",
                             (str(ws / "paper"),)).fetchone()
        parts.append(json.dumps(row))
    except sqlite3.Error:
        parts.append("jobs:-")
    return "|".join(parts)
