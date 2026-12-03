
import os
import logging
import base64
import hmac
import secrets
from urllib.parse import urlsplit

# Django ORM đồng bộ đang chạy bên trong Cloudflare Python Worker.
os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from django.core.wsgi import get_wsgi_application
from django.db import IntegrityError
from workers import WorkerEntrypoint, Response, wsgi

logger = logging.getLogger(__name__)
application = get_wsgi_application()

# Giữ cùng thuật toán/định dạng mật khẩu với Django PBKDF2PasswordHasher mặc định.
# Web Crypto được dùng vì Pyodide trên Cloudflare không cung cấp
# hashlib.pbkdf2_hmac trong runtime hiện tại.
PBKDF2_ITERATIONS = 100_000


async def _pbkdf2_sha256(password: str, salt: str, iterations: int) -> bytes:
    iterations = int(iterations)

    if iterations < 1 or iterations > 2_000_000:
        raise ValueError("PBKDF2 iteration count không hợp lệ.")

    # Web Crypto trên Cloudflare giới hạn tối đa 100.000 vòng.
    # Hash cũ có số vòng lớn hơn được xác minh bằng PBKDF2-HMAC-SHA256
    # thuần Python để giữ khả năng đăng nhập tài khoản hiện có.
    if iterations > 100_000:
        import hashlib

        password_bytes = password.encode("utf-8")
        salt_bytes = salt.encode("utf-8")

        u = hmac.new(
            password_bytes,
            salt_bytes + b"\\x00\\x00\\x00\\x01",
            hashlib.sha256,
        ).digest()

        result = bytearray(u)

        for _ in range(iterations - 1):
            u = hmac.new(password_bytes, u, hashlib.sha256).digest()
            for index in range(len(result)):
                result[index] ^= u[index]

        return bytes(result)

    from js import Object, Uint8Array, crypto
    from pyodide.ffi import to_js

    password_bytes = Uint8Array.new(list(password.encode("utf-8")))
    salt_bytes = Uint8Array.new(list(salt.encode("utf-8")))

    import_params = to_js(
        {"name": "PBKDF2"},
        dict_converter=Object.fromEntries
    )

    key = await crypto.subtle.importKey(
        "raw",
        password_bytes,
        import_params,
        False,
        to_js(["deriveBits"])
    )

    derive_params = to_js(
        {
            "name": "PBKDF2",
            "salt": salt_bytes,
            "iterations": iterations,
            "hash": "SHA-256",
        },
        dict_converter=Object.fromEntries,
    )

    result = await crypto.subtle.deriveBits(derive_params, key, 256)
    return bytes(Uint8Array.new(result))


async def _make_password_hash(password: str) -> str:
    salt = secrets.token_urlsafe(16)
    digest = await _pbkdf2_sha256(password, salt, PBKDF2_ITERATIONS)
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${encoded}"


async def _check_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations_text, salt, expected = encoded.split("$", 3)

        if algorithm != "pbkdf2_sha256":
            return False

        iterations = int(iterations_text)

        if iterations < 1 or iterations > 2_000_000:
            return False

        actual = base64.b64encode(
            await _pbkdf2_sha256(password, salt, iterations)
        ).decode("ascii").rstrip("=")

        return hmac.compare_digest(actual, expected)

    except (TypeError, ValueError):
        return False


def _json_response(data, status=200):
    return Response.from_json(data, status=status)


async def _handle_worker_auth(request, path):
    """Xử lý auth trên Worker để tránh gọi hashlib.pbkdf2_hmac của Pyodide."""

    from django.contrib.auth import get_user_model
    from health.models import HealthProfile
    from rest_framework_simplejwt.tokens import RefreshToken

    User = get_user_model()

    try:
        payload = await request.json()
    except Exception:
        return _json_response(
            {"detail": "Dữ liệu JSON không hợp lệ."}, 400
        )

    if not isinstance(payload, dict):
        return _json_response(
            {"detail": "Dữ liệu gửi lên không hợp lệ."}, 400
        )

    if path == "/api/auth/register/":
        username = str(payload.get("username") or "").strip()
        email = str(payload.get("email") or "").strip()
        password = payload.get("password")
        full_name = str(payload.get("full_name") or "").strip()

        errors = {}

        if not username:
            errors["username"] = ["Trường này là bắt buộc."]
        elif len(username) > 150:
            errors["username"] = [
                "Tên đăng nhập không được vượt quá 150 ký tự."
            ]

        if not isinstance(password, str) or len(password) < 8:
            errors["password"] = [
                "Mật khẩu phải có ít nhất 8 ký tự."
            ]

        if email and len(email) > 254:
            errors["email"] = ["Email quá dài."]

        if errors:
            return _json_response(errors, 400)

        if User.objects.filter(username=username).exists():
            return _json_response(
                {"username": ["Tên đăng nhập đã tồn tại."]}, 400
            )

        try:
            encoded_password = await _make_password_hash(password)

            user = User(
                username=username,
                email=User.objects.normalize_email(email),
                password=encoded_password,
                is_active=True,
            )

            user.save(force_insert=True)
            HealthProfile.objects.create(
                user=user,
                full_name=full_name
            )

        except IntegrityError:
            return _json_response(
                {"username": ["Tên đăng nhập đã tồn tại."]}, 400
            )

        except Exception:
            logger.exception("Worker registration failed")
            return _json_response(
                {"detail": "Không thể tạo tài khoản lúc này."}, 500
            )

        return _json_response(
            {
                "id": user.pk,
                "username": user.username,
                "email": user.email,
                "full_name": full_name,
            },
            201,
        )

    if path == "/api/auth/token/":
        username = str(payload.get("username") or "").strip()
        password = payload.get("password")

        if not username or not isinstance(password, str):
            return _json_response(
                {
                    "detail": "Vui lòng nhập tên đăng nhập và mật khẩu."
                },
                400,
            )

        user = User.objects.filter(username=username).first()

        if (
            user is None
            or not user.is_active
            or not await _check_password(password, user.password)
        ):
            return _json_response(
                {
                    "detail": (
                        "No active account found with the given credentials"
                    )
                },
                401,
            )

        refresh = RefreshToken.for_user(user)

        return _json_response(
            {
                "refresh": str(refresh),
                "access": str(refresh.access_token),
            }
        )

    return None


class Default(WorkerEntrypoint):

    async def fetch(self, request):
        path = urlsplit(request.url).path

        is_backend_request = (
            path.startswith("/api/")
            or path == "/api"
            or path.startswith("/admin/")
            or path.startswith("/__ops/")
        )

        try:
            # Toàn bộ API ứng dụng dùng PostgreSQL qua Hyperdrive.
            # Django WSGI chỉ còn phục vụ /admin/ trong giai đoạn chuyển tiếp.
            if path.startswith("/api/") or path == "/api":
                from neon_api import handle_api
                return await handle_api(request, self.env)

            if path.startswith("/admin/") or path.startswith("/__ops/"):
                return await wsgi.fetch(application, request, self.env)

            return await self.env.ASSETS.fetch(request)

        except Exception:
            logger.exception("Worker request failed")

            return _json_response(
                {
                    "detail": "Lỗi máy chủ. Vui lòng thử lại sau."
                },
                500,
            )

    async def scheduled(self, controller, env, ctx):
        # Cron được giữ nguyên lịch nhưng tạm không gọi Django ORM/D1.
        # Luồng gửi FCM sẽ được nối lại sau khi chuyển sender sang Neon.
        logger.warning(
            "Neon migration: scheduled notifications are paused; "
            "no D1 ORM query was executed."
        )
