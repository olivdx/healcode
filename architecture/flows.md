# Flows

## 1. First-time setup (GitHub App via manifest)

An admin creates the GitHub App from the browser; nobody copies App IDs or private keys by hand.

```mermaid
sequenceDiagram
    autonumber
    actor A as Admin
    participant H as Emend
    participant G as GitHub

    A->>H: GET /setup, submit SETUP_TOKEN
    H-->>A: Form that posts the App manifest (state cookie)
    A->>G: POST /organizations/{org}/settings/apps/new
    G->>H: redirect /setup/github/callback?code&state
    H->>G: POST /app-manifests/{code}/conversions
    G-->>H: app id, slug, client id/secret, private key
    H->>H: Store config encrypted (SECRETS_KEY); /setup closes
    H-->>A: redirect to the App's install page
    A->>G: Install on selected repositories
    G->>H: redirect /github/installed?installation_id
    H->>G: Verify installation with the App JWT (must belong to ALLOWED_GITHUB_ORG)
    H-->>A: "Installed" page → /app/login
```

- The manifest requests `contents: write`, `pull_requests: write`, `issues: write` (labels), `metadata: read` and `members: read`, and declares **no webhook**.
- After setup, the API and the worker read the App config from the database at runtime; the worker does not need a restart.
- Environment variables `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_OAUTH_CLIENT_ID` and `GITHUB_OAUTH_CLIENT_SECRET` remain a legacy fallback when the database holds no App.

## 2. Login

