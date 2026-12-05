"""V2-102a2 — l'aperçu plus tôt : avant les catégories à règle de service.

Même harnais que V2-102a (`tests/test_guest_preview.py`) : base réelle, API géo simulées,
IA bouchonnée qui enregistre chaque prompt, traducteur bouchonné qui compte chaque
segment. Numérotation = § 3 du brief :
   1. guide complet inchangé : `CASAGUIDE_GUEST_PREVIEW_AFTER` vide (ordre V2-102a) puis
      par défaut → mêmes fiches hors verdicts, mêmes faits, mêmes picks, mêmes lignes
      `api_costs`, même ligne par fiche dans les prompts du juge et des descriptions ;
      sur trois jeux : celui de V2-102a, un lieu PARTAGÉ entre la laverie (règle de
      service) et la poste (autre catégorie avancée), une laverie gardée qui change le
      signal du juge de l'aperçu ;
   2. aperçu avant une règle de service lente ;
   3. catégorie liée à une catégorie à règle de service : hors de l'aperçu, à sa place ;
   4. aperçu éteint : le réglage n'a aucun effet (l'équivalence stricte avec `623caa3`
      a été prouvée en exécutant la base et cette version côte à côte — rapport) ;
   5. langue du client ;
   6. démonstration : jamais à l'étape `preview` ;
   7. reprise (et 4b) : résultat stable d'une graine de hachage à l'autre ;
   8. journal (ici) et recette (`test_recette.py`).
"""
from __future__ import annotations

import collections
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from enrich import db as edb  # noqa: E402
from enrich import judge, pipeline, translate  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_guest_preview import (PV_CATS, PV_ELEMENTS,  # noqa: E402
                                      CountingTranslator, PvFake, _desc_lines, _guide,
                                      _judge_lines, _node, _poi_tr_spy, _pois,
                                      _prop_row, _steps, _zone_spy)
from tests.test_harvest_reorder import _client, _snapshot  # noqa: E402
from tests.test_web_ahead import _job, _prop, _wipe, world  # noqa: E402,F401

SERVICE = ("rental", "taxi", "laundry")

# Lieu PARTAGÉ entre une catégorie à règle de service (laverie) et une autre catégorie
# avancée (poste) : la poste suit la laverie après l'aperçu.
SHARED = PV_ELEMENTS + [_node(409, 37.9340, -0.7540, name="Correos Lavandería Zenia",
                              shop="laundry", amenity="post_office")]
# Laverie CONTACTABLE (gardée par la règle de service) : seule de sa catégorie, c'est le
# commerce du quotidien le plus proche (9 min) — à l'aperçu de V2-102a, elle fixait le
# signal du juge ; ici elle arrive après.
LAUNDRY = [e for e in PV_ELEMENTS if e["id"] != 404] + [
    _node(404, 37.9325, -0.7525, name="Lavandería Sol", shop="laundry",
          phone="+34 966 404 404")]
WORLDS = {"v2-102a": (PV_ELEMENTS, PV_CATS),
          "partage": (SHARED, PV_CATS | {"post_office"}),
          "laverie": (LAUNDRY, PV_CATS)}


class SvcFake(PvFake):
    """+ : état de la base au DÉBUT du premier appel des règles de service."""

    def __init__(self, *, on_service_start=None, **kw):
        super().__init__(**kw)
        self.on_service_start = on_service_start
        self.service_start_state = None

    def create(self, *, model, max_tokens, messages, tools=None, **kwargs):
        if ("QUALIFIES des lieux" in messages[0]["content"]
                and self.on_service_start is not None
                and self.service_start_state is None):
            self.service_start_state = self.on_service_start()
        return super().create(model=model, max_tokens=max_tokens, messages=messages,
                              tools=tools, **kwargs)


class SvcAI:
    def __init__(self, **kw):
        from tests.test_harvest_reorder import _reputed_places
        kw.setdefault("reputed_places", _reputed_places())
        self.messages = SvcFake(**kw)


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    monkeypatch.setattr(settings, "shisha_enabled", False)
    monkeypatch.setattr(settings, "harvest_reorder", True)
    monkeypatch.setattr(settings, "guest_preview_after", SERVICE)
    monkeypatch.setattr(settings, "guest_preview_translate", "1")
    monkeypatch.setattr(translate, "ClaudeTranslator", CountingTranslator)
    CountingTranslator.sent = collections.Counter()


