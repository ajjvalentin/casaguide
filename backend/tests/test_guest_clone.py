"""V2-96e — UNE FICHE PAR ACHETEUR. Quand le cache de proximité s'applique, le nouvel
acheteur reçoit SA fiche (son point, son adresse, son ancrage, son lien) dont le contenu
est recopié du guide généré d'origine, sans aucun appel IA ni réseau. Contre le vrai
PostGIS + l'application FastAPI (page et `/data`)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("CASAGUIDE_DB", "postgresql://localhost/casaguide")

import psycopg  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/

from api import guest_guides, repo  # noqa: E402
from api.main import app  # noqa: E402
from enrich.settings import settings  # noqa: E402

# Point isolé (Lagos, Portugal) : loin des fiches des autres tests.
# Valeurs NON rondes (V2-96f) : une recherche « à 5 décimales » ne doit pas pouvoir rater
# une fuite parce que le nombre se termine par des zéros.
LAT, LON = 37.102096, -8.672785
ADDR_A, ADDR_B = "Rua do Primeiro Cliente 11", "Avenida da Segunda 222"
# ≈ 45 m au nord-est du premier acheteur.
LAT_B, LON_B = 37.102397, -8.672481


class _Forbidden(AssertionError):
    pass


def _boom(*_a, **_k):
    raise _Forbidden("appel IA / réseau interdit lors d'une copie")


@pytest.fixture()
def conn(monkeypatch):
    """Connexion + nettoyage. Le client IA, le pipeline, la traduction et le géocodage
    sont remplacés par des fonctions qui ÉCHOUENT si on les appelle."""
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", _boom)
    monkeypatch.setattr(guest_guides.pipeline, "run_with_retries", _boom)
    monkeypatch.setattr(guest_guides.translate, "run", _boom)
    monkeypatch.setattr(guest_guides.geocode, "geocode", _boom)
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        c.execute("DELETE FROM properties WHERE guest_guide AND country_code = 'PT' "
                  "AND ST_DWithin(geom::geography, ST_SetSRID(ST_MakePoint(%s, %s), "
                  "4326)::geography, 5000)", (LON, LAT))
        c.commit()
        yield c
        c.rollback()
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM properties WHERE guest_guide AND country_code = 'PT' "
            "AND ST_DWithin(geom::geography, ST_SetSRID(ST_MakePoint(%s, %s), "
            "4326)::geography, 5000)", (LON, LAT))]
        for pid in ids:
            c.execute("DELETE FROM guest_guide_generations WHERE property_id = %s", (pid,))
            c.execute("DELETE FROM content_changes WHERE property_id = %s", (pid,))
            c.execute("DELETE FROM properties WHERE id = %s", (pid,))
        c.execute("DELETE FROM area_facts WHERE country_code = 'PT' "
                  "AND admin_area IN ('Lagos', 'Lagos (Algarve)')")
        c.commit()


def _generated_guide(c, *, age_days: int = 0) -> dict:
    """Un guide « réellement généré » au point du premier acheteur : lieux (dont un
    aéroport avec sa méta), traductions, une section traduite, langues publiées, un
    fait de commune."""
    prop = repo.create_guest_property(
        c, name="Guide — Lagos", city="Lagos", country_code="PT", lat=LAT, lon=LON,
        address_line1=ADDR_A, postal_code="8600-500", anchor_kind="address")
    pid = str(prop["id"])
    c.execute("UPDATE properties SET status='published', guest_stage='complete', "
              "published_langs='{en,es}', "
              "created_at = now() - make_interval(days => %s) WHERE id=%s",
              (age_days, pid))
    meta = {"_airport": {"reason": "principal", "iata": "FAO", "country": "PT",
                         "rail_station": None}}
    for i, (cat, name, plat, plon, extra) in enumerate([
            ("pharmacy", "Farmácia Central", 37.1031, -8.6741, {}),
            ("restaurant", "O Camilo", 37.0890, -8.6680, {"cuisine": "seafood"}),
            ("airport", "Aeroporto de Faro", 37.0144, -7.9659,
             {"completion_meta": json.dumps(meta)})]):
        row = c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source,
                                 source_ref, status, status_by, walk_min, drive_min,
                                 dist_drive_m, description_md, cuisine, completion_meta)
               VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'osm',
                       %s, 'approved', 'judge', %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (pid, cat, name, plon, plat, f"node/{9000 + i}", 5 + i, 3 + 20 * i,
             1000 * (i + 1), f"Description {name}", extra.get("cuisine"),
             extra.get("completion_meta"))).fetchone()
        c.execute("INSERT INTO poi_translations (poi_id, lang, description_md) "
                  "VALUES (%s, 'en', %s)", (row["id"], f"EN {name}"))
    # V2-96f : deux plateformes de baby-sitting EN LIGNE, au point du logement (comme la
    # génération les pose) : l'une marquée sans emplacement (génération ≥ V2-96f), l'autre
    # restée « située » (fiche d'avant la migration 050) — les deux doivent disparaître
    # de la carte de la copie.
    for name, located, ref in (("Babysits España", False, "claude:babysitter:babysits"),
                               ("Sitly España", True, "claude:babysitter:sitly")):
        row = c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source,
                                 source_ref, status, status_by, phone, website,
                                 has_location, walk_min, dist_walk_m)
               VALUES (%s, 'babysitter', %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                       'claude', %s, 'approved', 'judge', '+34 600 000 000',
                       %s, %s, 0, 0) RETURNING id""",
            (pid, name, LON, LAT, ref, f"https://{ref.split(':')[-1]}.example",
             located)).fetchone()
        c.execute("INSERT INTO poi_translations (poi_id, lang, description_md) "
                  "VALUES (%s, 'en', 'Online platform')", (row["id"],))
    sec = c.execute(
        """INSERT INTO property_sections (property_id, template_code, content, body_md)
           VALUES (%s, 'A_arrival', '{}', 'Texte source de la section')
           RETURNING id""", (pid,)).fetchone()
    c.execute("INSERT INTO section_translations (section_id, lang, body_md) "
              "VALUES (%s, 'en', 'Section text')", (sec["id"],))
    # V2-97 : la génération d'origine a retenu ce fait (identifiant sur la fiche).
    fid = c.execute("""INSERT INTO area_facts (country_code, admin_area, fact_type, content,
                                               source, commune_norm)
                       VALUES ('PT', 'Lagos', 'waste_rules', '{"items": ["Ecoponto"]}',
                               'test', 'lagos') RETURNING id""").fetchone()["id"]
    c.execute("UPDATE properties SET area_fact_ids = %s, official_commune = 'Lagos', "
              "official_commune_norm = 'lagos', place_label = 'Lagos' WHERE id = %s",
              (json.dumps({"waste_rules": str(fid)}), prop["id"]))
    c.commit()
    return prop


