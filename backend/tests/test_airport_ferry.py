"""V2-112 — un aéroport ne se « rejoint par la route » que par la route.

Constat (8/12, « Zahora, Barbate », 36.2060, -6.0334) : `✓ aéroports : TNG (principal,
49 min), TTU (second, 55 min)` — Tanger et Tétouan, au Maroc. La table OSRM emprunte les
ferries comme des routes et la règle triait sur ce temps.

Le routage est SIMULÉ (aucun réseau), au plus près du vrai service OSRM v5
(https://project-osrm.org/docs/v5.24.0/api/, lu le 8/12) :
  · `GET /table/v1/driving/{lon,lat;…}?sources=0&annotations=duration,distance` →
    `{"code": "Ok", "durations": [[…]], "distances": [[…]]}` ;
  · `GET /route/v1/driving/{lon,lat};{lon,lat}?overview=false&steps=true` →
    `{"code": "Ok", "routes": [{"legs": [{"steps": [RouteStep…], "summary", "weight",
    "duration", "distance"}], "weight_name", "weight", "duration", "distance"}],
    "waypoints": [{"hint", "distance", "name", "location": [lon, lat]}…]}` ; chaque
    RouteStep porte `mode` (« A string signifying the mode of transportation ») — le
    profil voiture pose `mode.ferry` sur `route=ferry` (`WayHandlers.ferries`), sérialisé
    « ferry » (`travelModeToString`, include/extractor/travel_mode.hpp) ;
  · refus : HTTP 400 avec `code` ∈ InvalidUrl, InvalidService, InvalidVersion,
    InvalidOptions, InvalidQuery, InvalidValue, NoSegment, TooBig, et pour `route`
    NoRoute (« In case of an error the HTTP status code will be 400 »). Le faux refuse
    une option inconnue ou une valeur invalide, un nombre de points ≠ 2 pour `route`, et
    un point qu'il ne sait pas router (NoRoute).

Les temps de route du cas Barbate sont une SIMULATION (non mesurés) choisie pour
reproduire le constat : TNG 49 min et TTU 55 min par ferry, Gibraltar hors de la fenêtre
de 90 min, Jerez au-delà des 60 min du régional.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import guide_page  # noqa: E402
from enrich import airports as A, distance  # noqa: E402
from enrich.settings import settings  # noqa: E402

BY = {a.iata: a for a in A.load_airports()}
BARBATE = (36.2060, -6.0334)

# Minutes de route SIMULÉES depuis Barbate, et itinéraires (ferry ou non).
BARBATE_MIN = {"TNG": 49.0, "TTU": 55.0, "GIB": 95.0, "XRY": 62.0, "SVQ": 105.0,
               "AGP": 150.0, "FAO": 290.0, "ODB": 270.0, "AHU": 400.0}
BARBATE_FERRY = {"TNG", "TTU", "AHU"}

_TABLE_OPTS = {"sources", "destinations", "annotations", "fallback_speed",
               "fallback_coordinate", "scale_factor", "bearings", "radiuses",
               "generate_hints", "hints", "approaches", "exclude", "snapping",
               "skip_waypoints"}
_ROUTE_OPTS = {"alternatives", "steps", "annotations", "geometries", "overview",
               "continue_straight", "waypoints", "bearings", "radiuses",
               "generate_hints", "hints", "approaches", "exclude", "snapping",
               "skip_waypoints"}
_ROUTE_VALUES = {"steps": {"true", "false"}, "overview": {"simplified", "full", "false"},
                 "alternatives": None, "geometries": {"polyline", "polyline6",
                                                      "geojson"}}


def _err(code: str, msg: str) -> httpx.Response:
    return httpx.Response(400, json={"code": code, "message": msg})


class FakeOSRM:
    """OSRM simulé : `minutes[iata]` (absent → NoRoute), `ferry` (itinéraires par mer).
    `silent=True` : le service `route` ne répond pas (panne réseau)."""

    def __init__(self, cands, minutes, ferry=(), *, silent=False, no_mode=False):
        self.cands, self.minutes, self.ferry = list(cands), minutes, set(ferry)
        self.silent, self.no_mode = silent, no_mode
        self.route_calls: list[str] = []
        self.table_calls = 0

    def _which(self, lon: float, lat: float) -> str | None:
        for a in self.cands:
            if abs(a.lat - lat) < 1e-6 and abs(a.lon - lon) < 1e-6:
                return a.iata
        return None

    @staticmethod
    def _coords(path_tail: str):
        pts = []
        for chunk in path_tail.split(";"):
            m = re.fullmatch(r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", chunk)
            if not m:
                return None
            pts.append((float(m.group(1)), float(m.group(2))))
        return pts

    def handle(self, req: httpx.Request) -> httpx.Response:
        url = urlsplit(str(req.url))
        if req.method == "POST":                       # Overpass : un aérodrome par code
            return httpx.Response(200, json={"elements": [
                {"type": "way", "id": 1000 + i, "center": {"lat": a.lat, "lon": a.lon},
                 "tags": {"aeroway": "aerodrome", "iata": a.iata, "name": a.name}}
                for i, a in enumerate(self.cands)]})
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        m = re.fullmatch(r"/(table|route)/v1/driving/(.+)", url.path)
        if not m:
            return _err("InvalidUrl", "URL string malformed close to position 1")
        service, tail = m.groups()
        pts = self._coords(tail)
        if pts is None:
            return _err("InvalidQuery", "Query string malformed close to position 0")
        if service == "table":
            self.table_calls += 1
            if set(q) - _TABLE_OPTS:
                return _err("InvalidOptions", "Unknown option")
            dests = [self._which(lon, lat) for lon, lat in pts[1:]]
            dur = [None if d not in self.minutes else self.minutes[d] * 60 for d in dests]
            dist = [None if d is None else 1000.0 for d in dur]
            return httpx.Response(200, json={"code": "Ok", "durations": [[0.0, *dur]],
                                             "distances": [[0.0, *dist]]})
        # route
        if set(q) - _ROUTE_OPTS:
            return _err("InvalidOptions", "Unknown option")
        for k, allowed in _ROUTE_VALUES.items():
            if allowed and k in q and q[k] not in allowed:
                return _err("InvalidValue", f"Invalid value for {k}")
        if len(pts) != 2:
            return _err("InvalidQuery", "Expected exactly two coordinates")
        if self.silent:
            raise httpx.ConnectError("route service unreachable")
        dest = self._which(*pts[1])
        self.route_calls.append(dest or "?")
        if dest not in self.minutes:
            return _err("NoRoute", "Impossible route between points")
        total = self.minutes[dest] * 60
        steps_on = q.get("steps") == "true"
        modes = (["driving", "driving", "ferry", "driving"] if dest in self.ferry
                 else ["driving", "driving", "driving"])
        steps = [{"geometry": "", "maneuver": {"type": "depart" if i == 0 else "turn",
                                               "location": list(pts[0])},
                  "mode": md, "driving_side": "right", "name": "", "intersections": [],
                  "weight": total / len(modes), "duration": total / len(modes),
                  "distance": 1000.0}
                 for i, md in enumerate(modes)] if steps_on else []
        if self.no_mode:
            for st in steps:
                st.pop("mode")
        leg = {"steps": steps, "summary": "", "weight": total, "duration": total,
               "distance": 1000.0 * len(modes)}
        route = {"legs": [leg], "weight_name": "routability", "weight": total,
                 "duration": total, "distance": leg["distance"]}
        if q.get("overview", "simplified") != "false":
            route["geometry"] = "abc"
        return httpx.Response(200, json={
            "code": "Ok", "routes": [route],
            "waypoints": [{"hint": "h", "distance": 1.0, "name": "", "location": list(p)}
                          for p in pts]})


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(settings, "politeness_delay_s", 0)
    distance._UNAVAILABLE.clear()
    yield
    distance._UNAVAILABLE.clear()


def _harvest(origin, osrm: FakeOSRM, airports_list=None):
    client = httpx.Client(transport=httpx.MockTransport(osrm.handle))
    try:
        return A.harvest(origin, client, airports_list=airports_list)
    finally:
        client.close()


def _barbate(**kw) -> FakeOSRM:
    cands = A.shortlist(BARBATE, A.load_airports())
    return FakeOSRM(cands, BARBATE_MIN, BARBATE_FERRY, **kw)


# ── 0. Le faux refuse ce que le vrai refuse ──────────────────────────────────

def test_fake_osrm_refuses_like_the_real_service():
    osrm = _barbate()
    c = httpx.Client(transport=httpx.MockTransport(osrm.handle))
    base = settings.osrm_drive_url
    bad = [f"{base}/route/v1/driving/-6.03,36.2?steps=yes",                 # InvalidValue
           f"{base}/route/v1/driving/-6.03,36.2;-5.9,35.7?foo=1",           # InvalidOptions
           f"{base}/route/v1/driving/-6.03,36.2",                           # un seul point
           f"{base}/route/v1/driving/-6.03,36.2;1.0,1.0?steps=true",        # NoRoute
           f"{base}/route/v2/driving/-6.03,36.2;1.0,1.0"]                   # InvalidUrl
    codes = [c.get(u) for u in bad]
    assert [r.status_code for r in codes] == [400] * 5
    assert [r.json()["code"] for r in codes] == ["InvalidValue", "InvalidOptions",
                                                 "InvalidQuery", "NoRoute", "InvalidUrl"]
    c.close()


def test_route_request_is_one_the_real_service_accepts():
    """La requête de `route_uses_ferry` passe les contrôles du faux (options et valeurs
    de l'API v5) et lit le mode de CHAQUE étape."""
    osrm = _barbate()
    c = httpx.Client(transport=httpx.MockTransport(osrm.handle))
    tng, gib = BY["TNG"], BY["GIB"]
    assert A.route_uses_ferry(BARBATE, (tng.lat, tng.lon), c) is True
    assert A.route_uses_ferry(BARBATE, (gib.lat, gib.lon), c) is False
    assert A.route_uses_ferry(BARBATE, (1.0, 1.0), c) is None           # NoRoute (400)
    c.close()


# ── 1. Barbate ───────────────────────────────────────────────────────────────

def test_barbate_at_head_picked_morocco():
    """Contrôle : sans la garde (routage muet), la règle refait le choix du constat."""
    pois, trace = _harvest(BARBATE, _barbate(silent=True))
    assert [(c["iata"], c["reason"]) for c in trace["chosen"]] == [
        ("TNG", "principal"), ("TTU", "second")]
    assert trace["ferry"] == {"TNG": "inconnu", "TTU": "inconnu"}
    assert "ferry_excluded" not in trace
    assert all("ferry" not in p["completion_meta"]["_airport"] for p in pois)


def test_barbate_ferry_airports_excluded_road_airport_retained():
    osrm = _barbate()
    pois, trace = _harvest(BARBATE, osrm)
    chosen = [(c["iata"], c["reason"]) for c in trace["chosen"]]
    assert "TNG" not in dict(chosen) and "TTU" not in dict(chosen)
    assert chosen == [("GIB", "principal"), ("SVQ", "second")]
    countries = {BY[i].country for i, _r in chosen}
    assert countries <= {"ES", "GI"}
    # Journal : écartés pour ferry, nommés ; mode de chaque aéroport retenu à un tour.
    assert [x["iata"] for x in trace["ferry_excluded"]] == ["TNG", "TTU"]
    assert trace["ferry"] == {"TNG": True, "TTU": True, "GIB": False, "SVQ": False}
    # Au plus un appel `route` par aéroport retenu — jamais toute la liste (9 candidats).
    assert sorted(osrm.route_calls) == ["GIB", "SVQ", "TNG", "TTU"]
    assert osrm.table_calls == 1
    assert all("ferry" not in p["completion_meta"]["_airport"] for p in pois)


def test_route_says_nothing_about_mode_is_head_behaviour():
    """Le service répond sans `mode` : comportement du HEAD, noté « inconnu »."""
    pois, trace = _harvest(BARBATE, _barbate(no_mode=True))
    assert [c["iata"] for c in trace["chosen"]] == ["TNG", "TTU"]
    assert set(trace["ferry"].values()) == {"inconnu"}


def test_route_breaker_open_is_head_behaviour():
    """Table en panne (disjoncteur ouvert) : aucun appel `route`, choix du HEAD."""
    osrm = _barbate()
    distance._UNAVAILABLE.add(settings.osrm_drive_url)
    _pois, trace = _harvest(BARBATE, osrm)
    assert osrm.route_calls == [] and set(trace["ferry"].values()) == {"inconnu"}


# ── 2. Île sans aéroport : le ferry est gardé, marqué, et la fiche le dit ─────

def _island():
    # Deux aéroports fictifs, tous deux sur le continent ; le logement est sur une île.
    from dataclasses import replace
    a = replace(BY["GIB"], iata="AAA", name="Mainland A", lat=37.0, lon=-1.0)
    b = replace(BY["XRY"], iata="BBB", name="Mainland B", lat=37.2, lon=-1.2)
    return [a, b]


def test_island_without_airport_keeps_ferry_airport_marked():
    lst = _island()
    osrm = FakeOSRM(lst, {"AAA": 80.0, "BBB": 95.0}, {"AAA", "BBB"})
    pois, trace = _harvest((36.5, -1.0), osrm, airports_list=lst)
    assert [c["iata"] for c in trace["chosen"]] == ["AAA"]
    assert trace["ferry_kept"] == ["AAA"] and "ferry_excluded" not in trace
    assert pois[0]["completion_meta"]["_airport"]["ferry"] is True


@pytest.mark.parametrize("lang, label", [
    ("fr", "min, traversée en ferry comprise"), ("en", "min, including a ferry crossing"),
    ("es", "min, travesía en ferry incluida"), ("it", "min, traversata in traghetto inclusa"),
    ("de", "Min., inklusive Fährüberfahrt"), ("nl", "min, inclusief overtocht per veerboot"),
    ("sq", "min, përfshirë kalimin me traget")])
def test_ferry_airport_card_says_ferry_not_car(lang, label):
    p = {"id": "1", "name": "Mainland A", "category_code": "airport", "lat": 37.0,
         "lon": -1.0, "drive_min": 80, "completion_meta": {"_airport": {
             "reason": "principal", "iata": "AAA", "ferry": True}}}
    html = guide_page._render_transport([p], 36.5, -1.0, lang)
    assert f"80 {label}" in html
    assert guide_page._fmt_dist(p, lang) == ("80", label)
    car = guide_page._t(lang, "drive")
    assert f"80 {car}<" not in html


def test_road_airport_card_unchanged():
    p = {"id": "1", "name": "Gibraltar", "category_code": "airport", "lat": 36.15,
         "lon": -5.35, "drive_min": 95, "completion_meta": {"_airport": {
             "reason": "principal", "iata": "GIB"}}}
    assert f"95 {guide_page._t('fr', 'drive')}</span>" in guide_page._render_transport(
        [p], 36.2, -6.03, "fr")
    assert guide_page._fmt_dist(p, "fr") == ("95", guide_page._t("fr", "drive"))


# ── 3. Un aéroport étranger joignable par la route reste légitime ────────────

def test_foreign_airport_by_road_is_kept():
    """Haute-Savoie → Genève (CH), par la route : jamais un filtre sur le pays."""
    gva = BY["GVA"]
    osrm = FakeOSRM([gva], {"GVA": 45.0})
    pois, trace = _harvest((45.90, 6.13), osrm, airports_list=[gva])
    assert [c["iata"] for c in trace["chosen"]] == ["GVA"]
    assert trace["ferry"] == {"GVA": False}
    assert "ferry" not in pois[0]["completion_meta"]["_airport"]


# ── 4. Règle pure ────────────────────────────────────────────────────────────

def test_choose_by_road_asks_each_retained_airport_once():
    cands = A.shortlist(BARBATE, A.load_airports())
    asked: list[str] = []

    def ferry_of(a):
        asked.append(a.iata)
        return a.iata in BARBATE_FERRY
    with_osm = [A.replace(a, osm={"type": "way", "id": 1}) for a in cands]
    final, _missing, note = A.choose_by_road(BARBATE, with_osm, BARBATE_MIN, ferry_of)
    assert [c.airport.iata for c in final] == ["GIB", "SVQ"]
    assert len(asked) == len(set(asked)) == 4


# ── 5. Mesure de l'existant (ops/airports_abroad.py, lecture seule) ──────────

def test_airports_abroad_lists_foreign_airports_by_kind():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))
    import airports_abroad as AA
    oa = {"TNG": "MA", "GVA": "CH", "ALC": "ES"}
    rows = [
        {"guide_token": "abcdef0123", "guest_guide": True, "country_code": "ES",
         "city": "Barbate", "place_label": "Zahora, Barbate", "airport_name": "Tanger",
         "drive_min": 49, "meta": {"iata": "TNG", "country": "MA", "reason": "principal"}},
        {"guide_token": "abcdef0123", "guest_guide": True, "country_code": "ES",
         "city": "Barbate", "place_label": None, "airport_name": "Alicante",
         "drive_min": 50, "meta": {"iata": "ALC", "country": "ES"}},
        # Fiche d'avant V2-96b : pays absent → lu dans OurAirports par le code IATA.
        {"guide_token": "9999aaaa00", "guest_guide": False, "country_code": "FR",
         "city": "Annecy", "place_label": None, "airport_name": "Genève",
         "drive_min": 45, "meta": {"iata": "GVA"}},
        {"guide_token": "1111bbbb00", "guest_guide": False, "country_code": "ES",
         "city": "X", "place_label": None, "airport_name": "Sans code", "drive_min": None,
         "meta": None},
    ]
    out = AA.abroad(rows, oa)
    # V2-117 : un pays inconnu (« ? ») n'est plus « étranger » — compté à part.
    assert [(x["kind"], x["token"], x["iata"], x["country"]) for x in out] == [
        ("voyageur", "abcdef01", "TNG", "MA"), ("logement", "9999aaaa", "GVA", "CH")]
    foreign, unknown = AA.classify(rows, oa)
    assert foreign == out
    assert [(x["token"], x["country"]) for x in unknown] == [("1111bbbb", "?")]
    txt = AA.report(foreign, unknown)
    assert "Pays inconnu (compté à part, pas « étranger ») : 1 aéroport(s) dans 1 guide(s)" \
        in txt
    assert "Guides logement publiés : 1 aéroport(s)" in txt
    assert "Guides voyageur publiés : 1 aéroport(s)" in txt
    assert "abcdef01 · Zahora, Barbate (ES) · TNG Tanger · MA · 49 min · principal" in txt
    assert "Aucun rattrapage" in txt
    src = (Path(__file__).resolve().parents[2] / "ops" / "airports_abroad.py").read_text()
    assert "SET TRANSACTION READ ONLY" in src and "httpx" not in src