def _gen(world, monkeypatch, *, after=SERVICE, world_name="v2-102a", preview=True,
         guest=True, finish=False, translate_preview=False, lang=None, pre=None,
         ai_kw=None, delay=1.5):
    """Une génération (pipeline seul ; `finish` = traduction de fin comme
    `generate_guest_guide`)."""
    _wipe()
    monkeypatch.setattr(settings, "guest_preview", preview)
    monkeypatch.setattr(settings, "guest_preview_after", tuple(after))
    elements, cats = WORLDS[world_name]
    pid = _prop(world, guest)
    if pre:
        pre(pid)
    ai = SvcAI(**({"delays": {"reputed_sorties": delay}} | (ai_kw or {})))
    with _client(elements) as http:
        res = pipeline.run(pid, use_claude=True, trigger="guest" if guest else "initial",
                           only_categories=cats, http_client=http, anthropic_client=ai,
                           translate_preview=translate_preview, preview_lang=lang)
    if finish and guest:
        translate.run(pid, translator=CountingTranslator())
    return pid, res, ai


# ── 0. Règle pure ────────────────────────────────────────────────────────────

def test_preview_after_takes_service_categories_and_their_links():
    a, b = {"source": "osm", "source_ref": "node/1"}, {"source": "osm", "source_ref": "n/2"}
    shared = {"source": "osm", "source_ref": "node/9"}
    wanted = [{"code": c} for c in ("beach", "laundry", "post_office", "atm", "rental",
                                    "restaurant")]
    grouped = {"laundry": [shared], "post_office": [shared, a],
               "atm": [dict(a)],                       # rebond : atm ↔ poste (référence)
               "rental": [b], "beach": [{"source": "osm", "source_ref": "n/3"}]}
    note = {"applied": True,
            "advanced": ["beach", "laundry", "post_office", "atm", "rental"]}
    out = pipeline.preview_after(wanted, grouped, note, ("rental", "taxi", "laundry"))
    assert [o["category"] for o in out] == ["laundry", "post_office", "atm", "rental"]
    reasons = {o["category"]: o["reason"] for o in out}
    assert reasons["laundry"] == reasons["rental"] == "règle de service"
    assert reasons["post_office"].startswith("partage avec laundry")
    assert reasons["atm"].startswith("partage avec post_office")
    assert pipeline.preview_after(wanted, grouped, note, ()) == []
    assert pipeline.preview_after(wanted, grouped, {"applied": False}, SERVICE) == []


# ── 1. Guide complet inchangé (bloquant) ─────────────────────────────────────

@pytest.mark.parametrize("world_name", list(WORLDS))
def test_complete_guide_same_whatever_the_setting(world, monkeypatch, world_name):
    out = {}
    for after in ((), SERVICE):
        pid, res, ai = _gen(world, monkeypatch, after=after, world_name=world_name)
        snap = _snapshot(pid, res["job_id"], ai)
        out[after] = {"guide": _guide(pid, res["job_id"], ai), "costs": snap["costs"],
                      "judge": sorted(line for _i, line in _judge_lines(ai)),
                      "describe": sorted(_desc_lines(ai)), "pois": _pois(pid),
                      "preview": _steps(res)["preview"]}
    before, now = out[()], out[SERVICE]
    for key in ("guide", "costs", "judge", "describe"):
        assert now[key] == before[key], key
    assert now["preview"]["applied"] and before["preview"]["applied"]
    assert all(p["status"] != "suggested" for p in now["pois"])
    # Le réglage a bien changé l'aperçu (sinon le test ne prouverait rien).
    assert set(now["preview"]["service_rules_after"]) >= {"laundry", "rental"}
    assert "service_rules_after" not in before["preview"]


# ── 2. Aperçu avant une règle de service lente ───────────────────────────────

def test_preview_published_before_slow_service_rule(world, monkeypatch):
    box: list = []

    def state():
        with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
            prop = c.execute("SELECT status, guest_stage FROM properties WHERE id = %s",
                             (box[0],)).fetchone()
            served = {r["category_code"] for r in c.execute(
                "SELECT category_code FROM pois WHERE property_id = %s AND status IN "
                "('approved', 'edited')", (box[0],))}
        return prop, served
    pid, res, ai = _gen(world, monkeypatch, pre=box.append,
                        ai_kw={"service_delay": 0.8, "on_service_start": state})
    prop, served = ai.messages.service_start_state
    assert (prop["status"], prop["guest_stage"]) == ("published", "preview")
    pv = _steps(res)["preview"]
    assert pv["applied"] is True
    assert not set(pv["categories"]) & set(settings.service_rule_categories)
    assert not served & set(settings.service_rule_categories)
    assert {"laundry", "rental"} <= set(pv["pending"])
    assert pv["service_rules_after"] == ["laundry", "rental"]
    assert pv["later"]["laundry"] == pv["later"]["rental"] == \
        "après l'aperçu (règle de service)"
    # La règle de service a bien tourné (lente), après la publication ; fin complète.
    assert any(name == "service_rules" for name, _t0, _t1 in ai.messages.spans)
    assert _prop_row(pid)["guest_stage"] == "complete"


