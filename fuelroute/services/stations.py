"""
Finding fuel stations along a route.

All stations are kept in memory as numpy arrays, so searching them takes
a few milliseconds instead of a database query per request.
"""
import threading
from dataclasses import dataclass

import numpy as np
from django.db.models import Count, Max
from scipy.spatial import cKDTree

from fuelroute.models import FuelStation

from .geometry import chord_to_miles, miles_to_chord, to_unit_vectors


@dataclass
class StationIndex:
    """Every station as parallel arrays: position i in each array is the same station."""

    opis_ids: np.ndarray
    prices: np.ndarray          # USD per gallon
    unit_vectors: np.ndarray    # positions as 3D points, for the KD-tree
    details: list               # per station: dict of opis_id, name, address, city, state, price, lat, lng
    version: str = ""           # changes whenever the stations in the database change

    def __len__(self):
        return len(self.opis_ids)


@dataclass
class Candidate:
    """A station close enough to the route to be used as a fuel stop."""

    station: int            # position in the StationIndex
    mile_marker: float      # how far along the route it is
    off_route_miles: float  # how far it is from the route
    price: float


_index = None
_index_lock = threading.Lock()


def get_station_index():
    """
    Load all stations from the database once, then reuse them for every request.

    `load_fuel_stations` runs in another process, so it cannot clear this copy
    itself. Instead each call checks a cheap version of the data (one small
    query) and loads the stations again when it has changed.
    """
    global _index
    version = station_data_version()
    if _index is None or _index.version != version:
        with _index_lock:
            if _index is None or _index.version != version:
                _index = _load_station_index(version)
    return _index


def station_data_version():
    """
    A short string that changes whenever the stations change. `load_fuel_stations`
    deletes every row and inserts them again, so the highest id always moves.
    """
    stats = FuelStation.objects.aggregate(last_id=Max("id"), count=Count("id"))
    return f"{stats['last_id'] or 0}-{stats['count']}"


def reset_station_index():
    """Forget the loaded stations in this process (used by tests). Other processes notice a reload by its version."""
    global _index
    with _index_lock:
        _index = None


def _load_station_index(version):
    rows = FuelStation.objects.values("opis_id", "name", "address", "city", "state", "price", "lat", "lng")
    details = [{**row, "price": float(row["price"])} for row in rows]

    return StationIndex(
        opis_ids=np.array([d["opis_id"] for d in details], dtype=int),
        prices=np.array([d["price"] for d in details], dtype=float),
        unit_vectors=to_unit_vectors(
            np.array([d["lat"] for d in details], dtype=float),
            np.array([d["lng"] for d in details], dtype=float),
        ),
        details=details,
        version=version,
    )


def find_stations_near_route(route_lats, route_lngs, route_miles, index, max_distance_miles):
    """
    Return every station within `max_distance_miles` of the route, sorted by
    mile marker (and by price for stations at the same mile marker).

    How: we put all route points in a KD-tree and ask it which stations have a
    route point close enough. The mile marker of the closest route point becomes
    the station's mile marker.

    A route can pass the same station twice (it loops, or comes back along a
    parallel road). The station is then returned once per pass, so the planner
    can use it on either.
    """
    if len(index) == 0:
        return []

    route_points = to_unit_vectors(route_lats, route_lngs)
    tree = cKDTree(route_points)
    radius = miles_to_chord(max_distance_miles)
    distances, _ = tree.query(index.unit_vectors, k=1, distance_upper_bound=radius)
    near = np.flatnonzero(np.isfinite(distances))  # inf means "nothing close enough"
    if len(near) == 0:
        return []

    candidates = []
    for station, point_ids in zip(near, tree.query_ball_point(index.unit_vectors[near], radius)):
        point_ids = np.asarray(point_ids)
        point_ids = point_ids[np.argsort(route_miles[point_ids])]
        chords = np.linalg.norm(route_points[point_ids] - index.unit_vectors[station], axis=1)

        # Split into passes wherever the route leaves the circle for longer than its radius.
        gaps = np.diff(route_miles[point_ids]) > max_distance_miles
        for pass_ids, pass_chords in zip(np.split(point_ids, np.flatnonzero(gaps) + 1),
                                         np.split(chords, np.flatnonzero(gaps) + 1)):
            closest = int(np.argmin(pass_chords))
            candidates.append(Candidate(
                station=int(station),
                mile_marker=float(route_miles[pass_ids[closest]]),
                off_route_miles=float(chord_to_miles(pass_chords[closest])),
                price=float(index.prices[station]),
            ))

    candidates.sort(key=lambda c: (c.mile_marker, c.price))
    return candidates


def drop_pricier_neighbours(candidates, window_miles):
    """
    Remove a station if there is a cheaper one within `window_miles` of it along the route.

    Many stations share the same city (and so the same position), and nobody wants a
    plan that stops 3 miles later to save a cent. Removing them also makes the
    planner much faster. `candidates` must be sorted by mile marker.
    """
    if window_miles <= 0:
        return list(candidates)

    return [
        station for i, station in enumerate(candidates)
        if not _has_better_neighbour(candidates, i, window_miles)
    ]


def _has_better_neighbour(candidates, i, window_miles):
    station = candidates[i]

    # The list is sorted by mile marker, so we only need to look left and right
    # until we are further away than the window.
    for step in (-1, 1):
        j = i + step
        while 0 <= j < len(candidates):
            other = candidates[j]
            if abs(other.mile_marker - station.mile_marker) > window_miles:
                break
            if other.price < station.price:
                return True
            if other.price == station.price and j < i:
                return True  # same price: keep only the first one
            j += step
    return False
