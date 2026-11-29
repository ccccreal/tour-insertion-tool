"""Travel times from the street network (Valhalla routing service).

The crow-fly model (traveltime.py) guesses the driven distance as crow-fly
distance x detour factor. Here the distance comes from a routing service on
the real street network of OpenStreetMap: for bicycles along cycle paths
and streets open to bikes, for cars with one-way streets and turn rules.

Travel time
  bicycle  Valhalla's own bicycle time, with the vehicle's average speed
           (from the settings) as the speed on flat ground. With elevation
           data in the tiles, Valhalla rides slower uphill and faster
           downhill and avoids steep climbs where a flatter way is not much
           longer (`use_hills`): this matters for cargo bikes in Zurich.
  auto     network distance / the vehicle's average speed. Valhalla's car
           times assume free-flowing traffic and are too optimistic in
           town; the average speed already includes lights and parking.

Runs against our own Valhalla instance (see DEPLOY.md), so no coordinates
leave the server. One matrix request per planning run fetches all needed
distances at once (`prefetch`); every distance is kept in memory, so
recomputing times after drag & drop needs no new request.

If the service is not reachable or has no route for a pair (e.g. an
address outside Switzerland), that pair falls back to crow-fly x detour,
and the result says so (`RouteStats`).
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from tour_insertion.model import Point
from tour_insertion.traveltime import SAME_LOCATION_M, CrowFlyModel, haversine_m

BICYCLE, AUTO = "bicycle", "auto"
MODES = (BICYCLE, AUTO)

#: bicycle costing: how much to avoid hills (0 = avoid, 1 = do not care);
#: low for cargo bikes with load
USE_HILLS = 0.25

#: name parts that mean a car (anything else counts as a bicycle: the tool
#: is made for cargo-bike couriers)
_CAR_WORDS = ("auto", "car", "pkw", "lieferwagen", "transporter", "van", "voiture",
              "camion", "lkw", "kombi", "camionnette", "fourgon", "fourgonnette")
#: compound words: "Elektroauto", "Kühlwagen", "Kleintransporter"
_CAR_ENDINGS = ("auto", "wagen", "transporter")

Fetch = Callable[[str, dict], dict]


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


def http_post_json(url: str, body: dict, timeout: float = 60.0) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise RoutingError(f"HTTP {error.code}: {detail}") from error
    except (OSError, ValueError) as error:
        raise RoutingError(str(error)) from error


def _key(p: Point) -> Point:
    """Coordinates rounded to ~1 m, so that tiny float differences hit the cache."""
    return (round(p[0], 5), round(p[1], 5))


class ValhallaRouter:
    """Network distances and times from a Valhalla service, cached per
    vehicle profile (mode, and speed for bicycles).

    url        base URL, e.g. http://valhalla:8002
    max_pairs  sources x targets per request (Valhalla's default limit is
               2500 location pairs; bigger matrices are split, which costs
               more in total: raise the limit in valhalla.json and here)
    budget_s   time for fetching the legs of one planning run; after that
               the rest is crow-fly (with a warning)
    """

    def __init__(self, url: str, fetch: Fetch | None = None, max_pairs: int = 2500,
                 timeout: float = 60.0, cooldown_s: float = 60.0,
                 max_cached: int = 2_000_000, budget_s: float = 120.0):
        self.url = url.rstrip("/")
        self.fetch = fetch or (lambda path, body: http_post_json(self.url + path, body, timeout))
        self.max_pairs = max(1, max_pairs)
        self.cooldown_s = cooldown_s
        self.max_cached = max_cached
        self.budget_s = budget_s             # per planning run, see warm_routes
        self._cache: dict[str, dict[tuple[Point, Point], tuple[float, float] | None]] = {}
        self._lock = threading.Lock()
        self._down_until = 0.0
        self.last_error = ""

    @property
    def available(self) -> bool:
        return time.monotonic() >= self._down_until

    @staticmethod
    def costing(mode: str, speed_kmh: float) -> dict:
        """Request fields for one vehicle profile."""
        if mode == BICYCLE:
            return {"costing": BICYCLE, "costing_options": {BICYCLE: {
                "bicycle_type": "City", "cycling_speed": round(speed_kmh, 1),
                "use_hills": USE_HILLS}}}
        return {"costing": AUTO}

    def _matrix(self, sources: list[Point], targets: list[Point], mode: str,
                speed_kmh: float) -> list[list[tuple[float, float] | None]]:
        """(distance m, time s) per pair, None = no route; rows = sources."""
        body = {"sources": [{"lat": p[0], "lon": p[1]} for p in sources],
                "targets": [{"lat": p[0], "lon": p[1]} for p in targets],
                "units": "kilometers", **self.costing(mode, speed_kmh)}
        data = self.fetch("/sources_to_targets", body)
        matrix = data.get("sources_to_targets")

        def cell(d, t):
            return None if d is None or t is None else (float(d) * 1000, float(t))

        if isinstance(matrix, dict):                   # compact answer format
            dist, times = matrix.get("distances"), matrix.get("durations")
            if dist is None or times is None:
                raise RoutingError("answer without distances or durations")
            return [[cell(d, t) for d, t in zip(dr, tr)] for dr, tr in zip(dist, times)]
        if not isinstance(matrix, list) or len(matrix) != len(sources):
            raise RoutingError(f"unexpected answer: {str(data)[:200]}")
        out = []
        for row in matrix:
            values: list[tuple[float, float] | None] = [None] * len(targets)
            for c in row:
                j = c.get("to_index")
                if j is not None and 0 <= j < len(targets):
                    values[j] = cell(c.get("distance"), c.get("time"))
            out.append(values)
        return out

    @staticmethod
    def profile(mode: str, speed_kmh: float) -> str:
        """Cache key: bicycle times depend on the speed, car distances not."""
        return f"{BICYCLE}:{speed_kmh:.1f}" if mode == BICYCLE else AUTO

    def prefetch(self, points: Iterable[Point], mode: str, speed_kmh: float = 15.0,
                 deadline: float | None = None) -> None:
        """Fetch all legs between the points that are not cached yet: first
        new points x all points, then known points x new points, so that
        one added stop costs one row and one column, not a whole matrix.
        Raises RoutingError if the service fails or `deadline`
        (time.monotonic()) passes; asking is then paused for a while."""
        unique = sorted({_key(p) for p in points})
        if not unique:
            return
        with self._lock:
            cache = self._cache.setdefault(self.profile(mode, speed_kmh), {})
            new = [a for a in unique if (a, a) not in cache]
            known = [a for a in unique if (a, a) in cache]
        blocks = [(new, unique), (known, new)] if new else []
        with self._lock:
            rest = [a for a in known if any((a, b) not in cache for b in known)]
        if rest:
            blocks.append((rest, known))
        blocks = [(rows, cols) for rows, cols in blocks if rows and cols]
        if not blocks:
            return
        if not self.available:
            raise RoutingError(self.last_error or "routing service paused after an error")
        try:
            for rows, cols in blocks:
                self._fetch_block(rows, cols, mode, speed_kmh, cache, deadline)
        except RoutingError as error:
            self.last_error = str(error)
            self._down_until = time.monotonic() + self.cooldown_s
            raise

    def _fetch_block(self, sources: list[Point], targets: list[Point], mode: str,
                     speed_kmh: float, cache: dict, deadline: float | None) -> None:
        """sources x targets in requests of at most max_pairs pairs."""
        per_target = min(len(targets), self.max_pairs)
        per_source = max(1, self.max_pairs // per_target)
        for i in range(0, len(sources), per_source):
            rows = sources[i:i + per_source]
            for j in range(0, len(targets), per_target):
                if deadline is not None and time.monotonic() > deadline:
                    raise RoutingError("routing service too slow (time budget used up)")
                cols = targets[j:j + per_target]
                matrix = self._matrix(rows, cols, mode, speed_kmh)
                with self._lock:
                    if len(cache) > self.max_cached:
                        cache.clear()
                    for a, row in zip(rows, matrix):
                        for b, d in zip(cols, row):
                            cache[(a, b)] = d

    def leg(self, a: Point, b: Point, mode: str, speed_kmh: float
            ) -> tuple[float, float] | None:
        """(distance m, time s) on the network; None if there is no route or
        the service is not available (the caller falls back to crow-fly)."""
        key = (_key(a), _key(b))
        with self._lock:
            cache = self._cache.setdefault(self.profile(mode, speed_kmh), {})
            if key in cache:
                return cache[key]
        try:
            self.prefetch([a, b], mode, speed_kmh)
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

    def json(self, router: ValhallaRouter | None) -> dict:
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

    def __init__(self, router: ValhallaRouter, mode: str, speed_m_per_min: float,
                 fallback: CrowFlyModel, stats: RouteStats):
        self.router, self.mode = router, mode
        self.speed_m_per_min = speed_m_per_min
        self.speed_kmh = speed_m_per_min * 60 / 1000
        self.fallback, self.stats = fallback, stats

    def _leg(self, a: Point, b: Point) -> tuple[float, float] | None:
        leg = self.router.leg(a, b, self.mode, self.speed_kmh)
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
        if self.mode == BICYCLE:
            return leg[1] / 60                          # Valhalla's time, hills included
        return leg[0] / self.speed_m_per_min

    def travel_min(self, a: Point, b: Point) -> int:
        return math.ceil(self.travel_exact(a, b) - 1e-9)