def _buy(*, lat=LAT_B, lon=LON_B, address=ADDR_B, anchor="address", city="Lagos"):
    return guest_guides.generate_guest_guide(
        city=city, country_code="PT", lat=lat, lon=lon, address=address,
        postal_code="8600-777", anchor_kind=anchor, email="b@example.invalid",
        enforce_limits=False)


def _origin_forms() -> list[str]:
    """Toutes les écritures du point d'origine à 5 décimales (tronquées ET arrondies),
    nues ou dans un lien (« , » encodée %2C)."""
    out = set()
    for v in (LAT, LON):
        trunc = f"{v:.6f}"[:-1]                    # 37.10209 (tronqué)
        out |= {trunc, f"{v:.5f}"}                 # 37.10210 (arrondi)
    return sorted(out)


def _assert_no_origin_coords(body: str, where: str) -> None:
    for form in _origin_forms():
        assert form not in body, f"{where} : coordonnée d'origine {form} présente"


def _count(c, table, pid):
    return c.execute(f"SELECT count(*) AS n FROM {table} WHERE property_id=%s",
                     (pid,)).fetchone()["n"]


# ── Deux achats à moins de 100 m : deux fiches, deux liens ──────────────────────

def test_second_buyer_gets_own_guide_with_own_address_and_point(conn):
    c = conn
    a = _generated_guide(c)
    before = c.execute("SELECT updated_at, address_line1, ST_Y(geom) AS lat "
                       "FROM properties WHERE id=%s", (a["id"],)).fetchone()

    res = _buy()        # aucun appel IA : _boom lèverait

    b = res["property"]
    assert res["cached"] is True and res["cloned_from"] == str(a["id"])
    assert str(b["id"]) != str(a["id"])
    assert b["guide_token"] != a["guide_token"]
    assert b["address_line1"] == ADDR_B and b["anchor_kind"] == "address"
    assert (round(b["lat"], 6), round(b["lon"], 6)) == (LAT_B, LON_B)
    assert str(b["cloned_from"]) == str(a["id"]) and b["status"] == "published"
    assert res["clone"]["ai_calls"] == 0 and res["clone"]["cost_cts"] == 0

    # Contenu recopié : lieux, traductions, section, langues.
    bid = str(b["id"])
    assert _count(c, "pois", bid) == 5
    assert c.execute("SELECT count(*) AS n FROM poi_translations t JOIN pois p "
                     "ON p.id=t.poi_id WHERE p.property_id=%s", (bid,)).fetchone()["n"] == 5
    assert c.execute("SELECT count(*) AS n FROM section_translations t JOIN "
                     "property_sections s ON s.id=t.section_id WHERE s.property_id=%s",
                     (bid,)).fetchone()["n"] == 1
    assert sorted(b["published_langs"]) == ["en", "es"]
    # Temps de trajet recopiés tels quels, méta d'aéroport comprise.
    ap = c.execute("SELECT drive_min, completion_meta FROM pois WHERE property_id=%s "
                   "AND category_code='airport'", (bid,)).fetchone()
    assert ap["drive_min"] == 43 and ap["completion_meta"]["_airport"]["iata"] == "FAO"

    # Écritures journalisées comme une génération (auteur system, job 'clone').
    actors = {r["actor"] for r in c.execute(
        "SELECT actor FROM content_changes WHERE property_id=%s", (bid,))}
    assert actors == {"system"}
    job = c.execute("SELECT trigger, status, steps FROM enrichment_jobs "
                    "WHERE property_id=%s", (bid,)).fetchone()
    assert job["trigger"] == "clone" and job["status"] == "done"
    assert job["steps"]["clone"]["pois"] == 5
    assert job["steps"]["clone"]["unlocated"] == 2
    # Comptabilité : une génération tracée pour la copie, aucun coût.
    assert c.execute("SELECT count(*) AS n FROM guest_guide_generations "
                     "WHERE property_id=%s", (bid,)).fetchone()["n"] == 1
    assert _count(c, "api_costs", bid) == 0

    # Le guide d'origine n'est pas modifié.
    after = c.execute("SELECT updated_at, address_line1, ST_Y(geom) AS lat "
                      "FROM properties WHERE id=%s", (a["id"],)).fetchone()
    assert after == before and _count(c, "pois", str(a["id"])) == 5

    # Ni la page ni /data du second ne contiennent l'adresse ou le point du premier.
    tc = TestClient(app)
    for path in (f"/g/{b['guide_token']}", f"/g/{b['guide_token']}/data",
                 f"/g/{b['guide_token']}?lang=en"):
        body = tc.get(path).text
        assert ADDR_B in body or path.endswith("/data"), path
        assert ADDR_A not in body, path
        _assert_no_origin_coords(body, path)
    data = tc.get(f"/g/{b['guide_token']}/data").json()
    blob = json.dumps(data)
    assert ADDR_A not in blob and "Primeiro" not in blob
    page = tc.get(f"/g/{b['guide_token']}").text
    assert f"{LAT_B:.6f}, {LON_B:.6f}" in page            # GPS du second acheteur
    assert f"destination={LAT_B:.6f}" in page or f"{LAT_B}" in page
    # Le premier garde les siens.
    page_a = tc.get(f"/g/{a['guide_token']}").text
    assert ADDR_A in page_a and ADDR_B not in page_a


