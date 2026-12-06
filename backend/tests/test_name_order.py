"""V2-105 — un nom que le client peut lire, toujours en tête.

Constat (production, 6/12, guide voyageur d'Oía, Santorin) : l'onglet « Arriver »
affichait l'aéroport « Διεθνής Αερολιμένας Σαντορίνης », en grec seul. Le bloc de trajet
(`guide_page._render_transport`) lisait `name` sans passer par la règle des lieux OSM.
Règle : `content_rules.name_order` — latin en tête, original en second ; sans nom latin,
l'original seul. Fonctions PURES (aucune base, aucun réseau).
"""
from __future__ import annotations

import copy
import html as _html
import json
import re
from pathlib import Path

from api import guide_page
from enrich import content_rules as cr

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GREEK = "Διεθνής Αερολιμένας Σαντορίνης"


def _airport(name, iata, cc, *, name_latin=None, name_local=None, human=(), rail=None,
             metro=None):
    return {"id": iata, "name": name, "category_code": "airport", "chapter": "H",
            "category_name": {"fr": "Aéroports"}, "map_color": "#546E7A",
            "lat": 36.40, "lon": 25.48, "walk_min": None, "dist_walk_m": None,
            "drive_min": 25, "owner_comment": None, "description_md": None,
            "opening_hours": None, "phone": None, "website": None, "cuisine": None,
            "name_local": name_local, "name_latin": name_latin, "addr_local": None,
            "human_fields": list(human), "source": "osm", "airport_reason": "principal",
            "airport_meta": {"iata": iata, "reason": "principal", "country": cc,
                             "rail_station": rail, "metro_station": metro,
                             "source": "ourairports"}}


def _prop(cc="GR", **over):
    base = {"name": "Guide — Oía", "address_line1": "Oia", "address_line2": None,
            "postal_code": None, "city": "Oía", "region": None, "country_code": cc,
            "lat": 36.46, "lon": 25.38, "default_lang": "fr", "published_langs": [],
            "tourism_license": None, "contact": {}, "geocode_accuracy": "manual",
            "anchor_kind": "address"}
    base.update(over)
    return base


def _transport_html(pois, prop, lang="fr"):
    shown = guide_page.prepare_display_pois(copy.deepcopy(pois), prop, lang)
    return guide_page._render_transport(shown, prop["lat"], prop["lon"], lang)


def _head(html):
    return _html.unescape(re.search(r'<div class="trip-head"><b>(.*?)</b>', html).group(1))


def _local_rows(html):
    return [_html.unescape(v) for v in re.findall(
        r'class="copy-row poi-local" data-speak.*?data-copy-value[^>]*>(.*?)</span>', html, re.S)]


# ── La règle, pure ───────────────────────────────────────────────────────────

def test_name_order_rule():
    # non latin + latin connu → latin en tête, original en second (s'il a sa place)
    assert cr.name_order(GREEK, latin=["Santorini International Airport"],
                         original_ok=True) == ("Santorini International Airport", GREEK)
    # … sans place pour l'original (pays latin ou autre écriture) → latin seul
    assert cr.name_order(GREEK, latin=["Santorini International Airport"]) == \
        ("Santorini International Airport", None)
    # un candidat qui n'est pas latin n'est jamais retenu en tête
    assert cr.name_order(GREEK, latin=["Αεροδρόμιο"], local_row=True) == (GREEK, GREEK)
    # nom déjà latin → inchangé, quels que soient les candidats
    assert cr.name_order("Dublin Airport", latin=["Aerfort Bhaile Átha Cliath"]) == \
        ("Dublin Airport", None)
    # saisie humaine → jamais remplacée
    assert cr.name_order(GREEK, latin=["Santorini"], human=True) == (GREEK, None)
    # aucun nom latin → l'original seul ; cas (b) V2-66b : ligne de copie du même nom
    assert cr.name_order(GREEK) == (GREEK, None)
    assert cr.name_order(GREEK, local_row=True) == (GREEK, GREEK)


# ── 1. Aéroport de Santorin (JTR) ────────────────────────────────────────────

