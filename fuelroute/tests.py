import io
import os
import tempfile
import threading
import time
from decimal import Decimal
from unittest import mock

import numpy as np
import polyline
import requests
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .models import FuelStation
from .services.fuel_planner import NoFeasiblePlan, cost_of, plan_fuel_stops
from .services.geocode import LocationError, geocode
from .services.geometry import haversine_miles, route_with_mile_markers, simplify_line, to_unit_vectors
from .services import router
from .services.router import RoutingError, get_route
from .services.trip_planner import plan_trip
from .services.stations import (
    Candidate, StationIndex, drop_pricier_neighbours, find_stations_near_route, reset_station_index,
)

# The assignment's vehicle: 500 mile range, 10 mpg. First stop within 50 miles.
VEHICLE = dict(range_miles=500, mpg=10, start_search_miles=50)


class FuelPlannerTests(SimpleTestCase):

    def test_short_trip_buys_everything_at_the_cheapest_nearby_station(self):
        # Stations at mile 5 ($3) and mile 100 ($4); trip of 300 miles = 30 gallons.
        purchases = plan_fuel_stops([5, 100], [3.0, 4.0], 300, **VEHICLE)
        self.assertEqual(purchases, [(0, 30.0)])

    def test_first_stop_must_be_near_the_start(self):
        # The $2 station at mile 60 is too far for an empty tank, so we start at mile 40 ($3).
        purchases = plan_fuel_stops([0, 40, 60], [4.0, 3.0, 2.0], 200, **VEHICLE)
        self.assertEqual([station for station, _ in purchases], [1, 2])
        self.assertAlmostEqual(purchases[0][1], 6.0)   # miles 0-60 paid at $3
        self.assertAlmostEqual(purchases[1][1], 14.0)  # miles 60-200 paid at $2

    def test_buys_just_enough_to_reach_a_cheaper_station(self):
        purchases = dict(plan_fuel_stops([0, 300, 600], [4.0, 3.0, 3.5], 900, **VEHICLE))
        self.assertAlmostEqual(purchases[0], 30.0)  # only enough for the 300 miles to the $3 station
        self.assertAlmostEqual(purchases[1], 50.0)  # cheapest around: fill the tank
        self.assertAlmostEqual(purchases[2], 10.0)  # the last 100 miles

    def test_fills_up_when_the_next_stations_are_more_expensive(self):
        purchases = dict(plan_fuel_stops([0, 450, 480], [2.0, 5.0, 4.0], 800, **VEHICLE))
        self.assertAlmostEqual(purchases[0], 50.0)  # full tank at $2
        self.assertNotIn(1, purchases)              # skip the $5 station
        self.assertAlmostEqual(purchases[2], 30.0)  # 20 miles left in the tank, need 300 more

    def test_gap_longer_than_the_range_is_impossible(self):
        with self.assertRaises(NoFeasiblePlan):
            plan_fuel_stops([0, 600], [3.0, 3.0], 900, **VEHICLE)

    def test_no_station_near_the_start_is_impossible(self):
        with self.assertRaises(NoFeasiblePlan):
            plan_fuel_stops([80], [3.0], 200, **VEHICLE)

    def test_same_cost_as_the_classic_greedy_algorithm(self):
        # Without a stop penalty our planner must find the cheapest plan.
        # We check it against a simple, well-known algorithm on random trips.
        rng = np.random.default_rng(0)
        for _ in range(20):
            markers = sorted([0.0] + list(rng.uniform(0, 2500, 120)))
            prices = list(rng.uniform(3, 5, len(markers)))
            purchases = plan_fuel_stops(markers, prices, 2500, **VEHICLE)

            self.assertAlmostEqual(sum(g for _, g in purchases), 250.0, places=4)
            self.assertAlmostEqual(cost_of(purchases, prices), greedy_cost(markers, prices, 2500), places=4)

    def test_many_stations_are_planned_quickly(self):
        # The fallback in plan_trip uses every station near the route (about 300
        # for a coast-to-coast trip). The old O(n^3) planner took 17 s for 600.
        rng = np.random.default_rng(1)
        markers = sorted([1.0] + list(rng.uniform(0, 2800, 599)))
        prices = list(rng.uniform(3, 5, 600))

        started = time.perf_counter()
        plan_fuel_stops(markers, prices, 2800, **VEHICLE, stop_penalty=5)
        self.assertLess(time.perf_counter() - started, 3.0)

    def test_stop_penalty_avoids_stops_that_save_almost_nothing(self):
        # Every 100 miles the price drops by one cent.
        markers, prices = [0, 100, 200, 300], [3.00, 2.99, 2.98, 2.97]

        cheapest = plan_fuel_stops(markers, prices, 400, **VEHICLE)
        practical = plan_fuel_stops(markers, prices, 400, **VEHICLE, stop_penalty=5)

        self.assertEqual(len(cheapest), 4)
        self.assertEqual(len(practical), 1)
        self.assertLess(cost_of(practical, prices) - cost_of(cheapest, prices), 5)


