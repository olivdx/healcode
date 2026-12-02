# Security

## Threat model

HealCode reads error reports and code it does not control, sends them to an external LLM, and writes to GitHub with an App that can push branches. The main risks are: someone impersonating a user or the setup admin, a forged or abusive error report, prompt injection through error text or repository content steering the LLM into a harmful patch, and leakage of GitHub or LLM credentials.

## Identity and access

| Surface | Protection |
|---|---|
| Web UI and JSON API | GitHub login restricted to active members of `ALLOWED_GITHUB_ORG`; roles from `ADMIN_GITHUB_LOGINS`, recomputed at every login. Session: HS256 JWT (`JWT_SECRET` ≥ 32 chars, 12 h). |
| Admin-only actions | Project create/settings, ingest key rotation, GitHub App page and sync. Checked server-side. |
| Ingest endpoint | Per-project ingest key (Bearer), stored as SHA-256, compared in constant time, shown once. |
| `/setup` | Requires `SETUP_TOKEN`; closes permanently once an App is stored (even if the stored config cannot be decrypted). Manifest callback checks a random `state` cookie and never overwrites an existing App. |
| `/github/installed` | Accepted only with an admin session or the setup cookie; the installation is verified with the App JWT and must belong to `ALLOWED_GITHUB_ORG`. |

## Browser protections

- **CSRF:** every non-GET request authenticated by the session cookie must carry a token (`hmac_sha256(JWT_SECRET, "csrf:" + session)`), as a form field or the `X-CSRF-Token` header. Only requests with **no** session cookie (pure Bearer clients) are exempt. Cookie and header parsing use the same parser as authentication, closing parser-differential bypasses.
- **CSP:** `default-src 'self'; frame-ancestors 'none'` on every HTML response, plus `X-Content-Type-Options: nosniff` and `Referrer-Policy: same-origin`. No inline scripts or styles; HTMX and CSS are vendored.
- **Escaping:** Jinja autoescape is on everywhere; error titles, diffs and LLM text are rendered as text. PR links are rendered only for `https://github.com/` URLs.
- Pages showing an ingest key send `Cache-Control: no-store`.

## Secrets

| Secret | Where it lives |
|---|---|
| GitHub App private key, client secret, webhook secret | Postgres, Fernet-encrypted with `SECRETS_KEY` (losing the key makes the App unreadable). |
| GitHub installation tokens | Memory only, ~1 h lifetime, cached per installation. |
| LLM API keys | Environment of the worker container only. |

Git never sees a token on disk or in `argv`: the `Authorization` header is passed through `GIT_CONFIG_COUNT/KEY_0/VALUE_0`, scoped to the remote's origin; `GIT_TRACE*` variables are removed, global and system git config are ignored, and every git error message is redacted before it is logged or stored.

## Untrusted input and the LLM

- **Prompt structure:** error report, code context and previous-attempt error are placed in delimited sections (`<error_report>`, `<code_context>`, `<previous_attempt_error>`); any occurrence of those tag names inside untrusted text is escaped. The prompt states that section content is data, not instructions. Exception text (4 000 chars) and feedback (8 000 chars) are capped.
- **Output contract:** the LLM must return one JSON object with `root_cause`, `summary` and `edits[{path, search, replace}]`; anything else is a failed attempt.
- **Code sent to the LLM:** only windows around stack-trace lines in files that pass the path guard; denied files are never read into the prompt.

## Repository safety

| Control | Detail |
|---|---|
| No code execution | The repository is never built, run or tested by HealCode; only parsed (`ast`, tree-sitter). |
| Path guard | Paths are resolved inside the worktree (no `..`, absolute, drive or UNC paths, NUL bytes, symlink escapes) and checked case-insensitively against a deny list: `.git/`, all of `.github/`, `.env*`, `*.pem`, `*.key`, `id_rsa*`, `*.p12`, `secrets.*`, `credentials.*`, and lockfiles (`poetry.lock`, `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `Pipfile.lock`, `Cargo.lock`, `go.sum`, `composer.lock`, `Gemfile.lock`). |
| Patch limits | Each `search` must match exactly once; at most `max_files` files and `max_diff_lines` changed lines; all edits validated before any write; atomic writes keep file modes and line endings. |
| Push guard | Only branches named `healcode/*` that pass `git check-ref-format` can be pushed; never force; base branch untouched. |
| Review gate | Pull requests are always drafts labelled `healcode:unverified` with a "not verified by running code" notice. |

## Known gaps

- Pull request CI runs on `healcode/*` branches; repositories should not expose deployment secrets to those workflows until verification lands.
- Free LLM tiers may use prompts for training; use paid tiers for proprietary code.
- No rate limit on `/setup/token` (a 32+ character random token makes brute force impractical).
- Logout clears the cookie but does not revoke the JWT before it expires.
