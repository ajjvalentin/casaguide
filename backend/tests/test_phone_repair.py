"""V2-118b — téléphone privé de son indicatif, réparé avec `phonenumbers` (aucune table maison).

Ce qui est prouvé (aucun réseau ; base réelle pour la réparation tracée et le pipeline) :
  1. la RÈGLE (pure) : `+956437122` (fiche « Misajora », Barbate, relevée au rapport V2-118)
     → `+34 956 43 71 22` sur une fiche dont le pays ES est CONNU ; le même numéro sur une
     fiche de pays inconnu → intact, « ambigu » ; de vrais numéros français, allemand,
     britannique dans un guide espagnol → intacts (« étranger ») ; un numéro suisse du
     dépôt (`+41 27 346 00 09`, `test_unlocated_pois.py`) privé de son indicatif, en
     « +27… » comme en « +027… » → réparé ; un numéro tunisien → intact ; un numéro
     autrichien valable aussi en national suisse, sur une fiche située en Autriche dans
     un guide suisse → intact ;
  2. le PAYS DE LA FICHE, lu dans la base seulement (aéroport, `addr:country`, géocodage,
     fiche web placée ; OSM sans adresse → inconnu) ;
  3. en base : réécriture tracée (`completion_meta._phone_repair`), ligne `content_changes`
     pour une fiche retenue, saisie humaine et fiche d'urgence intactes, pays non ouvert
     ignoré, rétablissement (`restore`, `revert_changes.py --phone-repair`) épargné ensuite ;
  4. pipeline, réglage à 1 : guide voyageur (après le juge, journalisé) et de logement ;
  5. décompte à blanc `ops/phone_repair.py` : par pays, lecture seule ;
  6. banc : « Malpensa +39 02 232323 » dans un guide suisse n'est plus signalé ;
  7. le script `ops/dead_links.py` attend l'écart : un mort au premier essai, décompte
     lancé sans avance (horloge simulée) → retiré, plus classé indéterminé.
Le réglage à 0 (fabrication de `841ed84` à l'octet) : `test_phone_repair_off_golden.py`.
"""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))

from api import qualify_checks as QC  # noqa: E402
from enrich import dead_links as DL  # noqa: E402
from enrich import journal  # noqa: E402
from enrich import phone_repair as PR  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_dead_links import WITNESS, Client, Clock, _check  # noqa: E402
from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_qualify_checks import guide as bench_guide  # noqa: E402
from tests.test_qualify_checks import poi as bench_poi  # noqa: E402
from tests.test_web_ahead import FakeAI, _prop, _run, world  # noqa: E402,F401

MISAJORA = "+956437122"                  # relevé : fiche « Misajora », Barbate (ES)
MISAJORA_FIXED = "+34 956 43 71 22"      # format international rendu par la bibliothèque
CH_REAL = "+41 27 346 00 09"             # numéro suisse du dépôt (test_unlocated_pois.py)
FR_REAL = "+33 1 42 92 81 00"            # standard du palais de l'Élysée
DE_REAL = "+49 30 227 0"                 # standard du Bundestag
GB_REAL = "+44 20 7219 3000"             # standard du Parlement britannique
TN_REAL = "+216 71 754 000"              # standard de l'aéroport Tunis-Carthage
AT_AMBIGUOUS = "+43 1 400000"            # construit : Vienne (+43 1) ET « 043 140 00 00 » (Zurich)


def _cls(phone, guide_cc, fiche_cc=None):
    d = PR.decide(phone, guide_cc, fiche_cc)
    assert len(d["parts"]) == 1, d
    return d["parts"][0]["class"], d["new"]


# ── 1. La règle ──────────────────────────────────────────────────────────────

def test_misajora_repaired_only_when_the_fiche_is_known_in_spain():
    # La bibliothèque juge ce numéro VALABLE au Myanmar (+95) : c'est l'arrêt de V2-118b.
    import phonenumbers as pn
    assert pn.is_valid_number(pn.parse(MISAJORA, None))
    assert pn.region_code_for_number(pn.parse(MISAJORA, None)) == "MM"
    assert _cls(MISAJORA, "ES", "ES") == (PR.REWRITE_PLACE, MISAJORA_FIXED)
    assert _cls(MISAJORA, "ES", None) == (PR.AMBIGUOUS, None)          # inconnu : intact
    assert _cls(MISAJORA, "ES", "MM") == (PR.AMBIGUOUS, None)          # autre : intact


