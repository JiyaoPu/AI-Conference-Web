# Proposal Loop Service (`backend.proposal_loop`)

`AI-Conference-Web` bundles the complete Proposal Loop HTTP service, its AutoPaperReview (APR) command shim, **and** its self-contained `research_loop` + `proposal_*` engine under `backend/proposal_loop/` (`backend/proposal_loop/vendor/research_loop/`). A single `AI-Conference-Web` checkout powers both the web gateway (`backend/server.py`) and the interactive Proposal Loop (upload MD/PDF → APR merit elevation → RQ Contract hard guard & monotonic rollback → citation canonicalization & clickable hyperlinks → finalization), with **no external `AI-Research-Loop` or `proposal` repository checkout required**.

## Prerequisites (Same Host as PiWeb)

1. **Python 3.11+** environment (starts with Python stdlib alone; install `pymupdf` (`fitz`) to upload/render `.pdf` proposals, and `pyyaml` if using workspace YAML configs).
2. **`AutoPaperReview >= 0.1.11`** (`autopaperreview.proposal`), either installed in the Python environment or pointed to via `AICONF_APR_SRC_DIR` / `AICONF_APR_RUBRIC`.
3. **LLM API credentials** in `.env` (or exported in the shell):
   - `CALMABACUS_CHAT_API_KEY` (or `AUTOPAPERDRAFT_LLM_API_KEY`)
   - `AUTOPAPERDRAFT_LLM_BASE_URL` (default `https://api.calmabacus.com:8443/v1`)
   - `APR_PROPOSAL_MODEL` (default `claude-opus-5-5`)

> [!NOTE]
> `research_loop` (SQLite draft store, `Service`, `ProposalJudge`, `proposal_apr_elevation`, `proposal_citations`, `proposal_workflow`, `proposal_finalizer`, `proposal_handoff`, `proposal_preflight`, `structured`) is bundled in `backend/proposal_loop/vendor/research_loop/`. Setting `AICONF_AI_RESEARCH_LOOP_DIR` is strictly optional and only needed if you explicitly want to override the bundled engine with a custom checkout.

## Cloud / Production Startup

1. Pull latest `main` and rebuild the frontend bundle:
   ```bash
   git pull origin main
   npm run build
   ```
2. Add the Proposal Loop entries to `.env` (alongside your existing gateway, operator passcode, and loopback PiWeb config):
   ```env
   AICONF_PROPOSAL_SERVICE_URL=http://127.0.0.1:30158
   AICONF_PROPOSAL_HOST=127.0.0.1
   AICONF_PROPOSAL_PORT=30158
   # Optional if AutoPaperReview is not already pip-installed in the Python venv:
   # AICONF_APR_SRC_DIR=/path/to/AutoPaperReview/src
   # Optional override only if you want to replace the bundled vendor/research_loop:
   # AICONF_AI_RESEARCH_LOOP_DIR=/path/to/AI-Research-Loop
   CALMABACUS_CHAT_API_KEY=<your-api-key>
   AUTOPAPERDRAFT_LLM_BASE_URL=https://api.calmabacus.com:8443/v1
   ```
3. Run both loopback services on the same host (under `systemd`, `supervisor`, or `tmux`):
   ```bash
   # Process 1: Proposal Loop service
   python3 -m backend.proposal_loop --host 127.0.0.1 --port 30158

   # Process 2: AI Conference Web gateway
   python3 backend/server.py
   ```
4. Smoke-test before switching public traffic (using an empty/test project workspace):
   ```bash
   curl -fsS http://127.0.0.1:30158/health
   curl -fsS "http://127.0.0.1:30158/api/proposals?cwd=/tmp/aiconf-smoke"
   ```

> [!NOTE]
> The gateway requires `AICONF_OPERATOR_HASH_FILE` to unlock Proposal Loop write actions and Research Commands, and `AICONF_PIWEB_URL` must point to the same-host loopback PiWeb port (with `AICONF_PIWEB_SESSIONS` pointing to PiWeb's local session JSONL directory).

## Upstream & Downstream Handoff Contract

1. **Proposal Loop → Downstream (`finalize`)**:
   - Emits `proposal-requirements.json` (`schema_version: 2`, `kind: "planned_protocol"`), `proposal_finalization.json` (`review_version`, `confirmed_at`, `requirements_sha256`, portable relative `artifacts`), `execution-protocol.json`, `rq-contract.json`, `workspace-capabilities.json`, `proposal-literature.json` (`proposal_sha256`-bound), and appends an idempotent entry to `<workspace>/HANDOFF.jsonl`.
   - **Honest Protocol Gate**: `proposal-requirements.json` is marked `status: "confirmed"` and `autonomous_execution_authorized: true` (with `HANDOFF.jsonl` `kind: "proposal_finalized"`, `seal_ok: true`) **only** when every claim has genuine, distinct, grounded protocol fields passing `proposal_handoff.validate_packet(..., confirmed=True)`. Proposals missing real test/pass/fail/scope/uncertainty criteria can still be frozen for archiving (`status: "candidate"`, `handoff_status: "frozen_incomplete"`, `autonomous_execution_authorized: false`, `seal_ok: false`) without being marked executable.
   - **Live Verification, Immutable Bundle & Unified Gate**: `backend/handoff_contract.py` live-verifies disk files, `proposal.md` / `proposal-requirements.json` hashes, strict `validate_packet(..., confirmed=True)`, and a full-bundle `bundle_sha256` over all protocol artifacts (`proposal_finalization.json`, `proposal.md`, `proposal-requirements.json`, `execution-protocol.json`, `rq-contract.json`, `workspace-capabilities.json`, `proposal-literature.json`). Both Proposal first-round (`experiments` in `ProposalLoop.tsx`) and APR next-round (`review` in `RealReview`) enforce this **same** gate (`HANDOFF READY` + dispatch enabled only when `ready: true`). Creating a command freezes a read-only (`0o444`) `handoff-bundle/` + `manifest.json` snapshot that **Plan**, **Approve**, and **Execute** all share; operator approval (`POST /api/commands/<id>/decision`) re-verifies both the immutable snapshot and the live workspace and rejects execution with HTTP `409` on any file deletion, edit, or version swap.
   - The **Downstream Handoff** card in `ProposalLoop.tsx` dispatches a standardized `experiments` Research Command to PiWeb (Plan → operator approval → execute); `backend/commands.py` injects all finalized handoff artifacts plus unclipped `proposal.md` (up to 20,000 chars) into PiWeb's toolless Plan phase.
2. **Experiments → APD / APR**:
   - Export clean APD long-format CSVs (`group,method,dataset,metric,value,std,n,unit,higher_is_better,uncertainty,protocol`) into `paper/data/` aligned 1:1 with `paper/paper.yaml` `presentation.chart_requests`, append a sealed experiment hand-off entry to `HANDOFF.jsonl` bound to `protocol_sha`, and omit custom non-ledger `execution-record.json` from `writing.material_files` so APD's `executed_method_audit` does not block `apr_review_paper`.
3. **APR Review → Next Closed-Loop Iteration**:
   - The **Auto Paper Review** tab (`RealReview` in `src/RealProject.tsx`) provides a one-click **Handoff findings to next loop** button dispatching a `review` Research Command to PiWeb; `backend/commands.py` injects the finalized `proposal_finalization.json`, `proposal-requirements.json`, and `rq-contract.json` alongside the latest APR review report and structured `findings.json`.
