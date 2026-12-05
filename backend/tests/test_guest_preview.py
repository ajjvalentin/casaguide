"""V2-102a — livraison en deux temps du guide voyageur (aperçu, puis guide complet).

Base réelle, API géo simulées, IA bouchonnée qui enregistre chaque prompt (harnais de
V2-101, `tests/test_harvest_reorder.py`), traducteur bouchonné qui compte chaque
segment. Numérotation = § 4 du brief :
   1. interrupteur à 0 : chemin d'avant (aucune trace d'aperçu, publication `complete`,
      journal à une passe) — l'équivalence stricte avec `b9c10fc` (prompts, coûts,
      `steps`, fiches) a été prouvée en exécutant la base et cette version côte à côte
      (rapport de mission) ; ce fichier garde la non-régression du chemin à 0 ;
   2. aperçu publié pendant l'attente de l'appel réputé ; fiches retenues = catégories
      admises ; aucune fiche `suggested` servie ;
   3. une seule fois : description, jugement, traduction, par fiche ;
   4. guide complet : même guide qu'à 0 hors verdicts, même ligne par fiche dans les
      prompts du juge et des descriptions ;
   5. `zone_hint` ;
   6. échec après l'aperçu : fiche dépubliée (pipeline ET commande), pas de `preview_url` ;
   7. copie : voir `test_guest_guides.py::test_cache_never_resurfaces_a_preview` ;
   8. commande : `preview_url` seulement entre l'aperçu et la fin, un seul e-mail ;
   9. hors condition : pas d'aperçu, motif journalisé ;
  10. cache : `no-store` à l'étape `preview` ;
  11. lot du juge en échec en passe 1 et en passe 2 ;
  12. traduction de l'aperçu reportée quand l'appel réputé est déjà fini ;
  13. migration 054 (`test_migrations_replay.py`), journal (ici), recette
      (`test_recette.py`).
"""
from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from api import guest_guides, repo  # noqa: E402
from api.main import app  # noqa: E402
from enrich import claude_enrich, judge, pipeline, translate  # noqa: E402
from enrich import db as edb  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_harvest_reorder import (CATS, ELEMENTS, RecFake, _client,  # noqa: E402
                                        _node, _reputed_places, _snapshot)
from tests.test_web_ahead import _job, _prop, _wipe, world  # noqa: E402,F401

# Monde de V2-101 + une plage et un centre sportif (catégories DÉCRITES, avancées) et un
# Lidl (rejet franc du juge) : l'aperçu a des descriptions, des rejets, des approuvées.
PV_ELEMENTS = ELEMENTS + [
    _node(405, 37.9260, -0.7420, name="Playa Flamenca", natural="beach"),
    _node(406, 37.9330, -0.7530, name="Polideportivo Zenia", leisure="sports_centre"),
    _node(407, 37.9335, -0.7535, name="Lidl La Zenia", shop="supermarket"),
]
PV_CATS = CATS | {"beach", "sport"}
SORTIES = set(claude_enrich.EDITORIAL_SORTIES)

_DESC_HEAD = claude_enrich._POI_PROMPT.split("{")[0]
_JUDGE_LINE = re.compile(r'- id "([^"]+)" : ([^\n]+)')
_DESC_LINE = re.compile(r'- ref "([^"]+)" : ([^\n]+)')


class PvFake(RecFake):
    """Bouchon V2-101 + : une description pour CHAQUE lieu demandé (la mémoire par lieu et
    l'aperçu voient des textes), lots du juge empoisonnables par nom, et un crochet appelé
    à la fin de l'appel réputé (état de la base pendant l'attente)."""

    def __init__(self, *, poison: tuple = (), on_reputed_end=None, **kw):
        super().__init__(**kw)
        self.poison = poison
        self.on_reputed_end = on_reputed_end
        self.reputed_end_state = None

    def create(self, *, model, max_tokens, messages, tools=None, **kwargs):
        prompt = messages[0]["content"]
        if "DÉTECTEUR DE BRUIT" in prompt and any(n in prompt for n in self.poison):
            with self.lock:
                self.prompts.append(prompt)
            raise RuntimeError("lot du juge empoisonné (test)")
        if prompt.startswith(_DESC_HEAD):
            from types import SimpleNamespace
            with self.lock:
                self.prompts.append(prompt)
            payload = {ref: f"Lieu {name.split(' (')[0]} : fait propre et vérifié."
                       for ref, name in _DESC_LINE.findall(prompt)}
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps(payload))],
                usage=SimpleNamespace(input_tokens=800, output_tokens=350),
                stop_reason="end_turn")
        out = super().create(model=model, max_tokens=max_tokens, messages=messages,
                             tools=tools, **kwargs)
        if "RÉPUTÉES" in prompt and self.on_reputed_end is not None:
            self.reputed_end_state = self.on_reputed_end()
        return out


