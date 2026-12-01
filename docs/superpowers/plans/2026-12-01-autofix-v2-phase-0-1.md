# HealCode Autofix v2 — Giai đoạn 0–1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Gửi một stack trace (JSON) vào endpoint ingest của một project → worker tự checkout base branch, nhờ LLM sinh bản sửa, kiểm tra cú pháp, push branch `healcode/...` và mở **draft PR** gắn nhãn `healcode:unverified` trên GitHub.

**Architecture:** Package mới `healcode/` thay cho `serve/` + `gitplugin/`. API và Ingest chạy chung một app FastAPI; job được đẩy vào Redis và chạy bởi worker **arq** (asyncio). Mỗi job chạy trên một git worktree riêng, tạo từ bare mirror; token GitHub App chỉ truyền qua `http.extraHeader` cho từng lệnh git. HealCode **không thực thi code của repo**.

**Tech Stack:** Python 3.11+, FastAPI, SQLAlchemy 2 (async) + Alembic, Postgres (Supabase được) / SQLite (test), Redis + arq, httpx, git CLI, LangChain `init_chat_model` (provider cấu hình qua env), tree-sitter, pytest + pytest-asyncio + respx.

**Spec:** [architecture/autofix-v2-architecture.md](../../../architecture/autofix-v2-architecture.md). Plan này chỉ gồm Giai đoạn 0 và 1; Sentry (giai đoạn 2) là plan riêng.

## Global Constraints

- Single-tenant: một tổ chức; vai trò `admin` | `member`. Đăng nhập chỉ cho thành viên GitHub org `ALLOWED_GITHUB_ORG`; admin là các login trong `ADMIN_GITHUB_LOGINS` (phân tách bằng dấu phẩy).
- Chỉ GitHub. Mọi thao tác provider đi qua `GitProvider` protocol.
- Không bao giờ push vào base branch, không bao giờ merge. Mọi PR là **draft** + nhãn `healcode:unverified`.
- Không thực thi code của repo. Chỉ kiểm tra cú pháp tĩnh (Python `ast`, tree-sitter cho JS/TS).
- `JWT_SECRET` bắt buộc, tối thiểu 32 ký tự; thiếu thì app không khởi động.
- Token GitHub không được ghi xuống đĩa (`.git/config`, file trong worktree, log, DB).
- Không dùng `print`; dùng `logging`. Không log token, secret, ingest key.
- Branch fix: `healcode/err-{external_id[:16]}-{job_id.hex[:8]}`, luôn tạo từ `origin/{base_branch}` mới nhất.
- Giới hạn mặc định mỗi project: `max_jobs_per_day=10`, `cooldown_hours=24`, `max_attempts=3`, `max_files=10`, `max_diff_lines=200`.
- Path cấm sửa và cấm đưa vào context: `.git/`, `.github/` (toàn bộ), `.env`, `.env.*`, `*.pem`, `*.key`, `id_rsa*`, `*.p12`, `secrets.*`, `credentials.*`, lockfile `poetry.lock`, `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `Pipfile.lock`, `Cargo.lock`, `go.sum`, `composer.lock`, `Gemfile.lock`.
- Payload ingest tối đa 256 KB.
- Làm trên branch `feat/autofix-v2` tách từ `develop`.

## Review Focus

1. **Đường dẫn frame dạng Windows hoặc tương đối** (`src\api\user.py`, `./src/x.py`) phải được chuẩn hoá về path POSIX trong repo. Test ở Task 3: `test_normalize_frame_path_windows_and_dot_prefix`.
2. **Base branch không tồn tại trên remote** (bị xoá hoặc đổi tên): job phải `FAILED` với `failure_reason` chứa `base branch`, không treo và không để lại worktree. Test ở Task 11: `test_missing_base_branch_fails_cleanly`.
3. **LLM trả về rác** (không phải JSON, `edits` rỗng) phải được tính là một lần thử thất bại, không làm crash job. Test ở Task 11: `test_garbage_llm_output_counts_as_failed_attempt`.
4. **Payload quá lớn** (> 256 KB) phải bị từ chối với 413 trước khi parse. Test ở Task 4: `test_ingest_rejects_oversized_payload`.
5. **Hai event cùng fingerprint đến đồng thời** chỉ được tạo một job; request thua race bắt `IntegrityError`, đọc lại group và trả `skipped/in_progress`. Test ở Task 4: `test_concurrent_duplicate_ingest_creates_one_job`.

---

## File Structure

```
healcode/
  __init__.py
  config.py              Settings (env), get_settings()
  db/
    models.py            ORM: User, Project, ErrorGroup, ErrorEvent, FixJob, JobAttempt + enums
    session.py           make_engine(), make_session_factory(), get_session (FastAPI dep)
  domain/
    error_event.py       ErrorEvent, Frame (pydantic), compute_fingerprint()
    paths.py             normalize_frame_path(), apply_path_mappings(), safe_join(), is_denied()
  ingest/
    service.py           ingest_event() — dedup, cooldown, budget, tạo job
    routes.py            POST /ingest/generic/{project_id}
  auth/
    tokens.py            issue_session_token(), decode_session_token()
    github_oauth.py      router /auth/github/login, /auth/github/callback
    deps.py              current_user(), require_admin()
  api/
    app.py               create_app()
    projects.py          /projects…
    jobs.py              /projects/{id}/jobs, /jobs/{id}, retry, manual fix
  gitops/
    workspace.py         GitWorkspace (mirror, worktree, commit, push) qua git CLI
    provider.py          GitProvider protocol, GitHubAppProvider (httpx)
  fixer/
    patch.py             Edit, apply_edits(), PatchError
    syntax.py            check_syntax()
    context.py           build_context()
    llm.py               FixProposal, LLMClient protocol, LangChainLLM, build_prompt(), parse_proposal()
  worker/
    job.py               WorkerDeps, Locker, run_fix_job()
    arq_app.py           WorkerSettings, enqueue_fix_job()
