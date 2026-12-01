"""Unit tests for the project-scoped Proposal Loop proxy."""
from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import password_gate  # noqa: E402
import proposals as proposals_mod  # noqa: E402
import server  # noqa: E402
import settings  # noqa: E402


class _StubProposalHandler(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, dict | None]] = []

    def log_message(self, fmt, *args):
        return

    def _send(self, code: int, payload: dict):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlsplit(self.path)
        qs = parse_qs(parsed.query)
        self.__class__.seen.append(("GET", parsed.path, {"cwd": (qs.get("cwd") or [""])[0]}))
        if parsed.path == "/api/proposals":
            return self._send(200, {"proposals": [{"id": "draft-1", "title": "Test", "version": 2}]})
        if parsed.path == "/api/proposals/draft-1":
            return self._send(200, {"id": "draft-1", "title": "Test", "version": 2, "text": "# Test\nBody"})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        parsed = urlsplit(self.path)
        self.__class__.seen.append(("POST", parsed.path, body))
        return self._send(200, {"ok": True, "cwd": body.get("cwd"), "action": body.get("action")})


class ProposalProxyTests(unittest.TestCase):
    def setUp(self):
        self.td = TemporaryDirectory()
        self.root = Path(self.td.name)
        self.ws = self.root / "runs" / "proj-a"
        self.ws.mkdir(parents=True)
        (self.ws / "proposal.md").write_text("# Sample Proposal\n", encoding="utf-8")
        self.dist = self.root / "dist"
        self.dist.mkdir()
        (self.dist / "index.html").write_text("<html>ok</html>", encoding="utf-8")
        self.projects_file = self.root / "projects.json"
        self.projects_file.write_text(
            json.dumps({"projects": [{"id": "proj-a", "name": "Proj A", "workspace": "runs/proj-a"}]}),
            encoding="utf-8",
        )
        self.op_file = self.root / "operator.json"
        self.op_file.write_text(json.dumps(password_gate.make_hash("secret-op")), encoding="utf-8")
        self._old_env = {
            k: settings.os.environ.get(k)
            for k in ("AICONF_RESEARCH_ROOT", "AICONF_PROJECTS_CONFIG", "AICONF_PROPOSAL_SERVICE_URL")
        }
        settings.os.environ["AICONF_RESEARCH_ROOT"] = str(self.root)
        settings.os.environ["AICONF_PROJECTS_CONFIG"] = str(self.projects_file)

        _StubProposalHandler.seen = []
        self.stub = ThreadingHTTPServer(("127.0.0.1", 0), _StubProposalHandler)
        threading.Thread(target=self.stub.serve_forever, daemon=True).start()
        self.stub_url = f"http://127.0.0.1:{self.stub.server_address[1]}"

        store = server.Store(self.root, self.dist)
        op_gate = password_gate.PasswordGate(self.op_file, cookie="aiconf_operator")
        self.op_token = op_gate.new_token()
        proxy = proposals_mod.ProposalProxy(base_url=self.stub_url, root=self.root)
        self.gw = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            server.handler_for(store, static_root=self.dist, operator=op_gate, proposals=proxy),
        )
        threading.Thread(target=self.gw.serve_forever, daemon=True).start()
        self.gw_url = f"http://127.0.0.1:{self.gw.server_address[1]}"

    def tearDown(self):
        self.gw.shutdown()
        self.gw.server_close()
        self.stub.shutdown()
        self.stub.server_close()
        for k, v in self._old_env.items():
            if v is None:
                settings.os.environ.pop(k, None)
            else:
                settings.os.environ[k] = v
        self.td.cleanup()

    def test_get_list_and_detail_resolve_registered_workspace(self):
        with urlopen(f"{self.gw_url}/api/proposals?project=proj-a") as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read())
        self.assertEqual(data["proposals"][0]["id"], "draft-1")
        self.assertEqual(_StubProposalHandler.seen[-1][2]["cwd"], str(self.ws.resolve()))

    def test_unknown_project_returns_404(self):
        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{self.gw_url}/api/proposals?project=does-not-exist")
        self.assertEqual(ctx.exception.code, 404)

    def test_post_requires_csrf_and_operator_auth_and_confines_existing_path(self):
        req_no_hdr = Request(
            f"{self.gw_url}/api/proposals/draft-1/decision?project=proj-a",
            data=json.dumps({"action": "canonicalize_citations"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req_no_hdr)
        self.assertEqual(ctx.exception.code, 403)

        # Escape attempt via existing_path must fail with 400
        req_escape = Request(
            f"{self.gw_url}/api/proposals?project=proj-a",
            data=json.dumps({"existing_path": "../../projects.json"}).encode(),
            headers={
                "Content-Type": "application/json",
                "X-AIConf-Request": "1",
                "Cookie": f"aiconf_operator={self.op_token}",
            },
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req_escape)
        self.assertEqual(ctx.exception.code, 400)

        # Valid decision forces server-side workspace cwd regardless of client cwd
        req_ok = Request(
            f"{self.gw_url}/api/proposals/draft-1/decision?project=proj-a",
            data=json.dumps({"action": "rq_contract_extract", "cwd": "/etc"}).encode(),
            headers={
                "Content-Type": "application/json",
                "X-AIConf-Request": "1",
                "Cookie": f"aiconf_operator={self.op_token}",
            },
            method="POST",
        )
        with urlopen(req_ok) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read())
        self.assertEqual(body["cwd"], str(self.ws.resolve()))
        self.assertEqual(body["action"], "rq_contract_extract")


if __name__ == "__main__":
    unittest.main()