class PvAI:
    def __init__(self, **kw):
        kw.setdefault("reputed_places", _reputed_places())
        self.messages = PvFake(**kw)


class CountingTranslator:
    """Traducteur bouchonné : rend `[lang] texte` et compte chaque segment envoyé."""
    sent: collections.Counter = collections.Counter()

    def __init__(self, *_a, **_k):
        pass

    def translate(self, texts, *, target_lang, source_lang):
        for v in texts.values():
            CountingTranslator.sent[(target_lang, v)] += 1
        return ({k: f"[{target_lang}] {v}" for k, v in texts.items()},
                {"units": len(texts), "cost_cts": 0.01 * len(texts), "calls": 1})


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    monkeypatch.setattr(settings, "shisha_enabled", False)
    monkeypatch.setattr(settings, "harvest_reorder", True)
    monkeypatch.setattr(translate, "ClaudeTranslator", CountingTranslator)
    CountingTranslator.sent = collections.Counter()


def _poi_tr_spy(monkeypatch) -> collections.Counter:
    """Compte, par (fiche, champ, langue), chaque segment de LIEU planifié pour le
    traducteur (toutes traductions du guide : aperçu ET fin)."""
    seen: collections.Counter = collections.Counter()
    real = translate._plan_lang

    def spy(conn, lang, sections, pois, **kw):
        plan = real(conn, lang, sections, pois, **kw)
        for kind, oid, ref in plan["keymap"].values():
            if kind == "poi":
                seen[(str(oid), ref, lang)] += 1
        return plan
    monkeypatch.setattr(translate, "_plan_lang", spy)
    return seen


def _zone_spy(monkeypatch) -> list[str]:
    """Signal rural/urbain EFFECTIVEMENT utilisé par chaque appel du juge."""
    zones: list[str] = []
    real = judge.judge_pois

    def spy(prop, pois, ask, *a, zone_type=None, **kw):
        zones.append(zone_type if zone_type is not None else judge.zone_hint(pois))
        return real(prop, pois, ask, *a, zone_type=zone_type, **kw)
    monkeypatch.setattr(judge, "judge_pois", spy)
    return zones


def _gen(world, monkeypatch, *, preview: bool, guest: bool = True,
         delay: float = 1.5, finish: bool = True, translate_preview: bool = True,
         pre=None, ai_kw=None):
    """Une génération voyageur (ou logement) comme `generate_guest_guide` : pipeline puis
    traduction de fin (`finish`)."""
    _wipe()
    monkeypatch.setattr(settings, "guest_preview", preview)
    pid = _prop(world, guest)
    if pre:
        pre(pid)
    ai = PvAI(**({"delays": {"reputed_sorties": delay}} | (ai_kw or {})))
    with _client(PV_ELEMENTS) as http:
        res = pipeline.run(pid, use_claude=True, trigger="guest" if guest else "initial",
                           only_categories=PV_CATS, http_client=http,
                           anthropic_client=ai, translate_preview=translate_preview)
    if finish and guest:
        translate.run(pid, translator=CountingTranslator())
    return pid, res, ai


def _prop_row(pid: str) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return c.execute("SELECT status, guest_stage, area_fact_ids, published_langs "
                         "FROM properties WHERE id = %s", (pid,)).fetchone()


def _pois(pid: str) -> list[dict]:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return list(c.execute("SELECT id, category_code, name, status, source_ref, "
                              "completion_meta FROM pois WHERE property_id = %s", (pid,)))


