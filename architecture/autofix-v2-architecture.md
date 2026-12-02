# HealCode Autofix v2 — Kiến trúc hệ thống

> Trạng thái: **Đề xuất** · Ngày: 2026-12-01
> Phạm vi: luồng "lỗi production → tự động tạo branch/PR sửa lỗi", nguồn lỗi chính là Sentry.

## 1. Mục tiêu

Người dùng cấu hình một lần trên web, sau đó hệ thống tự chạy:

1. **Cấu hình project:** repo Git, **base branch**, nguồn lỗi (Sentry hoặc endpoint chung).
2. **App gặp lỗi** → Sentry (hoặc app) gửi event về HealCode.
3. **HealCode tự động:** lấy stack trace → checkout base branch → AI phân tích và sinh bản sửa → (tuỳ chọn) chạy kiểm chứng trong sandbox → push branch `healcode/...` → mở PR về base branch.
4. **Con người review và merge.** HealCode **không bao giờ** tự merge, và không bao giờ push thẳng vào base branch.

### Ngoài phạm vi v2
- Tự merge hoặc tự deploy.
- Nguồn log ngoài Sentry và endpoint JSON chung (Datadog, CloudWatch… để sau, qua adapter).
- Git provider ngoài GitHub (GitLab để sau; tầng `GitProvider` được tách interface sẵn).

### Mặc định đã chốt
| Quyết định | Mặc định | Có thể đổi theo project |
|---|---|---|
| Mô hình triển khai | **Single-tenant**: một tổ chức nội bộ; mọi thành viên thấy chung các project. Vai trò: `admin` (cấu hình project, integration, budget) và `member` (xem, retry, kích hoạt sửa thủ công) | – |
| Ai được đăng nhập | Thành viên GitHub org được cấu hình (`ALLOWED_GITHUB_ORG`), hoặc danh sách login cho phép | – |
| Đăng nhập | Login with GitHub (OAuth) | – |
| Truy cập repo | **GitHub App** (token ngắn hạn, chỉ các repo được cài) | – |
| Kết quả cuối | Tạo branch **và** mở PR | Có (`branch_only`) |
| Kiểm chứng | **Tạm hoãn.** HealCode không chạy code của repo. Chỉ kiểm tra cú pháp tĩnh các file đã sửa (parse, không thực thi). Mọi PR mở ở dạng **draft**, gắn nhãn `healcode:unverified`. Hướng làm sau: dựa vào CI của repo (GitHub Actions) | – |
| Ngôn ngữ | Python, JavaScript/TypeScript | Mở rộng sau |
| Nguồn lỗi | Sentry + endpoint JSON chung | – |

---

## 2. Tổng quan thành phần

```mermaid
flowchart LR
    subgraph User["Phía người dùng"]
        APP[App production]
        SENTRY[Sentry]
        WEB[Web UI]
        GH[(GitHub repo)]
    end

    subgraph HC["HealCode"]
        API[API service<br/>FastAPI]
        ING[Ingest service<br/>FastAPI]
        Q[(Redis<br/>queue + locks)]
        W[Fix worker<br/>arq]
        SB[Sandbox runner<br/>HOÃN — chưa làm]
        DB[(Postgres)]
        STORE[(Git mirror<br/>+ worktrees)]
        LLM[LLM provider]
    end

    APP -- SDK --> SENTRY
    SENTRY -- webhook ký HMAC --> ING
    APP -. JSON + API key .-> ING
    WEB --> API
    API --> DB
    ING --> DB
    ING --> Q
    Q --> W
    W --> DB
    W -- fetch event --> SENTRY
    W --> STORE
    W --> LLM
    W --> SB
    W -- push branch, mở PR<br/>installation token --> GH
```

| Thành phần | Trách nhiệm | Ghi chú |
|---|---|---|
| **Web UI** | Login, tạo project, cấu hình Sentry, xem job/PR | Chưa có trong repo; frontend riêng. |
| **API service** | Auth, CRUD project/integration, liệt kê job, retry/cancel job | Thay `serve/app.py`. |
| **Ingest service** | Nhận webhook, xác thực, chuẩn hoá thành `ErrorEvent`, dedup, enqueue | Chỉ làm việc nhẹ, trả 2xx trong < 1s. Có thể chung process với API lúc đầu. |
| **Redis** | Hàng đợi job (arq), lock theo project/issue, rate limit | |
| **Fix worker** | Chạy pipeline sửa lỗi (mục 5) | Thay `serve/queue_manager.py` + `gitplugin` HTTP. |
| **Sandbox runner** | Chạy `verify_command` trên code đã sửa | **Hoãn.** Khi làm: ưu tiên CI của repo; nếu tự chạy thì phải trên máy/VM riêng, không dùng Docker daemon của host chạy worker. |
| **Postgres** | Dữ liệu bền vững (mục 4) | Supabase dùng được. |
| **Git store** | Bare mirror mỗi repo + một worktree mỗi job | Đĩa local của worker. |

