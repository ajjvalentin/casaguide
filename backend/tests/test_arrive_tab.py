"""V2-96b — onglet « Arriver » du guide voyageur, « Venir depuis l'aéroport », gare à
l'aéroport (fait OSM) et planificateurs ferroviaires. Fonctions PURES (aucune base,
aucun réseau)."""
from __future__ import annotations

import html as _html
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/

from api import guide_page  # noqa: E402
from enrich import airports  # noqa: E402

AREA = {"emergency_numbers": {"items": [{"label": "Urgences (UE)", "number": "112"}]}}
HOME = (37.9262, -0.7233)


def _prop(**over):
    base = {"name": "Guide — La Zenia", "address_line1": "Calle Mar 5",
            "address_line2": None, "postal_code": "03189", "city": "La Zenia",
            "region": "Orihuela", "country_code": "ES", "lat": HOME[0], "lon": HOME[1],
            "default_lang": "fr", "published_langs": [], "tourism_license": None,
            "contact": {}, "geocode_accuracy": "manual", "anchor_kind": "address"}
    base.update(over)
    return base


def _transport(name, cat, *, lat, lon, drive, reason=None, meta=None, walk=None):
    m = dict(meta or {})
    if reason:
        m["reason"] = reason
    return {"id": name, "name": name, "category_code": cat, "chapter": "H",
            "category_name": {"fr": cat}, "map_color": "#546E7A", "lat": lat, "lon": lon,
            "walk_min": walk, "dist_walk_m": None, "drive_min": drive,
            "owner_comment": None, "description_md": None, "opening_hours": None,
            "phone": None, "website": None, "cuisine": None,
            "airport_reason": reason, "airport_meta": m or None}


def _resto():
    return {"id": "r", "name": "La Marejada", "category_code": "restaurant", "chapter": "F",
            "category_name": {"fr": "Restaurants"}, "map_color": "#EF6C00",
            "lat": 37.92, "lon": -0.72, "walk_min": 6, "dist_walk_m": 400,
            "drive_min": None, "owner_comment": None, "description_md": None,
            "opening_hours": None, "phone": None, "website": None, "cuisine": None}


ALC = dict(lat=38.2822, lon=-0.5581, drive=50, reason="principal",
           meta={"country": "ES", "rail_station": None})
RMU = dict(lat=37.8030, lon=-1.1250, drive=44, reason="second",
           meta={"country": "ES", "rail_station": None})


def _pois():
    # Ordre d'ENTRÉE volontairement faux : gare routière, gare, RMU (plus proche) puis ALC
    # — comme le tri alphabétique SQL + temps de route le produisait.
    return [_transport("Estación de autobuses de Torrevieja", "bus_station",
                       lat=37.978, lon=-0.682, drive=15),
            _transport("Estación de Orihuela", "train_station", lat=38.08, lon=-0.94, drive=30),
            _transport("Aeropuerto de Murcia (RMU)", "airport", **RMU),
            _transport("Aeropuerto de Alicante (ALC)", "airport", **ALC),
            _resto()]


def _guest(prop=None, pois=None, lang="fr"):
    return guide_page.render_guide(prop or _prop(), [], pois if pois is not None else _pois(),
                                   AREA, "tok", lang=lang, guest_guide=True)


def _panel(html, key):
    m = re.search(rf'<section class="tab-panel[^"]*" data-tab="{key}".*?</section>'
                  rf'(?=<section class="tab-panel|</main>)', html, re.S)
    assert m, f"panneau {key} absent"
    return m.group(0)


# ── 1. Onglets ──────────────────────────────────────────────────────────────────

def test_guest_tabs_are_arrive_around_emergency_with_arrive_active():
    html = _guest()
    order = re.findall(r'<button class="tab[^"]*" role="tab" data-tab="(\w+)"', html)
    assert order == ["arrive", "around", "emergency"]
    assert '<button class="tab on" role="tab" data-tab="arrive"' in html
    assert 'class="tab-panel tab-active" data-tab="arrive"' in html
    assert ">Arriver</button>" in html
    # 7 langues (dictionnaire auto-suffisant).
    assert ">Getting there</button>" in _guest(lang="en")
    assert ">Anreise</button>" in _guest(lang="de")


