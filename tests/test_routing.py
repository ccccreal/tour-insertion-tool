"""Street-network routing (OSRM) with a fake service, no network."""

from __future__ import annotations

import json
import time
import urllib.parse
from pathlib import Path

import pytest

from tour_insertion.routing import (AUTO, BICYCLE, BIKE_FLAT_KMH, OsrmRouter, RouteStats,
                                    RoutedModel, RoutingError, guess_mode, mode_of)
from tour_insertion.traveltime import CrowFlyModel, haversine_m

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
URLS = {BICYCLE: "http://osrm-bike:5000", AUTO: "http://osrm-car:5000"}


class FakeOsrm:
    """Answers /table like OSRM: network distance = 1.25 x crow-fly;
    bikes need 50 % more time going north ("uphill")."""

    def __init__(self, fail: bool = False, no_route=()):
        self.fail, self.no_route = fail, set(no_route)
        self.calls: list[dict] = []

    def __call__(self, url):
        parsed = urllib.parse.urlsplit(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        mode = {v: k for k, v in URLS.items()}[base]
        coords = [tuple(map(float, c.split(",")))[::-1]
                  for c in parsed.path.rsplit("/", 1)[1].split(";")]
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path.startswith("/route/v1/driving/"):
            self.calls.append({"mode": mode, "route": len(coords)})
            if self.fail:
                raise RoutingError("connection refused")
            if any((a, b) in self.no_route for a, b in zip(coords, coords[1:])):
                raise RoutingError('HTTP 400: {"code":"NoRoute"}')
            # a "street" line: each leg with a midpoint
            line = [coords[0]]
            for a, b in zip(coords, coords[1:]):
                line += [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2 + 0.001), b]
            return {"code": "Ok", "waypoints": [{"distance": 5000.0 if p[0] < 47 else 3.0}
                                                for p in coords],
                    "routes": [{"geometry": {
                "type": "LineString", "coordinates": [[p[1], p[0]] for p in line]}}]}
        assert parsed.path.startswith("/table/v1/driving/")
        assert query["annotations"] == ["duration,distance"]
        src = [coords[int(i)] for i in query["sources"][0].split(";")]
        dst = [coords[int(i)] for i in query["destinations"][0].split(";")]
        self.calls.append({"mode": mode, "coords": len(coords), "sources": len(src),
                           "targets": len(dst)})
        if self.fail:
            raise RoutingError("connection refused")
        dist, dur = [], []
        for a in src:
            drow, trow = [], []
            for b in dst:
                if (a, b) in self.no_route:
                    drow.append(None); trow.append(None)
                    continue
                d = haversine_m(a, b) * 1.25
                speed = BIKE_FLAT_KMH / 3.6 if mode == BICYCLE else 50 / 3.6
                drow.append(d)
                trow.append(d / speed * (1.5 if mode == BICYCLE and b[0] > a[0] else 1.0))
            dist.append(drow); dur.append(trow)
        snap = lambda ps: [{"distance": 5000.0 if p[0] < 47 else 3.0} for p in ps]
        return {"code": "Ok", "distances": dist, "durations": dur,
                "sources": snap(src), "destinations": snap(dst)}


A, B, C = (47.50, 8.72), (47.51, 8.72), (47.50, 8.74)


def model(router, mode, kmh=15.0, stats=None):
    per_min = kmh * 1000 / 60
    return RoutedModel(router, mode, per_min, CrowFlyModel(1.3, per_min),
                       stats if stats is not None else RouteStats())


def test_table_answer_is_read():
    router = OsrmRouter(URLS, fetch=FakeOsrm())
    d, t = router.leg(A, B, BICYCLE)
    assert d == pytest.approx(haversine_m(A, B) * 1.25)
    assert t == pytest.approx(d / (BIKE_FLAT_KMH / 3.6) * 1.5)


def test_bicycle_time_with_hills_scaled_to_the_vehicle_speed():
    router = OsrmRouter(URLS, fetch=FakeOsrm())
    bike = model(router, BICYCLE, 12)
    up, down = bike.travel_exact(A, B), bike.travel_exact(B, A)
    assert up == pytest.approx(1.5 * down)                         # north = uphill
    # the profile is made for 15 km/h; a 12 km/h bike needs 15/12 of the time
    assert down == pytest.approx(haversine_m(A, B) * 1.25 / (12 * 1000 / 60))


