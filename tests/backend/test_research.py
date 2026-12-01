"""Tests for real-project enrichment, LaTeX access and Cloudflare Access gating.

All inputs are temporary files; no real research record is read or modified.
"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import research  # noqa: E402
from server import AccessVerifier, handler_for, main  # noqa: E402


def _tar(path: Path, members: dict[str, bytes]):
    with tarfile.open(path, "w:gz") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


class SourceSetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_archive_indexes_only_safe_latex_members_and_verifies_reads(self):
        tar = self.root / "src.tar.gz"
        _tar(tar, {"draft/abstract.tex": b"abstract", "refs.bib": b"@a{}", "paper.yaml": b"secret: 1",
                   "../escape.tex": b"no", "/abs.tex": b"no"})
        source = research.SourceSet("archive", tar, "Archive", "note")
        self.assertEqual(sorted(source.index()), ["draft/abstract.tex", "refs.bib"])
        self.assertEqual(source.read("draft/abstract.tex"), b"abstract")
        for bad in ("paper.yaml", "../escape.tex", "/abs.tex", "missing.tex"):
            with self.assertRaises(KeyError):
                source.read(bad)
        self.assertEqual(source.hashes_by_name(), {"abstract.tex": hashlib.sha256(b"abstract").hexdigest()})

    def test_directory_respects_mtime_limit_and_symlinks(self):
        folder = self.root / "build"
        folder.mkdir()
        (folder / "old.tex").write_text("old")
        (folder / "new.tex").write_text("new")
        (folder / "notes.md").write_text("ignored")
        os.utime(folder / "old.tex", (1000, 1000))
        os.utime(folder / "new.tex", (3000, 3000))
        outside = self.root / "outside.tex"
        outside.write_text("outside")
        (folder / "link.tex").symlink_to(outside)
        source = research.SourceSet("directory", folder, "Build", "note", max_mtime=2000)
        self.assertEqual(list(source.index()), ["old.tex"])

    def test_binding_reports_verified_mismatch_and_unverifiable(self):
        folder = self.root / "v1"
        folder.mkdir()
        (folder / "a.tex").write_text("A")
        (folder / "b.tex").write_text("B")
        review_dir = self.root / "review"
        review_dir.mkdir()
        (review_dir / "review_package.json").write_text("{}")
        sha = lambda s: hashlib.sha256(s.encode()).hexdigest()  # noqa: E731
        review = {"source": {"label": "review/review_package.json"}}
        source = research.SourceSet("directory", folder, "Archived", "note")

        (review_dir / "review_binding.json").write_text(json.dumps({"artifact_hashes": {"a.tex": sha("A"), "b.tex": sha("B")}}))
        self.assertEqual(research._binding(review, self.root, [source])["status"], "verified")
        (review_dir / "review_binding.json").write_text(json.dumps({"artifact_hashes": {"a.tex": sha("A"), "b.tex": sha("changed")}}))
        result = research._binding(review, self.root, [source])
        self.assertEqual((result["status"], result["matched"], result["total"]), ("mismatch", 1, 2))
        self.assertEqual(research._binding(review, self.root, [])["status"], "unverifiable")
        (review_dir / "review_binding.json").unlink()
        self.assertEqual(research._binding(review, self.root, [source])["status"], "unverifiable")


class _FakeStore:
    static_root = None

    def __init__(self, sets):
        self.sets = sets
        self.catalog = SimpleNamespace(root=Path("/"))

    def get(self):
        return {"projects": []}

    def latex(self, project, version):
        if (project, version) not in self.sets:
            raise KeyError(version)
        return {"sets": [{"files": list(s.index())} for s in self.sets[(project, version)]]}

    def latex_file(self, project, version, number, name):
        sets = self.sets.get((project, version))
        if sets is None or not 0 <= number < len(sets):
            raise KeyError(version)
        return sets[number].read(name)


class _StaticKeys:
    def __init__(self, key):
        self.key = key

    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key=self.key)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives.asymmetric import rsa
        import jwt

        cls.jwt = jwt
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        dist = root / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html><body>ok</body></html>")
        tar = root / "s.tar.gz"
        _tar(tar, {"draft/intro.tex": b"\\section{Intro}"})
        store = _FakeStore({("sample-a", "v001"): [research.SourceSet("archive", tar, "Archive", "note")]})
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.aud = "a" * 64
        access = AccessVerifier("team", cls.aud)
        access._keys = _StaticKeys(cls.key.public_key())
        cls.servers = []
        for acc in (None, access):
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(store, dist, access=acc,
                                                                       public_host="workspace.example.org" if acc else None))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.servers.append(server)

    @classmethod
    def tearDownClass(cls):
        for server in cls.servers:
            server.shutdown()
            server.server_close()
        cls.tmp.cleanup()

    def get(self, index, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.servers[index].server_address[1], timeout=5)
        conn.request("GET", path, headers={"Host": "127.0.0.1", **(headers or {})})
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, body

    def token(self, **overrides):
        now = int(time.time())
        claims = {"aud": [self.aud], "iss": "https://team.cloudflareaccess.com", "iat": now, "exp": now + 300,
                  "email": "tester@example.com", **overrides}
        return self.jwt.encode(claims, self.key, algorithm="RS256")

    def test_latex_routes_list_and_read_only_indexed_members(self):
        status, body = self.get(0, "/api/live/latex/sample-a/v001")
        self.assertEqual((status, json.loads(body)["sets"][0]["files"]), (200, ["draft/intro.tex"]))
        status, body = self.get(0, "/api/live/latex/sample-a/v001/file?set=0&name=draft%2Fintro.tex")
        self.assertEqual((status, body), (200, b"\\section{Intro}"))
        for path in ("/api/live/latex/sample-a/v001/file?set=0&name=..%2F..%2Fetc%2Fpasswd",
                     "/api/live/latex/sample-a/v001/file?set=3&name=draft%2Fintro.tex",
                     "/api/live/latex/sample-a/v999", "/api/live/latex/..%2Fsa/v001"):
            self.assertEqual(self.get(0, path)[0], 404, path)

    def test_access_gate_requires_a_valid_cloudflare_jwt_for_api_routes(self):
        api = "/api/live/latex/sample-a/v001"
        self.assertEqual(self.get(1, api)[0], 401)
        self.assertEqual(self.get(1, api, {"Cf-Access-Jwt-Assertion": "forged"})[0], 401)
        self.assertEqual(self.get(1, api, {"Cf-Access-Jwt-Assertion": self.token(aud=["b" * 64])})[0], 401)
        self.assertEqual(self.get(1, api, {"Cf-Access-Jwt-Assertion": self.token(exp=int(time.time()) - 10)})[0], 401)
        self.assertEqual(self.get(1, api, {"Cf-Access-Jwt-Assertion": self.token(iss="https://other.cloudflareaccess.com")})[0], 401)
        self.assertEqual(self.get(1, api, {"Cf-Access-Jwt-Assertion": self.token()})[0], 200)
        self.assertEqual(self.get(1, api, {"Cookie": f"CF_Authorization={self.token()}"})[0], 200)
        # The public hostname is accepted only on the Access-protected handler.
        self.assertEqual(self.get(1, "/", {"Host": "workspace.example.org"})[0], 200)
        self.assertEqual(self.get(0, "/", {"Host": "workspace.example.org"})[0], 403)

    def test_public_host_cannot_start_without_authentication(self):
        with self.assertRaises(SystemExit):
            main(["--public-host", "workspace.example.org"])
        with self.assertRaises(SystemExit):
            main(["--public-host", "workspace.example.org", "--access-team", "team", "--access-aud", "short"])
        with self.assertRaises(SystemExit):
            main(["--public-host", "workspace.example.org", "--password-hash-file", "/nonexistent/hash.json"])


class PasswordGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import password_gate

        cls.pg = password_gate
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        dist = root / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html><body>secret app</body></html>")
        hash_file = root / "pw.json"
        hash_file.write_text(json.dumps(password_gate.make_hash("correct-horse")))
        cls.gate = password_gate.PasswordGate(hash_file)
        tar = root / "s.tar.gz"
        _tar(tar, {"draft/intro.tex": b"\\section{Intro}"})
        store = _FakeStore({("sample-a", "v001"): [research.SourceSet("archive", tar, "Archive", "note")]})
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(store, dist, public_host="workspace.example.org", gate=cls.gate))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        hdrs = {"Host": "workspace.example.org", **(headers or {})}
        if body is not None:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=hdrs)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response, data

    def test_everything_is_hidden_until_the_password_is_entered(self):
        response, body = self.request("GET", "/")
        self.assertEqual(response.status, 401)
        self.assertIn(b"Access password", body)
        self.assertNotIn(b"secret app", body)
        response, body = self.request("GET", "/api/live/latex/sample-a/v001")
        self.assertEqual(response.status, 401)
        self.assertNotIn(b"intro", body)
        forged = {"Cookie": f"{self.pg.COOKIE}=9999999999.abc.deadbeef"}
        self.assertEqual(self.request("GET", "/", headers=forged)[0].status, 401)

    def test_correct_password_sets_session_cookie_and_unlocks(self):
        response, _ = self.request("POST", "/__login", "password=correct-horse", {"CF-Connecting-IP": "203.0.113.9"})
        self.assertEqual(response.status, 303)
        cookie = response.getheader("Set-Cookie")
        for part in ("HttpOnly", "SameSite=Strict", "Secure", "Path=/"):
            self.assertIn(part, cookie)
        self.assertNotIn("Max-Age", cookie)
        self.assertNotIn("Expires", cookie)
        session = {"Cookie": cookie.split(";")[0]}
        response, body = self.request("GET", "/", headers=session)
        self.assertEqual((response.status, b"secret app" in body), (200, True))
        self.assertEqual(self.request("GET", "/api/live/latex/sample-a/v001", headers=session)[0].status, 200)
        response, _ = self.request("GET", "/__logout", headers=session)
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))
        # Writes other than the login form are still rejected.
        self.assertEqual(self.request("POST", "/api/live/catalog", "x=1", session)[0].status, 405)

    def test_wrong_passwords_are_rate_limited_per_client(self):
        ip = {"CF-Connecting-IP": "198.51.100.7"}
        for _ in range(self.pg.IP_MAX):
            self.assertEqual(self.request("POST", "/__login", "password=nope", ip)[0].status, 401)
        # Even the right password is refused while the client is locked out.
        self.assertEqual(self.request("POST", "/__login", "password=correct-horse", ip)[0].status, 429)
        other = {"CF-Connecting-IP": "198.51.100.8"}
        self.assertEqual(self.request("POST", "/__login", "password=correct-horse", other)[0].status, 303)
        self.assertEqual(self.request("POST", "/__login", "x" * 2000, other)[0].status, 413)


class CatalogRepairBuildTests(unittest.TestCase):
    def test_completed_and_repair_builds_both_exposed_with_distinct_status(self):
        import hashlib
        import tempfile
        import catalog

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paper = root / "runs/demo/paper"
            build = paper / "build"
            build.mkdir(parents=True)
            pdf_bytes = b"%PDF-1.4 repair draft\n"
            (build / "paper.pdf").write_bytes(pdf_bytes)
            pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

            rows = [
                {
                    "id": "job-done",
                    "request_id": "demo-write-1",
                    "kind": "write",
                    "status": "completed",
                    "created": 100.0,
                    "finished": 110.0,
                    "result": {
                        "status": "completed",
                        "pages": 12,
                        "target_pages": 12,
                        "artifacts": [{"path": "build/paper.pdf", "sha256": "0" * 64}],
                    },
                    "sources": {},
                },
                {
                    "id": "job-503",
                    "request_id": "demo-write-2",
                    "kind": "write",
                    "status": "failed",
                    "created": 150.0,
                    "finished": 155.0,
                    "result": {},
                    "sources": {},
                },
                {
                    "id": "job-repair",
                    "request_id": "demo-write-3",
                    "kind": "write",
                    "status": "failed",
                    "created": 200.0,
                    "finished": 220.0,
                    "result": {
                        "status": "draft_needs_layout_repair",
                        "pages": 19,
                        "target_pages": 15,
                        "length_status": "over_length",
                        "editorial_issues": [
                            {"kind": "typesetting_overflow", "count": 3},
                            {"kind": "image_review", "id": "apd-appealer", "verdict": "revise"},
                        ],
                        "artifacts": [{"path": "build/paper.pdf", "sha256": pdf_sha}],
                    },
                    "sources": {},
                },
            ]
            cat = catalog.Catalog(root)
            versions, _, _ = cat.job_versions(paper, rows, {"requestPrefix": "demo-", "archivePath": "runs/demo/paper/build"})
            by_id = {v["id"]: v for v in versions}
            self.assertEqual(set(by_id.keys()), {"write-1", "write-3"})
            self.assertEqual(by_id["write-1"]["buildStatus"], "completed")
            self.assertEqual(by_id["write-3"]["buildStatus"], "needs_repair")
            self.assertEqual(by_id["write-3"]["kind"], "Draft · needs layout repair")
            self.assertIsNotNone(by_id["write-3"]["pdf"])
            self.assertTrue(any("over_length" in x for x in by_id["write-3"]["repairIssues"]))
            self.assertTrue(any("Typesetting overflow: 3" in x for x in by_id["write-3"]["repairIssues"]))


if __name__ == "__main__":
    unittest.main()
