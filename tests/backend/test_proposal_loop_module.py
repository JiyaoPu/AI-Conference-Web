"""Unit tests for the bundled backend.proposal_loop service package."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class ProposalLoopModuleTests(unittest.TestCase):
    def test_no_hardcoded_local_user_paths_or_secrets(self):
        pkg_dir = REPO_ROOT / "backend" / "proposal_loop"
        py_files = sorted(pkg_dir.glob("*.py"))
        self.assertGreaterEqual(len(py_files), 4)
        for path in py_files:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/home/shiyou", text, f"Hardcoded local path found in {path.name}")
            self.assertNotIn("sk-", text, f"Possible secret token found in {path.name}")

    def test_import_and_runtime_path_resolution(self):
        from backend.proposal_loop import apr_llm_cmd, resolve_runtime_paths, server

        self.assertTrue(server.APR_CMD_SHIM.is_file())
        self.assertEqual(server.APR_CMD_SHIM.name, "apr_llm_cmd.py")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_dir = root / "AI-Research-Loop"
            apr_src = root / "AutoPaperReview" / "src"
            loop_dir.mkdir(parents=True)
            apr_src.mkdir(parents=True)
            env_file = root / ".env.test"
            env_file.write_text("APR_PROPOSAL_MODEL=claude-sonnet-5-5\n", encoding="utf-8")

            with mock.patch.dict(
                os.environ,
                {
                    "WORKSPACE_ROOT": str(root),
                    "AICONF_AI_RESEARCH_LOOP_DIR": str(loop_dir),
                    "AICONF_APR_SRC_DIR": str(apr_src),
                },
                clear=False,
            ):
                os.environ.pop("APR_PROPOSAL_MODEL", None)
                resolved = resolve_runtime_paths(str(env_file))
                self.assertEqual(resolved["ai_research_loop_dir"], loop_dir.resolve())
                self.assertEqual(resolved["apr_src_dir"], apr_src.resolve())
                self.assertEqual(resolved["env_file"], env_file.resolve())
                self.assertEqual(server.APR_MERIT_MODEL, "claude-sonnet-5-5")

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


if __name__ == "__main__":
    unittest.main()