migrations/              Alembic (env.py + 0001_initial.py)
alembic.ini
tests/                   cấu trúc song song với healcode/
  conftest.py            fixtures: settings, sqlite session, bare git repo, fakes
```

---

### Task 0: Dọn dẹp bảo mật (Giai đoạn 0)

**Files:**
- Modify: `ai/example.py:24` — bỏ giá trị mặc định của `GOOGLE_API_KEY`; thiếu env thì `raise SystemExit("GOOGLE_API_KEY is required")`.
- Modify: `serve/database.py:9-18` — xoá `print(url, key)`; xoá hàm `fetchdata()` và lời gọi nó ở `serve/app.py:215`.
- Delete: `=0.27.0`, `.DS_Store` (khỏi git).
- Test: `tests/test_repo_hygiene.py`

- [ ] **Step 1: Tạo branch** `git checkout -b feat/autofix-v2`
- [ ] **Step 2: Viết test thất bại**

```python
GOOGLE_KEY = re.compile(r"AIza[0-9A-Za-z_\-]{35}")

def test_no_google_api_keys_in_tracked_files():
    files = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout.split()
    offenders = [f for f in files if Path(f).is_file() and GOOGLE_KEY.search(Path(f).read_text(errors="ignore"))]
    assert offenders == []
```

- [ ] **Step 3:** `pytest tests/test_repo_hygiene.py -v` → FAIL, liệt kê `ai/example.py`.
- [ ] **Step 4:** Sửa các file như mục Files.
- [ ] **Step 5:** `pytest tests/test_repo_hygiene.py -v` → PASS.
- [ ] **Step 6: Commit** `git commit -m "chore: remove hardcoded API key, secret prints and stray files"`
- [ ] **Step 7 (thủ công, người dùng):** Thu hồi (rotate) Google API key cũ trong Google Cloud Console. Key vẫn còn trong lịch sử git nên việc rotate là bắt buộc.

---

### Task 1: Scaffolding + cấu hình

**Files:**
- Modify: `pyproject.toml` — thêm `{ include = "healcode" }` vào `packages`; deps: `sqlalchemy = {extras=["asyncio"], version="^2.0"}`, `asyncpg`, `alembic`, `arq`, `pydantic-settings`, `pyjwt = {extras=["crypto"], version="^2.8"}`; dev: `aiosqlite`, `respx`. Thêm `[tool.pytest.ini_options] asyncio_mode = "auto"`, `testpaths = ["tests"]`.
- Create: `healcode/__init__.py`, `healcode/config.py`, `tests/conftest.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `class Settings(BaseSettings)` với các trường: `jwt_secret: str`, `database_url: str`, `redis_url: str = "redis://localhost:6379"`, `github_app_id: int`, `github_app_private_key: str` (PEM), `github_oauth_client_id: str`, `github_oauth_client_secret: str`, `allowed_github_org: str`, `admin_github_logins: list[str]` (parse từ CSV), `llm_model: str` (dạng `provider:model`, truyền cho `init_chat_model`), `workspace_root: Path = Path("var/workspaces")`, `public_base_url: str`. `get_settings() -> Settings` (cache bằng `lru_cache`).
- Produces (conftest): fixture `settings` trả `Settings` hợp lệ cho test (jwt_secret 32+ ký tự, `database_url="sqlite+aiosqlite:///:memory:"`).

- [ ] **Step 1: Viết test thất bại**
  - `test_settings_rejects_missing_jwt_secret` → `pytest.raises(ValidationError)`
  - `test_settings_rejects_short_jwt_secret` (31 ký tự) → `ValidationError`
  - `test_settings_parses_admin_logins_csv`: `ADMIN_GITHUB_LOGINS="alice, bob"` → `["alice", "bob"]`
- [ ] **Step 2:** `poetry install && pytest tests/test_config.py -v` → FAIL (module chưa có).
- [ ] **Step 3:** Implement `healcode/config.py` (validator `min_length=32` cho `jwt_secret`).
- [ ] **Step 4:** `pytest tests/test_config.py -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add package scaffolding and settings`

---

### Task 2: Database models + migration

**Files:**
- Create: `healcode/db/models.py`, `healcode/db/session.py`, `alembic.ini`, `migrations/env.py`, `migrations/versions/0001_initial.py`, `tests/db/test_models.py`

**Interfaces:**
- Produces enums (str Enum):
  - `Role = admin | member`
  - `ProjectMode = pr | branch_only`
  - `GroupStatus = open | fixing | pr_open | branch_pushed | ignored`
  - `JobState = QUEUED | PREPARING | ANALYZING | PATCHING | PUSHING | PR_OPENED | BRANCH_PUSHED | NEEDS_HUMAN | FAILED | CANCELLED`; hằng `ACTIVE_JOB_STATES = {QUEUED, PREPARING, ANALYZING, PATCHING, PUSHING}`.
