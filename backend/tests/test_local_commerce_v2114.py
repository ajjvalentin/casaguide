"""V2-114 — une rubrique en échec n'est pas une rubrique vide ; les commerces essentiels
proches du LIEU.

Constat de production (relevé d'André, 9/12, guide voyageur `dcf75c48`, La Zenia) : au
passage du 17/10, Overpass a répondu HTTP 502 pour TOUTES les catégories ; l'étape
`local_commerces` a lu `doctor`, `pharmacy`, `post_office`, `tobacco` « vides » et créé 25
fiches web (Orihuela-ville, ~20 km) ; puis `retry_1` a réussi et ajouté six pharmacies de
la carte, toutes à moins de 4,2 km de route (641 m … 4 169 m).

FIXTURES — ce qui est RELEVÉ et ce qui est RECONSTITUÉ :
  · RELEVÉ : le scénario (échec Overpass 502 de toutes les catégories, puis reprise
    réussie) et les distances des six pharmacies (641, 1 318, 1 786, 3 375, 3 708,
    4 169 m de route, relevé SQL du 9/12) — les POSITIONS ci-dessous en sont tirées
    (à vol d'oiseau, au nord du logement), pas relevées ; `fixtures/
    v2113_nominatim_la_zenia.json` (réponses Nominatim BRUTES, V2-113) pour le point de
    La Zenia et le centroïde d'Orihuela.
  · RECONSTITUÉ : les réponses du MODÈLE (aucune réponse réelle de la collecte des
    commerces n'est dans le dépôt), les 24 commerces d'Orihuela-ville du fait en version
    4, les adresses et positions des tests de plafond. Elles prouvent le TRAITEMENT, pas
    le comportement du modèle — la preuve réelle sera la régénération en production.
"""
from __future__ import annotations

import sys
import urllib.parse
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # backend/

from enrich import claude_enrich as ce, db as edb, overpass, pipeline  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests import sector_mem  # noqa: E402
from tests.test_pipeline import (FakeAnthropic, PROP_LAT, PROP_LON,  # noqa: E402
                                 _mock_handler)
from tests.test_web_place_v2113 import (CENTROID, LA_ZENIA, ZENIA_PROP,  # noqa: E402
                                        _replay_nominatim)

ORIGIN = (PROP_LAT, PROP_LON)
# RELEVÉ : noms et distances de route des six pharmacies OSM du guide dcf75c48.
PHARMACIES = (("Pharmacy", 641), ("Xenia", 1318), ("Playa Flamenca", 1786),
              ("Farmacia Punta Prima", 3375), ("Farmacia Campoamor", 3708),
              ("Farmacia Aquamarina", 4169))


def _pharmacy_elements() -> list[dict]:
    # Positions RECONSTITUÉES (au nord du logement, à la distance de route relevée).
    return [{"type": "node", "id": 900 + i,
             "lat": PROP_LAT + d / 111_320, "lon": PROP_LON + 0.001 * i,
             "tags": {"name": name, "amenity": "pharmacy"}}
            for i, (name, d) in enumerate(PHARMACIES)]


SUPERMARKET = [{"type": "node", "id": 222, "lat": 37.9310, "lon": -0.7510,
                "tags": {"name": "Mercadona", "shop": "supermarket"}}]


def _handler(state: dict):
    """Overpass en 502 tant que `state['phase'] == 'down'` (relevé du 17/10 : toutes les
    catégories) ; ensuite, supermarché + (si `state['pharmacies']`) six pharmacies."""
    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "overpass" in url:
            if state["phase"] == "down":
                return httpx.Response(502, text="Bad Gateway")
            body = urllib.parse.unquote_plus(request.read().decode())
            els = []
            if '"shop"="supermarket"' in body:
                els += SUPERMARKET
            if '"amenity"="pharmacy"' in body and state["pharmacies"]:
                els += _pharmacy_elements()
            return httpx.Response(200, json={"elements": els})
        return _mock_handler(request)
    return handle


WEB_PHARMACY = [{"name": "Farmacia Santo Domingo", "category": "pharmacy",
                 "place_address": "Calle Santo Domingo 1, 03300 Orihuela",
                 "phone": "", "source_url": "https://ex.test/f",
                 "verified_on": "2026-10-17"}]