def test_guest_without_point_keeps_two_tabs():
    html = _guest(_prop(lat=None, lon=None))
    order = re.findall(r'role="tab" data-tab="(\w+)"', html)
    assert order == ["around", "emergency"]


def test_owner_guide_tabs_unchanged():
    html = guide_page.render_guide(_prop(), [], _pois(), AREA, "tok")
    order = re.findall(r'role="tab" data-tab="(\w+)"', html)
    assert order == ["home", "emergency", "around"]
    assert 'data-tab="arrive"' not in html


# ── 2. Contenu et ordre de l'onglet « Arriver » ───────────────────────────────

def test_arrive_content_order_banner_address_map_trips():
    arrive = _panel(_guest(), "arrive")
    i_banner = arrive.find('class="nav-banner"')
    i_meta = arrive.find('class="arrival-meta"')
    i_map = arrive.find('id="situ-map"')
    i_trips = arrive.find('class="transport"')
    assert -1 < i_banner < i_meta < i_map < i_trips
    assert "Me guider vers le logement" in arrive
    assert "Calle Mar 5, 03189 La Zenia" in arrive
    assert "Google Maps" in arrive and "Waze" in arrive


def test_arrive_airports_before_trains_before_buses_and_alc_before_rmu():
    arrive = _panel(_guest(), "arrive")
    at = {n: arrive.find(n) for n in ("Alicante (ALC)", "Murcia (RMU)",
                                      "Estación de Orihuela", "autobuses de Torrevieja")}
    assert all(v > -1 for v in at.values()), at
    assert (at["Alicante (ALC)"] < at["Murcia (RMU)"] < at["Estación de Orihuela"]
            < at["autobuses de Torrevieja"])


def test_no_transport_place_repeated_between_arrive_and_around():
    html = _guest()
    arrive, around = _panel(html, "arrive"), _panel(html, "around")
    for name in ("Alicante (ALC)", "Murcia (RMU)", "Estación de Orihuela",
                 "autobuses de Torrevieja"):
        assert name in arrive
        assert name not in around, f"{name} répété dans « Autour »"
    assert "La Marejada" in around            # le reste de « Autour » intact


def test_arrive_has_no_owner_data_placeholders():
    arrive = _panel(_guest(), "arrive")
    for marker in ("secret-slot", "secret-card", "contact-card", "license",
                   "sec-card", "check"):
        assert marker not in arrive, marker


def test_medallion_moves_to_the_situation_map_single_instance():
    html = _guest()
    assert html.count('id="situ-medallion"') == 1
    assert 'id="situ-medallion"' in _panel(html, "arrive")
    assert '<div id="map"></div>' in _panel(html, "around")


# ── 3. Précision : jamais une adresse promise à tort ────────────────────────────

@pytest.mark.parametrize("anchor,accuracy,area", [
    ("address", "manual", False), ("placed", "manual", False),
    ("neighborhood", "manual", True),
    (None, "city", True), (None, "manual", False), (None, "rooftop", False),
    (None, "street", False), (None, None, False),
    ("placed", "city", False),          # le client a posé le point : il fait foi
])
def test_guest_anchor_is_area_rule(anchor, accuracy, area):
    prop = _prop(anchor_kind=anchor, geocode_accuracy=accuracy)
    assert guide_page.guest_anchor_is_area(prop) is area


@pytest.mark.parametrize("prop_over", [
    {"anchor_kind": "neighborhood"},
    {"anchor_kind": None, "geocode_accuracy": "city"},
])
def test_area_position_says_sector_and_shows_no_street(prop_over):
    arrive = _panel(_guest(_prop(**prop_over)), "arrive")
    assert "Me guider vers le secteur" in arrive
    assert "vers le logement" not in arrive
    assert "Calle Mar 5" not in arrive and ">Adresse<" not in arrive
    assert "Coordonnées GPS du secteur" in arrive
    en = _panel(_guest(_prop(**prop_over), lang="en"), "arrive")
    assert "Take me to the area" in en and "Calle Mar 5" not in en


