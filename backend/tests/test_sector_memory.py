"""V2-97 — Mémoire de secteur : un LIEU sur la carte, plus un nom tapé.

Cas réel du 30/11 : deux guides voyageur à La Zenia, 113 m d'écart, saisis « ORIHUELA »
et « orihuela » — le second a tout repayé. Ici : rayon de partage (densité), deux natures
de faits (réglementaire = commune officielle ; géographique = proximité), affichage figé
sur la génération, durées par étape, rejeu des migrations.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from api import repo
from enrich import db, pipeline, sector, steptime
from enrich.sector_store import SectorMemory
from enrich.settings import settings
from tests import sector_mem
from tests.test_pipeline import FakeAnthropic, _mock_handler, _stub_web_pass

# Les deux points RÉELS du 30/11 (113 m).
ZENIA_1 = (37.925591, -0.721669)
ZENIA_2 = (37.926096, -0.722785)
ORIHUELA_TOWN = (38.0848, -0.9440)        # même commune, ~30 km
ZENIA_REVERSE = {"suburb": "Urbanización La Zenia II",
                 "neighbourhood": "Urbanización La Zenia", "city": "Orihuela",
                 "county": "Vega Baja del Segura", "country_code": "es"}

GEOGRAPHIC = ("food_delivery", "babysitters", "markets", "activities",
              "reputed_sorties")


# ── Règles pures ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("density, expected_m", [
    (11495, 1234), (5177, 1839), (905, 4397), (726, 4910),
    (700, 5000), (200, 5000), (225, 5000), (153, 5000), (60, 5000),
    (59, 10000), (20, 10000), (1, 10000), (0, 5000), (None, 5000),
    (10 ** 7, 1000),                                  # borne basse
])
def test_share_radius_table_and_bounds(density, expected_m):
    """Tableau du brief : Barcelone 1,2 km, Seminyak 1,8, Elche 4,4, La Zenia 4,9,
    Ardon/Grau/Nendaz 5, village 10 ; inconnue → 5 km ; bornes [1 ; 5] km hors rural."""
    assert sector.share_radius_m(density, settings) == expected_m


def test_share_radius_reads_settings(monkeypatch):
    monkeypatch.setattr(settings, "sector_share_base_m", 4000)
    monkeypatch.setattr(settings, "sector_share_rural_m", 8000)
    assert sector.share_radius_m(None, settings) == 4000
    assert sector.share_radius_m(20, settings) == 8000


@pytest.mark.parametrize("name", ["Orihuela", "ORIHUELA", "orihuela ", "La Zenia",
                                  "Le Grau-du-Roi", "Sant Josep de sa Talaia",
                                  "Zürich", "Łódź", "Ærøskøbing", "Straße", "São Paulo",
                                  "Nendaz (VS)", "  ", "Ville-d'Avray"])
def test_sql_and_python_normalisation_agree(name):
    with psycopg.connect(settings.db_dsn) as conn:
        sql = conn.execute("SELECT casaguide_norm(%s)", (name,)).fetchone()[0]
    assert sql == sector.norm_place(name)


@pytest.mark.parametrize("address, commune, label", [
    (ZENIA_REVERSE, "Orihuela", "La Zenia, Orihuela"),
    ({"town": "Le Grau-du-Roi", "municipality": "Nîmes", "country_code": "fr"},
     "Le Grau-du-Roi", "Le Grau-du-Roi"),
    ({"village": "Haute-Nendaz", "country_code": "ch"}, "Haute-Nendaz", "Haute-Nendaz"),
    ({"village": "Noordgouwe", "municipality": "Schouwen-Duiveland"},
     "Noordgouwe", "Noordgouwe"),
    ({"suburb": "Ciutat Vella", "city": "Barcelona"}, "Barcelona",
     "Ciutat Vella, Barcelona"),
    ({"suburb": "Seminyak", "town": "Kuta"}, "Kuta", "Seminyak, Kuta"),
    ({"city": "orihuela"}, "Orihuela", "Orihuela"),
])
def test_place_from_reverse(address, commune, label):
    p = sector.place_from_reverse(address)
    assert (p["commune"], p["label"]) == (commune, label)
    assert p["commune_norm"] == sector.norm_place(commune)


def test_place_from_reverse_without_commune_falls_back():
    assert sector.place_from_reverse(None) is None
    assert sector.place_from_reverse({"road": "Calle"}) is None
    fb = sector.place_fallback("ORIHUELA")
    assert fb == {"commune": "ORIHUELA", "commune_norm": "orihuela", "label": "ORIHUELA"}


def test_fact_nature_table():
    for ft in ("emergency_numbers", "waste_rules", "noise_rules"):
        assert sector.is_regulatory(ft)
    for ft in GEOGRAPHIC + ("rental_web", "service_rules_rental", "estancos",
                            "tobacco_shops", "local_commerces", "shisha_bars"):
        assert not sector.is_regulatory(ft)


# ── Clés : réglementaire par commune, géographique par proximité ─────────────

@pytest.fixture()
def clean():
    def wipe():
        with psycopg.connect(settings.db_dsn) as c:
            for cc in ("ES", "FR"):
                c.execute("DELETE FROM editorial_picks WHERE country_code=%s", (cc,))
                c.execute("DELETE FROM area_facts WHERE country_code=%s", (cc,))
            c.commit()
    wipe()
    yield
    wipe()


def _mem(point, cc="ES", density=726, place=None):
    return SectorMemory(country_code=cc, lat=point[0], lon=point[1], density=density,
                        place=place or sector.place_from_reverse(ZENIA_REVERSE))


def test_same_commune_30km_shares_regulatory_not_geographic(clean):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        zen = _mem(ZENIA_1)
        zen.put(c, "waste_rules", {"summary": "tri"}, "test")
        zen.put(c, "markets", {"v": 1, "markets": [{"name": "Mercadillo"}]}, "test")
        town = _mem(ORIHUELA_TOWN, place={"commune": "Orihuela",
                                          "commune_norm": "orihuela",
                                          "label": "Orihuela"})
        assert town.get(c, "waste_rules")[0] == {"summary": "tri"}
        assert town.get(c, "markets") == (None, None)
        c.rollback()


def test_two_communes_2km_at_density_200_share_geographic_not_regulatory(clean):
    a = (43.5300, 4.1400)
    b = (43.5480, 4.1400)                     # ~2 km au nord
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        ma = _mem(a, "FR", 200, sector.place_from_reverse({"town": "Le Grau-du-Roi"}))
        ma.put(c, "noise_rules", {"summary": "Grau"}, "test")
        ma.put(c, "activities", {"v": 6, "activities": []}, "test")
        mb = _mem(b, "FR", 200, sector.place_from_reverse({"town": "Aigues-Mortes"}))
        assert mb.radius_m == 5000
        assert mb.get(c, "noise_rules") == (None, None)
        content, age = mb.get(c, "activities")
        assert content == {"v": 6, "activities": []} and age == 0
        assert 1900 < mb.note("activities")["memory_m"] < 2100
        c.rollback()


def test_country_border_shares_nothing(clean):
    perthus_fr, jonquera_es = (42.4635, 2.8630), (42.4560, 2.8740)   # < 1,5 km
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        fr = _mem(perthus_fr, "FR", 50, {"commune": "Le Perthus",
                                         "commune_norm": "le perthus", "label": "x"})
        for ft in ("emergency_numbers", "markets", "food_delivery"):
            fr.put(c, ft, {"v": 1}, "test")
        es = _mem(jonquera_es, "ES", 50, {"commune": "La Jonquera",
                                          "commune_norm": "la jonquera", "label": "y"})
        for ft in ("emergency_numbers", "markets", "food_delivery"):
            assert es.get(c, ft) == (None, None), ft
        c.rollback()


def test_put_updates_the_row_it_found_even_when_stale(clean):
    """Collecte fraîche : elle met à jour LE fait retrouvé dans le rayon (même périmé),
    jamais une seconde ligne ; son point de collecte ne bouge pas."""
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        fid = sector_mem.seed(c, "ES", "babysitters", {"v": 1, "sitters": []},
                              *ZENIA_1, days_old=60, density=726)
        m = _mem(ZENIA_2)
        assert m.get(c, "babysitters")[1] == 60
        assert m.put(c, "babysitters", {"v": 1, "sitters": [{"name": "X"}]}, "t") == fid
        assert sector_mem.count(c, "ES", "babysitters") == 1
        row = c.execute("SELECT ST_Y(geom) AS lat, density FROM area_facts WHERE id=%s",
                        (fid,)).fetchone()
        assert row["lat"] == pytest.approx(ZENIA_1[0]) and row["density"] == 726
        c.rollback()


# ── Bout en bout : le cas réel du 30/11 ──────────────────────────────────────

class SectorFailingAnthropic(FakeAnthropic):
    """Échoue (et note) sur TOUT appel autre que les descriptions de POI et le juge — les
    deux seuls appels propres à un guide. Toute collecte de secteur est interdite."""

    def __init__(self):
        super().__init__()
        self.forbidden: list[str] = []
        real = self.messages.create

        def create(*, model, max_tokens, messages, tools=None, **kw):
            prompt = messages[0]["content"]
            per_guide = ("DÉTECTEUR DE BRUIT" in prompt
                         or (tools is None and "emergency_numbers" not in prompt))
            if not per_guide:
                self.forbidden.append(prompt[:80])
                raise AssertionError("collecte de secteur interdite au 2e guide")
            return real(model=model, max_tokens=max_tokens, messages=messages,
                        tools=tools, **kw)
        self.messages.create = create


def _guest(conn, oid, city, point, address="Calle Real 1"):
    pid = str(uuid.uuid4())
    conn.execute(
        """INSERT INTO properties (id, owner_id, name, address_line1, city, country_code,
                                   guest_guide, geom, geocode_source, geocode_accuracy)
           VALUES (%s, %s, 'G', %s, %s, 'ES', TRUE,
                   ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'manual', 'manual')""",
        (pid, oid, address, city, point[1], point[0]))
    return pid


@pytest.fixture()
def zenia(monkeypatch, clean):
    settings.politeness_delay_s = 0
    monkeypatch.setattr(pipeline.geocode, "reverse", lambda *a, **k: dict(ZENIA_REVERSE))
    oid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id,email,full_name) VALUES (%s,%s,'S')",
                  (oid, f"{oid}@test.local"))
        p1 = _guest(c, oid, "ORIHUELA", ZENIA_1)
        p2 = _guest(c, oid, "orihuela", ZENIA_2, "Calle Otra 7")
        c.commit()
    yield p1, p2
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id=%s", (oid,))
        c.commit()


CATS = {"restaurant", "bar", "rental", "supermarket"}


def test_real_case_second_la_zenia_guide_pays_nothing_for_the_sector(zenia, monkeypatch):
    p1, p2 = zenia
    seen = _stub_web_pass(monkeypatch)            # estancos : passe web générique
    with httpx.Client(transport=httpx.MockTransport(_mock_handler)) as http:
        r1 = pipeline.run(p1, use_claude=True, trigger="guest", http_client=http,
                          only_categories=CATS | {"tobacco"},
                          anthropic_client=FakeAnthropic())
        assert seen["estancos"] == 1
        ai2 = SectorFailingAnthropic()
        r2 = pipeline.run(p2, use_claude=True, trigger="guest", http_client=http,
                          only_categories=CATS | {"tobacco"}, anthropic_client=ai2)
    assert ai2.forbidden == []
    assert seen["estancos"] == 1                  # aucune 2e collecte d'estancos
    with db.connect() as c:
        st1, costs1 = db.job_steps_and_costs(c, r1["job_id"])
        st2, costs2 = db.job_steps_and_costs(c, r2["job_id"])
        props = {r["id"]: r for r in c.execute(
            "SELECT id::text, city, address_line1, official_commune, official_commune_norm,"
            " place_label, area_fact_ids FROM properties WHERE id = ANY(%s::uuid[])",
            ([p1, p2],))}
    # Le lieu : commune officielle + libellé, la saisie intouchée.
    assert st2["place"]["source"] == "reverse"
    assert st2["place"]["label"] == "La Zenia, Orihuela"
    assert props[p1]["city"] == "ORIHUELA" and props[p2]["city"] == "orihuela"
    assert props[p2]["address_line1"] == "Calle Otra 7"
    assert props[p2]["official_commune_norm"] == "orihuela"
    assert props[p2]["place_label"] == "La Zenia, Orihuela"
    # Le 1er guide a payé le secteur ; le 2e : RIEN pour le secteur, tout depuis la mémoire.
    sector_ops = {"area_facts", "food_delivery", "babysitter", "markets", "activities",
                  "reputed_sorties", "rental_web"}
    assert sector_ops & set(costs1)
    assert not (sector_ops & set(costs2)), costs2
    for step in ("area_facts", "food_delivery", "babysitter", "markets", "activities",
                 "reputed_sorties", "rental_web", "estancos"):
        s = st2[step]
        assert s["source"] == "memory", (step, s)
        assert s.get("age_days") == 0, (step, s)                 # l'âge est dit
    assert st2["area_facts"]["key"] == "commune"
    assert st2["markets"]["key"] == "near" and 100 <= st2["markets"]["memory_m"] <= 130
    # Les deux fiches affichent les MÊMES faits (mêmes ids).
    assert props[p1]["area_fact_ids"] == props[p2]["area_fact_ids"]
    assert {"emergency_numbers", "markets", "food_delivery"} <= set(
        props[p2]["area_fact_ids"])


def test_display_keeps_its_own_generation_facts(clean):
    """Un fait plus proche créé ensuite par une autre fiche ne change pas ce guide."""
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        f1 = sector_mem.seed(c, "ES", "food_delivery", {"platforms": [{"name": "A"}]},
                             ZENIA_1[0] + 0.02, ZENIA_1[1])
        prop = {"country_code": "ES", "city": "orihuela",
                "area_fact_ids": {"food_delivery": f1}}
        sector_mem.seed(c, "ES", "food_delivery", {"platforms": [{"name": "B"}]},
                        *ZENIA_1)                    # plus proche, plus récent
        assert repo.guide_area_facts(c, prop)["food_delivery"]["platforms"][0]["name"] \
            == "A"
        c.rollback()


def test_legacy_property_display_unchanged_and_ignores_new_rows(clean):
    """Fiche d'avant V2-97 : lecture par nom saisi (lignes héritées) ; une ligne V2-97
    écrite sous la même commune n'y surgit pas."""
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        c.execute("INSERT INTO area_facts (country_code, admin_area, fact_type, content,"
                  " legacy_key) VALUES ('ES','orihuela','noise_rules','{\"s\":1}', TRUE)")
        c.execute("INSERT INTO area_facts (country_code, admin_area, fact_type, content)"
                  " VALUES ('ES','orihuela','markets','{\"new\":1}')")
        facts = repo.guide_area_facts(c, {"country_code": "ES", "city": "orihuela"})
        assert facts == {"noise_rules": {"s": 1}}
        c.rollback()


