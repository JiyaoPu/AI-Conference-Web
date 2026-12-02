"""Unit and isolated boot tests for the bundled backend.proposal_loop service package."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ProposalLoopModuleTests(unittest.TestCase):
    def test_no_symlinks_hardcoded_local_paths_or_secrets(self):
        pkg_dir = REPO_ROOT / "backend" / "proposal_loop"
        all_files = sorted(p for p in pkg_dir.rglob("*") if p.is_file() or p.is_symlink())
        py_files = [p for p in all_files if p.suffix == ".py"]
        self.assertGreaterEqual(len(py_files), 20)
        for path in all_files:
            self.assertFalse(path.is_symlink(), f"Symlink must not be committed: {path}")
        for path in py_files:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/home/shiyou", text, f"Hardcoded local path found in {path}")
            self.assertIsNone(
                re.search(r"sk-[A-Za-z0-9_-]{12,}", text),
                f"Possible secret token found in {path}",
            )

    def test_import_and_runtime_path_resolution_defaults_to_bundled_vendor(self):
        from backend.proposal_loop import apr_llm_cmd, resolve_runtime_paths, server

        self.assertTrue(server.APR_CMD_SHIM.is_file())
        self.assertEqual(server.APR_CMD_SHIM.name, "apr_llm_cmd.py")
        bundled_root = REPO_ROOT / "backend" / "proposal_loop" / "vendor"
        self.assertTrue((bundled_root / "research_loop" / "service.py").is_file())
        self.assertTrue((bundled_root / "research_loop" / "proposal_apr_elevation.py").is_file())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apr_src = root / "AutoPaperReview" / "src"
            apr_src.mkdir(parents=True)
            env_file = root / ".env.test"
            env_file.write_text("APR_PROPOSAL_MODEL=claude-sonnet-5-5\n", encoding="utf-8")

            # Default resolution uses bundled vendor/research_loop even with empty WORKSPACE_ROOT
            with mock.patch.dict(
                os.environ,
                {
                    "WORKSPACE_ROOT": str(root),
                    "AICONF_AI_RESEARCH_LOOP_DIR": "",
                    "AICONF_APR_SRC_DIR": str(apr_src),
                },
                clear=False,
            ):
                os.environ.pop("APR_PROPOSAL_MODEL", None)
                resolved = resolve_runtime_paths(str(env_file))
                self.assertEqual(resolved["bundled_research_loop_dir"], bundled_root.resolve())
                self.assertEqual(resolved["ai_research_loop_dir"], bundled_root.resolve())
                self.assertEqual(resolved["apr_src_dir"], apr_src.resolve())
                self.assertEqual(resolved["env_file"], env_file.resolve())
                self.assertEqual(server.APR_MERIT_MODEL, "claude-sonnet-5-5")

            # Explicit AICONF_AI_RESEARCH_LOOP_DIR override is still respected
            custom_loop = root / "Custom-Research-Loop"
            custom_loop.mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {
                    "WORKSPACE_ROOT": str(root),
                    "AICONF_AI_RESEARCH_LOOP_DIR": str(custom_loop),
                    "AICONF_APR_SRC_DIR": str(apr_src),
                },
                clear=False,
            ):
                resolved_override = resolve_runtime_paths(str(env_file))
                self.assertEqual(resolved_override["ai_research_loop_dir"], custom_loop.resolve())

            # Verify apr_llm_cmd env loader reads explicit --env-file cleanly
            merged = apr_llm_cmd.load_env_multi([env_file])
            self.assertEqual(merged.get("APR_PROPOSAL_MODEL"), "claude-sonnet-5-5")

    def test_cli_entrypoints_help_and_phase_b_alias(self):
        proc = subprocess.run(
            [sys.executable, "-m", "backend.proposal_loop", "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--port", proc.stdout)
        self.assertIn("--env-file", proc.stdout)

        proc_shim = subprocess.run(
            [sys.executable, "-m", "backend.proposal_loop.apr_llm_cmd", "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_shim.returncode, 0, proc_shim.stderr)
        self.assertIn("--env-file", proc_shim.stdout)

        # Ensure both switch_to_phase_b and legacy lock_phase_b are accepted
        src = (REPO_ROOT / "backend" / "proposal_loop" / "server.py").read_text(encoding="utf-8")
        self.assertIn('"switch_to_phase_b"', src)
        self.assertIn('"lock_phase_b"', src)

    def test_isolated_bundled_research_loop_imports_and_live_http_boot(self):
        """Boot `python3 -m backend.proposal_loop` in an isolated environment with NO external repos."""
        with tempfile.TemporaryDirectory() as tmp:
            empty_ws = Path(tmp) / "workspace"
            empty_ws.mkdir(parents=True)
            dummy_env_file = Path(tmp) / "empty.env"
            dummy_env_file.write_text("", encoding="utf-8")

            clean_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmp,
                "WORKSPACE_ROOT": str(empty_ws),
                "AICONF_RESEARCH_ROOT": str(empty_ws),
                "CALMABACUS_CHAT_API_KEY": "test-isolated-dummy-key",
                "PYTHONPATH": "",
            }

            # 1. Verify every bundled proposal/research_loop module imports cleanly without external checkouts
            check_code = (
                "from backend.proposal_loop import resolve_runtime_paths; "
                "p = resolve_runtime_paths(); "
                "import research_loop; "
                "from research_loop import service, store, agents, notifications, redaction, model_policy, "
                "streaming, activity, proposal_apr_elevation, proposal_citations, proposal_finalizer, "
                "proposal_handoff, proposal_judge, proposal_preflight, proposal_workflow, structured; "
                "assert 'vendor/research_loop' in research_loop.__file__.replace('\\\\', '/'), research_loop.__file__; "
                "print('IMPORTS_OK')"
            )
            imp_proc = subprocess.run(
                [sys.executable, "-c", check_code],
                cwd=str(REPO_ROOT),
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(imp_proc.returncode, 0, f"stdout={imp_proc.stdout}\nstderr={imp_proc.stderr}")
            self.assertIn("IMPORTS_OK", imp_proc.stdout)

            # 2. Boot the actual HTTP service and verify /health and /api/proposals?cwd=... return HTTP 200
            port = _free_port()
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "backend.proposal_loop",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--env-file",
                    str(dummy_env_file),
                ],
                cwd=str(REPO_ROOT),
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                base = f"http://127.0.0.1:{port}"
                healthy = False
                for _ in range(50):
                    if proc.poll() is not None:
                        break
                    try:
                        with urllib.request.urlopen(f"{base}/health", timeout=1) as resp:
                            if resp.status == 200:
                                payload = json.loads(resp.read().decode("utf-8"))
                                if payload.get("ok") is True:
                                    healthy = True
                                    break
                    except Exception:
                        time.sleep(0.1)
                self.assertTrue(
                    healthy,
                    f"proposal_loop failed to start (rc={proc.poll()}): "
                    f"stderr={proc.stderr.read() if proc.poll() is not None and proc.stderr else ''}",
                )

                qs = urllib.parse.urlencode({"cwd": str(empty_ws)})
                with urllib.request.urlopen(f"{base}/api/proposals?{qs}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data.get("cwd"), str(empty_ws.resolve()))
                    self.assertIsInstance(data.get("proposals"), list)
                    self.assertEqual(data["proposals"], [])
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
