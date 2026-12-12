# Fuel Route Planner API

A Django REST API. You give it a start and a finish inside the USA. It returns:

- the **driving route** as GeoJSON, ready to draw on a map;
- the **most cost-effective fuel stops** along it, for a vehicle with a **500-mile range**;
- the **total fuel cost** at **10 miles per gallon**.

Each new trip makes **one** call to the routing API ([OpenRouteService](https://openrouteservice.org)). A repeat trip makes **zero** calls and answers in a few milliseconds.

## Quick start

```bash
cp .env.example .env          # then put your free ORS key in ORS_API_KEY
docker compose up --build     # migrates, loads the 6,626 stations, serves on :8082 (gunicorn + Redis)
```

Get a free key at https://openrouteservice.org/dev/#/signup. The free tier allows 2,000 directions requests a day.

Run the tests:

```bash
docker compose run --rm web python manage.py test fuelroute
```

## API

### `POST /api/route/`

```json
{ "start": "New York, NY", "finish": "Los Angeles, CA" }
```

`GET /api/route/?start=New%20York%2C%20NY&finish=Los%20Angeles%2C%20CA` works too.

A location can be written as `"City, ST"` (`"Washington, D.C."` is fine) or as `"lat,lng"` (e.g. `"40.7128,-74.0060"`, `"+40.7128 -74.006"`). Both must be inside the USA (states and territories). The check uses the real border (`data/usa_boundary.json`, from Natural Earth), so Toronto, Tijuana or Windsor ON are refused even though they sit inside a box around the USA.

Response (shortened; the numbers are illustrative):

```json
{
  "start":  {"query": "New York, NY", "lat": 40.7554, "lng": -73.98286},
  "finish": {"query": "Los Angeles, CA", "lat": 34.03258, "lng": -118.28126},
  "distance_miles": 2795.8,
  "vehicle": {"range_miles": 500, "mpg": 10},
  "total_gallons": 279.58,
  "total_fuel_cost": 855.56,
  "fuel_stops": [
    {"stop": 1, "opis_id": 40084, "name": "7-ELEVEN #40084", "city": "Palisades Park", "state": "NJ",
     "price_per_gallon": 3.099, "mile_marker": 6.2, "off_route_miles": 4.9, "gallons": 39.53, "cost": 122.52, "lat": ..., "lng": ...},
    ...
  ],
  "map": { "type": "FeatureCollection", "features": [ "route LineString", "start", "finish", "fuel stop Points" ] },
  "meta": {"routing_api_calls": 1, "route_cached": false, "plan_cached": false, "elapsed_ms": 2859}
}
```

To see the map, paste `map` into https://geojson.io. It uses simplestyle colours: the route is blue, start green, finish red and fuel stops amber.

### `GET /api/health/`

Returns `200 {"status": "ok", "checks": {"database": "ok", "cache": "ok"}}` when the app can serve trips, and `503` if the stations are not loaded or the cache (Redis) is down. It never calls the routing API and is not rate limited, so a load balancer can poll it. The Docker image uses it as its `HEALTHCHECK`.

### Errors

Every error has the same shape: `{"error": "message"}`, including unknown URLs (404) and unexpected server errors (500, details only in the log). Invalid input also lists the problem per field under `"details"`.

| Status | When |
|---|---|
| 400 | missing field, unknown city, a point outside the USA, or start = finish |
| 422 | no drivable route, no road near a point, a trip longer than ORS allows (~3,700 mi), or a stretch with no station within 500 miles |
| 429 | this client sent more than `ROUTE_RATE_LIMIT` requests |
| 502/503/504 | the routing API failed, hit its rate limit (or our daily `ORS_DAILY_LIMIT`), or timed out |

## How it works

```
request ─► geocode (offline, uscities.csv) ─► route (1 ORS call, cached)
        ─► stations near the route (KD-tree) ─► thin ─► optimal plan (DP) ─► JSON + GeoJSON
```

1. **Stations are geocoded offline, once.** The price CSV has no coordinates. `load_fuel_stations` matches each station's city and state against `data/uscities.csv`, with a fallback for abbreviations such as `S Coffeyville → South Coffeyville`. It stores each station in SQLite at its city's centroid. All 6,626 stations match.
2. **Input geocoding is offline too.** The routing API is therefore the only external call.
3. **Stations along the route.** The route is filled in to one point per mile and given mile markers (haversine, scaled to the road distance ORS reports). A `scipy` KD-tree on 3D unit vectors finds every station within `ROUTE_CORRIDOR_MILES` (10) of the route in a few ms. Each station gets the mile marker of its closest route point. If the route passes the same station twice, it is a candidate on each pass.
4. **Thinning.** A station is dropped if a cheaper one lies within `THIN_WINDOW_MILES` (10) along the route. This removes same-city duplicates and shrinks the search.
5. **Optimal plan.** The planner is a dynamic program over *(station, fuel on arrival)*. It minimizes **fuel cost + `STOP_PENALTY_USD` per stop**. It relies on a known property of the fixed-tank refuelling problem: every stop either fills the tank or buys just enough to reach the next stop. So fuel on arrival is either 0 or `range − distance since the last fill-up`, which keeps the state space small. For each move only the best arrival state matters, so the search is O(n² log n) in the number of candidate stations (600 stations: ~0.2 s).
   - With `STOP_PENALTY_USD=0` the result is the minimum-cost plan over the stations left after thinning. The tests check the planner against the classic greedy algorithm on random inputs. Thinning can drop a station that would have saved a little; set `THIN_WINDOW_MILES=0` for the exact cheapest plan over every station in the corridor.
   - The default of $5 per stop stops the plan from pulling off 15 miles later to save a cent per gallon. NYC→LA drops from 17 stops to 7 for +$7.76 (+0.9%).

### Assumptions

- The tank starts **empty**. The first stop is within `START_SEARCH_MILES` (50) of the start, and the fuel used to reach it is billed at that station's price. So `total_gallons = distance / 10` and the total cost covers the whole trip.
- Station positions are **city centroids**, because the CSV has no coordinates. This is why the corridor is 10 miles wide. `off_route_miles` in each stop shows how far it is.
- The small detour off the highway to reach a station is not added to the distance.

### Performance

| | time |
|---|---|
| New trip (NYC→LA, 2,796 mi) | ~2–3 s, almost all of it the single ORS call |
| Planning work (markers + KD-tree + DP + map) | ~70 ms |
| Repeat trip (plan cache hit) | ~5 ms |

Stations are held in memory as numpy arrays and loaded once per process; each request checks a cheap data version, so `load_fuel_stations` takes effect without a restart. Routes (stored as encoded polylines) and plans are cached for 24 h. Plans are keyed on the settings and the station data version, so a reload never serves old prices. With `REDIS_URL` set (as in `docker-compose.yml`) all workers share the cache, the rate limit and the daily ORS budget; two identical new trips at the same moment make one ORS call. Without it each process has its own in-memory cache. For the response, the route line is simplified with Douglas-Peucker: 21k → 2.6k points, 463 KB → 59 KB.

## Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | – | Django secret key (required) |
| `DEBUG` | 0 | Django debug mode |
| `ALLOWED_HOSTS` | – | comma-separated host names |
| `ORS_API_KEY` | – | OpenRouteService key (required) |
| `ORS_BASE_URL` | `https://api.openrouteservice.org` | ORS endpoint (`.env.example` uses `https://api.heigit.org/openrouteservice`) |
| `ORS_TIMEOUT_SECONDS` | 15 | timeout of the ORS call |
| `ORS_DAILY_LIMIT` | 1900 | stop calling ORS after this many calls per UTC day (0 = no cap) |
| `ROUTE_RATE_LIMIT` | `60/hour` | requests per client IP (empty = no limit) |
| `REDIS_URL` | – | shared cache for several workers, e.g. `redis://redis:6379/0` |
| `LOG_LEVEL` | `INFO` | log level of the app's own messages |
| `WEB_CONCURRENCY` | 3 | gunicorn workers |
| `ROUTE_CORRIDOR_MILES` | 10 | max distance of a station from the route |
| `START_SEARCH_MILES` | 50 | first stop must be this close to the start |
| `STOP_PENALTY_USD` | 5 | cost of one extra stop (0 = cheapest fuel, ignoring stops) |
| `THIN_WINDOW_MILES` | 10 | drop a station if a cheaper one is this close (0 = keep all) |

## Deployment

`docker compose up` runs gunicorn (`WEB_CONCURRENCY` workers, default 3) with Redis. On start the container migrates, loads the stations and then hands over to gunicorn (`scripts/start.sh`), which shuts down gracefully on `SIGTERM`. Docker checks `/api/health/` every 30 s, and both services restart unless stopped. Logs, including tracebacks of any 500, go to stdout.

Dependencies are pinned to exact versions in `requirements.txt`. GitHub Actions (`.github/workflows/ci.yml`) runs on every push: migration check, tests, `check --deploy` with production settings, and a Docker build. Static files are served by WhiteNoise. The Django admin is off unless `ADMIN_ENABLED=1`. Behind an HTTPS reverse proxy, also set:

| Variable | Meaning |
|---|---|
| `BEHIND_HTTPS_PROXY=1` | trust `X-Forwarded-Proto: https` from the proxy |
| `NUM_PROXIES=1` | read the client IP (for the rate limit) from `X-Forwarded-For` |
| `SECURE_SSL_REDIRECT=1` | redirect HTTP to HTTPS |
| `SECURE_HSTS_SECONDS=31536000` | send HSTS (`SECURE_HSTS_INCLUDE_SUBDOMAINS=1` to cover subdomains) |

`python manage.py check --deploy` then reports no errors.

## Project layout

Read the code in this order. Each file does one thing:

```
fuelroute/
  views.py                          the endpoint: validate -> geocode -> cache -> route -> plan -> respond
  health.py                         /api/health/ and the JSON 404/500 pages
  throttles.py                      requests per client IP (ROUTE_RATE_LIMIT)
  exceptions.py                     every error as {"error": ...}
  services/geocode.py               "City, ST" / "lat,lng" -> coordinates, USA border check (offline)
  services/router.py                OpenRouteService client (1 call per trip, cached, daily budget)
  services/trip_planner.py          glues the steps below together for one trip
  services/geometry.py              distances, mile markers along the route, line simplification
  services/stations.py              stations in memory, KD-tree search near the route, shortlist
  services/fuel_planner.py          the algorithm: where to stop and how much to buy
  responses.py                      TripPlan -> JSON + GeoJSON map
  models.py                         FuelStation
  management/commands/load_fuel_stations.py   CSV -> database
  tests.py
data/
  fuel-prices.csv                   the stations and prices
  uscities.csv                      US places and their coordinates
  usa_boundary.json                 US border, plus the nearby Canada/Mexico/Bahamas/Cuba borders (Natural Earth 1:10m, public domain)
```
