# Operations

## Configuration

All configuration comes from environment variables (`.env` under docker compose; see `.env.example`).

| Variable | Required | Purpose |
|---|---|---|
| `JWT_SECRET` | yes | Signs sessions and CSRF tokens (≥ 32 chars). |
| `SECRETS_KEY` | yes | Fernet key encrypting the stored GitHub App. Keep it stable. |
| `DATABASE_URL`, `REDIS_URL` | yes | Overridden by compose for in-network addresses. |
| `ALLOWED_GITHUB_ORG` | yes | The organization that owns the App and whose members may log in. |
| `ADMIN_GITHUB_LOGINS` | yes | Comma-separated admin logins. |
| `PUBLIC_BASE_URL` | yes | Base URL for OAuth callbacks, the App manifest and ingest URLs. |
| `LLM_MODEL` | yes | LangChain `provider:model`, e.g. `openai:openrouter/free`, `google_genai:<model>`, `anthropic:<model>`. |
| Provider key(s) | yes | `OPENAI_API_KEY` (+ `OPENAI_API_BASE` for OpenAI-compatible gateways), `GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`. |
| `SETUP_TOKEN` | setup only | Enables `/setup` (≥ 32 chars). Remove after setup; an empty value fails startup. |
| `GITHUB_APP_*`, `GITHUB_OAUTH_*` | no | Legacy fallback when no App is stored in the database. |
| `WORKSPACE_ROOT` | no | Where mirrors and worktrees live (default `var/workspaces`). |
| `LOG_LEVEL` | no | Logging level for `emend.*` (default `INFO`). |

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
| Code context per prompt | ±40 lines per frame, deepest frame first, ≤ 60 000 chars |
| Worker concurrency | 4 jobs per worker process, 1 job per project at a time |
| arq job timeout / max tries | 1 800 s / 80 |
| Project lock TTL | 1 920 s |
| Git network / local operation timeout | 900 s / 120 s |
| `LLM_TIMEOUT_S` | Per-call timeout; default 300 s from Settings |
| `LLM_MAX_OUTPUT_TOKENS` | Output budget; default 4096 from Settings, not controlled by the `/app/ai` page |
| LLM deferral delay | provider hint clamped to 10–600 s, default 60 s |

## Running locally

1. `cp .env.example .env` and fill the required variables (enable `SETUP_TOKEN`).
2. `docker compose up --build` (Postgres, Redis, migrations, API on port 8000, worker).
3. Open `/setup`, create the GitHub App on your organization, install it on the target repositories, then remove `SETUP_TOKEN`.
4. Log in at `/app/login`, create a project at `/app/projects/new`, copy the ingest URL and key.
5. Send an error to the ingest URL; follow the job at `/app/jobs/{id}`.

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
| 2 | Planned | Sentry ingest (signed webhooks, event fetch, PR link back to the issue) |
| 3 | Planned | Verification through the repository's CI on the draft PR |
| 4 | Planned | GitHub webhooks for PR merged/closed, periodic reaper for stuck jobs, Postgres CI |
