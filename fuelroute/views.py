import time

from django.conf import settings
from django.core.cache import cache
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .responses import build_response
from .serializers import RouteRequestSerializer
from .services.fuel_planner import NoFeasiblePlan
from .services.geocode import LocationError, geocode
from .services.router import RoutingError, get_route
from .services.stations import get_station_index
from .services.trip_planner import plan_trip


class RoutePlanView(APIView):
    """
    Plan the cheapest fuel stops for a trip inside the USA.

        POST /api/route/   {"start": "New York, NY", "finish": "Los Angeles, CA"}
        GET  /api/route/?start=New York, NY&finish=Los Angeles, CA

    A location is either "City, ST" or "lat,lng".
    """

    def get(self, request):
        return self.plan(request.query_params)

    def post(self, request):
        return self.plan(request.data)

    def plan(self, data):
        started_at = time.perf_counter()

        # 1. Validate the input.
        serializer = RouteRequestSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        start_text = serializer.validated_data["start"]
        finish_text = serializer.validated_data["finish"]

        # 2. Turn the text into coordinates (offline, no API call).
        try:
            start = geocode(start_text)
            finish = geocode(finish_text)
        except LocationError as error:
            return error_response(str(error), status.HTTP_400_BAD_REQUEST)

        if start == finish:
            return error_response("Start and finish are the same place.", status.HTTP_400_BAD_REQUEST)

        # 3. Same trip asked before, with the same station data? Return the saved answer.
        station_index = get_station_index()
        cache_key = plan_cache_key(start, finish, station_index.version)
        saved = cache.get(cache_key)
        if saved is not None:
            body = {
                **saved,
                "start": {**saved["start"], "query": start_text},
                "finish": {**saved["finish"], "query": finish_text},
                "meta": {
                    "routing_api_calls": 0,
                    "route_cached": True,
                    "plan_cached": True,
                    "elapsed_ms": elapsed_ms(started_at),
                },
            }
            return Response(body)

        # 4. Get the driving route (the only external API call; it is cached too).
        try:
            route = get_route(start, finish)
        except RoutingError as error:
            return error_response(str(error), error.status)

        # 5. Pick the fuel stops.
        try:
            plan = plan_trip(route["points"], route["distance_miles"], station_index)
        except NoFeasiblePlan as error:
            return error_response(str(error), status.HTTP_422_UNPROCESSABLE_ENTITY)

        # 6. Build the response and save it for next time.
        body = build_response(start_text, start, finish_text, finish, route, plan, station_index)
        body["meta"] = {
            "routing_api_calls": 0 if route["cached"] else 1,
            "route_cached": route["cached"],
            "plan_cached": False,
            "elapsed_ms": elapsed_ms(started_at),
        }
        cache.set(cache_key, body)
        return Response(body)


def plan_cache_key(start, finish, station_data_version):
    """
    The same trip with the same settings and stations always gives the same answer.
    The settings and the station data version are part of the key, so changing
    one, or reloading the prices, never returns an old plan.
    """
    trip = f"{start[0]:.4f},{start[1]:.4f}:{finish[0]:.4f},{finish[1]:.4f}"
    knobs = "-".join(str(value) for value in (
        settings.VEHICLE_RANGE_MILES,
        settings.VEHICLE_MPG,
        settings.ROUTE_CORRIDOR_MILES,
        settings.START_SEARCH_MILES,
        settings.STOP_PENALTY_USD,
        settings.THIN_WINDOW_MILES,
    ))
    return f"plan:v2:{trip}:{knobs}:{station_data_version}"


def elapsed_ms(started_at):
    return round((time.perf_counter() - started_at) * 1000)


def error_response(message, http_status):
    return Response({"error": message}, status=http_status)
