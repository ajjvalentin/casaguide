"""V2-100 — collectes web anticipées : lancer l'appel tôt, le consommer à sa place.

Ce qui est prouvé ici (base réelle, API géo simulées, IA bouchonnée — `test_pipeline`) :
  1. équivalence : `CASAGUIDE_WEB_PARALLEL=1` puis `=4` → mêmes fiches, mêmes faits de
     secteur, mêmes picks, mêmes lignes `api_costs`, mêmes `steps` hors durées — guide
     voyageur ET guide de logement ;
  2. simultanéité : chaque appel de collecte dort un temps connu, le job dure moins que
     leur somme et le nombre d'appels en cours ne dépasse jamais le plafond ;
  3. aucune requête SQL ne part d'un fil de collecte ;
  4. une collecte en échec n'emporte pas les autres (étape journalisée, essais payés) ;
  5. un 429 : attente, nouvel essai, aucun coût en double ;
  6. job interrompu : les appels anticipés non consommés ont leur coût dans `api_costs`
     et figurent dans `web_ahead.unconsumed` — rien n'est écrit en mémoire de secteur ;
  7. mémoire valable : aucun appel lancé pour la collecte ;
  8. `local_commerces` : lancé seulement s'il y a des catégories vides, après la moisson ;
  9. plafond 1 : aucun fil, ordre des appels identique à avant V2-100 ;
 10. journal : `call_s` par collecte, `web_ahead`, `timing.total_s`.
"""
from __future__ import annotations

import collections
import json
import random
import sys
import threading
import time
import uuid
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from enrich import claude_enrich, parallel, pipeline, steptime, web_ahead  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests import sector_mem  # noqa: E402
from tests.test_pipeline import (PROP_LAT, PROP_LON, FakeMessages,  # noqa: E402
                                 http_client)  # noqa: F401 — fixture
from tests.test_ai_parallel import _rate_limit_error  # noqa: E402

# Catégories qui déclenchent TOUTES les collectes anticipables : sorties (réputés),
# loueurs (rental_web), tabac en Espagne (estancos), pharmacie vide (commerces de village).
CATS = {"hospital", "supermarket", "restaurant", "pharmacy", "tobacco", "rental"}

# Marqueur de prompt → collecte (l'ordre compte : premier marqueur trouvé).
MARKERS = (("RÉPUTÉES", "reputed_sorties"), ("LOUEURS", "rental_web"),
           ("BABY-SITTING", "babysitter"), ("MARCHÉS HEBDOMADAIRES", "markets"),
           ("ACTIVITÉS de plein air", "activities"),
           ("COMMERCES & SERVICES ESSENTIELS", "local_commerces"),
           ("ESTANCOS", "estancos"), ("BOUTIQUES DE TABAC", "tobacco_shops"),
           ('"platforms"', "food_delivery"), ("emergency_numbers", "area_facts"))
COLLECTS = {n for _m, n in MARKERS}


def collect_of(prompt: str) -> str | None:
    for marker, name in MARKERS:
        if marker in prompt:
            return name
    return None


class WebFake(FakeMessages):
    """Bouchon déterministe + instrumentation : dort `delay` (± gigue) sur chaque appel de
    collecte, compte les appels EN COURS (maximum observé), note l'ordre et le fil de
    chaque appel, et peut lever un 429 au premier appel d'une collecte."""

    def __init__(self, *, delay: float = 0.0, jitter: float = 0.0,
                 rate_limit_once: str | None = None, **kw):
        super().__init__(**kw)
        self.delay, self.jitter = delay, jitter
        self.rate_limit_once = rate_limit_once
        self.lock = threading.Lock()
        self.inflight = self.max_inflight = 0
        self.calls: list[tuple[str, str]] = []          # (collecte, fil)
        self.creates = collections.Counter()

    def create(self, *, model, max_tokens, messages, tools=None, **kwargs):
        name = collect_of(messages[0]["content"])
        if name is None:
            return super().create(model=model, max_tokens=max_tokens, messages=messages,
                                  tools=tools, **kwargs)
        with self.lock:
            self.creates[name] += 1
            first = self.creates[name] == 1
            self.calls.append((name, threading.current_thread().name))
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            time.sleep(self.delay + random.uniform(0, self.jitter))
            if name == self.rate_limit_once and first:
                raise _rate_limit_error("1")
            if name == "estancos":
                return _web(json.dumps({"estancos": [
                    {"name": "Estanco nº 3", "place_address": "Calle Mayor 3, La Zenia",
                     "source_url": "https://estancos.example/3"}]}))
            if name == "tobacco_shops":
                return _web(json.dumps({"shops": []}))
            return super().create(model=model, max_tokens=max_tokens, messages=messages,
                                  tools=tools, **kwargs)
        finally:
            with self.lock:
                self.inflight -= 1


