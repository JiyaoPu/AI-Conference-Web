# AI Conference Web — AI Research Workspace

A web workspace for the **AI Conference** research loop:

**Research goal → Proposal → Experiments → Auto Paper Draft (APD) → Auto Paper Review (APR) → revision → final paper**

It has two halves that share one interface:

| | What it is | Data |
|---|---|---|
| **Demo projects** | A complete, interactive walkthrough of the loop (create a goal, compare and approve proposals, step through experiments, draft, review, approve follow-ups, version and export a paper). | Clearly labelled mock data stored in the browser. Never calls a model or compute. |
| **Real projects** | Read-only views of existing APD/APR research: proposal, contributions, experiment hand-offs and result tables, every paper version (hash-verified PDF and LaTeX), every APR review and its score history, full chronology. Optional **Research Commands** let an operator send instructions to **PiWeb** agents, with live status and human approval before anything runs. | Read from your APD/APR records on disk through a small Python gateway. Missing records are shown as missing, never reconstructed. |

This repository contains only the web workspace and its interface layer. APD, APR and PiWeb are separate systems; the gateway connects to them through configuration.

---

## Contents

- [Architecture](#architecture)
- [Requirements](#requirements)
- [Quick start (Demo + synthetic sample)](#quick-start)
- [Configuration (`.env`)](#configuration)
- [Connecting real research data (APD / APR)](#connecting-real-research-data)
- [PiWeb integration (Research Commands)](#piweb-integration-research-commands)
- [Security model](#security-model)
- [Development and tests](#development-and-tests)
- [Deployment](#deployment)
- [Repository layout](#repository-layout)

---

## Architecture

```text
Browser (React SPA, src/)
   │  same-origin HTTP + Server-Sent Events
   ▼
backend/server.py  ── loopback gateway, 127.0.0.1:18436 (stdlib HTTP server)
   ├─ static files from dist/ (Vite build)
   ├─ catalog.py   ── read-only snapshot of APD/APR records (versions, PDFs, APR reviews, job DB)
   ├─ research.py  ── enrichment: experiment hand-offs, result tables, LaTeX sets, review↔text SHA-256 binding
   ├─ commands.py  ── Research Commands → PiWeb HTTP API; status from PiWeb transcripts (optional)
   └─ password_gate.py ── site password + operator passcode (PBKDF2, signed session cookies)
        │                         │                               │
        ▼                         ▼                               ▼
 research root (read only)   APD/APR job DB (SQLite, ro)   PiWeb (127.0.0.1:8504) → agents → APD / APR / Gemcp
```

- **Frontend**: React 19 + TypeScript + Vite, Recharts for charts, jsPDF for Demo PDF export, Lucide icons. One stylesheet with light and dark themes.
- **Gateway**: Python 3.10+, standard library HTTP server, no framework. Depends on PyYAML, and on PyJWT only if Cloudflare Access verification is enabled.
- **No database of its own.** Demo data lives in `localStorage`. Real data is read from disk on demand (30-second cache). Research Command records are JSON files under `AICONF_STATE_DIR`.

### HTTP API (served by the gateway)

| Route | Purpose |
|---|---|
| `GET /api/live/catalog` | Projects snapshot: metadata, contributions, versions, reviews, enrichment (`real`) |
| `GET /api/live/artifacts/<key>` | One allowlisted file by opaque key; PDFs re-hashed against the snapshot (409 if changed) |
| `GET /api/live/latex/<project>/<version>` · `/file?set=&name=` | Retained LaTeX sources of a version (indexed `.tex/.bib/.sty/.cls/.bst` only) |
| `GET /api/capabilities` | Service limits and APR rubric metadata |
| `GET /api/stream?project=<id>` | SSE: command updates and `records` events when research records change |
| `GET /api/operator` · `POST /api/operator/login` | Operator status / unlock |
| `GET /api/commands?project=` · `POST /api/commands` | List / create Research Commands |
| `GET /api/commands/<id>` · `/artifact?name=` | Detail with structured transcript events / command output file |
| `POST /api/commands/<id>/decision` · `/reply` · `/cancel` | Approve or reject, answer the agent, cancel |
| `POST /__login` · `GET /__logout` | Site password session |

All other write methods return 405.

---

## Requirements

- **Node.js 20.19+** (or 22.12+) and npm
- **Python 3.10+** with `pip`
- For browser tests: Chromium for Playwright (`npx playwright install chromium`)

---

## Quick start

```bash
git clone <your-repo-url> AI-Conference-Web && cd AI-Conference-Web
npm ci
python3 -m pip install -r backend/requirements.txt

cp .env.example .env          # defaults point at the synthetic sample below
npm run build                 # → dist/
npm run sample                # synthetic research root → .local/sample (invented data)
npm run serve                 # gateway on http://127.0.0.1:18436
```

Open <http://127.0.0.1:18436>. You will see:

- **Real research projects**: two *synthetic* sample projects, "Sample A" and "Sample B". They exercise both supported archive layouts, the PDF and LaTeX viewers, the APR history and review bindings.
- **Your research projects**: the Demo project. Use **New Project** to run the full Demo loop.

For a Demo-only workspace, leave `AICONF_RESEARCH_ROOT` / `AICONF_PROJECTS_CONFIG` empty or pointing to nothing.

**Frontend hot reload:** keep `npm run serve` running and start `npm run dev`. Then open <http://127.0.0.1:5174>, which proxies `/api` to `AICONF_API_URL`.

---

## Configuration

All settings are environment variables. They are read from `.env` at the repository root if present; variables already set in the shell win. See [`.env.example`](.env.example). Relative paths are resolved from the repository root.

| Variable | Default | Meaning |
|---|---|---|
| `AICONF_PORT` | `18436` | Loopback port of the gateway (always binds `127.0.0.1`) |
| `AICONF_DIST` | `dist` | Built frontend |
| `AICONF_PUBLIC_HOST` | – | Extra accepted hostname when published via tunnel/proxy; requires a password or Cloudflare Access |
| `AICONF_PASSWORD_HASH_FILE` | – | Shared site password (hash file). Every page, asset and API then needs the password |
| `AICONF_ACCESS_TEAM`, `AICONF_ACCESS_AUD` | – | Verify Cloudflare Access JWTs on API requests |
| `AICONF_STATE_DIR` | `.local/state` | Research Command records and outputs |
| `AICONF_RESEARCH_ROOT` | `.local/research-root` | Root of your APD/APR records (downloads are confined to it) |
| `AICONF_PROJECTS_CONFIG` | `config/projects.json` | Real-project registry ([schema](config/projects.example.json)) |
| `AICONF_JOBS_DB` | `apd-apr/state/jobs/jobs.sqlite3` | APD/APR job database, relative to the research root |
| `AICONF_APR_RUBRIC` | installed `autopaperreview` | APR `rubrics.py` used for `/api/capabilities` |
| `AICONF_OPERATOR_HASH_FILE` | – | Enables Research Commands (operator passcode hash) |
| `AICONF_PIWEB_URL` | `http://127.0.0.1:8504` | PiWeb HTTP API |
| `AICONF_PIWEB_SESSIONS` | `~/.pi/agent/sessions` | Where PiWeb writes session transcripts |
| `AICONF_API_URL` | `http://127.0.0.1:18436` | `/api` proxy target for `npm run dev` |

Command-line flags of `backend/server.py` (`--port`, `--root`, `--password-hash-file`, …) override the environment: `python3 backend/server.py --help`.

**Passwords** are never stored in plain text. Create hash files with:

```bash
python3 scripts/make_password_hash.py .local/secrets/site-password.json   # prompts, writes PBKDF2 hash (mode 600)
python3 scripts/make_password_hash.py .local/secrets/operator.json
```

---

## Connecting real research data

The gateway reads existing APD/APR records and changes nothing on disk. To register a project, add it to your projects config (start from [`config/projects.example.json`](config/projects.example.json)). The generated sample (`npm run sample`, then see `.local/sample/projects.json`) is a complete working example.

**Two version layouts are supported:**

1. **`"versionSource": "manifest"`**: an archive directory with `manifest.json`:
   - `versions[]` entries have `version`, `tag`, `pdf_file`, `pdf_sha256`, `pdf_time_utc`, `write_job` and `pages`.
   - `reviews[]` entries have `job_id`, `for_version`, `finished_utc` and `dir`.
   - Each review folder holds `review_package.json`, `findings.json`, `review_report.md` and optionally `review_binding.json`.
   - LaTeX: `"latex": {"mode": "manifest-archive", "bundlePattern": "versions/{tag}/source_{tag}.tar.gz"}`.
2. **`"versionSource": "jobs"`**: versions are the completed `write` jobs in the APD/APR job DB whose `request_id` starts with `requestPrefix`.
   - APR reviews are the completed `review` jobs; their packages are read from `<paper>/evidence/mcp/<job id>/`.
   - A PDF is offered only if a copy with the recorded SHA-256 exists, either in `archivedBuilds` folders or as the current `build/paper.pdf`.
   - LaTeX: `"latex": {"mode": "build-directories", "archive": …}`.

**Optional enrichment per project:**
- `workspace`: the project folder.
- `handoffs`: experiment hand-off JSONL.
- `documents`: glob lists for proposal, experiment and APD documents; prefix a pattern with `@root/` to resolve it from the research root.
- `watch`: extra paths whose changes trigger live UI refresh.
- `warnings`: caveats shown on the project.
- `bindingOverrides`: notes for specific APR review jobs.

**Contributions** are shown only if the SHA-256 of `paper.yaml → contributions[i]` matches `contributionHashes`. When the paper changes, they are withheld instead of shown stale.

**Truthfulness rules built into the views:**
- The seven-dimension mean is labelled as derived, because APR records no overall score.
- A review's text binding is reported as *verified*, *mismatch* or *unverifiable* from SHA-256 comparison.
- Status markers (`WRITE_HOLD`) and job states are shown as recorded. They are not treated as live process checks.

---

## PiWeb integration (Research Commands)

Enable it by setting `AICONF_OPERATOR_HASH_FILE`. Real projects then show a **Research Command** panel. Viewing needs the site password; sending, approving, answering and cancelling also need the operator passcode.

The gateway never calls a model itself. It uses PiWeb's HTTP API:

| PiWeb endpoint | Use |
|---|---|
| `POST /api/agent/new` `{cwd, type:"prompt", message, toolNames}` | Start a session (plan or execution) |
| `POST /api/agent/<session>` `{type:"prompt" \| "abort"}` | Reply to the agent / cancel |
| `GET /api/agent/running` | Running and awaiting-input sessions |
| Session JSONL in `AICONF_PIWEB_SESSIONS` | Tool calls, results, errors, final answer, model, token cost |

**Execution flow:**

1. **Plan, with no tools.** The session starts with `toolNames: []`, so PiWeb registers no tools: no shell, files, MCP, APD/APR or sub-agents. The gateway injects read-only excerpts of the project's real records, and the agent's answer is saved as a command output.
2. **Confirmation.** If the instruction needs any action (experiments, APD writing, APR review, file edits, cost), the agent must end with an `aiconf-confirm` block: actions, tools, estimated cost, risk and what would change. The UI shows it as *Needs your confirmation*.
3. **Approved execution.** Only after an operator approves does a second session start with PiWeb's normal tools and the approved plan. APD and APR then run through PiWeb's MCP tools (for example `apd_write_paper`, `apr_review_paper`) and experiments through Gemcp, which has its own confirmation. Anything outside the plan must go through PiWeb's `ask_user`, which the UI shows with answer buttons.
4. **Guards.** Execution is refused while the project has a `WRITE_HOLD` marker or APD/APR jobs recorded as running. Limits: 2 active commands per project, 3 overall, 20 per hour. Command sessions run in `AICONF_STATE_DIR/piweb-cwd/<project>`, so PiWeb's per-folder state never lands inside research folders.

Progress (current tool and agent role, recent operations, outputs, job ids, cost) streams to the browser over SSE, with a polling fallback. When new APD builds or APR reviews appear on disk, the open page re-reads the catalog and announces them. **Limitation:** PiWeb cannot remove extension tools from a session that has any tools. That is why planning uses an empty tool list, and why the "approved actions only" rule during execution is a prompt contract plus human approval, not a sandbox.

---

## Security model

- The gateway binds **127.0.0.1 only**. Publish it through a tunnel or reverse proxy that terminates TLS, and set `AICONF_PUBLIC_HOST`. Startup with a public host is refused unless a site password or Cloudflare Access is configured.
- **Host-header allowlist:** loopback names plus the configured public host.
- **Read-only research access:**
  - Artifacts are served by opaque key from an allowlist built during the catalog scan, with re-resolved paths confined to the research root.
  - PDFs are re-hashed on every download.
  - `paper.yaml` is reduced to `title` and `contributions`, and no arbitrary path endpoint exists.
- **Passwords:**
  - Salted PBKDF2-SHA256 hashes only.
  - HMAC-signed session cookies (`HttpOnly`, `SameSite=Strict`, `Secure` on the public host), invalidated on restart.
  - Rate limits: 5 failures per IP and 40 overall per 10 minutes.
- **Command POSTs:** same-origin JSON plus an `X-AIConf-Request: 1` header (CSRF), and operator authorization.
- **Headers:** strict CSP, `nosniff`, `no-referrer`, `frame-ancestors 'self'`.
- **Never commit:** `.env`, password hash files, `config/projects.json`, `.local/`, research records or command outputs. All of these are git-ignored.

---

## Development and tests

```bash
npm run typecheck            # TypeScript
npm run build                # production build
npm run test:backend         # 24 Python tests: gateway, catalog, LaTeX safety, auth, CSRF, SSE, PiWeb adapter (stand-in PiWeb)
npx playwright install chromium
npm run test:e2e             # builds, generates the synthetic sample, starts a gateway on :18447, runs the browser suite
AICONF_TEST_URL=https://your-host AICONF_PASSWORD=… npm run test:remote   # same suite against a deployment
```

The browser suite covers the full Demo loop, failure and retry, pause/resume/cancel, persistence, manual paper revisions, theme and mobile layout. It also checks the real-project views against the gateway (counts, real PDF bytes, LaTeX files, GET-only requests), the Live library, and the Research Command UI. The command UI is tested with stubbed gateway responses, so no model is ever called in tests.

**Frontend source map:**

| File | Contents |
|---|---|
| `src/App.tsx` | Shell, navigation, project list, Demo state machine, settings/profile |
| `src/Workspaces.tsx` | Demo stages (overview, proposal, experiments, paper, review, history) |
| `src/RealProject.tsx` | Real-project stages (read-only) |
| `src/ResearchCommand.tsx`, `src/commands.ts` | Command panel, cards, activity panel; API client and SSE hook |
| `src/LiveWorkspace.tsx` | Live research library |
| `src/demo.ts`, `src/types.ts`, `src/api.ts` | Mock fixtures, types, persistence |
| `src/ui.tsx`, `src/styles.css` | Shared components, charts, design system (light/dark) |

---

## Deployment

See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for:
- a systemd user service ([`deploy/aiconf-workspace.service.example`](deploy/aiconf-workspace.service.example));
- publishing through a tunnel with a password or Cloudflare Access;
- updating without changing the port.

For integration details and data contracts, see [`docs/INTEGRATION.md`](docs/INTEGRATION.md).

---

## Repository layout

```text
src/                  React application
index.html            Vite entry
backend/              Python gateway (server, catalog, research, commands, password gate, settings)
config/               projects.example.json (registry schema)
scripts/              make_sample_research_root.py, make_password_hash.py
tests/backend/        Python unit/integration tests
tests/e2e/            Playwright browser tests
deploy/               systemd unit example
docs/                 INTEGRATION.md, DEPLOYMENT.md
.env.example          configuration template
```

No license file is included yet. Choose one before publishing the repository.