def _steps(res) -> dict:
    return _job(res["job_id"])["steps"]


def _judge_lines(ai) -> list[tuple[str, str]]:
    return [m for p in ai.messages.prompts if "DÉTECTEUR DE BRUIT" in p
            for m in _JUDGE_LINE.findall(p)]


def _desc_lines(ai) -> list[tuple[str, str]]:
    return [m for p in ai.messages.prompts if p.startswith(_DESC_HEAD)
            for m in _DESC_LINE.findall(p)]


# ── 1. Interrupteur à 0 : chemin d'avant ─────────────────────────────────────

@pytest.mark.parametrize("guest", [True, False])
def test_switch_off_is_the_path_before(world, monkeypatch, guest):
    pid, res, ai = _gen(world, monkeypatch, preview=False, guest=guest, delay=0.6)
    steps = _steps(res)
    assert "preview" not in steps
    assert "passes" not in steps.get("describe_pois", {})
    assert "passes" not in steps.get("judge", {})
    assert len([p for p in ai.messages.prompts if p.startswith(_DESC_HEAD)]) == 1
    row = _prop_row(pid)
    if guest:
        assert (row["status"], row["guest_stage"]) == ("published", "complete")
    else:
        assert row["guest_stage"] is None and "judge" not in steps


def test_switch_off_equals_switch_on_out_of_condition(world, monkeypatch):
    """Interrupteur à 1 HORS condition (réordre non appliqué) : même guide, mêmes prompts,
    mêmes coûts, mêmes `steps` qu'à 0, à la seule ligne `steps.preview` près."""
    snaps = {}
    for flag in (False, True):
        monkeypatch.setattr(settings, "harvest_reorder", False)
        pid, res, ai = _gen(world, monkeypatch, preview=flag, delay=0.6, finish=False)
        s = _snapshot(pid, res["job_id"], ai)
        s["steps"].pop("preview", None)
        snaps[flag] = s
    for key in ("pois", "facts", "picks", "costs", "steps", "prompts", "describe"):
        assert snaps[False][key] == snaps[True][key], key


# ── 2. Aperçu publié pendant l'attente ───────────────────────────────────────

def _state_now(pid_box: list):
    def read():
        with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
            prop = c.execute("SELECT status, guest_stage FROM properties WHERE id = %s",
                             (pid_box[0],)).fetchone()
            pois = list(c.execute("SELECT category_code, status FROM pois "
                                  "WHERE property_id = %s", (pid_box[0],)))
        return prop, pois
    return read


def test_preview_published_during_reputed_wait(world, monkeypatch):
    box: list = []
    pid, res, ai = _gen(world, monkeypatch, preview=True, pre=box.append,
                        ai_kw={"on_reputed_end": _state_now(box)})
    assert pid == box[0]
    prop, pois = ai.messages.reputed_end_state
    # Publiée à l'étape `preview` AVANT la fin de l'appel réputé.
    assert (prop["status"], prop["guest_stage"]) == ("published", "preview")
    pv = _steps(res)["preview"]
    assert pv["applied"] is True and pv["at_s"] is not None
    admitted = set(pv["categories"])
    assert admitted and not admitted & SORTIES and "market" not in admitted
    assert {"beach", "sport", "hospital"} <= admitted
    # Fiches retenues pendant l'attente = exactement celles des catégories admises ;
    # tout le reste est encore `suggested` — donc jamais servi (le guide ne sert que
    # approved/edited).
    judged = {p["category_code"] for p in pois if p["status"] != "suggested"}
    assert judged == admitted & {p["category_code"] for p in pois}
    assert all(p["status"] == "suggested" for p in pois
               if p["category_code"] not in admitted)
    assert set(pv["pending"]) >= SORTIES | {"market"}
    # Faits de secteur disponibles à l'aperçu : enregistrés (urgences comprises).
    assert pv["area_fact_ids"] and "emergency_numbers" in pv["area_fact_ids"]
    # Fin : guide complet, plus aucune fiche `suggested`.
    assert _prop_row(pid)["guest_stage"] == "complete"
    assert all(p["status"] in ("approved", "rejected") for p in _pois(pid))


