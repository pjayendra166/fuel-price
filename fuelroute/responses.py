"""Turns a TripPlan into the JSON the API returns."""
from django.conf import settings

from .services.geometry import simplify_line


def build_response(start_text, start, finish_text, finish, route, plan, station_index):
    fuel_stops = describe_fuel_stops(plan, station_index)

    return {
        "start": {"query": start_text, "lat": start[0], "lng": start[1]},
        "finish": {"query": finish_text, "lat": finish[0], "lng": finish[1]},
        "distance_miles": round(plan.distance_miles, 1),
        "vehicle": {"range_miles": settings.VEHICLE_RANGE_MILES, "mpg": settings.VEHICLE_MPG},
        # Totals are the sums of the rounded per-stop numbers, so they always add up.
        "total_gallons": round(sum(stop["gallons"] for stop in fuel_stops), 2),
        "total_fuel_cost": round(sum(stop["cost"] for stop in fuel_stops), 2),
        "fuel_stops": fuel_stops,
        "map": build_map(route["points"], start, finish, fuel_stops),
    }


def describe_fuel_stops(plan, station_index):
    # The station details come from the same in-memory copy the plan was made
    # from, so they always match it (no database lookup that could miss).
    result = []
    for number, stop in enumerate(plan.stops, start=1):
        station = station_index.details[stop.station]
        result.append({
            "stop": number,
            "opis_id": station["opis_id"],
            "name": station["name"],
            "address": station["address"],
            "city": station["city"],
            "state": station["state"],
            "lat": station["lat"],
            "lng": station["lng"],
            "price_per_gallon": station["price"],
            "mile_marker": round(stop.mile_marker, 1),
            "off_route_miles": round(stop.off_route_miles, 1),
            "gallons": round(stop.gallons, 2),
            "cost": round(stop.cost, 2),
        })
    return result


def build_map(route_points, start, finish, fuel_stops):
    """
    A GeoJSON FeatureCollection: the route line, the start, the finish and each fuel stop.
    Paste it into https://geojson.io to see it. The colour properties follow the
    "simplestyle" convention that geojson.io understands.
    """
    # GeoJSON wants [lng, lat], and 5 decimals (~1 metre) is plenty.
    line = [[round(lng, 5), round(lat, 5)] for lat, lng in simplify_line(route_points).tolist()]

    features = [
        {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": line},
            "properties": {"kind": "route", "stroke": "#2563eb", "stroke-width": 4},
        },
        point_feature(start, {"kind": "start", "marker-color": "#16a34a", "marker-symbol": "s"}),
        point_feature(finish, {"kind": "finish", "marker-color": "#dc2626", "marker-symbol": "f"}),
    ]

    for stop in fuel_stops:
        features.append(point_feature((stop["lat"], stop["lng"]), {
            "kind": "fuel_stop",
            "stop": stop["stop"],
            "name": stop["name"],
            "price_per_gallon": stop["price_per_gallon"],
            "gallons": stop["gallons"],
            "cost": stop["cost"],
            "marker-color": "#f59e0b",
            "marker-symbol": "fuel",
        }))

    return {"type": "FeatureCollection", "features": features}


def point_feature(lat_lng, properties):
    lat, lng = lat_lng
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lng, lat]},
        "properties": properties,
    }
