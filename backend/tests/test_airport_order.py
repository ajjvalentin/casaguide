"""Ordre d'AFFICHAGE des aéroports (V2-96d) — `enrich/airports.order_airports`.

Constat (guide voyageur La Zenia, 30/11) : la règle V2-96c choisit Alicante (ALC)
« principal » et Murcie (RMU) « second » — motif enregistré dans
`completion_meta._airport.reason` — mais la section d'arrivée affichait Murcie (44 min)
avant Alicante (52 min), rangés par temps de route.

Règle : partout où des aéroports sont listés, principal, second, regional, fallback ;
à motif égal ou absent, l'ordre d'avant (temps de route). Les fiches sans motif
(antérieures à V2-96) passent après celles qui en ont un. Gares et gares routières ne
bougent pas. Une seule fonction, appelée par la section d'arrivée, les cartes en repli,
`repo.guide_pois` (guide + /data) et `repo.list_pois` (espace propriétaire).
"""
from __future__ import annotations

import uuid

import psycopg
import pytest
from psycopg.types.json import Jsonb

from api import guide_page, repo
from enrich import airports as A
from enrich import db
from enrich.settings import settings


def _ap(name, drive, reason=None, *, code="airport", walk_m=None, meta=True):
    p = {"id": name, "category_code": code, "chapter": "H",
         "category_name": {"fr": "Aéroports"}, "map_color": "#546E7A",
         "name": name, "lat": 38.28, "lon": -0.55, "cuisine": None,
         "walk_min": None, "dist_walk_m": walk_m, "drive_min": drive,
         "owner_comment": None, "description_md": None, "opening_hours": None,
         "phone": None, "website": None}
    if reason is not None:
        p["airport_reason"] = reason
    return p


def _names(pois):
    return [p["name"] for p in pois]


# ── La fonction, pure ────────────────────────────────────────────────────────

def test_la_zenia_alc_before_rmu_despite_longer_drive():
    # Ordre reçu = temps de route (comportement d'avant) : RMU 44 min, ALC 52 min.
    rmu = _ap("Aeropuerto de la Región de Murcia", 44, "second")
    alc = _ap("Aeropuerto de Alicante-Elche", 52, "principal")
    assert _names(A.order_airports([rmu, alc])) == [alc["name"], rmu["name"]]


def test_reason_order_principal_second_regional_fallback():
    pois = [_ap("F", 10, "fallback"), _ap("R", 20, "regional"),
            _ap("S", 30, "second"), _ap("P", 40, "principal")]
    assert _names(A.order_airports(pois)) == ["P", "S", "R", "F"]


def test_reason_read_from_completion_meta_too():
    """Les fiches brutes (sans la colonne `airport_reason`) sont lues dans le méta."""
    a = _ap("B", 50)
    a["completion_meta"] = {"_airport": {"reason": "principal"}}
    b = _ap("A", 30)
    b["completion_meta"] = {"_airport": {"reason": "second"}}
    assert _names(A.order_airports([b, a])) == ["B", "A"]


def test_legacy_without_reason_keep_current_order():
    pois = [_ap("Près", 20), _ap("Moyen", 40), _ap("Loin", 70)]
    assert _names(A.order_airports(pois)) == ["Près", "Moyen", "Loin"]


def test_mixed_with_and_without_reason_legacy_last_in_current_order():
    pois = [_ap("Ancien proche", 15), _ap("Second", 30, "second"),
            _ap("Ancien loin", 45), _ap("Principal", 60, "principal"),
            _ap("Motif inconnu", 20, "bizarre")]
    assert _names(A.order_airports(pois)) == [
        "Principal", "Second", "Ancien proche", "Ancien loin", "Motif inconnu"]


def test_equal_reason_keeps_drive_time_order():
    pois = [_ap("A", 20, "regional"), _ap("B", 40, "regional")]
    assert _names(A.order_airports(pois)) == ["A", "B"]


def test_stations_untouched_and_airports_stay_in_their_slots():
    """Gares et gares routières : ni réordonnées entre elles, ni déplacées ; seuls les
    emplacements occupés par des aéroports sont permutés."""
    pois = [_ap("RMU", 44, "second"), _ap("ALC", 52, "principal"),
            _ap("Bus Torrevieja", 10, code="bus_station"),
            _ap("Bus Orihuela", 25, code="bus_station"),
            _ap("Gare Elche", 40, code="train_station"),
            _ap("Gare Alicante", 30, code="train_station")]
    assert _names(A.order_airports(pois)) == [
        "ALC", "RMU", "Bus Torrevieja", "Bus Orihuela", "Gare Elche", "Gare Alicante"]


def test_input_not_mutated():
    pois = [_ap("RMU", 44, "second"), _ap("ALC", 52, "principal")]
    A.order_airports(pois)
    assert _names(pois) == ["RMU", "ALC"]


