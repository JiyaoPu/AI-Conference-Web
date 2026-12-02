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
