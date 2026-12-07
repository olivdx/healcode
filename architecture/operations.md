# Operations

## Configuration

The table lists settings read by `emend/config.py`. Docker Compose passes `.env` into the API and worker through `env_file`. Outside Compose, export `CONTEXT_MODE`, `RELATED_CONTEXT`, `IMPACT_NOTE` and `IMPACT_NOTE_TIMEOUT_S` in the process environment: they are module constants and do not read `.env`. See `.env.example` for sample values.

| Variable | Required | Purpose |
|---|---|---|
| `JWT_SECRET` | yes | Signs sessions and CSRF tokens (≥ 32 chars). |
| `SECRETS_KEY` | yes | Fernet key encrypting stored GitHub App secrets and saved AI API keys. Keep it stable. |
| `SETUP_TOKEN` | setup only | Enables `/setup` (≥ 32 chars). Remove after setup; an empty value fails startup. |
| `DATABASE_URL` | yes | Database connection; overridden by Compose for the in-network address. |
| `REDIS_URL` | no | Queue and lock connection (default `redis://localhost:6379`); overridden by Compose. |
| `GITHUB_APP_ID` | no | Legacy App fallback if no App is stored in the database. |
| `GITHUB_APP_PRIVATE_KEY` | no | Legacy App private key fallback. |
| `GITHUB_OAUTH_CLIENT_ID` | no | Legacy OAuth client ID fallback. |
| `GITHUB_OAUTH_CLIENT_SECRET` | no | Legacy OAuth client secret fallback. |
| `ALLOWED_GITHUB_ORG` | yes | The organization that owns the App and whose members may log in. |
| `ADMIN_GITHUB_LOGINS` | yes | Comma-separated admin logins. |
| `PUBLIC_BASE_URL` | yes | Base URL for OAuth callbacks, the App manifest and ingest URLs. |
| `LLM_MODEL` | yes | LangChain `provider:model`, e.g. `openai:openrouter/free`, `google_genai:<model>`, `anthropic:<model>`. |
| `LLM_TIMEOUT_S` | no | Per-call timeout, default 300 s (10–1,800 s). |
| `LLM_MAX_CONTEXT_CHARS` | no | Primary-context budget, default 60,000 characters. |
| `LLM_MAX_OUTPUT_TOKENS` | no | Output-token budget, default 4096; the `/app/ai` page does not control it. |
| `CONTEXT_MODE` | no | `window` (default) or `function`; read at import, validated at worker startup. |
| `RELATED_CONTEXT` | no | Comma-separated layers from `usage`, `deps`, `class`; `off` (default) must stand alone. Read at import, validated at worker startup. |
| `IMPACT_NOTE` | no | `off` (default) or `on`; read at import, validated at worker startup. |
| `IMPACT_NOTE_TIMEOUT_S` | no | Optional impact step timeout in seconds; default 60, accepts 10–300. Read at import, validated at worker startup. |
| `WORKSPACE_ROOT` | no | Where mirrors and worktrees live (default `var/workspaces`). |

Provider integrations also read their own key variables (`OPENAI_API_KEY`, `OPENAI_API_BASE`, `GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`) when no saved active AI model supplies a key. `LOG_LEVEL` is read by `emend/logging.py` (default `INFO`), outside `emend/config.py`.

## LLM providers

| Provider | `LLM_MODEL` example | Notes |
|---|---|---|
| OpenRouter | `openai:openrouter/free` | OpenAI-compatible; set `OPENAI_API_KEY` and `OPENAI_API_BASE=https://openrouter.ai/api/v1`. `openrouter/free` routes to an available free model. |
| Google Gemini | `google_genai:<model>` | Free tier is limited (e.g. 5 requests/minute) and often overloaded; models are retired for new users over time. |
| Anthropic | `anthropic:<model>` | |
| OpenAI | `openai:<model>` | |