def greedy_cost(markers, prices, trip_miles, range_miles=500, mpg=10, start_search_miles=50):
    """
    The textbook greedy algorithm for this problem, used only to check our planner:
    - if a cheaper station is in range, buy just enough to get there;
    - otherwise, if the finish is in range, buy just enough to finish;
    - otherwise fill up and go to the cheapest station in range.
    """
    first_stops = [s for s in range(len(markers)) if markers[s] <= start_search_miles]
    here = min(first_stops, key=lambda s: prices[s])
    cost = markers[here] / mpg * prices[here]
    fuel = 0.0  # in miles

    while True:
        in_range = [
            s for s in range(here + 1, len(markers))
            if markers[s] <= markers[here] + range_miles and markers[s] < trip_miles
        ]
        cheaper = [s for s in in_range if prices[s] < prices[here]]

        if cheaper:
            there = cheaper[0]
            distance = markers[there] - markers[here]
            buy = max(0.0, distance - fuel)
            fuel = fuel + buy - distance
        elif trip_miles <= markers[here] + range_miles:
            buy = max(0.0, trip_miles - markers[here] - fuel)
            return cost + buy / mpg * prices[here]
        else:
            there = min(in_range, key=lambda s: (prices[s], -markers[s]))
            buy = range_miles - fuel
            fuel = range_miles - (markers[there] - markers[here])

        cost += buy / mpg * prices[here]
        here = there


class StationShortlistTests(SimpleTestCase):

    def test_keeps_only_the_cheapest_station_in_each_stretch(self):
        candidates = [
            Candidate(station=0, mile_marker=0, off_route_miles=0, price=3.1),
            Candidate(station=1, mile_marker=5, off_route_miles=0, price=3.0),   # cheapest nearby
            Candidate(station=2, mile_marker=8, off_route_miles=0, price=3.2),
            Candidate(station=3, mile_marker=40, off_route_miles=0, price=3.5),  # alone, so kept
            Candidate(station=4, mile_marker=40, off_route_miles=0, price=3.5),  # same as 3: duplicate
        ]
        kept = drop_pricier_neighbours(candidates, window_miles=10)
        self.assertEqual([c.station for c in kept], [1, 3])


class StationsNearRouteTests(SimpleTestCase):

    def index_of(self, stations):
        """stations: list of (lat, lng, price)."""
        lats, lngs, prices = (np.array(column, dtype=float) for column in zip(*stations))
        return StationIndex(
            opis_ids=np.arange(len(stations)), prices=prices,
            unit_vectors=to_unit_vectors(lats, lngs), details=[{} for _ in stations],
        )

    def test_finds_stations_in_the_corridor_with_their_mile_marker(self):
        lats, lngs, miles = route_with_mile_markers([(40.0, -100.0), (40.0, -95.0)], total_miles=265)
        index = self.index_of([(40.05, -97.5, 3.0), (41.0, -97.5, 3.0)])  # 3.5 miles off, 69 miles off
        [found] = find_stations_near_route(lats, lngs, miles, index, max_distance_miles=10)
        self.assertEqual(found.station, 0)
        self.assertAlmostEqual(found.mile_marker, 132.5, delta=1.5)
        self.assertAlmostEqual(found.off_route_miles, 3.5, delta=0.2)

    def test_a_station_passed_twice_is_found_on_both_passes(self):
        # Out and back: east for ~265 miles, then west again on a road 2 miles north.
        out_and_back = [(40.0, -100.0), (40.0, -95.0), (40.03, -95.0), (40.03, -100.0)]
        lats, lngs, miles = route_with_mile_markers(out_and_back, total_miles=532)
        index = self.index_of([(40.015, -99.0, 3.0), (40.015, -95.1, 3.0)])

        found = find_stations_near_route(lats, lngs, miles, index, max_distance_miles=10)
        by_station = {}
        for candidate in found:
            by_station.setdefault(candidate.station, []).append(round(candidate.mile_marker))
        # Station 0 sits near mile 53 going out and near mile 479 coming back.
        self.assertEqual(len(by_station[0]), 2)
        self.assertAlmostEqual(by_station[0][0], 53, delta=2)
        self.assertAlmostEqual(by_station[0][1], 479, delta=2)
        # Station 1 is at the turn: both passes are within 10 miles of each other, so it is one stop.
        self.assertEqual(len(by_station[1]), 1)