@pytest.fixture
def prop_id(monkeypatch):
    monkeypatch.setattr(overpass, "_sleep", lambda s: None)
    monkeypatch.setattr(settings, "politeness_delay_s", 0)
    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM area_facts WHERE country_code='ES'")
        conn.execute("INSERT INTO owners (id, email, full_name) VALUES (%s,%s,'T')",
                     (oid, f"{oid}@test.local"))
        conn.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                                                country_code)
                        VALUES (%s,%s,'V2-114','Calle 1','Orihuela Costa','ES')""",
                     (pid, oid))
        conn.commit()
    yield pid
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM owners WHERE id=%s", (oid,))
        conn.execute("DELETE FROM area_facts WHERE country_code='ES'")
        conn.commit()


def _run(pid, state, ai):
    with httpx.Client(transport=httpx.MockTransport(_handler(state))) as client:
        def go_up(_s):
            state["phase"] = "up"            # la reprise trouve Overpass rétabli
        return pipeline.run_with_retries(
            pid, use_claude=True, trigger="initial",
            only_categories={"pharmacy", "supermarket"}, http_client=client,
            anthropic_client=ai, sleep=go_up)


def _job(pid, job_id):
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        steps = conn.execute("SELECT steps FROM enrichment_jobs WHERE id=%s",
                             (job_id,)).fetchone()["steps"]
        pharm = conn.execute("SELECT name, source_ref FROM pois WHERE property_id=%s "
                             "AND category_code='pharmacy' ORDER BY name",
                             (pid,)).fetchall()
    return steps, pharm


# ── A. Une rubrique en échec n'est pas une rubrique vide ─────────────────────

def test_failed_harvest_is_not_void_and_retry_with_six_pharmacies_creates_no_web_fiche(
        prop_id):
    """Scénario RELEVÉ du 17/10 : Overpass en 502 → `pharmacy` (et `supermarket`) exclues
    du vide, AUCUN appel ni fiche web, journal renseigné ; la reprise réussit avec six
    pharmacies proches → toujours aucune fiche web."""
    state = {"phase": "down", "pharmacies": True}
    ai = FakeAnthropic(local_commerces=WEB_PHARMACY)
    result = _run(prop_id, state, ai)
    steps, pharm = _job(prop_id, result["job_id"])
    lc = steps["local_commerces"]
    assert lc["void"] == [] and lc["created"] == 0
    assert lc["excluded_failed"] == ["pharmacy", "supermarket"]
    assert ai.messages.local_commerce_calls == 0
    assert "pharmacy" in steps["overpass"]["failed"]
    assert steps["retry_1"]["ok"] and "pharmacy" in steps["retry_1"]["resolved"]
    # Les six pharmacies OSM reviennent par la reprise ; la moisson en garde les trois
    # dans le rayon de préférence de la catégorie (3 km, seed) — règle hors mission.
    assert sorted(p["name"] for p in pharm) == ["Pharmacy", "Playa Flamenca", "Xenia"]
    assert not any((p["source_ref"] or "").startswith("claude:") for p in pharm)


def test_retry_without_nearby_pharmacy_does_not_replay_the_collection(prop_id):
    """Partie A point 2 NON ENGAGÉE (voir rapport) : la reprise réussit sans pharmacie
    proche → la collecte des commerces de village n'est PAS rejouée ; le journal porte de
    quoi le voir (`local_commerces.excluded_failed` + `retry_1.failed` sans la
    catégorie : sa moisson a réussi, vide)."""
    state = {"phase": "down", "pharmacies": False}
    ai = FakeAnthropic(local_commerces=WEB_PHARMACY)
    result = _run(prop_id, state, ai)
    steps, pharm = _job(prop_id, result["job_id"])
    assert ai.messages.local_commerce_calls == 0 and pharm == []
    assert "pharmacy" in steps["local_commerces"]["excluded_failed"]
    assert steps["retry_1"]["ok"] and "pharmacy" not in steps["retry_1"]["failed"]


def test_without_failure_the_void_pharmacy_still_triggers_the_collection(prop_id):
    """Contre-épreuve : Overpass répond, aucune pharmacie → `pharmacy` vide, appel parti,
    rien d'exclu."""
    state = {"phase": "up", "pharmacies": False}
    ai = FakeAnthropic(local_commerces=[])
    result = _run(prop_id, state, ai)
    steps, _ = _job(prop_id, result["job_id"])
    assert ai.messages.local_commerce_calls == 1
    assert steps["local_commerces"]["void"] == ["pharmacy"]
    assert steps["local_commerces"]["excluded_failed"] == []


