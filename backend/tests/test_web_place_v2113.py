"""V2-113 — un commerce introuvable ne se pose pas à 30 km ; les estancos sont bornés.

Constat de production (9/12, guide voyageur de La Zenia, lecture seule) : sept fiches
`tobacco` de la collecte des commerces de village, toutes au MÊME point 38.02756,-0.91310,
`dist_drive_m` 29 998 ; trois adresses relevées, de la vieille ville d'Orihuela (03300) et
une « Calle San Antonio La Zenia, 12 ».

FIXTURES — ce qui est RELEVÉ et ce qui est RECONSTITUÉ :
  · RELEVÉ (production, 9/12) : le point commun 38.02756,-0.91310 ; les trois adresses
    citées ci-dessous (`ADDR_RELEVEES`).
  · RELEVÉ (Nominatim, 9/12, réponses BRUTES) : `fixtures/v2113_nominatim_la_zenia.json`
    — produit en rejouant le code de placement de ce commit contre le service public
    (`q=Orihuela` rend EXACTEMENT 38.0275575,-0.9130957, le centroïde de la limite
    administrative) ; le point de La Zenia (`q=La Zenia`, 37.9281222,-0.7290681) sert de
    logement (le point exact du guide n'a pas été relevé).
  · RECONSTITUÉ : les quatre autres adresses (non relevées en entier en production), les
    réponses du modèle (aucune réponse réelle de collecte d'estancos ou de commerces n'est
    dans le dépôt), les positions des tests de plafond. Elles prouvent le TRAITEMENT, pas
    le comportement du modèle — la preuve réelle sera la régénération en production.
"""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # backend/

from enrich import claude_enrich as ce, db as edb, geocode, overpass, pipeline  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests import sector_mem  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "v2113_nominatim_la_zenia.json"

# RELEVÉ (production 9/12).
CENTROID = (38.0275575, -0.9130957)          # = _commune_center (Nominatim q=Orihuela)
LA_ZENIA = (37.9281222, -0.7290681)          # Nominatim q=La Zenia (logement du test)
ADDR_RELEVEES = ["Calle San Antonio La Zenia, 12, Orihuela, Alicante",
                 "Calle San Pascual, 3, 03300 Orihuela, Alicante",
                 "Calle San Juan, 41 Bajo, 03300 Orihuela, Alicante"]
# RECONSTITUÉ (les quatre adresses non relevées en entier).
ADDR_RECONSTITUEES = ["Calle Mayor, 20, 03300 Orihuela, Alicante",
                      "Calle López Pozas, 8, 03300 Orihuela, Alicante",
                      "Avenida Duque de Tamames, 15, 03300 Orihuela, Alicante",
                      "Calle Alfonso XIII, 4, 03300 Orihuela, Alicante"]

# Fiche telle que la génération la connaît après l'étape `place` (V2-97) : libellé du point
# et commune officielle (le libellé « La Zenia, Orihuela » est celui de la production).
ZENIA_PROP = {"city": "Orihuela", "country_code": "ES",
              "place_label": "La Zenia, Orihuela", "official_commune": "Orihuela",
              "official_commune_norm": "orihuela"}


def _replay_nominatim(monkeypatch) -> list[dict]:
    """Rejoue les réponses BRUTES enregistrées ; une requête non enregistrée → aucun
    résultat (adresses reconstituées : « introuvables »). Rend la liste des requêtes."""
    recorded = json.loads(FIXTURE.read_text(encoding="utf-8"))["requests"]
    seen: list[dict] = []

    def fake_get(url, params, client):
        p = {k: v for k, v in params.items() if k not in ("format", "limit", "addressdetails")}
        seen.append(p)
        for r in recorded:
            if r["params"] == p:
                return r["response"]
        return []
    monkeypatch.setattr(geocode, "_nominatim_get", fake_get)
    return seen