@override_settings(THIN_WINDOW_MILES=10, START_SEARCH_MILES=50, STOP_PENALTY_USD=5, ROUTE_CORRIDOR_MILES=10)
class TripPlannerTests(SimpleTestCase):

    def test_falls_back_to_every_station_when_thinning_leaves_no_first_stop(self):
        # A 300-mile straight route. Stations at mile ~45 ($3.10) and ~52 ($3.00):
        # thinning drops the first (a cheaper one is 7 miles on), but the second is
        # past the 50-mile limit for an empty tank, so only the fallback can plan this.
        start, finish = (40.0, -100.0), (40.0, -100.0 + 300 / 52.99)
        miles_per_degree = float(haversine_miles(40.0, -100.0, 40.0, -99.0))
        stations = [(40.0, -100.0 + 45 / miles_per_degree, 3.10), (40.0, -100.0 + 52 / miles_per_degree, 3.00)]
        lats, lngs, prices = (np.array(column, dtype=float) for column in zip(*stations))
        index = StationIndex(
            opis_ids=np.arange(2), prices=prices, unit_vectors=to_unit_vectors(lats, lngs), details=[{}, {}],
        )
        distance = float(haversine_miles(*start, *finish))

        lats, lngs, miles = route_with_mile_markers([start, finish], distance)
        candidates = find_stations_near_route(lats, lngs, miles, index, max_distance_miles=10)
        self.assertEqual([c.station for c in drop_pricier_neighbours(candidates, 10)], [1])  # station 0 thinned out

        plan = plan_trip([start, finish], distance, index)

        # Station 0 is back. The trip fits in one tank, and stopping again at mile 52
        # would save ~$2.50, less than the $5 stop penalty: one stop.
        self.assertEqual([stop.station for stop in plan.stops], [0])
        self.assertAlmostEqual(plan.stops[0].gallons, distance / 10, places=6)


class LoadFuelStationsTests(TestCase):

    def test_loads_the_csv_and_reports_what_it_skipped(self):
        rows = [
            "opis_id,name,address,city,state,rack_id,price",
            '7,WOODSHED OF BIG CABIN,"I-44, EXIT 283",Big Cabin,OK,307,3.007',
            '7,WOODSHED OF BIG CABIN,"I-44, EXIT 283",Big Cabin,OK,307,2.990',  # same station, cheaper: keep this
            "8,NOWHERE STOP,I-1,Atlantis,ZZ,1,3.00",                            # unknown city
            "9,BAD PRICE,I-2,Tomah,WI,,n/a",                                    # bad price
            "10,KWIK TRIP,I-94,Tomah,WI,,3.287",                                # no rack id
        ]
        FuelStation.objects.create(opis_id=999, name="old", address="", city="X", state="NE",
                                   price=Decimal("1"), lat=40, lng=-100)
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as file:
            file.write("\n".join(rows) + "\n")
        self.addCleanup(os.remove, file.name)

        out, err = io.StringIO(), io.StringIO()
        call_command("load_fuel_stations", csv=file.name, stdout=out, stderr=err)

        self.assertIn("Loaded 2 fuel stations (2 skipped)", out.getvalue())
        self.assertIn("unknown city Atlantis", err.getvalue())
        self.assertIn("9: bad id or price", err.getvalue())
        stations = {s.opis_id: s for s in FuelStation.objects.all()}
        self.assertEqual(set(stations), {7, 10})                 # the old rows are replaced
        self.assertEqual(stations[7].price, Decimal("2.990"))
        self.assertEqual(stations[7].rack_id, 307)
        self.assertIsNone(stations[10].rack_id)
        self.assertAlmostEqual(stations[10].lat, geocode("Tomah, WI")[0])