def test_real_foreign_numbers_in_a_spanish_guide_are_left_alone():
    for n in (FR_REAL, DE_REAL, GB_REAL):
        for fiche in (None, "ES"):
            assert _cls(n, "ES", fiche) == (PR.FOREIGN, None), n
    # Un numéro espagnol complet : conforme, ni listé ni réécrit.
    assert PR.decide(MISAJORA_FIXED, "ES")["parts"][0]["class"] == PR.CONFORM
    assert PR.decide(MISAJORA_FIXED, "ES")["new"] is None


def test_swiss_number_without_code_repaired_tunisian_left_alone():
    national = CH_REAL.replace("+41", "").replace(" ", "")               # 273460009
    for broken in ("+" + national, "+0" + national, "00" + national):
        assert _cls(broken, "CH") == (PR.REWRITE_CLEAR, CH_REAL), broken
    assert _cls(TN_REAL, "CH") == (PR.FOREIGN, None)
    # Sans « + » ni « 00 » : hors sujet (format national, rien à juger).
    assert PR.decide("027 346 00 09", "CH") == {"parts": [], "new": None}


def test_austrian_number_on_a_fiche_in_austria_stays_in_a_swiss_guide():
    assert _cls(AT_AMBIGUOUS, "CH", None) == (PR.AMBIGUOUS, None)       # deux lectures
    assert _cls(AT_AMBIGUOUS, "CH", "AT") == (PR.AMBIGUOUS, None)       # fiche en Autriche
    # Un numéro sans ambiguïté sur une fiche CONNUE hors du pays : jamais réparé.
    assert _cls("+273460009", "CH", "IT") == (PR.ABROAD, None)


def test_invalid_numbers_and_several_numbers_in_one_field():
    assert _cls("+123", "ES") == (PR.INVALID, None)
    d = PR.decide("966 11 22 33 ; +963703333", "ES")
    assert d["new"] == "966 11 22 33 ; +34 963 70 33 33"
    d = PR.decide("+956437122 ext. 4", "ES", "ES")
    assert d["new"] == "+34 956 43 71 22 ext. 4"


# ── 2. Pays de la fiche ──────────────────────────────────────────────────────

def test_fiche_country_from_what_the_base_keeps():
    oa = lambda: {"MXP": "IT"}                                           # noqa: E731
    f = PR.fiche_country
    assert f({"category_code": "airport", "completion_meta": {"_airport": {
        "iata": "MXP", "country": "IT"}}}, "CH", oa) == ("IT", "aéroport (pays gardé par la fiche)")
    assert f({"category_code": "airport", "completion_meta": {"_airport": {"iata": "MXP"}}},
             "CH", oa)[0] == "IT"
    assert f({"source": "osm", "source_tags": {"addr:country": "AT"}}, "CH", oa)[0] == "AT"
    assert f({"source": "osm", "completion_meta": {"_geocode": {"service": "cartociudad"}}},
             "ES", oa)[0] == "ES"
    assert f({"source": "web", "has_location": True}, "ES", oa)[0] == "ES"
    assert f({"source": "claude", "has_location": True}, "ES", oa)[0] == "ES"
    assert f({"source": "claude", "has_location": False}, "ES", oa) == (None, "inconnu")
    assert f({"source": "osm", "has_location": True}, "ES", oa) == (None, "inconnu")
    assert f({"source": "overture", "has_location": True}, "ES", oa) == (None, "inconnu")


# ── 3. En base ───────────────────────────────────────────────────────────────

ROWS = [
    # (clé, catégorie, source, statut, téléphone, human_fields, source_tags, has_location)
    ("web_ms", "restaurant", "web", "approved", MISAJORA, [], None, True),      # piste A
    ("osm_ms", "restaurant", "osm", "approved", MISAJORA, [], None, True),      # ambigu
    ("osm_clear", "bar", "osm", "suggested", "+963703333", [], None, True),     # réécrit
    ("osm_fr", "bar", "osm", "approved", FR_REAL, [], None, True),              # étranger
    ("human", "bar", "osm", "edited", "+963512345", ["phone"], None, True),     # saisie
    ("vital", "hospital", "osm", "approved", "+965721200", [], None, True),     # urgence
    ("abroad", "bar", "osm", "approved", "+932000012", [], {"addr:country": "PT"}, True),
]