def test_santorini_airport_latin_first_greek_second():
    """Rejeu d'Oía : aucun nom latin dans la fiche OSM stockée → le nom OurAirports
    (retrouvé par le code IATA) passe en tête, le nom grec en second, copiable."""
    html = _transport_html([_airport(GREEK, "JTR", "GR")], _prop())
    assert _head(html) == "Santorini International Airport"
    assert _local_rows(html) == [GREEK]
    assert html.index("Santorini International Airport") < html.index(GREEK)


def test_santorini_airport_in_guest_arrive_tab_and_data():
    prop = _prop()
    shown = guide_page.prepare_display_pois([_airport(GREEK, "JTR", "GR")], prop, "fr")
    page = guide_page.render_guide(prop, [], shown, {}, "tok", lang="fr", guest_guide=True)
    arrive = re.search(r'data-tab="arrive".*?</section>', page, re.S).group(0)
    assert "<b>Santorini International Airport</b>" in arrive and GREEK in arrive
    assert f"<b>{GREEK}</b>" not in page
    # `/data` (display_name) : même tête
    assert shown[0]["display_name"] == "Santorini International Airport"


def test_ourairports_name_before_osm_latin_name():
    """Aéroport : la source du choix (OurAirports) d'abord, puis `int_name`/`name:en`."""
    html = _transport_html([_airport(GREEK, "JTR", "GR", name_latin="Thira Airport",
                                     name_local=GREEK)], _prop())
    assert _head(html) == "Santorini International Airport" and _local_rows(html) == [GREEK]


def test_osm_latin_name_when_ourairports_unknown():
    html = _transport_html([_airport(GREEK, "ZZZ", "GR", name_latin="Thira Airport",
                                     name_local=GREEK)], _prop())
    assert _head(html) == "Thira Airport" and _local_rows(html) == [GREEK]


def test_non_latin_airport_without_any_latin_name_stays_alone():
    """Aucun nom latin dans les sources → l'original seul (jamais de translittération),
    sans ligne de copie supplémentaire dans le bloc de trajet (comme au HEAD)."""
    html = _transport_html([_airport(GREEK, "ZZZ", "GR")], _prop())
    assert _head(html) == GREEK and _local_rows(html) == []


# ── Aéroports d'un pays latin : à l'octet près ───────────────────────────────

def test_latin_country_airports_byte_identical_to_head():
    """ALC (ES) et DUB (IE, avec gare) : rendu du bloc de trajet identique à celui de
    197330e (`fixtures/name_order_latin_airports_197330e.json`, produit par le code
    de 197330e sur les mêmes fiches)."""
    ref = json.loads((FIXTURES / "name_order_latin_airports_197330e.json")
                     .read_text(encoding="utf-8"))
    alc = _airport("Aeropuerto de Alicante-Elche Miguel Hernández", "ALC", "ES")
    alc.update(lat=38.28, lon=-0.56, drive_min=50)
    dub = _airport("Dublin Airport", "DUB", "IE",
                   rail={"name": "Dublin Airport", "name_en": None, "dist_m": 100,
                         "near": "terminal"})
    dub.update(lat=38.28, lon=-0.56, drive_min=50)
    for key, poi, cc in (("ALC", alc, "ES"), ("DUB", dub, "IE")):
        prop = {"name": "x", "country_code": cc, "lat": 38.0, "lon": -0.7, "city": "c"}
        shown = guide_page.prepare_display_pois([poi], prop, "fr")
        assert guide_page._render_transport(shown, 38.0, -0.7, "fr") == ref[key], key


# ── 2. Gare et métro de l'aéroport ───────────────────────────────────────────

