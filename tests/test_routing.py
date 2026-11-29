"""Street-network routing (Valhalla) with a fake service, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tour_insertion.routing import (AUTO, BICYCLE, RouteStats, RoutedModel, RoutingError,
                                    ValhallaRouter, guess_mode, mode_of)
from tour_insertion.traveltime import CrowFlyModel, haversine_m

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class FakeValhalla:
    """Answers /sources_to_targets like Valhalla: network distance = 1.25 x
    crow-fly; bicycles need 50 % more time going north ("uphill")."""

    def __init__(self, compact: bool = False, fail: bool = False, no_route=()):
        self.compact, self.fail, self.no_route = compact, fail, set(no_route)
        self.calls: list[dict] = []

    def leg(self, a, b, body):
        d = haversine_m(a, b) * 1.25
        if body["costing"] == BICYCLE:
            speed = body["costing_options"][BICYCLE]["cycling_speed"] * 1000 / 3600
            t = d / speed * (1.5 if b[0] > a[0] else 1.0)
        else:
            t = d / (50 * 1000 / 3600)
        return d / 1000, t

    def __call__(self, path, body):
        assert path == "/sources_to_targets"
        self.calls.append(body)
        if self.fail:
            raise RoutingError("connection refused")
        src = [(p["lat"], p["lon"]) for p in body["sources"]]
        dst = [(p["lat"], p["lon"]) for p in body["targets"]]
        legs = [[None if (a, b) in self.no_route else self.leg(a, b, body) for b in dst]
                for a in src]
        if self.compact:
            return {"sources_to_targets": {
                "distances": [[c and c[0] for c in row] for row in legs],
                "durations": [[c and c[1] for c in row] for row in legs]}}
        return {"sources_to_targets": [
            [{"from_index": i, "to_index": j, "distance": c and c[0], "time": c and c[1]}
             for j, c in enumerate(row)] for i, row in enumerate(legs)]}


A, B, C = (47.50, 8.72), (47.51, 8.72), (47.50, 8.74)


def model(router, mode, kmh=15.0, stats=None):
    per_min = kmh * 1000 / 60
    return RoutedModel(router, mode, per_min, CrowFlyModel(1.3, per_min),
                       stats if stats is not None else RouteStats())


@pytest.mark.parametrize("compact", [False, True])
def test_both_answer_formats(compact):
    fake = FakeValhalla(compact=compact)
    router = ValhallaRouter("http://valhalla:8002", fetch=fake)
    d, t = router.leg(A, B, BICYCLE, 15)
    assert d == pytest.approx(haversine_m(A, B) * 1.25)
    assert t == pytest.approx(d / (15 / 3.6) * 1.5)


def test_bicycle_uses_valhalla_time_with_hills_and_vehicle_speed():
    fake = FakeValhalla()
    router = ValhallaRouter("http://x", fetch=fake)
    bike = model(router, BICYCLE, 12)
    up, down = bike.travel_exact(A, B), bike.travel_exact(B, A)
    assert up == pytest.approx(1.5 * down)                         # north = uphill
    assert down == pytest.approx(haversine_m(A, B) * 1.25 / (12 * 1000 / 60))
    options = fake.calls[0]["costing_options"][BICYCLE]
    assert options["cycling_speed"] == 12 and options["bicycle_type"] == "City"


def test_car_time_is_network_distance_over_vehicle_speed():
    router = ValhallaRouter("http://x", fetch=FakeValhalla())
    car = model(router, AUTO, 20)
    assert car.travel_exact(A, B) == pytest.approx(car.travel_exact(B, A))
    assert car.travel_exact(A, B) == pytest.approx(
        haversine_m(A, B) * 1.25 / (20 * 1000 / 60))
    assert car.travel_min(A, B) == int(-(-car.travel_exact(A, B) // 1))


def test_profiles_are_cached_separately():
    fake = FakeValhalla()
    router = ValhallaRouter("http://x", fetch=fake)
    router.prefetch([A, B, C], BICYCLE, 15)
    router.prefetch([A, B, C], BICYCLE, 15)                     # cached
    assert len(fake.calls) == 1
    router.prefetch([A, B, C], BICYCLE, 10)                     # other speed
    router.prefetch([A, B, C], AUTO, 20)
    router.prefetch([A, B, C], AUTO, 30)                        # car: speed not asked
    assert len(fake.calls) == 3
    assert "costing_options" not in fake.calls[-1]


def test_big_matrices_are_split():
    fake = FakeValhalla()
    router = ValhallaRouter("http://x", fetch=fake, max_pairs=4)
    points = [(47.5 + i / 100, 8.72) for i in range(5)]
    router.prefetch(points, AUTO)
    assert all(len(c["sources"]) * len(c["targets"]) <= 4 for c in fake.calls)
    for a in points:
        for b in points:
            assert router.leg(a, b, AUTO, 0) is not None
    calls = len(fake.calls)
    router.leg(points[0], points[4], AUTO, 0)
    assert len(fake.calls) == calls                             # all from the cache


def test_fallback_to_crow_fly_when_down_or_no_route():
    stats = RouteStats()
    down = ValhallaRouter("http://x", fetch=FakeValhalla(fail=True))
    bike = model(down, BICYCLE, 15, stats)
    crow = CrowFlyModel(1.3, 250)
    assert bike.travel_exact(A, B) == pytest.approx(crow.travel_exact(A, B))
    assert stats.fallback == 1 and not down.available
    out = stats.json(down)
    assert out["source"] == "crow_fly" and "refused" in out["error"]
    # while down, no new request is made (cool-down)
    calls = len(down.fetch.calls)
    bike.travel_exact(A, C)
    assert len(down.fetch.calls) == calls

    stats = RouteStats()
    router = ValhallaRouter("http://x", fetch=FakeValhalla(no_route={(A, C)}))
    car = model(router, AUTO, 20, stats)
    assert car.distance_m(A, C) == pytest.approx(1.3 * haversine_m(A, C))
    car.distance_m(A, B)
    assert (stats.routed, stats.fallback) == (1, 1)
    assert stats.json(router)["source"] == "network"
    assert model(router, AUTO).distance_m(A, A) == 0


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

    fake = FakeValhalla()
    router = ValhallaRouter("http://x", fetch=fake)
    client = TestClient(create_app(router=router))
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
    assert {c["costing"] for c in fake.calls} >= {BICYCLE}

    out = client.post("/api/schedule", json={"settings": body["settings"],
                                             "tours": body["tours"]}).json()
    assert out["travel"]["source"] == "network"
    assert [t["duration"] for t in out["tours"]] == [t["duration"] for t in body["tours"]]

    # vehicle mode is checked
    bad = dict(settings, vehicles={"X": {"mode": "boat"}})
    r = client.post("/api/schedule", json={"settings": bad, "tours": []})
    assert r.status_code == 400


def test_one_added_point_costs_a_row_and_a_column():
    fake = FakeValhalla()
    router = ValhallaRouter("http://x", fetch=fake)
    points = [(47.5 + i / 100, 8.72) for i in range(6)]
    router.prefetch(points, AUTO)
    assert len(fake.calls) == 1
    extra = (47.45, 8.70)
    router.prefetch([*points, extra], AUTO)
    shapes = [(len(c["sources"]), len(c["targets"])) for c in fake.calls[1:]]
    assert shapes == [(1, 7), (6, 1)]
    for a in [*points, extra]:
        for b in [*points, extra]:
            assert router.leg(a, b, AUTO, 0) is not None
    assert len(fake.calls) == 3


def test_time_budget_falls_back_to_crow_fly():
    import time as clock
    fake = FakeValhalla()
    router = ValhallaRouter("http://x", fetch=fake, max_pairs=4)
    points = [(47.5 + i / 100, 8.72) for i in range(5)]
    with pytest.raises(RoutingError, match="too slow"):
        router.prefetch(points, AUTO, deadline=clock.monotonic() - 1)
    assert not router.available and not fake.calls
