"""V2-96f — une fiche SANS emplacement physique (plateforme de baby-sitting en ligne,
service téléphonique) n'a ni pastille sur la carte, ni lien d'itinéraire, ni distance —
dans le guide voyageur comme dans le guide de logement. Elle garde nom, site, téléphone.
Rendu pur + bout en bout contre le vrai PostGIS (la lecture `repo.guide_pois` décide par
le MARQUEUR `has_location`, jamais par une égalité de coordonnées)."""
from __future__ import annotations

import html as _html
import json
import os
import re
import sys
import uuid
from pathlib import Path

os.environ.setdefault("CASAGUIDE_DB", "postgresql://localhost/casaguide")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/

from api import guide_page, repo  # noqa: E402
from api.main import app  # noqa: E402
from enrich import db  # noqa: E402

HOME = (46.208813, 7.299467)          # Ardon (valeurs non rondes)
AREA = {"emergency_numbers": {"items": [{"label": "Urgences (UE)", "number": "112"}]}}


def _prop(**over):
    base = {"name": "Chalet", "address_line1": "Rue du Test 1", "address_line2": None,
            "postal_code": "1957", "city": "Ardon", "region": None, "country_code": "CH",
            "lat": HOME[0], "lon": HOME[1], "default_lang": "fr", "published_langs": [],
            "tourism_license": None, "contact": {}, "geocode_accuracy": "manual",
            "anchor_kind": "address"}
    base.update(over)
    return base


def _poi(name, cat, chapter, **over):
    base = {"id": name, "name": name, "category_code": cat, "chapter": chapter,
            "category_name": {"fr": cat}, "map_color": "#6A1B9A", "lat": None, "lon": None,
            "walk_min": None, "dist_walk_m": None, "drive_min": None, "dist_drive_m": None,
            "owner_comment": None, "description_md": None, "opening_hours": None,
            "phone": None, "website": None, "cuisine": None}
    base.update(over)
    return base


SITTER = _poi("Babysits España", "babysitter", "E", no_location=True,
              phone="+34 600 111 222", website="https://babysits.example")
RESTO = _poi("La Marejada", "restaurant", "F", lat=46.2101, lon=7.3012, walk_min=6,
             dist_walk_m=400)


def _card(page: str, name: str) -> str:
    m = re.search(r'<div class="poi-card"[^>]*>(?:(?!<div class="poi-card").)*?'
                  + re.escape(name) + r'.*?</div></div>', page, re.S)
    assert m, f"fiche {name} absente"
    return m.group(0)


def _map_names(page: str) -> set[str]:
    data = json.loads(re.search(r'<script id="guide-data" type="application/json">(.*?)'
                                r'</script>', page, re.S).group(1))
    return {p["name"] for p in data["pois"] + data["emergency"]}


@pytest.mark.parametrize("guest", [True, False])
def test_unlocated_poi_has_no_pin_no_route_no_distance_but_keeps_contacts(guest):
    page = guide_page.render_guide(_prop(), [], [SITTER, RESTO], AREA, "tok",
                                   lang="fr", guest_guide=guest)
    card = _html.unescape(_card(page, "Babysits España"))
    assert '<div class="dist"></div>' in card               # ni distance, ni « – »
    assert "route-link" not in card and "maps/dir" not in card and "waze" not in card
    assert "Babysits España" in card
    assert "https://babysits.example" in card and "tel:+34600111222" in card
    assert "Babysits España" not in _map_names(page)       # aucune pastille
    # Rien d'autre ne change : un vrai lieu garde distance, itinéraire et pastille.
    resto = _html.unescape(_card(page, "La Marejada"))
    assert "<b>6</b>" in resto and "route-link" in resto
    assert "La Marejada" in _map_names(page)


# ── Bout en bout : guide de LOGEMENT en base (marqueur lu par `repo.guide_pois`) ──