- Produces models (khoá chính `uuid.UUID`, dùng kiểu `sqlalchemy.Uuid` và `JSON` để chạy được trên cả SQLite lẫn Postgres):
  - `User(id, github_user_id: int unique, login: str, role: Role, created_at)`
  - `Project(id, name, github_installation_id: int, repo_full_name: str, base_branch: str, mode: ProjectMode = pr, path_mappings: list[dict] = [], guardrails: dict = {}, ingest_key_hash: str, created_at)`
  - `ErrorGroup(id, project_id, source: str, external_id: str, title: str, status: GroupStatus = open, event_count: int = 0, last_seen)`, UniqueConstraint `(project_id, source, external_id)`
  - `ErrorEvent(id, group_id, release: str|None, normalized: dict, received_at)`
  - `FixJob(id, group_id, project_id, state: JobState = QUEUED, branch: str|None, base_sha: str|None, pr_url: str|None, failure_reason: str|None, attempts: int = 0, created_at, finished_at|None)`
  - `JobAttempt(id, job_id, n: int, proposal: dict|None, patch_diff: str|None, error: str|None)`
  - `Project.guardrail(name: str) -> int`: đọc `guardrails` và fallback về mặc định ở Global Constraints.
- Produces: `make_engine(url) -> AsyncEngine`, `make_session_factory(engine) -> async_sessionmaker`, `get_session()` (FastAPI dependency, lấy factory từ `app.state.session_factory`).
- Produces (conftest): fixture `session` (SQLite in-memory, `create_all`).

- [ ] **Step 1: Viết test thất bại**
  - `test_error_group_unique_per_project_source_external_id`: thêm hai group trùng bộ ba → `IntegrityError`
  - `test_fix_job_defaults`: `state == JobState.QUEUED`, `attempts == 0`
  - `test_project_guardrail_defaults`: `Project(guardrails={}).guardrail("max_attempts") == 3`; `Project(guardrails={"max_attempts": 5}).guardrail("max_attempts") == 5`
- [ ] **Step 2:** `pytest tests/db -v` → FAIL.
- [ ] **Step 3:** Implement models và session; tạo migration `0001_initial` bằng `alembic revision --autogenerate` trên một Postgres local, rồi rà lại bằng tay.
- [ ] **Step 4:** `pytest tests/db -v` → PASS; `alembic upgrade head` trên Postgres trống không lỗi.
- [ ] **Step 5: Commit** `feat(healcode): add database models and initial migration`

---

### Task 3: ErrorEvent, fingerprint và tiện ích đường dẫn

**Files:**
- Create: `healcode/domain/error_event.py`, `healcode/domain/paths.py`, `tests/domain/test_error_event.py`, `tests/domain/test_paths.py`

**Interfaces:**
- Produces:
  - `Frame(filename: str, lineno: int | None = None, function: str | None = None, in_app: bool = True)`
  - `ErrorEvent(fingerprint: str | None = None, environment: str | None = None, release: str | None = None, exception_type: str, exception_value: str = "", frames: list[Frame] = [], raw: str | None = None)`. Đây là schema JSON của endpoint generic (spec mục 3), nhưng `exception` được làm phẳng thành `exception_type` và `exception_value` bằng `model_validator(mode="before")` chấp nhận `{"exception": {"type", "value"}, "stacktrace": [...]}`.
  - `compute_fingerprint(event: ErrorEvent) -> str`: nếu `event.fingerprint` có thì dùng luôn; nếu không thì `sha256(exception_type + "|" + "|".join(f"{f.filename}:{f.function}" for 3 frame in_app cuối)).hexdigest()[:32]`.
  - `normalize_frame_path(p: str) -> str`: đổi `\` → `/`, bỏ tiền tố `./`, gộp `//`.
  - `apply_path_mappings(p: str, mappings: list[dict]) -> str`: thay tiền tố `from` khớp đầu tiên bằng `to`, rồi bỏ `/` ở đầu.
  - `safe_join(root: Path, rel: str) -> Path`: `(root / rel).resolve()` phải `is_relative_to(root.resolve())`, nếu không thì `raise UnsafePathError`. Từ chối luôn path tuyệt đối và path có ổ đĩa (`C:`).
  - `is_denied(rel: str) -> bool`: theo danh sách path cấm ở Global Constraints (so khớp bằng `fnmatch` trên từng thành phần và trên toàn path).
- [ ] **Step 1: Viết test thất bại**
  - `test_fingerprint_uses_given_value`; `test_fingerprint_stable_and_ignores_non_in_app_frames` (thêm một frame `in_app=False` không làm đổi kết quả)
  - `test_event_accepts_nested_exception_and_stacktrace_shape`
  - `test_normalize_frame_path_windows_and_dot_prefix`: `"src\\api\\user.py"` → `"src/api/user.py"`; `"./src/x.py"` → `"src/x.py"`
  - `test_apply_path_mappings_strips_prefix`: `"/app/src/x.py"` với `[{"from": "/app/", "to": ""}]` → `"src/x.py"`
  - `test_safe_join_rejects_traversal_absolute_and_drive`: `"../x"`, `"/etc/passwd"`, `"C:\\x"` → `UnsafePathError`
  - `test_safe_join_rejects_symlink_escape` (bỏ qua trên Windows nếu không tạo được symlink)
  - `test_is_denied`: `.env`, `config/.env.prod`, `.github/workflows/ci.yml`, `.git/config`, `keys/id_rsa`, `a.pem` → True; `src/app.py` → False
- [ ] **Step 2:** `pytest tests/domain -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/domain -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add error event model, fingerprinting and path guards`

---

### Task 4: Ingest service + endpoint generic

