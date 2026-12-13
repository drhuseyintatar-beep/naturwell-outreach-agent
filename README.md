# Naturwell Outreach Agent

An isolated, outbound-only B2B outreach backend for Naturwell Healthcare. It does not integrate HealthFlow, read an inbox, process replies, send follow-ups, contact patients, or make referral or clinical decisions.

## Safety Defaults

- `TEST_MODE=true`: every prospect send is blocked, including an approved draft.
- `REQUIRE_HUMAN_APPROVAL=true`: a draft cannot be sent until a named human approves it.
- SQLite records leads, campaigns, drafts, suppressions, discovery candidates, discovery runs, send attempts, approvals, and an audit trail.
- Website/contact duplicate protection and suppression checks happen before qualification, promotion, and sending.
- Discovery candidates are **never automatically promoted** to leads. Explicit operator promotion is required.
- SMTP secrets are read only from `.env`; they are never logged, stored in summaries, or committed.
- Web scraper operations enforce pre-connection SSRF validation (re-checked on every redirect hop), `robots.txt` policy, payload size limits (1 MB), and connection timeouts. Connections are pinned: the HTTP client connects only to an address that was resolved and validated at connect time, so DNS rebinding cannot redirect a fetch to a private address.
- Draft validation is fail-closed: new drafts start `pending`, any content edit resets them to `pending` and re-runs the hallucination guard, and live execution requires `passed`.
- Audit identities (`approved_by`, `rejected_by`, editors) always come from the authenticated caller; an `actor` field in a request body is ignored.
- Live sends are capped at `MAX_LIVE_SENDS_PER_DAY` (default 30) per rolling 24 hours across all campaigns; further sends are blocked with `DAILY_SEND_CAP_REACHED`. Simulations are not counted.
- Live sends are claimed atomically per recipient (`sending` state under SQLite's write lock), so concurrent requests cannot send twice.
- Every live mail carries an opt-out footer in its language and a `List-Unsubscribe` header (`mailto:` always; an HTTPS one-click link with `List-Unsubscribe-Post` when `PUBLIC_BASE_URL` and `UNSUBSCRIBE_SECRET` are set). `GET /unsubscribe` shows a confirmation; `POST /unsubscribe` adds the address to the suppression list. Opt-out replies by mail still need to be entered as suppressions by an operator.
- Hard bounces: with `BOUNCE_EMAIL` set, live mails use that dedicated mailbox as envelope sender (Return-Path), and `python -m naturwell.bounces` (systemd timer, every 15 minutes) or `POST /ops/bounces/process` reads only its unread delivery-status reports over IMAPS and suppresses permanently failed (5.x.x) recipients this system had mailed. The main inbox is never read. `POST /smtp/verify` checks that the SMTP server accepts the bounce address as envelope sender; if it refuses, live sends fail with `BOUNCE_SENDER_REJECTED` instead of falling back.

## Architecture

```text
naturwell/
  config.py       Settings, safety flags, discovery scraper settings, .env loader
  models.py       Domain dataclasses (LeadInput, Draft, DiscoveryCandidate, DiscoveryRun, Evidence)
  scraper.py      SafeHttpFetcher (SSRF-protected), RobotsGuard, ImpressumParser, EvidenceScraper
  discovery.py    DiscoveryAdapter, MockPublicDirectoryAdapter, LiveWebDiscoveryAdapter, QualificationEngine
  repository.py   Repository: SQLite connection, schema migrations, audit (WAL mode, parameterized queries)
  persistence/    Repository mixins by domain: leads, discovery, discovery_runs, outreach, execution, operations, send_log
  services.py     Language detection, deterministic scoring, drafting, approval-safe SMTP
  schemas.py      Pydantic API request and response models
  api.py          FastAPI app: shared state, middleware, error handlers; includes the routers
  routes/         API routes by area: health, ops, pilots, orchestration, leads, discovery, compliance, outreach, execution
  static/         Control Center UI (index.html, app.js, styles.css)
tests/            Python unit and API tests (tests/integration needs real provider keys)
src/control-center/  Typed TypeScript API client, checked by test/*.test.ts
deploy/           VPS installer, systemd, nginx, backup and firewall configs
main.py                         ASGI entrypoint
```

## Candidate Lifecycle & Operator Workflow (Phase 3A)

The candidate control plane allows operators to inspect, filter, evaluate, reject, and promote prospects into official leads:

```
[DISCOVERY RUN]
       │
       ▼
 [CANDIDATE] (status: "pending")
       │
       ├── Filter & Review (evidence, website, contact, language)
       │
       ├── [POST /discovery/candidates/{id}/reject] ──► status: "rejected"
       │
       ├── [POST /discovery/candidates/{id}/qualify] ─► status: "qualified" | "rejected"
       │                                                      │
       │                                                      ▼
       └── [POST /discovery/candidates/{id}/promote] ──► [OFFICIAL LEAD] (status: "promoted")
                                                              │
                                                              ▼
                                                        [DRAFT CREATION]
                                                              │
                                                              ▼
                                                        [HUMAN APPROVAL]
```

### Candidate Filtering & Whitelist Sorting

`GET /discovery/candidates` supports controlled multi-field filtering:
- `status`: `pending`, `qualified`, `rejected`, `promoted`
- `market`: e.g. `DE`
- `discovery_source`: e.g. `directory`, `live_web:medical`
- `minimum_score` / `maximum_score`: range filtering ($0 \le \text{score} \le 100$)
- `website`: partial/exact search against URL or website domain key
- `email`: partial/exact contact email lookup
- `run_id`: candidates generated by a specific discovery execution
- `limit` (max 100) & `offset`
- `sort_by`: strict whitelist (`created_at`, `updated_at`, `score`, `status`, `company_name`, `discovered_at`)
- `sort_direction`: `asc` or `desc`

### API Endpoints Summary

#### Discovery Runs
- `POST /discovery/run`: Initiate discovery (`mock` or `live`). Returns execution ID and summary metrics.
- `GET /discovery/runs`: List historical runs with status filtering and pagination.
- `GET /discovery/runs/{run_id}`: Retrieve detailed run metadata and operational counters.
- `GET /discovery/runs/{run_id}/summary`: Retrieve dashboard-optimized metrics, rejection breakdown, and candidate status distribution (`pending`, `qualified`, `rejected`, `promoted`).
- `GET /discovery/runs/{run_id}/candidates`: Retrieve paginated candidate list belonging to a specific run.

#### Candidate Control Plane
- `GET /discovery/candidates`: Filter, search, and sort prospect candidates.
- `GET /discovery/candidates/{candidate_id}`: Retrieve rich candidate details with evidence excerpts, source URLs, and qualification status.
- `POST /discovery/candidates/{candidate_id}/qualify`: Deterministically evaluate a candidate using `QualificationEngine`.
- `POST /discovery/candidates/{candidate_id}/reject`: Manually reject a candidate with standardized operator reason (`NOT_RELEVANT`, `WRONG_MARKET`, `DUPLICATE`, `LOW_VALUE`, etc.).
- `POST /discovery/candidates/{candidate_id}/promote`: Promote a `qualified` candidate to an official `Lead` (idempotent, enforces duplicate and suppression checks).
- `POST /discovery/candidates/promote-all`: Bounded batch promotion ($\le 100$ per batch) for qualified candidates only.

#### Discovery Jobs, Scheduler & Hardened Worker (Phase 3.3 & 3.4)
- `POST /discovery/jobs`: Create a scheduled or manual discovery job with retry configuration.
- `GET /discovery/jobs`: List configured discovery jobs with state filtering (`active`, `paused`, `disabled`) and bounded pagination.
- `GET /discovery/jobs/{job_id}`: Retrieve job configuration, lease status (`locked_by`, `lease_until`), and retry metrics.
- `PATCH /discovery/jobs/{job_id}`: Update discovery job search parameters and schedule.
- `POST /discovery/jobs/{job_id}/pause`: Pause an active job (idempotent).
- `POST /discovery/jobs/{job_id}/resume`: Resume a paused job and recompute `next_run_at`.
- `POST /discovery/jobs/{job_id}/disable`: Disable a job (terminal state).
- `POST /discovery/jobs/{job_id}/run`: Manually execute an active job immediately with atomic claim and duplicate running protection.
- `POST /discovery/jobs/{job_id}/claim`: Explicit atomic job claim and lease allocation (`locked_by`, `lease_until`) for distributed workers.
- `POST /discovery/jobs/recover`: Scan and recover stale job leases and orphan runs after worker timeouts/crashes.
- `GET /discovery/jobs/{job_id}/executions`: Retrieve paginated execution history (`DiscoveryRun` records) for a specific job.

#### Real Search Provider & Live Discovery Pilot (Phase 3.5)
- `WebSearchProvider` interface providing standardized `SearchResult` objects (`url`, `title`, `snippet`, `source`, `query`, `market`).
- `MockWebSearchProvider`: Deterministic, offline search provider used for hermetic testing and development.
- `LiveWebSearchProvider`: REST search API provider (Serper / Brave / custom) with fail-closed safety, HTTP 429/5xx transient error classification, and credential sanitization.
- `DiscoveryQueryStrategy`: Curated German healthcare and patient coordination query sets (`DE`).
- **Core Invariant**: Search snippets are **never** stored as evidence. All evidence must originate from fetched, SSRF-validated, robots-checked HTML.
- Multi-source crawling with bounded depth (`DISCOVERY_MAX_PAGES_PER_SITE=3`) and domain rate limiting (`DISCOVERY_RATE_LIMIT_DELAY=1.5s`).
- Domain-level search deduplication preventing duplicate scrapes on identical domains.
- `dry_run` execution mode for zero-write discovery evaluation.

#### Discovery Operator Control Center (Phase 4.1)
- **Routes**:
  - `GET /` and `GET /control-center`: Full-featured single-page operator dashboard.
  - `GET /static/*`: Static design system assets (CSS tokens, JS controllers, semantic templates).
- **Core Views**:
  - **Overview**: System metrics, recent discovery executions, and candidate pipeline distribution.
  - **Discovery Runs**: Historical execution log with status filters, rejection tag clouds, error summaries, and operational counters.
  - **Candidate Workspace**: Server-filtered table (status, market, score range, source, has email/evidence, search), sorting, server pagination, and rich detail drawer.
  - **Audit Log**: Chronological trail of operator decisions and system lifecycle events.

#### Outreach Campaign Management & Draft Review Studio (Phase 4.2)
- **Controlled Outreach Pipeline**: `DiscoveryCandidate` → `Qualified Candidate` → `Lead` → `OutreachCampaign` → `CampaignRecipient` → `EmailDraft` → `Human Approval` → `Test-Mode Simulation`.
- **Campaign Management**:
  - `POST /outreach/campaigns`: Create campaigns linked to official promoted leads only.
  - `GET /outreach/campaigns/{id}/summary`: Metric distribution across campaign recipients (`queued`, `drafted`, `review`, `approved`, `simulated`, `rejected`, `failed`).
- **3-Column Draft Review Studio**:
  - **Column 1 (Recipients)**: Recipient selection and status chips.
  - **Column 2 (Draft Editor)**: Subject variant selector (3 options), live body editor, change summary, human approval button, and test-mode simulation trigger.
  - **Column 3 (Evidence & Intelligence)**: Verified evidence excerpts, origin search query context, and qualification score rationale.
- **Draft Versioning**: Immutable `EmailDraftVersion` records tracking sequence (`v1`, `v2`, ...), change summaries, timestamps, and actors.

#### AI Outreach Intelligence Engine & Hallucination Guard (Phase 4.3)
- **Evidence Purity & Separation of Concerns**:
  - `VERIFIED_FACTS`: Excerpts extracted strictly from fetched HTML.
  - `SEARCH_CONTEXT`: Origin search queries/strategy (informational context only).
  - `QUALIFICATION_RATIONALE`: Scoring bullet points.
  - `GENERATED_INFERENCE`: AI's synthesized relevance statement (never stored as verified fact).
- **Deterministic Hallucination Guard (`validate_generated_draft`)**:
  - Automatically verifies all draft claims against verified HTML evidence before approval.
  - Detects unverified persons in salutations (`UNSUPPORTED_PERSON`).
  - Detects unverified percentage/numerical metrics (`UNSUPPORTED_METRIC`), while allowing standard 20-minute meeting offers.
  - Detects unverified certifications/awards (`UNSUPPORTED_CREDENTIAL`).
  - Detects unverified exclusive partnerships (`UNSUPPORTED_PARTNERSHIP`).
  - **Approval Gate**: Drafts with failing validation cannot be approved by human operators until corrected.
- **Prompt Versioning & Provider Abstraction**:
  - Versioned prompt template (`OUTREACH_PROMPT_VERSION = "v1"`).
  - `MockAIOutreachProvider`: Offline deterministic generation with multilingual support (DE, EN, TR).
  - Rate limiting: Max AI generations per draft (`MAX_AI_GENERATIONS_PER_DRAFT=5`) and per campaign (`MAX_AI_GENERATIONS_PER_CAMPAIGN=50`).
- **AI Endpoints**:
  - `POST /outreach/drafts/{id}/generate-ai`: Generate AI copy for draft, increment version, and record AI generation audit.
  - `POST /outreach/drafts/{id}/validate`: Deterministically validate draft text against evidence.
  - `GET /outreach/drafts/{id}/generation`: Retrieve latest AI generation record.
  - `POST /outreach/campaigns/{id}/generate-ai`: Batch AI draft generation across active campaign recipients.

## Quick Start

Linux / macOS (the production VPS is Ubuntu; see [deploy/README.md](deploy/README.md)):

```bash
cp .env.example .env            # TEST_MODE=true: nothing is sent
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
npm ci

python -m pytest -q --ignore=tests/integration   # Python suite (integration tests need real API keys)
npm run check && npm test                        # Control Center UI checks

uvicorn main:app --reload
```

Windows PowerShell: `Copy-Item .env.example .env`, `py -m venv .venv`, `.venv\Scripts\Activate.ps1`, then the same commands.

- **Interactive Control Center**: `http://127.0.0.1:8000/control-center` or `http://127.0.0.1:8000/`
- **Swagger / OpenAPI Documentation**: `http://127.0.0.1:8000/docs` (only while `TEST_MODE=true`)
- **Health Check**: `http://127.0.0.1:8000/health`

CI (`.github/workflows/ci.yml`) runs the Python suite on 3.12 and 3.13 and the UI checks on every pull request.

The TypeScript in `src/control-center/` is a typed client for the API, and `test/` checks it together with `naturwell/static/app.js`. The application itself is the Python package; there is no Node runtime in production.
