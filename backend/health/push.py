import os
import json
import time
import base64
from django.conf import settings
from .models import PushDevice

_firebase_app = None
_fcm_access_token = None
_fcm_token_expiry = 0


def _is_cloudflare():
    try:
        from workers import env
        return True
    except Exception:
        return False


def _get_worker_env(name, default=None):
    from workers import env
    try:
        value = getattr(env, name)
        return value if value is not None else default
    except Exception:
        return default


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _worker_request(url, options):
    from js import fetch, Object
    from pyodide.ffi import run_sync, to_js

    js_options = to_js(options, dict_converter=Object.fromEntries)
    response = run_sync(fetch(url, js_options))
    body = run_sync(response.text())

    try:
        parsed = json.loads(body) if body else {}
    except Exception:
        parsed = {"raw": str(body)[:500]}

    return int(response.status), parsed


def _get_service_account():
    encoded = _get_worker_env("FCM_SERVICE_ACCOUNT_B64")
    if not encoded:
        raise RuntimeError("Thiếu cấu hình FCM_SERVICE_ACCOUNT_B64 trong Worker.")

    try:
        raw = base64.b64decode(str(encoded).strip())
        account = json.loads(raw.decode("utf-8"))
    except Exception:
        raise RuntimeError("FCM_SERVICE_ACCOUNT_B64 không phải JSON Base64 hợp lệ.")

    required = ("project_id", "client_email", "private_key")
    if not all(account.get(key) for key in required):
        raise RuntimeError("Service Account thiếu project_id, client_email hoặc private_key.")

    return account


def _create_fcm_access_token(account):
    from js import crypto, Uint8Array, Object, btoa
    from pyodide.ffi import run_sync, to_js

    now = int(time.time())

    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": account["client_email"],
        "scope": "https://www.googleapis.com/auth/firebase.messaging",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }

    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode())
    )

    pem = account["private_key"]
    pem = pem.replace("-----BEGIN PRIVATE KEY-----", "")
    pem = pem.replace("-----END PRIVATE KEY-----", "")
    pem = "".join(pem.split())
    private_der = base64.b64decode(pem)

    key_options = to_js(
        {"name": "RSASSA-PKCS1-v1_5", "hash": "SHA-256"},
        dict_converter=Object.fromEntries,
    )

    key = run_sync(
        crypto.subtle.importKey(
            "pkcs8",
            Uint8Array.new(list(private_der)),
            key_options,
            False,
            to_js(["sign"]),
        )
    )

    sign_options = to_js(
        {"name": "RSASSA-PKCS1-v1_5"},
        dict_converter=Object.fromEntries,
    )

    signature_buffer = run_sync(
        crypto.subtle.sign(
            sign_options,
            key,
            Uint8Array.new(list(signing_input.encode("ascii"))),
        )
    )

    signature_array = Uint8Array.new(signature_buffer)
    binary_signature = "".join(chr(int(value)) for value in signature_array)
    signature_b64 = str(btoa(binary_signature)).replace("+", "-").replace("/", "_").rstrip("=")

    assertion = signing_input + "." + signature_b64

    import urllib.parse
    form = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    })

    status, result = _worker_request(
        "https://oauth2.googleapis.com/token",
        {
            "method": "POST",
            "headers": {
                "Content-Type": "application/x-www-form-urlencoded",
            },
            "body": form,
        },
    )

    if status != 200 or not result.get("access_token"):
        raise RuntimeError(
            "Google OAuth thất bại (HTTP "
            + str(status)
            + "): "
            + str(result.get("error_description") or result.get("error") or "Không lấy được access token")[:300]
        )

    return result["access_token"], int(result.get("expires_in", 3600))


def _get_fcm_access_token(account):
    global _fcm_access_token, _fcm_token_expiry

    if _fcm_access_token and time.time() < _fcm_token_expiry - 120:
        return _fcm_access_token

    token, expires_in = _create_fcm_access_token(account)
    _fcm_access_token = token
    _fcm_token_expiry = time.time() + expires_in
    return token


