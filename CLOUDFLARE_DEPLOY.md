# Cloudflare deployment

Use [GITHUB_ACTIONS_DEPLOY.md](GITHUB_ACTIONS_DEPLOY.md).

The Windows machine is used for development. GitHub Actions runs Python Worker packaging and deployment on an Ubuntu runner. Pushes to `main` validate the project; production deployment requires a manual `workflow_dispatch` with `deploy=true`.

Do not deploy until D1 schema/migrations have been reviewed and applied, and required GitHub Actions secrets have been configured. Firebase Push and outbound AI Chat are not yet production-verified on Python Workers.


## Khởi tạo schema Django trên D1

Sau khi deploy Worker lần đầu, gọi endpoint POST `/__ops/migrate/` với header `X-DB-Migration-Token` khớp Cloudflare secret `DB_MIGRATION_TOKEN`. Endpoint chạy `django.core.management.call_command("migrate")` trong Worker để dùng binding D1 thật. Chỉ gọi một lần khi database trống; nếu có lỗi, kiểm tra Worker logs và schema trước khi thử lại. Sau khi thành công, xóa secret `DB_MIGRATION_TOKEN` khỏi Worker để vô hiệu hóa endpoint.
