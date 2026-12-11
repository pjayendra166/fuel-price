"""
Turn "City, ST" or "lat,lng" into coordinates, using data/uscities.csv.

Doing this offline means we never call an external geocoding API:
the routing API is the only external call a request makes.
"""
import csv
import json
import re
from functools import lru_cache

import numpy as np
from django.conf import settings

# Words that are often shortened in city names, e.g. "S Coffeyville" or "St Louis".
SHORT_WORDS = {
    "S": "SOUTH",
    "N": "NORTH",
    "E": "EAST",
    "W": "WEST",
    "ST": "SAINT",
    "STE": "SAINTE",
    "FT": "FORT",
    "MT": "MOUNT",
}

# Two numbers separated by a comma or a space, e.g. "40.71,-74.00", "40, -74",
# "+40.71 -74" or "40.71 -74.00".
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
LAT_LNG_PATTERN = re.compile(rf"^\s*({NUMBER})\s*(?:,|\s)\s*({NUMBER})\s*$")


class LocationError(ValueError):
    """The text could not be turned into a place inside the USA."""


def geocode(text):
    """Return (lat, lng) for "City, ST" or "lat,lng". Raises LocationError if that fails."""
    if not text or not text.strip():
        raise LocationError("Location is required.")

    match = LAT_LNG_PATTERN.match(text)
    if match:
        lat = float(match.group(1))
        lng = float(match.group(2))
        if not is_in_usa(lat, lng):
            raise LocationError(f"Location '{text}' is outside the USA.")
        return lat, lng

    lat, lng = _geocode_city(text)
    # A US city from our own list: skip the neighbour test (villages on the border
    # fall inside the generalised Canadian outline), but still catch rows whose
    # coordinates are plainly wrong (a few in uscities.csv point into the ocean).
    if not is_in_usa(lat, lng, known_us_place=True):
        raise LocationError(f"No usable coordinates for '{text}'.")
    return lat, lng


def _geocode_city(text):
    if "," not in text:
        raise LocationError(
            f"Could not understand location '{text}'. Use 'City, ST' (e.g. 'Dallas, TX') or 'lat,lng'."
        )

    city, state = text.rsplit(",", 1)
    city, state = city.strip(), state.replace(".", "").strip()  # "D.C." -> "DC"
    if not city or len(state) != 2:
        raise LocationError(
            f"Could not understand location '{text}'. Use 'City, ST' (e.g. 'Dallas, TX') or 'lat,lng'."
        )

    coordinates = find_city(city, state)
    if coordinates is None:
        raise LocationError(f"Unknown US city '{text}'.")
    return coordinates


def find_city(city, state):
    """
    Return (lat, lng) of a US city, or None if we don't know it.
    If the exact name is not found, we try again with short words written out
    ("S Coffeyville" -> "SOUTH COFFEYVILLE").
    """
    cities = load_cities()
    state = state.strip().upper()
    name = clean_city_name(city)

    found = cities.get((name, state))
    if found is None:
        found = cities.get((expand_short_words(name), state))
    return found


