from django.conf import settings
from rest_framework.throttling import SimpleRateThrottle


class RouteRateThrottle(SimpleRateThrottle):
    """
    Limit how often one client (by IP) may ask for a route: `ROUTE_RATE_LIMIT`,
    e.g. "60/hour". Without it, anyone could use up the routing API's daily
    quota by asking for slightly different coordinates in a loop.

    The rate is read from settings on every request (not once at import),
    so it can be changed in tests and through the environment.
    """

    scope = "route"

    def get_rate(self):
        return settings.ROUTE_RATE_LIMIT or None  # empty = no limit

    def allow_request(self, request, view):
        # SimpleRateThrottle reads the rate in __init__; read it again in case settings changed.
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}