`/auth/github/login` → GitHub OAuth (the App's own client credentials, `scope=read:org`) → `/auth/github/callback`. The user must be an **active member** of `ALLOWED_GITHUB_ORG`; logins listed in `ADMIN_GITHUB_LOGINS` get the `admin` role, everyone else `member`. The session is a 12-hour HS256 JWT in the `hc_session` cookie.

## 3. Error → draft pull request

```mermaid
sequenceDiagram
    autonumber
    participant App as Your application
    participant API as Ingest (API)
    participant DB as Postgres
    participant Q as Redis / arq
    participant W as Worker
    participant LLM as LLM provider
    participant GH as GitHub

    App->>API: POST /ingest/generic/{project} (Bearer ingest key)
    API->>DB: Upsert error group (fingerprint), store event
    alt active job / PR open / ignored / cooldown / budget
        API-->>App: 200 {"status":"skipped","reason":...}
    else
        API->>DB: Create job (QUEUED), group → fixing
        API->>Q: enqueue fix:{job_id}
        API-->>App: 202 {"status":"queued","job_id":...}
    end

    Q->>W: fix_job(job_id)
    W->>W: Acquire project lock (else defer 30s)
    W->>GH: Installation token
    W->>W: Fetch mirror, add worktree from origin/{base_branch}
    W->>W: Map frames to repo files (in-app, existing, allowed)
    loop up to max_attempts
        W->>W: Build primary context (line window or enclosing function)
        opt usage layer enabled with remaining budget
            W->>W: Find bounded call sites with git grep (20s limit)
        end
        opt deps or class layer enabled with remaining budget
            W->>W: Extract guarded definitions and class outline (20s limit)
        end
        W->>LLM: Prompt → JSON {root_cause, summary, edits[]}
        W->>W: Apply edits (guarded paths, limits) + syntax check
        Note over W: Invalid output, patch or syntax error → reset worktree, retry with the error as feedback
    end
    W->>GH: Push emend/err-{id}-{job}
    alt PR mode
        opt impact note enabled
            W->>LLM: Ask for impact and risk note from final successful diff (configured timeout)
            Note over W: Invalid or unavailable note is skipped
        end
        W->>GH: Open draft PR + label emend:unverified
        W->>DB: Job PR_OPENED, group pr_open
    else branch_only mode
        W->>DB: Job BRANCH_PUSHED, group branch_pushed
    end
```

Primary context uses ±40 lines around a mapped frame by default. With `CONTEXT_MODE=function`, it uses the enclosing function when found and at most 150 lines long; otherwise that frame uses a line window. The primary budget defaults to 60,000 characters (`LLM_MAX_CONTEXT_CHARS`). Optional `usage` call-site context uses up to `min(15,000, remaining)` characters (at most five sites, two per file). Optional `deps` and `class` context together use up to `min(10,000, primary budget / 5, remaining after primary and usage)` characters; dependency extraction includes at most eight definitions. The usage and dependency steps each have a 20-second limit. Their exceptions and timeouts produce no extra context and do not defer or fail the job. The optional impact step runs only for PR mode after a successful patch; its errors or `IMPACT_NOTE_TIMEOUT_S` timeout omit the note without changing attempts, deferral or PR creation. Primary-context failures do not have this blanket isolation. See [context and analysis layers](analysis.md).

### Ingest rules

| Check | Result |
|---|---|
| Body > 256 KB | 413 |
| Wrong or missing ingest key | 401 |
| Group has an active job, an open PR or a pushed branch | `skipped / in_progress` |
| Group is `ignored` | `skipped / ignored` |
| Last job `FAILED`/`NEEDS_HUMAN` within `cooldown_hours` | `skipped / cooldown` |
| Non-cancelled jobs in the last 24 h ≥ `max_jobs_per_day` | `skipped / budget` |
| Queue unavailable | job `CANCELLED`, group reopened, **503** so the sender retries |

The **fingerprint** groups repeated errors: a client-supplied `fingerprint` is hashed (SHA-256, 32 hex chars); otherwise it is computed from the exception type plus the last three in-app frames (`file:function`).

Members can bypass cooldown and budget with **Fix now** / **Retry** in the UI (still one active job per group).

## 4. Job state machine

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> PREPARING: worker picks it up
    PREPARING --> ANALYZING: worktree ready
    ANALYZING --> PATCHING: in-app frames found
    ANALYZING --> NEEDS_HUMAN: no in-app frame exists in the repo
    PATCHING --> PUSHING: valid patch
    PATCHING --> NEEDS_HUMAN: all attempts failed
    PATCHING --> QUEUED: LLM rate-limited / overloaded / timed out (deferred)
    PUSHING --> PR_OPENED: mode = pr
    PUSHING --> BRANCH_PUSHED: mode = branch_only
    QUEUED --> CANCELLED: user cancels
    PREPARING --> FAILED: e.g. base branch missing
    PATCHING --> FAILED: unexpected error, cancellation, worker interrupted
    PUSHING --> FAILED: push or PR creation failed
```

Every transition is a **conditional UPDATE** (`WHERE state = <expected>`), so a concurrent cancel or a second worker can never be overwritten silently. A partial unique index guarantees **at most one active job per error group**.

## 5. Retries, deferrals and recovery

| Situation | Behaviour |
|---|---|
| Project locked by another job | arq `Retry(defer=30s)`; job stays `QUEUED`. |
| LLM 429 / 503 / 529 / timeout of one LLM call | Job → `QUEUED`, no `JobAttempt` recorded and no attempt consumed; `Retry(defer=…)` uses the provider's suggested delay, clamped to 10–600 s (default 60 s). |
| Still deferred at arq try 80 | Job `CANCELLED` ("deferred too long"), group reopened. At the default 60 s delay, repeated deferrals can span more than an hour; provider delays up to 600 s can span several hours. |
| Worker cancelled (shutdown or arq whole-job `job_timeout` 1800 s) | This is separate from an LLM call timeout: job `FAILED` "cancelled or timed out" (shielded update, 10 s cap). |
| Worker died hard mid-job | On arq's next try the job is marked `FAILED` "worker interrupted" and its worktree removed. |
| Patch/proposal/syntax error | Counts as an attempt; worktree reset; error fed back to the LLM; after `max_attempts` → `NEEDS_HUMAN`. |

For OpenRouter, Google GenAI, Anthropic and OpenAI, client retries are disabled so one call sends one request and Emend decides when to retry. Other providers may keep library retries; the worker logs one warning per LLM instance when it cannot disable them.