@lru_cache(maxsize=1)
def load_cities():
    """Read the CSV once and keep it in memory as {(CITY NAME, ST): (lat, lng)}."""
    cities = {}
    with open(settings.US_CITIES_CSV, newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            key = (clean_city_name(row["city_key"]), row["state_id"].strip().upper())
            if key not in cities:  # keep the first one if a name appears twice
                cities[key] = (float(row["lat"]), float(row["lng"]))
    return cities


def clean_city_name(name):
    """'St. Louis ' -> 'ST LOUIS' (upper case, no dots, single spaces)."""
    return " ".join(name.replace(".", " ").upper().split())


def expand_short_words(name):
    return " ".join(SHORT_WORDS.get(word, word) for word in name.split())


# The border file is generalised (1:10m), so a coastal town can sit just outside
# its outline. A point this close to the US edge still counts, unless it is
# inside a neighbouring country (Windsor ON is 1 mile from Detroit).
COAST_TOLERANCE_MILES = 3.0
MILES_PER_DEGREE_LAT = 69.17


def is_in_usa(lat, lng, known_us_place=False):
    """
    True if the point lies inside the USA (states and territories), using the
    border polygons in data/usa_boundary.json. A bounding box is not enough:
    it would let in Toronto, Montreal, Vancouver, Tijuana or Monterrey.

    known_us_place: the point is a US city from our own list, so do not reject
    it for being inside a neighbour's (generalised) outline.
    """
    boundary = load_usa_boundary()
    if not known_us_place and _inside(lat, lng, boundary["neighbours"]):
        return False
    if _inside(lat, lng, boundary["usa"]):
        return True
    return _miles_to_edge(lat, lng, boundary["usa"], COAST_TOLERANCE_MILES) <= COAST_TOLERANCE_MILES


def _inside(lat, lng, rings):
    """Even-odd rule over every ring, so a point inside a hole (a lake) counts as outside."""
    crossings = 0
    for ring in rings:
        min_lng, min_lat, max_lng, max_lat = ring["bbox"]
        if min_lat <= lat <= max_lat and min_lng <= lng <= max_lng and _inside_ring(lng, lat, ring["x"], ring["y"]):
            crossings += 1
    return crossings % 2 == 1


def _inside_ring(px, py, x, y):
    """Ray casting: count the ring's edges crossed by a ray going east from the point."""
    x1, y1, x2, y2 = x[:-1], y[:-1], x[1:], y[1:]
    straddles = (y1 > py) != (y2 > py)
    if not straddles.any():
        return False
    x1, y1, x2, y2 = x1[straddles], y1[straddles], x2[straddles], y2[straddles]
    crossing_x = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
    return int(np.count_nonzero(px < crossing_x)) % 2 == 1


def _miles_to_edge(lat, lng, rings, search_miles):
    """Distance in miles from the point to the nearest ring edge (flat-earth, fine for a few miles)."""
    miles_per_degree_lng = MILES_PER_DEGREE_LAT * np.cos(np.radians(lat))
    margin_lat = search_miles / MILES_PER_DEGREE_LAT
    margin_lng = search_miles / max(miles_per_degree_lng, 1e-6)
    best = np.inf
    for ring in rings:
        min_lng, min_lat, max_lng, max_lat = ring["bbox"]
        if not (min_lat - margin_lat <= lat <= max_lat + margin_lat and min_lng - margin_lng <= lng <= max_lng + margin_lng):
            continue
        ax = (ring["x"][:-1] - lng) * miles_per_degree_lng
        ay = (ring["y"][:-1] - lat) * MILES_PER_DEGREE_LAT
        dx = (ring["x"][1:] - lng) * miles_per_degree_lng - ax
        dy = (ring["y"][1:] - lat) * MILES_PER_DEGREE_LAT - ay
        length_sq = dx * dx + dy * dy
        t = np.clip(-(ax * dx + ay * dy) / np.where(length_sq == 0, 1, length_sq), 0, 1)
        best = min(best, float(np.hypot(ax + t * dx, ay + t * dy).min()))
    return best


@lru_cache(maxsize=1)
def load_usa_boundary():
    """Read the border polygons once: {"usa": rings, "neighbours": rings}, each ring with its bounding box."""
    with open(settings.USA_BOUNDARY_JSON, encoding="utf-8") as file:
        data = json.load(file)

    def to_rings(rings):
        result = []
        for coordinates in rings:
            points = np.asarray(coordinates, dtype=float)
            x, y = points[:, 0], points[:, 1]
            result.append({"x": x, "y": y, "bbox": (x.min(), y.min(), x.max(), y.max())})
        return result

    return {"usa": to_rings(data["usa"]), "neighbours": to_rings(data["neighbours"])}
