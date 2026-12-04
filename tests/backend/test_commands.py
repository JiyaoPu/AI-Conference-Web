"""Adapter tests for Research Commands against a stand-in Pi Web HTTP server.

The stand-in records the exact requests the gateway sends to Pi Web and writes
session transcripts in Pi Web's JSONL format; it is a test double, never used
by the running product.
"""
from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import commands  # noqa: E402
import password_gate  # noqa: E402
from server import handler_for  # noqa: E402


class FakePiWeb:
    def __init__(self, sessions: Path):
        self.sessions = sessions
        self.requests: list[tuple[str, str, dict]] = []
        self.running: set[str] = set()
        self.counter = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, value, status=200):
                data = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/api/agent/running":
                    return self.reply({"runningSessionIds": sorted(fake.running), "awaitingInputSessionIds": []})
                self.reply({"error": "nf"}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(("POST", self.path, body))
                if self.path == "/api/agent/new":
                    fake.counter += 1
                    sid = f"00000000-0000-4000-8000-{fake.counter:012d}"
                    fake.write(sid, [{"type": "session", "id": sid, "timestamp": "2026-11-26T10:00:00.000Z", "cwd": body["cwd"]},
                                     {"type": "model_change", "provider": "test", "modelId": "m"},
                                     {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": body["message"]}], "timestamp": 1}}])
                    fake.running.add(sid)
                    return self.reply({"success": True, "sessionId": sid})
                sid = self.path.split("/")[3]
                if body.get("type") == "abort":
                    fake.running.discard(sid)
                return self.reply({"success": True, "data": None})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def path(self, sid):
        folder = self.sessions / "--cwd--"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"2026-11-26T10-00-00-000Z_{sid}.jsonl"

    def write(self, sid, rows):
        with self.path(sid).open("a") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")

    def finish(self, sid, text, stop="stop", tool=None):
        content = [{"type": "thinking", "thinking": "SECRET THOUGHTS"}]
        if tool:
            content.append({"type": "toolCall", "id": "c1", "name": tool[0], "arguments": tool[1]})
        content.append({"type": "text", "text": text})
        self.write(sid, [{"type": "message", "message": {"role": "assistant", "content": content, "stopReason": stop,
                                                         "provider": "test", "model": "m",
                                                         "usage": {"totalTokens": 10, "cost": {"total": 0.01}}, "timestamp": 2}}])
        self.running.discard(sid)


class CommandFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "root/ws").mkdir(parents=True)
        (base / "root/proposal.md").write_text("# Proposal\nReal text")
        self.fake = FakePiWeb(base / "sessions")
        snapshot = {"projects": [{"id": "sample", "name": "Sample", "title": "T", "status": "Recorded activity", "statusNote": "",
                                  "proposal": {"label": "proposal.md"}, "proposalVersion": "v1", "innovations": [],
                                  "versions": [{"id": "it1", "date": "2026-11-01"}], "reviews": [], "latestReview": None,
                                  "real": {"handoffs": [], "tables": [], "runningJobs": [], "documents": {}}}]}
        self.snapshot = snapshot
        self.store = commands.CommandStore({"sample": {"workspace": "ws"}}, lambda: self.snapshot,
                                           piweb=commands.PiWeb(self.fake.url, base / "sessions"),
                                           state_dir=base / "state", root=base / "root")

    def tearDown(self):
        self.fake.server.shutdown()
        self.fake.server.server_close()
        self.tmp.cleanup()

    def sid(self, view, i=-1):
        return view["phases"][i]["sessionId"]

    def test_plan_phase_has_no_tools_and_real_context(self):
        view = self.store.create("sample", "proposal", "Tighten the proposal")
        method, path, body = self.fake.requests[0]
        self.assertEqual((path, body["toolNames"], body["type"]), ("/api/agent/new", [], "prompt"))
        self.assertTrue(body["cwd"].endswith("/piweb-cwd/sample"))      # never the research workspace
        self.assertIn("Tighten the proposal", body["message"])
        self.assertIn("Real text", body["message"])
        self.assertEqual(view["status"], "planning")
        self.fake.finish(self.sid(view), "## Plan\nUse the real proposal.")
        time.sleep(1.1)
        done = self.store.view(view["id"], detail=True)
        self.assertEqual(done["status"], "completed")
        self.assertEqual([a["name"] for a in done["artifacts"]], ["01-plan-report.md"])
        content, _ = self.store.artifact(view["id"], "01-plan-report.md")
        self.assertIn(b"Use the real proposal", content)
        self.assertNotIn("SECRET THOUGHTS", json.dumps(done))

    def test_confirmation_gates_execution_with_full_tools(self):
        view = self.store.create("sample", "paper", "Revise section 3")
        block = '```aiconf-confirm\n{"summary": "Run APD", "actions": ["apd_write_paper"], "estimated_cost": "1 write"}\n```'
        self.fake.finish(self.sid(view), "Plan text\n" + block)
        time.sleep(1.1)
        waiting = self.store.view(view["id"])
        self.assertEqual(waiting["status"], "awaiting_confirmation")
        self.assertEqual(waiting["confirmation"]["summary"], "Run APD")
        with self.assertRaises(commands.CommandError):
            self.store.decide(view["id"], True, "", "Execution is blocked: WRITE_HOLD")
        self.assertEqual(len(self.fake.requests), 1)
        # Between approval and Pi Web returning the execution session, the command is executing, never completed.
        real_new_session = self.store.piweb.new_session
        seen = {}
        def slow_new_session(*a, **k):
            seen["during"] = self.store.view(view["id"])["status"]
            return real_new_session(*a, **k)
        self.store.piweb.new_session = slow_new_session
        executing = self.store.decide(view["id"], True, "go", None)
        self.store.piweb.new_session = real_new_session
        self.assertEqual(seen["during"], "executing")
        self.assertEqual(executing["status"], "executing")
        _, path, body = self.fake.requests[-1]
        self.assertEqual(path, "/api/agent/new")
        self.assertNotIn("toolNames", body)
        self.assertIn("APPROVED", body["message"])
        self.assertIn(str(Path(self.tmp.name) / "root/ws"), body["message"])
        self.assertTrue(body["cwd"].endswith("/piweb-cwd/sample"))
        self.assertIn("Plan text", body["message"])
        job = "0123456789abcdef0123456789abcdef"
        self.fake.finish(self.sid(executing), f"Done, job {job}", tool=("mcp", {"tool": "apd_write_paper", "server": "apd-apr"}))
        time.sleep(1.1)
        done = self.store.view(view["id"], detail=True)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["jobIds"], [job])
        self.assertIn("APD writing agent", [e.get("role") for e in done["events"]])

    def test_reject_ask_user_and_cancel(self):
        view = self.store.create("sample", "review", "Plan next round")
        self.fake.finish(self.sid(view), '```aiconf-confirm\n{"summary": "x"}\n```')
        time.sleep(1.1)
        self.assertEqual(self.store.decide(view["id"], False, "not now", None)["status"], "rejected")
        second = self.store.create("sample", "general", "Ask me")
        self.fake.finish(self.sid(second), "", stop="toolUse", tool=("ask_user", {"question": "Which?", "options": ["A", "B"]}))
        time.sleep(1.1)
        asking = self.store.view(second["id"])
        self.assertEqual((asking["status"], asking["ask"]["options"]), ("awaiting_input", ["A", "B"]))
        replied = self.store.reply(second["id"], "A")
        self.assertEqual(self.fake.requests[-1][2], {"type": "prompt", "message": "A"})
        self.fake.running.add(self.sid(replied))
        time.sleep(1.1)
        self.assertEqual(self.store.cancel(second["id"])["status"], "cancelled")
        self.assertEqual(self.fake.requests[-1][2], {"type": "abort"})

    def test_limits_and_unknown_projects(self):
        with self.assertRaises(commands.CommandError):
            self.store.create("p9", "general", "x")
        with self.assertRaises(commands.CommandError):
            self.store.create("sample", "general", "x" * 5000)
        self.store.create("sample", "general", "one")
        self.store.create("sample", "general", "two")
        with self.assertRaises(commands.CommandError) as ctx:
            self.store.create("sample", "general", "three")
        self.assertEqual(ctx.exception.status, 429)
        for bad in ("../x", "cmd-1"):
            with self.assertRaises(commands.CommandError):
                self.store.view(bad)

    def _write_valid_handoff(self, ws: Path, *, draft_id: str, version: int, tag: str) -> dict:
        from proposal_loop.vendor.research_loop import proposal_handoff as ph

        proposal_text = (
            f"# Proposal {tag}\n\n"
            f"H1 ({tag}): Across 10 seeds on Bench-{tag}, our router achieves at least 0.90 accuracy "
            f"and outperforms the static baseline by at least 0.05 margin.\n\n"
            f"We evaluate on held-out splits with paired bootstrap 95% confidence intervals across 10 seeds.\n\n"
            f"Strongest baselines include the static baseline and an uncalibrated ablation.\n\n"
            f"This claim is falsified if accuracy falls below the static baseline or violation exceeds 0.05.\n"
        )
        prop_sha = ph.text_sha256(proposal_text)
        req_pkt = {
            "schema_version": ph.SCHEMA_VERSION,
            "status": "confirmed",
            "kind": "planned_protocol",
            "proposal_sha256": prop_sha,
            "claims": [
                {
                    "id": "claim_1",
                    "claim_type": "comparative",
                    "claim": f"H1 ({tag}): Across 10 seeds on Bench-{tag}, our router achieves at least 0.90 accuracy and outperforms the static baseline by at least 0.05 margin.",
                    "gap": "",
                    "test": "We evaluate on held-out splits with paired bootstrap 95% confidence intervals across 10 seeds.",
                    "control": "Strongest baselines include the static baseline and an uncalibrated ablation.",
                    "pass_condition": f"H1 ({tag}): Across 10 seeds on Bench-{tag}, our router achieves at least 0.90 accuracy and outperforms the static baseline by at least 0.05 margin.",
                    "fail_condition": "This claim is falsified if accuracy falls below the static baseline or violation exceeds 0.05.",
                    "untested_condition": "",
                    "assumptions": "",
                    "evidence_scope": "",
                    "uncertainty": "",
                }
            ],
        }
        ph.validate_packet(req_pkt, proposal_text, confirmed=True)
        req_sha = ph.packet_sha256(req_pkt)
        (ws / "proposal.md").write_text(proposal_text, encoding="utf-8")
        (ws / "proposal-requirements.json").write_text(json.dumps(req_pkt, indent=2), encoding="utf-8")
        (ws / "execution-protocol.json").write_text(json.dumps({"draft_id": draft_id, "version": version}), encoding="utf-8")
        (ws / "HANDOFF.jsonl").write_text(json.dumps({"kind": "proposal_finalized", "protocol_sha": req_sha, "seal_ok": True}) + "\n", encoding="utf-8")
        fin = {
            "schema_version": 2,
            "draft_id": draft_id,
            "title": f"Proposal {tag}",
            "version": version,
            "review_version": version,
            "status": "finalized",
            "handoff_status": "ready",
            "autonomous_execution_authorized": True,
            "requirements_status": "confirmed",
            "proposal_sha256": prop_sha,
            "requirements_sha256": req_sha,
            "claims_count": 1,
            "confirmed_at": 1700000000.0 + version,
            "artifacts": {
                "proposal_md": "proposal.md",
                "proposal_requirements": "proposal-requirements.json",
                "execution_protocol": "execution-protocol.json",
                "handoff_log": "HANDOFF.jsonl",
            },
        }
        (ws / "proposal_finalization.json").write_text(json.dumps(fin, indent=2), encoding="utf-8")
        import handoff_contract

        inspected = handoff_contract.inspect_workspace_handoff(ws)
        assert inspected and inspected["ready"] and inspected["fingerprint"]
        return dict(inspected["fingerprint"])

    def test_handoff_version_lock_rejects_swap_or_deletion_before_approval(self):
        ws = Path(self.tmp.name) / "root/ws"
        fp_a = self._write_valid_handoff(ws, draft_id="draft-A", version=1, tag="A")

        # 1. Create plan on version A -> freezes immutable read-only handoff-bundle/ and locks full bundle_sha256
        view = self.store.create("sample", "experiments", "Execute finalized proposal A", expected_handoff=fp_a, require_handoff=True)
        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(view["handoff"]["draft_id"], "draft-A")
        self.assertEqual(view["handoff"]["version"], 1)
        self.assertEqual(view["handoff"]["proposal_sha256"], fp_a["proposal_sha256"])
        self.assertEqual(view["handoff"]["requirements_sha256"], fp_a["requirements_sha256"])
        self.assertEqual(view["handoff"]["bundle_sha256"], fp_a["bundle_sha256"])
        bundle_dir = Path(view["handoff"]["bundleDir"])
        self.assertTrue((bundle_dir / "manifest.json").is_file())
        self.assertTrue((bundle_dir / "proposal-requirements.json").is_file())
        self.assertIn(fp_a["bundle_sha256"], self.fake.requests[0][2]["message"])
        self.assertIn(str(bundle_dir), self.fake.requests[0][2]["message"])

        block = '```aiconf-confirm\n{"summary": "Run A", "actions": ["run_exp"], "estimated_cost": "1"}\n```'
        self.fake.finish(self.sid(view), "Plan for A\n" + block)
        time.sleep(1.1)
        self.assertEqual(self.store.view(view["id"])["status"], "awaiting_confirmation")

        # 2. Mutating execution-protocol.json alone (even without touching proposal.md) changes bundle_sha256 -> 409
        saved_exec_proto = (ws / "execution-protocol.json").read_text(encoding="utf-8")
        (ws / "execution-protocol.json").write_text(json.dumps({"draft_id": "draft-A", "version": 1, "tampered": True}), encoding="utf-8")
        with self.assertRaises(commands.CommandError) as ctx_proto:
            self.store.decide(view["id"], True, "approve tampered proto", None)
        self.assertEqual(ctx_proto.exception.status, 409)
        self.assertIn("bundle_sha256", str(ctx_proto.exception))
        self.assertEqual(len(self.fake.requests), 1)
        (ws / "execution-protocol.json").write_text(saved_exec_proto, encoding="utf-8")

        # 3. Swap workspace handoff package to version B BEFORE operator approves -> MUST reject with 409
        self._write_valid_handoff(ws, draft_id="draft-B", version=2, tag="B")
        with self.assertRaises(commands.CommandError) as ctx_swap:
            self.store.decide(view["id"], True, "approve anyway", None)
        self.assertEqual(ctx_swap.exception.status, 409)
        self.assertIn("changed after planning", str(ctx_swap.exception))
        self.assertEqual(len(self.fake.requests), 1)  # NO execution session sent to PiWeb
        self.assertEqual(self.store.view(view["id"])["status"], "awaiting_confirmation")

        # 4. Delete proposal-requirements.json BEFORE operator approves -> MUST also reject with 409
        (ws / "proposal-requirements.json").unlink()
        with self.assertRaises(commands.CommandError) as ctx_del:
            self.store.decide(view["id"], True, "approve missing", None)
        self.assertEqual(ctx_del.exception.status, 409)
        self.assertEqual(len(self.fake.requests), 1)  # STILL no execution session sent

        # 5. Restore exact version A -> approval succeeds and pins the SAME immutable bundle into execution prompt
        self._write_valid_handoff(ws, draft_id="draft-A", version=1, tag="A")
        executing = self.store.decide(view["id"], True, "verified A", None)
        self.assertEqual(executing["status"], "executing")
        self.assertEqual(len(self.fake.requests), 2)
        _, path, body = self.fake.requests[-1]
        self.assertEqual(path, "/api/agent/new")
        self.assertIn("draft-A", body["message"])
        self.assertIn(fp_a["requirements_sha256"], body["message"])
        self.assertIn(fp_a["bundle_sha256"], body["message"])
        self.assertIn(str(bundle_dir), body["message"])

    def test_apr_next_round_review_stage_enforces_same_handoff_gate_and_lock(self):
        """APR next-loop ('review') must go through the exact same handoff gate and approval lock as Proposal first-round."""
        ws = Path(self.tmp.name) / "root/ws"
        # 1. With require_handoff=True and no handoff package -> rejected 409
        with self.assertRaises(commands.CommandError) as ctx_missing:
            self.store.create("sample", "review", "Next loop from APR", require_handoff=True)
        self.assertEqual(ctx_missing.exception.status, 409)
        self.assertEqual(len(self.fake.requests), 0)

        # 2. With valid handoff package A -> Plan locks immutable bundle -> swap to B -> approval rejected 409
        fp_a = self._write_valid_handoff(ws, draft_id="draft-APR-A", version=1, tag="AprA")
        rev_cmd = self.store.create("sample", "review", "Address APR findings", expected_handoff=fp_a, require_handoff=True)
        self.assertEqual(rev_cmd["handoff"]["bundle_sha256"], fp_a["bundle_sha256"])
        self.fake.finish(self.sid(rev_cmd), 'Plan next round\n```aiconf-confirm\n{"summary": "Revise"}\n```')
        time.sleep(1.1)

        self._write_valid_handoff(ws, draft_id="draft-APR-B", version=2, tag="AprB")
        with self.assertRaises(commands.CommandError) as ctx_swap:
            self.store.decide(rev_cmd["id"], True, "approve review round", None)
        self.assertEqual(ctx_swap.exception.status, 409)
        self.assertEqual(len(self.fake.requests), 1)  # Zero execution sessions sent


class CommandHttpTests(unittest.TestCase):
    def setUp(self):
        self.flow = CommandFlowTests("test_plan_phase_has_no_tools_and_real_context")
        self.flow.setUp()
        base = Path(self.flow.tmp.name)
        (base / "op.json").write_text(json.dumps(password_gate.make_hash("operator-pass")))
        self.operator = password_gate.PasswordGate(base / "op.json", cookie="aiconf_operator")
        store = type("S", (), {"static_root": base, "get": lambda self: self_snapshot(),
                               "invalidate": lambda self: None})()
        self_snapshot = lambda: self.flow.snapshot  # noqa: E731
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(store, base, commands=self.flow.store,
                                                                         operator=self.operator, watch={"sample": lambda: "fp"}))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.flow.tearDown()

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        hdrs = {"Host": "127.0.0.1", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body)
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=hdrs)
        response = conn.getresponse()
        payload = response.read()
        conn.close()
        return response, payload

    def test_operator_and_csrf_are_required(self):
        req = {"X-AIConf-Request": "1"}
        body = {"project": "sample", "stage": "general", "text": "hello"}
        self.assertEqual(self.call("POST", "/api/commands", body)[0].status, 403)          # no CSRF header
        self.assertEqual(self.call("POST", "/api/commands", body, req)[0].status, 403)     # no operator
        self.assertEqual(self.call("POST", "/api/commands", body, {**req, "Origin": "https://evil.example"})[0].status, 403)
        self.assertEqual(self.call("POST", "/api/operator/login", {"passcode": "wrong"}, req)[0].status, 401)
        response, _ = self.call("POST", "/api/operator/login", {"passcode": "operator-pass"}, req)
        self.assertEqual(response.status, 200)
        cookie = response.getheader("Set-Cookie").split(";")[0]
        self.assertTrue(cookie.startswith("aiconf_operator="))
        response, payload = self.call("POST", "/api/commands", body, {**req, "Cookie": cookie})
        self.assertEqual(response.status, 201, payload)
        cid = json.loads(payload)["id"]
        listing = json.loads(self.call("GET", "/api/commands?project=sample")[1])
        self.assertEqual([c["id"] for c in listing["commands"]], [cid])
        self.assertEqual(json.loads(self.call("GET", "/api/operator", headers={"Cookie": cookie})[1])["authorized"], True)

    def test_http_rejects_stale_handoff_fingerprint_and_swap_on_decision(self):
        req = {"X-AIConf-Request": "1"}
        response, _ = self.call("POST", "/api/operator/login", {"passcode": "operator-pass"}, req)
        cookie = response.getheader("Set-Cookie").split(";")[0]
        auth = {**req, "Cookie": cookie}

        ws = Path(self.flow.tmp.name) / "root/ws"
        fp_a = self.flow._write_valid_handoff(ws, draft_id="draft-http-A", version=1, tag="HttpA")

        # Stale handoff fingerprint supplied to POST /api/commands must return 409
        stale_body = {
            "project": "sample",
            "stage": "experiments",
            "text": "Run experiments",
            "handoff": {**fp_a, "requirements_sha256": "0" * 64},
        }
        resp_stale, _ = self.call("POST", "/api/commands", stale_body, auth)
        self.assertEqual(resp_stale.status, 409)
        self.assertEqual(len(self.flow.fake.requests), 0)

        # Valid handoff fingerprint creates Plan command (201)
        ok_body = {"project": "sample", "stage": "experiments", "text": "Run experiments", "handoff": fp_a}
        resp_ok, payload = self.call("POST", "/api/commands", ok_body, auth)
        self.assertEqual(resp_ok.status, 201, payload)
        cmd = json.loads(payload)
        self.assertEqual(cmd["handoff"]["draft_id"], "draft-http-A")

        # Finish Plan -> swap workspace to version B -> POST /decision approve must return 409
        self.flow.fake.finish(cmd["phases"][0]["sessionId"], '```aiconf-confirm\n{"summary": "Run"}\n```')
        time.sleep(1.1)
        self.flow._write_valid_handoff(ws, draft_id="draft-http-B", version=2, tag="HttpB")
        resp_approve, approve_payload = self.call(
            "POST",
            f"/api/commands/{cmd['id']}/decision",
            {"decision": "approve", "note": "try stale approve"},
            auth,
        )
        self.assertEqual(resp_approve.status, 409, approve_payload)
        self.assertEqual(len(self.flow.fake.requests), 1)

    def test_stream_emits_command_events(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", "/api/stream?project=sample", headers={"Host": "127.0.0.1"})
        response = conn.getresponse()
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        head = b"".join(response.fp.readline() for _ in range(4))
        self.assertIn(b"retry: 3000", head)
        self.assertIn(b"event: commands\ndata: [", head)
        conn.close()
        self.assertEqual(self.call("GET", "/api/stream?project=nope")[0].status, 404)

    def test_stream_announces_new_research_records(self):
        prints = iter(["a", "a", "b", "b", "b", "b"])
        invalidated = []
        self.server.RequestHandlerClass  # handler bound below with a changing fingerprint
        store = type("S", (), {"static_root": Path(self.flow.tmp.name), "get": lambda s: self.flow.snapshot,
                               "invalidate": lambda s: invalidated.append(1)})()
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(store, Path(self.flow.tmp.name), commands=self.flow.store,
                                                                   operator=self.operator, watch={"sample": lambda: next(prints, "b")}))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
            conn.request("GET", "/api/stream?project=sample", headers={"Host": "127.0.0.1"})
            response = conn.getresponse()
            seen = b""
            deadline = time.time() + 15
            while b"event: records" not in seen and time.time() < deadline:
                seen += response.fp.readline()
            conn.close()
            self.assertIn(b"event: records", seen)
            self.assertEqual(invalidated, [1])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