**Nguyên tắc:** `gitplugin` không còn là HTTP service riêng. Các thao tác git trở thành thư viện chạy trong worker, nên không còn API git không xác thực nào bị mở ra mạng.

---

## 3. Luồng chính (Sentry)

```mermaid
sequenceDiagram
    autonumber
    participant S as Sentry
    participant I as Ingest
    participant DB as Postgres
    participant Q as Redis/arq
    participant W as Worker
    participant L as LLM
    participant X as Sandbox
    participant G as GitHub

    S->>I: POST /ingest/sentry/{project_id} (Sentry-Hook-Signature)
    I->>I: Verify HMAC bằng client secret của project
    I->>DB: Upsert error_event (key = sentry issue id)
    alt Đã có job đang chạy / PR đang mở / đang cooldown / hết budget
        I-->>S: 200 (skipped)
    else Hợp lệ
        I->>DB: Tạo fix_job (QUEUED)
        I->>Q: enqueue(job_id)
        I-->>S: 202
    end

    Q->>W: job_id
    W->>S: GET event mới nhất của issue (auth token)
    W->>W: Chuẩn hoá stack trace, map path, lọc frame in_app
    W->>G: fetch base_branch (installation token)
    W->>W: Tạo worktree healcode/sentry-{issue}-{n} từ base_branch
    loop Tối đa N lần (mặc định 3)
        W->>W: Thu thập context (file + hàm quanh các frame)
        W->>L: Prompt (stack trace + context) → các khối search/replace
        W->>W: Áp patch (guard đường dẫn, giới hạn kích thước diff)
        opt Project có verify_command
            W->>X: Chạy verify trên snapshot worktree
            X-->>W: exit code + log (đã cắt gọn)
        end
        Note over W: Pass → thoát vòng; fail → log làm input lần sau
    end
    W->>G: Push branch
    W->>G: Mở PR về base_branch (+ nhãn, link Sentry)
    W->>DB: Job = PR_OPENED / NEEDS_HUMAN / FAILED
    W->>S: (tuỳ chọn) comment link PR lên issue
```

### Endpoint JSON chung (không dùng Sentry)
`POST /ingest/generic/{project_id}` với header `Authorization: Bearer <ingest_key>`:

```json
{
  "fingerprint": "tuỳ chọn; nếu thiếu, hệ thống tự tính từ loại lỗi + top in_app frames",
  "environment": "production",
  "release": "git sha hoặc version (tuỳ chọn)",
  "exception": { "type": "TypeError", "value": "Cannot read properties of undefined" },
  "stacktrace": [
    { "filename": "src/api/user.ts", "lineno": 42, "function": "getUser", "in_app": true }
  ],
  "raw": "stack trace dạng text (tuỳ chọn, dùng khi không có stacktrace có cấu trúc)"
}
```

Cả hai nguồn đều được chuẩn hoá về **`ErrorEvent`** nội bộ. Worker chỉ làm việc với `ErrorEvent`, nên thêm nguồn mới chỉ cần thêm adapter ở tầng Ingest.

---

## 4. Mô hình dữ liệu

```mermaid
erDiagram
    users ||--o{ projects : owns
    projects ||--o{ integrations : has
    projects ||--o{ error_groups : has
    error_groups ||--o{ error_events : contains
    error_groups ||--o{ fix_jobs : triggers
    fix_jobs ||--o{ job_attempts : has

    users {
        uuid id
        bigint github_user_id
        text login
        text role "admin | member"
    }
    projects {
        uuid id
        uuid owner_id
        bigint github_installation_id
        text repo_full_name
        text base_branch
        text mode "pr | branch_only"
        text verify_command "nullable"
        jsonb path_mappings "vd [{from:'/app/', to:''}]"
        jsonb guardrails "max_jobs_per_day, cooldown, max_diff_lines, denied_paths"
        text ingest_key_hash
    }
    integrations {
        uuid id
        uuid project_id
        text kind "sentry | generic"
        text sentry_org
        text sentry_project
        bytea client_secret_enc
        bytea auth_token_enc
    }
    error_groups {
        uuid id
        uuid project_id
        text source "sentry | generic"
        text external_id "sentry issue id hoặc fingerprint"
        text status "open | fixing | pr_open | ignored"
        int event_count
        timestamptz last_seen
    }
    error_events {
        uuid id
        uuid group_id
        text release
        jsonb normalized "ErrorEvent đã chuẩn hoá"
        timestamptz received_at
    }
    fix_jobs {
        uuid id
        uuid group_id
        text state
        text branch
        text base_sha
        text pr_url
        bool verified
        int llm_tokens
        numeric cost_usd
        text failure_reason
    }
    job_attempts {
        uuid id
        uuid job_id
        int n
        text patch_diff
        int verify_exit_code
        text verify_log_tail
    }
```