def test_cache_never_picks_a_copy(conn):
    c = conn
    a = _generated_guide(c)
    b = _buy()["property"]
    hit = repo.find_recent_guest_guide_near(c, LAT_B, LON_B, 100, 30)
    assert str(hit["id"]) == str(a["id"])            # jamais la copie, même plus proche
    c3 = _buy(lat=LAT_B + 0.0001, address="Rua Terceira 3")
    assert c3["cloned_from"] == str(a["id"]) and str(c3["property"]["id"]) != str(b["id"])


def test_third_buyer_near_a_copy_whose_origin_is_old_triggers_generation(conn,
                                                                          monkeypatch):
    c = conn
    a = _generated_guide(c, age_days=10)
    _buy()                                         # copie, récente
    c.execute("UPDATE properties SET created_at = now() - interval '40 days' "
              "WHERE id=%s", (a["id"],))
    c.commit()

    called = {}

    class _Generated(Exception):
        pass

    def _pipeline(property_id, **kw):
        called["pid"] = property_id
        raise _Generated

    monkeypatch.setattr(guest_guides.pipeline, "run_with_retries", _pipeline)
    with pytest.raises(_Generated):
        _buy(lat=LAT_B + 0.0001, lon=LON_B, address="Rua Terceira 3")
    row = c.execute("SELECT cloned_from FROM properties WHERE id=%s",
                    (called["pid"],)).fetchone()
    assert row["cloned_from"] is None               # nouvelle génération, pas une copie


def test_neighborhood_second_buyer_sees_sector_not_address(conn):
    c = conn
    _generated_guide(c)
    b = _buy(anchor="neighborhood")["property"]
    assert b["anchor_kind"] == "neighborhood"
    page = TestClient(app).get(f"/g/{b['guide_token']}").text
    assert "Me guider vers le secteur" in page
    assert "Coordonnées GPS du secteur" in page
    assert ADDR_B not in page and ADDR_A not in page