class GeometryTests(SimpleTestCase):

    def test_adds_points_on_long_straight_segments(self):
        # One straight segment of ~265 miles; we want a point about every mile.
        lats, lngs, miles = route_with_mile_markers([(40.0, -100.0), (40.0, -95.0)], total_miles=300)
        self.assertGreater(len(lats), 200)
        self.assertAlmostEqual(miles[-1], 300)  # scaled to the real driving distance
        self.assertTrue(np.all(np.diff(miles) > 0))

    def test_simplify_line_drops_points_on_a_straight_line(self):
        line = [(40.0, -100.0 + i * 0.01) for i in range(101)] + [(41.0, -99.0)]
        self.assertEqual(simplify_line(line).tolist(), [[40.0, -100.0], [40.0, -99.0], [41.0, -99.0]])

    def test_haversine(self):
        # One degree of longitude at the equator is about 69 miles.
        self.assertAlmostEqual(float(haversine_miles(0, 0, 0, 1)), 69.09, places=1)


class GeocodeTests(SimpleTestCase):

    def test_lat_lng(self):
        self.assertEqual(geocode("40.7128, -74.0060"), (40.7128, -74.006))

    def test_lat_lng_written_in_other_common_ways(self):
        for text in ["+40.7128,-74.006", "40.7128 -74.006", " 40.7128 ,  -74.006 ", "40.7128, -74.006"]:
            with self.subTest(text=text):
                self.assertEqual(geocode(text), (40.7128, -74.006))
        self.assertEqual(geocode("40,-74."), (40.0, -74.0))

    def test_state_written_with_dots(self):
        self.assertEqual(geocode("Washington, D.C."), geocode("Washington, DC"))

    def test_city_and_state(self):
        lat, lng = geocode("chicago, il")
        self.assertAlmostEqual(lat, 41.8, places=0)
        self.assertAlmostEqual(lng, -87.7, places=0)

    def test_short_words_are_expanded(self):
        self.assertEqual(geocode("St Louis, MO"), geocode("Saint Louis, MO"))

    def test_rejects_bad_input(self):
        for text in ["", "Nowhere", "Atlantis, ZZ", "51.5,-0.12"]:  # the last one is London
            with self.subTest(text=text), self.assertRaises(LocationError):
                geocode(text)

    def test_rejects_points_in_canada_mexico_and_the_bahamas(self):
        # All of these are inside a simple bounding box around the USA.
        places = {
            "Montreal": "45.5017,-73.5673", "Toronto": "43.6532,-79.3832", "Vancouver": "49.2827,-123.1207",
            "Windsor ON (1 mile from Detroit)": "42.3149,-83.0364", "Sarnia": "42.9745,-82.4066",
            "Tijuana": "32.5149,-117.0382", "Ciudad Juarez": "31.6904,-106.4245", "Matamoros": "25.8690,-97.5027",
            "Monterrey": "25.6866,-100.3161", "Nassau": "25.0343,-77.3963", "Whitehorse": "60.7212,-135.0568",
        }
        for name, text in places.items():
            with self.subTest(name), self.assertRaises(LocationError):
                geocode(text)

    def test_accepts_us_points_next_to_the_border_and_coast(self):
        places = {
            "Detroit": "42.3314,-83.0458", "San Ysidro": "32.5550,-117.0470", "El Paso": "31.7619,-106.4850",
            "Brownsville": "25.9017,-97.4975", "Calexico": "32.6789,-115.4989", "Buffalo": "42.8864,-78.8784",
            "Point Roberts": "48.9857,-123.0779", "Key West": "24.5551,-81.7800", "Juneau": "58.3019,-134.4197",
            "Honolulu": "21.3069,-157.8583", "Anchorage": "61.2181,-149.9003", "San Juan PR": "18.4655,-66.1057",
            "Attu AK (east of the 180th meridian)": "52.84,173.18",
        }
        for name, text in places.items():
            with self.subTest(name):
                geocode(text)  # must not raise

    def test_us_border_village_by_name(self):
        # Sweet Grass, MT sits on the 49th parallel, inside the generalised Canadian outline.
        lat, _ = geocode("Sweet Grass, MT")
        self.assertAlmostEqual(lat, 49.0, places=0)


