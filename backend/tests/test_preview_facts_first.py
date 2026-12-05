"""V2-102a3 — l'aperçu n'attend plus les faits de secteur.

Même harnais que V2-102a2 (`tests/test_guest_preview_after.py`) : base réelle, API géo
simulées, IA bouchonnée déterministe qui enregistre chaque prompt. § 3 du brief :
   1. équivalence : aperçu éteint, puis guide de logement → ordre de lancement, appels,
      écritures et journal identiques quel que soit le réglage (`first` vide = 243ad62) ;
   2. aperçu allumé : `area_facts` soumise la première, les autres dans leur ordre ;
   3. réglages vides / 0 : retour exact à l'ordre de lancement et de passe de 243ad62 ;
   4. contenu de l'aperçu publié identique, ancien et nouvel ordre ;
   5. faits de secteur en échec ou en retard ;
   6. simulation du cas Southampton (5/12), avant / après ;
   +  l'appel des adresses réputées ne perd aucun fil.
"""
from __future__ import annotations

import collections
import json
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from enrich import claude_enrich, pipeline, translate, web_ahead  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_guest_preview import (CountingTranslator, _desc_lines,  # noqa: E402
                                      _guide, _judge_lines, _pois, _prop_row, _steps)
from tests.test_guest_preview_after import SERVICE, _gen  # noqa: E402
from tests.test_harvest_reorder import _UUID, _snapshot  # noqa: E402
from tests.test_web_ahead import _job, world  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    monkeypatch.setattr(settings, "shisha_enabled", False)
    monkeypatch.setattr(settings, "harvest_reorder", True)
    monkeypatch.setattr(settings, "guest_preview_after", SERVICE)
    monkeypatch.setattr(settings, "guest_preview_translate", "1")
    monkeypatch.setattr(settings, "guest_preview_area_facts", True)
    monkeypatch.setattr(translate, "ClaudeTranslator", CountingTranslator)
    CountingTranslator.sent = collections.Counter()


def _mode(monkeypatch, new: bool) -> None:
    """Nouveau comportement (défauts) ou celui de 243ad62 (réglages vides / 0)."""
    monkeypatch.setattr(settings, "web_ahead_first", ("area_facts",) if new else ())
    monkeypatch.setattr(settings, "guest_preview_facts_last", new)


def _launched(res) -> list[str]:
    return list(_job(res["job_id"])["steps"]["web_ahead"]["launched"])


def _pass_order(monkeypatch) -> list[str]:
    """Ordre des étapes de la passe (espion sur les fonctions, pas sur le journal)."""
    seen: list[str] = []
    for name, tag in (("_area_facts_step", "area_facts"), ("_describe_step", "describe"),
                      ("_judge_guest_pois", "judge")):
        real = getattr(pipeline, name)

        def spy(*a, _real=real, _tag=tag, **k):
            seen.append(_tag)
            return _real(*a, **k)
        monkeypatch.setattr(pipeline, name, spy)
    return seen


# ── Règle pure ───────────────────────────────────────────────────────────────

def test_launch_puts_first_ahead_and_keeps_the_rest():
    ahead = web_ahead.WebAhead(limit=2)
    names = ["area_facts", "food_delivery", "reputed_sorties", "markets", "babysitter"]
    gate = threading.Event()
    jobs = [(n, n, gate.wait) for n in names]
    try:
        got = ahead.launch(jobs, first=("area_facts",))
    finally:
        gate.set()
        ahead.close()
    rest = sorted(names, key=web_ahead._rank)
    assert got == ["area_facts"] + [n for n in rest if n != "area_facts"]
    # `first` vide : l'ordre d'avant, à l'identique.
    ahead = web_ahead.WebAhead(limit=2)
    try:
        assert ahead.launch([(n, n, lambda: None) for n in names]) == rest
    finally:
        ahead.close()


