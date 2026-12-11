"""
Choosing where to buy fuel, and how much, along a route.

The problem
-----------
We have a list of stations along the route, each with a mile marker and a price.
The tank holds enough fuel for `range_miles`, and it starts empty.
We want the cheapest way to get to the end.

The idea
--------
A well-known fact about this problem: in the best plan, every time you stop you
either fill the tank completely, or buy just enough to reach your next stop.
(Buying any amount in between never helps: if the next stop is cheaper you
want to arrive there empty; if it is more expensive you want as much of this
cheaper fuel as the tank holds.)

That means you can only arrive at a station with:
  * an empty tank, or
  * a full tank minus the miles driven since the last stop.

So there are only a few possible "states" (station, fuel on arrival), and we
can try them all, cheapest first, like a shortest-path search. This is a
dynamic program.

Stop penalty
------------
The cheapest plan often makes extra short stops to save a cent per gallon.
`stop_penalty` adds a fixed cost per stop while planning (it is NOT added to the
fuel cost we report). With $5, NYC -> LA drops from 17 stops to 7 and the fuel
costs only about 1% more. With 0 you get the absolute cheapest plan.
"""
import bisect
import math
from dataclasses import dataclass

TINY = 1e-9  # to ignore floating point noise when comparing miles


class NoFeasiblePlan(Exception):
    """The trip cannot be done: somewhere the gap between stations is longer than the range."""


@dataclass
class Arrival:
    """The cheapest known way to arrive at a station with a given amount of fuel."""

    cost: float                  # money spent so far (fuel + stop penalties)
    previous: tuple | None       # (station, fuel_on_arrival) of the stop before, None for the first stop
    gallons_bought_there: float  # gallons bought at that previous stop to get here


def plan_fuel_stops(mile_markers, prices, trip_miles, *, range_miles, mpg, start_search_miles, stop_penalty=0.0):
    """
    mile_markers, prices: the candidate stations, sorted by mile marker.

    The tank starts empty. The first stop must be within `start_search_miles` of
    the start. The fuel used to drive there is paid at that first station's price.

    Returns a list of (station_position, gallons) for every station where fuel is bought.
    """
    station_count = len(mile_markers)

    # arrivals[s] maps "fuel in the tank on arrival (in miles)" -> best Arrival at station s.
    arrivals = [{} for _ in range(station_count)]

    # Step 1: possible first stops.
    first_stops = [s for s in range(station_count) if mile_markers[s] <= start_search_miles]
    if not first_stops:
        raise NoFeasiblePlan(f"No fuel station within {start_search_miles:g} miles of the start.")

    for s in first_stops:
        cost_to_get_here = mile_markers[s] / mpg * prices[s]
        arrivals[s][0.0] = Arrival(cost_to_get_here + stop_penalty, previous=None, gallons_bought_there=0.0)

    # Step 2: go through the stations in order. When we reach a station, every way of
    # arriving there is already known, because you can only arrive from earlier stations.
    best_finish = None  # (total cost, (station, fuel_on_arrival), gallons bought there)
    furthest_reached = 0.0

    for here in range(station_count):
        if not arrivals[here]:
            continue  # this station cannot be reached
        furthest_reached = mile_markers[here]
        price_per_mile = prices[here] / mpg
        miles_to_finish = trip_miles - mile_markers[here]

        # Every way of leaving costs `arrival.cost + (target - fuel) * price_per_mile`,
        # where only `target` depends on where we go. So rank the arrival states by
        # their "effective cost" `arrival.cost - fuel * price_per_mile`, and for each
        # later station use only the best state that can make that move. This gives
        # the same plans as trying every state, in O(n^2 log n) instead of O(n^3).
        states = sorted(arrivals[here].items())  # by fuel on arrival, smallest first
        fuels = [fuel for fuel, _ in states]
        effective = [arrival.cost - fuel * price_per_mile for fuel, arrival in states]

        # best_up_to[i]: position of the cheapest effective cost among states[0..i].
        best_up_to = []
        for i, value in enumerate(effective):
            best_up_to.append(i if i == 0 or value < effective[best_up_to[-1]] else best_up_to[-1])

        # Option A: buy what we need and drive straight to the destination.
        if miles_to_finish <= range_miles + TINY:
            for fuel_on_arrival, arrival in states:
                miles_to_buy = max(0.0, miles_to_finish - fuel_on_arrival)
                total = arrival.cost + miles_to_buy * price_per_mile
                if best_finish is None or total < best_finish[0]:
                    best_finish = (total, (here, fuel_on_arrival), miles_to_buy / mpg)

        # B2 (fill the tank) is possible from states that are not already full.
        not_full = bisect.bisect_left(fuels, range_miles - TINY)
        fill_from = best_up_to[not_full - 1] if not_full else None

        # Option B: drive on to a later station.
        for there in range(here + 1, station_count):
            distance = mile_markers[there] - mile_markers[here]
            if distance > range_miles + TINY or mile_markers[there] >= trip_miles:
                break  # out of range; the list is sorted, so the rest are too

            # B1: buy just enough to arrive there with an empty tank
            # (only from states with less fuel than the distance).
            can_buy = bisect.bisect_left(fuels, distance - TINY)
            if can_buy:
                i = best_up_to[can_buy - 1]
                _keep_if_cheaper(
                    arrivals[there], fuel=0.0,
                    cost=effective[i] + distance * price_per_mile + stop_penalty,
                    previous=(here, fuels[i]), gallons=(distance - fuels[i]) / mpg,
                )

            # B2: fill the tank and arrive there with what is left.
            if fill_from is not None:
                i = fill_from
                _keep_if_cheaper(
                    arrivals[there], fuel=round(range_miles - distance, 6),
                    cost=effective[i] + range_miles * price_per_mile + stop_penalty,
                    previous=(here, fuels[i]), gallons=(range_miles - fuels[i]) / mpg,
                )

    if best_finish is None:
        raise NoFeasiblePlan(
            f"Cannot complete the trip with a {range_miles:g}-mile range: "
            f"no fuel station within reach after mile {furthest_reached:.0f}."
        )

    # Step 3: walk back from the finish to the first stop to see what was bought where.
    _, state, gallons = best_finish
    return _collect_purchases(arrivals, state, gallons, mile_markers, mpg)


def _keep_if_cheaper(arrivals_at_station, fuel, cost, previous, gallons):
    current = arrivals_at_station.get(fuel)
    if current is None or cost < current.cost:
        arrivals_at_station[fuel] = Arrival(cost, previous, gallons)


def _collect_purchases(arrivals, last_state, gallons_at_last, mile_markers, mpg):
    gallons_by_station = {}
    state, gallons = last_state, gallons_at_last

    while state is not None:
        station, fuel_on_arrival = state
        gallons_by_station[station] = gallons_by_station.get(station, 0.0) + gallons

        arrival = arrivals[station][fuel_on_arrival]
        if arrival.previous is None:
            # First stop: it also pays for the fuel used to drive there from the start.
            gallons_by_station[station] += mile_markers[station] / mpg

        state, gallons = arrival.previous, arrival.gallons_bought_there

    return [(station, g) for station, g in sorted(gallons_by_station.items()) if g > TINY]


def cost_of(purchases, prices):
    """Total money spent for a list of (station_position, gallons)."""
    return math.fsum(gallons * prices[station] for station, gallons in purchases)
