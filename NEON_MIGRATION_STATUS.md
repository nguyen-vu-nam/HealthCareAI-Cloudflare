# Trạng thái chuyển HealthCareAI sang Neon PostgreSQL

## Đã triển khai trong mã nguồn
- Thêm `backend/neon_api.py`: API trực tiếp qua `asyncpg` và binding `HYPERDRIVE`.
- Tự tạo schema PostgreSQL khi API đầu tiên kết nối (có PostgreSQL advisory lock để tránh hai request tạo bảng đồng thời).
- Chuyển các endpoint đăng ký, đăng nhập, refresh token, hồ sơ, dashboard, nhật ký nước/ngủ/vận động, mục tiêu hằng ngày, nhắc nhở, lịch sử chat, chat AI và đăng ký thiết bị push sang truy vấn PostgreSQL.
- `backend/worker.py` định tuyến `/api/*` sang Neon; `/admin/*` vẫn giữ WSGI/Django trong giai đoạn chuyển tiếp.
- Giữ nguyên Worker `healthcareai-new`, Hyperdrive ID `7997246bd02440d5bbab89c01b326137` và D1 binding hiện có. Không xóa D1.
- Thêm `asyncpg` vào `pyproject.toml` và `backend/requirements.txt`.
- Giữ nguyên giao diện frontend.

## Chưa hoàn tất / cần kiểm thử trước khi deploy
- `uv.lock` chưa được tái tạo trong môi trường đóng mạng. Trước khi chạy build/deploy, chạy `uv lock` trong WSL có Internet để cập nhật lockfile theo `pyproject.toml`.
- Endpoint `/api/push/test/` hiện trả HTTP 501; sender FCM chưa được chuyển khỏi Django ORM.
- Cron nhắc nhở đang tạm dừng có chủ đích để không tiếp tục đọc/ghi D1 qua Django ORM. Cần chuyển sender FCM và cron jobs sang Neon trước khi bật lại.
- Django Admin vẫn chạy qua WSGI/D1 và chưa được chuyển sang Neon; không dùng Admin để quản lý dữ liệu Neon.
- Chưa chạy được kiểm thử tích hợp thực tế với Neon/Hyperdrive từ môi trường này. Cần chạy migration schema và smoke test trên môi trường test trước khi deploy.
- Schema tạo tự động trong lần gọi API đầu tiên. Có thể xem cấu trúc SQL tại `NEON_SCHEMA.sql`.

## Lệnh chuẩn bị trong WSL
```bash
cd ~/HealthCareAI_Cloudflare_NEW/HealthCareAI_Cloudflare_NEW
uv lock
npm install
npm --prefix frontend install
npm --prefix frontend run build
```

## Kiểm tra bắt buộc trước deploy
1. Đảm bảo Worker Secret `DJANGO_SECRET_KEY` đang được cấu hình.
2. Kiểm tra Hyperdrive `HYPERDRIVE` trỏ đúng Neon project/branch/database.
3. Gọi đăng ký tài khoản thử, đăng nhập, refresh token.
4. Kiểm tra tạo/đọc/sửa/xóa hồ sơ, logs, reminders, daily goal và chat.
5. Kiểm tra dữ liệu được tạo trong Neon, không phải D1.
6. Chỉ deploy sau khi các bước trên thành công. Không xóa D1 cho tới khi xác nhận dữ liệu cũ không cần giữ và toàn bộ luồng đã chạy ổn định.