def test_preview_data_lists_pending_and_hides_suggested(world, monkeypatch):
    """`/g/<token>/data` à l'étape `preview` : `guest_stage`, rubriques en préparation,
    seules les fiches jugées."""
    box: list = []

    def grab():
        with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
            tok = c.execute("SELECT guide_token FROM properties WHERE id = %s",
                            (box[0],)).fetchone()["guide_token"]
        r = TestClient(app).get(f"/g/{tok}/data")
        return r.status_code, r.headers.get("cache-control"), r.json()
    _pid, res, ai = _gen(world, monkeypatch, preview=True, pre=box.append,
                         ai_kw={"on_reputed_end": grab})
    code, cc, data = ai.messages.reputed_end_state
    assert code == 200 and cc == "no-store"
    assert data["property"]["guest_stage"] == "preview"
    pv = _steps(res)["preview"]
    assert data["preview"]["categories"] == pv["pending"]
    assert data["preview"]["facts"] == pv["pending_facts"]
    served = {p["category_code"] for p in data["pois"]}
    assert served and served <= set(pv["categories"])


# ── 3. Une seule fois ────────────────────────────────────────────────────────

def test_each_fiche_described_judged_translated_once(world, monkeypatch):
    tr = _poi_tr_spy(monkeypatch)
    pid, res, ai = _gen(world, monkeypatch, preview=True)
    pv = _steps(res)["preview"]
    assert pv["applied"] and pv.get("translated", 0) > 0 and "translate_deferred" not in pv
    # Un lieu partagé entre deux catégories figure deux fois dans la liste d'avant
    # (une par catégorie, constat sur `b9c10fc`) : « une fois » = jamais dans les DEUX
    # passes ; la liste elle-même est celle d'avant (test 4).
    passes = [{ref for ref, _ in _DESC_LINE.findall(p)}
              for p in ai.messages.prompts if p.startswith(_DESC_HEAD)]
    assert len(passes) == 2 and all(passes) and not passes[0] & passes[1]
    judged = collections.Counter(i for i, _ in _judge_lines(ai))
    pois = _pois(pid)
    assert set(judged) == {str(p["id"]) for p in pois}
    assert max(judged.values()) == 1
    assert tr and max(tr.values()) == 1
    # Ce qui a été traduit pour l'aperçu n'est pas renvoyé au traducteur à la fin.
    assert max(CountingTranslator.sent.values()) == 1
    # Deux passes de description et de juge, totaux conservés.
    steps = _steps(res)
    d, j = steps["describe_pois"], steps["judge"]
    assert set(d["passes"]) == set(j["passes"]) == {"preview", "complete"}
    assert d["described"] == sum(p["described"] for p in d["passes"].values())
    assert j["judged"] == sum(p["judged"] for p in j["passes"].values()) == len(pois)
    assert j["approved"] + j["rejected"] == len(pois)
    assert j["passes"]["preview"]["judged"] == pv["judged"]
    assert pv["described"] == d["passes"]["preview"]["described"]


# ── 4. Guide complet : même guide qu'à 0, hors verdicts ──────────────────────

_VERDICT = {"status", "status_at", "status_by", "completion_meta"}


def _guide(pid: str, job_id: str, ai) -> dict:
    s = _snapshot(pid, job_id, ai)
    pois = sorted(json.dumps({k: v for k, v in json.loads(p).items() if k not in _VERDICT},
                             sort_keys=True) for p in s["pois"])
    return {"pois": pois, "facts": s["facts"], "picks": s["picks"]}


def test_complete_guide_same_as_switch_off_with_same_lines(world, monkeypatch):
    out = {}
    for flag in (False, True):
        pid, res, ai = _gen(world, monkeypatch, preview=flag, finish=False)
        out[flag] = (_guide(pid, res["job_id"], ai),
                     sorted(line for _i, line in _judge_lines(ai)),
                     sorted(_desc_lines(ai)), _pois(pid))
    assert out[True][0] == out[False][0]
    assert out[True][1] == out[False][1]            # ligne du juge, au caractère près
    assert out[True][2] == out[False][2]            # ligne des descriptions, idem
    assert all(p["status"] != "suggested" for p in out[True][3])
    # Verdicts identiques ici (aucun lot en échec, juge déterministe par fiche).
    verdict = {f: {p["source_ref"] or p["name"]: p["status"] for p in out[f][3]}
               for f in (False, True)}
    assert verdict[True] == verdict[False]