def test_guest_without_street_shows_no_address_row():
    # Le tunnel n'a pas reçu de rue : address_line1 = commune (repli NOT NULL).
    arrive = _panel(_guest(_prop(address_line1="La Zenia", postal_code=None)), "arrive")
    assert ">Adresse<" not in arrive
    assert "Coordonnées GPS" in arrive and "Me guider vers le logement" in arrive


# ── 4. « Venir depuis l'aéroport » ──────────────────────────────────────────────

def _alc_block(meta):
    pois = [_transport("Aeropuerto de Alicante (ALC)", "airport", lat=38.2822,
                       lon=-0.5581, drive=50, reason="principal", meta=meta)]
    arrive = _panel(_guest(pois=pois), "arrive")
    m = re.search(r'<div class="trip-from-airport">.*?</div></div>', arrive, re.S)
    assert m, "bloc « Venir depuis l'aéroport » absent"
    return _html.unescape(m.group(0))


def test_transit_link_from_airport_to_guide_point():
    block = _alc_block({"country": "ES", "rail_station": None})
    url = ("https://www.google.com/maps/dir/?api=1&origin=38.2822%2C-0.5581"
           "&destination=37.9262%2C-0.7233&travelmode=transit")
    assert url in block
    assert "Itinéraire en transports en commun" in block


def test_airport_with_station_known_country_shows_fact_and_planner():
    st = {"name": "Aeropuerto T4", "name_en": None, "dist_m": 120, "near": "terminal"}
    block = _alc_block({"country": "ES", "rail_station": st})
    assert "Gare ferroviaire à l'aéroport : Aeropuerto T4" in block
    assert 'href="https://www.renfe.com"' in block and "Horaires des trains (Renfe)" in block


def test_airport_with_station_unknown_country_no_planner():
    st = {"name": "空港第2ビル", "name_en": "Narita Airport Terminal 2·3", "dist_m": 21}
    block = _alc_block({"country": "JP", "rail_station": st})
    assert ("Gare ferroviaire à l'aéroport : Narita Airport Terminal 2·3 (空港第2ビル)"
            in block)
    assert "Horaires des trains" not in block and "trip-btn rail" not in block


def test_airport_without_station_no_fact_no_planner():
    block = _alc_block({"country": "ES", "rail_station": None})
    assert "Gare ferroviaire" not in block and "Horaires des trains" not in block
    assert "travelmode=transit" in block


def test_legacy_airport_record_shows_transit_link_only():
    """Fiche d'aéroport d'avant V2-96b (ni pays ni gare) : le lien d'itinéraire seul."""
    block = _alc_block({})
    assert "travelmode=transit" in block
    assert "Gare ferroviaire" not in block and "Horaires des trains" not in block


def test_never_a_sentence_promising_a_connection():
    st = {"name": "Genève-Aéroport", "name_en": None, "dist_m": 250}
    for lang in guide_page.GUIDE_LANGS:
        pois = [_transport("Aéroport de Genève", "airport", lat=46.23, lon=6.11, drive=110,
                           reason="principal", meta={"country": "CH", "rail_station": st})]
        arrive = _panel(_guest(_prop(lat=46.21, lon=7.26), pois=pois, lang=lang), "arrive")
        low = _html.unescape(arrive).lower()
        for promise in ("liaison", "train direct", "jusqu'au logement",
                        "to the property by train", "connection", "conexión",
                        "verbindung zum", "collegamento", "direct train"):
            assert promise not in low, (lang, promise)
    # La phrase factuelle, et seulement elle, dans chaque langue.
    for lang in guide_page.GUIDE_LANGS:
        assert "{name}" in guide_page._UI7["airport_rail_station"][lang]


def test_no_airport_block_for_train_or_bus():
    arrive = _panel(_guest(), "arrive")
    assert arrive.count('class="trip-from-airport"') == 2      # ALC + RMU seulement