# ── 3. Lien respecté ─────────────────────────────────────────────────────────

def test_linked_category_follows_the_service_category(world, monkeypatch):
    seen: list[str] = []
    real = edb.existing_pois_for_dedup

    def spy(conn, property_id, code):
        seen.append(code)
        return real(conn, property_id, code)
    monkeypatch.setattr(edb, "existing_pois_for_dedup", spy)
    _pid, res, _ai = _gen(world, monkeypatch, world_name="partage")
    pv = _steps(res)["preview"]
    assert "post_office" not in pv["categories"] and "post_office" in pv["pending"]
    assert pv["service_rules_after"] == ["laundry", "post_office", "rental"]
    assert pv["later"]["post_office"].startswith(
        "après l'aperçu (partage avec laundry (osm:")
    # Ordre de traitement : avancées sans elles, puis elles dans l'ordre de `wanted`
    # (la poste garde sa place relative derrière la laverie), puis les retenues.
    reordered = _job(res["job_id"])["steps"]["web_ahead"]["reordered"]
    advanced = reordered["advanced"]
    first = [c for c in advanced if c not in pv["service_rules_after"]]
    harvest = [c for c in seen if c in set(advanced)]
    assert harvest == first + [c for c in pv["service_rules_after"] if c in harvest]


# ── 4. Aperçu éteint : le réglage n'a aucun effet ────────────────────────────

@pytest.mark.parametrize("guest", [True, False])
def test_preview_off_ignores_the_setting(world, monkeypatch, guest):
    snaps = {}
    for after in ((), SERVICE):
        pid, res, ai = _gen(world, monkeypatch, after=after, preview=False, guest=guest,
                            world_name="partage", delay=0.6)
        snaps[after] = _snapshot(pid, res["job_id"], ai)
        assert "preview" not in _steps(res)
    for key in ("pois", "facts", "picks", "costs", "steps", "prompts", "describe"):
        assert snaps[()][key] == snaps[SERVICE][key], key


# ── 5. Langue du client ──────────────────────────────────────────────────────

def _registry_targets() -> list[str]:
    with edb.connect() as c:
        return [l for l in edb.published_language_codes(c) if l != "fr"]


def test_client_language_first_then_the_others_once(world, monkeypatch):
    targets = _registry_targets()
    assert "en" in targets and len(targets) >= 2
    tr = _poi_tr_spy(monkeypatch)
    pid, res, _ai = _gen(world, monkeypatch, translate_preview=True, lang="en")
    pv = _steps(res)["preview"]
    assert pv["translate_langs"] == ["en"] and pv["translated"] > 0
    assert pv["translate_s"] is not None
    assert _prop_row(pid)["published_langs"] == ["en"]        # pendant l'aperçu
    assert {lang for (_o, _r, lang) in tr} == {"en"}
    translate.run(pid, translator=CountingTranslator())       # la fin (orchestrateur)
    assert sorted(_prop_row(pid)["published_langs"]) == sorted(targets)
    assert max(tr.values()) == 1                              # jamais deux fois
    assert max(CountingTranslator.sent.values()) == 1
    assert {lang for (_o, _r, lang) in tr} == set(targets)


def test_published_langs_same_as_v2_102a(world, monkeypatch):
    """`published_langs` final : identique en mode `all` (V2-102a) et langue du client."""
    final = {}
    for mode, lang in (("all", None), ("1", "es")):
        monkeypatch.setattr(settings, "guest_preview_translate", mode)
        pid, res, _ai = _gen(world, monkeypatch, translate_preview=True, lang=lang,
                             finish=True)
        final[mode] = sorted(_prop_row(pid)["published_langs"])
        langs = _steps(res)["preview"]["translate_langs"]
        assert langs == (["es"] if lang else _registry_targets())
    assert final["1"] == final["all"] == sorted(_registry_targets())