def _web(text):
    from tests.test_pipeline import _web_reply
    return _web_reply(text)


class FakeAI:
    def __init__(self, **kw):
        self.messages = WebFake(**kw)


# ── Monde ────────────────────────────────────────────────────────────────────

def _wipe():
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM place_memory_translations WHERE place_id IN "
                  "(SELECT id FROM place_memory WHERE country_code = 'ES')")
        c.execute("DELETE FROM place_memory WHERE country_code = 'ES'")
        c.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        c.execute("DELETE FROM editorial_picks WHERE country_code = 'ES'")
        c.commit()


@pytest.fixture()
def world():
    _wipe()
    oid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'W')",
                  (oid, f"{oid}@test.local"))
        c.commit()
    yield oid
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()
    _wipe()


def _prop(owner: str, guest: bool) -> str:
    pid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        if guest:
            c.execute(
                """INSERT INTO properties (id, owner_id, name, address_line1, city,
                       country_code, guest_guide, geom, geocode_source, geocode_accuracy)
                   VALUES (%s, %s, 'G', 'Calle Ejemplo 1', 'Orihuela Costa', 'ES', TRUE,
                           ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'manual', 'manual')""",
                (pid, owner, PROP_LON, PROP_LAT))
        else:
            c.execute(
                """INSERT INTO properties (id, owner_id, name, address_line1, city,
                                           country_code)
                   VALUES (%s, %s, 'L', 'Calle Ejemplo 1', 'Orihuela Costa', 'ES')""",
                (pid, owner))
        c.commit()
    return pid


def _run(pid, ai, http_client, *, guest=True, cats=CATS, **kw):
    return pipeline.run(pid, use_claude=True, trigger="guest" if guest else "initial",
                        only_categories=cats, http_client=http_client,
                        anthropic_client=ai, **kw)


def _job(job_id: str) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        return c.execute("SELECT status, steps FROM enrichment_jobs WHERE id = %s",
                         (job_id,)).fetchone()


def _costs(job_id: str) -> collections.Counter:
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        return collections.Counter(r["operation"] for r in c.execute(
            "SELECT operation FROM api_costs WHERE job_id = %s", (job_id,)))


_DURATIONS = {"duration_s", "call_s", "waited_s", "total_s", "attributed_s",
              "unattributed_s"}


def _strip(v):
    if isinstance(v, dict):
        return {k: _strip(x) for k, x in v.items() if k not in _DURATIONS}
    if isinstance(v, list):
        return [_strip(x) for x in v]
    return v


def _snapshot(pid: str, job_id: str) -> dict:
    """Ce que la génération a ÉCRIT : fiches, faits de secteur, picks, coûts, journal."""
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        pois = sorted(
            (r["category_code"], r["name"], r["status"], r["source"], r["source_ref"] or "",
             r["subtype"] or "", r["phone"] or "", r["website"] or "",
             r["description_md"] or "", round(r["lat"], 6), round(r["lon"], 6))
            for r in c.execute(
                """SELECT category_code, name, status, source, source_ref, subtype, phone,
                          website, description_md, ST_Y(geom) lat, ST_X(geom) lon
                     FROM pois WHERE property_id = %s""", (pid,)))
        facts = sorted((r["fact_type"], json.dumps(r["content"], sort_keys=True))
                       for r in c.execute("SELECT fact_type, content FROM area_facts "
                                          "WHERE country_code = 'ES'"))
        picks = sorted(r["name"] for r in c.execute(
            "SELECT name FROM editorial_picks WHERE country_code = 'ES'"))
    steps = dict(_job(job_id)["steps"])
    steps.pop("timing", None)
    steps["web_ahead"] = "présent" if "web_ahead" in steps else "absent"
    return {"pois": pois, "facts": facts, "picks": picks, "costs": _costs(job_id),
            "steps": _strip(steps)}


@pytest.fixture()
def no_wait(monkeypatch):
    monkeypatch.setattr(parallel, "_sleep", lambda _s: None)