def test_car_time_is_network_distance_over_vehicle_speed():
    router = OsrmRouter(URLS, fetch=FakeOsrm())
    car = model(router, AUTO, 20)
    assert car.travel_exact(A, B) == pytest.approx(car.travel_exact(B, A))
    assert car.travel_exact(A, B) == pytest.approx(
        haversine_m(A, B) * 1.25 / (20 * 1000 / 60))
    assert car.travel_min(A, B) == int(-(-car.travel_exact(A, B) // 1))


def test_one_request_per_mode_and_cache():
    fake = FakeOsrm()
    router = OsrmRouter(URLS, fetch=fake)
    router.prefetch([A, B, C], BICYCLE)
    router.prefetch([A, B, C], BICYCLE)                         # cached
    router.prefetch([A, B, C], AUTO)
    assert [c["mode"] for c in fake.calls] == [BICYCLE, AUTO]
    assert fake.calls[0]["coords"] == 3                         # shared coordinates


def test_big_matrices_are_split():
    fake = FakeOsrm()
    router = OsrmRouter(URLS, fetch=fake, max_coords=4)
    points = [(47.5 + i / 100, 8.72) for i in range(5)]
    router.prefetch(points, AUTO)
    assert len(fake.calls) > 1 and all(c["coords"] <= 4 for c in fake.calls)
    for a in points:
        for b in points:
            assert router.leg(a, b, AUTO) is not None
    calls = len(fake.calls)
    router.leg(points[0], points[4], AUTO)
    assert len(fake.calls) == calls                             # all from the cache


def test_one_added_point_costs_a_row_and_a_column():
    fake = FakeOsrm()
    router = OsrmRouter(URLS, fetch=fake)
    points = [(47.5 + i / 100, 8.72) for i in range(6)]
    router.prefetch(points, AUTO)
    extra = (47.45, 8.70)
    router.prefetch([*points, extra], AUTO)
    shapes = [(c["sources"], c["targets"]) for c in fake.calls[1:]]
    assert shapes == [(1, 7), (6, 1)]
    assert len(fake.calls) == 3


def test_fallback_to_crow_fly_when_down_or_no_route():
    stats = RouteStats()
    down = OsrmRouter(URLS, fetch=FakeOsrm(fail=True))
    bike = model(down, BICYCLE, 15, stats)
    crow = CrowFlyModel(1.3, 250)
    assert bike.travel_exact(A, B) == pytest.approx(crow.travel_exact(A, B))
    assert stats.fallback == 1 and not down.available
    out = stats.json(down)
    assert out["source"] == "crow_fly" and "refused" in out["error"]
    calls = len(down.fetch.calls)                                # cool-down: no new request
    bike.travel_exact(A, C)
    assert len(down.fetch.calls) == calls

    stats = RouteStats()
    router = OsrmRouter(URLS, fetch=FakeOsrm(no_route={(A, C)}))
    car = model(router, AUTO, 20, stats)
    assert car.distance_m(A, C) == pytest.approx(1.3 * haversine_m(A, C))
    car.distance_m(A, B)
    assert (stats.routed, stats.fallback) == (1, 1)
    assert stats.json(router)["source"] == "network"
    assert model(router, AUTO).distance_m(A, A) == 0


def test_mode_without_service_is_crow_fly():
    router = OsrmRouter({BICYCLE: URLS[BICYCLE]}, fetch=FakeOsrm())
    assert router.serves(BICYCLE) and not router.serves(AUTO)
    car = model(router, AUTO, 20)
    assert car.distance_m(A, B) == pytest.approx(1.3 * haversine_m(A, B))


def test_time_budget_falls_back_to_crow_fly():
    fake = FakeOsrm()
    router = OsrmRouter(URLS, fetch=fake, max_coords=4)
    points = [(47.5 + i / 100, 8.72) for i in range(5)]
    with pytest.raises(RoutingError, match="too slow"):
        router.prefetch(points, AUTO, deadline=time.monotonic() - 1)
    assert not router.available and not fake.calls


def test_mode_from_vehicle_name_or_setting():
    assert guess_mode("Lastenvelo") == BICYCLE
    assert guess_mode("E-Cargo") == guess_mode("Cargo-Bike") == guess_mode("Velo 2") == BICYCLE
    assert guess_mode("Elektroauto") == guess_mode("Kühlwagen") == guess_mode("VW Van") == AUTO
    assert guess_mode("Auto") == guess_mode("Lieferwagen") == guess_mode("Voiture") == AUTO
    assert mode_of({"mode": "auto"}, "Velo gross") == AUTO
    assert mode_of({"mode": "nonsense"}, "Lieferwagen") == AUTO
    assert RouteStats().json(None) == {"source": "crow_fly", "configured": False,
                                       "routed": 0, "fallback": 0, "error": ""}


def test_server_plans_on_the_street_network():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from test_server import WINTERTHUR_DEPOT
    from tour_insertion.server import create_app

    fake = FakeOsrm()
    client = TestClient(create_app(router=OsrmRouter(URLS, fetch=fake)))
    assert client.get("/api/routing").json()["source"] == "network"
    settings = {"depot": WINTERTHUR_DEPOT,
                "vehicles": {"Lastenvelo": {"capacity": None, "speed_kmh": 15},
                             "Auto": {"capacity": None, "speed_kmh": 25, "mode": "auto"}}}
    r = client.post("/api/plan", files={
        "tours": ("tours.csv", (EXAMPLES / "winterthur/tours.csv").read_bytes()),
        "orders": ("orders.csv", (EXAMPLES / "winterthur/orders.csv").read_bytes())},
        data={"settings": json.dumps(settings)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["travel"]["source"] == "network" and body["travel"]["fallback"] == 0
    assert body["travel"]["routed"] > 0
    assert BICYCLE in {c["mode"] for c in fake.calls}

    out = client.post("/api/schedule", json={"settings": body["settings"],
                                             "tours": body["tours"]}).json()
    assert out["travel"]["source"] == "network"
    assert [t["duration"] for t in out["tours"]] == [t["duration"] for t in body["tours"]]

    bad = dict(settings, vehicles={"X": {"mode": "boat"}})
    r = client.post("/api/schedule", json={"settings": bad, "tours": []})
    assert r.status_code == 400


def test_route_lines_along_the_streets():
    fake = FakeOsrm(no_route={(A, C)})
    router = OsrmRouter(URLS, fetch=fake)
    line = router.route_line([A, B, B, C], BICYCLE)          # repeated stop dropped
    assert line[0] == A and line[-1] == C and len(line) == 5
    assert router.route_line([A, B, B, C], BICYCLE) == line    # cached
    assert sum("route" in c for c in fake.calls) == 1
    assert router.route_line([A, C], AUTO) is None              # no route: straight
    assert router.available                                     # but the service is fine
    assert router.route_line([A], BICYCLE) is None
    assert router.route_line_status([A, C], AUTO) == ("no_route", None)
    down = OsrmRouter(URLS, fetch=FakeOsrm(fail=True))
    assert down.route_line_status([A, B], BICYCLE) == ("unavailable", None)
    assert not down.available
    assert down.route_line_status([A, B], BICYCLE) == ("unavailable", None)   # cool-down


def test_route_lines_endpoint():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from tour_insertion.server import create_app

    client = TestClient(create_app(router=OsrmRouter({BICYCLE: URLS[BICYCLE]}, fetch=FakeOsrm())))
    r = client.post("/api/route-lines", json={"lines": [
        {"mode": "bicycle", "points": [list(A), list(B)]},
        {"mode": "auto", "points": [list(A), list(B)]}]})       # no car service
    assert r.status_code == 200, r.text
    lines = r.json()["lines"]
    assert len(lines[0]) == 3 and lines[1] is None
    assert r.json()["status"] == ["ok", "no_route"]
    assert client.post("/api/route-lines", json={"lines": "x"}).status_code == 400
    plain = TestClient(create_app(router=None))
    assert plain.post("/api/route-lines", json={"lines": [
        {"mode": "bicycle", "points": [list(A), list(B)]}]}).json() == {"lines": [None], "status": ["no_route"]}


def test_stops_outside_the_network_are_crow_fly():
    outside = (46.5, 8.72)                                       # far from the map
    stats = RouteStats()
    router = OsrmRouter(URLS, fetch=FakeOsrm())
    car = model(router, AUTO, 20, stats)
    router.prefetch([A, B, outside], AUTO)
    assert car.distance_m(A, outside) == pytest.approx(1.3 * haversine_m(A, outside))
    assert car.distance_m(A, B) == pytest.approx(1.25 * haversine_m(A, B))
    assert (stats.routed, stats.fallback) == (1, 1)
    assert router.route_line_status([A, outside], BICYCLE) == ("no_route", None)
    assert router.route_line_status([A, B], BICYCLE)[0] == "ok"


def test_one_place_only_needs_no_request():
    fake = FakeOsrm()
    router = OsrmRouter(URLS, fetch=fake)
    router.prefetch([A, A], AUTO)                     # a tour by hand: depot only
    assert not fake.calls and router.available
    assert router.leg(A, A, AUTO) == (0.0, 0.0)
