# Emend - Intelligent Code Improvement System

**Emend empowers developers by detecting bugs, suggesting improvements, and applying smart fixes automatically, all while maintaining the spirit of your code.**

## Overview

Emend receives runtime errors through a JSON endpoint (Sentry integration comes in a later phase), asks an LLM to propose a fix, and opens a **draft PR** for a human to review. Code is never executed.

## Key features

- **Error ingestion**: a per-project JSON ingest endpoint, authenticated with an ingest key.
- **AI-generated fixes**: the LLM returns size-limited search/replace changes; sensitive paths are blocked.
- **Context for fixes**: line windows by default, or the enclosing function when enabled; optional call sites, dependency definitions and enclosing-class outlines add bounded reference context.
- **Static checks**: syntax checks only; code is never executed.
- **C++ fixes**: `.cpp`, `.cc`, `.cxx`, `.hpp`, `.hh`, `.hxx` and `.h` files receive static syntax checks. Function context is available with `CONTEXT_MODE=function`.
- **Git/PR**: pushes a `emend/...` branch and opens a draft PR labeled `emend:unverified` through the GitHub App.
- **Impact note**: an optional, model-generated impact and risk note is added to the draft PR; it is not verified by running code.
- **Sign-in and roles**: GitHub OAuth restricted to an org, with admin and member roles.

## Architecture

See [architecture/README.md](architecture/README.md) for the full English architecture docs.

### Main components

- **API** (FastAPI): ingest, projects, jobs, GitHub sign-in.
- **Worker** (arq + Redis): processes fix jobs asynchronously.
- **Postgres**: stores projects, jobs and state (migrations via Alembic).
- **Git mirror/worktree**: a mirror clone plus a dedicated worktree for each job.
- **LLM provider** via LangChain (the active model saved under `/app/ai`, or `LLM_MODEL` when none is active).

## Running Emend v2

Emend v2 receives runtime errors over HTTP, builds bounded code context, asks an LLM to propose a patch, then pushes a `emend/*` branch and opens a **draft PR** labeled `emend:unverified` (code is never executed; only syntax is checked). See [context and analysis layers](architecture/analysis.md) for the optional context and impact steps.

1. **Fill in `.env`**: run `cp .env.example .env`, then set `JWT_SECRET`, `SECRETS_KEY` (a Fernet key; the command to generate one is in `.env.example`), `ALLOWED_GITHUB_ORG`, `ADMIN_GITHUB_LOGINS`, `PUBLIC_BASE_URL`, `LLM_MODEL` plus the provider's API key, and temporarily uncomment `SETUP_TOKEN` (at least 32 characters; an empty `SETUP_TOKEN=` line prevents the app from starting). The four `GITHUB_*` variables are not needed (optional/legacy).
2. **Start**: `docker compose up --build` (postgres, redis, migrate, api on port 8000, worker).
3. **Set up the GitHub App in the web UI**: open `<PUBLIC_BASE_URL>/setup`, enter `SETUP_TOKEN`, and click to create the GitHub App (GitHub shows a manifest confirmation page on the `ALLOWED_GITHUB_ORG` org). Back in Emend, GitHub redirects to the installation page: **Install** the App on the org/repos to fix; a confirmation page appears when the install finishes. Then remove `SETUP_TOKEN` from `.env` (the `/setup` page closes itself once the App is configured). The worker **does not need a restart** after setup: it reads the App configuration from the DB when needed. If the setup cookie expires midway (after the GitHub App was created on GitHub but Emend has not saved its configuration), delete that half-created GitHub App on GitHub and run `/setup` again.
4. **Sign in** at `<PUBLIC_BASE_URL>/app/login` with GitHub (the account must belong to `ALLOWED_GITHUB_ORG`; logins listed in `ADMIN_GITHUB_LOGINS` are admins).
5. **Create a project**: `/app/projects/new` > choose the installation, repo and base branch. The result page shows `ingest_url` and `ingest_key` (shown only once).
6. **Send a test error**:
   ```bash
   curl -X POST "$INGEST_URL" \
     -H "Authorization: Bearer $INGEST_KEY" -H "Content-Type: application/json" \
     -d '{"exception":{"type":"ZeroDivisionError","value":"division by zero"},
          "stacktrace":[{"filename":"app.py","lineno":2,"function":"total"}]}'
   ```
   It returns `202` with a `job_id`; open `/app/jobs/<job_id>` until the state is `PR_OPENED` (a draft PR labeled `emend:unverified`).

### Fixing C++ repositories

