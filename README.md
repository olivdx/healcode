# HealCode - Intelligent Code Improvement System

**HealCode empowers developers by detecting bugs, suggesting improvements, and applying smart fixes automatically, all while maintaining the spirit of your code.**

## Overview

HealCode nhận lỗi runtime qua một endpoint JSON (tích hợp Sentry ở giai đoạn sau), nhờ LLM đề xuất bản sửa, rồi mở **draft PR** để con người xem xét. Code không bao giờ được chạy.

## Tính năng chính

- **Nhận lỗi**: endpoint ingest JSON theo từng project, xác thực bằng ingest key.
- **AI sinh bản sửa**: LLM trả về các thay đổi dạng search/replace có giới hạn kích thước; path nhạy cảm bị chặn.
- **Kiểm tra tĩnh**: chỉ kiểm tra cú pháp, không thực thi code.
- **Git/PR**: push branch `healcode/...` và mở draft PR gắn nhãn `healcode:unverified` qua GitHub App.
- **Đăng nhập & phân quyền**: GitHub OAuth giới hạn theo org, vai trò admin/member.

## Kiến trúc

### Thành phần chính

- **API** (FastAPI): ingest, projects, jobs, đăng nhập GitHub.
- **Worker** (arq + Redis): xử lý job sửa lỗi bất đồng bộ.
- **Postgres**: lưu project, job, trạng thái (migrations bằng Alembic).
- **Git mirror/worktree**: clone mirror và worktree riêng cho từng job.
- **LLM provider** qua LangChain (cấu hình bằng `LLM_MODEL`).

## Chạy HealCode v2

HealCode v2 nhận lỗi runtime qua HTTP, nhờ LLM đề xuất bản vá, rồi đẩy branch `healcode/*` và mở **draft PR** gắn nhãn `healcode:unverified` (code không bao giờ được chạy, chỉ kiểm tra cú pháp).

1. **Điền `.env`**: `cp .env.example .env` rồi sửa: `JWT_SECRET`, `SECRETS_KEY` (khoá Fernet, lệnh sinh có trong `.env.example`), `ALLOWED_GITHUB_ORG`, `ADMIN_GITHUB_LOGINS`, `PUBLIC_BASE_URL`, `LLM_MODEL` + API key của provider, và tạm thời bỏ comment `SETUP_TOKEN` (>= 32 ký tự; dòng `SETUP_TOKEN=` để trống sẽ làm app không khởi động). Không cần điền 4 biến `GITHUB_*` (tuỳ chọn/legacy).
2. **Chạy**: `docker compose up --build` (postgres, redis, migrate, api trên cổng 8000, worker).
3. **Setup GitHub App trên web**: mở `<PUBLIC_BASE_URL>/setup`, nhập `SETUP_TOKEN`, bấm tạo GitHub App (GitHub sẽ hiện trang xác nhận manifest trên org `ALLOWED_GITHUB_ORG`). Quay lại HealCode, GitHub chuyển tới trang cài đặt: **Install** App lên org/repo cần sửa; trang xác nhận hiện khi cài xong. Sau đó xoá `SETUP_TOKEN` khỏi `.env` (trang `/setup` tự đóng khi App đã được cấu hình). Worker **không cần khởi động lại** sau khi setup: nó đọc cấu hình App từ DB khi cần. Nếu cookie setup hết hạn giữa chừng (sau khi GitHub App đã được tạo trên GitHub nhưng HealCode chưa lưu cấu hình), hãy xoá GitHub App dở dang đó trên GitHub rồi chạy lại `/setup`.
4. **Đăng nhập** tại `<PUBLIC_BASE_URL>/app/login` bằng GitHub (tài khoản phải thuộc `ALLOWED_GITHUB_ORG`; login nằm trong `ADMIN_GITHUB_LOGINS` là admin).
5. **Tạo project**: `/app/projects/new` > chọn installation, repo, base branch. Trang kết quả hiện `ingest_url` và `ingest_key` (chỉ hiện một lần).
6. **Gửi thử một lỗi**:
   ```bash
   curl -X POST "$INGEST_URL" \
     -H "Authorization: Bearer $INGEST_KEY" -H "Content-Type: application/json" \
     -d '{"exception":{"type":"ZeroDivisionError","value":"division by zero"},
          "stacktrace":[{"filename":"app.py","lineno":2,"function":"total"}]}'
   ```
   Trả về `202` cùng `job_id`; mở `/app/jobs/<job_id>` cho tới khi trạng thái là `PR_OPENED` (draft PR gắn nhãn `healcode:unverified`).

