import logging

from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .models import FuelStation

logger = logging.getLogger(__name__)


@require_GET
def health(request):
    """
    GET /api/health/ -> 200 when the app can serve trips, 503 when it cannot.

    Checks the two things every request needs: the database holds fuel stations,
    and the cache (Redis in production) answers. It never calls the routing API,
    so a load balancer or Docker can poll it as often as it likes. It is a plain
    Django view, so the route rate limit does not apply to it.
    """
    checks = {}
    try:
        stations = FuelStation.objects.count()
        checks["database"] = "ok" if stations else "no fuel stations loaded"
    except Exception:
        logger.exception("Health check: database failed")
        checks["database"] = "unavailable"
    try:
        cache.set("health:ping", 1, timeout=10)
        checks["cache"] = "ok" if cache.get("health:ping") == 1 else "unavailable"
    except Exception:
        logger.exception("Health check: cache failed")
        checks["cache"] = "unavailable"

    healthy = all(value == "ok" for value in checks.values())
    return JsonResponse({"status": "ok" if healthy else "error", "checks": checks}, status=200 if healthy else 503)


def not_found(request, exception=None):
    """Unknown URLs get the API's error shape instead of Django's HTML page."""
    return JsonResponse({"error": "Not found."}, status=404)


def server_error(request):
    """Unhandled errors get the API's error shape. The traceback goes to the log, never to the client."""
    return JsonResponse({"error": "Internal server error."}, status=500)