@pytest.fixture
def pid():
    p, o = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        conn.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'T')",
                     (o, f"{o}@test.local"))
        conn.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                                                country_code, geom)
                        VALUES (%s, %s, 'V2-113', 'Calle 1', 'Orihuela', 'ES',
                                ST_SetSRID(ST_MakePoint(%s, %s), 4326))""",
                     (p, o, LA_ZENIA[1], LA_ZENIA[0]))
        conn.commit()
    yield p
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM owners WHERE id = %s", (o,))
        conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        conn.commit()


@pytest.fixture(autouse=True)
def _no_routing(monkeypatch):
    monkeypatch.setattr(pipeline.distance, "compute_distances", lambda *a, **k: None)
    monkeypatch.setattr(settings, "politeness_delay_s", 0)


def _pois(conn, pid):
    return conn.execute("SELECT name, category_code, subtype, ST_Y(geom) AS lat, "
                        "ST_X(geom) AS lon, completion_meta FROM pois "
                        "WHERE property_id = %s ORDER BY name", (pid,)).fetchall()


def _run_village(conn, pid, prop, commerces, origin, void=("tobacco",)):
    """Passe des commerces de village sur une mémoire FRAÎCHE (aucun appel au modèle)."""
    sector_mem.seed(conn, prop["country_code"], ce.LOCAL_COMMERCE_FACT_TYPE,
                    {"v": ce.LOCAL_COMMERCE_SCHEMA_V, "commerces": commerces},
                    origin[0], origin[1], admin_area=prop["city"])
    jid = edb.job_start(conn, pid, "manual")
    conn.commit()
    summary = {"cost_cts": 0.0, "local_commerces_created": 0}
    pipeline._discover_and_materialize_local_commerces(
        conn, {**prop, "id": pid}, None, jid, summary, None, list(void), origin)
    conn.commit()
    steps, _c = edb.job_steps_and_costs(conn, jid)
    return steps["local_commerces"]


def _tobacco(addr, i):
    return {"name": f"Estanco {i}", "category": "tobacco", "place_address": addr,
            "phone": None, "source_url": f"https://ex.test/{i}", "verified_on": "2026-10-17"}


# ── 1. La Zenia ──────────────────────────────────────────────────────────────

def test_la_zenia_seven_unresolved_addresses_never_land_on_the_commune_centroid(
        monkeypatch, pid):
    """Sept adresses NON RÉSOLUES, logement à ~20 km à vol d'oiseau (30 km de route) du
    centroïde d'Orihuela → zéro fiche ; journal « écartées sans position »."""
    monkeypatch.setattr(geocode, "_nominatim_get", lambda url, params, client: [])
    monkeypatch.setattr(pipeline, "_commune_center", lambda *a, **k: CENTROID)
    commerces = [_tobacco(a, i) for i, a in enumerate(ADDR_RELEVEES + ADDR_RECONSTITUEES)]
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        step = _run_village(conn, pid, ZENIA_PROP, commerces, LA_ZENIA)
        assert _pois(conn, pid) == []
    assert step["created"] == 0 and step["skipped_position"] == 7
    assert step["skipped_stacked"] == 0 and step["skipped_far"] == 0


def test_la_zenia_replay_of_recorded_nominatim(monkeypatch, pid):
    """Rejeu des réponses Nominatim RELEVÉES : les deux bureaux d'Orihuela-ville se placent
    précisément… à ~26 km du logement → « trop loin » ; « Calle San Antonio La Zenia, 12 »,
    introuvable dans la commune, se place en interrogeant la LOCALITÉ du point (une seule
    requête de plus) ; les quatre adresses reconstituées restent sans position. Rien au
    centroïde."""
    seen = _replay_nominatim(monkeypatch)
    commerces = [_tobacco(a, i) for i, a in enumerate(ADDR_RELEVEES + ADDR_RECONSTITUEES)]
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        step = _run_village(conn, pid, ZENIA_PROP, commerces, LA_ZENIA)
        rows = _pois(conn, pid)
    assert step["created"] == 1 and step["skipped_far"] == 2
    assert step["skipped_position"] == 4 and step["skipped_stacked"] == 0
    (r,) = rows
    assert r["name"] == "Estanco 0"
    assert overpass.haversine_m(r["lat"], r["lon"], *LA_ZENIA) < 1000
    assert overpass.haversine_m(r["lat"], r["lon"], *CENTROID) > 15000
    assert r["completion_meta"]["_local"]["approx"] is False
    # Une requête de plus, et une seule, pour l'adresse qui se dit à La Zenia.
    loc = [p for p in seen if p.get("city") == "La Zenia"]
    assert loc == [{"street": "Calle San Antonio", "city": "La Zenia", "countrycodes": "es"}]
    # Le centre de la commune, géocodé, est bien le point commun relevé en production.
    assert pipeline._commune_center(ZENIA_PROP, None) == CENTROID