def test_client_language_is_source_language(world, monkeypatch):
    pid, res, _ai = _gen(world, monkeypatch, translate_preview=True, lang="fr")
    pv = _steps(res)["preview"]
    assert pv["translated"] == 0 and pv["translate_deferred"].startswith(
        "langue du client = langue source")
    with psycopg.connect(settings.db_dsn) as c:
        n = c.execute("SELECT count(*) FROM enrichment_jobs WHERE property_id = %s AND "
                      "trigger = 'translate'", (pid,)).fetchone()[0]
    assert n == 0 and not _prop_row(pid)["published_langs"]


@pytest.mark.parametrize("mode,lang", [("1", None), ("1", "xx"), ("all", "en")])
def test_unknown_language_or_all_translates_everything(world, monkeypatch, mode, lang):
    monkeypatch.setattr(settings, "guest_preview_translate", mode)
    _pid, res, _ai = _gen(world, monkeypatch, translate_preview=True, lang=lang)
    assert _steps(res)["preview"]["translate_langs"] == _registry_targets()


def test_translate_setting_zero(world, monkeypatch):
    monkeypatch.setattr(settings, "guest_preview_translate", "0")
    _pid, res, _ai = _gen(world, monkeypatch, translate_preview=True, lang="en")
    pv = _steps(res)["preview"]
    assert pv["translated"] == 0 and "=0" in pv["translate_deferred"]


def test_order_language_reaches_the_pipeline(monkeypatch):
    """La commande transmet sa langue (`guest_guide_orders.lang`) à la génération."""
    from api import guest_guides
    seen = {}

    def fake_run(property_id, **kw):
        seen.update(kw)
        raise RuntimeError("arrêt après l'appel (test)")
    monkeypatch.setattr(pipeline, "run_with_retries", fake_run)
    monkeypatch.setattr(guest_guides.repo, "find_recent_guest_guide_near",
                        lambda *a, **k: None)
    with pytest.raises(RuntimeError):
        guest_guides.generate_guest_guide(
            city="Orihuela Costa", country_code="ES", lat=37.93, lon=-0.75,
            email=f"{uuid.uuid4().hex}@pvtest.com", enforce_limits=False,
            guest_lang="es")
    assert seen["preview_lang"] == "es" and seen["translate_preview"] is True
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM properties WHERE guest_guide AND name = "
                  "'Guide — Orihuela Costa' AND status = 'draft' AND created_at > "
                  "now() - interval '1 minute'")
        c.commit()


# ── 6. Démonstration ─────────────────────────────────────────────────────────

def test_demo_guide_never_at_preview_stage(world, monkeypatch):
    box: list = []

    def mark_demo(pid):
        box.append(pid)
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("UPDATE properties SET demo = TRUE WHERE id = %s", (pid,))
            c.commit()

    def stage():
        return _prop_row(box[0])["guest_stage"]
    pid, res, ai = _gen(world, monkeypatch, pre=mark_demo,
                        ai_kw={"on_reputed_end": stage})
    assert ai.messages.reputed_end_state is None            # jamais publiée pendant
    pv = _steps(res)["preview"]
    assert pv == {"applied": False, "reason": "guide de démonstration"}
    assert "passes" not in _steps(res)["judge"]
    assert _prop_row(pid)["guest_stage"] == "complete"


# ── 7. Graine de hachage : reprise (`_retry_failed`) et descriptions (4b) ─────

_SEED_RUN = r"""
import json, sys, uuid
import psycopg
from psycopg.rows import dict_row
sys.path.insert(0, '.')
from enrich import pipeline
from enrich import db as edb
from enrich.settings import settings
from tests.test_guest_preview import PvAI
from tests.test_harvest_reorder import ELEMENTS, _clean, _client
from tests.test_web_ahead import _prop, _wipe
settings.web_parallel = 4
settings.shisha_enabled = False
kind = sys.argv[1]
_wipe()
oid = str(uuid.uuid4())
with psycopg.connect(settings.db_dsn) as c:
    c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'S')",
              (oid, oid + "@test.local"))
    c.commit()
try:
    pid = _prop(oid, kind == "retry")   # la reprise exige une position
    cats = {"restaurant", "sight", "family_activity", "supermarket", "pharmacy"}
    with _client(ELEMENTS) as http:
        if kind == "retry":
            with edb.connect() as c:
                job = edb.job_start(c, pid, "initial")
                c.commit()
            pipeline._retry_failed(pid, job, cats, 1, use_claude=True, http_client=http,
                                   anthropic_client=PvAI())
        else:
            pipeline.run(pid, use_claude=True, trigger="initial", only_categories=cats,
                         http_client=http, anthropic_client=PvAI())
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        rows = sorted(json.dumps(_clean({**r, "geom": None}), sort_keys=True,
                                 default=str)
                      for r in c.execute("SELECT * FROM pois WHERE property_id = %s",
                                         (pid,)))
    print("SNAP" + json.dumps(rows))
finally:
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()
    _wipe()
"""