- Unique `(project_id, source, external_id)` trên `error_groups` → dedup ở tầng DB.
- Secret (Sentry client secret, auth token) **mã hoá khi lưu** (KMS hoặc Fernet với key ngoài DB). `ingest_key` chỉ lưu hash.
- Git token **không lưu**: worker xin installation token từ GitHub App cho mỗi job (hết hạn sau ~1 giờ).

### Trạng thái job

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> PREPARING: worker nhận job
    PREPARING --> ANALYZING: worktree sẵn sàng
    ANALYZING --> PATCHING
    PATCHING --> VERIFYING: có verify_command
    PATCHING --> PUSHING: không có verify_command
    VERIFYING --> ANALYZING: fail, còn lượt
    VERIFYING --> PUSHING: pass
    VERIFYING --> NEEDS_HUMAN: fail, hết lượt
    PUSHING --> PR_OPENED
    PUSHING --> BRANCH_PUSHED: mode = branch_only
    PREPARING --> FAILED
    ANALYZING --> NEEDS_HUMAN: frame không thuộc repo / AI không sửa được
    QUEUED --> CANCELLED
    PR_OPENED --> [*]
    BRANCH_PUSHED --> [*]
    NEEDS_HUMAN --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

`NEEDS_HUMAN` vẫn có thể push branch nháp (draft PR, nhãn `healcode:needs-human`) để dev xem AI đã thử gì. Hành vi này cấu hình được.

---

## 5. Pipeline của Fix worker