# ── 5. zone_hint ─────────────────────────────────────────────────────────────

def test_zone_hint_pass2_equals_switch_off(world, monkeypatch):
    zones = _zone_spy(monkeypatch)
    _gen(world, monkeypatch, preview=False, finish=False)
    off = list(zones)
    zones.clear()
    pid, _res, _ai = _gen(world, monkeypatch, preview=True, finish=False)
    on = list(zones)
    assert len(off) == 1 and len(on) == 2
    assert on[1] == off[0]                 # passe 2 : toutes les fiches du guide
    # Passe 1 : calculée sur les fiches connues à l'aperçu. Ici elle DIFFÈRE, et c'est le
    # cas prévu : le commerce du quotidien le plus proche est le marché (9 min), ajouté
    # APRÈS l'aperçu par 4e ; à l'aperçu, le plus proche est le Lidl (11 min).
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        rows = list(c.execute("SELECT category_code, drive_min FROM pois "
                              "WHERE property_id = %s", (pid,)))
    assert off[0] == judge.zone_hint(rows)
    assert on[0] == judge.zone_hint([r for r in rows if r["category_code"] != "market"])
    assert on[0] != off[0]


# ── 6. Échec après l'aperçu ──────────────────────────────────────────────────

def test_pipeline_failure_after_preview_unpublishes(world, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("panne après l'aperçu (test)")
    monkeypatch.setattr(pipeline, "_judge_and_publish_guest", boom)
    _wipe()
    monkeypatch.setattr(settings, "guest_preview", True)
    pid = _prop(world, True)
    ai = PvAI(delays={"reputed_sorties": 1.5})
    with _client(PV_ELEMENTS) as http, pytest.raises(RuntimeError):
        pipeline.run(pid, use_claude=True, trigger="guest", only_categories=PV_CATS,
                     http_client=http, anthropic_client=ai)
    row = _prop_row(pid)
    assert (row["status"], row["guest_stage"]) == ("draft", None)
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        job = c.execute("SELECT status, steps FROM enrichment_jobs WHERE property_id=%s "
                        "AND trigger='guest'", (pid,)).fetchone()
    assert job["status"] == "failed" and job["steps"]["preview"]["applied"] is True


# ── 7. Copie : voir test_guest_guides.py::test_cache_never_resurfaces_a_preview ──

# ── 8. Commande : preview_url seulement entre l'aperçu et la fin ─────────────

@pytest.fixture()
def order_env(monkeypatch, world):
    from api.mailer import ConsoleMailer
    mailer = ConsoleMailer(from_addr="Holaguia <no-reply@holaguia.test>")
    created: list[str] = []
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        c.execute("DELETE FROM guest_guide_orders WHERE email LIKE '%@pvtest.com'")
        order = c.execute(
            "INSERT INTO guest_guide_orders (token, email, lang, city, country_code, lat,"
            " lon, status, paid_at) VALUES (md5(random()::text), 'o@pvtest.com', 'fr',"
            " 'Orihuela Costa', 'ES', 37.93, -0.75, 'paid', now()) RETURNING id, token"
        ).fetchone()
        c.commit()
    yield order, mailer, created
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM guest_guide_orders WHERE email LIKE '%@pvtest.com'")
        for pid in created:
            c.execute("DELETE FROM properties WHERE id = %s", (pid,))
        c.commit()


def _get_order(token: str) -> dict:
    r = TestClient(app).get(f"/api/guest-guides/orders/{token}")
    assert r.status_code == 200, r.text
    return r.json()


def _stub_generation(created, seen, *, fail_after_preview=False, previews=True):
    def gen(**kw):
        with edb.connect() as c:
            prop = repo.create_guest_property(
                c, name="Guide — Orihuela", city="Orihuela Costa", country_code="ES",
                lat=37.93, lon=-0.75)
            c.commit()
        pid = str(prop["id"])
        created.append(pid)
        kw["on_property"](pid)
        seen.append(("créée", _get_order(kw["_token"])))
        if previews:
            with edb.connect() as c:
                # Ce que la passe de l'aperçu laisse : son job voyageur et la fiche publiée.
                job = edb.job_start(c, pid, "guest")
                edb.job_step(c, job, "preview", {"applied": True, "pending": ["bar"],
                                                 "pending_facts": []})
                edb.publish_property(c, pid, "preview")
                c.commit()
            seen.append(("aperçu", _get_order(kw["_token"])))
        if fail_after_preview:
            raise RuntimeError("panne pipeline (test)")
        with edb.connect() as c:
            edb.publish_property(c, pid, "complete")
            c.commit()
        seen.append(("complet", _get_order(kw["_token"])))
        return {"property": prop, "cached": False,
                "summary": {"pois": 3, "judge_approved": 3, "judge_rejected": 0,
                            "cost_cts": 1.0}}
    return gen


def _fulfill(monkeypatch, order, mailer, gen):
    monkeypatch.setattr(guest_guides, "generate_guest_guide",
                        lambda **kw: gen(**kw, _token=order["token"]))
    guest_guides.fulfill_order_bg(str(order["id"]), mailer, "https://holaguia.test")


def test_order_preview_url_only_between_preview_and_end(monkeypatch, order_env):
    order, mailer, created = order_env
    seen: list = []
    _fulfill(monkeypatch, order, mailer, _stub_generation(created, seen))
    by = dict(seen)
    assert by["créée"]["status"] == "generating" and by["créée"]["preview_url"] is None
    assert by["aperçu"]["status"] == "generating"
    assert by["aperçu"]["preview_url"].startswith("http") and \
        "/g/" in by["aperçu"]["preview_url"] and by["aperçu"]["guide_url"] is None
    # Complet mais pas encore livré : le lien reste valable, la commande est en cours.
    assert by["complet"]["status"] == "generating" and by["complet"]["preview_url"]
    final = _get_order(order["token"])
    assert final["status"] == "done" and final["guide_url"] and final["preview_url"] is None
    assert final["guide_url"].rsplit("/", 1)[-1] == \
        by["aperçu"]["preview_url"].rsplit("/", 1)[-1]
    assert len(mailer.sent) == 1                       # un seul e-mail, à la fin


def test_order_without_preview_never_exposes_preview_url(monkeypatch, order_env):
    """Interrupteur à 0 : la fiche n'est publiée qu'à la fin → aucun `preview_url`."""
    order, mailer, created = order_env
    seen: list = []
    _fulfill(monkeypatch, order, mailer, _stub_generation(created, seen, previews=False))
    assert all(o["preview_url"] is None for _k, o in seen)


def test_order_failure_after_preview_unpublishes_and_drops_preview_url(
        monkeypatch, order_env):
    order, mailer, created = order_env
    seen: list = []
    _fulfill(monkeypatch, order, mailer,
             _stub_generation(created, seen, fail_after_preview=True))
    assert dict(seen)["aperçu"]["preview_url"]
    after = _get_order(order["token"])
    assert after["status"] == "failed" and after["preview_url"] is None
    row = _prop_row(created[0])
    assert (row["status"], row["guest_stage"]) == ("draft", None)
    assert len(mailer.sent) == 1                       # l'e-mail de reprise


def test_watchdog_and_relock_unpublish_a_stale_preview(order_env):
    """Génération morte après l'aperçu : le chien de garde remet la commande à `paid` et
    dépublie l'aperçu ; la relance (verrou) dépublie aussi un aperçu resté publié."""
    order, _mailer, created = order_env
    with edb.connect() as c:
        prop = repo.create_guest_property(c, name="G", city="Orihuela Costa",
                                          country_code="ES", lat=37.93, lon=-0.75)
        created.append(str(prop["id"]))
        edb.publish_property(c, str(prop["id"]), "preview")
        c.execute("UPDATE guest_guide_orders SET status='generating', property_id=%s, "
                  "updated_at = now() - interval '2 hours' WHERE id=%s",
                  (prop["id"], order["id"]))
        c.commit()
        rows = repo.reclaim_stuck_guest_orders(c, 60)
        c.commit()
    assert [str(r["id"]) for r in rows] == [str(order["id"])]
    assert _prop_row(str(prop["id"]))["status"] == "draft"
    with edb.connect() as c:          # aperçu republié (cas d'école), puis relance
        edb.publish_property(c, str(prop["id"]), "preview")
        c.commit()
        assert repo.lock_guest_order_for_generation(c, str(order["id"])) is True
        c.commit()
    assert _prop_row(str(prop["id"]))["guest_stage"] is None


def test_complete_guide_is_never_unpublished_by_order_failure(order_env):
    order, _mailer, created = order_env
    with edb.connect() as c:
        prop = repo.create_guest_property(c, name="G", city="Orihuela Costa",
                                          country_code="ES", lat=37.93, lon=-0.75)
        created.append(str(prop["id"]))
        edb.publish_property(c, str(prop["id"]), "complete")
        c.execute("UPDATE guest_guide_orders SET status='generating', property_id=%s "
                  "WHERE id=%s", (prop["id"], order["id"]))
        repo.fail_guest_order(c, str(order["id"]), "[technical] test")
        c.commit()
    assert _prop_row(str(prop["id"]))["status"] == "published"


# ── 9. Hors condition ────────────────────────────────────────────────────────

@pytest.mark.parametrize("case", ["reorder_off", "fiches", "logement"])
def test_no_preview_outside_condition(world, monkeypatch, case):
    if case == "reorder_off":
        monkeypatch.setattr(settings, "harvest_reorder", False)

    def pre(pid):
        if case == "fiches":
            with psycopg.connect(settings.db_dsn) as c:
                c.execute("""INSERT INTO pois (property_id, category_code, name, geom,
                                               source, status)
                             VALUES (%s, 'beach', 'Playa propia',
                                     ST_SetSRID(ST_MakePoint(-0.75, 37.93), 4326),
                                     'owner', 'approved')""", (pid,))
                c.commit()
    pid, res, ai = _gen(world, monkeypatch, preview=True, guest=case != "logement",
                        pre=pre, delay=0.6, finish=False)
    steps = _steps(res)
    if case == "logement":
        assert "preview" not in steps and _prop_row(pid)["guest_stage"] is None
        return
    assert steps["preview"]["applied"] is False
    assert steps["preview"]["reason"] == {
        "reorder_off": "réordre de la moisson non appliqué (interrupteur à 0)",
        "fiches": "réordre de la moisson non appliqué (fiches existantes)"}[case]
    assert "passes" not in steps["judge"] and "passes" not in steps["describe_pois"]
    assert len([p for p in ai.messages.prompts if p.startswith(_DESC_HEAD)]) == 1
    assert _prop_row(pid)["guest_stage"] == "complete"


# ── 10. Cache ────────────────────────────────────────────────────────────────

def test_cache_headers_follow_the_stage(world):
    with edb.connect() as c:
        prop = repo.create_guest_property(c, name="Guide — Cache", city="Orihuela Costa",
                                          country_code="ES", lat=37.93, lon=-0.75)
        edb.publish_property(c, str(prop["id"]), "preview")
        c.commit()
    tok, client = prop["guide_token"], TestClient(app)
    try:
        for path in (f"/g/{tok}", f"/g/{tok}/data"):
            assert client.get(path).headers["cache-control"] == "no-store", path
        data = client.get(f"/g/{tok}/data").json()
        assert data["property"]["guest_stage"] == "preview" and "preview" in data
        with edb.connect() as c:
            edb.publish_property(c, str(prop["id"]), "complete")
            c.commit()
        expected = f"public, max-age={settings_api_cache()}"
        for path in (f"/g/{tok}", f"/g/{tok}/data"):
            assert client.get(path).headers["cache-control"] == expected, path
        data = client.get(f"/g/{tok}/data").json()
        assert data["property"]["guest_stage"] == "complete" and "preview" not in data
    finally:
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("DELETE FROM properties WHERE id = %s", (prop["id"],))
            c.commit()


def settings_api_cache() -> int:
    from api.config import settings as api_settings
    return api_settings.guide_cache_seconds


# ── 11. Lot du juge en échec, en passe 1 et en passe 2 ───────────────────────

def test_failed_judge_batch_in_each_pass_keeps_its_treatment(world, monkeypatch):
    """Un lot qui contient « Hospital » (passe 1) et un lot qui contient « Bar Tito »
    (passe 2) échouent à chaque essai : leurs fiches reçoivent le verdict par défaut
    (keep, confiance 0) après le rattrapage, les autres leur verdict, le job aboutit."""
    pid, res, _ai = _gen(world, monkeypatch, preview=True, finish=False,
                         ai_kw={"poison": ("Hospital Universitario", "Bar Tito")})
    assert _job(res["job_id"])["status"] == "done"
    j = _steps(res)["judge"]
    for name in ("preview", "complete"):
        p = j["passes"][name]
        assert p["failed_batches"] >= 1 and p["approved_by_default"] >= 1, name
    assert j["approved_by_default"] == sum(p["approved_by_default"]
                                          for p in j["passes"].values())
    pois = {p["name"]: p for p in _pois(pid)}
    for name in ("Hospital Universitario de Torrevieja", "Bar Tito"):
        meta = pois[name]["completion_meta"]["_judge"]
        assert pois[name]["status"] == "approved" and meta["confidence"] == 0.0
    defaulted = sum(1 for p in pois.values()
                    if p["completion_meta"]["_judge"]["confidence"] == 0.0)
    assert defaulted == j["approved_by_default"]


# ── 12. Traduction de l'aperçu reportée ──────────────────────────────────────

def test_preview_translation_deferred_when_reputed_already_done(world, monkeypatch):
    """Appel réputé déjà fini quand l'aperçu arrive à la traduction → reportée à la fin
    (journalisé) ; la traduction de fin couvre tout, une fois."""
    real_finished = pipeline.web_ahead.WebAhead.finished
    monkeypatch.setattr(pipeline.web_ahead.WebAhead, "finished",
                        lambda self, name: True if name == pipeline.REPUTED_FACT_TYPE
                        else real_finished(self, name))
    tr = _poi_tr_spy(monkeypatch)
    pid, res, _ai = _gen(world, monkeypatch, preview=True)
    pv = _steps(res)["preview"]
    assert pv["applied"] is True and pv["translated"] == 0
    assert pv["translate_deferred"].startswith("appel réputé déjà fini")
    with psycopg.connect(settings.db_dsn) as c:
        n = c.execute("SELECT count(*) FROM enrichment_jobs WHERE property_id = %s AND "
                      "trigger = 'translate'", (pid,)).fetchone()[0]
    assert n == 1                                      # la seule traduction : la fin
    assert tr and max(tr.values()) == 1
    assert _prop_row(pid)["published_langs"]


def test_preview_translation_left_to_caller_without_translate_preview(world, monkeypatch):
    _pid, res, _ai = _gen(world, monkeypatch, preview=True, translate_preview=False)
    pv = _steps(res)["preview"]
    assert pv["translated"] == 0 and "appelant" in pv["translate_deferred"]


# ── 13. Journal ──────────────────────────────────────────────────────────────

def test_preview_journal_shape(world, monkeypatch):
    pid, res, _ai = _gen(world, monkeypatch, preview=True, finish=False)
    pv = _steps(res)["preview"]
    for key in ("applied", "at_s", "categories", "pending", "described", "judged",
                "rejected", "translated", "duration_s", "complete_at_s",
                "complete_approved"):
        assert key in pv, key
    assert 0 < pv["at_s"] <= pv["complete_at_s"]
    assert pv["rejected"] >= 1                         # le Lidl, jugé dans l'aperçu
    assert pv["complete_approved"] == sum(1 for p in _pois(pid)
                                          if p["status"] == "approved")
    # Faits de l'aperçu enregistrés sur la fiche à la publication, puis ceux de la fin.
    assert _prop_row(pid)["area_fact_ids"]
