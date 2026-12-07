# Overview

## Components

| Component | Process | Responsibility |
|---|---|---|
| **API + admin UI** | `uvicorn emend.api.app:create_app --factory` | JSON API, error ingest, GitHub App setup and login, server-rendered admin UI under `/app`. |
| **Fix worker** | `arq emend.worker.arq_app.WorkerSettings` | Runs fix jobs: checkout, bounded context and optional analysis, LLM, patch, syntax check, push, draft pull request. |
| **Postgres** | `postgres:16` | Projects, error groups/events, jobs/attempts, users, GitHub App config and installations. |
| **Redis** | `redis:7` | arq job queue, per-project job lock. |
| **Git store** | worker volume `var/workspaces` | One bare mirror per repository, one worktree per running job. |
| **Migrations** | one-shot `alembic upgrade head` | Schema management (`migrations/`). |

All services are defined in `docker-compose.yml` and built from `docker/emend.Dockerfile`. Only the API publishes a port (`8000`).

```mermaid
flowchart TB
    subgraph api["API process (emend.api)"]
        ROUTES[JSON routes<br/>projects, jobs, errors]
        INGEST[Ingest<br/>emend.ingest]
        AUTH[GitHub login<br/>emend.auth]
        SETUP[GitHub App setup<br/>emend.github_app]
        WEB[Admin UI<br/>emend.web]
    end

    subgraph worker["Worker process (emend.worker)"]
        JOB[run_fix_job]
        FIXER[Context, prompt, patch, syntax<br/>emend.fixer]
        ANALYSIS[Function and dependency analysis<br/>emend.analysis]
        GITOPS[GitWorkspace<br/>emend.gitops.workspace]
    end

    PROVIDER[ConfiguredGitHubProvider<br/>emend.github_app.provider]
    LLMC[LangChainLLM<br/>emend.fixer.llm]

    INGEST -->|enqueue job id| REDIS[(Redis)]
    REDIS --> JOB
    JOB --> FIXER --> LLMC
    JOB --> ANALYSIS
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
| Static parsing | Python `ast` and tree-sitter for JavaScript, TypeScript, TSX and C++: syntax checks and function location; definition extraction covers Python, JavaScript, TypeScript and TSX |
| Call-site search | `git grep` on tracked files, followed by guarded reads of selected lines |
| Secrets at rest | Fernet (`cryptography`) |

## Code layout

```
emend/
  api/          create_app, JSON routes for projects, jobs, error actions
  analysis/     function locator, import resolution, dependency and class definitions
  auth/         GitHub login (OAuth via the GitHub App), session JWT, role checks
  db/           ORM models, sessions, UtcDateTime
  domain/       ErrorEvent, fingerprinting, path guards, PR text safety
    text_safety.py  impact-note and PR-field sanitizers
  fixer/        context builder, prompt, LLM client, patch application, syntax check
  github_app/   App config storage, manifest setup flow, installations, runtime provider
  gitops/       bare mirror + worktree management, GitHub REST provider
  ingest/       ingest endpoint and dedup/cooldown/budget rules
  web/          admin UI routes, templates, CSRF, static assets
  worker/       arq wiring and the fix job pipeline
  config.py     Settings (environment variables)
  secrets.py    SecretBox (Fernet)
migrations/     Alembic revisions
evaluation/     offline patch-loop evaluation; not imported by emend/
tests/          pytest suite (unit, integration with real git, end-to-end)
```

The `ai/`, `editor/` and `indexer/` packages are legacy modules kept for reference. No code under `emend/` imports them; [the import-boundary test](../tests/test_no_legacy_imports.py) checks this.
