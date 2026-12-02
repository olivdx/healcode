# HealCode — Kết nối GitHub từ web + UI quản trị

> Trạng thái: **Đề xuất** · Ngày: 2026-12-01
> Bổ sung cho [autofix-v2-architecture.md](autofix-v2-architecture.md). Phạm vi: cấu hình GitHub App và quản lý project/lỗi/job **hoàn toàn qua web**, không phải sửa `.env` hay gọi API bằng tay.

## 1. Mục tiêu

1. **Tạo GitHub App bằng một nút bấm** (GitHub App Manifest), làm một lần khi cài HealCode.
2. **Cài app vào repo từ web**; HealCode tự ghi nhận installation.
3. **Đăng nhập web bằng chính GitHub App**, không cần OAuth App riêng.
4. **UI quản trị server-rendered** (FastAPI + Jinja2 + HTMX):
   - đăng nhập;
   - danh sách project;
   - tạo project bằng cách chọn installation → repo → branch;
   - chi tiết project: cấu hình, ingest key, danh sách lỗi, job;
   - chi tiết job: các lần thử, diff, lý do lỗi, link PR, retry/cancel.
5. **Mở lại hoặc bỏ qua nhóm lỗi** (sửa khoảng trống còn lại sau review v2).

### Ngoài phạm vi
- Sentry (giai đoạn 2), kiểm chứng bằng CI (giai đoạn 3), webhook GitHub (giai đoạn 4).
- Multi-tenant, GitLab.

---

## 2. Luồng cài đặt lần đầu

```mermaid
sequenceDiagram
    autonumber
    actor A as Admin
    participant H as HealCode
    participant G as GitHub

    A->>H: GET /setup (nhập SETUP_TOKEN một lần)
    H-->>A: Trang "Tạo GitHub App" (form manifest, state ngẫu nhiên)
    A->>G: POST /organizations/{org}/settings/apps/new (manifest)
    G-->>A: Xác nhận tạo app
    G->>H: redirect /setup/github/callback?code&state
    H->>G: POST /app-manifests/{code}/conversions
    G-->>H: app id, slug, client id/secret, private key, webhook secret
    H->>H: Lưu cấu hình (mã hoá bằng SECRETS_KEY)
    H-->>A: redirect github.com/apps/{slug}/installations/new
    A->>G: Chọn repo, Install
    G->>H: redirect /github/installed?installation_id
    H->>G: GET /app/installations/{id} (xác minh bằng app JWT)
    H->>H: Lưu installation
    H-->>A: redirect /app/login → đăng nhập bằng GitHub App
```

- `/setup` **chỉ hoạt động khi chưa có GitHub App** và yêu cầu `SETUP_TOKEN` (env, ≥ 32 ký tự). Nhập token đúng → cookie `hc_setup` ngắn hạn (30 phút, ký bằng `JWT_SECRET`). Sau khi có app, `/setup` trả 404.
- Manifest tạo **app thuộc org** `ALLOWED_GITHUB_ORG`, private, với:
  - quyền: `contents: write`, `pull_requests: write`, `issues: write`, `metadata: read`, `members: read`;
  - `callback_urls`: `{base}/auth/github/callback` (đăng nhập);
  - `setup_url`: `{base}/github/installed` (có `setup_on_update: true`);
  - `redirect_url`: `{base}/setup/github/callback`;
  - không khai báo webhook (`hook_attributes`): GitHub từ chối URL webhook không truy cập được từ Internet (vd `localhost`) kể cả khi `active: false`.
- **Tương thích ngược:** nếu DB chưa có cấu hình nhưng env có đủ `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` thì dùng env, coi như app tạo tay. Các biến này trở thành **tuỳ chọn**.

## 3. Đăng nhập

- `/auth/github/login` dùng `client_id` của GitHub App. User token của GitHub App mang quyền `members: read` của app, nên kiểm tra membership org như cũ.
- Điều kiện: app phải **được cài trên org** (bước 2) thì GitHub mới trả membership. Trước khi có cấu hình GitHub App, login trả trang "Chưa cấu hình — vào /setup".
- Sau đăng nhập → redirect `/app`.

## 4. Mô hình dữ liệu (bổ sung)

| Bảng | Cột | Ghi chú |
|---|---|---|
| `github_app` | `id` (luôn 1), `app_id`, `slug`, `owner_login`, `client_id`, `client_secret_enc`, `private_key_enc`, `webhook_secret_enc`, `created_at` | Tối đa 1 dòng. Secret mã hoá Fernet bằng `SECRETS_KEY`. |
| `github_installations` | `id` (= installation id), `account_login`, `account_type`, `suspended`, `created_at`, `updated_at` | Ghi từ `/github/installed` hoặc nút "Đồng bộ" (`GET /app/installations`). |

