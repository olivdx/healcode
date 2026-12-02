# Kết nối GitHub + UI quản trị — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Admin cài HealCode chỉ qua web. Các bước: tạo GitHub App bằng manifest, cài app vào repo, đăng nhập bằng GitHub App. Sau đó quản lý project, lỗi và job trên UI server-rendered.

**Architecture:**
- Cấu hình GitHub App lưu mã hoá trong DB. `ConfiguredGitHubProvider` đọc cấu hình lúc chạy cho cả API lẫn worker.
- UI là router FastAPI dưới `/app`, render Jinja2 và cập nhật từng phần bằng HTMX. UI gọi thẳng các service/DB có sẵn, không gọi HTTP sang JSON API.

**Tech Stack:** FastAPI, Jinja2, HTMX 2 + Pico CSS (vendored), SQLAlchemy/Alembic, cryptography (Fernet), httpx + respx, pytest.

**Spec:** [architecture/connect-github-and-admin-ui.md](../../../architecture/connect-github-and-admin-ui.md). Đọc kèm [autofix-v2-architecture.md](../../../architecture/autofix-v2-architecture.md) để có bối cảnh.

## Global Constraints

- Single-tenant; vai trò `admin` | `member`. App GitHub thuộc org `ALLOWED_GITHUB_ORG`.
- `SECRETS_KEY` bắt buộc, là Fernet key hợp lệ; thiếu hoặc sai thì app không khởi động. `SETUP_TOKEN` tuỳ chọn, nếu có thì ≥ 32 ký tự. Không có `SETUP_TOKEN` thì `/setup` trả 404.
- `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` trở thành **tuỳ chọn**. Thứ tự lấy cấu hình: DB trước, rồi env (chỉ khi env có đủ cả 4 biến), không có thì coi là chưa cấu hình.
- Quyền trong manifest, giữ nguyên văn: `contents: write`, `pull_requests: write`, `issues: write`, `metadata: read`, `members: read`. Không khai báo webhook (`hook_attributes`). App `public: false`.
- Secret (client secret, private key, webhook secret) không bao giờ xuất hiện trong HTML, log, JSON response hay exception message.
- UI nằm dưới `/app`. `/` redirect về `/app`. Truy cập UI khi chưa đăng nhập thì redirect `/app/login`.
- Jinja autoescape bật. Cấm `|safe` trên dữ liệu không do HealCode sinh. Mọi response UI có header `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'`; HTMX phải chạy được dưới CSP này (`htmx.config.includeIndicatorStyles = false` qua `<meta name="htmx-config">`, không dùng inline script hay style).
- CSRF: mọi request không phải GET mà xác thực bằng cookie (cả UI lẫn JSON API) phải có token khớp, gửi qua form field `csrf_token` hoặc header `X-CSRF-Token`. Request xác thực bằng Bearer thì miễn. Token là `hmac_sha256(jwt_secret, "csrf:" + session_token)` dạng hex.
- Static assets vendored, ghim đúng phiên bản: `htmx.org@2.0.4` (`htmx.min.js`) và `@picocss/pico@2.0.6` (`pico.min.css`).
- Không dùng `print`. Tất cả commit kết thúc bằng `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Làm trên branch hiện tại `feat/autofix-v2`, hoặc branch con nếu người dùng yêu cầu.

## Review Focus

1. **`/setup` sau khi đã có app** phải trả 404 kể cả khi có token đúng, để không ai ghi đè cấu hình. Test ở Task 3: `test_setup_disabled_once_configured`.
2. **`/github/installed` với installation_id giả hoặc của app khác**: GitHub trả 404 khi xác minh bằng app JWT, nên không được lưu gì và phải trả 400. Test ở Task 3: `test_installed_rejects_unverified_installation`.
3. **Tạo project với repo không thuộc installation** (sửa form bằng tay) phải trả 400 và không tạo gì. Test ở Task 7: `test_create_project_rejects_repo_outside_installation`.
4. **Nội dung lỗi hoặc diff chứa `<script>`** phải hiển thị dạng text đã escape. Test ở Task 8 và 9: `test_error_title_is_escaped`, `test_diff_is_escaped`.
5. **POST UI không có hoặc sai CSRF token** phải trả 403 và không đổi gì. Test ở Task 6: `test_ui_post_without_csrf_403`. Ngoài ra, JSON API gọi bằng cookie mà thiếu `X-CSRF-Token` cũng trả 403: `test_cookie_api_post_requires_csrf`.

---

## File Structure

```
healcode/
  secrets.py                 SecretBox (Fernet), load from settings
  github_app/
    __init__.py
    config.py                AppConfig dataclass, load/save/resolve_app_config()
    manifest.py              build_manifest(), convert_manifest_code()
    provider.py              ConfiguredGitHubProvider (lazy GitProvider)
    routes.py                /setup, /setup/github/callback, /github/installed, /github/installations*
  web/
    __init__.py
    templating.py            Jinja env, render(), csrf_token_for()
    csrf.py                  verify_csrf dependency + cookie-auth API guard
    deps.py                  ui_user / ui_admin (redirect on unauthenticated)
    routes.py                /, /app, /app/login, /app/projects/*, /app/jobs/*, /app/github
    templates/               base.html, login.html, setup*.html, dashboard.html, project_new.html,
                             project_detail.html, job_detail.html, github.html, partials/*.html
    static/                  htmx.min.js, pico.min.css, app.css
  db/models.py               + GitHubAppRecord, GitHubInstallation
  gitops/provider.py         + get_installation, list_installations, list_installation_repos, list_branches
  api/errors_actions.py      ignore / reopen endpoints
migrations/versions/0002_github_app.py
tests/... song song
```

---

### Task 1: Secrets, settings, models + migration 0002

**Files:**
- Create: `healcode/secrets.py`, `migrations/versions/0002_github_app.py`, `tests/test_secrets.py`
- Modify:
  - `healcode/config.py`: thêm `secrets_key: str` (validator kiểm tra Fernet hợp lệ) và `setup_token: str | None = None` (nếu có thì ≥ 32). Bốn trường GitHub đổi thành `X | None = None`.
  - `healcode/db/models.py`, `tests/conftest.py` (fixture `settings` thêm `secrets_key=Fernet.generate_key().decode()`), `tests/test_config.py`.

**Interfaces:**
- Produces:
  - `class SecretBox(key: str)` với `encrypt(plain: str) -> bytes` và `decrypt(token: bytes) -> str`. Token sai thì raise `SecretError`; message không chứa dữ liệu.
  - `GitHubAppRecord`, bảng `github_app`: `id: int` (pk, mặc định 1, có `CheckConstraint id = 1`), `app_id: BigInteger`, `slug: String(255)`, `owner_login: String(255)`, `client_id: String(255)`, `client_secret_enc: LargeBinary`, `private_key_enc: LargeBinary`, `webhook_secret_enc: LargeBinary | None`, `created_at`.
  - `GitHubInstallation`, bảng `github_installations`: `id: BigInteger` (pk, không autoincrement), `account_login: String(255)`, `account_type: String(32)`, `suspended: bool = False`, `created_at`, `updated_at`.
- [ ] Viết test thất bại:
  - `test_secretbox_roundtrip`, `test_secretbox_wrong_key_raises_without_leaking`
  - `test_settings_requires_valid_secrets_key`, `test_settings_github_fields_optional`, `test_setup_token_min_length`
  - `test_github_app_single_row` (thêm dòng `id=2` thì lỗi), `test_migration_matches_models` (test có sẵn, phải vẫn pass)
- [ ] Chạy `poetry run pytest tests/test_secrets.py tests/test_config.py tests/db -v` → FAIL.
- [ ] Implement. Migration `0002` viết tay và có `down_revision = "<id của 0001>"`.
- [ ] Chạy lại cùng lệnh → PASS. Chạy toàn bộ suite một lần.
- [ ] Commit `feat(healcode): add secret box, github app tables and optional app settings`

---

### Task 2: Cấu hình app + các lời gọi GitHub mới

**Files:**
- Create: `healcode/github_app/__init__.py`, `healcode/github_app/config.py`, `healcode/github_app/provider.py`, `tests/github_app/test_config.py`, `tests/github_app/test_configured_provider.py`
- Modify: `healcode/gitops/provider.py`, `tests/gitops/test_provider.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) AppConfig(app_id: int, slug: str | None, owner_login: str | None, client_id: str, client_secret: str, private_key_pem: str)`. `__repr__` không in secret.
  - `async def save_app_config(session, box: SecretBox, cfg: AppConfig, webhook_secret: str | None) -> None`: upsert dòng id=1.
  - `async def resolve_app_config(session, settings, box) -> AppConfig | None`: DB trước, sau đó env khi env có đủ 4 trường, không có thì `None`.
  - `GitHubAppProvider` thêm:
    - `async get_installation(installation_id) -> dict`: `GET /app/installations/{id}` bằng app JWT; 404 thì raise `ProviderError(404, ...)`.
    - `async list_installations() -> list[dict]`
    - `async list_installation_repos(installation_id) -> list[str]`: trả `full_name`, phân trang `per_page=100`, theo header `Link`.
    - `async list_branches(installation_id, repo_full_name) -> list[str]`: phân trang, tối đa 1000.
  - `class ConfiguredGitHubProvider(session_factory, settings, http, *, now=None)`: cài đặt `GitProvider` và có thêm 4 method trên. Lần gọi đầu resolve cấu hình (DB → env), dựng `GitHubAppProvider` và cache. Chưa cấu hình thì raise `ProviderError(None, "github app not configured")`. Có `invalidate()` để bỏ cache sau khi setup.
- [ ] Viết test thất bại:
  - `test_resolve_prefers_db_over_env`, `test_resolve_env_fallback_requires_all_four`, `test_resolve_none_when_unconfigured`
  - `test_app_config_repr_hides_secrets`
  - `test_list_installation_repos_paginates`, `test_list_branches_paginates_and_caps`, `test_get_installation_404_raises`
  - `test_configured_provider_unconfigured_raises`, `test_configured_provider_caches_and_invalidate_reloads`
- [ ] Chạy `poetry run pytest tests/github_app tests/gitops/test_provider.py -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite.
- [ ] Commit `feat(healcode): resolve github app config at runtime and add installation/repo listing`

---

### Task 3: Luồng setup (manifest) + ghi nhận installation

**Files:**
- Create: `healcode/github_app/manifest.py`, `healcode/github_app/routes.py`, `healcode/web/templates/setup.html`, `healcode/web/templates/setup_done.html`, `tests/github_app/test_setup_routes.py`
- Modify: `healcode/api/app.py` (mount router; `app.state.github = ConfiguredGitHubProvider(...)`; `app.state.secret_box`)

Task này tạo template tối giản. Task 6 sẽ cho chúng kế thừa `base.html`.

**Interfaces:**
- Consumes: `SecretBox`, `save_app_config`, `resolve_app_config`, `ConfiguredGitHubProvider` (Task 1–2).
- Produces:
  - `build_manifest(settings) -> dict`. Tên app: `f"HealCode {settings.allowed_github_org}"[:34]`. Các URL theo spec §2; quyền đúng như Global Constraints.
  - `async def convert_manifest_code(http, code) -> tuple[AppConfig, str | None]`: `POST https://api.github.com/app-manifests/{code}/conversions`, trả `(cfg, webhook_secret)`. Lỗi thì raise `ProviderError`.
  - Routes:
    - `GET /setup`: 404 nếu đã cấu hình hoặc không có `setup_token`. Nếu chưa có cookie `hc_setup` thì hiện form nhập token. Nếu đã có thì hiện form manifest: POST tới `https://github.com/organizations/{org}/settings/apps/new?state=<state>`, field ẩn `manifest` là JSON; `state` lưu trong cookie `hc_setup_state` (10 phút).
    - `POST /setup/token`: so sánh token bằng constant-time. Đúng thì set cookie `hc_setup` (JWT HS256, claim `purpose="setup"`, sống 30 phút) và redirect về `/setup`; sai thì trả 403.
    - `GET /setup/github/callback?code&state`: cần cookie `hc_setup` và state khớp, đồng thời app chưa được cấu hình. Gọi `convert_manifest_code`, rồi `save_app_config`, rồi `app.state.github.invalidate()`, cuối cùng redirect `https://github.com/apps/{slug}/installations/new`.
    - `GET /github/installed?installation_id&setup_action`: cần phiên admin hoặc cookie `hc_setup`. Xác minh bằng `get_installation`; lỗi thì 400. Upsert `GitHubInstallation`. Nếu đang trong luồng setup thì hiện `setup_done.html` (link tới `/app/login`), còn không thì redirect `/app/github`.
    - `GET /github/installations` (admin, JSON), `POST /github/installations/sync` (admin; upsert từ `list_installations`, đánh dấu installation đã biến mất là `suspended=True`), `GET /github/installations/{id}/repos` (admin), `GET /github/installations/{id}/repos/{owner}/{repo}/branches` (admin).
- [ ] Viết test thất bại (dùng respx cho GitHub):
  - `test_setup_404_without_setup_token_configured`, `test_setup_token_wrong_403`, `test_setup_token_sets_cookie_and_shows_manifest_form`
  - `test_manifest_contains_exact_permissions_and_urls`
  - `test_callback_state_mismatch_400`, `test_callback_saves_encrypted_config_and_redirects_to_install` (DB không chứa secret ở dạng plain)
  - `test_setup_disabled_once_configured`
  - `test_installed_rejects_unverified_installation`, `test_installed_records_installation`, `test_installed_requires_admin_or_setup_cookie`
  - `test_sync_marks_missing_installations_suspended`, `test_repos_and_branches_admin_only`
- [ ] Chạy `poetry run pytest tests/github_app/test_setup_routes.py -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite.
- [ ] Commit `feat(healcode): web setup flow via github app manifest and installation tracking`

---

### Task 4: Đăng nhập bằng GitHub App

**Files:**
- Modify: `healcode/auth/github_oauth.py`, `healcode/api/app.py` (thêm `GET /` → 307 `/app`), `tests/auth/test_auth.py`

**Interfaces:**
- Consumes: `resolve_app_config` (Task 2).
- Produces:
  - `login` và `callback` lấy `client_id`/`client_secret` từ `resolve_app_config`. Nếu `None` thì `/auth/github/login` trả 503, kèm HTML ngắn "GitHub App chưa được cấu hình — mở /setup".
  - Bỏ `scope=read:org` vì GitHub App không dùng scope; giữ nguyên kiểm tra membership.
  - Callback redirect về `/app` thay vì `/`.
- [ ] Viết test thất bại:
  - `test_login_uses_db_app_client_id`, `test_login_503_when_unconfigured`, `test_callback_redirects_to_app`
  - Các test auth cũ phải vẫn pass khi cấu hình lấy từ env.
- [ ] Chạy `poetry run pytest tests/auth -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite.
- [ ] Commit `feat(healcode): log in with the github app's client credentials`

---

### Task 5: Bỏ qua / mở lại nhóm lỗi

**Files:**
- Create: `healcode/api/errors_actions.py`, `tests/api/test_error_actions.py`
- Modify: `healcode/api/app.py`

**Interfaces:**
- Produces:
  - `async def set_group_status(session, project_id, group_id, action: Literal["ignore", "reopen"]) -> ErrorGroup`
    - 404 khi không có group hoặc group không thuộc project.
    - 409 khi group có job đang chạy (`ACTIVE_JOB_STATES`).
    - `ignore`: chỉ từ `open` (từ trạng thái khác thì 409).
    - `reopen`: từ `ignored`, `pr_open` hoặc `branch_pushed`.
    - Cập nhật bằng UPDATE có điều kiện trên trạng thái hiện tại; rowcount 0 thì 409.
  - Routes `POST /projects/{id}/errors/{gid}/ignore|reopen` (member), trả `group_json`.
- [ ] Viết test thất bại:
  - `test_ignore_open_group`, `test_ignore_conflicts_when_active_job`
  - `test_reopen_pr_open_group_then_ingest_queues_again`, `test_reopen_from_open_409`, `test_group_of_other_project_404`
- [ ] Chạy `poetry run pytest tests/api/test_error_actions.py -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite.
- [ ] Commit `feat(healcode): ignore and reopen error groups`

---

### Task 6: Nền tảng web (templating, static, auth UI, CSRF, CSP)

**Files:**
- Create:
  - `healcode/web/__init__.py`, `healcode/web/templating.py`, `healcode/web/csrf.py`, `healcode/web/deps.py`, `healcode/web/routes.py`
  - templates `base.html`, `login.html`, `error.html`
  - static `htmx.min.js`, `pico.min.css`, `app.css`
  - `tests/web/test_foundation.py`
- Modify: `pyproject.toml` (thêm `jinja2`), `healcode/api/app.py` (mount `StaticFiles` tại `/static`, router web, middleware CSP, guard CSRF cho API), Task 3 templates (kế thừa `base.html`), `.dockerignore` không loại `healcode/web/static`.

**Interfaces:**
- Produces:
  - `render(request, name, **ctx) -> HTMLResponse`: luôn đưa vào context `user`, `csrf_token`, `request`.
  - `csrf_token_for(session_token: str, settings) -> str`.
  - `async def verify_csrf(request)`: đọc token từ form `csrf_token` hoặc header `X-CSRF-Token`; sai thì 403.
  - Middleware `CookieApiCsrfMiddleware`: với method không phải GET/HEAD/OPTIONS, khi request có cookie `hc_session` và **không** có header `Authorization: Bearer`, thì bắt buộc `X-CSRF-Token` khớp. Áp cho mọi path trừ `/ingest/` (xác thực bằng ingest key), `/auth/github/callback` và `/setup/*` (đã có state riêng). Thiếu hoặc sai thì 403.
  - `ui_user(request, session) -> User`: chưa đăng nhập hoặc phiên sai thì raise `UiRedirect("/app/login")`; app có exception handler trả 303.
  - `ui_admin(user=Depends(ui_user))`: không phải admin thì render `error.html` với status 403.
  - `GET /app/login` hiện nút "Đăng nhập với GitHub" tới `/auth/github/login`, hoặc trang 503 khi chưa cấu hình. `POST /app/logout` xoá cookie (có CSRF).
  - `base.html`: nav (Project, GitHub — chỉ admin, Đăng xuất), `<meta name="htmx-config" content='{"includeIndicatorStyles":false}'>`, `hx-headers` trên `<body>` mang `X-CSRF-Token`, chỉ tải script và style từ `/static`.
- Tải static đúng phiên bản: `https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js`, `https://unpkg.com/@picocss/pico@2.0.6/css/pico.min.css`. Ghi sha256 của hai file vào `healcode/web/static/VERSIONS.txt`.
- [ ] Viết test thất bại:
  - `test_root_redirects_to_app`, `test_app_unauthenticated_redirects_to_login`
  - `test_csp_header_on_ui`, `test_static_served`
  - `test_ui_post_without_csrf_403`, `test_cookie_api_post_requires_csrf`, `test_bearer_api_post_needs_no_csrf`, `test_ingest_not_subject_to_csrf`
  - `test_logout_clears_cookie`
- [ ] Chạy `poetry run pytest tests/web/test_foundation.py -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite: các test API cũ dùng cookie mà fail vì CSRF thì sửa test cho gửi header, không nới lỏng middleware.
- [ ] Commit `feat(healcode): server-rendered web foundation with csrf and csp`

---

### Task 7: Dashboard + wizard tạo project

**Files:**
- Create: templates `dashboard.html`, `project_new.html`, `partials/repo_select.html`, `partials/branch_select.html`, `partials/ingest_key.html`, `tests/web/test_projects_ui.py`
- Modify: `healcode/web/routes.py`, `healcode/api/projects.py` (tách `create_project_record(session, data) -> tuple[Project, str]` để JSON API và UI dùng chung)

**Interfaces:**
- Consumes: `ConfiguredGitHubProvider.list_installation_repos/list_branches` (Task 2), `GitHubInstallation`.
- Produces:
  - `GET /app`: bảng project gồm tên, repo, base branch, mode, số nhóm lỗi `open`, job gần nhất. Admin thấy nút "Tạo project".
  - `GET /app/projects/new` (admin): select installation (`suspended` = false).
    - `hx-get /app/partials/repos?installation_id=` → `repo_select.html`
    - `hx-get /app/partials/branches?installation_id=&repo=` → `branch_select.html` (mặc định chọn `main` nếu có)
    - Không có installation thì hiện link "Cài GitHub App" → `https://github.com/apps/{slug}/installations/new`.
  - `POST /app/projects` (admin, CSRF):
    - Kiểm tra lại repo nằm trong `list_installation_repos(installation_id)`; nếu không thì trả 400 và render lại form kèm thông báo.
    - Nếu hợp lệ thì tạo project và render trang hiện ingest URL, ingest key (một lần) và ví dụ `curl`.
- [ ] Viết test thất bại:
  - `test_dashboard_lists_projects`, `test_member_cannot_open_new_project_page`
  - `test_repo_partial_lists_installation_repos`, `test_branch_partial_defaults_main`
  - `test_create_project_shows_key_once` (mở lại trang project thì không thấy key)
  - `test_create_project_rejects_repo_outside_installation`, `test_no_installation_shows_install_link`
- [ ] Chạy `poetry run pytest tests/web/test_projects_ui.py -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite.
- [ ] Commit `feat(healcode): dashboard and project creation wizard`

---

### Task 8: Trang chi tiết project

**Files:**
- Create: templates `project_detail.html`, `partials/error_row.html`, `partials/job_rows.html`, `tests/web/test_project_detail_ui.py`
- Modify: `healcode/web/routes.py`

**Interfaces:**
- Consumes: `set_group_status` (Task 5), `start_fix_job` / `JobConflictError` / `EnqueueError` (`healcode/ingest/service.py`), `create_project_record` và logic PATCH/rotate có sẵn trong `healcode/api/projects.py`. Tách thành hàm dùng chung nếu cần; không được lặp logic validate.
- Produces:
  - `GET /app/projects/{id}`:
    - Thông tin và form cấu hình: base_branch, mode, guardrails; path_mappings nhập dạng textarea mỗi dòng `from => to`. Admin mới sửa được.
    - Ingest URL; nút "Xoay key" (admin, có confirm) hiện key mới một lần.
    - Bảng lỗi (phân trang 50) có các nút: Sửa ngay, Bỏ qua, Mở lại. Mỗi nút `hx-post` rồi thay dòng bằng `error_row.html`; thông báo 409/503 hiện ngay trong dòng.
    - 20 job gần nhất, link tới `/app/jobs/{id}`.
  - `POST /app/projects/{id}/settings` (admin, CSRF): sai thì render lại form kèm lỗi theo từng trường, status 422.
  - `POST /app/projects/{id}/rotate-key` (admin, CSRF).
  - `POST /app/projects/{id}/errors/{gid}/{action}` với `action ∈ {fix, ignore, reopen}` (member, CSRF).
- [ ] Viết test thất bại:
  - `test_project_detail_shows_errors_and_jobs`, `test_error_title_is_escaped`
  - `test_settings_update_and_validation_errors`, `test_member_cannot_update_settings`
  - `test_rotate_key_shows_new_key_once`
  - `test_fix_now_enqueues_and_row_updates`, `test_fix_now_conflict_message`, `test_ignore_and_reopen_buttons`
- [ ] Chạy `poetry run pytest tests/web/test_project_detail_ui.py -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite.
- [ ] Commit `feat(healcode): project detail page with error actions and settings`

---

### Task 9: Trang chi tiết job + trang GitHub

**Files:**
- Create: templates `job_detail.html`, `github.html`, `tests/web/test_job_and_github_ui.py`
- Modify: `healcode/web/routes.py`

**Interfaces:**
- Produces:
  - `GET /app/jobs/{id}`:
    - Trạng thái, branch, base sha, link PR (chỉ render khi URL bắt đầu bằng `https://github.com/`), lý do thất bại.
    - Các attempt: root cause, summary, diff trong `<pre>` (escaped), lỗi.
    - Nút Retry và Cancel (CSRF), hiện theo trạng thái job.
    - Nếu job đang chạy thì tự refresh phần trạng thái bằng `hx-get … hx-trigger="every 5s"` vào partial `GET /app/jobs/{id}/status`.
  - `POST /app/jobs/{id}/retry` và `POST /app/jobs/{id}/cancel` (member, CSRF), dùng lại logic của `healcode/api/jobs.py`.
  - `GET /app/github` (admin): thông tin app (slug, owner; không có secret), danh sách installation, nút "Cài thêm repo" (link install) và "Đồng bộ" (`hx-post /github/installations/sync`).
- [ ] Viết test thất bại:
  - `test_job_detail_shows_attempts`, `test_diff_is_escaped`, `test_pr_link_only_for_github_urls`
  - `test_retry_and_cancel_buttons`, `test_status_partial_polls_only_when_active`
  - `test_github_page_admin_only_and_hides_secrets`
- [ ] Chạy `poetry run pytest tests/web/test_job_and_github_ui.py -v` → FAIL.
- [ ] Implement.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite.
- [ ] Commit `feat(healcode): job detail and github settings pages`

---

### Task 10: Nối worker, tài liệu, smoke test end-to-end

**Files:**
- Modify:
  - `healcode/worker/arq_app.py`: dùng `ConfiguredGitHubProvider(session_factory, settings, http)` thay `GitHubAppProvider` dựng từ env.
  - `.env.example`: thêm `SECRETS_KEY` (kèm lệnh sinh: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`) và `SETUP_TOKEN`; đánh dấu 4 biến GitHub là tuỳ chọn.
  - `docker-compose.yml` (nếu cần), `README.md`: viết lại mục "Chạy HealCode v2" theo luồng web (setup → cài app → đăng nhập → tạo project → gửi lỗi thử).
- Create: `tests/test_e2e_ui.py`

**Interfaces:**
- Consumes: mọi thứ ở Task 1–9.
- [ ] Viết test thất bại `test_setup_to_pr_via_ui` (respx giả lập GitHub, `FakeLLM`, remote là repo git local):
  1. Setup token → manifest callback (respx trả conversion) → `/github/installed` (respx xác minh).
  2. Đăng nhập: mint session cho admin.
  3. Wizard tạo project; respx trả repos/branches; remote clone qua `file://`. Dùng `ConfiguredGitHubProvider` được patch `clone_url` hoặc fake provider có cùng interface.
  4. Ingest lỗi → worker chạy inline → trang job hiện `PR_OPENED` và link PR.
- [ ] Chạy `poetry run pytest tests/test_e2e_ui.py -v` → FAIL.
- [ ] Implement phần nối.
- [ ] Chạy lại → PASS. Chạy toàn bộ suite trên Windows và một lần trên Linux qua Docker (như đợt sửa cuối của plan trước). Chạy `docker compose config -q`.
- [ ] Commit `feat(healcode): wire configured provider into worker and document web setup`

---

## Sau plan này
- Giai đoạn 2: Sentry, cấu hình integration trên chính UI này.
- Job dọn định kỳ cho job kẹt; lọc ký tự NUL trước khi lưu Postgres (còn để lại từ review v2).