def _send_fcm_worker(device, title, body, account, access_token):
    project_id = account["project_id"]
    endpoint = (
        "https://fcm.googleapis.com/v1/projects/"
        + project_id
        + "/messages:send"
    )

    payload = {
        "message": {
            "token": device.token,
            "data": {
                "title": str(title),
                "body": str(body),
                "url": "/",
            },
            "webpush": {
                "headers": {
                    "Urgency": "high",
                    "TTL": "86400",
                },
            },
        }
    }

    status, result = _worker_request(
        endpoint,
        {
            "method": "POST",
            "headers": {
                "Authorization": "Bearer " + access_token,
                "Content-Type": "application/json",
            },
            "body": json.dumps(payload, ensure_ascii=False),
        },
    )

    if status in (200, 201):
        return True, False, None

    error = result.get("error", {})
    error_code = ""

    for detail in error.get("details", []):
        if detail.get("errorCode"):
            error_code = detail["errorCode"]
            break

    if error_code == "UNREGISTERED":
        return False, True, "Thiết bị đã hủy đăng ký nhận thông báo."

    message = error.get("message") or "FCM trả về HTTP " + str(status)
    return False, False, str(message)[:300]


def get_firebase_app():
    global _firebase_app

    if _firebase_app is not None:
        return _firebase_app

    if _is_cloudflare():
        raise RuntimeError("Cloudflare Workers sử dụng FCM HTTP v1, không sử dụng Firebase Admin SDK.")

    from pathlib import Path

    credential_path = os.getenv(
        "FIREBASE_SERVICE_ACCOUNT_FILE",
        "firebase-service-account.json",
    ).strip()

    path = Path(credential_path)

    if not path.is_absolute():
        path = settings.BASE_DIR / path

    if not path.is_file():
        raise RuntimeError(f"Không tìm thấy Firebase Service Account: {path}")

    import firebase_admin
    from firebase_admin import credentials

    _firebase_app = firebase_admin.initialize_app(
        credentials.Certificate(str(path))
    )

    return _firebase_app


def send_to_user(user, title, body):
    devices = list(
        PushDevice.objects.filter(user=user, active=True)
    )

    if not devices:
        return {
            "sent": 0,
            "failed": 0,
            "message": "Tài khoản chưa đăng ký thiết bị nhận thông báo.",
        }

    if _is_cloudflare():
        try:
            account = _get_service_account()
            access_token = _get_fcm_access_token(account)
        except Exception as exc:
            return {
                "sent": 0,
                "failed": len(devices),
                "message": "Không thể xác thực FCM: " + str(exc)[:300],
            }

        sent = 0
        failed = 0
        errors = []

        for device in devices:
            try:
                success, unregister, error = _send_fcm_worker(
                    device, title, body, account, access_token
                )

                if success:
                    sent += 1
                else:
                    failed += 1

                    if unregister:
                        device.active = False
                        device.save(update_fields=["active"])

                    if error:
                        errors.append(error)

            except Exception as exc:
                failed += 1
                errors.append(str(exc)[:200])

        return {
            "sent": sent,
            "failed": failed,
            "message": "; ".join(errors) if errors else "Gửi FCM thành công.",
        }

    from firebase_admin import messaging

    app = get_firebase_app()
    sent = 0
    failed = 0
    errors = []

    for device in devices:
        try:
            message = messaging.Message(
                data={
                    "title": str(title),
                    "body": str(body),
                    "url": "/",
                },
                token=device.token,
                webpush=messaging.WebpushConfig(
                    headers={
                        "Urgency": "high",
                        "TTL": "86400",
                    },
                    data={
                        "title": str(title),
                        "body": str(body),
                        "url": "/",
                    },
                ),
            )

            messaging.send(message, app=app)
            sent += 1

        except messaging.UnregisteredError:
            device.active = False
            device.save(update_fields=["active"])
            failed += 1
            errors.append("Có thiết bị đã hủy đăng ký nhận thông báo.")

        except Exception as exc:
            failed += 1
            errors.append(str(exc)[:200])

    return {
        "sent": sent,
        "failed": failed,
        "message": "; ".join(errors) if errors else "Gửi FCM thành công.",
    }
