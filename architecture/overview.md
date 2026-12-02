# Overview

## Components

| Component | Process | Responsibility |
|---|---|---|
| **API + admin UI** | `uvicorn healcode.api.app:create_app --factory` | JSON API, error ingest, GitHub App setup and login, server-rendered admin UI under `/app`. |
| **Fix worker** | `arq healcode.worker.arq_app.WorkerSettings` | Runs fix jobs: checkout, context, LLM, patch, syntax check, push, pull request. |
| **Postgres** | `postgres:16` | Projects, error groups/events, jobs/attempts, users, GitHub App config and installations. |
| **Redis** | `redis:7` | arq job queue, per-project job lock. |
| **Git store** | worker volume `var/workspaces` | One bare mirror per repository, one worktree per running job. |
| **Migrations** | one-shot `alembic upgrade head` | Schema management (`migrations/`). |

All services are defined in `docker-compose.yml` and built from `docker/healcode.Dockerfile`. Only the API publishes a port (`8000`).

```mermaid
flowchart TB
    subgraph api["API process (healcode.api)"]
        ROUTES[JSON routes<br/>projects, jobs, errors]
        INGEST[Ingest<br/>healcode.ingest]
        AUTH[GitHub login<br/>healcode.auth]
        SETUP[GitHub App setup<br/>healcode.github_app]
        WEB[Admin UI<br/>healcode.web]
    end

    subgraph worker["Worker process (healcode.worker)"]
        JOB[run_fix_job]
        FIXER[Context, prompt, patch, syntax<br/>healcode.fixer]
        GITOPS[GitWorkspace<br/>healcode.gitops.workspace]
    end

    PROVIDER[ConfiguredGitHubProvider<br/>healcode.github_app.provider]
    LLMC[LangChainLLM<br/>healcode.fixer.llm]

    INGEST -->|enqueue job id| REDIS[(Redis)]
    REDIS --> JOB
    JOB --> FIXER --> LLMC
    JOB --> GITOPS
    JOB --> PROVIDER
    SETUP --> PROVIDER
    WEB --> PROVIDER
    api --> PG[(Postgres)]
    worker --> PG
```

## Technology

| Concern | Choice |
|---|---|
| Language / runtime | Python 3.11+ |
| Web | FastAPI, Jinja2 templates, HTMX 2.0.4 and Pico CSS 2.0.6 (vendored, no CDN) |
| Persistence | SQLAlchemy 2 (async) + Alembic; Postgres in production, SQLite in tests |
| Queue | arq on Redis |
| Git | `git` CLI via subprocess (no GitPython) |
| GitHub | GitHub App (REST via httpx) |
| LLM | LangChain `init_chat_model` with `provider:model` strings |
| Syntax checking | Python `ast`; tree-sitter for JavaScript, TypeScript, TSX |
| Secrets at rest | Fernet (`cryptography`) |

## Code layout

```
healcode/
  api/          create_app, JSON routes for projects, jobs, error actions
  auth/         GitHub login (OAuth via the GitHub App), session JWT, role checks
  db/           ORM models, sessions, UtcDateTime
  domain/       ErrorEvent model, fingerprinting, path normalization and guards
  fixer/        context builder, prompt, LLM client, patch application, syntax check
  github_app/   App config storage, manifest setup flow, installations, runtime provider
  gitops/       bare mirror + worktree management, GitHub REST provider
  ingest/       ingest endpoint and dedup/cooldown/budget rules
  web/          admin UI routes, templates, CSRF, static assets
  worker/       arq wiring and the fix job pipeline
  config.py     Settings (environment variables)
  secrets.py    SecretBox (Fernet)
migrations/     Alembic revisions
tests/          pytest suite (unit, integration with real git, end-to-end)
```

The `ai/`, `editor/` and `indexer/` packages are legacy modules kept for possible reuse; the v2 pipeline does not import them.
