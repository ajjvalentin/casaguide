"""V2-112b — un temps de route vers un point « rabattu » ne vaut rien.

Constat RÉEL (9/12, Zahora, Barbate) : la table OSRM publique rend 49 min vers l'aéroport
de Tanger ; `destinations[i].distance` = 41 004 m — le service ne connaît pas de route au
point demandé (au Maroc) et se rabat, sans le dire, sur le point de son graphe le plus
proche, sur la côte espagnole. Il n'y a pas de ferry. Le temps rendu est celui jusqu'à ce
point de rabattement.

Les tests s'appuient sur la fixture `fixtures/osrm_zahora_20261209.json` : valeurs
RELEVÉES par André sur le service réel, réponse RECONSTITUÉE dans la forme documentée de
l'API v5 (la fixture dit champ par champ ce qui est relevé et ce qui est reconstitué).
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from enrich import airports as A, distance, overpass  # noqa: E402
from enrich.settings import settings  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
ZAHORA = json.loads((FIX / "osrm_zahora_20261209.json").read_text(encoding="utf-8"))
ORIGIN = (ZAHORA["origin"]["lat"], ZAHORA["origin"]["lon"])
MEASURED = {m["iata"]: m for m in ZAHORA["measured"]["table"]}
BY = {a.iata: a for a in A.load_airports()}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(settings, "politeness_delay_s", 0)
    monkeypatch.setattr(settings, "osrm_max_snap_m", 1000.0)
    distance._UNAVAILABLE.clear()
    yield
    distance._UNAVAILABLE.clear()


# ── Faux service : rejoue la réponse reconstituée, au point demandé près ─────

def _key(lon: float, lat: float) -> tuple[float, float]:
    return (round(lon, 6), round(lat, 6))


class RealZahora:
    """OSRM qui ne connaît que les points RELEVÉS de Zahora. Table : construite, dans
    l'ordre de la requête, depuis les valeurs relevées (forme de `reconstructed`) ;
    route : la réponse reconstituée vers Tanger, sinon toutes étapes « driving »."""

    def __init__(self, *, drop=(), origin_snap=4.2, silent=False):
        self.by_point = {_key(*m["requested"]): m for m in MEASURED.values()}
        self.drop, self.origin_snap, self.silent = set(drop), origin_snap, silent
        self.table_calls = 0
        self.route_calls: list[str] = []
        self.tables: list[dict] = []

    def _overpass(self):
        els = []
        for i, m in enumerate(MEASURED.values()):
            a = BY[m["iata"]]
            els.append({"type": "way", "id": 5000 + i, "center": {"lat": a.lat, "lon": a.lon},
                        "tags": {"aeroway": "aerodrome", "iata": a.iata, "name": a.name}})
            lon, lat = m["requested"]           # l'aérogare = le point demandé relevé
            els.append({"type": "way", "id": 6000 + i, "center": {"lat": lat, "lon": lon},
                        "tags": {"aeroway": "terminal"}})
        return {"elements": els}

    def handle(self, req: httpx.Request) -> httpx.Response:
        url = urlsplit(str(req.url))
        if req.method == "POST":
            return httpx.Response(200, json=self._overpass())
        if self.silent:
            raise httpx.ConnectError("service muet")
        tail = url.path.split("/driving/")[1]
        pts = [tuple(float(x) for x in c.split(",")) for c in tail.split(";")]
        if "/table/" in url.path:
            self.table_calls += 1
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            assert q == {"sources": "0", "annotations": "duration,distance"}
            ms = [self.by_point[_key(*p)] for p in pts[1:]]
            o = {"hint": "o", "distance": self.origin_snap, "name": "",
                 "location": list(pts[0])}
            body = {"code": "Ok",
                    "durations": [[0.0] + [m["duration_min"] * 60.0 for m in ms]],
                    "distances": [[0.0] + [m["distance_km"] * 1000.0 for m in ms]],
                    "sources": [o],
                    "destinations": [o] + [{"hint": m["iata"], "distance": m["snap_m"],
                                            "name": "", "location": m["requested"]}
                                           for m in ms]}
            for k in self.drop:
                body.pop(k, None)
            self.tables.append(body)
            return httpx.Response(200, json=body)
        m = self.by_point[_key(*pts[1])]
        self.route_calls.append(m["iata"])
        if m["iata"] == "TNG":
            return httpx.Response(200, json=ZAHORA["reconstructed"]["route_TNG"])
        total = m["duration_min"] * 60.0
        step = {"mode": "driving", "name": "", "distance": m["distance_km"] * 1000.0,
                "duration": total, "weight": total, "maneuver": {"type": "depart"}}
        return httpx.Response(200, json={"code": "Ok", "routes": [{"legs": [{"steps": [step]}],
                                         "duration": total}], "waypoints": []})


def _client(osrm) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(osrm.handle))


def _measured_airports():
    return [BY[i] for i in MEASURED]


def _harvest(osrm):
    with _client(osrm) as c:
        return A.harvest(ORIGIN, c, airports_list=_measured_airports())


def _table(body: dict, n: int):
    """`_osrm_table` sur une réponse donnée (n destinations)."""
    def h(req):
        return httpx.Response(200, json=body)
    with httpx.Client(transport=httpx.MockTransport(h)) as c:
        return distance._osrm_table(settings.osrm_drive_url, ORIGIN,
                                    [(0.0, float(i)) for i in range(n)], c)


def _body(snaps, origin_snap=4.2, durations=None):
    n = len(snaps)
    dur = durations or [600.0 + 60 * i for i in range(n)]
    o = {"hint": "o", "distance": origin_snap, "name": "", "location": [0, 0]}
    return {"code": "Ok", "durations": [[0.0, *dur]],
            "distances": [[0.0, *[5000.0 + 100 * i for i in range(n)]]],
            "sources": [o],
            "destinations": [o] + [{"hint": str(i), "distance": s, "name": "",
                                    "location": [0, 0]} for i, s in enumerate(snaps)]}


# ── 1. La réponse reconstituée de Zahora, telle que le code la lit ───────────

def test_zahora_real_table_tanger_tetouan_unreachable():
    rows = _table(ZAHORA["reconstructed"]["table_response"], 5)
    by = dict(zip(MEASURED, rows))
    for iata in ("TNG", "TTU"):
        assert distance.is_unreachable(by[iata])
        assert by[iata]["dur_s"] is None and by[iata]["dist_m"] is None
        assert by[iata]["snap_m"] == MEASURED[iata]["snap_m"]
    for iata in ("XRY", "GIB", "SVQ"):
        assert not distance.is_unreachable(by[iata])
        assert by[iata]["dur_s"] == MEASURED[iata]["duration_min"] * 60
        assert by[iata]["dist_m"] == MEASURED[iata]["distance_km"] * 1000


def test_zahora_real_route_to_tanger_has_no_ferry():
    """L'itinéraire relevé ne contient AUCUN ferry : la détection de V2-112 ne pouvait
    rien écarter (c'est ce que la production a montré)."""
    osrm = RealZahora()
    with _client(osrm) as c:
        assert A.route_uses_ferry(ORIGIN, (35.7259436, -5.913283), c) is False


# ── 2. Aéroports de Zahora sur les chiffres réels ────────────────────────────

def test_zahora_airports_unreachable_excluded_never_estimated():
    osrm = RealZahora()
    pois, trace = _harvest(osrm)
    assert [(u["iata"], u["snap_m"]) for u in trace["unreachable"]] == [
        ("TNG", 41004), ("TTU", 52259)]
    chosen = [(c["iata"], c["reason"], c["drive_min"]) for c in trace["chosen"]]
    # Ce que la règle ACTUELLE retient sur les chiffres réels (rapport V2-112b) :
    # Gibraltar principal (aucun grand aéroport dans la fenêtre de 90 min → le grand le
    # plus rapide), Séville second (125 ≤ 1,3 × 97). Jerez (67 min, moyen) n'est PAS
    # retenu : au-delà des 60 min du régional, et un moyen n'est jamais « principal »
    # quand un grand existe dans le rayon de 250 km.
    assert chosen == [("GIB", "principal", 97.0), ("SVQ", "second", 125.0)]
    assert "TNG" not in str(trace["chosen"]) and "TTU" not in str(trace["chosen"])
    # Aucun repêchage : jamais d'appel `route` vers un injoignable, aucune fiche.
    assert "TNG" not in osrm.route_calls and "TTU" not in osrm.route_calls
    assert {p["completion_meta"]["_airport"]["iata"] for p in pois} == {"GIB", "SVQ"}
    assert osrm.table_calls == 1


def test_zahora_unreachable_airport_has_no_time_at_all():
    """`_drive_table` : l'injoignable n'a PAS de temps (None) et est listé à part —
    ce qui distingue « injoignable » de « service muet » pour la règle."""
    osrm = RealZahora()
    with _client(osrm) as c:
        cands = A.match_osm(_measured_airports(), osrm._overpass()["elements"])
        minutes, unreachable = A._drive_table(ORIGIN, cands, c)
    assert unreachable == {"TNG": 41004, "TTU": 52259}
    assert minutes == {"TNG": None, "TTU": None, "XRY": 67.0, "GIB": 97.0, "SVQ": 125.0}


def test_zahora_control_off_is_head_choice(monkeypatch):
    """Contrôle à 0 : comportement du HEAD — Tanger et Tétouan reviennent."""
    monkeypatch.setattr(settings, "osrm_max_snap_m", 0)
    _pois, trace = _harvest(RealZahora())
    assert [(c["iata"], c["reason"]) for c in trace["chosen"]] == [
        ("TNG", "principal"), ("TTU", "second")]
    assert "unreachable" not in trace


def test_service_mute_airport_estimated_not_excluded():
    """Service muet (erreur réseau) : estimation à vol d'oiseau comme au HEAD, aucun
    aéroport écarté comme injoignable."""
    osrm = RealZahora(silent=True)
    _pois, trace = _harvest(osrm)
    assert "unreachable" not in trace
    assert trace["chosen"]                               # la règle choisit sur estimation
    est = {c["iata"]: c["drive_min"] for c in trace["chosen"]}
    for iata, m in est.items():
        assert m == pytest.approx(A.estimate_drive_min(A.crow_km(ORIGIN, BY[iata])), abs=0.1)


def test_destinations_absent_is_head_behaviour_for_airports():
    _pois, trace = _harvest(RealZahora(drop=("destinations",)))
    assert [c["iata"] for c in trace["chosen"]] == ["TNG", "TTU"]
    assert "unreachable" not in trace


# ── 3. Le seuil ──────────────────────────────────────────────────────────────

def test_threshold_999_kept_1000_kept_1001_refused():
    rows = _table(_body([999, 1000, 1001, 999.9]), 4)
    assert [distance.is_unreachable(r) for r in rows] == [False, False, True, False]
    assert rows[2] == {"dist_m": None, "dur_s": None, "status": distance.UNREACHABLE,
                       "snap_m": 1001}
    assert rows[0] == {"dist_m": 5000, "dur_s": 600, "snap_m": 999}


def test_threshold_setting_follows_env_value(monkeypatch):
    monkeypatch.setattr(settings, "osrm_max_snap_m", 50.0)
    rows = _table(_body([49, 51]), 2)
    assert [distance.is_unreachable(r) for r in rows] == [False, True]


def test_threshold_zero_is_head_exact(monkeypatch):
    """Réglage 0 : exactement la sortie du HEAD (même rabattue de 41 km, aucune clé de
    plus, aucun journal)."""
    monkeypatch.setattr(settings, "osrm_max_snap_m", 0)
    body = ZAHORA["reconstructed"]["table_response"]
    rows = _table(body, 5)
    head = [{"dist_m": round(d), "dur_s": round(t)}
            for d, t in zip(body["distances"][0][1:], body["durations"][0][1:])]
    assert rows == head


def test_origin_snapped_beyond_threshold_all_unreachable(caplog):
    with caplog.at_level(logging.WARNING, logger="casaguide.distance"):
        rows = _table(_body([3, 5, 7], origin_snap=1500), 3)
    assert all(distance.is_unreachable(r) for r in rows)
    assert all(r["dur_s"] is None and r["origin_snap_m"] == 1500 for r in rows)
    assert any("ORIGINE rabattue" in r.getMessage() for r in caplog.records)


def test_origin_snapped_without_destinations_field_still_all_unreachable():
    body = _body([3, 5], origin_snap=2500)
    body.pop("destinations")
    rows = _table(body, 2)
    assert all(distance.is_unreachable(r) and r.get("snap_m") is None for r in rows)


def test_destinations_absent_is_head_behaviour(caplog):
    body = _body([50_000, 5])
    body.pop("destinations")
    body.pop("sources")
    with caplog.at_level(logging.INFO, logger="casaguide.distance"):
        rows = _table(body, 2)
    assert rows == [{"dist_m": 5000, "dur_s": 600}, {"dist_m": 5100, "dur_s": 660}]
    assert any("absentes de la réponse" in r.getMessage() for r in caplog.records)


def test_destination_distance_unreadable_is_head_behaviour():
    body = _body([50_000, 5])
    body["destinations"][1].pop("distance")
    rows = _table(body, 2)
    assert rows == [{"dist_m": 5000, "dur_s": 600}, {"dist_m": 5100, "dur_s": 660}]


def test_unreachable_does_not_trip_the_breaker():
    _table(_body([5000]), 1)
    assert settings.osrm_drive_url not in distance._UNAVAILABLE


# ── 4. Toutes catégories : `compute_distances` et plafond de pertinence ─────

def _two_tables(drive_snaps, walk_snaps, *, walk_silent=False):
    def h(req):
        url = str(req.url)
        n = url.split("/table/v1/driving/")[1].split("?")[0].count(";")
        if url.startswith(settings.osrm_walk_url):
            if walk_silent:
                raise httpx.ConnectError("muet")
            return httpx.Response(200, json=_body(walk_snaps[:n],
                                                  durations=[1200.0] * n))
        return httpx.Response(200, json=_body(drive_snaps[:n]))
    return httpx.Client(transport=httpx.MockTransport(h))


def _pois(n):
    return [{"name": f"P{i}", "lat": ORIGIN[0] + 0.01 * (i + 1), "lon": ORIGIN[1]}
            for i in range(n)]


def test_unreachable_poi_gets_no_invented_time():
    pois = _pois(3)
    with _two_tables([5, 5000, 5000], [5, 5000, 8]) as c:
        distance.compute_distances(ORIGIN, pois, client=c)
    ok, both, drive_only = pois
    assert ok["drive_min"] == 10 and ok["walk_min"] == 20 and "_unreachable" not in ok
    assert (both["drive_min"], both["dist_drive_m"], both["walk_min"],
            both["dist_walk_m"]) == (None, None, None, None)
    assert both["_unreachable"] == {"drive": 5000, "walk": 5000}
    # Injoignable en voiture, joignable à pied : seul le temps de route manque.
    assert drive_only["drive_min"] is None and drive_only["dist_drive_m"] is None
    assert drive_only["walk_min"] == 20 and drive_only["_unreachable"] == {"drive": 5000}


def test_walk_table_same_rule():
    pois = _pois(1)
    with _two_tables([5], [1001]) as c:
        distance.compute_distances(ORIGIN, pois, client=c)
    assert pois[0]["walk_min"] is None and pois[0]["dist_walk_m"] is None
    assert pois[0]["_unreachable"] == {"walk": 1001} and pois[0]["drive_min"] == 10


def test_mute_walk_service_still_estimates_like_head():
    pois = _pois(1)
    with _two_tables([5], [5], walk_silent=True) as c:
        distance.compute_distances(ORIGIN, pois, client=c)
    assert pois[0]["walk_min"] is not None and "_unreachable" not in pois[0]


def test_marker_reflects_last_computation_only():
    pois = _pois(1)
    with _two_tables([5000], [5000]) as c:
        distance.compute_distances(ORIGIN, pois, client=c)
    with _two_tables([5], [5]) as c:
        distance.compute_distances(ORIGIN, pois, client=c)
    assert "_unreachable" not in pois[0] and pois[0]["drive_min"] == 10


def test_unreachable_is_beyond_the_drive_cap():
    """Traité comme HORS PLAFOND : retiré hors du rayon de préférence d'une catégorie
    plafonnée ; gardé (sans temps) dans le rayon, ou sans plafond (plage, site)."""
    far = {"name": "far", "crow_m": 9000, "drive_min": None,
           "_unreachable": {"drive": 4000}}
    near = {"name": "near", "crow_m": 500, "drive_min": None,
            "_unreachable": {"drive": 4000}}
    walk_only = {"name": "walk", "crow_m": 9000, "drive_min": 12,
                 "_unreachable": {"walk": 4000}}
    kept, dropped = overpass.apply_drive_cap([far, near, walk_only], 2000, 20)
    assert [p["name"] for p in kept] == ["near", "walk"] and dropped == 1
    kept, dropped = overpass.apply_drive_cap([far, near], 2000, None)    # sans plafond
    assert len(kept) == 2 and dropped == 0


def test_head_cap_unchanged_without_marker():
    pois = [{"name": "a", "crow_m": 9000, "drive_min": None},        # muet : gardé
            {"name": "b", "crow_m": 9000, "drive_min": 25},          # au-delà : retiré
            {"name": "c", "crow_m": 9000, "drive_min": 15}]
    kept, dropped = overpass.apply_drive_cap(pois, 2000, 20)
    assert [p["name"] for p in kept] == ["a", "c"] and dropped == 1


def test_judge_prompt_says_unknown_for_unreachable():
    """Effet sur le texte envoyé à l'IA : une fiche injoignable part au juge en
    « distance inconnue » (au HEAD : le temps jusqu'au point de rabattement)."""
    from enrich import judge
    p = {"id": "x", "name": "Lieu", "category_code": "beach", "walk_min": None,
         "drive_min": None}
    assert "distance inconnue" in judge.build_prompt({"city": "Barbate"}, [p])


# ── 5. Équivalence : tout rabattu à moins de 1 000 m = HEAD à l'identique ────

def test_equivalence_with_head_when_all_snaps_below_threshold():
    """Guide entier (moisson, aéroports, distances, descriptions, juge, publication),
    rabattements tous ≤ 999,4 m : fiches écrites, journal (`steps` et journal Python),
    coûts et requêtes au modèle identiques à la référence produite sur cab9ae3."""
    from tests import v2112b_scenario as S
    ref = (FIX / "v2112b_equivalence_cab9ae3.json").read_text(encoding="utf-8")
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        got = S.normalized(conn) + "\n"
    assert got == ref


# ── 6. La sonde `ops/osrm_probe.py` (lecture seule) ──────────────────────────

def _probe_mod():
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "ops" / "osrm_probe.py"
    spec = importlib.util.spec_from_file_location("osrm_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_probe_reads_zahora_like_the_pipeline():
    P = _probe_mod()
    origin_snap, rows = P.read_table(ZAHORA["reconstructed"]["table_response"], 5, 1000)
    assert origin_snap == 4.2
    assert [(r["snap_m"], r["verdict"], r["dur_min"], r["dist_km"]) for r in rows] == [
        (41004, "INJOIGNABLE", 49.0, 53.0), (52259, "INJOIGNABLE", 55.0, 62.0),
        (40, "ok", 67.0, 78.0), (31, "ok", 97.0, 101.0), (38, "ok", 125.0, 162.0)]
    assert P.read_table(ZAHORA["reconstructed"]["table_response"], 5, 0)[1][0]["verdict"] == "ok"
    assert P.route_modes(ZAHORA["reconstructed"]["route_TNG"]) == {"driving": 53.0}
    assert P.route_modes({"code": "NoRoute"}) is None
    assert P.parse_point("28.09,-17.11:La Gomera") == (28.09, -17.11, "La Gomera")
    with pytest.raises(ValueError):
        P.parse_point("128.09,-17.11")   # lon,lat inversés : latitude hors bornes


def test_probe_queries_real_shape_and_saves_raw():
    P = _probe_mod()
    osrm = RealZahora()
    dests = [(m["requested"][1], m["requested"][0], i) for i, m in MEASURED.items()]
    lines: list[str] = []
    with _client(osrm) as c:
        raw = P.probe(c, settings.osrm_drive_url, ORIGIN, dests, limit=1000, route=True,
                      delay=0, ua="test", out=lines.append)
    assert osrm.table_calls == 1 and osrm.route_calls == list(MEASURED)
    assert raw["tables"][0]["response"] == osrm.tables[0]
    assert "rabattue de 4 m" in lines[0]
    tng = next(x for x in lines if x.lstrip().startswith("TNG"))
    assert "41004 m" in tng and "INJOIGNABLE" in tng and "driving 53 km" in tng


def test_probe_never_writes():
    src = (Path(__file__).resolve().parents[2] / "ops" / "osrm_probe.py").read_text()
    for word in ("INSERT", "UPDATE ", "DELETE", "commit()"):
        assert word not in src
    assert "SET TRANSACTION READ ONLY" in src


def test_probe_guide_points_reads_a_guide_by_token():
    """`--token` : point du logement et fiches non rejetées, en transaction LECTURE SEULE
    (un lien `/g/slug-jeton` collé tel quel est accepté)."""
    import uuid
    P = _probe_mod()
    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        conn.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'T')",
                     (oid, f"{oid}@test.local"))
        tok = conn.execute(
            """INSERT INTO properties (id, owner_id, name, address_line1, city,
                                       country_code, geom)
               VALUES (%s, %s, 'Zahora', 'x', 'Barbate', 'ES',
                       ST_SetSRID(ST_MakePoint(-6.0334, 36.206), 4326))
               RETURNING guide_token""", (pid, oid)).fetchone()["guide_token"]
        for name, status, lon in (("Playa", "approved", -6.04), ("Rejet", "rejected", -6.05)):
            conn.execute(
                """INSERT INTO pois (property_id, category_code, name, geom, source, status)
                   VALUES (%s, 'beach', %s, ST_SetSRID(ST_MakePoint(%s, 36.2), 4326),
                           'osm', %s)""", (pid, name, lon, status))
        conn.commit()
        try:
            conn.execute("SET TRANSACTION READ ONLY")
            origin, dests = P.guide_points(conn, f"https://holaguia.com/g/zahora-{tok}")
            conn.rollback()
            assert origin == pytest.approx((36.206, -6.0334))
            assert [d[2] for d in dests] == ["beach · Playa"]
        finally:
            conn.execute("DELETE FROM owners WHERE id = %s", (oid,))
            conn.commit()
