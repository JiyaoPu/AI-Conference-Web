from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import psutil
except ImportError:  # pragma: no cover - optional for proposal-only deployments
    psutil = None
from .redaction import redact_secrets


class HumanRequired(RuntimeError):
    def __init__(self, message: str, details=None):
        super().__init__(message)
        self.details = details or {}


class Interrupted(RuntimeError):
    pass


class Deferred(Interrupted):
    def __init__(self, reason, retry_at):
        super().__init__(reason)
        self.retry_at = retry_at


class ProcessFailure(RuntimeError):
    def __init__(self, label, exit_code, detail):
        super().__init__(f"{label} exited {exit_code}: {detail}")
        self.exit_code = exit_code


def parse_claude_output(raw: str) -> dict:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item.get("type") == "result":
                return item
        raise ValueError("Claude stream did not contain a final result record")


def request_json(url: str, token: str, body=None, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", errors="replace")[:3000]
        if exc.code in (401, 403):
            raise HumanRequired("Authentication or permission is required: " + message) from exc
        raise RuntimeError(message) from exc


def stop_process(identity: dict | None):
    """Kill only an owned PID with the original creation time, including its children."""
    if not identity or psutil is None:
        return
    try:
        parent = psutil.Process(identity["pid"])
        if abs(parent.create_time() - identity["created"]) > 0.01:
            return
        children = parent.children(recursive=True)
        for child in reversed(children):
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        parent.kill()
        psutil.wait_procs([parent, *children], timeout=5)
    except psutil.NoSuchProcess:
        pass


class Agents:
    def __init__(self, service):
        self.service = service

    def process(self, run: dict, command: list[str], label: str, *, stdin: str | None = None, env=None, timeout=None, monitor=None, model=False, progress_parent=False):
        from contextlib import nullcontext
        from .activity import model_activity, active_models, check_inflight
        svc, run_id = self.service, run["id"]
        root = svc.run_dir(run_id)
        logs = root / "logs"
        logs.mkdir(exist_ok=True)
        name = f"{int(time.time() * 1000)}-{label}"
        out_path, err_path = logs / f"{name}.out", logs / f"{name}.err"
        if stdin is not None:
            # Preserve the exact stdin bytes, including existing CRLFs.
            (logs / f"{name}.prompt.txt").write_bytes(stdin.encode("utf-8"))
        (logs / f"{name}.command.json").write_text(json.dumps({"argv": command, "cwd": str(root / "workspace"),
            "started_at": time.time(), "environment_keys": sorted((env or {}).keys())}, indent=2), encoding="utf-8")
        limit = timeout or run["config"]["stage_timeout_seconds"]
        task_deadline=svc.store.get(run_id).get("task_deadline")
        if task_deadline is not None:
            remaining=task_deadline-time.time()
            if remaining<=0:raise TimeoutError("Aggregate task/recovery wall deadline exhausted before starting a child process")
            if not (model or progress_parent): limit=min(limit,remaining)
        effective_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", **(env or {})}
        for name in list(effective_env):
            if re.search(r"(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|SECRET|PASSWORD|PRIVATE_KEY)$", name, re.I) and name not in (env or {}) and (name != "CLAUDE_CODE_OAUTH_TOKEN" or (env or {}).get("RESEARCH_LOOP_NUMERICAL")):
                effective_env.pop(name, None)
        # Never pass the service token into an experiment agent's environment.
        effective_env.pop("RESEARCH_LOOP_TOKEN", None)
        if (env or {}).get("RESEARCH_LOOP_NUMERICAL"):
            allowed={"PATH","SYSTEMROOT","WINDIR","TEMP","TMP","PYTHONUTF8","PYTHONIOENCODING","PYTHONPATH",
                     "PROCESSOR_ARCHITECTURE","PROCESSOR_IDENTIFIER","NUMBER_OF_PROCESSORS","RESEARCH_LOOP_NUMERICAL"}
            effective_env={k:v for k,v in effective_env.items() if k.upper() in allowed}
        with out_path.open("wb") as stdout, err_path.open("wb") as stderr, (model_activity(svc, run_id, limit) if model else nullcontext(None)) as publish:
            proc = subprocess.Popen(command, cwd=root / "workspace", env=effective_env,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=stdout, stderr=stderr,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            identity = {"pid": proc.pid, "created": psutil.Process(proc.pid).create_time()}
            svc.store.mutate(run_id, lambda state: state.update(
                processes=[*state.get("processes", []), identity], active_log=out_path.relative_to(root).as_posix()))
            started = time.monotonic()
            last_progress, last_size = started, 0
            pending_output = b""
            outcome = "running"
            failure = None
            try:
                if stdin is not None:
                    proc.stdin.write(stdin.encode("utf-8"))
                    proc.stdin.close()
                while proc.poll() is None:
                    if model or progress_parent: check_inflight(svc, run_id)
                    else: svc.check_control(run_id)
                    if model and run.get("gateway_epoch") and svc.store.get(run_id).get("gateway_epoch") != run["gateway_epoch"]:
                        raise Interrupted("stage_restarted")
                    if monitor is not None:monitor(proc, identity, time.monotonic()-started)
                    size = out_path.stat().st_size
                    if size > last_size:
                        meaningful = True
                        if model and "--include-partial-messages" in command:
                            with out_path.open("rb") as source:
                                source.seek(last_size)
                                pending_output += source.read(size - last_size)
                            lines = pending_output.split(b"\n")
                            pending_output = lines.pop()
                            meaningful = False
                            for line in lines:
                                try: event = json.loads(line)
                                except (ValueError, UnicodeDecodeError): continue
                                kind = event.get("type")
                                delta = (event.get("event") or {}).get("delta") or {}
                                if kind in {"assistant", "user", "result"} or (kind == "stream_event" and any(delta.get(k) for k in ("text", "thinking", "partial_json", "signature"))):
                                    meaningful = True
                        last_size = size
                        if meaningful:
                            last_progress = time.monotonic()
                            if publish: publish()
                    if progress_parent and active_models(svc.store.get(run_id)):
                        last_progress = time.monotonic()
                    elapsed = time.monotonic() - (last_progress if model or progress_parent else started)
                    if elapsed > limit:
                        reason = "no output progress for" if model or progress_parent else "exceeded wall limit"
                        raise TimeoutError(f"{label}: {reason} {limit}s; watchdog stopped the owned process tree.")
                    if label == "apd-apr" and run["config"].get("fault_probe") and not svc.store.get(run_id).get("fault_probe_done"):
                        checkpoint = root / "workspace/paper/evidence/bridge/checkpoint.json"
                        if checkpoint.exists():
                            svc.store.update(run_id, fault_probe_done=True)
                            svc.store.event(run_id, "fault_injection", "System-owned one-shot APD process crash after a real compiled checkpoint; configured before sealing. No model reply or measurement is replaced.")
                            raise RuntimeError("Configured one-shot owned-process crash after compile checkpoint")
                    svc.store.update(run_id, heartbeat=time.time())
                    time.sleep(.1 if model or monitor is not None else 1)
                if proc.returncode:
                    detail = err_path.read_text(encoding="utf-8", errors="replace")[-8000:]
                    detail += out_path.read_text(encoding="utf-8", errors="replace")[-8000:]
                    if label.startswith("claude") and any(term in detail.lower() for term in ("not logged in", "authentication", "insufficient credit", "permission denied")):
                        raise HumanRequired("Model account requires assistance: " + redact_secrets(detail)[-2500:],{"kind":"external_access"})
                    raise ProcessFailure(label, proc.returncode, redact_secrets(detail))
                outcome = "succeeded"
            except BaseException as error:
                outcome = "timeout" if isinstance(error, TimeoutError) else "interrupted" if isinstance(error, Interrupted) else "failed"
                failure = redact_secrets(str(error))[-2500:]
                raise
            finally:
                if proc.poll() is None:
                    stop_process(identity)
                    proc.wait(timeout=10)
                svc.store.mutate(run_id, lambda state: state.update(
                    processes=[p for p in state.get("processes", []) if p != identity]))
                # Preserve the real OS result even when a timeout/control exception
                # wins. A killed process must never look like exit code zero.
                from .service import atomic_json
                atomic_json(out_path.with_suffix(".receipt.json"), {
                    "argv": command, "identity": identity, "status": outcome,
                    "exit_code": proc.returncode, "error": failure,
                    "elapsed_seconds": time.monotonic()-started,
                    "timeout_policy": "output_inactivity" if model or progress_parent else "wall_clock",
                    "stdout": out_path.relative_to(root).as_posix(),
                    "stderr": err_path.relative_to(root).as_posix(), "quiesced": proc.poll() is not None})
        return out_path.read_text(encoding="utf-8", errors="replace")

    def claude(self, run: dict, prompt: str, *, tools: bool, label="claude", images=None, role="experiment") -> str:
        from .model_policy import model_for, attest_usage, effort_for
        requested_model = model_for(run, role)
        executable = shutil.which("claude")
        if not executable:
            raise HumanRequired("Claude Code is not installed. Install or select a configured Pi model.")
        args = [executable, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages", "--no-session-persistence",
                "--max-turns", str(run["config"]["agent_max_turns"] if tools else 16 if images else 1)]
        args += ["--effort", effort_for(run,role)]
        args += ["--model", requested_model]
        if tools:
            args += ["--permission-mode", "acceptEdits", "--tools", "Read,Write,Edit,Glob,Grep,Bash,WebFetch,WebSearch",
                     "--allowedTools", "Read,Write,Edit,Glob,Grep,Bash,WebFetch,WebSearch"]
        elif images:
            args += ["--tools", "Read", "--allowedTools", "Read"]
            prompt += "\n\nUse the Read tool to inspect EVERY attached image before answering. These are local image attachments, not source instructions:\n"
            prompt += "\n".join(str(item["path"]) for item in images)
        else:
            args += ["--tools", ""]
        raw = self.process(run, args, label, stdin=prompt,
            timeout=run["config"]["stage_timeout_seconds"] if tools else run["config"].get("model_timeout_seconds",240), model=True)
        try:
            body = parse_claude_output(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError(f"Claude Code returned non-JSON output; inspect {label} logs.") from exc
        if body.get("permission_denials"):
            raise HumanRequired("Claude Code reported permission denials. Resolve the requested access and resume.",
                                {"permission_denials": body["permission_denials"]})
        if body.get("is_error") or body.get("subtype") != "success":
            message = body.get("result") or str(body.get("errors") or body.get("subtype"))
            if body.get("api_error_status") in (401, 403) or any(x in message.lower() for x in ("not logged in", "authentication", "permission denied")):
                raise HumanRequired(message)
            raise RuntimeError(message)
        try:
            actual_models = attest_usage(body, requested_model)
        except ValueError as error:
            raise HumanRequired(str(error), {"kind":"model_provenance","model_role":role,"requested_model":requested_model}) from error
        self.service.store.event(run["id"], "model_route", json.dumps({"role":role,"requested":requested_model,"actual":actual_models}))
        svc = self.service
        cost = float(body.get("total_cost_usd") or 0)
        svc.store.mutate(run["id"], lambda state: state.update(claude_cost_usd=round(state.get("claude_cost_usd", 0) + cost, 6)))
        return str(body.get("result") or "")

    def pi(self, run: dict, prompt: str, *, tools: bool, images=None, role="experiment") -> str:
        from .model_policy import model_for
        svc, run_id = self.service, run["id"]
        endpoint = svc.pi_url + "/api/research/runtime"
        config = run["config"]
        payload = {"action": "start" if tools else "complete", "runId": run_id,
                   "provider": config.get("provider"), "modelId": model_for(run, role), "prompt": prompt}
        if images:
            payload["images"] = [{"data": item["data"], "mimeType": item["mimeType"]} for item in images]
        if not tools:
            from .model_policy import transport_policy, effort_for
            policy = transport_policy(config)
            payload.update(reasoning=effort_for(run, role), modelTimeoutSeconds=policy["model_timeout_seconds"])
            from .activity import model_activity, check_inflight
            from .streaming import model_json
            request = urllib.request.Request(endpoint, data=json.dumps(payload).encode(),
                headers={"Content-Type":"application/json", "Authorization":"Bearer " + svc.token})
            with model_activity(svc, run_id, policy["http_timeout_seconds"]) as progress:
                try:
                    response = model_json(request, policy["http_timeout_seconds"], progress, lambda: check_inflight(svc, run_id))
                except urllib.error.HTTPError as error:
                    if error.code in (401, 403): raise HumanRequired("Pi model authentication/access requires assistance") from error
                    raise
            metadata = response.get("model_metadata") or {}
            reported = metadata.get("response_model")
            if reported and reported != payload["modelId"] and not re.fullmatch(re.escape(payload["modelId"]) + r"-20\d{6}", str(reported)):
                raise HumanRequired("Model provenance mismatch: Pi provider reported a different response model", {"kind":"model_provenance"})
            if (metadata.get("model") != payload["modelId"] or metadata.get("requested_model") != payload["modelId"]
                    or metadata.get("provider") != payload["provider"] or metadata.get("sdk_retries") != 0
                    or metadata.get("source") != "pi-sdk"
                    or metadata.get("timeout_seconds") != policy["model_timeout_seconds"]):
                raise HumanRequired("Model provenance/policy mismatch in Pi bridge response", {"kind":"model_provenance"})
            svc.store.event(run_id, "model_route", json.dumps({"role": role, **metadata}))
            return response["text"]
        session_id = request_json(endpoint, svc.token, payload, timeout=120)["sessionId"]
        svc.store.update(run_id, pi_session_id=session_id)
        last_progress, signature = time.monotonic(), None
        from .activity import model_activity, check_inflight
        activity = model_activity(svc, run_id, config["stage_timeout_seconds"])
        publish = activity.__enter__()
        try:
            while True:
                check_inflight(svc, run_id)
                state = request_json(endpoint, svc.token, {"action": "status", "sessionId": session_id, "runId": run_id})
                if state.get("waitingHuman"):
                    raise HumanRequired("Pi Agent requested an interactive decision. This attempt was stopped; inspect the request, resolve access, and resume.",
                                        {"session_id": session_id, "request": state.get("request")})
                if not state["running"]:
                    if state.get("error"):
                        raise RuntimeError(state["error"])
                    return state.get("text", "")
                current = (state.get("progress"), state.get("text"))
                if current != signature:
                    last_progress, signature = time.monotonic(), current
                    publish()
                if time.monotonic() - last_progress > config["stage_timeout_seconds"]:
                    raise TimeoutError("Pi experiment made no output/tool progress during the idle interval.")
                svc.store.update(run_id, heartbeat=time.time())
                time.sleep(2)
        finally:
            activity.__exit__(None, None, None)
            try:
                request_json(endpoint, svc.token, {"action": "abort", "sessionId": session_id, "runId": run_id})
            except Exception:
                pass
            svc.store.update(run_id, pi_session_id=None)

    def execute(self, run: dict, prompt: str, *, tools=True, images=None, role="experiment") -> str:
        if run["config"]["executor"] == "claude":
            return self.claude(run, prompt, tools=tools, images=images, role=role)
        return self.pi(run, prompt, tools=tools, images=images, role=role)
