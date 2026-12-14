"""V2-111 — banc de qualification : un PASSAGE de bout en bout.

Pipeline RÉEL sur base réelle, IA bouchonnée (monde de `test_web_ahead`), API géo
simulées (`test_pipeline`), traducteur bouchonné, sites web sur faux serveur. Prouvé :
  1. passage complet : trois guides générés en séquence par `generate_guest_guide`,
     marqués `qualification_id` (posé avant toute publication), rapport produit (JSON du
     passage + fichier), coût compté = somme d'`api_costs` sur ses fiches ; AUCUNE
     écriture dans `guest_countries` ni `guest_country_events` ; aucun e-mail ; aucune
     commande (hors de tout compteur de guides vendus) ;
  2. un guide de qualification n'est JAMAIS source de copie : un achat simulé à 20 m
     GÉNÈRE (témoin : sans la marque, il aurait été recopié) ;
  3. la qualification génère même près d'un guide vendu récent (cache coupé pour SON
     processus, rétabli après) ;
  4. à blanc : aucun appel IA, aucune fiche, aucune ligne de passage ;
  5. plafond de coût : arrêt propre, verdict « non concluant », reprise au guide suivant
     sans refaire ni repayer un guide terminé ; reprise après interruption ;
  6. retenue V2-107 éteinte → passage refusé ; lieux imposés pendant un passage
     inachevé → refus (sauf `--restart`).
"""
from __future__ import annotations

import collections
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/
sys.path.insert(0, str(ROOT / "ops"))

from api import guest_guides, guest_hold, qualify, repo  # noqa: E402
from api import qualify_checks as QC  # noqa: E402
from enrich import db as edb  # noqa: E402
from enrich import pipeline, translate  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_pipeline import PROP_LAT, PROP_LON  # noqa: E402
from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_web_ahead import CATS, FakeAI, _wipe  # noqa: E402

# Trois lieux imposés, à ~330 m l'un de l'autre et du point des autres tests (aucun guide
# d'un autre test dans le rayon du cache de proximité).
SITES = [(PROP_LAT + 0.003 * (i + 1), PROP_LON, f"Essai {i + 1}") for i in range(3)]
SITES_ARG = ";".join(f"{a},{b},{c}" for a, b, c in SITES)


class Tr:
    """Traducteur bouchonné (toutes langues réussies)."""
    calls: collections.Counter = collections.Counter()

    def __init__(self, *_a, **_k):
        pass

    def translate(self, texts, *, target_lang, source_lang):
        Tr.calls[target_lang] += 1
        return ({k: f"[{target_lang}] {v}" for k, v in texts.items()},
                {"units": len(texts), "cost_cts": 0.01 * len(texts), "calls": 1})


def _web_ok():
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))


def _registry() -> tuple:
    with psycopg.connect(settings.db_dsn) as c:
        return (c.execute("SELECT * FROM guest_countries ORDER BY 1").fetchall(),
                c.execute("SELECT count(*), max(id) FROM guest_country_events").fetchone())


def _count(sql: str, *a) -> int:
    with psycopg.connect(settings.db_dsn) as c:
        return c.execute(sql, a).fetchone()[0]


def _cleanup_es_runs():
    with psycopg.connect(settings.db_dsn) as c:
        qids = [r[0] for r in c.execute(
            "SELECT id FROM guest_qualifications WHERE country_code IN ('ES', 'QX')")]
        if qids:
            c.execute("DELETE FROM properties WHERE qualification_id = ANY(%s)", (qids,))
            c.execute("DELETE FROM guest_qualifications WHERE id = ANY(%s)", (qids,))
        c.commit()


