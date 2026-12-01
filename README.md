# HealCode - Intelligent Code Improvement System

**HealCode empowers developers by detecting bugs, suggesting improvements, and applying smart fixes automatically, all while maintaining the spirit of your code.**

## Overview

HealCode is an advanced AI-powered code improvement system that automatically analyzes your codebase, detects potential issues, and creates pull requests with intelligent fixes and enhancements. HealCode seamlessly integrates into your development workflow to maintain code quality without disrupting your coding flow.

## Key Features

### **AI-Powered Code Analysis**
- Intelligent bug detection and code smell identification
- Context-aware code improvements using advanced AI models (GPT-4/CodeLlama)
- Maintains your code's original style and intent

### **Automated Code Fixing**
- ESLint integration for automated code formatting
- Smart refactoring suggestions
- Automatic application of best practices

### **Seamless Git Integration**
- Multi-provider Git support (GitHub, GitLab, Bitbucket)
- Automated pull request creation
- Branch management and conflict resolution
- Webhook integration for real-time triggers

### **Advanced Code Search**
- Zoekt-powered code search engine
- Fast semantic code discovery
- Context-aware code analysis

### **Enterprise-Grade Security**
- Secure credential management with encryption
- Role-based access control (RBAC)
- Audit logging and compliance support

## Architecture

HealCode follows a modern microservices architecture with the following core components:

```
┌─────────────────────────────────────────────────┐
│                API Layer                        │
├─────────────────────────────────────────────────┤
│              Business Logic Layer               │
├─────────────────────────────────────────────────┤
│               Data Access Layer                 │
├─────────────────────────────────────────────────┤
│              Infrastructure Layer               │
└─────────────────────────────────────────────────┘
```

### Core Components

- **Git Operations Engine**: Advanced Git operations with GitPython integration
- **AI Processing Engine**: Code analysis and improvement generation
- **Search Engine**: Zoekt-powered code search and indexing
- **Webhook Processor**: Real-time Git provider event handling
- **Credentials Manager**: Secure credential storage and management
- **Build Trigger System**: Automated CI/CD pipeline integration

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

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 🆘 Support

- **Documentation**: [Full Documentation](docs/)
- **Issues**: [GitHub Issues](https://github.com/your-org/healcode/issues)
- **Discussions**: [GitHub Discussions](https://github.com/your-org/healcode/discussions)

## Acknowledgments

- Built with [FastAPI](https://fastapi.tiangolo.com/)
- Powered by [GitPython](https://gitpython.readthedocs.io/)
- Search powered by [Zoekt](https://github.com/google/zoekt)
- AI integration with OpenAI GPT models

---

**HealCode** - Making your code crystal clear, one commit at a time! 💎✨