# A fake straight route along latitude 40, from longitude -100 to -90 (about 530 miles).
FAKE_ROUTE = {
    "distance_miles": 530.0,
    "points": [(40.0, -100.0 + i * 0.5) for i in range(21)],
    "cached": False,
}


@override_settings(ROUTE_CORRIDOR_MILES=10)
class RoutePlanApiTests(TestCase):

    def setUp(self):
        cache.clear()
        reset_station_index()
        self.addCleanup(reset_station_index)

        # Four stations on the route...
        for opis_id, lng, price in [(1, -99.9, "3.50"), (2, -97.0, "3.00"), (3, -95.0, "3.90"), (4, -93.0, "9.99")]:
            FuelStation.objects.create(
                opis_id=opis_id, name=f"Station {opis_id}", address="I-80", city="X", state="NE",
                price=Decimal(price), lat=40.0, lng=lng,
            )
        # ...and a very cheap one far away from it, which must be ignored.
        FuelStation.objects.create(
            opis_id=99, name="Far away", address="", city="Y", state="TX",
            price=Decimal("1.00"), lat=30.0, lng=-97.0,
        )
        self.url = reverse("route-plan")

    def post(self, data):
        return self.client.post(self.url, data, content_type="application/json")

    @mock.patch("fuelroute.views.get_route", return_value=FAKE_ROUTE)
    def test_returns_a_plan(self, _):
        response = self.post({"start": "40,-100", "finish": "40,-90"})
        self.assertEqual(response.status_code, 200, response.content)

        body = response.json()
        self.assertEqual([s["opis_id"] for s in body["fuel_stops"]], [1, 2])
        self.assertAlmostEqual(body["total_gallons"], 53.0, places=1)
        # The totals add up exactly to the numbers shown per stop.
        self.assertEqual(body["total_fuel_cost"], round(sum(s["cost"] for s in body["fuel_stops"]), 2))
        self.assertEqual(body["total_gallons"], round(sum(s["gallons"] for s in body["fuel_stops"]), 2))
        self.assertEqual(body["map"]["type"], "FeatureCollection")
        self.assertEqual(body["map"]["features"][0]["geometry"]["type"], "LineString")
        self.assertEqual(body["meta"]["routing_api_calls"], 1)

    @mock.patch("fuelroute.views.get_route", return_value=FAKE_ROUTE)
    def test_repeat_request_is_served_from_cache(self, get_route):
        first = self.post({"start": "40,-100", "finish": "40,-90"}).json()
        second = self.post({"start": "40,-100", "finish": "40,-90"}).json()

        self.assertEqual(get_route.call_count, 1)
        self.assertTrue(second["meta"]["plan_cached"])
        self.assertEqual(second["meta"]["routing_api_calls"], 0)
        self.assertEqual(first["fuel_stops"], second["fuel_stops"])

    @mock.patch("fuelroute.views.get_route", return_value=FAKE_ROUTE)
    def test_get_with_query_params(self, _):
        response = self.client.get(self.url, {"start": "40,-100", "finish": "40,-90"})
        self.assertEqual(response.status_code, 200, response.content)

    def test_unknown_place_is_400(self):
        response = self.post({"start": "Atlantis, ZZ", "finish": "40,-90"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

    def test_missing_fields_is_400(self):
        response = self.post({})
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["error"], "Invalid request.")
        self.assertEqual(set(body["details"]), {"start", "finish"})

    def test_same_start_and_finish_is_400(self):
        response = self.post({"start": "40,-95", "finish": "40.0,-95.0"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("same place", response.json()["error"])

    @mock.patch("fuelroute.views.get_route", return_value=FAKE_ROUTE)
    def test_reloaded_prices_are_used_without_a_restart(self, _):
        first = self.post({"start": "40,-100", "finish": "40,-90"}).json()
        self.assertEqual(first["fuel_stops"][1]["price_per_gallon"], 3.00)

        # What load_fuel_stations does in another process: replace the rows.
        old = FuelStation.objects.get(opis_id=2)
        old.delete()
        FuelStation.objects.create(
            opis_id=2, name="Station 2", address="I-80", city="X", state="NE",
            price=Decimal("3.25"), lat=old.lat, lng=old.lng,
        )

        response = self.post({"start": "40,-100", "finish": "40,-90"})
        self.assertEqual(response.status_code, 200, response.content)
        second = response.json()
        self.assertFalse(second["meta"]["plan_cached"])
        self.assertEqual(second["fuel_stops"][1]["price_per_gallon"], 3.25)

    @mock.patch("fuelroute.views.get_route", return_value=FAKE_ROUTE)
    def test_station_removed_after_planning_does_not_break_the_response(self, _):
        self.post({"start": "40,-100", "finish": "40,-90"})
        FuelStation.objects.filter(opis_id=1).delete()
        FuelStation.objects.create(
            opis_id=5, name="Station 5", address="I-80", city="X", state="NE",
            price=Decimal("3.40"), lat=40.0, lng=-99.9,
        )
        response = self.post({"start": "40,-100", "finish": "40,-90"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([s["opis_id"] for s in response.json()["fuel_stops"]], [5, 2])

    @override_settings(ROUTE_RATE_LIMIT="2/minute")
    @mock.patch("fuelroute.views.get_route", return_value=FAKE_ROUTE)
    def test_too_many_requests_from_one_client_is_429(self, _):
        responses = [self.post({"start": "40,-100", "finish": "40,-90"}) for _ in range(3)]
        self.assertEqual([r.status_code for r in responses], [200, 200, 429])
        self.assertIn("throttled", responses[2].json()["error"])

    @mock.patch("fuelroute.views.get_route", return_value=FAKE_ROUTE)
    def test_impossible_trip_is_422(self, _):
        FuelStation.objects.filter(opis_id__in=[2, 3, 4]).delete()  # leaves a 530-mile gap
        response = self.post({"start": "40,-100", "finish": "40,-90"})
        self.assertEqual(response.status_code, 422)


def ors_response(status_code=200, body=None):
    response = mock.Mock(status_code=status_code, ok=200 <= status_code < 300, text=str(body))
    if body is ValueError:
        response.json.side_effect = ValueError("not JSON")
        return response
    response.json.return_value = body if body is not None else {
        "features": [{
            "geometry": {"coordinates": [[-100.0, 40.0], [-90.0, 40.0]]},
            "properties": {"summary": {"distance": 530.0}},
        }],
    }
    return response


@override_settings(ORS_API_KEY="test-key", ORS_DAILY_LIMIT=100)
class RouterTests(SimpleTestCase):

    def setUp(self):
        cache.clear()

    @override_settings(ORS_DAILY_LIMIT=2)
    @mock.patch("fuelroute.services.router._session.post", return_value=ors_response())
    def test_daily_budget_stops_calls_to_the_routing_api(self, post):
        get_route((40.0, -100.0), (40.0, -90.0))
        get_route((40.0, -100.0), (40.0, -91.0))
        with self.assertRaises(RoutingError) as raised:
            get_route((40.0, -100.0), (40.0, -92.0))

        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(post.call_count, 2)
        # A trip already in the cache still works.
        self.assertTrue(get_route((40.0, -100.0), (40.0, -90.0))["cached"])

    @mock.patch("fuelroute.services.router._session.post", return_value=ors_response())
    def test_cached_route_is_identical_to_the_fresh_one(self, post):
        fresh = get_route((40.0, -100.0), (40.0, -90.0))
        cached = get_route((40.0, -100.0), (40.0, -90.0))
        self.assertEqual((fresh["cached"], cached["cached"]), (False, True))
        self.assertEqual(fresh["points"], cached["points"])
        self.assertEqual(fresh["points"], [(40.0, -100.0), (40.0, -90.0)])
        self.assertEqual(post.call_count, 1)

    @mock.patch("fuelroute.services.router._session.post", return_value=ors_response())
    def test_waits_for_a_route_another_request_is_fetching(self, post):
        # Another worker holds the lock and stores the route a moment later.
        key = router._cache_key((40.0, -100.0), (40.0, -90.0))
        cache.add(f"{key}:lock", 1)
        stored = {"distance_miles": 530.0, "polyline": polyline.encode([(40.0, -100.0), (40.0, -90.0)], 5)}
        threading.Timer(0.3, cache.set, args=(key, stored)).start()

        route = get_route((40.0, -100.0), (40.0, -90.0))
        self.assertTrue(route["cached"])
        self.assertEqual(post.call_count, 0)

    def test_routing_errors_map_to_the_right_status(self):
        cases = [
            ("too long", ors_response(400, {"error": {"code": 2004, "message": "limits"}}), 422, "longer"),
            ("no road near a point", ors_response(404, {"error": {"code": 2010, "message": "x"}}), 422, "No road"),
            ("no route", ors_response(404, {"error": {"code": 2009, "message": "x"}}), 422, "No drivable"),
            ("our request was bad", ors_response(400, {"error": {"code": 2003, "message": "x"}}), 502, "error (400)"),
            ("not JSON", ors_response(500, ValueError), 502, "error (500)"),
            ("key rejected", ors_response(403, {}), 502, "not configured"),
            ("rate limited", ors_response(429, {}), 503, "rate limit"),
            ("bad body", ors_response(200, {"features": []}), 502, "Unexpected"),
            ("empty line", ors_response(200, {"features": [{"geometry": {"coordinates": []},
                                                            "properties": {"summary": {"distance": 0}}}]}), 502, "Unexpected"),
            ("one point", ors_response(200, {"features": [{"geometry": {"coordinates": [[-100.0, 40.0]]},
                                                           "properties": {"summary": {"distance": 1}}}]}), 502, "Unexpected"),
            ("junk points", ors_response(200, {"features": [{"geometry": {"coordinates": [None, 5]},
                                                             "properties": {"summary": {"distance": 1}}}]}), 502, "Unexpected"),
        ]
        for name, response, status_code, message in cases:
            with self.subTest(name), mock.patch("fuelroute.services.router._session.post", return_value=response):
                cache.clear()
                with self.assertRaises(RoutingError) as raised:
                    get_route((40.0, -100.0), (40.0, -90.0))
                self.assertEqual(raised.exception.status, status_code)
                self.assertIn(message, str(raised.exception))

    def test_network_errors_do_not_leak_details(self):
        cache.clear()
        failure = requests.ConnectionError("HTTPSConnectionPool(host='internal-host', port=443)")
        with mock.patch("fuelroute.services.router._session.post", side_effect=failure), \
                self.assertLogs("fuelroute.services.router", "ERROR"), \
                self.assertRaises(RoutingError) as raised:
            get_route((40.0, -100.0), (40.0, -90.0))
        self.assertEqual(raised.exception.status, 502)
        self.assertNotIn("internal-host", str(raised.exception))

        with mock.patch("fuelroute.services.router._session.post", side_effect=requests.Timeout()), \
                self.assertRaises(RoutingError) as raised:
            get_route((40.0, -100.0), (40.0, -90.0))
        self.assertEqual(raised.exception.status, 504)


class HealthAndErrorPageTests(TestCase):

    def setUp(self):
        cache.clear()

    def test_health_is_503_until_stations_are_loaded(self):
        response = self.client.get(reverse("health"))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["checks"]["database"], "no fuel stations loaded")

        FuelStation.objects.create(
            opis_id=1, name="S", address="", city="X", state="NE", price=Decimal("3.00"), lat=40.0, lng=-99.0,
        )
        response = self.client.get(reverse("health"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "checks": {"database": "ok", "cache": "ok"}})

    def test_health_is_503_when_the_cache_is_down(self):
        FuelStation.objects.create(
            opis_id=1, name="S", address="", city="X", state="NE", price=Decimal("3.00"), lat=40.0, lng=-99.0,
        )
        with mock.patch("fuelroute.health.cache.set", side_effect=ConnectionError("redis down")), \
                self.assertLogs("fuelroute.health", level="ERROR"):
            response = self.client.get(reverse("health"))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["checks"]["cache"], "unavailable")

    def test_unknown_url_is_a_json_404(self):
        response = self.client.get("/no-such-page/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "Not found."})

    def test_unhandled_error_is_a_json_500_without_details(self):
        self.client.raise_request_exception = False
        with mock.patch("fuelroute.views.geocode", side_effect=RuntimeError("secret internals")), \
                self.assertLogs("django.request", level="ERROR"):
            response = self.client.post(
                reverse("route-plan"), {"start": "a", "finish": "b"}, content_type="application/json",
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"error": "Internal server error."})
        self.assertNotIn("secret", response.content.decode())
