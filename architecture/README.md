# Emend Architecture

Emend turns production errors into reviewable fixes. An error report arrives over HTTP, a worker checks out the affected repository, asks an LLM for a minimal search/replace patch, checks the syntax of the result, pushes a `emend/*` branch and opens a **draft pull request** labelled `emend:unverified`. A human always reviews and merges; Emend never merges, never pushes to the base branch and never executes the repository's code.

Emend is an **internal, single-tenant** tool: one GitHub organization, two roles (`admin`, `member`), GitHub only.

| Document | What it covers |
|---|---|
| [overview.md](overview.md) | Components, deployment, technology, code layout |
| [flows.md](flows.md) | Setup, error → pull request pipeline, job state machine, retries and deferrals |
| [analysis.md](analysis.md) | Primary context, optional analysis layers, impact note, budgets and limits |
| [evaluation.md](evaluation.md) | Offline patch-loop evaluation, configurations, outcomes and limits |
| [data-model.md](data-model.md) | Database tables and invariants |
| [security.md](security.md) | Authentication, CSRF/CSP, secrets, untrusted input, repository safety |
| [operations.md](operations.md) | Configuration, LLM providers, limits, running locally, roadmap |

## System at a glance

```mermaid
flowchart LR
    subgraph Outside
        APP[Your application]
        GH[(GitHub)]
        LLM[LLM provider]
        ADMIN[Admins & members]
    end

    subgraph Emend
        API[API + admin UI<br/>FastAPI]
        Q[(Redis<br/>arq queue + locks)]
        W[Fix worker<br/>arq]
        DB[(Postgres)]
        GIT[(Git mirrors<br/>+ worktrees)]
    end

    APP -- "POST /ingest/generic/{project}<br/>Bearer ingest key" --> API
    ADMIN -- browser --> API
    API --> DB
    API --> Q
    Q --> W
    W --> DB
    W --> GIT
    W -- "prompt (code context + trace)" --> LLM
    W -- "installation token:<br/>fetch, push branch, draft PR" --> GH
    API -- "GitHub App setup,<br/>login, repo listing" --> GH
```

## Design principles

- **Humans stay in the loop.** PR-mode fixes are drafts with a visible "not verified by running code" warning; branch-only mode pushes a branch without opening a PR.
- **Untrusted input everywhere.** Error messages, stack traces, repository content and LLM output are all treated as attacker-controlled.
- **No hidden state in the repo.** Git credentials are passed in memory; each job works in its own temporary worktree.
- **Fail visibly, retry deliberately.** Transient LLM call failures defer the job; other failures can end in `FAILED` or `NEEDS_HUMAN` with a readable reason.
- **Bound optional analysis.** Call sites, dependency definitions and the impact note have limits and failure isolation; the patch loop retains its guardrails.