@pytest.mark.parametrize("prop,on", [
    ({"guest_guide": True}, True),
    ({"guest_guide": False}, False),
    ({"guest_guide": True, "demo": True}, False),
])
def test_first_only_when_a_preview_will_consume_the_facts(monkeypatch, prop, on):
    monkeypatch.setattr(settings, "guest_preview", True)
    monkeypatch.setattr(settings, "web_ahead_first", ("area_facts",))

    def first(reputed=True, had_pois=False):
        return pipeline.web_ahead_first(prop, reputed=reputed, had_pois=had_pois)
    assert first() == (("area_facts",) if on else ())
    # Hors condition du réordre (donc pas d'aperçu) : ordre d'avant.
    assert first(reputed=False) == () and first(had_pois=True) == ()
    monkeypatch.setattr(settings, "harvest_reorder", False)
    assert first() == ()
    monkeypatch.setattr(settings, "harvest_reorder", True)
    monkeypatch.setattr(settings, "guest_preview", False)
    assert first() == ()
    monkeypatch.setattr(settings, "guest_preview", True)
    monkeypatch.setattr(settings, "guest_preview_area_facts", False)
    assert first() == ()


# ── 1. Équivalence : aperçu éteint, guide de logement ────────────────────────

@pytest.mark.parametrize("preview,guest", [(False, True), (True, False)])
def test_no_preview_or_owner_guide_unchanged(world, monkeypatch, preview, guest):
    out = {}
    for new in (False, True):
        _mode(monkeypatch, new)
        pid, res, ai = _gen(world, monkeypatch, preview=preview, guest=guest,
                            world_name="partage", delay=0.6)
        out[new] = (_launched(res), _snapshot(pid, res["job_id"], ai))
    assert out[True][0] == out[False][0]
    assert out[True][0].index("area_facts") > 0       # ordre d'avant : pas en tête
    for key in ("pois", "facts", "picks", "costs", "steps", "prompts", "describe"):
        assert out[True][1][key] == out[False][1][key], key


# ── 2 & 3. Aperçu allumé : en tête ; réglages vides : ordre de 243ad62 ────────

def test_preview_on_area_facts_first_others_keep_order(world, monkeypatch):
    launched, passes = {}, {}
    seen = _pass_order(monkeypatch)
    for new in (False, True):
        _mode(monkeypatch, new)
        seen.clear()
        _pid, res, _ai = _gen(world, monkeypatch, delay=1.5)
        launched[new] = _launched(res)
        passes[new] = seen[:3]                   # la passe de l'aperçu vient d'abord
        assert _steps(res)["preview"]["applied"] is True
    assert launched[True][0] == "area_facts"
    assert launched[False][0] != "area_facts"
    assert [n for n in launched[True] if n != "area_facts"] == \
        [n for n in launched[False] if n != "area_facts"]
    assert sorted(launched[True]) == sorted(launched[False])
    assert passes[False] == ["area_facts", "describe", "judge"]       # 243ad62
    assert passes[True] == ["describe", "judge", "area_facts"]


# ── 4. Contenu de l'aperçu publié identique ──────────────────────────────────

_PV_KEYS = ("categories", "pending", "pending_facts", "described", "judged", "approved",
            "rejected", "area_fact_ids", "zone_hint", "later", "service_rules_after")


