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

    def test_finalize_exports_strict_handoff_contract_and_handoff_jsonl(self):
        """Finalizing a proposal emits strict schema-v2 planned_protocol, Service.create()-valid receipt,
        proposal_sha256-bound literature, relative artifact paths, and idempotent HANDOFF.jsonl."""
        from backend.proposal_loop import resolve_runtime_paths, server

        resolve_runtime_paths()
        from research_loop import proposal_handoff as ph
        from research_loop.service import Service

        proposal_md = (
            "# Certifiable Patch-Occlusion Robustness\n\n"
            "## Problem and Hypotheses\n"
            "H1: Across 10 random seeds on Olivetti Faces and Digits, our patch-localized hybrid detector "
            "achieves at least 0.90 AUROC and outperforms the holistic RBF-SVM baseline by at least 0.05 margin.\n\n"
            "## Experimental Protocol and Controls\n"
            "We evaluate on held-out occlusion splits using paired bootstrap 95% confidence intervals across 10 seeds. "
            "Strongest baselines include holistic RBF-SVM and patch-mean ablation without localization.\n\n"
            "## Falsification and Stop Conditions\n"
            "This claim is falsified if clean accuracy degrades by more than 0.02 below holistic RBF-SVM or AUROC falls below 0.85.\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "proj"
            ws.mkdir(parents=True)
            reg = server.WorkspaceRegistry(
                "http://127.0.0.1:9",
                "tok",
                base_url="http://127.0.0.1:9/v1",
                api_key="dummy-key",
            )
            _, svc = reg.get_service(str(ws))
            import base64

            created = svc.proposals.create(
                {
                    "title": "Certifiable Patch-Occlusion Robustness",
                    "filename": "proposal.md",
                    "purpose": "original_research",
                    "content_base64": base64.b64encode(proposal_md.encode("utf-8")).decode("ascii"),
                }
            )
            draft_id = created["id"]

            detail = reg.apply_decision(str(ws), draft_id, {"action": "finalize", "allow_human_freeze": True})
            self.assertEqual(detail["ui_state"], "finalized")
            self.assertIsNotNone(detail.get("handoff_summary"))

            # 1. proposal-requirements.json strictly passes proposal_handoff.validate_packet(confirmed=True)
            prop_text = (ws / "proposal.md").read_text(encoding="utf-8")
            req_pkt = json.loads((ws / "proposal-requirements.json").read_text(encoding="utf-8"))
            self.assertEqual(req_pkt["kind"], "planned_protocol")
            self.assertEqual(req_pkt["status"], "confirmed")
            self.assertEqual(req_pkt["schema_version"], ph.SCHEMA_VERSION)
            validated = ph.validate_packet(req_pkt, prop_text, confirmed=True)
            self.assertGreaterEqual(len(validated["claims"]), 1)

            # 2. proposal_finalization.json satisfies Service.create() receipt & uses portable relative paths
            fin = json.loads((ws / "proposal_finalization.json").read_text(encoding="utf-8"))
            self.assertEqual(fin["review_version"], detail["version"])
            self.assertEqual(fin["requirements_sha256"], ph.packet_sha256(req_pkt))
            self.assertIsInstance(fin["confirmed_at"], (int, float))
            for k, rel_p in (fin.get("artifacts") or {}).items():
                self.assertFalse(Path(rel_p).is_absolute(), f"Artifact {k} must be relative, got {rel_p}")

            # 3. proposal-literature.json carries proposal_sha256 binding
            lit = json.loads((ws / "proposal-literature.json").read_text(encoding="utf-8"))
            self.assertEqual(lit.get("proposal_sha256"), fin["proposal_sha256"])

            # 4. HANDOFF.jsonl has a sealed proposal_finalized record and is idempotent on re-finalize
            handoff_lines = [
                json.loads(line)
                for line in (ws / "HANDOFF.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(handoff_lines), 1)
            self.assertEqual(handoff_lines[0]["kind"], "proposal_finalized")
            self.assertEqual(handoff_lines[0]["protocol_sha"], fin["requirements_sha256"])
            self.assertTrue(handoff_lines[0]["seal_ok"])
            self.assertGreaterEqual(len(handoff_lines[0]["claims"]), 1)

            # Re-finalizing same content must not duplicate HANDOFF.jsonl entry
            reg.apply_decision(str(ws), draft_id, {"action": "finalize", "allow_human_freeze": True})
            handoff_lines_2 = [
                json.loads(line)
                for line in (ws / "HANDOFF.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(handoff_lines_2), 1)

            # 5. End-to-end check: downstream research_loop Service.create() accepts the exact exported package
            downstream_home = Path(tmp) / "downstream_rl"
            downstream_svc = Service(downstream_home, pi_url="http://127.0.0.1:9", token="tok")
            run = downstream_svc.create(
                {
                    "title": fin["title"],
                    "filename": "proposal.md",
                    "content_base64": base64.b64encode(prop_text.encode("utf-8")).decode("ascii"),
                    "config": {"executor": "claude", "run_goal": "paper", "paper_workflow": "journal"},
                },
                proposal_review=fin,
                require_review=True,
                proposal_literature=lit,
                proposal_requirements=req_pkt,
            )
            self.assertEqual(run["proposal_review"]["requirements_sha256"], fin["requirements_sha256"])
            self.assertTrue(detail["handoff_summary"]["ready"])
            self.assertEqual(detail["handoff_summary"]["status"], "ready")
            self.assertEqual(detail["handoff_summary"]["fingerprint"]["requirements_sha256"], fin["requirements_sha256"])

    def test_descriptive_protocol_missing_conditions_freezes_without_marking_executable(self):
        """A descriptive/system-test sample lacking real test/pass/fail/uncertainty criteria may be
        frozen for archiving, but MUST NOT be marked confirmed/ready or dispatched for execution."""
        import base64

        from backend.proposal_loop import resolve_runtime_paths, server

        resolve_runtime_paths()
        from research_loop import proposal_handoff as ph
        from research_loop.service import Service

        backend_dir = str(REPO_ROOT / "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        import commands

        sorting_sample = (
            "# 排序性能测试样例\n\n"
            "这是系统测试，不是新研究主张。\n\n"
            "测量 Python 内置排序和归并排序在不同数组长度上的运行时间。\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "runs" / "sort-proj"
            ws.mkdir(parents=True)
            reg = server.WorkspaceRegistry(
                "http://127.0.0.1:9",
                "tok",
                base_url="http://127.0.0.1:9/v1",
                api_key="dummy-key",
            )
            _, svc = reg.get_service(str(ws))
            created = svc.proposals.create(
                {
                    "title": "排序性能测试样例",
                    "filename": "proposal.md",
                    "purpose": "original_research",
                    "content_base64": base64.b64encode(sorting_sample.encode("utf-8")).decode("ascii"),
                }
            )
            draft_id = created["id"]

            detail = reg.apply_decision(str(ws), draft_id, {"action": "finalize", "allow_human_freeze": True})
            self.assertEqual(detail["ui_state"], "finalized")

            # Frozen packet must stay status='candidate', never fabricate comparative pass/fail from disclaimer text
            prop_text = (ws / "proposal.md").read_text(encoding="utf-8")
            req_pkt = json.loads((ws / "proposal-requirements.json").read_text(encoding="utf-8"))
            self.assertEqual(req_pkt["status"], "candidate")
            for row in req_pkt["claims"]:
                self.assertNotIn("这是系统测试，不是新研究主张", row.get("pass_condition", ""))
                self.assertNotIn("这是系统测试，不是新研究主张", row.get("fail_condition", ""))
                self.assertNotIn("这是系统测试，不是新研究主张", row.get("test", ""))
            self.assertTrue(ph.unresolved_claims(req_pkt))
            with self.assertRaises(ValueError):
                ph.validate_packet(req_pkt, prop_text, confirmed=True)

            # Finalization receipt & live handoff summary must report frozen_incomplete / ready=False
            fin = json.loads((ws / "proposal_finalization.json").read_text(encoding="utf-8"))
            self.assertFalse(fin["autonomous_execution_authorized"])
            self.assertEqual(fin["handoff_status"], "frozen_incomplete")
            self.assertEqual(fin["requirements_status"], "candidate")
            self.assertTrue(fin["unresolved_claims"])

            hs = detail["handoff_summary"]
            self.assertFalse(hs["ready"])
            self.assertEqual(hs["status"], "frozen_incomplete")
            self.assertIsNone(hs["fingerprint"])
            self.assertTrue(hs["unresolved_claims"])

            # HANDOFF.jsonl must NOT record seal_ok=True
            handoff_rows = [
                json.loads(line)
                for line in (ws / "HANDOFF.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(handoff_rows), 1)
            self.assertEqual(handoff_rows[0]["kind"], "proposal_frozen")
            self.assertFalse(handoff_rows[0]["seal_ok"])

            # Downstream Service.create() must reject executing this candidate packet
            downstream_svc = Service(root / "downstream_rl", pi_url="http://127.0.0.1:9", token="tok")
            with self.assertRaises(ValueError):
                downstream_svc.create(
                    {
                        "title": fin["title"],
                        "filename": "proposal.md",
                        "content_base64": base64.b64encode(prop_text.encode("utf-8")).decode("ascii"),
                        "config": {"executor": "claude", "run_goal": "paper", "paper_workflow": "journal"},
                    },
                    proposal_review=fin,
                    require_review=True,
                    proposal_requirements=req_pkt,
                )

            # Gateway CommandStore must refuse BOTH Proposal first-round ('experiments') AND APR next-round ('review')
            fake_piweb = mock.MagicMock()
            projects = {"sort-proj": {"id": "sort-proj", "workspace": "runs/sort-proj"}}
            snapshot = lambda: {"projects": [{"id": "sort-proj", "versions": [], "reviews": [], "real": {}}]}
            store = commands.CommandStore(projects, snapshot, piweb=fake_piweb, state_dir=root / "state", root=root)
            for stage in ("experiments", "review"):
                with self.assertRaises(commands.CommandError) as ctx:
                    store.create("sort-proj", stage, f"Run {stage} on incomplete protocol")
                self.assertEqual(ctx.exception.status, 409)
            fake_piweb.new_session.assert_not_called()

    def test_missing_or_tampered_handoff_files_block_readiness_and_dispatch(self):
        """Deleting or tampering with handoff artifacts invalidates live readiness and blocks dispatch."""
        import base64

        from backend.proposal_loop import resolve_runtime_paths, server

        resolve_runtime_paths()
        backend_dir = str(REPO_ROOT / "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        import commands

        valid_md = (
            "# Robust Routing Protocol\n\n"
            "## Hypotheses\n"
            "H1: Across 10 random seeds on Benchmark-A, our adaptive router achieves at least 0.92 accuracy "
            "and outperforms the static-threshold baseline by at least 0.04 margin.\n\n"
            "## Protocol and Controls\n"
            "We evaluate on held-out splits with paired bootstrap 95% confidence intervals across 10 seeds. "
            "Strongest baselines include static-threshold routing and an uncalibrated ablation.\n\n"
            "## Falsification\n"
            "This claim is falsified if violation rate exceeds 0.05 or accuracy falls below the static-threshold baseline.\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "runs" / "valid-proj"
            ws.mkdir(parents=True)
            reg = server.WorkspaceRegistry(
                "http://127.0.0.1:9",
                "tok",
                base_url="http://127.0.0.1:9/v1",
                api_key="dummy-key",
            )
            _, svc = reg.get_service(str(ws))
            created = svc.proposals.create(
                {
                    "title": "Robust Routing Protocol",
                    "filename": "proposal.md",
                    "purpose": "original_research",
                    "content_base64": base64.b64encode(valid_md.encode("utf-8")).decode("ascii"),
                }
            )
            draft_id = created["id"]
            detail = reg.apply_decision(str(ws), draft_id, {"action": "finalize", "allow_human_freeze": True})
            self.assertTrue(detail["handoff_summary"]["ready"])

            saved_req = (ws / "proposal-requirements.json").read_text(encoding="utf-8")
            fake_piweb = mock.MagicMock()
            projects = {"valid-proj": {"id": "valid-proj", "workspace": "runs/valid-proj"}}
            snapshot = lambda: {"projects": [{"id": "valid-proj", "versions": [], "reviews": [], "real": {}}]}
            store = commands.CommandStore(projects, snapshot, piweb=fake_piweb, state_dir=root / "state", root=root)

            # 1. Delete proposal-requirements.json -> server summary must report ready=False & missing_files
            (ws / "proposal-requirements.json").unlink()
            after_delete = reg.get_proposal(str(ws), draft_id)
            hs_deleted = after_delete["handoff_summary"]
            self.assertFalse(hs_deleted["ready"])
            self.assertEqual(hs_deleted["status"], "missing_artifacts")
            self.assertIn("proposal-requirements.json", hs_deleted["missing_files"])
            self.assertIsNone(hs_deleted["fingerprint"])

            for stage in ("experiments", "review"):
                with self.assertRaises(commands.CommandError) as ctx:
                    store.create("valid-proj", stage, f"Execute {stage} with missing requirements")
                self.assertEqual(ctx.exception.status, 409)
            fake_piweb.new_session.assert_not_called()

            # 2. Restore proposal-requirements.json, then tamper with proposal.md -> hash mismatch must block both stages
            (ws / "proposal-requirements.json").write_text(saved_req, encoding="utf-8")
            (ws / "proposal.md").write_text(valid_md + "\nTampered trailing note.\n", encoding="utf-8")
            after_tamper = reg.get_proposal(str(ws), draft_id)
            self.assertFalse(after_tamper["handoff_summary"]["ready"])
            self.assertEqual(after_tamper["handoff_summary"]["status"], "invalid")
            for stage in ("experiments", "review"):
                with self.assertRaises(commands.CommandError) as ctx2:
                    store.create("valid-proj", stage, f"Execute {stage} with tampered proposal")
                self.assertEqual(ctx2.exception.status, 409)
            fake_piweb.new_session.assert_not_called()

    def test_commands_context_injects_finalized_handoff_package_and_unclipped_protocol(self):
        """CommandStore.context() for stage='experiments' injects all finalized handoff files
        and preserves proposal.md beyond the legacy 5,000-character cutoff."""
        backend_dir = str(REPO_ROOT / "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        import commands

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "runs" / "demo-proj"
            ws.mkdir(parents=True)
            long_body = ("Intro context sentence. " * 260) + "\n## Experimental Protocol\nUNIQUE_TAIL_PROTOCOL_MARKER_9981\n"
            (ws / "proposal.md").write_text(long_body, encoding="utf-8")
            (ws / "proposal_finalization.json").write_text(
                json.dumps({"status": "finalized", "requirements_sha256": "reqsha123456"}),
                encoding="utf-8",
            )
            (ws / "proposal-requirements.json").write_text(
                json.dumps({"kind": "planned_protocol", "claims": [{"id": "claim_1", "claim": "UNIQUE_CLAIM_442"}]}),
                encoding="utf-8",
            )
            (ws / "execution-protocol.json").write_text(
                json.dumps({"strongest_baselines": ["UNIQUE_BASELINE_773"]}),
                encoding="utf-8",
            )
            (ws / "rq-contract.json").write_text(
                json.dumps({"status": "human_confirmed", "contract": {"core_rq": "UNIQUE_CORE_RQ_551"}}),
                encoding="utf-8",
            )
            (ws / "workspace-capabilities.json").write_text(
                json.dumps({"hardware": {"cpu_cores": 8, "gpu": "UNIQUE_GPU_TAG"}}),
                encoding="utf-8",
            )
            (ws / "proposal-literature.json").write_text(
                json.dumps({"proposal_sha256": "abc", "sources": [{"id": "S1", "year": 2025, "title": "UNIQUE_REF_TITLE"}]}),
                encoding="utf-8",
            )

            projects = {"demo-proj": {"id": "demo-proj", "workspace": "runs/demo-proj"}}
            snapshot = lambda: {
                "projects": [
                    {
                        "id": "demo-proj",
                        "name": "Demo",
                        "title": "Demo Title",
                        "status": "Active",
                        "statusNote": "Ready",
                        "proposalVersion": "v2",
                        "proposal": {"label": "runs/demo-proj/proposal.md"},
                        "innovations": [],
                        "versions": [],
                        "reviews": [],
                        "real": {"runningJobs": [], "handoffs": [], "tables": [], "documents": {}},
                    }
                ]
            }
            store = commands.CommandStore(projects, snapshot, state_dir=root / "state" / "commands", root=root)
            ctx = store.context("demo-proj", "experiments")
            for marker in (
                "UNIQUE_TAIL_PROTOCOL_MARKER_9981",
                "reqsha123456",
                "UNIQUE_CLAIM_442",
                "UNIQUE_BASELINE_773",
                "UNIQUE_CORE_RQ_551",
                "UNIQUE_GPU_TAG",
                "UNIQUE_REF_TITLE",
            ):
                self.assertIn(marker, ctx, f"Missing expected handoff marker in PiWeb Plan context: {marker}")

            # Verify stage='review' (APR -> next-round closed-loop handoff) also receives finalized handoff & RQ contract
            ctx_review = store.context("demo-proj", "review")
            for marker in ("reqsha123456", "UNIQUE_CLAIM_442", "UNIQUE_CORE_RQ_551", "UNIQUE_GPU_TAG"):
                self.assertIn(marker, ctx_review, f"Missing expected handoff marker in review stage context: {marker}")

            # Verify EXEC_PROTOCOL encodes the verified APD long-format CSV, HANDOFF.jsonl, and execution-record.json guard
            self.assertIn("higher_is_better", commands.EXEC_PROTOCOL)
            self.assertIn("HANDOFF.jsonl", commands.EXEC_PROTOCOL)
            self.assertIn("executed_method_audit", commands.EXEC_PROTOCOL)


if __name__ == "__main__":
    unittest.main()