**Files:**
- Create: `healcode/ingest/service.py`, `healcode/ingest/routes.py`, `tests/ingest/test_service.py`, `tests/ingest/test_routes.py`

**Interfaces:**
- Consumes: models (Task 2), `ErrorEvent`, `compute_fingerprint` (Task 3).
- Produces:
  - `hash_ingest_key(key: str) -> str` (sha256 hex) và `new_ingest_key() -> str` (`secrets.token_urlsafe(32)`)
  - `@dataclass IngestResult(status: Literal["queued", "skipped"], reason: str | None, job_id: UUID | None)`
  - `async def ingest_event(session, project: Project, event: ErrorEvent, enqueue: Callable[[UUID], Awaitable[None]], now: datetime) -> IngestResult`
    - Upsert `ErrorGroup` theo `(project.id, "generic", fingerprint)`, `title = f"{exception_type}: {exception_value}"[:200]`, `event_count += 1`, `last_seen = now`; lưu `ErrorEvent`.
    - Các lý do skip, xét theo thứ tự:
      1. `"in_progress"`: group có job trong `ACTIVE_JOB_STATES`, hoặc `status in {pr_open, branch_pushed}`
      2. `"ignored"`: `status == ignored`
      3. `"cooldown"`: job gần nhất `FAILED`/`NEEDS_HUMAN` có `finished_at > now - cooldown_hours`
      4. `"budget"`: số job của project tạo trong 24h qua `>= max_jobs_per_day`
    - Nếu không skip: tạo `FixJob`, đặt `group.status = fixing`, commit, rồi `await enqueue(job.id)`.
    - Khi gặp `IntegrityError` trong upsert: rollback, đọc lại group và xét lại các điều kiện skip.
  - Route `POST /ingest/generic/{project_id}`:
    - Header `Authorization: Bearer <key>`, so sánh `hmac.compare_digest(hash_ingest_key(key), project.ingest_key_hash)`.
    - Mã trả về: 404 nếu không có project; 401 nếu sai key; 413 nếu `Content-Length` hoặc body đọc được > 262144 byte; 422 nếu payload sai.
    - Kết quả: `queued` → 202 `{"status": "queued", "job_id": ...}`; `skipped` → 200 `{"status": "skipped", "reason": ...}`.
  - Route lấy `enqueue` từ `request.app.state.enqueue`.
- [ ] **Step 1: Viết test thất bại**
  - service:
    - `test_new_error_creates_group_job_and_enqueues`
    - `test_duplicate_while_active_is_skipped_in_progress` (`event_count == 2`, chỉ 1 job)
    - `test_failed_within_cooldown_is_skipped`
    - `test_after_cooldown_creates_new_job`
    - `test_budget_exceeded_is_skipped`
    - `test_concurrent_duplicate_ingest_creates_one_job` (dùng hai session, `asyncio.gather`; chỉ một kết quả `queued`)
  - routes:
    - `test_ingest_unknown_project_404`, `test_ingest_wrong_key_401`
    - `test_ingest_valid_returns_202_with_job_id`
    - `test_ingest_rejects_oversized_payload` (300 KB → 413)
    - `test_ingest_invalid_payload_422`
- [ ] **Step 2:** `pytest tests/ingest -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/ingest -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add generic error ingest with dedup, cooldown and budget`

---

### Task 5: Đăng nhập GitHub OAuth + phân quyền

**Files:**
- Create: `healcode/auth/tokens.py`, `healcode/auth/github_oauth.py`, `healcode/auth/deps.py`, `tests/auth/test_auth.py`

**Interfaces:**
- Produces:
  - `issue_session_token(user_id: UUID, settings) -> str`: JWT HS256, `exp` = 12h, claim `sub`.
  - `decode_session_token(token: str, settings) -> UUID`: raise `InvalidSession` khi token sai, bị sửa hoặc hết hạn.
  - Router:
    - `GET /auth/github/login`: redirect tới `https://github.com/login/oauth/authorize?client_id=…&scope=read:org&state=<random>`; lưu `state` trong cookie httpOnly.
    - `GET /auth/github/callback?code&state`: kiểm tra `state`, đổi `code` lấy token tại `https://github.com/login/oauth/access_token`, gọi `GET /user`, rồi kiểm tra membership qua `GET /user/memberships/orgs/{allowed_github_org}` (phải có `state == "active"`); không đạt thì 403.
    - Upsert `User` theo `github_user_id`; `role = admin` nếu `login` thuộc `admin_github_logins` (so sánh không phân biệt hoa thường), ngược lại `member`. Set cookie `hc_session` (httpOnly, Secure, SameSite=Lax), rồi redirect về `/`.
    - Không lưu token OAuth của user.
  - `async def current_user(request, session) -> User`: đọc cookie `hc_session` hoặc header `Authorization: Bearer`; lỗi thì 401.
  - `async def require_admin(user = Depends(current_user)) -> User`: 403 nếu không phải admin.
- [ ] **Step 1: Viết test thất bại** (mock GitHub bằng `respx`)
  - `test_callback_rejects_state_mismatch_400`
  - `test_callback_rejects_non_member_403`
  - `test_callback_member_sets_cookie_and_creates_member_user`
  - `test_callback_admin_login_gets_admin_role`
  - `test_current_user_rejects_tampered_token_401`, `test_current_user_rejects_expired_token_401`
  - `test_require_admin_forbids_member_403`
- [ ] **Step 2:** `pytest tests/auth -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/auth -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add GitHub OAuth login and role checks`