def _preview_state(world, monkeypatch, new: bool, world_name: str) -> dict:
    """Ce que l'aperçu publié montre, lu AU MOMENT de la publication (étape preview)."""
    _mode(monkeypatch, new)
    box: dict = {}
    real = pipeline.db.publish_property

    def spy(conn, property_id, stage, *a, **k):
        if stage == "preview":
            # Même connexion : ce que la publication rend visible.
            box["pois"] = sorted(
                (r["source_ref"] or r["name"], r["category_code"], r["status"],
                 r["description_md"])
                for r in conn.cursor(row_factory=dict_row).execute(
                    "SELECT source_ref, name, category_code, status, description_md "
                    "FROM pois WHERE property_id = %s", (property_id,)))
            ids = conn.cursor(row_factory=dict_row).execute(
                "SELECT area_fact_ids FROM properties WHERE id = %s",
                (property_id,)).fetchone()["area_fact_ids"] or {}
            box["facts"] = sorted(ids)               # types de faits publiés
        return real(conn, property_id, stage, *a, **k)
    monkeypatch.setattr(pipeline.db, "publish_property", spy)
    pid, res, ai = _gen(world, monkeypatch, world_name=world_name, delay=1.5)
    monkeypatch.setattr(pipeline.db, "publish_property", real)
    pv = _steps(res)["preview"]
    assert pv["applied"] is True
    return {"at_publish": box, "pv": {k: pv.get(k) for k in _PV_KEYS},
            "guide": _guide(pid, res["job_id"], ai),
            "costs": _snapshot(pid, res["job_id"], ai)["costs"],
            "judge": sorted(line for _i, line in _judge_lines(ai)),
            "describe": sorted(_desc_lines(ai)),
            # Verdicts finaux (statut + motif du juge), sans l'identifiant de ligne.
            "pois": sorted(_UUID.sub("<uuid>", json.dumps(
                {k: v for k, v in p.items() if k != "id"}, sort_keys=True, default=str))
                for p in _pois(pid))}


@pytest.mark.parametrize("world_name", ["v2-102a", "partage", "laverie"])
def test_published_preview_same_content_old_and_new_order(world, monkeypatch,
                                                          world_name):
    old = _preview_state(world, monkeypatch, False, world_name)
    new = _preview_state(world, monkeypatch, True, world_name)
    assert new["at_publish"]["pois"] and new["at_publish"]["facts"]
    for key in ("pv", "guide", "costs", "judge", "describe"):
        assert new[key] == old[key], key
    # Mêmes fiches, mêmes descriptions, mêmes verdicts au moment de la publication ;
    # faits : mêmes types (les identifiants de ligne changent d'une génération à l'autre).
    assert new["at_publish"] == old["at_publish"]
    assert new["pv"]["area_fact_ids"] == old["pv"]["area_fact_ids"]
    assert new["pois"] == old["pois"]


def test_preview_journal_area_facts_measures(world, monkeypatch):
    _mode(monkeypatch, True)
    _pid, res, _ai = _gen(world, monkeypatch, delay=1.5)
    pv = _steps(res)["preview"]
    for key in ("area_facts_s", "area_facts_call_s", "area_facts_done_s",
                "area_facts_wait_s"):
        assert isinstance(pv[key], float), key
    assert pv["area_facts_done_s"] <= pv["at_s"]
    assert 0 <= pv["area_facts_wait_s"] <= pv["area_facts_s"]


# ── 5. Faits de secteur en échec ou en retard ────────────────────────────────

def _slow_or_failing_area_facts(monkeypatch, *, sleep: float = 0.0, fail: bool = False):
    real = claude_enrich.fetch_area_facts

    def fake(*a, **k):
        time.sleep(sleep)
        if fail:
            raise ValueError("Réponse IA incomplète, clés manquantes (test)")
        return real(*a, **k)
    monkeypatch.setattr(claude_enrich, "fetch_area_facts", fake)


@pytest.mark.parametrize("new", [False, True])
def test_area_facts_failure_fails_the_job_as_before(world, monkeypatch, new):
    """243ad62 : 4a n'est pas best-effort — son échec fait échouer le job, aucun aperçu
    publié (le guide reste brouillon). Inchangé. Différence assumée et mesurée : dans le
    nouvel ordre, descriptions et juge de l'aperçu ont déjà tourné (et sont payés)."""
    _mode(monkeypatch, new)
    _slow_or_failing_area_facts(monkeypatch, fail=True)
    box: list = []
    with pytest.raises(ValueError):
        _gen(world, monkeypatch, delay=1.5, pre=box.append)
    row = _prop_row(box[0])
    assert (row["status"], row["guest_stage"]) == ("draft", None)
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        job = c.execute("SELECT id, status, error FROM enrichment_jobs WHERE "
                        "property_id = %s AND trigger = 'guest'", (box[0],)).fetchone()
        ops = {r["operation"] for r in c.execute(
            "SELECT operation FROM api_costs WHERE job_id = %s", (job["id"],))}
    assert job["status"] == "failed" and "ValueError" in job["error"]
    assert ("judge" in ops) is new and ("describe_pois" in ops) is new