# ── 1. Équivalence ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("guest", [True, False], ids=["voyageur", "logement"])
def test_same_guide_at_web_parallel_1_and_4(world, http_client, monkeypatch, guest):
    snaps = {}
    for n in (1, 4):
        _wipe()
        monkeypatch.setattr(settings, "web_parallel", n)
        pid = _prop(world, guest)
        ai = FakeAI(jitter=0.03)          # réponses qui arrivent dans le désordre
        res = _run(pid, ai, http_client, guest=guest)
        snaps[n] = _snapshot(pid, res["job_id"])
        if n == 4:
            launched = _job(res["job_id"])["steps"]["web_ahead"]["launched"]
            assert {"markets", "activities", "estancos", "rental_web", "food_delivery",
                    "babysitter", "area_facts", "local_commerces"} <= set(launched)
            assert ("reputed_sorties" in launched) is guest
    for key in ("pois", "facts", "picks", "costs", "steps"):
        assert snaps[1][key] == snaps[4][key], key
    assert snaps[4]["costs"]["markets"] == 1 and snaps[4]["pois"]


# ── 2. Simultanéité ──────────────────────────────────────────────────────────

def test_calls_overlap_and_never_exceed_the_cap(world, http_client, monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    ai = FakeAI(delay=0.4)
    t0 = time.monotonic()
    _run(_prop(world, True), ai, http_client)
    elapsed = time.monotonic() - t0
    fake = ai.messages
    n_calls = len(fake.calls)
    assert n_calls >= 9
    assert elapsed < 0.4 * n_calls * 0.7, (elapsed, n_calls)   # bien sous la somme
    assert 2 <= fake.max_inflight <= 4


# ── 3. Aucun fil ne touche la base ───────────────────────────────────────────

def test_no_sql_from_a_collect_thread(world, http_client, monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    seen: list[str] = []
    real_conn, real_cur = psycopg.Connection.execute, psycopg.Cursor.execute

    def conn_exec(self, *a, **k):
        seen.append(threading.current_thread().name)
        return real_conn(self, *a, **k)

    def cur_exec(self, *a, **k):
        seen.append(threading.current_thread().name)
        return real_cur(self, *a, **k)
    monkeypatch.setattr(psycopg.Connection, "execute", conn_exec)
    monkeypatch.setattr(psycopg.Cursor, "execute", cur_exec)
    ai = FakeAI(delay=0.05)
    _run(_prop(world, True), ai, http_client)
    assert seen and all(t == "MainThread" for t in seen), set(seen)
    # …alors que les appels de collecte, eux, sont bien partis de fils.
    assert any(t.startswith("casaguide-web") for _n, t in ai.messages.calls)


# ── 4. Une collecte en échec ─────────────────────────────────────────────────

def test_failed_collect_is_logged_and_paid_others_unaffected(world, http_client,
                                                             monkeypatch):
    out = {}
    for n in (1, 4):
        _wipe()
        monkeypatch.setattr(settings, "web_parallel", n)
        pid = _prop(world, True)
        res = _run(pid, FakeAI(markets_malformed=True, jitter=0.02), http_client)
        out[n] = _snapshot(pid, res["job_id"])
        steps = _job(res["job_id"])["steps"]
        assert steps["markets"]["ok"] is False and "error" in steps["markets"]
        assert steps["activities"]["ok"] is True and steps["food_delivery"]["ok"] is True
        assert _costs(res["job_id"])["markets"] == settings.web_search_max_attempts
    assert out[1] == out[4]


# ── 5. 429 ───────────────────────────────────────────────────────────────────

def test_rate_limited_web_call_waits_retries_and_costs_once(world, http_client,
                                                            monkeypatch, no_wait):
    monkeypatch.setattr(settings, "web_parallel", 4)
    ai = FakeAI(rate_limit_once="markets")
    res = _run(_prop(world, True), ai, http_client)
    assert ai.messages.creates["markets"] == 2            # 429 puis succès
    steps = _job(res["job_id"])["steps"]
    assert steps["markets"]["ok"] is True and steps["markets"]["created"] == 1
    assert _costs(res["job_id"])["markets"] == 1          # le 429 n'est pas facturé


# ── 6. Job interrompu ────────────────────────────────────────────────────────

def test_interrupted_job_settles_every_launched_call(world, http_client, monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 10)     # tout part : rien d'annulé

    def boom(*_a, **_k):
        raise RuntimeError("panne de moisson")
    monkeypatch.setattr(pipeline.dedup, "deduplicate", boom)
    ai = FakeAI(delay=0.2)
    pid = _prop(world, True)
    with pytest.raises(RuntimeError):
        _run(pid, ai, http_client)
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        job = c.execute("SELECT id, status, steps FROM enrichment_jobs WHERE property_id"
                        " = %s", (pid,)).fetchone()
        facts = {r["fact_type"] for r in c.execute(
            "SELECT fact_type FROM area_facts WHERE country_code = 'ES'")}
    assert job["status"] == "failed"
    wa = job["steps"]["web_ahead"]
    unconsumed = {u["step"]: u for u in wa["unconsumed"]}
    assert {"reputed_sorties", "markets", "activities", "food_delivery",
            "estancos"} <= set(unconsumed)
    assert set(unconsumed) <= set(wa["launched"])
    costs = _costs(str(job["id"]))
    for name, u in unconsumed.items():
        assert u["status"] == "ok" and u["cost_cts"] > 0
        assert costs[name] >= 1, name                     # payé, donc enregistré
    # Rien n'est écrit en mémoire de secteur pour un appel non consommé.
    assert not facts & {"reputed_sorties", "markets", "activities", "food_delivery",
                        "estancos"}


# ── 7. Mémoire valable ───────────────────────────────────────────────────────

def test_valid_memory_launches_nothing_for_that_collect(world, http_client, monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    with psycopg.connect(settings.db_dsn) as c:
        sector_mem.seed(c, "ES", claude_enrich.MARKET_FACT_TYPE,
                        {"markets": [], "v": claude_enrich.MARKET_SCHEMA_V},
                        PROP_LAT, PROP_LON)
        c.commit()
    ai = FakeAI()
    res = _run(_prop(world, True), ai, http_client)
    steps = _job(res["job_id"])["steps"]
    assert "markets" not in steps["web_ahead"]["launched"]
    assert "activities" in steps["web_ahead"]["launched"]
    assert ai.messages.creates["markets"] == 0
    assert steps["markets"]["ok"] is True and _costs(res["job_id"])["markets"] == 0


# ── 8. Commerces de village ──────────────────────────────────────────────────

def _spy_launch(monkeypatch) -> list[tuple[list[str], bool]]:
    rec: list[tuple[list[str], bool]] = []
    real = web_ahead.WebAhead.launch

    def spy(self, jobs, **kw):
        clk = steptime.current()
        out = real(self, jobs, **kw)
        rec.append((out, clk is not None and "harvest" in clk.totals))
        return out
    monkeypatch.setattr(web_ahead.WebAhead, "launch", spy)
    return rec


def test_local_commerces_launched_only_when_void_and_after_harvest(world, http_client,
                                                                   monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    rec = _spy_launch(monkeypatch)
    ai = FakeAI()
    _run(_prop(world, True), ai, http_client)              # pharmacie vide
    first, later = rec[0], rec[1:]
    assert "local_commerces" not in first[0] and first[1] is False
    assert any("local_commerces" in names and after for names, after in later)
    assert ai.messages.creates["local_commerces"] == 1

    _wipe()
    rec.clear()
    ai = FakeAI()
    _run(_prop(world, True), ai, http_client, cats={"restaurant", "supermarket"})
    assert all("local_commerces" not in names for names, _a in rec)
    assert ai.messages.creates["local_commerces"] == 0


# ── 9. Plafond 1 ─────────────────────────────────────────────────────────────

# Ordre des appels de collecte de ce scénario, relevé sur le code d'AVANT V2-100 (9b574ae).
ORDER_BEFORE_V2_100 = ["rental_web", "reputed_sorties", "area_facts", "food_delivery",
                       "babysitter", "markets", "activities", "local_commerces",
                       "estancos"]


def test_cap_one_no_thread_and_pre_mission_order(world, http_client, monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 1)

    def no_pool(*_a, **_k):
        raise AssertionError("aucun fil au plafond 1")
    monkeypatch.setattr(web_ahead, "ThreadPoolExecutor", no_pool)
    ai = FakeAI()
    res = _run(_prop(world, True), ai, http_client)
    assert [n for n, _t in ai.messages.calls] == ORDER_BEFORE_V2_100
    assert all(t == "MainThread" for _n, t in ai.messages.calls)
    wa = _job(res["job_id"])["steps"]["web_ahead"]
    assert wa["parallel"] == 1 and wa["launched"] == [] and wa["unconsumed"] == []


# ── 10. Journal ──────────────────────────────────────────────────────────────

def test_journal_call_s_web_ahead_and_total(world, http_client, monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    res = _run(_prop(world, True), FakeAI(delay=0.1), http_client)
    steps = _job(res["job_id"])["steps"]
    wa = steps["web_ahead"]
    assert set(wa) == {"parallel", "launched", "waited_s", "unconsumed", "duration_s",
                       "redone", "reordered"}                   # V2-101
    assert wa["parallel"] == 4 and wa["unconsumed"] == [] and wa["redone"] == []
    for name in wa["launched"]:
        assert steps[name]["call_s"] >= 0.1, name        # durée de l'appel, dans son fil
        assert "duration_s" in steps[name]                # temps du fil principal
    assert steps["timing"]["total_s"] > 0