For these four provider routes, client-side retries are disabled and transient failures defer the job (see [flows.md](flows.md#5-retries-deferrals-and-recovery)). Other providers may keep their library's retry behaviour; the worker logs one warning per LLM instance when it cannot disable retries. The worker's per-call timeout comes from `LLM_TIMEOUT_S` (default **300 s**); the `LangChainLLM` constructor's 120 s default applies only when used directly.

## Limits and timeouts

| Item | Value |
|---|---|
| Ingest body | 256 KB |
| Primary code context | Deepest frame first; ±40 lines per frame or enclosing function up to 150 lines; default budget `LLM_MAX_CONTEXT_CHARS=60,000` |
| Related usage context | At most five sites, two per file; `min(15,000, remaining primary budget)` characters; 20 s limit |
| Dependency and class context | At most eight dependency definitions; shared `min(10,000, max_context_chars // 5, remaining after primary and usage)` character budget; 20 s limit |
| Impact note | Optional call after a successful patch in PR mode; `IMPACT_NOTE_TIMEOUT_S` (default 60 s); errors omit the note |
| Worker concurrency | 4 jobs per worker process, 1 job per project at a time |
| arq job timeout / max tries | 1 800 s / 80 |
| Project lock TTL | 1 920 s |
| Git network / local operation timeout | 900 s / 120 s |
| `LLM_TIMEOUT_S` | Per-call timeout; default 300 s from Settings |
| `LLM_MAX_OUTPUT_TOKENS` | Output budget; default 4096 from Settings, not controlled by the `/app/ai` page |
| LLM deferral delay | provider hint clamped to 10–600 s, default 60 s |

At startup the worker logs one `worker config` INFO line with effective context mode, related layers, impact-note switch and timeout, analyzer status and supported function languages. Each patch attempt logs `context stats` (job ID, effective layers, counts and modes) and `llm job` (model name, finish reason, token counts and latency). The optional impact step logs `impact job` with status, a fixed reason code, token counts and latency. These lines contain no prompts, replies, code or file paths.

## Running locally

1. `cp .env.example .env` and fill the required variables (enable `SETUP_TOKEN`).
2. `docker compose up --build` (Postgres, Redis, migrations, API on port 8000, worker).
3. Open `/setup`, create the GitHub App on your organization, install it on the target repositories, then remove `SETUP_TOKEN`.
4. Log in at `/app/login`, create a project at `/app/projects/new`, copy the ingest URL and key.
5. Send an error to the ingest URL; follow the job at `/app/jobs/{id}`.

For C++ repositories, install the updated dependencies with `poetry install` or rebuild the Docker image with `docker compose up --build`. The `tree-sitter-cpp` grammar is included; a compiler is not required. Send stack frames with repository-relative C++ source paths and line numbers, or configure project path mappings for paths reported by your runtime. Set `CONTEXT_MODE=function` and recreate the worker for enclosing-function context. The default `window` mode also supports C++ fixes. C++ syntax checks do not compile the project or validate macro expansion.

Useful commands: `make test` (pytest), `docker compose logs -f worker`, `docker compose up -d --force-recreate worker` after changing `.env`.

## Testing

- The pytest suite covers unit logic, real `git` against local bare repositories, GitHub and LLM providers mocked with respx / fakes, and an end-to-end path from setup to draft PR.
- Symlink, file-mode and Redis integration tests run on Linux (and with `EMEND_TEST_REDIS_URL`); they are skipped on Windows hosts.
- Migrations are verified against SQLite in tests; run them against Postgres before releases.

## Roadmap

| Phase | Status | Scope |
|---|---|---|
| 0–1 | Done | Core pipeline, generic ingest, GitHub App, draft PRs |
| UI | Done | Web setup, login, admin UI |
| LLM timeout | Done | Configurable per-call `LLM_TIMEOUT_S` and transient deferral |
| Few-shot examples | Planned | Examples in LLM prompts |
| 2 | Planned | Sentry ingest (signed webhooks, event fetch, PR link back to the issue) |
| 3 | Planned | Verification through the repository's CI on the draft PR |
| 4 | Planned | GitHub webhooks for PR merged/closed, periodic reaper for stuck jobs, Postgres CI |
