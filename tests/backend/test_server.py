"""Tests for the independent read-only workspace gateway.

Run with either::

    python3 -m unittest discover -s tests -v
    python3 -m pytest tests -q          # pytest, when installed

The tests use a temporary research root and temporary ``dist`` directory; they
never read or modify real research projects or the frontend source.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from server import _APR_DIMENSION_ORDER, Store, handler_for  # noqa: E402


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_root = tempfile.TemporaryDirectory()
        cls.tmp_dist = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp_root.name)
        cls.dist = Path(cls.tmp_dist.name)

        (cls.dist / "index.html").write_text(
            '<!doctype html><html><body><div id="root">workspace test</div></body></html>'
        )
        (cls.dist / "styles.css").write_text("body{margin:0}")
        (cls.dist / "assets").mkdir()
        (cls.dist / "assets" / "app.js").write_text("console.log('workspace')")
        (cls.root / "PROPOSAL_ONE.md").write_text("# Sample proposal one\n")
        (cls.root / "PROPOSAL_TWO.md").write_text("# Sample proposal two\n")
        # Self-contained configuration: two registered projects and a stand-in APR rubric.
        projects = [
            {"id": "sample-one", "name": "Sample One", "paperPath": "one/paper", "proposal": "PROPOSAL_ONE.md",
             "proposalVersion": "v1", "versionSource": "jobs"},
            {"id": "sample-two", "name": "Sample Two", "paperPath": "two/paper", "proposal": "PROPOSAL_TWO.md",
             "proposalVersion": "v1", "versionSource": "jobs"},
        ]
        (cls.root / "projects.json").write_text(json.dumps({"projects": projects}))
        rubric = cls.root / "apr" / "rubrics.py"
        rubric.parent.mkdir()
        rubric.write_text(
            "RUBRIC_ID = 'sar_bands_v1'\nCOEFFICIENT_SET = 'apr-iclr-cap-v2'\nFUSION_COEFFICIENT_SET = 'apr-fusion-v1'\n"
            "DIMENSION_BANDS = (2, 4, 6, 8, 10)\n"
            "CLAUSES = {i: (name, 6, 'clause') for i, name in enumerate(["
            "'originality', 'importance_of_research_question', 'claims_supported', 'experimental_soundness', "
            "'writing_clarity', 'community_value', 'prior_work_contextualization'])}\n"
        )
        cls._env = {k: os.environ.get(k) for k in ("AICONF_PROJECTS_CONFIG", "AICONF_APR_RUBRIC", "AICONF_JOBS_DB")}
        os.environ["AICONF_PROJECTS_CONFIG"] = str(cls.root / "projects.json")
        os.environ["AICONF_APR_RUBRIC"] = str(rubric)
        os.environ["AICONF_JOBS_DB"] = str(cls.root / "no-jobs.sqlite3")

        cls.store = Store(cls.root, cls.dist)
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), handler_for(cls.store, cls.dist)
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp_root.cleanup()
        cls.tmp_dist.cleanup()
        for key, value in cls._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def request(self, path, method="GET", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        status = response.status
        body = response.read()
        response_headers = dict(response.getheaders())
        conn.close()
        return status, body, response_headers

    def json_request(self, path):
        status, body, headers = self.request(path)
        return status, json.loads(body), headers

    def live_asset(self, path, kind="source"):
        self.store.get()
        with self.store.lock:
            asset = self.store.catalog.asset(path, kind)
        self.assertIsNotNone(asset)
        key = asset["url"].rsplit("/", 1)[-1]
        return "/api/live/artifacts/" + key

    def test_capabilities_lists_read_only_apr_axes(self):
        status, body, headers = self.json_request("/api/capabilities")
        self.assertEqual(status, 200)
        self.assertTrue(body["service"]["readOnly"])
        self.assertFalse(body["access"]["writes"])
        self.assertFalse(body["access"]["agentCalls"])
        self.assertFalse(body["access"]["credentials"])
        self.assertFalse(body["access"]["cors"])
        self.assertTrue(body["catalog"]["available"])
        self.assertEqual(len(body["catalog"]["projects"]), 2)
        self.assertEqual(
            [item["id"] for item in body["catalog"]["projects"]], ["sample-one", "sample-two"]
        )

        apr = body["apr"]
        self.assertTrue(apr["available"])
        self.assertEqual(apr["rubricId"], "sar_bands_v1")
        self.assertEqual(
            [item["name"] for item in apr["dimensions"]],
            list(_APR_DIMENSION_ORDER),
        )
        self.assertEqual(
            set(item["name"] for item in apr["dimensions"]),
            {
                "originality",
                "importance_of_research_question",
                "claims_supported",
                "experimental_soundness",
                "writing_clarity",
                "community_value",
                "prior_work_contextualization",
            },
        )
        self.assertEqual(
            [item["label"] for item in apr["dimensions"]],
            [
                "Originality",
                "Importance of the research question",
                "Whether claims are supported",
                "Experimental soundness",
                "Writing clarity",
                "Community value",
                "Contextualization of prior work",
            ],
        )
        for dimension in apr["dimensions"]:
            self.assertEqual(dimension["bands"], [2.0, 4.0, 6.0, 8.0, 10.0])
        self.assertEqual(apr["coefficientSet"], "apr-iclr-cap-v2")
        self.assertEqual(apr["fusionCoefficientSet"], "apr-fusion-v1")
        self.assertFalse(Path(apr["source"]).is_absolute())
        self.assertEqual(Path(apr["source"]).name, "rubrics.py")
        self.assertNotIn(str(self.root), json.dumps(body))
        self.assertNotIn("api_key", json.dumps(body).lower())
        self.assertNotIn("token", json.dumps(body).lower())
        self.assertIn("style-src 'self' 'unsafe-inline'", headers["Content-Security-Policy"])
        self.assertIn("frame-src 'self' blob:", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_catalog_uses_live_artifact_urls(self):
        status, body, _ = self.json_request("/api/live/catalog")
        self.assertEqual(status, 200)
        self.assertFalse(body["demo"])
        self.assertEqual([p["id"] for p in body["projects"]], ["sample-one", "sample-two"])
        p1 = body["projects"][0]
        self.assertIsNotNone(p1["proposal"])
        self.assertTrue(p1["proposal"]["url"].startswith("/api/live/artifacts/"))
        self.assertNotIn("/api/artifacts/", json.dumps(body))

    def test_static_spa_and_security_headers(self):
        status, body, headers = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="root"', body)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("style-src 'self' 'unsafe-inline'", headers["Content-Security-Policy"])
        self.assertIn("frame-src 'self' blob:", headers["Content-Security-Policy"])
        self.assertIn("object-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertNotIn("Access-Control-Allow-Origin", headers)

        status, body, headers = self.request("/assets/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"workspace", body)
        self.assertIn("javascript", headers["Content-Type"])

        status, body, _ = self.request("/projects/sample-two")
        self.assertEqual(status, 200)
        self.assertIn(b'id="root"', body)

        status, _, _ = self.request("/assets/missing.js")
        self.assertEqual(status, 404)
        status, _, _ = self.request("/api/unknown")
        self.assertEqual(status, 404)
        for api_path in ("/api", "/api/live/artifacts"):
            status, _, _ = self.request(api_path)
            self.assertEqual(status, 404)
        status, _, _ = self.request("/..%2F..%2Fetc%2Fpasswd")
        self.assertEqual(status, 404)

    def test_artifacts_are_allowlisted_and_hash_checked(self):
        document = self.root / "evidence" / "note.md"
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_text("allowlisted evidence")
        url = self.live_asset(document)
        status, body, headers = self.request(url)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"allowlisted evidence")
        self.assertIn("text/plain", headers["Content-Type"])

        pdf = self.root / "evidence" / "paper.pdf"
        pdf.write_bytes(b"original-pdf")
        pdf_url = self.live_asset(pdf, "pdf")
        status, body, headers = self.request(pdf_url)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"original-pdf")
        self.assertEqual(headers["Content-Type"], "application/pdf")
        pdf.write_bytes(b"overwritten-pdf")
        self.assertEqual(self.request(pdf_url)[0], 409)

        self.assertEqual(self.request("/api/live/artifacts/not-a-key")[0], 404)
        self.assertEqual(self.request("/api/live/artifacts/" + "0" * 24)[0], 404)

        outside = self.root / "escape"
        if not outside.exists():
            os.symlink("/etc/passwd", outside)
        self.store.get()
        with self.store.lock:
            self.assertIsNone(self.store.catalog.asset(outside))
            self.assertIsNone(self.store.catalog.asset("/etc/passwd"))

    def test_paper_yaml_projection_hides_configuration(self):
        paper = self.root / "paper.yaml"
        paper.write_text(
            "title: Safe Paper\n"
            "contributions: [Supported contribution]\n"
            "api_key: NEVER_EXPOSE\n"
            "writing:\n"
            "  token: SECRET_TOKEN\n"
        )
        url = self.live_asset(paper)
        status, body, _ = self.request(url)
        self.assertEqual(status, 200)
        self.assertIn(b"Safe Paper", body)
        self.assertIn(b"Supported contribution", body)
        self.assertNotIn(b"NEVER_EXPOSE", body)
        self.assertNotIn(b"SECRET_TOKEN", body)

    def test_rejects_writes_and_non_loopback_hosts(self):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            self.assertEqual(self.request("/api/live/catalog", method)[0], 405)
        self.assertEqual(self.request("/", headers={"Host": "attacker.example"})[0], 403)

    def test_static_index_symlink_cannot_escape_build_root(self):
        with tempfile.TemporaryDirectory() as outside_dir, tempfile.TemporaryDirectory() as dist_dir:
            secret = Path(outside_dir) / "secret.html"
            secret.write_text("OUTSIDE_SECRET")
            dist = Path(dist_dir)
            os.symlink(secret, dist / "index.html")
            server = ThreadingHTTPServer(
                ("127.0.0.1", 0), handler_for(Store(self.root, dist), dist)
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for path in ("/", "/client/route"):
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", server.server_port, timeout=10
                    )
                    conn.request("GET", path)
                    response = conn.getresponse()
                    body = response.read()
                    conn.close()
                    self.assertEqual(response.status, 503)
                    self.assertIn(b"Frontend build unavailable", body)
                    self.assertNotIn(b"OUTSIDE_SECRET", body)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_missing_frontend_build_is_reported_without_leaking_paths(self):
        missing_dist = self.dist / "does-not-exist"
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), handler_for(Store(self.root, missing_dist), missing_dist)
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            conn.request("GET", "/")
            response = conn.getresponse()
            body = response.read()
            conn.close()
            self.assertEqual(response.status, 503)
            self.assertIn(b"Frontend build unavailable", body)
            self.assertNotIn(str(missing_dist).encode(), body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