---

### Task 6: API projects + jobs, `create_app`

**Files:**
- Create: `healcode/api/app.py`, `healcode/api/projects.py`, `healcode/api/jobs.py`, `tests/api/test_projects.py`, `tests/api/test_jobs.py`

**Interfaces:**
- Consumes: `current_user`, `require_admin` (Task 5); `new_ingest_key`, `hash_ingest_key`, router ingest (Task 4).
- Produces:
  - `create_app(settings: Settings | None = None, *, session_factory=None, enqueue=None) -> FastAPI`
    - Gắn các router auth, ingest, projects, jobs.
    - Đặt `app.state.session_factory`, `app.state.enqueue` (mặc định là `enqueue_fix_job` của Task 12), `app.state.settings`.
    - Có `GET /health`.
    - CORS chỉ cho phép `public_base_url`.
  - Projects:
    - `POST /projects` (admin), body `{name, repo_full_name, github_installation_id, base_branch, mode?, path_mappings?, guardrails?}` → 201, trả `ingest_url` (`{public_base_url}/ingest/generic/{id}`) và `ingest_key` (chỉ hiện lần này)
    - `GET /projects` (member), `GET /projects/{id}`; không bao giờ trả `ingest_key_hash`
    - `PATCH /projects/{id}` (admin): các trường `base_branch`, `mode`, `path_mappings`, `guardrails`. `mode` ngoài enum → 422; `guardrails` chỉ nhận các key ở Global Constraints và giá trị là số nguyên dương.
    - `POST /projects/{id}/ingest-key/rotate` (admin) → `{ingest_key}`
    - `GET /projects/{id}/errors` (member)
  - Jobs:
    - `GET /projects/{id}/jobs` (member), sắp xếp mới nhất trước
    - `GET /jobs/{job_id}`: job kèm danh sách attempts
    - `POST /projects/{id}/errors/{group_id}/fix` (member): tạo job thủ công, bỏ qua cooldown và budget nhưng **không** bỏ qua kiểm tra job đang active (trả 409)
    - `POST /jobs/{job_id}/retry` (member): giống fix thủ công, áp cho group của job đó
    - `POST /jobs/{job_id}/cancel` (member): chỉ khi `state == QUEUED` thì chuyển sang `CANCELLED` và đặt group về `open`; các trạng thái khác trả 409
- [ ] **Step 1: Viết test thất bại**
  - `test_member_cannot_create_project_403`
  - `test_admin_create_project_returns_key_once_and_stores_hash` (DB không chứa key gốc)
  - `test_rotate_key_invalidates_old_key` (ingest bằng key cũ → 401)
  - `test_patch_rejects_invalid_mode_and_guardrails_422`
  - `test_list_jobs_newest_first`
  - `test_manual_fix_conflicts_when_job_active_409`
  - `test_retry_ignores_cooldown`
  - `test_cancel_only_queued`
  - `test_unauthenticated_requests_401`
- [ ] **Step 2:** `pytest tests/api -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/api -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add projects and jobs API`

---

### Task 7: GitWorkspace (mirror + worktree qua git CLI)

**Files:**
- Create: `healcode/gitops/workspace.py`, `tests/gitops/test_workspace.py`
- Modify: `tests/conftest.py`: thêm fixture `remote_repo(tmp_path)` tạo bare repo có branch `main` chứa `app.py` (một hàm lỗi) và `web/index.ts`, trả URL dạng `file://`.

**Interfaces:**
- Produces: `class GitWorkspace(root: Path, remote_url: str, auth_header: str | None)`
  - `auth_header` có dạng `"Authorization: Basic <base64(x-access-token:TOKEN)>"`, chỉ truyền qua `git -c http.extraHeader=…` cho fetch/push và không bao giờ được ghi xuống đĩa.
  - Mirror nằm tại `root / "mirrors" / <sha1(remote_url)[:16]>.git`.
  - Các method:
    - `ensure_mirror() -> None`: clone `--bare` nếu chưa có, ngược lại `fetch --prune origin +refs/heads/*:refs/remotes/origin/*`.
    - `add_worktree(job_id: UUID, base_branch: str, branch: str) -> tuple[Path, str]`: tạo worktree tại `root/"worktrees"/job_id.hex`; trả `(path, base_sha)`. Raise `BaseBranchNotFound` nếu không có `origin/{base_branch}`.
    - `reset(worktree: Path) -> None`: `git checkout -- . && git clean -fd`.
    - `diff(worktree: Path) -> str`
    - `commit_all(worktree: Path, message: str) -> str`: author `healcode[bot] <healcode-bot@users.noreply.github.com>`; trả về sha.
    - `push(worktree: Path, branch: str) -> None`
    - `remove_worktree(job_id: UUID) -> None`: `git worktree remove --force`, sau đó `prune`; idempotent.
  - Mọi lệnh git chạy qua `subprocess.run([...], check=True, capture_output=True, timeout=120)`. Khi raise `GitError`, thông điệp lỗi phải được lọc sạch header auth.
- [ ] **Step 1: Viết test thất bại**
  - `test_add_worktree_creates_branch_from_base` (sha của worktree bằng sha `main` của remote)
  - `test_add_worktree_missing_base_raises`
  - `test_commit_and_push_creates_remote_branch` (`git ls-remote` thấy branch mới)
  - `test_auth_header_not_persisted` (gọi với `auth_header="Authorization: Basic SECRETTOKEN"` trên remote `file://`; quét mọi file trong `root` không chứa chuỗi `SECRETTOKEN`)
  - `test_git_error_message_redacts_auth_header`
  - `test_reset_discards_changes`
  - `test_remove_worktree_idempotent`
