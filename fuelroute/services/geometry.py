"""
Small geometry helpers for working with a route on the Earth's surface.

A route is a list of (lat, lng) points, as returned by the routing service.
"""
import numpy as np

EARTH_RADIUS_MILES = 3958.8


def haversine_miles(lat1, lng1, lat2, lng2):
    """
    Great-circle distance in miles between two points.
    Works on single numbers and on numpy arrays (distance between each pair).
    """
    lat1, lng1, lat2, lng2 = map(np.radians, (lat1, lng1, lat2, lng2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lng2 - lng1) / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * np.arcsin(np.sqrt(a))


def to_unit_vectors(lat, lng):
    """
    Convert lat/lng (degrees) to 3D points on a sphere of radius 1.

    We do this because a KD-tree measures straight-line distance. On a sphere,
    the straight-line distance between two nearby points is almost the same as
    the distance along the surface, which is what we really want.
    """
    lat = np.radians(lat)
    lng = np.radians(lng)
    x = np.cos(lat) * np.cos(lng)
    y = np.cos(lat) * np.sin(lng)
    z = np.sin(lat)
    return np.column_stack((x, y, z))


def miles_to_chord(miles):
    """Distance along the surface -> straight-line distance on the unit sphere."""
    return 2 * np.sin(miles / (2 * EARTH_RADIUS_MILES))


def chord_to_miles(chord):
    """Straight-line distance on the unit sphere -> distance along the surface."""
    return 2 * EARTH_RADIUS_MILES * np.arcsin(np.clip(chord / 2, 0, 1))


def route_with_mile_markers(points, total_miles, spacing_miles=1.0):
    """
    Return the route as three arrays: lats, lngs and miles from the start.

    Two things happen here:

    1. Extra points are added so there is one at least every `spacing_miles`.
       The routing service sends few points on long straight roads, and a
       station next to the middle of such a road would otherwise look far
       away from the route.

    2. The mile markers are scaled so the last one equals `total_miles`, the
       real driving distance reported by the routing service (our straight
       segments are slightly shorter than the real road).
    """
    points = np.asarray(points, dtype=float)
    lats, lngs = points[:, 0], points[:, 1]

    # How far along the route each original point is.
    step_lengths = haversine_miles(lats[:-1], lngs[:-1], lats[1:], lngs[1:])
    miles = np.concatenate(([0.0], np.cumsum(step_lengths)))

    # Keep every original point, plus a new point every `spacing_miles`.
    extra_marks = np.arange(0.0, miles[-1], spacing_miles)
    all_marks = np.union1d(miles, extra_marks)
    dense_lats = np.interp(all_marks, miles, lats)
    dense_lngs = np.interp(all_marks, miles, lngs)

    if miles[-1] > 0:
        all_marks = all_marks * (total_miles / miles[-1])

    return dense_lats, dense_lngs, all_marks


def simplify_line(points, tolerance_degrees=0.0005):
    """
    Reduce the number of points in a line with the Douglas-Peucker algorithm.

    Points that lie (almost) on the straight line between their neighbours are
    dropped. A tolerance of 0.0005 degrees is roughly 50 metres, which is not
    visible on a map. We only use this to make the response smaller; all the
    distance maths uses the full route.
    """
    points = np.asarray(points, dtype=float)
    if len(points) <= 2:
        return points

    keep = np.zeros(len(points), dtype=bool)
    keep[0] = keep[-1] = True

    # Each entry is a (first, last) index pair of a part of the line still to check.
    # We use a list as a stack instead of recursion, because long routes would go too deep.
    to_check = [(0, len(points) - 1)]
    while to_check:
        first, last = to_check.pop()
        if last - first < 2:
            continue  # no points in between

        start, end = points[first], points[last]
        between = points[first + 1:last]
        distances = _distance_to_line(between, start, end)

        farthest = int(np.argmax(distances))
        if distances[farthest] > tolerance_degrees:
            # This point matters: keep it and check both halves separately.
            middle = first + 1 + farthest
            keep[middle] = True
            to_check.append((first, middle))
            to_check.append((middle, last))

    return points[keep]


def _distance_to_line(points, start, end):
    """Perpendicular distance from each point to the line through start and end."""
    direction = end - start
    length = np.hypot(direction[0], direction[1])
    offsets = points - start
    if length == 0:
        return np.hypot(offsets[:, 0], offsets[:, 1])
    cross = direction[0] * offsets[:, 1] - direction[1] * offsets[:, 0]
    return np.abs(cross) / length