def test_commune_facts_follow_a_differently_spelled_city(conn):
    """V2-97 : la copie reprend les IDENTIFIANTS des faits de son origine — plus aucune
    recopie sous la ville saisie par l'acheteur (contournement V2-96e retiré)."""
    c = conn
    _generated_guide(c)
    n_before = c.execute("SELECT count(*) AS n FROM area_facts "
                         "WHERE country_code='PT'").fetchone()["n"]
    b = _buy(city="Lagos (Algarve)")["property"]
    assert b["city"] == "Lagos (Algarve)"                 # saisie intouchée
    row = c.execute("SELECT * FROM properties WHERE id=%s", (b["id"],)).fetchone()
    facts = repo.guide_area_facts(c, row)
    assert facts.get("waste_rules") == {"items": ["Ecoponto"]}
    assert row["place_label"] == "Lagos" and row["official_commune_norm"] == "lagos"
    n_after = c.execute("SELECT count(*) AS n FROM area_facts "
                        "WHERE country_code='PT'").fetchone()["n"]
    assert n_after == n_before                            # aucun fait dupliqué


def test_legacy_origin_facts_are_pinned_on_the_copy(conn):
    """Origine d'AVANT V2-97 (sans identifiants, faits lus par son nom) : la copie relève
    une fois les faits que l'origine affiche, et les garde même sous une autre graphie."""
    c = conn
    prop = _generated_guide(c)
    c.execute("UPDATE properties SET area_fact_ids = NULL, official_commune = NULL, "
              "official_commune_norm = NULL, place_label = NULL WHERE id = %s",
              (prop["id"],))
    c.execute("UPDATE area_facts SET legacy_key = TRUE, commune_norm = NULL "
              "WHERE country_code = 'PT'")
    c.commit()
    b = _buy(city="LAGOS")["property"]
    row = c.execute("SELECT * FROM properties WHERE id=%s", (b["id"],)).fetchone()
    assert set(row["area_fact_ids"]) == {"waste_rules"}
    assert repo.guide_area_facts(c, row)["waste_rules"] == {"items": ["Ecoponto"]}


def test_clone_is_fast(conn):
    """Durée d'une copie (mesure, pas une promesse) : quelques dizaines de ms ici."""
    c = conn
    _generated_guide(c)
    res = _buy()
    assert res["clone"]["duration_ms"] < 2000
    print(f"\ndurée de la copie : {res['clone']['duration_ms']} ms")



# ── V2-96f : fiches SANS emplacement ─────────────────────────────────────────────

def test_copy_with_unlocated_pois_never_carries_origin_coordinates(conn):
    c = conn
    _generated_guide(c)
    res = _buy()
    b = res["property"]
    bid = str(b["id"])
    # En base : aucune fiche de la copie n'est posée sur le point d'origine.
    rows = c.execute(
        """SELECT name, has_location, ST_Y(geom) AS lat, ST_X(geom) AS lon,
                  walk_min, dist_walk_m FROM pois WHERE property_id=%s""",
        (bid,)).fetchall()
    for r in rows:
        assert (round(r["lat"], 5), round(r["lon"], 5)) != (round(LAT, 5), round(LON, 5)), r
    sitters = {r["name"]: r for r in rows if r["name"].endswith("España")}
    assert set(sitters) == {"Babysits España", "Sitly España"}
    for r in sitters.values():
        assert r["has_location"] is False
        assert (round(r["lat"], 6), round(r["lon"], 6)) == (LAT_B, LON_B)
        assert r["walk_min"] is None and r["dist_walk_m"] is None
    # Le journal de la copie ne garde pas non plus le point d'origine.
    journal = json.dumps([r["new_value"] for r in c.execute(
        "SELECT new_value FROM content_changes WHERE property_id=%s", (bid,))])
    _assert_no_origin_coords(journal, "journal de la copie")
    # Ni la page, ni /data, ni la page anglaise — liens compris.
    tc = TestClient(app)
    for path in (f"/g/{b['guide_token']}", f"/g/{b['guide_token']}/data",
                 f"/g/{b['guide_token']}?lang=en"):
        r = tc.get(path)
        assert r.status_code == 200, path
        _assert_no_origin_coords(r.text, path)
    # Le guide d'origine n'est pas touché (ses fiches gardent leur état).
    orig = {r["name"]: r["has_location"] for r in c.execute(
        "SELECT p.name, p.has_location FROM pois p JOIN properties pr "
        "ON pr.id=p.property_id WHERE pr.cloned_from IS NULL AND pr.country_code='PT' "
        "AND p.category_code='babysitter'")}
    assert orig == {"Babysits España": False, "Sitly España": True}
