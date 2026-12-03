import hmac
import logging
import os
from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def run_database_migrations(request):
    expected = getattr(settings, "DB_MIGRATION_TOKEN", "")
    supplied = request.headers.get("X-DB-Migration-Token", "")

    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return JsonResponse({"ok": False, "error": "Not found"}, status=404)

    output = StringIO()

    previous_value = os.environ.get("DJANGO_ALLOW_ASYNC_UNSAFE")

    try:
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"

        call_command(
            "migrate",
            interactive=False,
            verbosity=2,
            stdout=output,
        )

    except Exception:
        logger.exception("D1 database migration failed")
        return JsonResponse({
            "ok": False,
            "error": "Migration failed. Check Worker logs.",
            "output": output.getvalue()[-6000:],
        }, status=500)

    finally:
        if previous_value is None:
            os.environ.pop("DJANGO_ALLOW_ASYNC_UNSAFE", None)
        else:
            os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = previous_value

    return JsonResponse({
        "ok": True,
        "output": output.getvalue()[-6000:],
    })