- `projects.github_installation_id` giữ nguyên. Khi tạo project từ UI, server **kiểm tra repo thuộc installation** bằng `GET /installation/repositories`.
- `SECRETS_KEY`: env bắt buộc, là Fernet key (urlsafe base64 32 byte). Thiếu hoặc sai → app không khởi động.

## 5. Provider dùng cấu hình động

- `ConfiguredGitHubProvider` cài đặt protocol `GitProvider`. Lần gọi đầu, nó đọc cấu hình (DB → env) rồi uỷ quyền cho `GitHubAppProvider`, có cache.
  - Chưa có cấu hình → `ProviderError(None, "github app not configured")`, job FAILED với lý do rõ ràng.
- Worker và API dùng cùng một factory, nên **không cần khởi động lại worker** sau khi cấu hình app qua web.
- `GitHubAppProvider` được bổ sung các lời gọi:
  - `get_installation`, `list_installations` (app JWT);
  - `list_installation_repos` (installation token, phân trang `per_page=100`);
  - `list_branches` (installation token, phân trang, tối đa 1000 nhánh).

## 6. UI quản trị

- **Công nghệ:**
  - Jinja2 templates trong `healcode/web/templates/`, autoescape bật.
  - HTMX và Pico CSS **vendored** trong `healcode/web/static/` (không phụ thuộc CDN khi chạy).
- **Đường dẫn:** UI nằm dưới `/app/...` để không đụng JSON API (`/projects/...`). `/` redirect về `/app`.

| Trang | Đường dẫn | Quyền |
|---|---|---|
| Đăng nhập | `/app/login` | công khai |
| Danh sách project | `/app` | member |
| Tạo project (wizard installation → repo → branch → chế độ) | `/app/projects/new` | admin |
| Chi tiết project: cấu hình, ingest URL, xoay key, lỗi, job gần đây | `/app/projects/{id}` | member xem, admin sửa |
| Chi tiết job: attempts, diff, lý do, PR, retry/cancel | `/app/jobs/{id}` | member |
| Installations (danh sách, nút "Cài thêm repo", "Đồng bộ") | `/app/github` | admin |

- Chưa đăng nhập → redirect `/app/login` (không trả JSON 401).
- Hành động trên lỗi: **Sửa ngay** (= manual fix), **Bỏ qua** (→ `ignored`), **Mở lại** (→ `open`; chỉ khi không có job đang chạy).
- Ingest key chỉ hiện **một lần** sau khi tạo hoặc xoay key, kèm ví dụ `curl`.
- Diff và nội dung lỗi luôn được escape, hiển thị trong `<pre>`.

## 7. API bổ sung

| Method | Path | Mô tả |
|---|---|---|
| POST | `/projects/{id}/errors/{gid}/ignore` | member; `open` → `ignored`; 409 nếu có job đang chạy |
| POST | `/projects/{id}/errors/{gid}/reopen` | member; `ignored`/`pr_open`/`branch_pushed` → `open`; 409 nếu có job đang chạy |
| GET | `/github/installations` | admin; danh sách installation đã lưu |
| POST | `/github/installations/sync` | admin; đồng bộ từ GitHub |
| GET | `/github/installations/{id}/repos` | admin; repo của installation |
| GET | `/github/installations/{id}/repos/{owner}/{repo}/branches` | admin; branch của repo |

## 8. Bảo mật

| Rủi ro | Biện pháp |
|---|---|
| Người lạ chiếm `/setup` trước admin | Yêu cầu `SETUP_TOKEN`; `/setup` vô hiệu khi đã có app; manifest callback kiểm tra `state` (cookie, so sánh constant-time) |
| Giả mạo `installation_id` ở `/github/installed` | Xác minh bằng app JWT (`GET /app/installations/{id}`); chỉ chấp nhận khi có phiên admin hoặc cookie `hc_setup` hợp lệ |
| Lộ secret của app | Mã hoá trong DB; không bao giờ render ra UI hay log |
| CSRF trên form UI | Token CSRF (HMAC của session bằng `JWT_SECRET`) trong mọi form và header HTMX. JSON API **xác thực bằng cookie** cũng phải gửi `X-CSRF-Token`; xác thực bằng Bearer thì không cần. Cookie giữ `SameSite=Lax`. |
| XSS từ nội dung lỗi, diff, tiêu đề do người ngoài kiểm soát | Jinja autoescape; không dùng `|safe` với dữ liệu người dùng; header `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'` |
| Chọn repo không thuộc installation | Server kiểm tra lại khi tạo project |
