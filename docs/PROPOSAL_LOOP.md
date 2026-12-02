# Proposal Loop Service (`backend.proposal_loop`)

`AI-Conference-Web` bundles the Proposal Loop HTTP service and its AutoPaperReview (APR) command shim under `backend/proposal_loop/` so a single deployment checkout powers both the web gateway (`backend/server.py`) and the interactive Proposal Loop (upload MD/PDF → APR merit elevation → RQ fidelity guard → citation canonicalization → finalization).

## Prerequisites (Same Host as PiWeb)

1. **Python 3.11+** environment with `pymupdf` (`fitz`) and `pyyaml` (reusing the APD/APR venv works out of the box).
2. **`AI-Research-Loop`** (`research_loop`) and **`AutoPaperReview >= 0.1.11`** (`autopaperreview.proposal`), either installed in the Python environment or checked out under `AICONF_RESEARCH_ROOT` (or pointed to via `AICONF_AI_RESEARCH_LOOP_DIR` and `AICONF_APR_SRC_DIR`).
3. **LLM API credentials** in `.env` (or exported in the shell):
   - `CALMABACUS_CHAT_API_KEY` (or `AUTOPAPERDRAFT_LLM_API_KEY`)
   - `AUTOPAPERDRAFT_LLM_BASE_URL` (default `https://api.calmabacus.com:8443/v1`)
   - `APR_PROPOSAL_MODEL` (default `claude-opus-5-5`)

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
   # Optional if AI-Research-Loop / AutoPaperReview are not already pip-installed or under AICONF_RESEARCH_ROOT:
   # AICONF_AI_RESEARCH_LOOP_DIR=/path/to/AI-Research-Loop
   # AICONF_APR_SRC_DIR=/path/to/AutoPaperReview/src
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

> [!NOTE]
> The gateway requires `AICONF_OPERATOR_HASH_FILE` to unlock Proposal Loop write actions and Research Commands, and `AICONF_PIWEB_URL` must point to the same-host loopback PiWeb port (with `AICONF_PIWEB_SESSIONS` pointing to PiWeb's local session JSONL directory).