| Bước | Việc làm | Ghi chú |
|---|---|---|
| **1. Lock** | `SET healcode:lock:project:{id} NX EX` | Mỗi project chạy tối đa K job song song (mặc định 1), tránh PR chồng chéo. |
| **2. Lấy event** | Sentry API: event mới nhất của issue | Lấy `exception`, frames (`filename`, `abs_path`, `lineno`, `function`, `context_line`, `in_app`), `release`, `environment`. |
| **3. Chuẩn bị code** | `git fetch` vào bare mirror → `git worktree add` từ `origin/{base_branch}` | Token truyền qua `http.extraHeader` cho từng lệnh, **không ghi vào `.git/config`**. Xoá worktree trong `finally`. |
| **4. Map path** | Áp `path_mappings`, chỉ giữ frame `in_app` mà file tồn tại trong repo | Không còn frame nào → `NEEDS_HUMAN`. Nếu `release` là SHA khác `base_sha`, đưa `git diff release..base` của các file liên quan vào context để AI biết dòng đã dịch chuyển. |
| **5. Context** | Đọc hàm/khối bao quanh từng frame, import, file test liên quan | v2 dùng đọc file + ripgrep; Zoekt là tối ưu cho repo lớn (giai đoạn sau). |
| **6. Sinh bản sửa** | LLM trả về **khối search/replace** theo schema JSON cố định | Một schema duy nhất. Search phải khớp chính xác và duy nhất, nếu không thì yêu cầu AI làm lại. Không dùng sửa theo số dòng. |
| **7. Áp patch** | Path guard + giới hạn | `resolve()` và bắt buộc `is_relative_to(worktree)`. Cấm `.git/`, toàn bộ `.github/`, file secret/env, lockfile (`poetry.lock`, `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `Pipfile.lock`, `Cargo.lock`, `go.sum`, `composer.lock`, `Gemfile.lock`). Giới hạn số file và số dòng diff. |
| **8. Kiểm tra tĩnh** | Parse các file đã sửa (Python `ast`, tree-sitter cho JS/TS), **không thực thi** | Lỗi cú pháp → gửi lỗi cho LLM làm lại (tối đa N lần). Kiểm chứng bằng chạy code bị hoãn (xem giai đoạn 3). |
| **9. Push + PR** | Commit có author `healcode[bot]`, push branch, mở PR | Body PR gồm link Sentry, tóm tắt nguyên nhân, diff, trạng thái kiểm chứng, số lần thử. |
| **10. Ghi nhận** | Cập nhật `fix_jobs`, chi phí token, metric | |

**Tên branch:** `healcode/sentry-{issue_id}-{attempt_seq}`, hoặc `healcode/err-{fingerprint[:8]}-{seq}` cho nguồn chung. Luôn tạo từ **base branch HEAD mới nhất**, để PR merge sạch.

---

## 6. Bảo mật

| Rủi ro | Biện pháp |
|---|---|
| Giả mạo user | GitHub OAuth; chỉ cho phép thành viên của GitHub org đã cấu hình; session/JWT với secret bắt buộc (app không khởi động nếu thiếu). |
| Giả mạo webhook | Sentry: HMAC-SHA256 trên raw body bằng client secret, so sánh `hmac.compare_digest`. Generic: `ingest_key` mỗi project, lưu hash. |
| Lộ / lạm quyền Git token | GitHub App installation token, ngắn hạn, chỉ các repo đã cài; không ghi xuống đĩa. |
| Prompt injection qua nội dung lỗi | Coi message lỗi và log là dữ liệu không tin cậy; path guard; danh sách path cấm; giới hạn diff; luôn qua PR có người review. |
| Code người dùng chạy trên hạ tầng | Sandbox trên máy riêng: gVisor/Kata, `--network none` (hoặc proxy chỉ cho phép registry khi cài dependency), giới hạn CPU/RAM/PID/thời gian, filesystem chỉ đọc trừ thư mục làm việc, không mount token. |
| Thao tác vượt quyền | Single-tenant nên mọi thành viên xem được mọi project; các thao tác cấu hình (integration, secret, budget, xoá project) chỉ dành cho `admin`, kiểm tra ở tầng service. |
| Lộ secret qua log | Logging có cấu trúc, lọc trường nhạy cảm; cấm `print`; cắt và lọc pattern secret khỏi log verify trước khi gửi LLM hoặc lưu DB. |

## 7. Kiểm soát chi phí và chống spam

- **Dedup:** một `error_group` chỉ có tối đa một job active hoặc một PR đang mở.
- **Cooldown:** sau `FAILED`/`NEEDS_HUMAN`, không tự chạy lại issue đó trong X giờ (mặc định 24h), trừ khi user bấm retry.
- **Ngưỡng kích hoạt:** chỉ chạy khi issue đạt ≥ N event hoặc thuộc `environment` cho phép (cấu hình được, đồng bộ với Alert Rule của Sentry).
- **Budget:** `max_jobs_per_day` và `max_cost_usd_per_day` cho mỗi project; vượt ngưỡng → bỏ qua và báo trên UI.
- **Giới hạn mỗi job:** tối đa N lần thử, timeout tổng, giới hạn token context.

## 8. API (API service)

| Method | Path | Mô tả |
|---|---|---|
| GET | `/auth/github/login`, `/auth/github/callback` | OAuth |
| GET/POST | `/projects` | Liệt kê / tạo project (chọn repo từ GitHub App installation) |
| GET/PATCH/DELETE | `/projects/{id}` | Cấu hình: base_branch, mode, verify_command, path_mappings, guardrails |
| PUT | `/projects/{id}/integrations/sentry` | Lưu org/project, client secret, auth token; trả về webhook URL |
| POST | `/projects/{id}/ingest-key/rotate` | Cấp lại ingest key (chỉ hiện một lần) |
| GET | `/projects/{id}/errors` | Danh sách error_groups + trạng thái |
| GET | `/projects/{id}/jobs`, `/jobs/{job_id}` | Lịch sử job, các attempt, diff, log |
| POST | `/jobs/{job_id}/retry`, `/jobs/{job_id}/cancel` | Điều khiển thủ công |
| POST | `/projects/{id}/errors/{group_id}/fix` | Kích hoạt sửa thủ công (thay cho `/api/fix` cũ) |
| POST | `/ingest/sentry/{project_id}` | Webhook Sentry (Ingest) |
| POST | `/ingest/generic/{project_id}` | Endpoint JSON chung (Ingest) |
| POST | `/webhooks/github` | Sự kiện PR merged/closed → cập nhật `error_group` |

## 9. Hướng dẫn thiết lập Sentry (cho người dùng)

1. Sentry → Settings → Developer Settings → **Custom Integration → Internal Integration**.
2. Webhook URL: URL do HealCode hiển thị (`/ingest/sentry/{project_id}`). Bật **Alert Rule Action**. Quyền: *Issue & Event: Read*.
3. Copy **Client Secret** và tạo **Auth Token** của integration, dán vào HealCode.
4. Tạo **Alert Rule** cho project Sentry: *A new issue is created* (lọc `environment:production` nếu muốn) → action: gửi tới integration HealCode.
5. (Khuyến nghị) Gắn `release` = git SHA khi khởi tạo Sentry SDK; upload source map cho JS/TS.

> Tên header, định dạng payload và endpoint API của Sentry cần được đối chiếu lại với tài liệu Sentry hiện hành khi implement.

---

## 10. Ánh xạ với code hiện tại

| Module hiện tại | Hướng xử lý |
|---|---|
| `serve/app.py`, `serve/database.py` | **Viết lại** thành API service, dùng auth và data model mới. Bỏ `/api/credential` (username-only) và khái niệm "current repo" của user. |
| `serve/queue_manager.py`, `serve/task_processor.py` | **Bỏ**; thay bằng arq worker + bảng `fix_jobs`. |
| `serve/secure_executor.py` | **Thay** bằng Sandbox runner trên máy riêng. |
| `gitplugin/` (HTTP API) | **Bỏ phần HTTP**; giữ lại logic clone/branch/push/PR làm thư viện `healcode.git`, chuyển sang GitHub App token + worktree. |
| `ai/workflows/*` | **Rút gọn**: giữ ý tưởng thu thập context và few-shot; một prompt, một schema output (search/replace). Bỏ graph mock, `SecurityContext`, cache không scope. |
| `editor/` | Thay phần sửa theo dòng/AST bằng bộ áp search/replace có path guard. Có thể giữ `editor` cho các thao tác đặc thù về sau. |
| `indexer/` (Zoekt) | Tuỳ chọn, giai đoạn 4, cho repo lớn. |
| `docker-compose.yml`, `Makefile`, `Dockerfile` | Viết lại theo các service mới: api, worker, redis, postgres (dev), sandbox (dev). |

## 11. Lộ trình

| Giai đoạn | Nội dung | Kết quả kiểm chứng được |
|---|---|---|
| **0. Dọn dẹp bảo mật** | Rotate Google API key; bỏ `print` lộ secret; tắt endpoint gitplugin khỏi mạng ngoài | Không còn secret trong repo/log. |
| **1. Lõi end-to-end** | GitHub OAuth + GitHub App; bảng `projects`/`fix_jobs`; ingest generic; arq worker; worktree; LLM search/replace; push branch + PR (chưa kiểm chứng) | Gửi một stack trace JSON cho repo mẫu (Python và JS) → có PR hợp lệ. Có test e2e chạy trên CI. |
| **2. Sentry** | Ingest Sentry + HMAC; fetch event; path mapping; dedup theo issue; comment ngược lên Sentry | Lỗi thật trên app mẫu có Sentry → PR tự xuất hiện; lỗi lặp lại không tạo PR thứ hai. |
| **3. Kiểm chứng (hoãn)** | Ưu tiên: đợi CI của repo trên draft PR, CI đỏ thì lấy log cho AI sửa tiếp. Phương án dự phòng: sandbox trên VM riêng (gVisor) | PR chỉ chuyển sang `ready` + `verified` khi CI pass. |
| **4. Vận hành** | Budget và cooldown trên UI; dashboard; metric và chi phí; GitHub webhook cập nhật trạng thái; Zoekt cho repo lớn; thêm ngôn ngữ | |

## 12. Câu hỏi còn mở

1. ~~Multi-tenant hay nội bộ?~~ **Đã chốt: single-tenant nội bộ** (2026-12-01). Nếu sau này thành SaaS thì cần thêm bảng `orgs`, gắn `org_id` vào mọi bảng, cách ly worker/sandbox theo org và tính chi phí theo org.
2. ~~Sandbox chạy ở đâu?~~ **Hoãn** (2026-12-01): MVP không chạy code, chỉ kiểm tra cú pháp tĩnh và mở draft PR `unverified`. Khi làm lại, ưu tiên dùng CI của repo.
3. ~~GitLab?~~ **Đã chốt** (2026-12-01): v2 chỉ hỗ trợ GitHub; giữ interface `GitProvider` để thêm GitLab sau.
4. ~~Gửi code tới LLM bên ngoài?~~ **Đã chốt** (2026-12-01): được phép, vì là code nội bộ của team. Vẫn lọc secret (file `.env`, key) khỏi context trước khi gửi.