def test_locality_street_is_pure_and_never_searches_a_town_street_in_the_locality():
    assert pipeline._locality_street(ADDR_RELEVEES[0], "La Zenia", "Orihuela") == \
        "Calle San Antonio"
    # Une adresse d'Orihuela-ville ne nomme pas La Zenia : jamais cherchée là-bas (une rue
    # homonyme y poserait le lieu à tort).
    assert pipeline._locality_street(ADDR_RELEVEES[1], "La Zenia", "Orihuela") is None
    assert pipeline._point_locality(ZENIA_PROP) == "La Zenia"
    assert pipeline._point_locality({"city": "Bégadan", "country_code": "FR"}) is None


# ── 2. Village ───────────────────────────────────────────────────────────────

BEGADAN_CENTRE = (45.3560, -0.8950)
BEGADAN_HOME = (45.3632, -0.8950)            # ~800 m au nord du centre


def test_village_centre_fallback_kept_once_then_stacking_refused(monkeypatch, pid):
    """Centre à 800 m du logement : la première adresse non résolue est posée au centre,
    marquée approximative ; une SECONDE de la même catégorie s'y empilerait → écartée."""
    monkeypatch.setattr(geocode, "_nominatim_get", lambda url, params, client: [])
    monkeypatch.setattr(pipeline, "_commune_center", lambda *a, **k: BEGADAN_CENTRE)
    prop = {"city": "Bégadan", "country_code": "FR"}
    commerces = [_tobacco("1 route Inconnue, 33340 Bégadan", 1),
                 _tobacco("2 chemin Introuvable, 33340 Bégadan", 2)]
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute("DELETE FROM area_facts WHERE country_code = 'FR'")
        step = _run_village(conn, pid, prop, commerces, BEGADAN_HOME)
        rows = _pois(conn, pid)
        conn.execute("DELETE FROM area_facts WHERE country_code = 'FR'")
        conn.commit()
    assert step["created"] == 1 and step["skipped_stacked"] == 1
    (r,) = rows
    assert (round(r["lat"], 4), round(r["lon"], 4)) == BEGADAN_CENTRE
    assert r["completion_meta"]["_local"]["approx"] is True


def test_existing_fiche_in_base_within_50_m_blocks_the_new_one(monkeypatch, pid):
    """Une fiche de la même catégorie DÉJÀ en base à ~20 m → la nouvelle n'est pas créée
    (le garde ne regarde plus seulement le passage en cours)."""
    near = (LA_ZENIA[0] + 0.0002, LA_ZENIA[1])           # ~22 m
    monkeypatch.setattr(geocode, "geocode_place", lambda *a, **k: {
        "lat": near[0], "lon": near[1], "accuracy": "rooftop", "locality": "Orihuela"})
    monkeypatch.setattr(pipeline, "_commune_center", lambda *a, **k: CENTROID)
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute("""INSERT INTO pois (property_id, category_code, name, geom, source,
                                          status, source_ref)
                        VALUES (%s, 'tobacco', 'Tabacos OSM',
                                ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'osm', 'approved',
                                'osm:node/1')""", (pid, LA_ZENIA[1], LA_ZENIA[0]))
        step = _run_village(conn, pid, ZENIA_PROP,
                            [_tobacco("Calle Brisa 3, 03189 Orihuela", 9)], LA_ZENIA)
        names = [r["name"] for r in _pois(conn, pid)]
    assert names == ["Tabacos OSM"] and step["skipped_stacked"] == 1


# ── 3. Règle de distance (unitaire) ──────────────────────────────────────────

def test_precise_near_the_town_centre_but_25_km_from_home_is_refused(monkeypatch):
    """À 500 m du centre de la commune, précise — mais à ~25 km du logement : écartée,
    motif « trop loin ». Être près du centre ne suffit plus."""
    centre = (38.0848, -0.9446)
    home = (37.8700, -0.8200)                             # ~26 km du centre
    monkeypatch.setattr(geocode, "geocode", lambda **kw: {
        "lat": 38.0880, "lon": -0.9420, "accuracy": "rooftop", "locality": "Orihuela"})
    assert overpass.haversine_m(*home, 38.0880, -0.9420) > 25000
    pos, why = pipeline._place_web_address({"place_address": "Calle Mayor 1"},
                                           {"city": "Orihuela", "country_code": "ES"},
                                           centre, None, home)
    assert pos is None and why == "far"


