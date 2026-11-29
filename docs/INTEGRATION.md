# Integration guide: APD, APR and PiWeb

The workspace consumes artifacts produced by the AI Conference research system. It does not contain or call that system's internals. This guide describes the exact contracts the gateway relies on, so a deployment can be connected (or a new data source adapted) without changing the frontend.

## 1. Research root and projects config

- `AICONF_RESEARCH_ROOT`: one directory that contains every file the workspace may serve. Every artifact path is resolved and must stay inside it; symlinks that escape it are ignored.
- `AICONF_PROJECTS_CONFIG`: a JSON list (or `{"projects": [...]}`) of projects. Each entry is read by two layers:

| Layer | Keys |
|---|---|
| `backend/catalog.py` (versions, reviews, contributions, status) | `id`, `name`, `subtitle`, `paperPath` or `runId`, `proposal`, `proposalVersion`, `versionSource`, `archivePath`, `requestPrefix`, `archivedBuilds`, `versionIndex`, `bindingOverrides`, `contributionIndices`, `contributionHashes`, `innovationTitles`, `innovationSummaries`, `warnings` |
| `backend/research.py` (experiments, LaTeX, review binding) | `workspace`, `latex`, `handoffs`, `documents`, `watch` |
| `backend/commands.py` (Research Commands) | `workspace` (the project path given to agents) |

If `paperPath` is omitted it defaults to `apd-apr/runs/<runId>/workspace/paper`.

## 2. APD records

| Record | Location | Used for |
|---|---|---|
| `paper.yaml` | `<paperPath>/paper.yaml` | Title; `contributions[i]` (verified by SHA-256 against `contributionHashes`) |
| Result tables | `<paperPath>/data/*.csv` | Experiments page (table + value chart); columns `group, method, dataset, metric, value, …` recommended |
| Current build | `<paperPath>/build/paper.pdf` and `*.tex` | Latest PDF if its hash equals the job's artifact hash; LaTeX files not modified after that PDF |
| Write jobs | job DB `jobs` table, `kind='write'` | Versions (jobs layout); `result.artifacts[path='build/paper.pdf'].sha256`, `result.pages` |
| Version archive | `<archivePath>/manifest.json` (manifest layout) | Versions, PDFs (hash-checked), APD internal review rounds, APR review folders |
| Feedback inputs | `<paperPath>/evidence/feedback/**/findings.json` referenced in job `sources` | "Revision inputs" shown per version |
| Status marker | `<paperPath>/../WRITE_HOLD`, `LOOP_CONTROL.md` | "Paused" / "Recorded activity"; execution guard for commands |

Job DB schema read (read-only, `mode=ro`): `jobs(id, request_id, kind, status, project, created, finished, result JSON, sources JSON)`. `project` must equal the absolute paper path.

## 3. APR records

| File | Fields used |
|---|---|
| `review_package.json` | `metadata.review_mode == "llm_review"`; `dimension_scores[{dimension, score}]` (exactly the seven SAR dimensions); `issues`; `venue_conclusions[{id, outcome}]`; `manuscript.sha256` (duplicate detection) |
| `findings.json` | `findings[{id, severity, disposition, location, title, required_action}]` |
| `review_report.md` | Full report, rendered as Markdown |
| `review_binding.json` | `artifact_hashes{file: sha256}`, compared with the retained LaTeX of the reviewed build: verified, mismatch or unverifiable |

The seven SAR dimensions are `originality`, `importance_of_research_question`, `claims_supported`, `experimental_soundness`, `writing_clarity`, `community_value` and `prior_work_contextualization`. Scores use the 2/4/6/8/10 anchor bands. `/api/capabilities` loads names, bands and coefficient sets from APR's `rubrics.py` (`AICONF_APR_RUBRIC` or the installed `autopaperreview` package); without it, the rubric is reported as unavailable.

## 4. Experiment records

- `handoffs`: JSONL with `ts`, `identity`, `kind`, `protocol_sha`, `seal_ok`, `summary`, `claims[]`, `export`, `supersedes`.
- `documents.experiments`: logs, protocols and sealed results (Markdown is rendered; other text is shown raw).

## 5. PiWeb

PiWeb (Pi Web) runs the agents. The gateway needs:

- **HTTP API** at `AICONF_PIWEB_URL`. It uses `POST /api/agent/new`, `POST /api/agent/<id>` and `GET /api/agent/running`. If PiWeb has its own web password, run it on loopback without one, or put the gateway on the same host behind your access control.
- **Transcripts** under `AICONF_PIWEB_SESSIONS/<folder>/<timestamp>_<sessionId>.jsonl`. The gateway parses `session`, `model_change` and `message` entries (`user`, `assistant`, `toolResult`). It never shows model reasoning.
- **Agents' tools.** For approved execution, PiWeb must have the APD/APR MCP tools and any experiment tools configured. The gateway only tells agents what to do and which project path to use.

Status mapping:

| Condition | Command status |
|---|---|
| Session in `runningSessionIds` | planning / executing |
| In `awaitingInputSessionIds`, or last call is `ask_user` | awaiting input |
| Last assistant message stopped with `error` / `aborted` / `length` | failed |
| Last assistant message `stop` with an `aiconf-confirm` block in a plan | awaiting confirmation |
| Otherwise | completed |

## 6. Live updates

`/api/stream?project=<id>` checks command state every 1.5 s and the project's research fingerprint every 4 s. The fingerprint covers modification times of the hand-offs, `WRITE_HOLD`, `paper/data`, the build PDF, the evidence folders, `paper.yaml`, the `watch` paths, plus the project's job DB rows. A change invalidates the catalog cache and sends a `records` event; the page then re-reads `/api/live/catalog`.

## 7. Adapting a new data source

To add a different archive layout, add a version-source branch in `catalog.py` (returning `versions`, `reviews`, `version_source` in the same shape) and, if needed, a LaTeX mode in `research.py` (a list of `SourceSet`s per version). The frontend consumes only the JSON shapes documented by `src/RealProject.tsx` (`RealProjectData`).