def test_guest_title_uses_the_place_label_owner_keeps_its_name():
    from api import guide_page
    assert sector.display_place({"place_label": "la zenia, orihuela",
                                 "city": "ORIHUELA"}) == "La Zenia, Orihuela"
    assert sector.display_place({"city": "orihuela"}) == "orihuela"   # héritée
    assert guide_page._guest_place({"place_label": "La Zenia, Orihuela"}) == \
        "La Zenia, Orihuela"


# ── Durées ──────────────────────────────────────────────────────────────────

def test_clock_is_exclusive_and_sums_to_total(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(steptime, "_now", lambda: t[0])
    with steptime.clock() as clk:
        with steptime.phase("harvest"):
            t[0] += 2
            with steptime.phase("rental_web"):
                t[0] += 5
                with steptime.phase("distances"):
                    t[0] += 1
            t[0] += 1
        t[0] += 0.5                                   # hors de toute phase
        steptime.begin("judge")
        t[0] += 3
        steptime.end("judge")
        rep = clk.report()
    assert rep["steps"] == {"harvest": 3.0, "rental_web": 5.0, "distances": 1.0,
                            "judge": 3.0}
    assert rep["total_s"] == 12.5 and rep["attributed_s"] == 12.0
    assert rep["unattributed_s"] == 0.5


def test_every_job_step_has_a_duration_and_the_sum_matches(zenia):
    p1, _ = zenia
    with httpx.Client(transport=httpx.MockTransport(_mock_handler)) as http:
        r = pipeline.run(p1, use_claude=True, trigger="guest", http_client=http,
                         only_categories=CATS, anthropic_client=FakeAnthropic())
    with db.connect() as c:
        steps, _ = db.job_steps_and_costs(c, r["job_id"])
    timing = steps.pop("timing")
    missing = [k for k, v in steps.items()
               if not isinstance(v, dict) or "duration_s" not in v]
    assert missing == [], missing
    total = sum(v["duration_s"] for v in steps.values())
    assert total == pytest.approx(timing["attributed_s"], abs=0.05 * len(steps))
    assert timing["attributed_s"] + timing["unattributed_s"] == \
        pytest.approx(timing["total_s"], abs=0.02)
    # Deux lectures d'horloge (job enregistré AVANT le commit, résumé après), arrondies au
    # centième : égalité à un centième près (V2-97c — l'égalité stricte tombait sur une
    # frontière d'arrondi, 0,07 / 0,08).
    assert r["timing"]["total_s"] == pytest.approx(timing["total_s"], abs=0.02)
    for name in ("place", "sector", "overpass", "overture", "harvest", "judge"):
        assert name in steps, name


# ── Migrations ──────────────────────────────────────────────────────────────

def test_migration_051_replays_twice_and_third_pass_changes_nothing(clean):
    root = Path(__file__).resolve().parents[2]
    mig = root / "db" / "migrations" / "051_sector_memory_by_place.sql"
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        oid = str(uuid.uuid4())
        c.execute("INSERT INTO owners (id,email,full_name) VALUES (%s,%s,'S')",
                  (oid, f"{oid}@test.local"))
        pid = _guest(c, oid, "ORIHUELA", ZENIA_1)
        # Héritage : trois graphies de la même commune, un fait géographique, un sans
        # correspondance.
        for days, spell in ((30, "orihuela"), (10, "ORIHUELA"), (20, "Orihuela")):
            c.execute("""INSERT INTO area_facts (country_code, admin_area, fact_type,
                             content, fetched_at, legacy_key)
                         VALUES ('ES', %s, 'waste_rules', %s,
                                 now() - make_interval(days => %s), TRUE)""",
                      (spell, json.dumps({"spell": spell}), days))
        c.execute("""INSERT INTO area_facts (country_code, admin_area, fact_type, content,
                         legacy_key) VALUES ('ES','Orihuela','markets','{}', TRUE),
                                            ('ES','Nowhere','markets','{}', TRUE)""")
        c.commit()

    def snapshot():
        with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
            return [dict(r) for r in c.execute(
                """SELECT id, admin_area, fact_type, commune_norm,
                          superseded_at IS NOT NULL AS sup, ST_AsText(geom) AS g,
                          legacy_key FROM area_facts WHERE country_code='ES'
                    ORDER BY id""")]

    def replay():
        subprocess.run(["psql", settings.db_dsn, "-v", "ON_ERROR_STOP=1", "-q",
                        "-f", str(mig)], check=True, capture_output=True)

    try:
        replay()
        first = snapshot()
        replay()
        second = snapshot()
        replay()
        third = snapshot()
        assert first == second == third
        reg = [r for r in third if r["fact_type"] == "waste_rules"]
        assert len(reg) == 3                                        # rien supprimé
        live = [r for r in reg if not r["sup"]]
        assert len(live) == 1 and live[0]["admin_area"] == "ORIHUELA"   # plus récent
        assert {r["commune_norm"] for r in reg} == {"orihuela"}
        mk = {r["admin_area"]: r["g"] for r in third if r["fact_type"] == "markets"}
        assert mk["Orihuela"] is not None and mk["Nowhere"] is None
        with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
            prop = c.execute("SELECT official_commune, place_label, area_fact_ids "
                             "FROM properties WHERE id=%s", (pid,)).fetchone()
        assert prop == {"official_commune": None, "place_label": None,
                        "area_fact_ids": None}
    finally:
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("DELETE FROM owners WHERE id=%s", (oid,))
            c.commit()


# ── Outil de contrôle (lecture seule) ────────────────────────────────────────

def test_ops_sector_memory_tells_what_generation_would_do(clean):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        sector_mem.seed(c, "ES", "markets", {"v": 1, "markets": []}, *ZENIA_1,
                        days_old=3)
        sector_mem.seed(c, "ES", "babysitters", {"v": 0, "sitters": []}, *ZENIA_1)
        sector_mem.seed_commune(c, "ES", "Orihuela", "waste_rules", {"s": 1},
                                days_old=200)
        c.commit()
        before = c.execute("SELECT count(*) AS n, max(fetched_at) AS m FROM area_facts"
                           ).fetchone()
    root = Path(__file__).resolve().parents[2]
    out = subprocess.run(
        [sys.executable, str(root / "ops" / "sector_memory.py"), str(ZENIA_2[0]),
         str(ZENIA_2[1]), "ES", "--commune", "Orihuela", "--density", "726",
         "--no-network", "--dsn", settings.db_dsn],
        check=True, capture_output=True, text=True).stdout
    lines = {ln.split()[0]: ln for ln in out.splitlines() if ln and ln[0].islower()}
    assert "rayon de partage 4910 m" in out
    assert "mémoire" in lines["markets"] and "3 j" in lines["markets"]
    assert "collecte" in lines["babysitters"] and "version" in lines["babysitters"]
    assert "collecte" in lines["waste_rules"] and "périmé" in lines["waste_rules"]
    assert "absent" in lines["food_delivery"]
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        after = c.execute("SELECT count(*) AS n, max(fetched_at) AS m FROM area_facts"
                          ).fetchone()
    assert after == before                                        # aucune écriture


def test_stale_or_old_version_memory_in_radius_is_refreshed_merged_same_row(zenia):
    """Mémoire dans le rayon mais d'une version périmée (baby-sitting) ou trop vieille
    (activités) : collecte fraîche, FUSIONNÉE avec l'existant, sur la MÊME ligne."""
    p1, _ = zenia
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        bs = sector_mem.seed(c, "ES", "babysitters",
                             {"v": 0, "sitters": [{"name": "Old Sitter",
                                                   "source_url": "https://o.test"}]},
                             *ZENIA_2, density=726)
        ac = sector_mem.seed(c, "ES", "activities",
                             {"v": 6, "activities": [{"activity": "Pétanque",
                                                      "source_url": "https://p.test"}]},
                             *ZENIA_2, days_old=120, density=726)
        c.commit()
    with httpx.Client(transport=httpx.MockTransport(_mock_handler)) as http:
        r = pipeline.run(p1, use_claude=True, trigger="guest", http_client=http,
                         only_categories={"restaurant"}, anthropic_client=FakeAnthropic())
    with db.connect() as c:
        st, _ = db.job_steps_and_costs(c, r["job_id"])
        rows = {str(x["id"]): x for x in c.execute(
            "SELECT id, fact_type, content FROM area_facts WHERE country_code='ES' "
            "AND fact_type IN ('babysitters','activities')")}
    assert set(rows) == {bs, ac}                                  # aucune 2e ligne
    assert st["babysitter"]["source"] == "fresh" and st["babysitter"]["why"] == "version"
    assert st["activities"]["why"] == "stale"
    names = {s["name"] for s in rows[bs]["content"]["sitters"]}
    assert {"Old Sitter", "Canguros Costa"} <= names
    acts = {a["activity"] for a in rows[ac]["content"]["activities"]}
    assert {"Pétanque", "Surf"} <= acts


# ── V2-97c : préférer un fait VALABLE à un fait plus proche ──────────────────
#
# Production, 2/12 (calle de los Pinos, La Zenia) : marchés et livraison recollectés
# (`why=version`) alors qu'une mémoire valable du 30/11 existait dans le rayon — seul le
# PLUS PROCHE était regardé. Désormais : le plus proche que `memory_decision` accepte.

_M_PER_DEG_LAT = 111_195.0


def _north(point, metres):
    """Point à `metres` au nord de `point`."""
    return (point[0] + metres / _M_PER_DEG_LAT, point[1])


def _decide_market(c, m, refresh=False):
    return m.decide(c, "markets", max_age_days=settings.market_max_age_days,
                    schema_v=1, refresh=refresh)


def test_stale_at_50m_and_valid_at_400m_reads_the_valid_one(clean):
    too_old = settings.market_max_age_days + 10
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        stale = sector_mem.seed(c, "ES", "markets", {"v": 1, "tag": "stale"},
                                *_north(ZENIA_1, 50), days_old=too_old)
        valid = sector_mem.seed(c, "ES", "markets", {"v": 1, "tag": "valid"},
                                *_north(ZENIA_1, 400), days_old=3)
        m = _mem(ZENIA_1)
        dec = _decide_market(c, m)
        assert dec.use and dec.reason == "memory" and dec.age_days == 3
        assert dec.content["tag"] == "valid"
        assert m.used["markets"] == valid                    # la fiche retient CELUI-LÀ
        note = m.note("markets")
        assert 395 <= note["memory_m"] <= 405
        assert note["passed_over"] == [{"m": 50, "why": "stale"}]
        assert stale not in m.used.values()
        c.rollback()


def test_two_valid_facts_the_nearest_wins(clean):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        near_ = sector_mem.seed(c, "ES", "markets", {"v": 1, "tag": "near"},
                                *_north(ZENIA_1, 300), days_old=10)
        sector_mem.seed(c, "ES", "markets", {"v": 1, "tag": "far"},
                        *_north(ZENIA_1, 900), days_old=1)   # plus récent, plus loin
        m = _mem(ZENIA_1)
        dec = _decide_market(c, m)
        assert dec.use and dec.content["tag"] == "near" and m.used["markets"] == near_
        assert "passed_over" not in m.note("markets")
        c.rollback()


def test_equal_distance_the_most_recent_valid_wins(clean):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        p = _north(ZENIA_1, 423)
        sector_mem.seed(c, "ES", "markets", {"v": 1, "tag": "older"}, *p, days_old=9)
        newer = sector_mem.seed(c, "ES", "markets", {"v": 1, "tag": "newer"}, *p,
                                days_old=2)
        m = _mem(ZENIA_1)
        assert _decide_market(c, m).content["tag"] == "newer"
        assert m.used["markets"] == newer
        c.rollback()


def test_no_valid_fact_collects_and_merges_into_the_nearest_row(clean):
    too_old = settings.market_max_age_days + 10
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        nearest = sector_mem.seed(c, "ES", "markets",
                                  {"v": 0, "markets": [{"name": "Viejo"}]},
                                  *_north(ZENIA_1, 80), days_old=1)
        farther = sector_mem.seed(c, "ES", "markets", {"v": 1, "markets": []},
                                  *_north(ZENIA_1, 600), days_old=too_old)
        m = _mem(ZENIA_1)
        dec = _decide_market(c, m)
        assert not dec.use and dec.reason == "version"       # motif du PLUS PROCHE
        assert dec.content["markets"] == [{"name": "Viejo"}]  # porté pour la fusion
        assert "passed_over" not in m.note("markets")
        merged = {"v": 1, "markets": sector.merge_items(dec.content["markets"],
                                                        [{"name": "Nuevo"}])}
        assert m.put(c, "markets", merged, "t") == nearest   # MÊME ligne
        assert sector_mem.count(c, "ES", "markets") == 2     # aucune 3e ligne
        rows = {str(r["id"]): r["content"] for r in c.execute(
            "SELECT id, content FROM area_facts WHERE fact_type='markets'")}
        assert {x["name"] for x in rows[nearest]["markets"]} == {"Viejo", "Nuevo"}
        assert rows[farther] == {"v": 1, "markets": []}      # intact
        c.rollback()


def test_old_version_near_and_valid_farther_reads_the_valid_one(clean):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        sector_mem.seed(c, "ES", "food_delivery", {"v": 0, "tag": "old"},
                        *_north(ZENIA_1, 30), days_old=0)
        valid = sector_mem.seed(c, "ES", "food_delivery", {"v": 1, "tag": "ok"},
                                *_north(ZENIA_1, 700), days_old=2)
        m = _mem(ZENIA_1)
        dec = m.decide(c, "food_delivery",
                       max_age_days=settings.food_delivery_max_age_days, schema_v=1)
        assert dec.use and dec.content["tag"] == "ok" and m.used["food_delivery"] == valid
        assert m.note("food_delivery")["passed_over"] == [{"m": 30, "why": "version"}]
        c.rollback()


def test_refresh_sector_still_forces_a_collection_on_the_nearest(clean):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        nearest = sector_mem.seed(c, "ES", "markets", {"v": 0}, *_north(ZENIA_1, 50))
        sector_mem.seed(c, "ES", "markets", {"v": 1}, *_north(ZENIA_1, 400))
        m = _mem(ZENIA_1)
        dec = _decide_market(c, m, refresh=True)
        assert not dec.use and dec.reason == "forced"
        assert m.used["markets"] == nearest
        c.rollback()


def test_regulatory_facts_keep_their_commune_key(clean):
    """Les faits réglementaires (clé commune, une référence) ne sont pas concernés : un
    fait du même type posé à un POINT voisin, même valable, n'est jamais regardé."""
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        ref = sector_mem.seed_commune(c, "ES", "Orihuela", "waste_rules", {"s": "ref"},
                                      days_old=200)
        sector_mem.seed(c, "ES", "waste_rules", {"s": "point"}, *ZENIA_1, days_old=1)
        m = _mem(ZENIA_2)
        dec = m.decide(c, "waste_rules", max_age_days=180, schema_v=None)
        assert not dec.use and dec.reason == "stale" and dec.content == {"s": "ref"}
        assert m.used["waste_rules"] == ref
        assert m.note("waste_rules") == {"key": "commune", "commune": "orihuela"}
        c.rollback()


def _seed_real_case(c):
    """Le cas réel du 2/12 : cinq faits « markets » dans le rayon — le plus proche (0 à
    100 m) d'ancienne version, deux trop vieux entre les deux, deux valables à 423 m."""
    too_old = settings.market_max_age_days + 10
    ids = {
        "old_version": sector_mem.seed(c, "ES", "markets", {"v": 0, "markets": []},
                                       *_north(ZENIA_1, 60), days_old=1, density=726),
        "stale_200": sector_mem.seed(c, "ES", "markets", {"v": 1, "markets": []},
                                     *_north(ZENIA_1, 200), days_old=too_old),
        "stale_300": sector_mem.seed(c, "ES", "markets", {"v": 1, "markets": []},
                                     *_north(ZENIA_1, 300), days_old=too_old),
        "valid_older": sector_mem.seed(c, "ES", "markets", {"v": 1, "markets": []},
                                       *_north(ZENIA_1, 423), days_old=5, density=726),
        "valid": sector_mem.seed(c, "ES", "markets", {"v": 1, "markets": []},
                                 *_north(ZENIA_1, 423), days_old=2, density=726),
        "fd_old": sector_mem.seed(c, "ES", "food_delivery",
                                  {"v": 0, "platforms": []}, *_north(ZENIA_1, 40)),
        "fd_valid": sector_mem.seed(c, "ES", "food_delivery",
                                    {"v": 1, "platforms": [], "tag": "30/11"},
                                    *_north(ZENIA_1, 423), days_old=2),
    }
    return ids


def test_real_case_2_12_memory_at_423m_no_call(zenia):
    p1, _ = zenia
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        ids = _seed_real_case(c)
        c.commit()
        before = {str(r["id"]): (r["fetched_at"], r["content"]) for r in c.execute(
            "SELECT id, fetched_at, content FROM area_facts WHERE country_code='ES' "
            "AND fact_type IN ('markets','food_delivery')")}
    with httpx.Client(transport=httpx.MockTransport(_mock_handler)) as http:
        r = pipeline.run(p1, use_claude=True, trigger="guest", http_client=http,
                         only_categories={"restaurant"}, anthropic_client=FakeAnthropic())
    with db.connect() as c:
        st, costs = db.job_steps_and_costs(c, r["job_id"])
        after = {str(r["id"]): (r["fetched_at"], r["content"]) for r in c.execute(
            "SELECT id, fetched_at, content FROM area_facts WHERE country_code='ES' "
            "AND fact_type IN ('markets','food_delivery')")}
        kept = c.execute("SELECT area_fact_ids FROM properties WHERE id=%s",
                         (p1,)).fetchone()["area_fact_ids"]
    # Mémoire reprise à 423 m, aucun appel payé.
    assert st["markets"]["source"] == "memory", st["markets"]
    assert 420 <= st["markets"]["memory_m"] <= 426
    assert [p["why"] for p in st["markets"]["passed_over"]] == \
        ["version", "stale", "stale"]
    assert st["food_delivery"]["source"] == "memory", st["food_delivery"]
    assert "markets" not in costs and "food_delivery" not in costs, costs
    # La fiche retient les faits valables (le plus récent à égalité de distance).
    assert kept["markets"] == ids["valid"]
    assert kept["food_delivery"] == ids["fd_valid"]
    # Les faits périmés du rayon : ni lus, ni réécrits, ni supprimés.
    assert after == before


def test_ops_sector_memory_shows_the_same_decision_on_the_real_case(clean):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        _seed_real_case(c)
        c.commit()
    root = Path(__file__).resolve().parents[2]
    out = subprocess.run(
        [sys.executable, str(root / "ops" / "sector_memory.py"), str(ZENIA_1[0]),
         str(ZENIA_1[1]), "ES", "--commune", "Orihuela", "--density", "726",
         "--no-network", "--dsn", settings.db_dsn],
        check=True, capture_output=True, text=True).stdout
    lines = {ln.split()[0]: ln for ln in out.splitlines() if ln and ln[0].islower()}
    mk = lines["markets"]
    head, passed = mk.split(";")
    assert "mémoire" in head and re.search(r"42\d m", head) and " 2 j" in head
    assert "version à 60 m" in passed and passed.count("périmé à") == 2
    fd = lines["food_delivery"]
    assert "mémoire" in fd and re.search(r"42\d m", fd) and "version à 40 m" in fd