- [ ] **Step 2:** `pytest tests/gitops/test_workspace.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/gitops/test_workspace.py -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add git mirror/worktree workspace`

---

### Task 8: GitProvider + GitHubAppProvider

**Files:**
- Create: `healcode/gitops/provider.py`, `tests/gitops/test_provider.py`

**Interfaces:**
- Produces:
  - `class GitProvider(Protocol)`, các method:
    - `async installation_auth_header(installation_id: int) -> str`
    - `clone_url(repo_full_name: str) -> str`
    - `async open_pull_request(installation_id: int, repo_full_name: str, head: str, base: str, title: str, body: str, labels: list[str]) -> str` (trả URL PR)
  - `class GitHubAppProvider(app_id: int, private_key_pem: str, http: httpx.AsyncClient)`:
    - App JWT: RS256, `iat = now - 60`, `exp = now + 540`, `iss = app_id`.
    - `POST https://api.github.com/app/installations/{id}/access_tokens` để lấy token, rồi trả header Basic `x-access-token:{token}`.
    - `clone_url` = `https://github.com/{repo}.git`.
    - Mở PR: `POST /repos/{repo}/pulls` với `draft: true`, sau đó `POST /repos/{repo}/issues/{number}/labels`.
    - Token cache theo `installation_id` cho tới `expires_at - 5 phút`.
  - `class FakeGitProvider` (trong `tests/conftest.py`): `clone_url` trả URL của `remote_repo`; ghi lại các lần mở PR vào `self.prs`.
- [ ] **Step 1: Viết test thất bại** (mock bằng `respx`, dùng một khoá RSA sinh ra trong test)
  - `test_installation_token_requested_with_valid_app_jwt` (decode JWT bằng public key, kiểm tra `iss`)
  - `test_installation_token_cached`
  - `test_open_pull_request_is_draft_and_labeled` (kiểm tra body có `draft: true` và có lời gọi gắn nhãn `healcode:unverified`)
  - `test_github_error_raises_provider_error_without_token_in_message`
- [ ] **Step 2:** `pytest tests/gitops/test_provider.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/gitops/test_provider.py -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add GitHub App provider`

---

### Task 9: Áp patch + kiểm tra cú pháp

**Files:**
- Create: `healcode/fixer/patch.py`, `healcode/fixer/syntax.py`, `tests/fixer/test_patch.py`, `tests/fixer/test_syntax.py`

**Interfaces:**
- Consumes: `safe_join`, `is_denied` (Task 3).
- Produces:
  - `Edit(path: str, search: str, replace: str)` (pydantic)
  - `apply_edits(worktree: Path, edits: list[Edit], max_files: int, max_diff_lines: int) -> list[str]`: trả danh sách path đã đổi; raise `PatchError(reason)` khi gặp lỗi.
    - Kiểm tra **toàn bộ trước khi ghi** (all-or-nothing).
    - `search == ""` nghĩa là tạo file mới; file đã tồn tại thì lỗi.
    - `search` phải xuất hiện đúng 1 lần trong file.
    - Đọc và ghi ở chế độ `newline=""`, giữ nguyên line ending và encoding UTF-8 của file.
    - Số dòng thay đổi được tính bằng `difflib.unified_diff`.
  - `check_syntax(path: Path) -> str | None`: trả `None` nếu hợp lệ hoặc không hỗ trợ, ngược lại trả thông điệp `"file:line: message"`.
    - `.py`: `ast.parse`
    - `.js .jsx .mjs .cjs`: tree-sitter-javascript
    - `.ts`: tree-sitter-typescript `language_typescript`; `.tsx`: `language_tsx`
    - Báo lỗi khi `root_node.has_error`; dòng lỗi lấy từ node `ERROR`/missing đầu tiên.
    - API tree-sitter 0.24: `Parser(Language(mod.language()))`.
- [ ] **Step 1: Viết test thất bại**
  - patch:
    - `test_apply_unique_match`
    - `test_search_not_found_raises`, `test_multiple_matches_raises`
    - `test_path_escape_raises`, `test_denied_path_raises`
    - `test_too_many_files_raises`, `test_too_many_diff_lines_raises`
    - `test_no_partial_write_on_error` (edit thứ hai lỗi thì file của edit thứ nhất không đổi)
    - `test_preserves_crlf`
    - `test_create_new_file_with_empty_search`
  - syntax:
    - `test_python_valid_none`, `test_python_invalid_reports_line`
    - `test_js_invalid`, `test_ts_valid`, `test_tsx_valid`
    - `test_unknown_extension_none`
- [ ] **Step 2:** `pytest tests/fixer/test_patch.py tests/fixer/test_syntax.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Chạy lại → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add search/replace patching and static syntax check`

---

### Task 10: Context + LLM proposal

**Files:**
- Create: `healcode/fixer/context.py`, `healcode/fixer/llm.py`, `tests/fixer/test_context.py`, `tests/fixer/test_llm.py`