def test_airport_rail_and_metro_latin_first():
    rail = {"name": "空港第2ビル", "name_en": "Narita Airport Terminal 2·3",
            "dist_m": 80, "near": "terminal"}
    metro = {"name": "Αεροδρόμιο", "name_en": "Airport", "dist_m": 90, "near": "terminal"}
    html = _transport_html([_airport(GREEK, "JTR", "GR", rail=rail, metro=metro)], _prop())
    text = _html.unescape(html)
    assert "Narita Airport Terminal 2·3 (空港第2ビル)" in text
    assert "Airport (Αεροδρόμιο)" in text
    # sans `name_en` : l'original seul ; nom déjà latin : inchangé
    assert guide_page._station_label({"name": "空港第2ビル", "name_en": None}) == "空港第2ビル"
    assert guide_page._station_label({"name": "Dublin Airport", "name_en": "X"}) == \
        "Dublin Airport"


# ── Lieux OSM : inchangés ────────────────────────────────────────────────────

def _osm_poi(name, *, name_latin=None, name_local=None, human=()):
    return {"id": name, "name": name, "category_code": "sight", "chapter": "C",
            "category_name": {"fr": "À voir"}, "map_color": "#0E5A73",
            "lat": 35.7, "lon": 139.8, "walk_min": 5, "dist_walk_m": 350,
            "drive_min": None, "owner_comment": None, "description_md": None,
            "opening_hours": None, "phone": None, "website": None, "cuisine": None,
            "subtype": None, "access": None, "weekday": None, "weekday_note": None,
            "locality": None, "name_local": name_local, "addr_local": None,
            "name_latin": name_latin, "source": "osm", "human_fields": list(human),
            "source_places": []}


def _card(prop, poi):
    shown = guide_page.prepare_display_pois([poi], prop, "fr")
    html = guide_page.render_guide(prop, [], shown, {}, "tok")
    m = re.search(r'<div class="poi-body"><h4>(.*?)</h4>(.*?)</div>', html, re.S)
    return _html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip(), _local_rows(html)


def test_osm_non_latin_with_latin_name_unchanged():
    jp = _prop("JP", city="Tokyo", lat=35.7, lon=139.8)
    head, rows = _card(jp, _osm_poi("相撲博物館", name_latin="Sumo Museum",
                                   name_local="相撲博物館"))
    assert head.startswith("Sumo Museum") and rows == ["相撲博物館"]


def test_osm_non_latin_without_latin_name_unchanged():
    jp = _prop("JP", city="Tokyo", lat=35.7, lon=139.8)
    head, rows = _card(jp, _osm_poi("みんなのぱんや"))
    assert head.startswith("みんなのぱんや") and rows == ["みんなのぱんや"]   # cas (b)


# ── Saisie humaine : intacte ─────────────────────────────────────────────────

def test_owner_renamed_airport_untouched():
    """Le propriétaire a saisi le nom (même en grec) : ni OurAirports ni `name_latin`
    ne le remplacent."""
    owner = "Αεροδρόμιο Θήρας"
    html = _transport_html([_airport(owner, "JTR", "GR", name_latin="Thira Airport",
                                     human=("name",))], _prop())
    assert _head(html) == owner


def test_owner_renamed_osm_poi_untouched():
    jp = _prop("JP", city="Tokyo", lat=35.7, lon=139.8)
    head, _rows = _card(jp, _osm_poi("相撲の博物館", name_latin="Sumo Museum",
                                    human=("name",)))
    assert head.startswith("相撲の博物館")


# ── Recherche : les deux noms sont dans le texte indexé ──────────────────────

def test_both_names_rendered_for_search():
    """`frontend/guide/search.js` indexe la tête (`.trip-head b`) et la ligne locale
    (`.poi-local[data-speak] [data-copy-value]`) — vérifié dans Chrome par
    `frontend-tests/guide-search.test.mjs` ; ici : les deux sont bien rendus là."""
    html = _transport_html([_airport(GREEK, "JTR", "GR")], _prop())
    assert re.search(r'<div class="trip-head"><b>Santorini International Airport</b>', html)
    assert re.search(r'class="copy-row poi-local" data-speak[^>]*>\s*<span class="cr-val" '
                     r'data-copy-value[^>]*>' + re.escape(GREEK), html)


# ── Mesure en lecture seule (`ops/non_latin_names.py`) ───────────────────────