# ── 5. Guide de logement : section d'arrivée ────────────────────────────────────

_ARRIVAL = {"fields": [], "poi_categories": ["airport", "train_station", "bus_station"]}


def _owner_arrival(pois):
    sec = {"code": "A_arrival", "chapter": "A", "name_i18n": {"fr": "Arrivée"},
           "field_schema": _ARRIVAL, "content": {}, "body_md": None, "media": []}
    html = guide_page.render_guide(_prop(), [sec], pois, AREA, "tok")
    m = re.search(r'<article class="sec-card" id="A_arrival">.*?</article>', html, re.S)
    return m.group(0)


def test_owner_arrival_trains_now_before_buses():
    art = _owner_arrival(_pois())
    assert (art.find("Alicante (ALC)") < art.find("Murcia (RMU)")
            < art.find("Estación de Orihuela") < art.find("autobuses de Torrevieja"))


def test_owner_arrival_otherwise_unchanged():
    """Hors ordre et bloc aéroport : bandeau « logement », adresse complète, GPS, carte
    de situation, trajets — à l'identique (aucun libellé « secteur », aucun médaillon)."""
    art = _owner_arrival(_pois())
    assert "Me guider vers le logement" in art and "secteur" not in art
    assert "Calle Mar 5, 03189 La Zenia" in art and "Coordonnées GPS" in art
    assert '<div class="situ-map" id="situ-map" aria-hidden="true"></div>' in art
    assert "situ-medallion" not in art
    # Une gare / gare routière : bloc identique à V2-96d (aucun ajout).
    trips = re.findall(r'<div class="trip">.*?</div></div>', art, re.S)
    bus = next(t for t in trips if "Torrevieja" in t)
    assert bus == ('<div class="trip"><div class="trip-head"><b>Estación de autobuses de '
                   'Torrevieja</b><span class="trip-dur">15 min en voiture</span></div>'
                   '<div class="trip-btns"><a class="trip-btn gmaps" href="https://www.'
                   'google.com/maps/dir/?api=1&origin=37.978,-0.682&destination=37.9262,'
                   '-0.7233" target="_blank" rel="noopener">Voir l&#x27;itinéraire</a></div></div>')
    # L'aéroport gagne « Venir depuis l'aéroport », comme dans le guide voyageur.
    assert art.count('class="trip-from-airport"') == 2


def test_order_transport_is_explicit_and_stable():
    pois = _pois()[:4]
    ordered = [p["category_code"] for p in guide_page.order_transport(pois)]
    assert ordered == ["airport", "airport", "train_station", "bus_station"]
    names = [p["name"] for p in guide_page.order_transport(pois)]
    assert names[0].endswith("(ALC)")
    assert guide_page._TRANSPORT_ORDER == ("airport", "train_station", "bus_station")


# ── 6. Gare à l'aéroport : règle PURE de la moisson ─────────────────────────────

def _st(name, lat, lon, **tags):
    return {"type": "node", "id": abs(hash(name)) % 10**8, "lat": lat, "lon": lon,
            "tags": {"railway": "station", "name": name, **tags}}


def test_query_fetches_stations_in_the_same_single_request():
    a = airports.Airport(iata="GVA", type="large_airport", scheduled=True,
                         name="Geneva", lat=46.238, lon=6.109)
    q = airports.build_osm_query([a], 60)
    assert q.count("[out:json]") == 1
    assert 'nwr["railway"~"^(station|halt)$"](around:4800,46.238,6.109);' in q


@pytest.mark.parametrize("tags,expected", [
    ({"railway": "station", "name": "Genève-Aéroport"}, True),
    ({"railway": "halt", "name": "Halte"}, True),
    ({"railway": "station", "name": "M", "station": "subway"}, False),
    ({"railway": "station", "name": "M", "subway": "yes"}, False),
    ({"railway": "station", "name": "M", "subway": "yes", "train": "yes"}, True),
    ({"railway": "station", "name": "Mono", "monorail": "yes"}, False),
    ({"railway": "station", "name": "LR", "station": "light_rail"}, False),
    ({"railway": "station", "name": "Fret", "usage": "freight"}, False),
    ({"railway": "station", "name": "Musée", "railway:preserved": "yes"}, False),
    ({"railway": "station"}, False),                       # sans nom
    ({"railway": "tram_stop", "name": "Tram"}, False),
])
def test_is_train_station(tags, expected):
    assert airports.is_train_station(tags) is expected