@pytest.fixture
def zenia_pid():
    p, o = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        conn.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'T')",
                     (o, f"{o}@test.local"))
        conn.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                                                country_code, geom)
                        VALUES (%s, %s, 'V2-114', 'Calle 1', 'Orihuela', 'ES',
                                ST_SetSRID(ST_MakePoint(%s, %s), 4326))""",
                     (p, o, LA_ZENIA[1], LA_ZENIA[0]))
        conn.commit()
    yield p
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM owners WHERE id = %s", (o,))
        conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        conn.commit()


def _insert_pharmacy(conn, pid, at, status, ref="osm:node/77"):
    conn.execute("""INSERT INTO pois (property_id, category_code, name, geom, source,
                                      status, source_ref)
                    VALUES (%s, 'pharmacy', 'Farmacia en base',
                            ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'osm', %s, %s)""",
                 (pid, at[1], at[0], status, ref))


def test_pharmacy_already_in_base_at_1_km_makes_the_rubric_not_void(zenia_pid):
    at = (LA_ZENIA[0] + 0.009, LA_ZENIA[1])                     # ~1 km
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        _insert_pharmacy(conn, zenia_pid, at, "suggested")
        vp = pipeline._void_plan(conn, {**ZENIA_PROP, "id": zenia_pid}, [],
                                 {"pharmacy", "bakery"}, LA_ZENIA, {}, False)
        conn.rollback()
    assert vp == {"void": ["bakery"], "vital": [], "excluded_failed": []}


def test_rejected_fiche_alone_leaves_the_rubric_void(zenia_pid):
    at = (LA_ZENIA[0] + 0.009, LA_ZENIA[1])
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        _insert_pharmacy(conn, zenia_pid, at, "rejected")
        vp = pipeline._void_plan(conn, {**ZENIA_PROP, "id": zenia_pid}, [],
                                 {"pharmacy"}, LA_ZENIA, {}, False)
        conn.rollback()
    assert vp["void"] == ["pharmacy"]


def test_void_plan_failure_excludes_also_the_vital_floor(zenia_pid):
    """Zone dense, moisson vitale en échec : le plancher vital ne part pas non plus."""
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        vp = pipeline._void_plan(conn, {**ZENIA_PROP, "id": zenia_pid}, [],
                                 {"pharmacy", "hospital"}, LA_ZENIA,
                                 {"pharmacy": "502", "hospital": "502"}, True)
    assert vp == {"void": [], "vital": [], "excluded_failed": ["hospital", "pharmacy"]}


def test_void_essentials_pure_failed_and_in_base():
    origin = (45.30, -0.86)
    wanted = {"pharmacy", "bakery"}
    assert pipeline._void_essentials([], wanted, origin, 5000, failed={"pharmacy"}) \
        == ["bakery"]
    near = [{"category": "pharmacy", "lat": 45.301, "lon": -0.861}]
    assert pipeline._void_essentials([], wanted, origin, 5000, in_base=near) == ["bakery"]
    far = [{"category": "pharmacy", "lat": 45.40, "lon": -1.15}]
    assert "pharmacy" in pipeline._void_essentials([], wanted, origin, 5000, in_base=far)


# ── B. La demande ────────────────────────────────────────────────────────────

def _prompt(**kw) -> str:
    sent: list[str] = []

    def fake_ask(client, prompt, **_kw):
        sent.append(prompt("ES"))
        return {"commerces": []}, {"attempts": [], "cost_cts": 0.0}
    orig = ce._ask_web_search_json
    ce._ask_web_search_json = fake_ask
    try:
        ce.fetch_local_commerces(today="2026-12-09", client=None, **kw)
    finally:
        ce._ask_web_search_json = orig
    return sent[0]


def test_prompt_names_place_commune_and_maximum_per_category():
    p = _prompt(city="La Zenia, Orihuela", country_code="ES",
                **pipeline._local_commerce_kwargs(dict(ZENIA_PROP)))
    assert "les plus PROCHES de La Zenia, Orihuela" in p
    assert "commune officielle : Orihuela" in p
    assert "AU PLUS 3 PAR CATÉGORIE" in p and "arrête-toi à 3" in p
    assert "de la commune de" not in p and "Reste DANS" not in p
    assert "LA PROXIMITÉ DÉCIDE, PAS LA LIMITE COMMUNALE" in p and "hameau" in p
    # Le reste à l'identique.
    for kept in ("PREUVE OU RIEN", "N'emprunte JAMAIS", "SOUS LE NOM DU PAYS",
                 "CHERCHE DANS PLUSIEURS LANGUES", "liste VIDE", "`pharmacy`",
                 "`tobacco`", "`hospital`", "MÉTHODE : recherche web",
                 "Réponds UNIQUEMENT avec un objet JSON valide"):
        assert kept in p, kept
    assert ce.LOCAL_COMMERCE_SCHEMA_V == 5


def test_begadan_prompt_has_no_commune_clause_and_kwargs_are_shared():
    kw = pipeline._local_commerce_kwargs({"city": "Bégadan", "country_code": "FR"})
    assert kw == {"lang": "fr", "commune": None, "max_per_cat": 3}
    p = _prompt(city="Bégadan", country_code="FR", **kw)
    assert "les plus PROCHES de Bégadan (ES) — AU PLUS 3" in p
    assert "commune officielle" not in p


def test_max_per_cat_setting(monkeypatch):
    monkeypatch.setattr(settings, "local_commerce_max_per_cat", 5)
    assert pipeline._local_commerce_kwargs(dict(ZENIA_PROP))["max_per_cat"] == 5


# ── B/C. Mémoire en version 4, plafonds, borne de géocodage ──────────────────

def _stub_fetch(monkeypatch, items):
    calls: dict = {"fetch": 0}

    def fake_fetch(city, cc, client, today=None, **kw):
        calls["fetch"] += 1
        calls["kwargs"] = kw
        return ({ce.LOCAL_COMMERCE_FACT_TYPE: {"commerces": items,
                                               "v": ce.LOCAL_COMMERCE_SCHEMA_V}},
                {"cost_cts": 0.0, "attempts": []})
    monkeypatch.setattr(ce, "fetch_local_commerces", fake_fetch)
    monkeypatch.setattr(pipeline.distance, "compute_distances", lambda *a, **k: None)
    return calls


def _run_step(conn, pid, void=("pharmacy",)):
    jid = edb.job_start(conn, pid, "manual")
    conn.commit()
    summary = {"cost_cts": 0.0, "local_commerces_created": 0}
    pipeline._discover_and_materialize_local_commerces(
        conn, {**ZENIA_PROP, "id": pid}, object(), jid, summary, None, list(void),
        LA_ZENIA)
    conn.commit()
    return edb.job_steps_and_costs(conn, jid)[0]["local_commerces"]


def _pharmacies(n, *, far_first=True, prefix="Farmacia"):
    # RECONSTITUÉ : n pharmacies « Calle i » ; le géocodage factice les pose à i × 111 m.
    rng = range(n, 0, -1) if far_first else range(1, n + 1)
    return [{"name": f"{prefix} {i}", "category": "pharmacy",
             "place_address": f"Calle {i}, 03189 Orihuela", "phone": None,
             "source_url": f"https://ex.test/{prefix}{i}", "verified_on": "2026-12-09"}
            for i in rng]


def _counting_geocode(monkeypatch):
    seen: list[str] = []

    def fake(c, *a, **k):
        seen.append(c["place_address"])
        i = int(c["place_address"].split(",")[0].split()[-1])
        return (LA_ZENIA[0] + 0.001 * i, LA_ZENIA[1], "Orihuela", False)
    monkeypatch.setattr(pipeline, "_geocode_local_commerce", fake)
    monkeypatch.setattr(pipeline, "_commune_center", lambda *a, **k: CENTROID)
    return seen


def test_v4_orihuela_town_fact_is_not_merged_and_never_geocoded(monkeypatch, zenia_pid):
    """Le fait mémorisé en VERSION 4 (24 commerces d'Orihuela-ville, l'état d'octobre) ne
    se fusionne pas dans la collecte v5 : la ligne est réécrite avec les 3 frais ; aucune
    des 24 adresses n'est géocodée."""
    calls = _stub_fetch(monkeypatch, _pharmacies(3, far_first=False))
    seen = _counting_geocode(monkeypatch)
    cats = ("pharmacy", "doctor", "tobacco")
    old = [{"name": f"Viejo {cat} {i}", "category": cat,
            "place_address": f"Calle Mayor {i}, 03300 Orihuela",
            "source_url": f"https://old.test/{cat}{i}", "verified_on": "2026-10-17"}
           for cat in cats for i in range(8)]
    assert len(old) == 24
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        sector_mem.seed(conn, "ES", ce.LOCAL_COMMERCE_FACT_TYPE,
                        {"v": 4, "commerces": old}, *LA_ZENIA, admin_area="Orihuela")
        conn.commit()
        step = _run_step(conn, zenia_pid, void=cats)
        facts = conn.execute("SELECT content FROM area_facts WHERE country_code='ES' "
                             "AND fact_type='local_commerces'").fetchall()
    assert calls["fetch"] == 1
    assert calls["kwargs"] == {"lang": "fr", "commune": "Orihuela", "max_per_cat": 3}
    assert len(facts) == 1 and facts[0]["content"]["v"] == 5
    assert len(facts[0]["content"]["commerces"]) == 3
    assert step["merged_memory"] is False and step["discovered"] == 3
    assert not any("Calle Mayor" in a for a in seen) and len(seen) == 3
    assert step["created"] == 3


def test_v5_fact_still_merges(monkeypatch, zenia_pid):
    """Contre-épreuve : un fait v5 PÉRIMÉ est fusionné comme avant (V2-78)."""
    _stub_fetch(monkeypatch, _pharmacies(1, far_first=False))
    _counting_geocode(monkeypatch)
    keep = _pharmacies(2, far_first=False, prefix="Antigua")[1:]
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        sector_mem.seed(conn, "ES", ce.LOCAL_COMMERCE_FACT_TYPE,
                        {"v": 5, "commerces": keep}, *LA_ZENIA, admin_area="Orihuela",
                        days_old=60)
        conn.commit()
        step = _run_step(conn, zenia_pid)
    assert step["merged_memory"] is True and step["discovered"] == 2


def test_ten_pharmacies_returned_three_created_nearest(monkeypatch, zenia_pid):
    _stub_fetch(monkeypatch, _pharmacies(10))          # du plus loin au plus proche
    seen = _counting_geocode(monkeypatch)
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        step = _run_step(conn, zenia_pid)
        names = sorted(r["name"] for r in conn.execute(
            "SELECT name FROM pois WHERE property_id=%s", (zenia_pid,)).fetchall())
    assert len(seen) == 10 and step["geocoded"] == 10
    assert step["created"] == 3 and step["skipped_capped"] == 7
    assert names == ["Farmacia 1", "Farmacia 2", "Farmacia 3"]
    assert step["max_per_cat"] == 3


def test_regeneration_keeps_three_and_counts_existing_in_the_cap(monkeypatch, zenia_pid):
    """Second passage : les 3 fiches déjà créées occupent le plafond, rien de plus n'est
    créé, rien n'est supprimé."""
    _stub_fetch(monkeypatch, _pharmacies(10))
    _counting_geocode(monkeypatch)
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        _run_step(conn, zenia_pid)
        step = _run_step(conn, zenia_pid)
        n = conn.execute("SELECT count(*) AS n FROM pois WHERE property_id=%s",
                         (zenia_pid,)).fetchone()["n"]
    assert n == 3 and step["created"] == 0


def test_geocode_bound_is_respected(monkeypatch, zenia_pid):
    """25 adresses (5 catégories × 5) : au plus 20 géocodages par guide ; le journal dit
    « non géocodées (borne atteinte) »."""
    cats = ("pharmacy", "bakery", "doctor", "post_office", "supermarket")
    items = [{**c, "category": cat, "name": f"{cat} {c['name']}"}
             for cat in cats for c in _pharmacies(5, far_first=False)]
    _stub_fetch(monkeypatch, items)
    seen = _counting_geocode(monkeypatch)
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        step = _run_step(conn, zenia_pid, void=cats)
    assert len(seen) == 20 and step["geocoded"] == 20
    assert step["skipped_geocode_budget"] == 5 and step["max_geocode"] == 20


def test_zenia_replay_recorded_nominatim_with_v5_collection(monkeypatch, zenia_pid):
    """Rejeu des réponses Nominatim RELEVÉES (V2-113) : une collecte v5 qui ne rend que des
    adresses proches — la seule relevée à La Zenia — se pose ; aucune requête Nominatim
    n'interroge Orihuela-ville (03300)."""
    seen = _replay_nominatim(monkeypatch)
    _stub_fetch(monkeypatch, [{"name": "Estanco 0", "category": "tobacco",
                               "place_address": "Calle San Antonio La Zenia, 12, "
                                                "Orihuela, Alicante",
                               "phone": None, "source_url": "https://ex.test/0",
                               "verified_on": "2026-12-09"}])
    monkeypatch.setattr(pipeline, "_commune_center", lambda *a, **k: CENTROID)
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        step = _run_step(conn, zenia_pid, void=("tobacco",))
    assert step["created"] == 1 and step["skipped_far"] == 0
    assert not any("03300" in str(p.get("street") or p.get("q") or "") for p in seen)