@pytest.fixture()
def owner_guide():
    with db.connect() as c:
        owner = c.execute(
            "INSERT INTO owners (email, full_name) VALUES (%s, 'V2-96f') RETURNING id",
            (f"v296f-{uuid.uuid4().hex[:8]}@example.invalid",)).fetchone()["id"]
        prop = c.execute(
            """INSERT INTO properties (owner_id, name, address_line1, city, country_code,
                                       geom, status)
               VALUES (%s, 'Chalet V2-96f', 'Rue du Test 1', 'Ardon', 'CH',
                       ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'published')
               RETURNING id, guide_token""", (owner, HOME[1], HOME[0])).fetchone()
        pid = str(prop["id"])
        c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source, source_ref,
                                 status, phone, website, has_location, walk_min, dist_walk_m)
               VALUES (%s, 'babysitter', 'Sitly Suisse',
                       ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'claude',
                       'claude:babysitter:sitly', 'approved', '+41 79 000 00 00',
                       'https://sitly.example', FALSE, 0, 0)""", (pid, HOME[1], HOME[0]))
        c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source, source_ref,
                                 status, walk_min, dist_walk_m)
               VALUES (%s, 'restaurant', 'Café du Village',
                       ST_SetSRID(ST_MakePoint(7.3012, 46.2101), 4326), 'osm', 'node/1',
                       'approved', 6, 400)""", (pid,))
        c.commit()
    yield pid, prop["guide_token"]
    with db.connect() as c:
        c.execute("DELETE FROM content_changes WHERE property_id=%s", (pid,))
        c.execute("DELETE FROM owners WHERE id=%s", (owner,))
        c.commit()


def test_owner_guide_unlocated_poi_end_to_end(owner_guide):
    pid, token = owner_guide
    with db.connect() as c:
        rows = {r["name"]: r for r in repo.guide_pois(c, pid)}
    sitter = rows["Sitly Suisse"]
    assert sitter["no_location"] is True
    assert sitter["lat"] is None and sitter["lon"] is None and sitter["walk_min"] is None
    assert rows["Café du Village"]["lat"] is not None and rows["Café du Village"]["walk_min"] == 6

    tc = TestClient(app)
    page = tc.get(f"/g/{token}").text
    card = _html.unescape(_card(page, "Sitly Suisse"))
    assert "route-link" not in card and '<div class="dist"></div>' in card
    assert "https://sitly.example" in card and "tel:+41790000000" in card
    assert "Sitly Suisse" not in _map_names(page)
    data = tc.get(f"/g/{token}/data").json()
    d = next(p for p in data["pois"] if p["name"] == "Sitly Suisse")
    assert d["lat"] is None and d["lon"] is None and d["walk_min"] is None


def test_recompute_reanchors_unlocated_on_its_own_property(owner_guide):
    """Un recalcul des distances (logement déplacé) ré-ancre les fiches sans emplacement
    sur le point de LEUR logement, sans distance, et ne les envoie pas au calcul."""
    pid, _token = owner_guide
    with db.connect() as c:
        c.execute("UPDATE properties SET geom = ST_SetSRID(ST_MakePoint(7.31, 46.21), 4326) "
                  "WHERE id=%s", (pid,))
        positions = repo.list_poi_positions(c, pid)
        assert {str(p["id"]) for p in positions} == {
            str(r["id"]) for r in c.execute(
                "SELECT id FROM pois WHERE property_id=%s AND has_location", (pid,))}
        r = c.execute("SELECT ST_X(geom) AS lon, ST_Y(geom) AS lat, walk_min FROM pois "
                      "WHERE property_id=%s AND NOT has_location", (pid,)).fetchone()
        assert (round(r["lon"], 6), round(r["lat"], 6)) == (7.31, 46.21)
        assert r["walk_min"] is None
        c.rollback()


def test_generation_marks_babysitter_unlocated():
    with db.connect() as c:
        owner = c.execute(
            "INSERT INTO owners (email, full_name) VALUES (%s, 'x') RETURNING id",
            (f"v296f-g-{uuid.uuid4().hex[:8]}@example.invalid",)).fetchone()["id"]
        pid = c.execute(
            "INSERT INTO properties (owner_id, name, address_line1, city, country_code) "
            "VALUES (%s, 'G', 'Rue 1', 'Ardon', 'CH') RETURNING id", (owner,)).fetchone()["id"]
        assert db.insert_service_poi(c, str(pid), "babysitter", "Yoopies", HOME[0], HOME[1],
                                     phone=None, website="https://yoopies.example",
                                     source_ref="claude:babysitter:yoopies") == 1
        row = c.execute("SELECT has_location FROM pois WHERE property_id=%s",
                        (pid,)).fetchone()
        assert row["has_location"] is False
        c.rollback()


def test_commune_center_never_falls_back_on_the_home_point(monkeypatch):
    from enrich import geocode, pipeline

    def _fail(**_k):
        raise geocode.GeocodeError("commune introuvable")
    monkeypatch.setattr(pipeline.geocode, "geocode", _fail)
    assert pipeline._commune_center({"city": "X", "country_code": "CH", "lat": HOME[0],
                                     "lon": HOME[1]}, None) == (None, None)