@pytest.fixture()
def guide_rows():
    oid, pid = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'P')",
                  (oid, f"{oid}@test.local"))
        c.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                         country_code, status) VALUES (%s, %s, 'PR', 'C/ 1', 'Barbate', 'ES',
                         'published')""", (pid, oid))
        ids = {}
        for i, (key, cat, src, st, ph, hf, tags, loc) in enumerate(ROWS):
            ids[key] = c.execute(
                """INSERT INTO pois (property_id, category_code, name, geom, phone, source,
                                     source_ref, status, human_fields, source_tags,
                                     has_location)
                   VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(-5.92, 36.19), 4326), %s, %s,
                           %s, %s, %s, %s, %s) RETURNING id""",
                (pid, cat, f"Lieu {key}", ph, src, f"node/{7000 + i}", st, hf,
                 json.dumps(tags) if tags else None, loc)).fetchone()[0]
        c.commit()
    yield pid, ids
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM properties WHERE id = %s", (pid,))
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()


def _poi(poi_id):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return c.execute("SELECT * FROM pois WHERE id = %s", (str(poi_id),)).fetchone()


def _run_repair(pid, open_codes=None):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        journal.declare(c, "system", batch_id=str(uuid.uuid4()))
        prop = c.execute("SELECT id, country_code FROM properties WHERE id = %s",
                         (pid,)).fetchone()
        step = PR.run(c, prop, job_id=None, open_codes=open_codes)
        c.commit()
    return step


def test_repair_in_base_traces_journals_and_spares(guide_rows):
    pid, ids = guide_rows
    step = _run_repair(pid)
    assert step[PR.REWRITE_PLACE] == 1 and step[PR.REWRITE_CLEAR] == 1
    assert step[PR.AMBIGUOUS] == 1 and step[PR.FOREIGN] == 1 and step[PR.ABROAD] == 1
    assert step["repaired"] == 2
    assert step["spared"] == {"saisie humaine": 1, "urgence ou santé": 1}
    web = _poi(ids["web_ms"])
    assert web["phone"] == MISAJORA_FIXED
    tr = web["completion_meta"]["_phone_repair"]
    assert tr["old"] == MISAJORA and tr["new"] == MISAJORA_FIXED
    assert tr["classes"] == [PR.REWRITE_PLACE] and tr["fiche_country"] == "ES"
    assert _poi(ids["osm_clear"])["phone"] == "+34 963 70 33 33"
    for key in ("osm_ms", "osm_fr", "human", "vital", "abroad"):
        row = dict(ROWS_BY_KEY[key])
        p = _poi(ids[key])
        assert p["phone"] == row["phone"], key                            # intact
        assert "_phone_repair" not in (p["completion_meta"] or {}), key
    # Journal : la fiche RETENUE réparée a sa ligne ; la « suggested » non (déclencheur).
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        ch = c.execute("SELECT entity_id, old_value, new_value, actor FROM content_changes "
                       "WHERE property_id = %s AND field = 'phone'", (pid,)).fetchall()
    assert [str(r["entity_id"]) for r in ch] == [str(ids["web_ms"])]
    assert ch[0]["old_value"] == MISAJORA and ch[0]["new_value"] == MISAJORA_FIXED
    assert ch[0]["actor"] == "system"
    # Relancer ne change rien (idempotent) : tout est conforme ou déjà listé.
    again = _run_repair(pid)
    assert again["repaired"] == 0 and again[PR.AMBIGUOUS] == 1


ROWS_BY_KEY = {r[0]: {"phone": r[4]} for r in ROWS}


def test_country_not_open_is_left_alone(guide_rows):
    pid, ids = guide_rows
    step = _run_repair(pid, open_codes={"CH"})
    assert step["skipped"].startswith("pays ES hors du registre")
    assert _poi(ids["osm_clear"])["phone"] == "+963703333"


def test_restore_both_ways_and_spared_afterwards(guide_rows):
    pid, ids = guide_rows
    _run_repair(pid)
    import revert_changes
    poi = str(ids["osm_clear"])
    assert revert_changes.main(["--phone-repair", poi, "--dry-run"]) == 0
    assert _poi(poi)["phone"] == "+34 963 70 33 33"                     # à blanc : rien
    assert revert_changes.main(["--phone-repair", poi]) == 0
    p = _poi(poi)
    assert p["phone"] == "+963703333" and "_phone_repair" not in p["completion_meta"]
    assert p["completion_meta"]["_phone_repair_restored"]["phone"] == "+963703333"
    assert revert_changes.main(["--phone-repair", poi]) == 4             # rien deux fois
    step = _run_repair(pid)                                              # épargné ensuite
    assert step["spared"].get("rétabli à la main") == 1
    assert _poi(poi)["phone"] == "+963703333"
    # Fiche retenue : retour arrière du journal (auteur support), comme tout changement.
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        cid = c.execute("SELECT id FROM content_changes WHERE entity_id = %s AND "
                        "field = 'phone'", (str(ids["web_ms"]),)).fetchone()["id"]
        assert journal.revert_change(c, cid, actor="support").outcome == "reverted"
        c.commit()
    assert _poi(ids["web_ms"])["phone"] == MISAJORA
    # Un humain qui a repris le numéro entre-temps gagne : conflit, rien d'écrit.
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        c.execute("UPDATE pois SET phone = %s, completion_meta = jsonb_build_object("
                  "'_phone_repair', jsonb_build_object('old', '+1', 'new', 'x')) "
                  "WHERE id = %s", ("+34 600 11 22 33", str(ids["osm_fr"])))
        assert PR.restore(c, ids["osm_fr"])["outcome"] == "conflict"
        c.rollback()


# ── 4. Pipeline, réglage à 1 ─────────────────────────────────────────────────

@pytest.fixture()
def on(monkeypatch):
    """Réglage à 1 ; au moment de la réparation, trois fiches du guide reçoivent un numéro
    privé de son indicatif (la fabrication simulée n'en produit pas) : une fiche web placée
    (pays connu → piste A), une fiche OSM (pays inconnu → ambigu), une fiche OSM sans
    ambiguïté."""
    monkeypatch.setattr(settings, "phone_repair_enabled", True)
    seen = {}
    real = PR.run

    def run(conn, prop, **kw):
        rows = conn.execute(
            """SELECT id, source, status FROM pois WHERE property_id = %s
                  AND status <> 'rejected' AND has_location
                  AND category_code <> ALL(%s) ORDER BY source, name""",
            (str(prop["id"]), list(PR.content_rules.PHONE_UNFILTERED_CATEGORIES))).fetchall()
        rows = [(r["id"], r["source"]) if isinstance(r, dict) else (r[0], r[1])
                for r in rows]
        osm = [r for r in rows if r[1] == "osm"]
        web = [r for r in rows if r[1] in PR.WEB_SOURCES]
        plan = ([(web[0][0], MISAJORA)] if web else []) + [(osm[0][0], MISAJORA),
                                                           (osm[1][0], "+963703333")]
        for poi_id, ph in plan:
            conn.execute("UPDATE pois SET phone = %s WHERE id = %s", (ph, poi_id))
        seen.update({str(p): ph for p, ph in plan})
        seen["_web"] = str(web[0][0]) if web else None
        seen["_osm"] = (str(osm[0][0]), str(osm[1][0]))
        return real(conn, prop, **kw)
    monkeypatch.setattr(PR, "run", run)
    return seen


@pytest.mark.parametrize("guest", [True, False], ids=["voyageur", "logement"])
def test_pipeline_repairs_with_the_setting_on(world, http_client, on, guest):
    pid = _prop(world, guest)
    res = _run(pid, FakeAI(), http_client, guest=guest)
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        job = c.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                        (res["job_id"],)).fetchone()["steps"]
        st = c.execute("SELECT status FROM properties WHERE id = %s", (pid,)).fetchone()
    step = job["phone_repair"]
    assert step["ok"] and step["country"] == "ES"
    amb, clear = on["_osm"]
    assert _poi(clear)["phone"] == "+34 963 70 33 33"
    assert _poi(amb)["phone"] == MISAJORA                                # pays inconnu
    assert step[PR.AMBIGUOUS] == 1 and step[PR.REWRITE_CLEAR] == 1
    if on["_web"]:
        assert _poi(on["_web"])["phone"] == MISAJORA_FIXED
        assert step[PR.REWRITE_PLACE] == 1
    assert _poi(clear)["completion_meta"]["_phone_repair"]["job_id"] == res["job_id"]
    if guest:
        assert st["status"] == "published"
    assert "dead_links" not in job                                       # réglages séparés


# ── 5. Décompte à blanc ──────────────────────────────────────────────────────

def test_ops_dry_run_by_country_writes_nothing(guide_rows, capsys):
    pid, ids = guide_rows
    import phone_repair as ops_pr
    before = {k: _poi(v)["phone"] for k, v in ids.items()}
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        token = c.execute("SELECT guide_token FROM properties WHERE id = %s",
                          (pid,)).fetchone()["guide_token"]
    assert ops_pr.main(["--token", token, "--country", "ES"]) == 0
    out = capsys.readouterr().out
    assert {k: _poi(v)["phone"] for k, v in ids.items()} == before    # rien n'est écrit
    assert ("réécrits sans ambiguïté 1 · réécrits par la piste A 1 · ambigus laissés "
            "intacts 1 · étrangers (intacts) 1 · non valables (intacts) 0 · fiche hors du "
            "pays du guide (intacts) 1") in out
    assert f"{MISAJORA} → {MISAJORA_FIXED}" in out
    assert "+963703333 → +34 963 70 33 33" in out
    assert "Rien n'est écrit" in out or "rien n'est écrit" in out


# ── 6. Banc : une fiche située hors du pays du guide ─────────────────────────

def test_bench_ignores_a_fiche_known_to_be_abroad_malpensa():
    """Passage Suisse 67696166 (15/12), guide de Grächen : « Aeroporto internazionale
    Milano Malpensa : +39 02 232323 » était signalé en orange."""
    ok = [bench_poi("pharmacy", f"p{i}", phone="+41 27 955 20 0" + str(i % 10))
          for i in range(40)]
    mxp = bench_poi("airport", "Aeroporto internazionale Milano Malpensa",
                    phone="+39 02 232323")
    mxp["airport_country"] = "IT"
    r = QC.check_phones(bench_guide(country="CH", pois=ok + [mxp]))
    assert r["status"] == QC.GREEN and not r["defects"]
    assert r["figures"]["fiches hors du pays du guide (ignorées)"] == 1
    # Pays de la fiche inconnu : jugé comme avant.
    mxp2 = dict(mxp, airport_country=None)
    r = QC.check_phones(bench_guide(country="CH", pois=ok + [mxp2]))
    assert r["defects"] == ["Aeroporto internazionale Milano Malpensa : +39 02 232323"]
    assert r["status"] == QC.ORANGE


# ── 7. Le décompte des liens morts attend l'écart ────────────────────────────

def test_dead_links_dry_run_waits_for_the_gap_without_head_start():
    """Production 15/12 : `--limit 5` → 0 mort en 10 s (budget de 4 s : tout mort classé
    « trop tôt ») ; avec 120 s → 22. Le script prend désormais son propre budget."""
    import dead_links as ops_dl
    clock, slept = Clock(), []

    def sleep(s):
        slept.append(s)
        clock.t += s
    url = "https://mort.test/"
    chk = _check(Client({url: (404,), WITNESS: (200,)}), clock=clock, sleep=sleep,
                 gap=20.0, max_wait=4.0)
    res = ops_dl.judge_urls(chk, [url], timeout_s=5.0)
    assert res["probes"][url]["class"] == DL.DEAD                          # plus « indéterminé »
    assert not res["probes"][url].get("too_soon")
    assert slept and slept[0] == pytest.approx(20.0)                       # l'écart, simulé
    assert chk.max_wait_s >= DL.unhurried_budget(1, parallel=8, timeout_s=5.0,
                                                 retry_gap_s=20.0)
    # Le budget de la fabrication, lui, ne bouge pas : 4 s → « trop tôt ».
    clock2 = Clock()
    chk2 = _check(Client({url: (404,)}), clock=clock2, gap=20.0, max_wait=4.0)
    chk2.submit([url])
    for f in list(chk2._first.values()):
        f.result()
    res2 = chk2.finish()
    chk2.close()
    assert res2["probes"][url]["too_soon"] and DL.tally(res2["probes"])["too_soon"] == 1


def test_unhurried_budget_covers_gap_and_second_try():
    b = DL.unhurried_budget(60, parallel=16, timeout_s=5, retry_gap_s=20)
    f = 4 * 5                                     # ⌈61/16⌉ tours de 5 s
    assert b >= 2 * f and b >= f + 2 * 20 and b >= 2 * f + 20
    assert DL.unhurried_budget(0, parallel=16, timeout_s=5, retry_gap_s=20) >= 40