@pytest.fixture()
def world(http_client, monkeypatch, tmp_path):  # noqa: F811
    """Faux fournisseur : pipeline réel câblé sur l'IA bouchonnée et les API géo
    simulées ; retenue V2-107 active ; tout envoi d'e-mail noté."""
    _wipe()
    _cleanup_es_runs()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(translate, "ClaudeTranslator", Tr)
    monkeypatch.setattr(settings, "guest_hold_on", ("web", "translate"))
    monkeypatch.setattr(settings, "shisha_enabled", False)
    ai = FakeAI()
    real_run = pipeline.run
    runs: list[str] = []

    def run(pid, **kw):
        if kw.get("only_categories") is None:
            kw["only_categories"] = CATS
        kw["http_client"], kw["anthropic_client"] = http_client, ai
        runs.append(kw.get("trigger"))
        return real_run(pid, **kw)
    monkeypatch.setattr(pipeline, "run", run)
    sent: list = []
    monkeypatch.setattr(guest_guides, "_send_bg_safe", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(guest_guides, "alert_web_failures",
                        lambda *a, **k: sent.append(("ops", a)))
    monkeypatch.setattr(guest_hold, "_send_safe", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(guest_hold, "_ops_send", lambda *a, **k: sent.append(a))
    yield SimpleNamespace(ai=ai, runs=runs, sent=sent, report_dir=tmp_path)
    _cleanup_es_runs()
    _wipe()


def _run(world, **kw):
    kw.setdefault("sites_arg", SITES_ARG)
    with _web_ok() as wc:
        return qualify.run("ES", web_client=wc, report_dir=world.report_dir,
                           sleep=lambda s: None, **kw)


# ── 1. Passage complet ───────────────────────────────────────────────────────

def test_full_run_three_guides_report_cost_no_registry_no_email(world):
    before = _registry()
    rep = _run(world)

    assert [s["label"] for s in rep["sites"]] == ["Essai 1", "Essai 2", "Essai 3"]
    assert all(s["state"] == "done" and s["property_id"] for s in rep["sites"])
    assert world.runs.count("guest") == 3            # trois générations, en séquence
    pids = [s["property_id"] for s in rep["sites"]]
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        props = c.execute("SELECT id::text, qualification_id::text, guest_stage, status, "
                          "guest_guide, cloned_from FROM properties WHERE id = ANY(%s)",
                          (pids,)).fetchall()
        costs = c.execute("SELECT coalesce(sum(cost_cts), 0) FROM api_costs "
                          "WHERE property_id = ANY(%s::uuid[])", (pids,)).fetchone()
        row = c.execute("SELECT * FROM guest_qualifications WHERE id = %s",
                        (rep["qualification_id"],)).fetchone()
    assert {p["qualification_id"] for p in props} == {rep["qualification_id"]}
    assert all(p["guest_guide"] and p["cloned_from"] is None for p in props)
    # Coût compté, au centime, depuis api_costs.
    total = round(float(costs["coalesce"]), 2)
    assert total > 0 and rep["cost_cts"] == total == float(row["cost_cts"])
    assert sum(s["cost_cts"] for s in rep["sites"]) == pytest.approx(total, abs=0.02)
    # Rapport : JSON du passage + fichier lisible + verdict.
    assert row["state"] == "done" and row["verdict"] == rep["verdict"]
    assert row["report"]["qualification_id"] == rep["qualification_id"]
    assert row["prompt_versions"]["model"] == settings.anthropic_model
    path = Path(rep["report_path"])
    assert path.parent == world.report_dir and path.name.startswith("ES-")
    md = path.read_text(encoding="utf-8")
    for needle in ("# Qualification — Espagne (ES)", "Verdict des contrôles automatiques",
                   "Essai 1", "| Contrôle |", "Numéros d'urgence", "Coût total",
                   "partie B", "registre des pays"):
        assert needle in md, needle
    keys = {r["key"] for r in rep["sites"][0]["results"]}
    assert {"technical", "essentials", "distance", "phones", "websites", "names",
            "place", "languages", "emergency"} <= keys
    # Les sites web ont été relevés sur le faux serveur (200) : jamais en erreur.
    web = next(r for r in rep["sites"][0]["results"] if r["key"] == "websites")
    assert web["status"] in (QC.GREEN, QC.NM)
    # Registre intact, aucun e-mail, aucune commande.
    assert _registry() == before
    assert world.sent == []
    assert _count("SELECT count(*) FROM guest_guide_orders WHERE property_id = "
                  "ANY(%s::uuid[])", pids) == 0
    # Le cache de proximité est rétabli après le passage.
    assert settings.guest_cache_max_age_days > 0


# ── 2. Jamais source de copie ────────────────────────────────────────────────

def test_qualification_guide_is_never_a_copy_source(world):
    rep = _run(world)
    pid = rep["sites"][0]["property_id"]
    lat, lon = SITES[0][0] + 0.00018, SITES[0][1]                 # ~20 m
    with edb.connect() as c:
        src = repo.find_recent_guest_guide_near(c, lat, lon, settings.guest_cache_radius_m,
                                                settings.guest_cache_max_age_days,
                                                country_code="ES")
        assert src is None
        # Témoin : sans la marque, ce même guide AURAIT été recopié.
        c.execute("UPDATE properties SET qualification_id = NULL WHERE id = %s", (pid,))
        src = repo.find_recent_guest_guide_near(c, lat, lon, settings.guest_cache_radius_m,
                                                settings.guest_cache_max_age_days,
                                                country_code="ES")
        assert src is not None and str(src["id"]) == pid
        c.rollback()
    # Achat simulé à 20 m, par le chemin réel : une GÉNÉRATION, pas une copie.
    res = guest_guides.generate_guest_guide(city="Achat", country_code="ES", lat=lat,
                                            lon=lon, enforce_limits=False)
    try:
        assert res["cached"] is False
        assert str(res["property"]["id"]) != pid
    finally:
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("DELETE FROM properties WHERE id = %s", (str(res["property"]["id"]),))
            c.commit()


def test_qualification_generates_even_next_to_a_recent_sold_guide(world):
    """Un guide vendu récent à 20 m du premier lieu : la qualification GÉNÈRE quand même
    (elle ne mesure pas une copie), sans toucher au cache des acheteurs."""
    lat, lon = SITES[0][0] - 0.00018, SITES[0][1]
    sold = guest_guides.generate_guest_guide(city="Vendu", country_code="ES", lat=lat,
                                             lon=lon, enforce_limits=False)
    sold_id = str(sold["property"]["id"])
    try:
        rep = _run(world)
        first = rep["sites"][0]
        assert first["state"] == "done" and first["property_id"] != sold_id
        assert not first["error"]
        with psycopg.connect(settings.db_dsn) as c:
            assert c.execute("SELECT cloned_from FROM properties WHERE id = %s",
                             (first["property_id"],)).fetchone()[0] is None
    finally:
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("DELETE FROM properties WHERE id = %s", (sold_id,))
            c.commit()


# ── 3. À blanc ───────────────────────────────────────────────────────────────

def _grid_loader(cells):
    def load(cc, release, rescan):
        return {"country": cc, "release": "2026-11-18.0", "cell_deg": 0.05,
                "bbox": [0, 0, 1, 1], "cells": cells, "places": 10, "lodging": 5,
                "scan": {"seconds": 1.0, "peak_rss_mb": 50.0}, "from_cache": True}
    return load


def test_dry_run_no_ai_no_property_no_run_row(world):
    from tests.test_qualify_sites import CELLS
    snap = (_count("SELECT count(*) FROM properties"),
            _count("SELECT count(*) FROM guest_qualifications"),
            _count("SELECT count(*) FROM api_costs"))
    p = qualify.plan("ES", scan_loader=_grid_loader(CELLS))
    assert [s["label"] for s in p["sites"]] == ["Capitale", "Plage", "Hameau"]
    assert p["conclusive"] is True and p["cost_max_cts"] > 0 and p["duration_s"] > 0
    assert p["data_versions"]["overture_release"] == "2026-11-18.0"
    p2 = qualify.plan("ES", sites_arg=SITES_ARG)
    assert [s["label"] for s in p2["sites"]] == ["Essai 1", "Essai 2", "Essai 3"]
    assert world.ai.messages.creates == collections.Counter()
    assert world.runs == []
    assert (_count("SELECT count(*) FROM properties"),
            _count("SELECT count(*) FROM guest_qualifications"),
            _count("SELECT count(*) FROM api_costs")) == snap


def test_dry_run_single_zone_says_not_conclusive(world):
    from tests.test_qualify_sites import CAPITAL
    p = qualify.plan("ES", scan_loader=_grid_loader([CAPITAL]))
    assert len(p["sites"]) == 1 and p["conclusive"] is False


def test_cli_dry_run_prints_sites_and_estimates(world, capsys, monkeypatch):
    import qualify_country
    monkeypatch.setattr(qualify, "_default_scan_loader",
                        _grid_loader(__import__("tests.test_qualify_sites",
                                                fromlist=["CELLS"]).CELLS))
    assert qualify_country.main(["ES"]) == 0
    out = capsys.readouterr().out
    assert "À BLANC" in out and "grande ville — Capitale" in out
    assert "pourquoi :" in out and "Coût estimé" in out and "--run" in out
    # V2-117 : médiane, et la phrase sur la mémoire de secteur.
    assert "médiane" in out and "dépend de ce qui est déjà en mémoire" in out


# ── 4. Plafond, reprise ──────────────────────────────────────────────────────

class FakeGenerate:
    """Générateur rapide : une fiche voyageur publiée, un job `guest`, un coût. Peut
    s'interrompre (KeyboardInterrupt : un processus tué) au N-ième appel."""

    def __init__(self, cost: float = 100.0, interrupt_at: int | None = None):
        self.calls: list[str] = []
        self.cost, self.interrupt_at = cost, interrupt_at

    def __call__(self, *, city, country_code, lat, lon, on_property, **_kw):
        self.calls.append(city)
        with edb.connect() as c:
            prop = repo.create_guest_property(c, name=f"Guide — {city}", city=city,
                                              country_code=country_code, lat=lat, lon=lon)
            pid = str(prop["id"])
            c.commit()
        on_property(pid)
        with edb.connect() as c:
            c.execute("INSERT INTO api_costs (property_id, provider, operation, cost_cts) "
                      "VALUES (%s, 'anthropic', 'enrich', %s)", (pid, self.cost))
            if self.interrupt_at == len(self.calls):
                c.commit()
                raise KeyboardInterrupt
            c.execute("INSERT INTO enrichment_jobs (property_id, trigger, status, steps) "
                      "VALUES (%s, 'guest', 'done', '{\"place\": {\"ok\": true}}')", (pid,))
            edb.publish_property(c, pid, "complete")
            c.commit()
        return {"property": prop, "cached": False, "summary": {}, "held": False}


def _site_states(qid) -> list[tuple]:
    with psycopg.connect(settings.db_dsn) as c:
        return c.execute("SELECT ord, state, finished_at FROM guest_qualification_sites "
                         "WHERE qualification_id = %s ORDER BY ord", (qid,)).fetchall()


def test_cost_cap_stops_cleanly_then_resumes_without_redoing(world):
    gen = FakeGenerate(cost=100.0)
    rep = _run(world, generate=gen, max_cost_cts=50)
    assert gen.calls == ["Essai 1"]
    assert rep["stopped"] and rep["verdict"] == "non_concluant"
    assert rep["cost_cts"] == 100.0 and "plafond" in rep["markdown"]
    qid = rep["qualification_id"]
    first = _site_states(qid)
    assert [s[1] for s in first] == ["done", "pending", "pending"]
    with psycopg.connect(settings.db_dsn) as c:
        assert c.execute("SELECT state FROM guest_qualifications WHERE id = %s",
                         (qid,)).fetchone()[0] == "stopped"
    # À blanc : la reprise est annoncée, rien n'est créé.
    p = qualify.plan("ES")
    assert p["resume"] == qid and p["todo"] == 2 and p["spent_cts"] == 100.0
    # Reprise, plafond relevé : les DEUX suivants seulement ; le premier n'est ni refait
    # ni repayé.
    rep2 = _run(world, generate=gen, max_cost_cts=1000, sites_arg=None)
    assert gen.calls == ["Essai 1", "Essai 2", "Essai 3"]
    assert rep2["qualification_id"] == qid and not rep2["stopped"]
    assert rep2["cost_cts"] == 300.0
    after = _site_states(qid)
    assert after[0] == first[0] and [s[1] for s in after] == ["done"] * 3
    assert rep2["verdict"] in ("vert", "orange", "rouge")


def test_resume_after_interruption_redoes_only_the_interrupted_guide(world):
    gen = FakeGenerate(cost=10.0, interrupt_at=2)
    with pytest.raises(KeyboardInterrupt):
        _run(world, generate=gen)
    with psycopg.connect(settings.db_dsn) as c:
        qid, state = c.execute("SELECT id::text, state FROM guest_qualifications WHERE "
                               "country_code = 'ES' ORDER BY started_at DESC LIMIT 1"
                               ).fetchone()
    assert state == "running"
    assert [s[1] for s in _site_states(qid)] == ["done", "generating", "pending"]
    first = _site_states(qid)[0]
    gen.interrupt_at = None
    rep = _run(world, generate=gen, sites_arg=None)
    assert gen.calls == ["Essai 1", "Essai 2", "Essai 2", "Essai 3"]
    assert _site_states(qid)[0] == first
    # Le guide interrompu a été payé : son coût reste compté dans le passage.
    assert rep["cost_cts"] == 40.0


def test_refusals_hold_off_and_imposed_sites_during_pending_run(world, monkeypatch):
    monkeypatch.setattr(settings, "guest_hold_on", ())
    with pytest.raises(qualify.QualifyError, match="retenue"):
        _run(world, generate=FakeGenerate())
    monkeypatch.setattr(settings, "guest_hold_on", ("web", "translate"))
    gen = FakeGenerate(cost=100.0)
    _run(world, generate=gen, max_cost_cts=50)                  # passage inachevé
    with pytest.raises(qualify.QualifyError, match="--restart"):
        _run(world, generate=gen)
    rep = _run(world, generate=gen, restart=True, max_cost_cts=10_000)
    assert len(rep["sites"]) == 3 and not rep["stopped"]
    with psycopg.connect(settings.db_dsn) as c:
        states = [r[0] for r in c.execute(
            "SELECT state FROM guest_qualifications WHERE country_code = 'ES' "
            "ORDER BY started_at")]
    assert states == ["failed", "done"]


def test_last_runs_for_the_recette(world):
    gen = FakeGenerate(cost=5.0)
    rep = _run(world, generate=gen)
    with edb.connect() as c:
        rows = {r["country_code"]: r for r in qualify.last_runs(c)}
    assert rows["ES"]["verdict"] == rep["verdict"]
    assert float(rows["ES"]["cost_cts"]) == 15.0


def test_unique_ids(world):
    """Garde du nettoyage : chaque passage a son identifiant."""
    assert uuid.UUID(_run(world, generate=FakeGenerate(cost=1))["qualification_id"])
