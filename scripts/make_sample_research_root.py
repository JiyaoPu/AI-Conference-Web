#!/usr/bin/env python3
"""Generate a SYNTHETIC research root for local development and tests.

Everything written here is invented sample data (titles, scores, results), clearly
labelled as such. It mirrors the on-disk layout the gateway reads from real
APD/APR deployments, so the real-project views, LaTeX browser, APR history and
live-update path can be exercised without any private research records.

Usage:
    python3 scripts/make_sample_research_root.py [OUT_DIR]      # default .local/sample

Writes OUT_DIR/root (research root) and OUT_DIR/projects.json (projects config).
Point AICONF_RESEARCH_ROOT and AICONF_PROJECTS_CONFIG at them.
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DIMS = ["originality", "importance_of_research_question", "claims_supported", "experimental_soundness",
        "writing_clarity", "community_value", "prior_work_contextualization"]
T0 = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(path: Path, data: str | bytes) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = data.encode() if isinstance(data, str) else data
    path.write_bytes(raw)
    return raw


def pdf(title: str, lines: list[str]) -> bytes:
    """A tiny valid one-page PDF."""
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    text = "BT /F1 18 Tf 72 740 Td (" + esc(title) + ") Tj ET\n" + "".join(
        f"BT /F1 11 Tf 72 {700 - 18 * i} Td ({esc(line)}) Tj ET\n" for i, line in enumerate(lines))
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
               f"<< /Length {len(text)} >>\nstream\n{text}endstream",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n{body}\nendobj\n".encode())
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    out.write("".join(f"{o:010d} 00000 n \n" for o in offsets).encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def tex_files(version: int) -> dict[str, str]:
    return {
        "abstract.tex": f"% SYNTHETIC SAMPLE\nWe study a toy sequence model (sample revision {version}). All numbers are invented.\n",
        "introduction.tex": f"\\section{{Introduction}}\nSample introduction, revision {version}.\n",
        "results.tex": f"\\section{{Results}}\nThe sample method scores {0.80 + version / 100:.2f} on the toy benchmark.\n",
    }


def review_package(manuscript_hash: str, scores: list[int], venue: str) -> dict:
    return {
        "metadata": {"review_mode": "llm_review", "adapter": "synthetic-sample"},
        "manuscript": {"sha256": manuscript_hash},
        "dimension_scores": [{"dimension": d, "score": float(s)} for d, s in zip(DIMS, scores)],
        "issues": [{"title": {"primary": "Sample issue: add a second dataset"}}],
        "venue_conclusions": [{"id": "ICLR", "outcome": venue}, {"id": "TPAMI", "outcome": "major_revision"}],
        "overall_score": None,
    }


def findings(n: int) -> dict:
    items = [{"id": f"I{i:03d}", "severity": "major" if i == 1 else "minor", "disposition": "fixable",
              "location": "Results", "title": f"Sample finding {i}: clarify the toy baseline",
              "required_action": "Explain the baseline in one sentence (synthetic sample)."} for i in range(1, n + 1)]
    return {"findings": items}


def report(version: str, scores: list[int]) -> str:
    rows = "\n".join(f"| {d} | {s} |" for d, s in zip(DIMS, scores))
    return (f"# Sample APR review of {version}\n\n> SYNTHETIC SAMPLE — not a real review.\n\n## Scores\n\n"
            f"| Dimension | Score |\n|---|---|\n{rows}\n\n## Summary\n\nThe sample paper is clear but evaluates one toy dataset.\n")


def make_manifest_project(root: Path) -> dict:
    """Project A: versions archived with a manifest (one folder per version)."""
    ws = root / "projects/sample-a/workspace"
    paper = ws / "paper"
    archive = root / "projects/sample-a/archive"
    contributions = ["A synthetic sparse-attention block for the toy benchmark.",
                     "A fixed sample evaluation protocol with three seeds.",
                     "A pruning schedule evaluated on invented data."]
    write(paper / "paper.yaml", json.dumps({"title": "Sample Project A: Sparse Attention on a Toy Benchmark",
                                             "contributions": contributions}, indent=1))
    write(paper / "data/results_main.csv", "group,method,dataset,split,metric,value,std,unit,higher_is_better\n"
          "main_table,Baseline,toy-benchmark,test,accuracy,0.812,,,true\n"
          "main_table,Sample method,toy-benchmark,test,accuracy,0.846,,,true\n"
          "main_table,Sample method (no pruning),toy-benchmark,test,accuracy,0.829,,,true\n")
    write(paper / "data/results_ablation.csv", "group,method,dataset,split,metric,value,std,unit,higher_is_better\n"
          "ablation,Dense attention,toy-benchmark,test,accuracy,0.835,,,true\nablation,Full,toy-benchmark,test,accuracy,0.846,,,true\n")
    write(ws / "LOOP_CONTROL.md", "# Loop control (synthetic sample)\nNo holds.\n")
    write(ws / "EXPERIMENT_LOG.md", "# Experiment log (synthetic sample)\n\n- Ran the toy benchmark with 3 seeds.\n- Added an ablation.\n")
    write(ws / "WRITE_LOG.md", "# Writing log (synthetic sample)\n\n- v001 first draft\n- v002 revised after review\n")
    handoffs = [{"ts": (T0 + timedelta(hours=h)).isoformat().replace("+00:00", "Z"), "identity": ident, "kind": kind,
                 "protocol_sha": sha(ident.encode()), "seal_ok": True, "summary": summary, "claims": [summary],
                 "export": "data/results_main.csv", "supersedes": None}
                for h, ident, kind, summary in [(1, "sample-main", "confirmatory", "Sample method beats the baseline on the toy benchmark."),
                                                (30, "sample-ablation", "descriptive", "Dense attention lowers sample accuracy slightly.")]]
    write(ws / "HANDOFF.jsonl", "\n".join(json.dumps(h) for h in handoffs) + "\n")
    versions, reviews = [], []
    for v, (scores, venue) in enumerate([([6, 6, 4, 4, 6, 6, 6], "weak_reject"), ([6, 6, 6, 6, 6, 6, 6], "borderline")], 1):
        tag = f"v{v:03d}_2026-01-0{4 + v}"
        when = T0 + timedelta(days=v)
        folder = archive / "versions" / tag
        body = pdf(f"Sample Project A - v{v:03d}", ["SYNTHETIC SAMPLE PAPER", f"Revision {v}. All results are invented."])
        write(folder / f"paper_{tag}.pdf", body)
        files = tex_files(v)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, text in files.items():
                data = text.encode()
                info = tarfile.TarInfo(f"draft/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        write(folder / f"source_{tag}.tar.gz", buf.getvalue())
        item = {"version": f"v{v:03d}", "tag": tag, "pdf_time_utc": when.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "pdf_sha256": sha(body), "pdf_file": f"versions/{tag}/paper_{tag}.pdf", "write_job": f"{v:032x}",
                "pages": 1, "source": "apd_write_paper", "apd_internal_review": [{"round": "round-01", "score": 5.5, "n_findings": 0}]}
        write(folder / "version.json", json.dumps(item, indent=1))
        versions.append(item)
        rdir = folder / f"apr_review_{v}"
        job = f"{v + 100:032x}"
        write(rdir / "review_package.json", json.dumps(review_package(sha(body), scores, venue), indent=1))
        write(rdir / "findings.json", json.dumps(findings(3 if v == 1 else 2), indent=1))
        write(rdir / "review_report.md", report(f"v{v:03d}", scores))
        write(rdir / "review_binding.json", json.dumps({"artifact_hashes": {n: sha(t.encode()) for n, t in files.items()}}))
        reviews.append({"job_id": job, "for_version": f"v{v:03d}", "review_mode": "llm_review",
                        "finished_utc": (when + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S UTC"),
                        "dir": f"versions/{tag}/apr_review_{v}"})
    write(archive / "manifest.json", json.dumps({"project": "sample-a", "versions": versions, "reviews": reviews}, indent=1))
    write(root / "proposals/SAMPLE_A_PROPOSAL.md", "# Sample Project A — research proposal (synthetic)\n\n"
          "## Problem\nSpeed up a toy sequence model with sparse attention.\n\n## Plan\n1. Baseline\n2. Sample method\n3. Ablation\n")
    return {
        "id": "sample-a", "name": "Sample A", "subtitle": "Synthetic sample · manifest archive",
        "paperPath": "projects/sample-a/workspace/paper", "proposal": "proposals/SAMPLE_A_PROPOSAL.md", "proposalVersion": "v1",
        "versionSource": "manifest", "archivePath": "projects/sample-a/archive",
        "contributionIndices": [0, 1, 2], "contributionHashes": [sha(c.encode()) for c in contributions],
        "innovationTitles": ["Sparse attention block", "Fixed sample protocol", "Pruning schedule"],
        "innovationSummaries": ["Replaces dense attention in the toy model.", "Three seeds, one toy dataset.",
                                "Prunes heads on invented data."],
        "workspace": "projects/sample-a/workspace",
        "latex": {"mode": "manifest-archive", "archive": "projects/sample-a/archive",
                  "bundlePattern": "versions/{tag}/source_{tag}.tar.gz"},
        "handoffs": "HANDOFF.jsonl",
        "documents": {"proposal": ["@root/proposals/SAMPLE_A_PROPOSAL.md"], "experiments": ["EXPERIMENT_LOG.md"],
                      "apd": ["WRITE_LOG.md", "LOOP_CONTROL.md"]},
        "watch": ["projects/sample-a/archive/manifest.json"],
        "warnings": ["Synthetic sample data generated by scripts/make_sample_research_root.py."],
    }


def make_jobs_project(root: Path, db: sqlite3.Connection) -> dict:
    """Project B: versions from the APD/APR job database; only some PDFs retained."""
    ws = root / "projects/sample-b/workspace"
    paper = ws / "paper"
    deliverables = root / "projects/sample-b/deliverables"
    contributions = ["A synthetic curriculum scheduler for toy tasks.", "An invented compute-budget analysis."]
    write(paper / "paper.yaml", json.dumps({"title": "Sample Project B: Curriculum Scheduling on Toy Tasks",
                                             "contributions": contributions}, indent=1))
    write(paper / "data/results_curriculum.csv", "group,method,dataset,split,metric,value,std,unit,higher_is_better\n"
          "curriculum,Random order,toy-tasks,eval,success rate,0.41,,,true\ncurriculum,Sample scheduler,toy-tasks,eval,success rate,0.58,,,true\n")
    write(ws / "LOOP_CONTROL.md", "# Loop control (synthetic sample)\n")
    write(ws / "RESULTS.md", "# Sealed results (synthetic sample)\n\nThe sample scheduler raises the toy success rate.\n")
    write(root / "proposals/SAMPLE_B_PROPOSAL.md", "# Sample Project B — proposal (synthetic)\n\nOrder toy training tasks with a simple curriculum.\n")
    jobs = []
    for i, name in enumerate(["it01", "it02", "it03"], 1):
        when = T0 + timedelta(days=i, hours=3)
        files = tex_files(10 + i)
        body = pdf(f"Sample Project B - {name}", ["SYNTHETIC SAMPLE PAPER", f"Build {name}."])
        if name == "it02":  # archived build directory with sources
            for fname, text in files.items():
                write(deliverables / name / fname, text)
            write(deliverables / name / "paper.pdf", body)
        if name == "it03":  # current build
            for fname, text in files.items():
                write(paper / "build" / fname, text)
            write(paper / "build/paper.pdf", body)
        jid = f"b{i:031x}"
        result = {"artifacts": [{"path": "build/paper.pdf", "sha256": sha(body)}], "pages": 1}
        jobs.append((jid, f"sample-b-write-{name}", "write", "completed", str(paper.resolve()), when.timestamp(),
                     (when + timedelta(minutes=20)).timestamp(), json.dumps(result), "{}"))
        if name in {"it02", "it03"}:
            rid = f"c{i:031x}"
            rwhen = when + timedelta(hours=1)
            scores = [4, 6, 4, 4, 4, 6, 6] if name == "it02" else [6, 6, 6, 6, 6, 6, 6]
            folder = paper / "evidence/mcp" / rid
            write(folder / "review_package.json", json.dumps(review_package(sha(body), scores, "weak_reject"), indent=1))
            write(folder / "findings.json", json.dumps(findings(2), indent=1))
            write(folder / "review_report.md", report(name, scores))
            write(folder / "review_binding.json", json.dumps({"artifact_hashes": {n: sha(t.encode()) for n, t in files.items()}}))
            jobs.append((rid, f"sample-b-review-{name}", "review", "completed", str(paper.resolve()), rwhen.timestamp(),
                         (rwhen + timedelta(minutes=8)).timestamp(), "{}", "{}"))
    jobs.append(("d" * 32, "sample-b-write-it04", "write", "failed", str(paper.resolve()),
                 (T0 + timedelta(days=4)).timestamp(), (T0 + timedelta(days=4, minutes=2)).timestamp(), "{}", "{}"))
    db.executemany("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?)", jobs)
    write(deliverables / "VERSIONS.md", "# Archived builds (synthetic sample)\n\n- it02: archived with sources\n")
    return {
        "id": "sample-b", "name": "Sample B", "subtitle": "Synthetic sample · job database",
        "paperPath": "projects/sample-b/workspace/paper", "proposal": "proposals/SAMPLE_B_PROPOSAL.md", "proposalVersion": "v1",
        "versionSource": "jobs", "requestPrefix": "sample-b-write-", "archivePath": "projects/sample-b/deliverables",
        "archivedBuilds": {"it02": "it02"},
        "contributionIndices": [0, 1], "contributionHashes": [sha(c.encode()) for c in contributions],
        "innovationTitles": ["Curriculum scheduler", "Compute-budget analysis"],
        "innovationSummaries": ["Orders toy tasks by difficulty.", "Analyses a made-up compute budget."],
        "workspace": "projects/sample-b/workspace",
        "latex": {"mode": "build-directories", "archive": "projects/sample-b/deliverables"},
        "documents": {"proposal": ["@root/proposals/SAMPLE_B_PROPOSAL.md"], "experiments": ["RESULTS.md"],
                      "apd": ["LOOP_CONTROL.md"]},
        "watch": ["projects/sample-b/deliverables"],
        "warnings": ["Synthetic sample data. Build it01 is recorded without a retained PDF on purpose."],
    }


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / ".local/sample"
    out = out if out.is_absolute() else (Path.cwd() / out)
    root = out / "root"
    if root.exists():
        shutil.rmtree(root)
    db_path = root / "apd-apr/state/jobs/jobs.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, request_id TEXT, kind TEXT, status TEXT, project TEXT, "
                   "created REAL, finished REAL, result TEXT, sources TEXT)")
        projects = [make_manifest_project(root), make_jobs_project(root, db)]
    write(out / "projects.json", json.dumps({"projects": projects}, indent=2))
    print(f"Synthetic research root: {root}\nProjects config: {out / 'projects.json'}")
    print(f"export AICONF_RESEARCH_ROOT={root}\nexport AICONF_PROJECTS_CONFIG={out / 'projects.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
