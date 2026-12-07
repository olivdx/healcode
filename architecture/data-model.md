# Data model

```mermaid
erDiagram
    projects ||--o{ error_groups : has
    error_groups ||--o{ error_events : contains
    error_groups ||--o{ fix_jobs : triggers
    projects ||--o{ fix_jobs : owns
    fix_jobs ||--o{ job_attempts : records

    users {
        uuid id PK
        bigint github_user_id UK
        string login
        enum role "admin | member"
        datetime created_at
    }
    projects {
        uuid id PK
        string name
        bigint github_installation_id
        string repo_full_name "owner/repo"
        string base_branch
        enum mode "pr | branch_only"
        json path_mappings "[{from, to}]"
        json guardrails "overrides of defaults"
        string ingest_key_hash "sha256"
        datetime created_at
    }
    error_groups {
        uuid id PK
        uuid project_id FK
        string source "generic"
        string external_id "fingerprint, 32 hex"
        text title
        enum status "open | fixing | pr_open | branch_pushed | ignored"
        int event_count
        datetime last_seen
    }
    error_events {
        uuid id PK
        uuid group_id FK
        string release
        json normalized "ErrorEvent"
        datetime received_at
    }
    fix_jobs {
        uuid id PK
        uuid group_id FK
        uuid project_id FK
        enum state
        string branch
        string base_sha
        string pr_url
        text failure_reason
        int attempts
        datetime created_at
        datetime finished_at
    }
    job_attempts {
        uuid id PK
        uuid job_id FK
        int n
        json proposal
        text patch_diff
        text error
    }
    github_app {
        int id PK "always 1"
        bigint app_id
        string slug
        string owner_login
        string client_id
        bytes client_secret_enc
        bytes private_key_enc
        bytes webhook_secret_enc
        datetime created_at
    }
    github_installations {
        bigint id PK "installation id"
        string account_login
        string account_type
        bool suspended
        datetime created_at
        datetime updated_at
    }
    ai_models {
        int id PK
        string model
        bytes api_key_enc
        string base_url
        bool is_active
        enum status "untested | ok | unavailable | error"
        string status_detail
        datetime checked_at
        datetime created_at
        datetime updated_at
    }
```

## Invariants

| Invariant | Enforced by |
|---|---|
| One group per `(project_id, source, external_id)` | Unique constraint; ingest races resolved with a SAVEPOINT |
| At most one active job (`QUEUED…PUSHING`) per group | Partial unique index `uq_fix_jobs_one_active_per_group` |
| A single GitHub App configuration | `github_app.id = 1` check constraint, insert-only save during setup |
| At most one active saved AI model | Partial unique index `uq_ai_models_one_active` on `ai_models.is_active`; zero active rows uses the environment model |
| All timestamps are timezone-aware UTC | `UtcDateTime` column type (rejects naive datetimes) |
| Stored secrets are not plaintext | GitHub App secrets and saved AI API keys are Fernet-encrypted; ingest keys are stored as SHA-256 only |

Migrations `0003` and `0004` introduced the single-row `ai_config` table and its `base_url`; migration `0005` moves its saved model into `ai_models` and drops `ai_config`. The current schema uses `ai_models`.

## Guardrail defaults (per project, overridable)

| Key | Default |
|---|---|
| `max_jobs_per_day` | 10 |
| `cooldown_hours` | 24 |
| `max_attempts` | 3 |
| `max_files` | 10 |
| `max_diff_lines` | 200 |
