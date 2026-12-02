# HealCode Architecture

HealCode turns production errors into reviewable fixes. An error report arrives over HTTP, a worker checks out the affected repository, asks an LLM for a minimal search/replace patch, checks the syntax of the result, pushes a `healcode/*` branch and opens a **draft pull request** labelled `healcode:unverified`. A human always reviews and merges; HealCode never merges, never pushes to the base branch and never executes the repository's code.

HealCode is an **internal, single-tenant** tool: one GitHub organization, two roles (`admin`, `member`), GitHub only.

| Document | What it covers |
|---|---|
| [overview.md](overview.md) | Components, deployment, technology, code layout |
| [flows.md](flows.md) | Setup, error → pull request pipeline, job state machine, retries and deferrals |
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

    subgraph HealCode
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

- **Humans stay in the loop.** Every fix is a draft PR with a visible "not verified by running code" warning.
- **Untrusted input everywhere.** Error messages, stack traces, repository content and LLM output are all treated as attacker-controlled.
- **No hidden state in the repo.** Tokens never touch disk; each job works in its own throw-away worktree.
- **Fail visibly, retry deliberately.** Transient provider failures defer the job; real failures end in `FAILED` or `NEEDS_HUMAN` with a readable reason.
