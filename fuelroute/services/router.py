import logging
import time
from datetime import datetime, timezone

import polyline
import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

_session = requests.Session()  # reuses the HTTPS connection between requests


class RoutingError(Exception):
    """Raised when a route cannot be produced. `status` is the HTTP code our API should return."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _cache_key(start, finish):
    return f"route:v2:{start[0]:.4f},{start[1]:.4f}:{finish[0]:.4f},{finish[1]:.4f}"


def get_route(start, finish):
    """
    start, finish: (lat, lng) tuples.
    Returns {"distance_miles": float, "points": [(lat, lng), ...], "cached": bool}.
    Makes at most ONE external API call; repeat requests are served from cache.

    If another request is already fetching the same route, wait for its answer
    instead of calling the API a second time.
    """
    key = _cache_key(start, finish)
    cached = _read_cached(key)
    if cached:
        return cached

    lock_key = f"{key}:lock"
    lock_seconds = settings.ORS_TIMEOUT_SECONDS + 5
    if not cache.add(lock_key, 1, timeout=lock_seconds):
        # Someone else is fetching it. Wait until it is cached, or until they give up.
        deadline = time.monotonic() + lock_seconds
        while time.monotonic() < deadline:
            time.sleep(0.2)
            cached = _read_cached(key)
            if cached:
                return cached
            if cache.get(lock_key) is None:
                break  # they failed; try ourselves

    try:
        route = _call_openrouteservice(start, finish)
        stored = {"distance_miles": route["distance_miles"], "polyline": polyline.encode(route["points"], 5)}
        cache.set(key, stored)
    finally:
        cache.delete(lock_key)
    return {**_decode(stored), "cached": False}


def _read_cached(key):
    stored = cache.get(key)
    return {**_decode(stored), "cached": True} if stored else None


def _decode(stored):
    """
    Routes are cached as an encoded polyline (5 decimals, about 1 metre): roughly
    5 times smaller than a list of floats. A fresh route is decoded the same way,
    so a plan never depends on whether its route came from the cache.
    """
    return {"distance_miles": stored["distance_miles"], "points": polyline.decode(stored["polyline"], 5)}


def _use_daily_budget():
    """
    Count one ORS call against today's budget (`ORS_DAILY_LIMIT`, per UTC day).
    Refuse once it is used up, so a flood of new trips cannot exhaust the API key
    for everyone. Failed calls count too, because ORS counts them.
    """
    limit = settings.ORS_DAILY_LIMIT
    if limit <= 0:
        return
    key = f"ors_calls:{datetime.now(timezone.utc):%Y-%m-%d}"
    cache.add(key, 0, timeout=2 * 24 * 60 * 60)
    try:
        used = cache.incr(key)
    except ValueError:  # the key expired between add() and incr()
        cache.set(key, 1, timeout=2 * 24 * 60 * 60)
        used = 1
    if used > limit:
        logger.warning("ORS daily budget of %d calls used up", limit)
        raise RoutingError("Daily routing limit reached. Repeat trips still work; try a new trip tomorrow.", status=503)


# ORS error codes (in the JSON body of a 4xx) that are about the trip, not about us.
ORS_ERRORS_ABOUT_THE_TRIP = {
    2004: "This trip is longer than the routing service allows (about 3,700 miles).",
    2009: "No drivable route found between these locations.",
    2010: "No road found near one of the locations.",
}


def _error_from_ors(resp):
    """
    Turn an ORS error into a RoutingError. ORS uses 400/404 both for "this trip
    cannot be routed" (our client's problem: 422) and for "the request was
    malformed" (our problem: 502), so look at its error code to tell them apart.
    """
    try:
        error = resp.json().get("error", {})
        code = error.get("code") if isinstance(error, dict) else None
    except (ValueError, AttributeError):
        code = None

    if code in ORS_ERRORS_ABOUT_THE_TRIP:
        return RoutingError(ORS_ERRORS_ABOUT_THE_TRIP[code], status=422)

    logger.error("ORS error: HTTP %s, code %s, body %.500s", resp.status_code, code, resp.text)
    return RoutingError(f"Routing service error ({resp.status_code}).", status=502)


def _call_openrouteservice(start, finish):
    if not settings.ORS_API_KEY:
        raise RoutingError("ORS_API_KEY is not set. Add it to your .env file.", status=500)

    _use_daily_budget()

    url = f"{settings.ORS_BASE_URL}/v2/directions/driving-car/geojson"
    body = {
        "coordinates": [[start[1], start[0]], [finish[1], finish[0]]],  # ORS wants [lng, lat]
        "units": "mi",
        "instructions": False,  # we only need the line and distance, so keep the response small
    }

    t0 = time.perf_counter()
    try:
        resp = _session.post(
            url,
            json=body,
            headers={"Authorization": settings.ORS_API_KEY, "Accept": "application/geo+json"},
            timeout=settings.ORS_TIMEOUT_SECONDS,
        )
    except requests.Timeout:
        raise RoutingError("Routing service timed out.", status=504)
    except requests.RequestException:
        # The details (host, socket error) go to the log, not to the client.
        logger.exception("ORS request failed")
        raise RoutingError("Routing service unavailable.", status=502)
    finally:
        logger.info("ORS call took %.0f ms", (time.perf_counter() - t0) * 1000)

    if resp.status_code in (401, 403):
        logger.error("ORS rejected the API key (HTTP %s). Check ORS_API_KEY.", resp.status_code)
        raise RoutingError("Routing service is not configured correctly.", status=502)
    if resp.status_code == 429:
        raise RoutingError("Routing API rate limit reached. Try again later.", status=503)
    if not resp.ok:
        raise _error_from_ors(resp)

    try:
        feature = resp.json()["features"][0]
        coords = feature["geometry"]["coordinates"]          # [[lng, lat], ...]
        distance = float(feature["properties"]["summary"]["distance"])  # miles, because units=mi
        points = [(float(lat), float(lng)) for lng, lat, *_ in coords]  # (lat, lng) for the rest of our code
    except (ValueError, KeyError, IndexError, TypeError):
        logger.error("Unexpected ORS response: %.500s", resp.text)
        raise RoutingError("Unexpected response from routing service.", status=502)

    if len(points) < 2 or distance <= 0:
        logger.error("ORS returned an empty route: %d points, %s miles", len(points), distance)
        raise RoutingError("Unexpected response from routing service.", status=502)

    return {"distance_miles": round(distance, 2), "points": points}