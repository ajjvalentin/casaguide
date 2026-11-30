"""Rubrique chicha suspendue (V2-96) — affichage et revérification.

`CASAGUIDE_SHISHA_ENABLED=0` (défaut) : une fiche `shisha` déjà retenue disparaît du
guide public, de l'API propriétaire et des compteurs, mais RESTE en base telle quelle
(aucune écriture, aucune ligne de journal) ; elle n'ouvre aucune demande de validation
et n'est plus revérifiée la nuit. Réglage à 1 : tout revient comme avant.

Contre la base réelle ; aucun réseau.
"""
from __future__ import annotations

import psycopg
import pytest

from enrich import refresh
from enrich.settings import settings
from tests.test_api import client, make_property, register  # noqa: F401
from tests.test_refresh import (FakeOSM, _poi, _ref, _row, conn, owner,  # noqa: F401
                                prop)
from tests.test_reviews import _reviews, _run  # noqa: F401

LAT, LON = 37.9262, -0.7233


def _snapshot(pid: str, poi_id: str) -> tuple[dict, int]:
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        row = c.execute("SELECT * FROM pois WHERE id = %s", (poi_id,)).fetchone()
        n = c.execute("SELECT count(*) AS n FROM content_changes WHERE property_id = %s",
                      (pid,)).fetchone()["n"]
    return row, n


def _approved_shisha(pid: str) -> str:
    with psycopg.connect(settings.db_dsn) as c:
        poi_id = str(c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source, source_ref,
                                 status, dist_walk_m, walk_min)
               VALUES (%s, 'shisha', 'Hayal Shisha Lounge',
                       ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'osm', 'node/77001',
                       'approved', 300, 4) RETURNING id""",
            (pid, LON, LAT)).fetchone()[0])
        c.execute("""INSERT INTO pois (property_id, category_code, name, geom, source,
                                       source_ref, status, dist_walk_m, walk_min)
                     VALUES (%s, 'bar', 'Bar Sol', ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                             'osm', 'node/77002', 'approved', 200, 3)""", (pid, LON, LAT))
        c.commit()
    return poi_id


def _views(client, headers, pid, token):  # noqa: F811
    page = client.get(f"/g/{token}").text
    data = client.get(f"/g/{token}/data").json()
    pois = client.get(f"/api/properties/{pid}/pois", headers=headers).json()
    stats = client.get(f"/api/properties/{pid}/stats", headers=headers).json()
    cats = client.get(f"/api/properties/{pid}/pois/categories", headers=headers)
    assert cats.status_code == 200, cats.text
    return page, data, pois, stats, {c["code"] for c in cats.json()}


def test_approved_shisha_hidden_everywhere_but_kept_in_db(client, monkeypatch):  # noqa: F811
    owner_ = register(client)
    prop_ = make_property(client, owner_["headers"])
    pid, token = prop_["id"], prop_["guide_token"]
    r = client.patch(f"/api/properties/{pid}", headers=owner_["headers"],
                     json={"status": "published"})
    assert r.status_code == 200, r.text
    poi_id = _approved_shisha(pid)
    before = _snapshot(pid, poi_id)

    monkeypatch.setattr(settings, "shisha_enabled", False)
    page, data, pois, stats, cats = _views(client, owner_["headers"], pid, token)
    assert "Hayal" not in page and "Bar Sol" in page
    assert all(p.get("category_code", p.get("category")) != "shisha" for p in data["pois"])
    assert {p["name"] for p in pois} == {"Bar Sol"}
    assert stats["pois_total"] == 1 and stats["pois_approved"] == 1
    assert "shisha" not in cats and "bar" in cats and "tobacco_shop" in cats
    # Ajout manuel dans la rubrique suspendue : refusé.
    add = client.post(f"/api/properties/{pid}/pois", headers=owner_["headers"],
                      json={"name": "Nargile", "category_code": "shisha",
                            "lat": LAT, "lon": LON})
    assert add.status_code == 422
    assert _snapshot(pid, poi_id) == before          # rien écrit, rien journalisé

    monkeypatch.setattr(settings, "shisha_enabled", True)
    page, data, pois, stats, cats = _views(client, owner_["headers"], pid, token)
    assert "shisha" in cats and "Hayal" in page and {p["name"] for p in pois} == {"Bar Sol", "Hayal Shisha Lounge"}
    assert stats["pois_total"] == 2
    assert _snapshot(pid, poi_id) == before


def test_shisha_fiche_never_rechecked_nor_reviewed(conn, prop, monkeypatch):  # noqa: F811
    """Réglage à 0 : la fiche `shisha` n'est pas revérifiée (aucune référence demandée à
    la source) et n'ouvre aucune demande, même disparue de la source. Réglage à 1 : elle
    redevient revérifiable."""
    monkeypatch.setattr(settings, "shisha_enabled", False)
    shisha = _poi(conn, prop, category_code="shisha", name="Hayal Shisha Lounge")
    osm = FakeOSM({})                                 # absente de la source
    rep = _run(conn, prop, osm)
    asked = {r for call in osm.calls for r in call}
    assert _ref(conn, shisha) not in asked and _reviews(conn, shisha) == []
    assert rep.reviews_opened == 0
    assert prop not in refresh.due_properties(conn, property_id=prop)
    assert _row(conn, shisha)["last_attempt_at"] is None

    monkeypatch.setattr(settings, "shisha_enabled", True)
    assert prop in refresh.due_properties(conn, property_id=prop)
