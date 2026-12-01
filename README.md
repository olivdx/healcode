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

1. **Tạo GitHub App** (Settings > Developer settings > GitHub Apps) với quyền: Contents *Read & write*, Pull requests *Read & write*, Issues *Read & write* (để gắn nhãn), Metadata *Read*. Tạo private key (file `.pem`), rồi **Install** App lên repo cần sửa; ghi lại App ID và Installation ID (số cuối trong URL trang cài đặt).
2. **Tạo GitHub OAuth App** để đăng nhập dashboard. Callback URL: `<PUBLIC_BASE_URL>/auth/github/callback` (ví dụ `http://localhost:8000/auth/github/callback`).
3. **Điền `.env`**: `cp .env.example .env` rồi sửa mọi giá trị (đặc biệt `JWT_SECRET`, `GITHUB_APP_*`, `GITHUB_OAUTH_*`, `ALLOWED_GITHUB_ORG`, `ADMIN_GITHUB_LOGINS`, `LLM_MODEL` + API key của provider). `GITHUB_APP_PRIVATE_KEY` là PEM: viết trên một dòng, thay xuống dòng bằng `\n`.
4. **Chạy**: `docker compose up --build` (postgres, redis, migrate, api trên cổng 8000, worker).
5. **Đăng nhập** bằng GitHub tại `http://localhost:8000/auth/github/login` (tài khoản phải thuộc `ALLOWED_GITHUB_ORG`; login nằm trong `ADMIN_GITHUB_LOGINS` sẽ là admin). Phiên được lưu trong cookie `hc_session`; copy giá trị đó làm `SESSION_TOKEN` (dùng dạng `Authorization: Bearer`) cho các lệnh bên dưới.
6. **Tạo project** (admin):
   ```bash
   curl -X POST http://localhost:8000/projects \
     -H "Authorization: Bearer $SESSION_TOKEN" -H "Content-Type: application/json" \
     -d '{"name":"demo","repo_full_name":"acme/demo","github_installation_id":12345678,"base_branch":"main"}'
   ```
   Kết quả có `id`, `ingest_url` và `ingest_key` (chỉ hiện một lần).
7. **Gửi thử một lỗi**:
   ```bash
   curl -X POST "$INGEST_URL" \
     -H "Authorization: Bearer $INGEST_KEY" -H "Content-Type: application/json" \
     -d '{"exception":{"type":"ZeroDivisionError","value":"division by zero"},
          "stacktrace":[{"filename":"app.py","lineno":2,"function":"total"}]}'
   ```
   Trả về `202` cùng `job_id`; theo dõi bằng `GET /jobs/<job_id>` cho tới khi `state` là `PR_OPENED`.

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
├── architecture/    # tài liệu kiến trúc (lịch sử)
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