def _match(elements):
    a = airports.Airport(iata="XXX", type="large_airport", scheduled=True,
                         name="Test", lat=40.0, lon=3.0)
    aero = {"type": "way", "id": 1, "center": {"lat": 40.0, "lon": 3.0},
            "tags": {"aeroway": "aerodrome", "iata": "XXX", "name": "Test Airport"}}
    return airports.match_osm([a], [aero, *elements])[0]


def test_station_found_near_a_terminal():
    term = {"type": "way", "id": 2, "center": {"lat": 40.010, "lon": 3.0},
            "tags": {"aeroway": "terminal"}}
    near = _st("Aeropuerto", 40.0145, 3.0)            # ~500 m de l'aérogare
    far = _st("Pueblo", 40.030, 3.0)                  # ~2,2 km
    m = _match([term, near, far])
    assert m.rail and m.rail["name"] == "Aeropuerto" and m.rail["near"] == "terminal"
    assert 450 <= m.rail["dist_m"] <= 550


def test_station_beyond_800m_of_every_terminal_is_absent():
    term = {"type": "way", "id": 2, "center": {"lat": 40.010, "lon": 3.0},
            "tags": {"aeroway": "terminal"}}
    m = _match([term, _st("Pueblo", 40.0185, 3.0)])  # ~950 m
    assert m.rail is None


def test_no_terminal_falls_back_to_aerodrome_point():
    m = _match([_st("Halte", 40.005, 3.0)])           # ~560 m du point
    assert m.rail and m.rail["near"] == "aerodrome"


def test_subway_only_airport_has_no_rail_fact():
    term = {"type": "way", "id": 2, "center": {"lat": 40.010, "lon": 3.0},
            "tags": {"aeroway": "terminal"}}
    m = _match([term, _st("Metro T1", 40.0101, 3.0, station="subway", subway="yes")])
    assert m.rail is None


def test_choice_meta_records_country_and_station_key():
    a = airports.Airport(iata="GVA", type="large_airport", scheduled=True,
                         name="Geneva", lat=46.2, lon=6.1, country="ch",
                         rail={"name": "Genève-Aéroport", "dist_m": 250})
    meta = airports.choice_meta(airports.Choice(a, "principal", 110.0, 120.0))
    assert meta["country"] == "CH"
    assert meta["rail_station"]["name"] == "Genève-Aéroport"
    none = airports.choice_meta(airports.Choice(
        airports.Airport(iata="ALC", type="large_airport", scheduled=True, name="A",
                         lat=38.2, lon=-0.5, country="ES"), "principal", 50.0, 40.0))
    assert "rail_station" in none and none["rail_station"] is None   # cherché, absent


# ── 7. Table des planificateurs (donnée versionnée) ─────────────────────────────

def test_rail_planner_table_is_well_formed():
    raw = json.loads(guide_page._RAIL_PLANNERS_PATH.read_text(encoding="utf-8"))
    planners = raw["planners"]
    assert planners, "table vide"
    for cc, row in planners.items():
        assert re.fullmatch(r"[A-Z]{2}", cc), cc
        assert row["url"].startswith("https://") and row["operator"].strip()
    assert guide_page.rail_planners()["ES"]["operator"] == "Renfe"
    assert "JP" not in guide_page.rail_planners()


# ── 8. Libellés : 7 langues ─────────────────────────────────────────────────────

def test_new_labels_exist_in_every_guide_language():
    for key in ("tab_arrive", "nav_take_me_area", "gps_area", "transit_route",
                "airport_rail_station", "rail_planner"):
        for lang in guide_page.GUIDE_LANGS:
            assert guide_page._UI7[key].get(lang, "").strip(), (key, lang)