The normal installation includes the `tree-sitter-cpp` grammar. Run `poetry install` for a local worker or rebuild the worker image with `docker compose up --build` after updating Emend. No C++ compiler or build system is required. Create a project for the C++ repository as above and send an error with an in-repository filename and line number, for example:

```bash
curl -X POST "$INGEST_URL" \
  -H "Authorization: Bearer $INGEST_KEY" -H "Content-Type: application/json" \
  -d '{"exception":{"type":"std::runtime_error","value":"invalid state"},
       "stacktrace":[{"filename":"src/worker.cpp","lineno":42,"function":"run"}]}'
```

The filename must resolve inside the selected repository; configure project path mappings if the error reporter uses absolute or build-container paths. The worker uses a line window by default. Set `CONTEXT_MODE=function` in `.env` and recreate the worker to include the enclosing C++ function when it can be parsed. C++ dependency and class reference layers are not supported. Tree-sitter checks source syntax without preprocessing or compiling; macros and conditional compilation can affect parsing, and a passing check does not establish that the patch builds or works. Every fix remains a draft PR for review.

GitHub App permissions (set by the manifest): Contents, Pull requests, Issues *Read & write*; Metadata *Read*; Members *Read*. An **App created before the `members: read` permission existed** needs it added (GitHub > Settings > Developer settings > GitHub Apps > Permissions & events > Organization permissions > Members: Read-only), after which an org owner must accept the permission update request on the App's installation page.

**LLM rate limited, overloaded or timed out**: when the provider returns 429 (rate limit/quota exhausted) or 503/529 (overloaded), or one LLM call exceeds `LLM_TIMEOUT_S` (default 300 seconds), the job is not marked as failed and does not count as an attempt: it goes back to `QUEUED` and reruns automatically after the provider's suggested delay (10–600 seconds, default 60 seconds), up to 80 arq tries before being cancelled with the reason `LLM unavailable: deferred too long`. Repeated deferrals can last several hours. Arq's 1,800-second timeout of the whole job is different: cancellation marks the job `FAILED`. Client retries are disabled for OpenRouter, Google GenAI, Anthropic and OpenAI (one call sends one request); other providers may retain library retries, and the worker warns once per LLM instance when retries cannot be disabled.

Note when using the **Reopen** button on an error: Emend does not close the previous PR/branch on GitHub, so close it manually if it is no longer needed.

Configuration through the environment variables `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_OAUTH_CLIENT_ID` and `GITHUB_OAUTH_CLIENT_SECRET` is still supported as a fallback when the DB has no App yet.

Note: outside docker compose, the worker reads `REDIS_URL` from the process environment (not from `.env`); and `POSTGRES_PASSWORD` must be safe to embed in a URL (letters and digits only, no `@ : / ?`).

## Local development

Requirements: Python 3.11+, Poetry, Docker & Docker Compose, Git.

```bash
git clone <repository-url>
cd emend
poetry install
cp .env.example .env   # fill in the config, see "Running Emend v2"
make test              # poetry run pytest
make up                # docker compose up --build
make migrate           # alembic upgrade head (runs outside docker)
```

## Project structure

```
emend/
├── emend/        # Emend v2: API, ingest, worker, gitops, fixer
│   └── analysis/ # function locator and dependency analysis
├── migrations/      # Alembic migrations
├── ai/ editor/ indexer/   # legacy reference modules; v2 does not import them
├── architecture/    # architecture docs (English): see architecture/README.md
├── evaluation/      # offline evaluation tool; not imported by v2
├── docker/          # emend.Dockerfile
├── tests/           # test suite
└── docker-compose.yml
```

The v2 import boundary is checked by [tests/test_no_legacy_imports.py](tests/test_no_legacy_imports.py).

## 🤝 Contributing

We welcome contributions! Please see our [Contributing Guidelines](CONTRIBUTING.md) for details.

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests
5. Submit a pull request

## 📄 License

This project is released under the MIT License.

## 🆘 Support

- **Documentation**: [Architecture documentation](architecture/README.md)
- **Issues**: [GitHub Issues](https://github.com/your-org/emend/issues)
- **Discussions**: [GitHub Discussions](https://github.com/your-org/emend/discussions)

## Acknowledgments

- Built with [FastAPI](https://fastapi.tiangolo.com/)
- Task queue by [arq](https://arq-docs.helpmanual.io/)
- LLM integration via [LangChain](https://www.langchain.com/)

---

**Emend** - Making your code crystal clear, one commit at a time! 💎✨