def _seed_snapshot(kind: str, seed: int) -> list:
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONHASHSEED": str(seed)}
    out = subprocess.run([sys.executable, "-c", _SEED_RUN, kind], cwd=root, env=env,
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("SNAP")][-1]
    return json.loads(line[4:])


@pytest.mark.parametrize("kind", ["retry", "describe"])
def test_result_stable_across_hash_seeds(world, kind):
    """Un lieu PARTAGÉ entre deux catégories décrites (restaurant + site) : l'ordre de
    réécriture des catégories ne dépend plus de la graine de hachage (avant : `set`)."""
    snaps = {seed: _seed_snapshot(kind, seed) for seed in range(6)}
    assert snaps[0], "aucune fiche écrite"
    assert all(s == snaps[0] for s in snaps.values())


# ── 8. Journal ───────────────────────────────────────────────────────────────

def test_preview_journal_measures(world, monkeypatch):
    zones = _zone_spy(monkeypatch)
    pid, res, _ai = _gen(world, monkeypatch, translate_preview=True, lang="en",
                         world_name="laverie")
    steps = _steps(res)
    pv = steps["preview"]
    for key in ("started_s", "area_facts_s", "describe_s", "judge_s", "translate_s",
                "reputed_done_s", "service_rules_after", "zone_hint",
                "zone_hint_complete", "zone_hint_changed"):
        assert key in pv, key
    assert 0 <= pv["started_s"] <= pv["at_s"] <= pv["complete_at_s"]
    # L'appel réputé (1,5 s) tournait encore à la publication de l'aperçu.
    assert pv["reputed_done_s"] is None
    for step in ("describe_pois", "judge"):
        passes = steps[step]["passes"]
        assert set(passes) == {"preview", "complete"}
        assert all(isinstance(p["duration_s"], float) for p in passes.values()), step
    # Le signal du juge : celui de l'aperçu, celui de la fin, et l'écart.
    assert pv["zone_hint"] == zones[0] and pv["zone_hint_complete"] == zones[1]
    assert pv["zone_hint_changed"] is (zones[0] != zones[1])


def test_reputed_done_s_when_call_already_back(world, monkeypatch):
    _pid, res, _ai = _gen(world, monkeypatch, delay=0.0)
    pv = _steps(res)["preview"]
    if pv.get("applied"):
        assert pv["reputed_done_s"] is not None and pv["reputed_done_s"] <= pv["at_s"]


# ── Écart du signal du juge (exigence 3 de l'architecte) ─────────────────────

def _preview_zone(world, monkeypatch, world_name, after):
    zones = _zone_spy(monkeypatch)
    pid, _res, _ai = _gen(world, monkeypatch, after=after, world_name=world_name)
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        rows = list(c.execute("SELECT category_code, drive_min, status FROM pois "
                              "WHERE property_id = %s", (pid,)))
    out = (zones[0], zones[1], rows)
    zones.clear()
    return out


def test_zone_hint_gap_v2_102a_versus_this_mission(world, monkeypatch):
    """Ce qui existait en V2-102a (marché ajouté en 4e après l'aperçu) et ce que cette
    mission ajoute (laverie, et poste liée à une laverie, après l'aperçu)."""
    # Jeu V2-102a : l'écart vient du marché seul, avant comme après.
    old = _preview_zone(world, monkeypatch, "v2-102a", ())
    new = _preview_zone(world, monkeypatch, "v2-102a", SERVICE)
    assert old[0] == new[0] != new[1] == old[1]
    # Laverie gardée, commerce du quotidien le plus proche : en V2-102a, l'aperçu la
    # voyait ; désormais il ne la voit plus — l'écart est le fait de cette mission.
    old = _preview_zone(world, monkeypatch, "laverie", ())
    new = _preview_zone(world, monkeypatch, "laverie", SERVICE)
    assert old[1] == new[1]                                # guide complet : même signal
    assert old[0] == old[1] and new[0] != new[1]
    rows = new[2]
    assert new[0] == judge.zone_hint([r for r in rows
                                      if r["category_code"] not in ("laundry", "market",
                                                                    "rental")])
    # Poste liée à une laverie : même effet, par le lien.
    old = _preview_zone(world, monkeypatch, "partage", ())
    new = _preview_zone(world, monkeypatch, "partage", SERVICE)
    assert old[0] == old[1] == new[1] != new[0]