def test_area_facts_late_preview_waits_then_publishes(world, monkeypatch):
    """Faits en retard (appel plus long que descriptions + juge) : la passe les attend
    après le juge, puis publie — avec les faits, comme à 243ad62."""
    _mode(monkeypatch, True)
    _slow_or_failing_area_facts(monkeypatch, sleep=1.0)
    pid, res, _ai = _gen(world, monkeypatch, delay=2.5)
    pv = _steps(res)["preview"]
    assert pv["applied"] is True and pv["area_fact_ids"]
    assert pv["area_facts_wait_s"] > 0
    assert _prop_row(pid)["guest_stage"] == "complete"


# ── + L'appel des adresses réputées ne perd aucun fil ────────────────────────

@pytest.mark.parametrize("limit", [2, 4])
def test_reputed_call_starts_immediately(world, monkeypatch, limit):
    _mode(monkeypatch, True)
    monkeypatch.setattr(settings, "web_parallel", limit)
    _pid, res, ai = _gen(world, monkeypatch, delay=1.0)
    launched = _launched(res)
    assert launched[:2] == ["area_facts", "reputed_sorties"]
    spans = ai.messages.spans
    rep_start = min(s for n, s, _e in spans if n == "reputed_sorties")
    af_start = min(s for n, s, _e in spans if n == "area_facts")
    assert abs(rep_start - af_start) < 0.3          # parties ensemble, sans attente


# ── 6. Simulation du cas réel (Southampton, 5/12) ────────────────────────────

SCALE = 0.01          # 1 s simulée = 10 ms
# Durées des collectes : `area_facts` 7,05 s (mesurée) ; les autres choisies pour que,
# dans l'ordre de 243ad62, `area_facts` parte à ~70 s et rende à ~77 s — l'attente
# mesurée en production (début 44,71 s + attente 32,36 s).
SOUTHAMPTON = {"reputed_sorties": 150, "markets": 60, "activities": 55, "estancos": 50,
               "rental_web": 20, "babysitter": 15, "food_delivery": 10,
               "area_facts": 7.05}


def _simulate(first: tuple, facts_last: bool, *, start=44.71, describe=9.37,
              judge=17.61) -> dict:
    ahead = web_ahead.WebAhead(limit=4)
    t0 = time.monotonic()

    def call(d):
        return lambda: time.sleep(d * SCALE)
    ahead.launch([(n, n, call(d)) for n, d in SOUTHAMPTON.items()], first=first)
    time.sleep(max(0.0, start * SCALE - (time.monotonic() - t0)))

    def facts():
        ahead.take("area_facts", "area_facts", lambda: None)
    if not facts_last:
        facts()
    time.sleep(describe * SCALE)
    time.sleep(judge * SCALE)
    if facts_last:
        facts()
    at = (time.monotonic() - t0) / SCALE
    done = (ahead.done_at("area_facts") - t0) / SCALE
    ahead.drain()
    return {"at_s": round(at, 1), "area_facts_done_s": round(done, 1),
            "launched": list(ahead.launched)}


def test_southampton_replay(capsys):
    before = _simulate((), False)
    after = _simulate(("area_facts",), True)
    with capsys.disabled():
        print(f"\n[simulation Southampton] publication avant {before['at_s']} s "
              f"(faits rendus à {before['area_facts_done_s']} s), après "
              f"{after['at_s']} s (faits rendus à {after['area_facts_done_s']} s)")
    assert before["launched"][-1] == "area_facts"
    assert after["launched"][:2] == ["area_facts", "reputed_sorties"]
    assert 100 <= before["at_s"] <= 110            # mesuré en production : 104,05 s
    assert 70 <= after["at_s"] <= 76               # 44,71 + 9,37 + 17,61 = 71,7 s
    assert after["area_facts_done_s"] < 10
