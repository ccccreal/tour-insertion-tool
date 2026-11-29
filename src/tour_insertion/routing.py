"""Travel times from the street network (OSRM routing services).

The crow-fly model (traveltime.py) guesses the driven distance as crow-fly
distance x detour factor. Here distance and time come from OSRM on the
real street network of OpenStreetMap, one service per vehicle type:

  bicycle  cargo bike profile (deploy/osrm/cargobike.lua): cycle routes,
           no steps, and the slope of every street from an elevation
           model: slower uphill, a bit faster downhill, steep climbs
           avoided where a flatter way is not much longer. Its times are
           for BIKE_FLAT_KMH on flat ground; they are scaled to the
           vehicle's own speed from the settings.
  auto     car profile: network distance / the vehicle's average speed.
           OSRM's car times assume free-flowing traffic and are too
           optimistic in town; the average speed already includes lights
           and parking.

The services run on our own server (see DEPLOY.md), so no coordinates
leave it. OSRM answers a whole matrix (all stops x all stops) in well
under a second; all legs of a planning run are fetched at once
(`prefetch`) and kept in memory, so recomputing times after drag & drop
needs no new request, and adding one stop costs one row and one column.

If a service is not reachable or has no route for a pair (e.g. an address
outside the map), that pair falls back to crow-fly x detour, and the
result says so (`RouteStats`).
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from tour_insertion.model import Point
from tour_insertion.traveltime import SAME_LOCATION_M, CrowFlyModel, haversine_m

BICYCLE, AUTO = "bicycle", "auto"
MODES = (BICYCLE, AUTO)

#: speed on flat ground the cargo bike profile is made for (km/h)
BIKE_FLAT_KMH = 15.0

#: a stop further than this from the street network is not routed (e.g.
#: outside the region the network was built for): crow-fly instead of a
#: way to the nearest street at the edge of the map
MAX_SNAP_M = 300.0

#: name parts that mean a car (anything else counts as a bicycle: the tool
#: is made for cargo-bike couriers)
_CAR_WORDS = ("auto", "car", "pkw", "lieferwagen", "transporter", "van", "voiture",
              "camion", "lkw", "kombi", "camionnette", "fourgon", "fourgonnette")
#: compound words: "Elektroauto", "Kühlwagen", "Kleintransporter"
_CAR_ENDINGS = ("auto", "wagen", "transporter")

Fetch = Callable[[str], dict]


def guess_mode(vehicle_name: str) -> str:
    """'bicycle' or 'auto' from a vehicle name (used when no mode is set)."""
    words = re.findall(r"[^\W\d_]+", (vehicle_name or "").lower())
    car = any(w in _CAR_WORDS or w.startswith("auto") or w.endswith(_CAR_ENDINGS)
              for w in words)
    return AUTO if car else BICYCLE


def mode_of(spec: dict | None, vehicle_name: str) -> str:
    mode = str((spec or {}).get("mode") or "").strip().lower()
    return mode if mode in MODES else guess_mode(vehicle_name)


class RoutingError(Exception):
    """The routing service could not be asked or gave no usable answer."""


def http_get_json(url: str, timeout: float = 30.0) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise RoutingError(f"HTTP {error.code}: {detail}") from error
    except (OSError, ValueError) as error:
        raise RoutingError(str(error)) from error


def _far(waypoints, n: int) -> list[bool]:
    """Per point: snapped further than MAX_SNAP_M to the network?"""
    if not isinstance(waypoints, list) or len(waypoints) != n:
        return [False] * n
    return [float((w or {}).get("distance") or 0) > MAX_SNAP_M for w in waypoints]


def _key(p: Point) -> Point:
    """Coordinates rounded to ~1 m, so that tiny float differences hit the cache."""
    return (round(p[0], 5), round(p[1], 5))


class OsrmRouter:
    """Distances and times from OSRM services, one per mode, cached.

    urls        {"bicycle": "http://osrm-bike:5000", "auto": ...}; a mode
                without URL is crow-fly
    max_coords  coordinates per table request (osrm-routed
                --max-table-size); bigger matrices are split
    timeout     seconds per request: OSRM answers in milliseconds, so a
                service that is silent for long is stuck (crow-fly then,
                instead of a page that seems to hang)
    budget_s    time for fetching the legs of one planning run; after that
                the rest is crow-fly (with a warning)
    """

    def __init__(self, urls: Mapping[str, str], fetch: Fetch | None = None,
                 max_coords: int = 500, timeout: float = 10.0, cooldown_s: float = 60.0,
                 max_cached: int = 2_000_000, budget_s: float = 60.0):
        self.urls = {m: u.rstrip("/") for m, u in urls.items() if u and m in MODES}
        self.fetch = fetch or (lambda url: http_get_json(url, timeout))
        self.max_coords = max(2, max_coords)
        self.cooldown_s = cooldown_s
        self.max_cached = max_cached
        self.budget_s = budget_s
        self._cache: dict[str, dict[tuple[Point, Point], tuple[float, float] | None]] = {}
        self._lock = threading.Lock()
        self._down_until: dict[str, float] = {}
        self.last_error = ""
        self._lines: OrderedDict[tuple, list[Point] | None] = OrderedDict()
        self.max_lines = 2000

    def serves(self, mode: str) -> bool:
        return mode in self.urls

    @property
    def available(self) -> bool:
        now = time.monotonic()
        return bool(self.urls) and all(now >= self._down_until.get(m, 0) for m in self.urls)

    def _up(self, mode: str) -> bool:
        return mode in self.urls and time.monotonic() >= self._down_until.get(mode, 0)

    def _table(self, sources: list[Point], targets: list[Point], mode: str
               ) -> list[list[tuple[float, float] | None]]:
        """(distance m, time s) per pair, None = no route; rows = sources."""
        coords = list(dict.fromkeys([*sources, *targets]))
        if len(coords) < 2:                 # one place only: OSRM refuses a 1-point table
            return [[(0.0, 0.0) for _ in targets] for _ in sources]
        index = {p: i for i, p in enumerate(coords)}
        path = ";".join(f"{p[1]:.5f},{p[0]:.5f}" for p in coords)
        url = (f"{self.urls[mode]}/table/v1/driving/{path}"
               f"?sources={';'.join(str(index[p]) for p in sources)}"
               f"&destinations={';'.join(str(index[p]) for p in targets)}"
               f"&annotations=duration,distance")
        data = self.fetch(url)
        if data.get("code") != "Ok":
            raise RoutingError(f"{data.get('code')}: {data.get('message', '')}"[:300])
        durations, distances = data.get("durations"), data.get("distances")
        if (not isinstance(durations, list) or not isinstance(distances, list)
                or len(durations) != len(sources) or len(distances) != len(sources)):
            raise RoutingError(f"unexpected answer: {str(data)[:200]}")
        far_src = _far(data.get("sources"), len(sources))
        far_dst = _far(data.get("destinations"), len(targets))
        return [[None if d is None or t is None or far_src[i] or far_dst[j]
                 else (float(d), float(t))
                 for j, (d, t) in enumerate(zip(drow, trow))]
                for i, (drow, trow) in enumerate(zip(distances, durations))]

    def prefetch(self, points: Iterable[Point], mode: str, deadline: float | None = None
                 ) -> None:
        """Fetch all legs between the points that are not cached yet: first
        new points x all points, then known points x new points, so that
        one added stop costs one row and one column, not a whole matrix.
        Raises RoutingError if the service fails or `deadline`
        (time.monotonic()) passes; asking is then paused for a while."""
        if mode not in self.urls:
            raise RoutingError(f"no routing service for {mode}")
        unique = sorted({_key(p) for p in points})
        if not unique:
            return
        with self._lock:
            cache = self._cache.setdefault(mode, {})
            new = [a for a in unique if (a, a) not in cache]
            known = [a for a in unique if (a, a) in cache]
            rest = [a for a in known if any((a, b) not in cache for b in known)]
        blocks = [(new, unique), (known, new)] if new else []
        if rest:
            blocks.append((rest, known))
        blocks = [(rows, cols) for rows, cols in blocks if rows and cols]
        if not blocks:
            return
        if not self._up(mode):
            raise RoutingError(self.last_error or "routing service paused after an error")
        try:
            for rows, cols in blocks:
                self._fetch_block(rows, cols, mode, cache, deadline)
        except RoutingError as error:
            self.last_error = f"{mode}: {error}"
            self._down_until[mode] = time.monotonic() + self.cooldown_s
            raise

    def _fetch_block(self, sources: list[Point], targets: list[Point], mode: str,
                     cache: dict, deadline: float | None) -> None:
        """sources x targets in requests of at most max_coords coordinates."""
        if len(sources) + len(targets) <= self.max_coords:
            per_source, per_target = len(sources), len(targets)
        else:
            per_target = min(len(targets), self.max_coords // 2)
            per_source = self.max_coords - per_target
        for i in range(0, len(sources), per_source):
            rows = sources[i:i + per_source]
            for j in range(0, len(targets), per_target):
                if deadline is not None and time.monotonic() > deadline:
                    raise RoutingError("routing service too slow (time budget used up)")
                cols = targets[j:j + per_target]
                matrix = self._table(rows, cols, mode)
                with self._lock:
                    if len(cache) > self.max_cached:
                        cache.clear()
                    for a, row in zip(rows, matrix):
                        for b, d in zip(cols, row):
                            cache[(a, b)] = d

    def route_line(self, points: list[Point], mode: str) -> list[Point] | None:
        """The driven way through the points in this order, as (lat, lon)
        along the streets (for drawing on the map); None if there is no
        route or the service is not available (see route_line_status)."""
        return self.route_line_status(points, mode)[1]

    def route_line_status(self, points: list[Point], mode: str
                          ) -> tuple[str, list[Point] | None]:
        """("ok", line), ("no_route", None) or ("unavailable", None): the
        last one is worth asking again later (service restarting, busy)."""
        stops = [_key(p) for p in points]
        stops = [p for i, p in enumerate(stops) if i == 0 or p != stops[i - 1]]
        if len(stops) < 2:
            return "no_route", None
        if not self._up(mode):
            return "unavailable", None
        key = (mode, tuple(stops))
        with self._lock:
            if key in self._lines:
                self._lines.move_to_end(key)
                line = self._lines[key]
                return ("ok" if line else "no_route"), line
        path = ";".join(f"{p[1]:.5f},{p[0]:.5f}" for p in stops)
        url = (f"{self.urls[mode]}/route/v1/driving/{path}"
               f"?overview=full&geometries=geojson&steps=false")
        try:
            data = self.fetch(url)
        except RoutingError as error:
            if str(error).startswith("HTTP 4"):       # e.g. NoRoute: the service is fine
                data = {"code": "NoRoute"}
            else:
                self.last_error = f"{mode}: {error}"
                self._down_until[mode] = time.monotonic() + self.cooldown_s
                return "unavailable", None
        line = None
        if any(_far(data.get("waypoints"), len(stops))):
            data = {"code": "TooFar"}
        if data.get("code") == "Ok" and data.get("routes"):
            coords = data["routes"][0].get("geometry", {}).get("coordinates") or []
            line = [(round(c[1], 5), round(c[0], 5)) for c in coords] or None
        with self._lock:
            self._lines[key] = line
            while len(self._lines) > self.max_lines:
                self._lines.popitem(last=False)
        return ("ok" if line else "no_route"), line

    def leg(self, a: Point, b: Point, mode: str) -> tuple[float, float] | None:
        """(distance m, time s) on the network; None if there is no route or
        the service is not available (the caller falls back to crow-fly)."""
        key = (_key(a), _key(b))
        with self._lock:
            cache = self._cache.setdefault(mode, {})
            if key in cache:
                return cache[key]
        try:
            self.prefetch([a, b], mode)
        except RoutingError:
            return None
        with self._lock:
            return cache.get(key)


@dataclass
class RouteStats:
    """What happened during one request: how many legs came from the street
    network and how many fell back to crow-fly."""

    routed: int = 0
    fallback: int = 0
    error: str = ""
    _seen: set = field(default_factory=set, repr=False)

    def count(self, key, routed: bool) -> None:
        if key in self._seen:
            return
        self._seen.add(key)
        if routed:
            self.routed += 1
        else:
            self.fallback += 1

    def json(self, router: OsrmRouter | None) -> dict:
        """source: "network" if (some) legs came from the street network,
        "crow_fly" if none did; configured: a router is set up at all."""
        if router is None:
            return {"source": "crow_fly", "configured": False, "routed": 0,
                    "fallback": 0, "error": ""}
        network = self.routed > 0 or (self.fallback == 0 and router.available)
        error = self.error or (router.last_error if self.fallback or not network else "")
        return {"source": "network" if network else "crow_fly", "configured": True,
                "routed": self.routed, "fallback": self.fallback, "error": error}


class RoutedModel:
    """Travel model on the street network (see the module docstring for how
    the time is computed). Same interface as CrowFlyModel."""

    def __init__(self, router: OsrmRouter, mode: str, speed_m_per_min: float,
                 fallback: CrowFlyModel, stats: RouteStats):
        self.router, self.mode = router, mode
        self.speed_m_per_min = speed_m_per_min
        self.speed_kmh = speed_m_per_min * 60 / 1000
        self.fallback, self.stats = fallback, stats

    def _leg(self, a: Point, b: Point) -> tuple[float, float] | None:
        leg = self.router.leg(a, b, self.mode)
        self.stats.count((self.mode, _key(a), _key(b)), leg is not None)
        return leg

    def distance_m(self, a: Point, b: Point) -> float:
        if haversine_m(a, b) < SAME_LOCATION_M:
            return 0.0
        leg = self._leg(a, b)
        return self.fallback.distance_m(a, b) if leg is None else leg[0]

    def travel_exact(self, a: Point, b: Point) -> float:
        if haversine_m(a, b) < SAME_LOCATION_M:
            return 0.0
        leg = self._leg(a, b)
        if leg is None:
            return self.fallback.distance_m(a, b) / self.speed_m_per_min
        if self.mode == BICYCLE:                 # hills included, scaled to this bike
            return leg[1] / 60 * BIKE_FLAT_KMH / self.speed_kmh
        return leg[0] / self.speed_m_per_min

    def travel_min(self, a: Point, b: Point) -> int:
        return math.ceil(self.travel_exact(a, b) - 1e-9)