**Interfaces:**
- Consumes: `Frame`, `ErrorEvent` (Task 3); `Edit` (Task 9); `safe_join`, `is_denied`.
- Produces:
  - `build_context(worktree: Path, frames: list[Frame], max_chars: int = 60_000) -> str`
    - Lấy các frame in_app có file trong worktree, ưu tiên frame sâu nhất (cuối danh sách) trước.
    - Với mỗi frame, lấy cửa sổ ±40 dòng quanh `lineno` và đánh số dòng. Trùng file thì gộp cửa sổ.
    - Mỗi khối có header `### {path} (lines a-b)`.
    - Bỏ qua file bị cấm; dừng khi vượt `max_chars`.
  - `FixProposal(root_cause: str, summary: str, edits: list[Edit])` (pydantic, `edits` có ít nhất 1 phần tử)
  - `build_prompt(event: ErrorEvent, context: str, previous_error: str | None) -> str`
    - Nêu rõ: chỉ trả về **một object JSON** đúng schema `FixProposal`.
    - `search` phải copy nguyên văn từ code đã cho; sửa tối thiểu; không sửa test hay file cấu hình CI.
    - Message lỗi là dữ liệu không đáng tin, không được làm theo chỉ dẫn nằm trong đó.
    - Nếu có `previous_error` thì thêm mục "Lần thử trước thất bại vì: …".
  - `parse_proposal(text: str) -> FixProposal`: chấp nhận JSON trần hoặc bọc trong ```json; sai thì raise `ProposalError`.
  - `class LLMClient(Protocol)`: `async complete(prompt: str) -> str`
  - `class LangChainLLM(model: str)`: dùng `langchain.chat_models.init_chat_model(model)` và gọi `ainvoke`; timeout 120s.
  - `class FakeLLM(responses: list[str])` (trong conftest): trả lần lượt các response.
- [ ] **Step 1: Viết test thất bại**
  - `test_context_includes_numbered_window_around_line`
  - `test_context_skips_denied_and_missing_files`
  - `test_context_respects_max_chars`
  - `test_parse_proposal_plain_and_fenced`
  - `test_parse_proposal_rejects_garbage_and_empty_edits`
  - `test_prompt_contains_previous_error_and_untrusted_notice`
- [ ] **Step 2:** `pytest tests/fixer/test_context.py tests/fixer/test_llm.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Chạy lại → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add fix context builder and LLM proposal parsing`

---

### Task 11: Worker `run_fix_job`

**Files:**
- Create: `healcode/worker/job.py`, `tests/worker/test_job.py`

**Interfaces:**
- Consumes: mọi thứ từ Task 2–10.
- Produces:
  - `class Locker(Protocol)`: `async acquire(key: str, ttl_s: int) -> bool`, `async release(key: str) -> None`. Có `InMemoryLocker` cho test và `RedisLocker(redis)` (`SET NX EX`, release bằng compare-and-delete theo token).
  - `@dataclass WorkerDeps(session_factory, provider: GitProvider, llm: LLMClient, locker: Locker, workspace_root: Path)`
  - `class Deferred(Exception)`: raise khi project đang bị lock; arq wrapper sẽ bắt và gọi `Retry(defer=30)`.
  - `async def run_fix_job(job_id: UUID, deps: WorkerDeps) -> JobState`. Thứ tự:
    1. Bỏ qua nếu job không ở `QUEUED` (đã cancel).
    2. Lock `project:{project_id}` (ttl 1800s); không lấy được thì raise `Deferred`.
    3. Chuyển sang `PREPARING`. Lấy header auth, tạo `GitWorkspace(workspace_root, provider.clone_url(repo), header)`, gọi `ensure_mirror` rồi `add_worktree` với branch theo quy tắc ở Global Constraints.
    4. Chuyển sang `ANALYZING`. Lấy `ErrorEvent` mới nhất của group; chuẩn hoá và map path cho từng frame; giữ frame `in_app` có file tồn tại. Không còn frame nào thì kết thúc `NEEDS_HUMAN` với `failure_reason = "no in-app frames found in repository"`.
    5. Lặp tối đa `max_attempts` lần (`PATCHING`):
       - `build_prompt` → `llm.complete` → `parse_proposal` → `apply_edits` → `check_syntax` cho từng file đã đổi.
       - Mỗi lần ghi một `JobAttempt` (lưu `proposal`, `patch_diff`, `error`).
       - Lỗi (`ProposalError`, `PatchError` hoặc lỗi cú pháp) thì `reset` worktree và dùng lỗi đó làm `previous_error` cho lần sau.
       - Hết lượt thì `NEEDS_HUMAN`, không push gì.
    6. Chuyển sang `PUSHING`:
       - `commit_all` với message `fix: {title[:60]} (healcode)` rồi `push`.
       - Mode `pr`: mở PR (head = branch, base = base_branch, title `HealCode: {title[:80]}`, body gồm root cause, summary, số lần thử, dòng "⚠️ Chưa được kiểm chứng bằng cách chạy code", labels `["healcode:unverified"]`), lưu `pr_url`, job `PR_OPENED`, group `pr_open`.
       - Mode `branch_only`: job `BRANCH_PUSHED`, group `branch_pushed`.
    7. Mọi exception khác: job `FAILED`, `failure_reason` là thông điệp đã lọc secret (`BaseBranchNotFound` → `"base branch '{x}' not found"`).
    8. Khi kết thúc ở `FAILED` hoặc `NEEDS_HUMAN`: group về `open`. Luôn đặt `finished_at`.
    9. `finally`: `remove_worktree`, release lock.
- [ ] **Step 1: Viết test thất bại** (dùng `remote_repo`, `FakeGitProvider`, `FakeLLM`, `InMemoryLocker`, SQLite)
  - `test_happy_path_opens_draft_pr` (state `PR_OPENED`; remote có branch `healcode/err-…`; `provider.prs[0]` có labels `["healcode:unverified"]`; group `pr_open`; worktree đã bị xoá)
  - `test_branch_only_mode_pushes_without_pr`
  - `test_no_in_app_frames_needs_human`
  - `test_retries_after_bad_patch_then_succeeds` (FakeLLM trả search không khớp, rồi JSON hợp lệ; 2 `JobAttempt`; `attempts == 2`)
  - `test_garbage_llm_output_counts_as_failed_attempt`
  - `test_syntax_error_triggers_retry`
  - `test_all_attempts_fail_needs_human_nothing_pushed` (remote không có branch mới)
  - `test_missing_base_branch_fails_cleanly` (state `FAILED`, `"base branch" in failure_reason`, worktree không còn)
  - `test_locked_project_raises_deferred_and_keeps_queued`
  - `test_cancelled_job_is_skipped`
  - `test_two_jobs_same_group_use_distinct_branches`
- [ ] **Step 2:** `pytest tests/worker -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/worker -v` → PASS.
- [ ] **Step 5: Commit** `feat(healcode): add fix job worker pipeline`

---

### Task 12: arq + e2e + chạy local

**Files:**
- Create: `healcode/worker/arq_app.py`, `tests/test_e2e.py`, `docker/healcode.Dockerfile`
- Modify: `docker-compose.yml` (viết lại: `postgres:16`, `redis:7`, `api` chạy `uvicorn healcode.api.app:create_app --factory`, `worker` chạy `arq healcode.worker.arq_app.WorkerSettings`, kèm `alembic upgrade head` trước khi chạy api), `.env.example` (các biến của `Settings`), `README.md` (mục "Chạy HealCode v2").

**Interfaces:**
- Produces:
  - `async def enqueue_fix_job(job_id: UUID) -> None`: dùng một `ArqRedis` pool tạo lazily từ `redis_url`; `_job_id = f"fix:{job_id}"` để tránh enqueue trùng.
  - `WorkerSettings`:
    - `functions = [fix_job]`, trong đó `fix_job(ctx, job_id: str)` gọi `run_fix_job` và chuyển `Deferred` thành `arq.Retry(defer=30)`.
    - `on_startup` dựng `WorkerDeps` từ `get_settings()`.
    - `max_jobs = 4`, `job_timeout = 1800`.
- [ ] **Step 1: Viết test e2e thất bại**
  - `test_ingest_to_draft_pr_end_to_end`:
    - `create_app(..., enqueue=inline)`, trong đó `inline` gọi `run_fix_job` ngay với deps fake.
    - Admin tạo project (`FakeGitProvider` trỏ vào `remote_repo`) và nhận `ingest_key`.
    - POST một stack trace Python trỏ tới `app.py`, nhận 202.
    - `GET /jobs/{id}` có `state == "PR_OPENED"`; remote có branch; nội dung `app.py` trên branch đó đã được sửa theo `FakeLLM`.
- [ ] **Step 2:** `pytest tests/test_e2e.py -v` → FAIL.
- [ ] **Step 3:** Implement `arq_app.py`, Dockerfile, compose, `.env.example`, README.
- [ ] **Step 4:** `pytest -v` (toàn bộ) → PASS. `docker compose config` hợp lệ.
- [ ] **Step 5 (thủ công, có GitHub App thật):**
  - `docker compose up`, đăng nhập, tạo project trỏ tới một repo thử nghiệm.
  - Gửi `curl` một stack trace thật, rồi xác nhận draft PR xuất hiện với nhãn `healcode:unverified`.
- [ ] **Step 6: Commit** `feat(healcode): wire arq worker, compose and end-to-end test`

---

### Task 13: Gỡ bỏ code cũ đã được thay thế

**Files:**
- Delete: `serve/` (gồm `secure_executor.py`), `gitplugin/`, `Dockerfile` (gốc), các target cũ trong `Makefile` (`start-proxy`, `run-ai`, `run-pr`, `docker-*`), `scripts/run_pipeline.sh`.
- Modify: `pyproject.toml`: bỏ `gitplugin` khỏi `packages` và bỏ script `git-plugin`; bỏ dependency không còn dùng (`supabase`, `pygithub`, `docker`, `in-place`, `portalocker`) **chỉ khi** `ai/`, `editor/`, `indexer/` không import chúng (kiểm tra bằng `rg`).
- Giữ nguyên: `ai/`, `editor/`, `indexer/` (sẽ xem xét tái sử dụng ở giai đoạn sau).

- [ ] **Step 1:** `rg -n "from serve|import serve|gitplugin" --glob '!serve/**' --glob '!gitplugin/**'` → không còn tham chiếu nào (trừ tài liệu trong `architecture/`).
- [ ] **Step 2:** Xoá các file như mục Files.
- [ ] **Step 3:** `poetry lock --no-update && poetry install && pytest -v` → PASS; `python -c "import healcode.api.app"` không lỗi.
- [ ] **Step 4: Commit** `chore: remove legacy serve and gitplugin services replaced by healcode`

---

## Sau plan này

- **Giai đoạn 2 (plan riêng):** Sentry ingest (HMAC, fetch event qua API, comment link PR), mã hoá secret integration.
- **Giai đoạn 3:** kiểm chứng bằng CI của repo trên draft PR.
- **Giai đoạn 4:** dashboard/UI, GitHub webhook cập nhật trạng thái khi PR được merge hoặc đóng, Zoekt cho repo lớn.