def test_widened_radius_max_home_m_unchanged(monkeypatch):
    """`max_home_m` (V2-89, boutiques de tabac régionales) reste prioritaire : 25 km
    acceptés avec un rayon de 30 km, 35 km refusés."""
    home = (46.1800, 7.3000)
    at = {"p": (46.1800 + 0.2248, 7.3000)}                # ~25 km au nord
    monkeypatch.setattr(geocode, "geocode", lambda **kw: {
        "lat": at["p"][0], "lon": at["p"][1], "accuracy": "rooftop", "locality": "Sion"})
    prop = {"city": "Nendaz", "country_code": "CH"}
    r = pipeline._geocode_local_commerce({"place_address": "Rue du Rhône 1"}, prop,
                                         (None, None), None, home,
                                         allow_centre_fallback=False, max_home_m=30000)
    assert r is not None and r[:2] == at["p"] and r[3] is False
    at["p"] = (46.1800 + 0.3147, 7.3000)                  # ~35 km
    why: list = []
    assert pipeline._geocode_local_commerce({"place_address": "Rue du Rhône 1"}, prop,
                                            (None, None), None, home,
                                            allow_centre_fallback=False, max_home_m=30000,
                                            why=why) is None
    assert why == ["far"]


# ── 4. Estancos ──────────────────────────────────────────────────────────────

def test_estanco_prompt_names_place_commune_and_maximum():
    sent: list[str] = []

    def fake_ask(client, prompt, **kw):
        sent.append(prompt("ES"))
        return {"estancos": []}, {"attempts": [], "cost_cts": 0.0}
    orig = ce._ask_web_search_json
    ce._ask_web_search_json = fake_ask
    try:
        ce.fetch_estancos("La Zenia, Orihuela", "ES", None, today="2026-12-09",
                          commune="Orihuela", max_items=8)
    finally:
        ce._ask_web_search_json = orig
    (p,) = sent
    assert "La Zenia, Orihuela" in p and "commune officielle : Orihuela" in p
    assert "AU PLUS 8" in p and "arrête-toi à 8" in p
    assert "de la commune de" not in p and "Reste DANS" not in p
    assert "PREUVE OU RIEN" in p and "N'emprunte JAMAIS" in p and "liste VIDE" in p
    assert ce.ESTANCO_SCHEMA_V == 3


def test_estanco_kwargs_identical_for_ahead_and_step():
    """L'appel anticipé et l'appel de l'étape doivent porter les MÊMES arguments (sinon
    la collecte serait payée deux fois)."""
    kw = pipeline._estanco_kwargs(dict(ZENIA_PROP))
    assert kw == {"commune": "Orihuela", "max_items": settings.estanco_max_items}
    assert pipeline._estanco_kwargs({"city": "Bégadan", "country_code": "FR"}) == \
        {"commune": None, "max_items": settings.estanco_max_items}


def _estancos(n):
    # RECONSTITUÉ : n estancos, rendus du PLUS LOIN au plus proche (pire ordre possible).
    return [{"name": f"Estanco nº {i}", "place_address": f"Calle {i}, 03189 Orihuela",
             "source_url": f"https://ex.test/e{i}", "verified_on": "2026-12-09"}
            for i in range(n, 0, -1)]


def _stub_estanco_web(monkeypatch, items):
    calls = {"fetch": 0, "geocode": 0}

    def fake_fetch(city, cc, client, today=None, **kw):
        calls["fetch"] += 1
        calls["kwargs"] = kw
        return ({ce.ESTANCO_FACT_TYPE: {"estancos": items, "raw": len(items),
                                        "v": ce.ESTANCO_SCHEMA_V}},
                {"cost_cts": 0.0, "attempts": []})
    monkeypatch.setattr(ce, "fetch_estancos", fake_fetch)

    def fake_geocode(c, *a, **k):
        calls["geocode"] += 1
        i = int(c["place_address"].split(",")[0].split()[-1])
        return (LA_ZENIA[0] + 0.001 * i, LA_ZENIA[1], "Orihuela", False)   # ~111 m × i
    monkeypatch.setattr(pipeline, "_geocode_local_commerce", fake_geocode)
    monkeypatch.setattr(pipeline, "_commune_center", lambda *a, **k: CENTROID)
    return calls