Quyền của GitHub App (manifest tự đặt): Contents, Pull requests, Issues *Read & write*, Metadata *Read*, Members *Read*. **App tạo trước khi có quyền `members: read`** cần được thêm quyền này (GitHub > Settings > Developer settings > GitHub Apps > Permissions & events > Organization permissions > Members: Read-only) rồi org owner chấp nhận yêu cầu cập nhật quyền ở trang cài đặt App.

**LLM bị giới hạn/quá tải**: khi provider trả về 429 (rate limit/hết quota), 503/529 (quá tải) hoặc gọi LLM quá 120 giây, job không bị đánh dấu thất bại và không bị tính là một lần thử: job quay về `QUEUED` rồi tự chạy lại sau khoảng thời gian provider gợi ý (10–600 giây, mặc định 60 giây), tối đa khoảng 80 lần trước khi bị huỷ với lý do `LLM unavailable: deferred too long`. Retry nội bộ của thư viện LLM đã được tắt (mỗi lần gọi chỉ gửi đúng một request), nên với gói miễn phí (ví dụ Gemini 5 request/phút) job chỉ phải chờ lâu hơn chứ không đốt quota.

Lưu ý khi dùng nút **Mở lại** trên một lỗi: HealCode không đóng PR/branch trước đó trên GitHub, hãy đóng thủ công nếu không cần nữa.

Cấu hình bằng biến môi trường `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` vẫn được hỗ trợ như phương án dự phòng khi DB chưa có App.

Lưu ý: ngoài docker compose, worker đọc `REDIS_URL` từ biến môi trường của tiến trình (không đọc từ `.env`); và `POSTGRES_PASSWORD` phải an toàn khi nhúng vào URL (chỉ chữ/số, không có `@ : / ?`).

## Phát triển cục bộ

Yêu cầu: Python 3.11+, Poetry, Docker & Docker Compose, Git.

```bash
git clone <repository-url>
cd healcode
poetry install
cp .env.example .env   # điền cấu hình, xem mục "Chạy HealCode v2"
make test              # poetry run pytest
make up                # docker compose up --build
make migrate           # alembic upgrade head (chạy ngoài docker)
```

## Cấu trúc thư mục

```
healcode/
├── healcode/        # HealCode v2: API, ingest, worker, gitops, fixer
├── migrations/      # Alembic migrations
├── ai/ editor/ indexer/   # module dùng chung / sẽ tái sử dụng ở giai đoạn sau
├── architecture/    # tài liệu kiến trúc (tiếng Anh): xem architecture/README.md
├── docker/          # healcode.Dockerfile
├── tests/           # bộ test
└── docker-compose.yml
```

## 🤝 Contributing

We welcome contributions! Please see our [Contributing Guidelines](CONTRIBUTING.md) for details.

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests
5. Submit a pull request

## 📄 License

Dự án phát hành theo giấy phép MIT.

## 🆘 Support

- **Documentation**: [Full Documentation](docs/)
- **Issues**: [GitHub Issues](https://github.com/your-org/healcode/issues)
- **Discussions**: [GitHub Discussions](https://github.com/your-org/healcode/discussions)

## Acknowledgments

- Built with [FastAPI](https://fastapi.tiangolo.com/)
- Task queue by [arq](https://arq-docs.helpmanual.io/)
- LLM integration via [LangChain](https://www.langchain.com/)

---

**HealCode** - Making your code crystal clear, one commit at a time! 💎✨
