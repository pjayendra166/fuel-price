"""
Plan the fuel stops for one trip, start to finish.

    route points ──► mile markers ──► stations near the route ──► drop pricier neighbours ──► fuel plan
"""
from dataclasses import dataclass, field

from django.conf import settings

from .fuel_planner import NoFeasiblePlan, plan_fuel_stops
from .geometry import route_with_mile_markers
from .stations import drop_pricier_neighbours, find_stations_near_route


@dataclass
class FuelStop:
    station: int            # position in the StationIndex
    mile_marker: float
    off_route_miles: float
    price: float
    gallons: float

    @property
    def cost(self):
        return self.gallons * self.price


@dataclass
class TripPlan:
    distance_miles: float
    stops: list = field(default_factory=list)

    @property
    def total_gallons(self):
        return sum(stop.gallons for stop in self.stops)

    @property
    def total_cost(self):
        return sum(stop.cost for stop in self.stops)


def plan_trip(route_points, distance_miles, station_index):
    """Return a TripPlan. Raises NoFeasiblePlan if the trip can't be done with the vehicle's range."""
    lats, lngs, miles = route_with_mile_markers(route_points, distance_miles)

    candidates = find_stations_near_route(lats, lngs, miles, station_index, settings.ROUTE_CORRIDOR_MILES)
    shortlist = drop_pricier_neighbours(candidates, settings.THIN_WINDOW_MILES)

    try:
        purchases = _plan(shortlist, distance_miles)
    except NoFeasiblePlan:
        # Dropping stations can, in rare cases, leave a gap longer than the range.
        # If so, try again with every station.
        if len(shortlist) == len(candidates):
            raise
        shortlist = candidates
        purchases = _plan(shortlist, distance_miles)

    plan = TripPlan(distance_miles=distance_miles)
    for position, gallons in purchases:
        candidate = shortlist[position]
        plan.stops.append(FuelStop(
            station=candidate.station,
            mile_marker=candidate.mile_marker,
            off_route_miles=candidate.off_route_miles,
            price=candidate.price,
            gallons=gallons,
        ))
    return plan


def _plan(candidates, distance_miles):
    return plan_fuel_stops(
        [c.mile_marker for c in candidates],
        [c.price for c in candidates],
        distance_miles,
        range_miles=settings.VEHICLE_RANGE_MILES,
        mpg=settings.VEHICLE_MPG,
        start_search_miles=settings.START_SEARCH_MILES,
        stop_penalty=settings.STOP_PENALTY_USD,
    )