import sys as _sys  # noqa: E402
import uuid  # noqa: E402

import psycopg  # noqa: E402
import pytest  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from enrich import db  # noqa: E402
from enrich.settings import settings  # noqa: E402

_sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))
import non_latin_names as nln  # noqa: E402


def test_measure_pure_rules():
    assert nln.classify(GREEK) == "entier"
    assert nln.classify("Café Ακρόπολη") == "majoritaire"      # 4 latines / 8 grecques
    assert nln.classify("Sumo Museum (相撲)") is None
    assert nln.first_latin([None, "Σ", "Thira"], GREEK) == "Thira"
    assert nln.first_latin(["Dublin Airport"], "Dublin Airport") is None


@pytest.fixture()
def gr_guide():
    oid, pid = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'R')",
                  (oid, f"{oid}@test.local"))
        c.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                         country_code, status, guest_guide, geom)
                     VALUES (%s, %s, 'Oía', 'Oia', 'Oía', 'GR', 'published', TRUE,
                             ST_SetSRID(ST_MakePoint(25.38, 36.46), 4326))""", (pid, oid))
        c.commit()
        token = c.execute("SELECT guide_token FROM properties WHERE id = %s",
                          (pid,)).fetchone()[0]
    yield pid, token[:8]
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()


def _ins(conn, pid, name, code, source, meta=None, tags=None, human=None):
    conn.execute(
        """INSERT INTO pois (property_id, geom, status, source, source_ref, category_code,
                             name, completion_meta, source_tags, human_fields)
           VALUES (%s, ST_SetSRID(ST_MakePoint(25.4, 36.4), 4326), 'approved', %s, %s,
                   %s, %s, %s, %s, %s)""",
        (pid, source, f"node/{uuid.uuid4().int % 10**9}", code, name,
         Jsonb(meta) if meta else None, Jsonb(tags) if tags else None, human or []))


def test_measure_counts_before_and_after(gr_guide, monkeypatch):
    pid, tok = gr_guide
    with db.connect() as conn:
        _ins(conn, pid, GREEK, "airport", "osm",
             {"_airport": {"iata": "JTR", "reason": "principal", "country": "GR",
                           "rail_station": {"name": "Σταθμός", "name_en": "Airport Station"}}})
        _ins(conn, pid, "Μουσείο Πρεϊστορικής Θήρας", "sight", "osm",
             tags={"name": "Μουσείο Πρεϊστορικής Θήρας",
                   "name:en": "Museum of Prehistoric Thera"})
        _ins(conn, pid, "Ταβέρνα Αμμούδι", "restaurant", "web")
        _ins(conn, pid, "Καφέ Σοφία", "cafe", "owner", human=["name"])
        conn.commit()

    def mine(res):
        return {r["shown"]: r for r in res["rows"] if r["token"] == tok}

    with db.connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        after = mine(nln.measure(conn))
    # V2-105 : aéroport et gare en latin → hors compte ; le musée (nom latin dans les
    # étiquettes OSM, jamais retenu dans la fiche) reste un « disponible » ; la taverne
    # web n'a aucun nom latin ; la saisie humaine est comptée à part.
    assert GREEK not in after and "Σταθμός" not in after
    assert after["Μουσείο Πρεϊστορικής Θήρας"]["latin"] == "Museum of Prehistoric Thera"
    assert after["Ταβέρνα Αμμούδι"]["latin"] is None
    assert after["Ταβέρνα Αμμούδι"]["source"] == "web"
    assert after["Καφέ Σοφία"]["human"] is True

    # Code de 197330e (bloc de trajet sans la règle) : l'aéroport de Santorin est compté,
    # avec son nom OurAirports disponible.
    monkeypatch.setattr(nln, "has_v2105", lambda _gp: False)
    with db.connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        res = nln.measure(conn)
    before = mine(res)
    assert res["rule"].startswith("197330e")
    assert before[GREEK]["latin"] == "Santorini International Airport"
    assert before[GREEK]["source"] == "aéroport"
    assert "Μουσείο" in nln.report(res)