# ── Écrans du guide ──────────────────────────────────────────────────────────

_ARRIVAL_SCHEMA = {"fields": [], "poi_categories": ["airport", "train_station"]}


def _section(code, chapter, schema):
    return {"code": code, "chapter": chapter, "sort_order": 1, "icon": None,
            "name_i18n": {"fr": code}, "field_schema": schema, "is_sensitive": False,
            "content": {}, "body_md": None, "title_override": None, "media": []}


def _prop():
    return {"id": "p1", "name": "Villa", "city": "Orihuela Costa", "region": None,
            "country_code": "ES", "lat": 37.928, "lon": -0.748, "default_lang": "fr",
            "address_line1": "Calle 1", "postal_code": None, "status": "published"}


def test_arrival_section_lists_alc_before_rmu_and_stations_after():
    pois = [_ap("Aéroport de Murcie", 44, "second"),
            _ap("Aéroport d'Alicante", 52, "principal"),
            _ap("Gare d'Elche", 30, code="train_station"),
            _ap("Gare d'Orihuela", 20, code="train_station")]
    html = guide_page._render_transport(pois, 37.928, -0.748, "fr")
    i_alc, i_rmu = html.index("Aéroport d&#x27;Alicante"), html.index("Aéroport de Murcie")
    i_elche, i_ori = html.index("Gare d&#x27;Elche"), html.index("Gare d&#x27;Orihuela")
    assert i_alc < i_rmu < i_elche < i_ori


def test_arrival_section_full_render_orders_by_reason():
    sections = [_section("A_arrival", "A", _ARRIVAL_SCHEMA)]
    pois = [_ap("Aéroport de Murcie", 44, "second"),
            _ap("Aéroport d'Alicante", 52, "principal")]
    html = guide_page.render_guide(_prop(), sections, pois, {}, "tok")
    assert html.index("Aéroport d&#x27;Alicante") < html.index("Aéroport de Murcie")


def test_fallback_cards_order_by_reason_and_legacy_unchanged():
    """Section d'arrivée masquée : cartes POI du chapitre, même ordre par motif."""
    html = guide_page._render_pois([_ap("Aéroport de Murcie", 44, "second"),
                                    _ap("Aéroport d'Alicante", 52, "principal")], "fr")
    assert html.index("Aéroport d&#x27;Alicante") < html.index("Aéroport de Murcie")
    # Sans motif : ordre actuel (temps affiché).
    html = guide_page._render_pois([_ap("Aéroport loin", 52), _ap("Aéroport près", 44)],
                                   "fr")
    assert html.index("Aéroport près") < html.index("Aéroport loin")


# ── Requêtes : guide (section d'arrivée, /data) et espace propriétaire ───────

LAT, LON = 37.928, -0.7482


@pytest.fixture()
def pid():
    oid, pid = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'R')",
                  (oid, f"{oid}@test.local"))
        c.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                         country_code, status, geom)
                     VALUES (%s, %s, 'La Zenia', 'Calle 1', 'Orihuela Costa', 'ES',
                             'published', ST_SetSRID(ST_MakePoint(%s, %s), 4326))""",
                  (pid, oid, LON, LAT))
        c.commit()
    yield pid
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()


def _insert(conn, pid, name, code, walk_m, reason=None):
    meta = {"_airport": {"reason": reason, "iata": name[:3]}} if reason else {}
    conn.execute(
        """INSERT INTO pois (property_id, geom, status, source, source_ref, category_code,
                             name, dist_walk_m, drive_min, completion_meta)
           VALUES (%s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'approved', 'osm', %s,
                   %s, %s, %s, %s, %s)""",
        (pid, LON, LAT, f"node/{uuid.uuid4().int % 10**9}", code, name, walk_m,
         walk_m // 1000, Jsonb(meta)))


def test_queries_order_airports_by_reason_stations_unchanged(pid):
    with db.connect() as conn:
        _insert(conn, pid, "RMU Murcie", "airport", 44000, "second")
        _insert(conn, pid, "ALC Alicante", "airport", 52000, "principal")
        _insert(conn, pid, "Ancien aérodrome", "airport", 30000)        # sans motif
        _insert(conn, pid, "Gare B", "train_station", 9000)
        _insert(conn, pid, "Gare A", "train_station", 20000)
        _insert(conn, pid, "Bus", "bus_station", 5000)
        conn.commit()
        want_airports = ["ALC Alicante", "RMU Murcie", "Ancien aérodrome"]
        for rows in (repo.guide_pois(conn, pid), repo.list_pois(conn, pid, None)):
            names = _names(rows)
            assert names[:3] == want_airports                  # aéroports d'abord
            assert names[3:] == ["Bus", "Gare B", "Gare A"]    # ordre SQL inchangé
        assert {r["name"]: r["airport_reason"] for r in repo.guide_pois(conn, pid)}[
            "ALC Alicante"] == "principal"