def _run_estancos(conn, pid):
    jid = edb.job_start(conn, pid, "manual")
    conn.commit()
    pipeline._discover_estancos(conn, {**ZENIA_PROP, "id": pid}, object(), jid,
                                {"cost_cts": 0.0}, None, LA_ZENIA, [])
    conn.commit()
    return edb.job_steps_and_costs(conn, jid)[0]["estancos"]


def test_estancos_30_returned_8_created_12_geocoded_nearest_first(monkeypatch, pid):
    calls = _stub_estanco_web(monkeypatch, _estancos(30))
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        step = _run_estancos(conn, pid)
        rows = _pois(conn, pid)
    assert calls["fetch"] == 1
    assert calls["kwargs"] == {"commune": "Orihuela", "max_items": 8}
    assert calls["geocode"] == 12 and step["geocoded"] == 12
    assert step["skipped_geocode_budget"] == 18
    assert step["created"] == 8 and len(rows) == 8 and step["skipped_capped"] == 4
    # Les 8 plus proches PARMI les géocodés (la liste arrivait du plus loin au plus proche,
    # sans indice textuel : les 12 premiers de la mémoire sont les nº 30…19).
    assert sorted(int(r["name"].split()[-1]) for r in rows) == list(range(19, 27))


def test_estanco_geocode_priority_prefers_postal_code_and_locality_hints():
    items = [{"name": "A", "place_address": "Calle Mayor 1, 03300 Orihuela"},
             {"name": "B", "place_address": "Calle Brisa 2, 03189 Orihuela"},
             {"name": "C", "place_address": "Calle Sol 3, La Zenia"},
             {"name": "D", "place_address": "Calle Luna 4, 03300 Orihuela"}]
    prop = {**ZENIA_PROP, "postal_code": "03189"}
    assert [i["name"] for i in pipeline._geocode_priority(items, prop)] == ["B", "C", "A", "D"]


def test_estanco_fact_v2_is_not_merged_into_v3_collection(monkeypatch, pid):
    """Le fait mémorisé en version 2 (la centaine de Barcelone) n'alimente PAS la
    collecte v3 : la ligne retrouvée est réécrite avec la seule collecte fraîche."""
    _stub_estanco_web(monkeypatch, _estancos(2))
    old = [{"name": f"Vieux {i}", "place_address": f"Calle {i + 100}, Orihuela",
            "source_url": f"https://old.test/{i}", "verified_on": "2026-11-01"}
           for i in range(100)]
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        sector_mem.seed(conn, "ES", ce.ESTANCO_FACT_TYPE,
                        {"v": 2, "estancos": old, "raw": 100}, *LA_ZENIA,
                        admin_area="Orihuela")
        conn.commit()
        step = _run_estancos(conn, pid)
        facts = conn.execute("SELECT content FROM area_facts WHERE country_code = 'ES' "
                             "AND fact_type = 'estancos'").fetchall()
        names = [r["name"] for r in _pois(conn, pid)]
    assert len(facts) == 1                                   # la MÊME ligne, réécrite
    content = facts[0]["content"]
    assert content["v"] == 3
    assert [e["name"] for e in content["estancos"]] == ["Estanco nº 2", "Estanco nº 1"]
    assert step["merged_memory"] is False and step["kept"] == 2
    assert not any(n.startswith("Vieux") for n in names)


def test_estanco_fact_v3_still_merges(monkeypatch, pid):
    """Contre-épreuve : un fait v3 PÉRIMÉ est fusionné comme avant (la mémoire
    s'enrichit, invariant V2-78)."""
    _stub_estanco_web(monkeypatch, _estancos(1))
    keep = [{"name": "Ancien v3", "place_address": "Calle 5, 03189 Orihuela",
             "source_url": "https://old.test/v3", "verified_on": "2026-11-01"}]
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        sector_mem.seed(conn, "ES", ce.ESTANCO_FACT_TYPE,
                        {"v": 3, "estancos": keep, "raw": 1}, *LA_ZENIA,
                        admin_area="Orihuela", days_old=60)
        conn.commit()
        step = _run_estancos(conn, pid)
        content = conn.execute("SELECT content FROM area_facts WHERE country_code = 'ES' "
                               "AND fact_type = 'estancos'").fetchone()["content"]
    assert step["merged_memory"] is True
    assert [e["name"] for e in content["estancos"]] == ["Estanco nº 1", "Ancien v3"]
