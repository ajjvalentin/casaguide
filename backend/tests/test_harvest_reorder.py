"""V2-101 — occuper l'attente des adresses réputées, et filet « trop de requêtes ».

Ce qui est prouvé ici (base réelle, API géo simulées, IA bouchonnée qui ENREGISTRE chaque
prompt) :
  1. équivalence : `CASAGUIDE_HARVEST_REORDER=0` puis `=1` (appel réputé lent) → mêmes
     fiches (tous les champs, catégorie comprise), mêmes faits de secteur, mêmes picks,
     mêmes lignes `api_costs`, mêmes `steps` hors durées, même ensemble de prompts et
     prompt de `describe_pois` identique au caractère près — sur un jeu qui contient un
     élément partagé « sorties » + autre (restaurant + sight), un partage par rebond
     (family_activity ↔ sight ↔ restaurant) et un partage entre deux catégories qui ne
     sont pas des « sorties » (supermarket ↔ pharmacy) ;
  2. le test d'équivalence VOIT le défaut : un réordre TOTAL (toutes les autres catégories
     avant les « sorties ») le fait échouer sur ce jeu ;
  3. l'attente est occupée : appel réputé lent + règle de service lente → durée du job
     inférieure à leur somme, règle de service commencée avant la fin de l'appel réputé ;
  4. hors condition, ordre de `wanted` : guide de logement, mémoire éditoriale valable,
     `WEB_PARALLEL=1`, interrupteur à 0, logement qui a déjà des fiches (motif journalisé) ;
  5. fiche `rental` existante dont la référence passe dans `bar` : résultat d'avant ;
  6. catégorie en échec de distances pendant la passe anticipée : même résultat ;
  7. filet 429 : refait sur place, aboutit, une ligne de coût, `redone` ; erreur
     persistante ; autre erreur (JSON) sans second appel ; essais payés comptés une fois.
"""
from __future__ import annotations

import collections
import json
import re
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from enrich import claude_enrich, parallel, pipeline, web_ahead  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests import sector_mem  # noqa: E402
from tests.test_ai_parallel import _rate_limit_error  # noqa: E402
from tests.test_pipeline import (NOMINATIM, PROP_LAT, PROP_LON,  # noqa: E402
                                 _osrm_payload)
from tests.test_web_ahead import (WebFake, _costs, _job, _prop, _strip,  # noqa: E402
                                  _wipe, collect_of, world)  # noqa: F401 — fixture

# ── Monde : éléments OSM, dont des éléments PARTAGÉS entre catégories ────────

def _node(i, lat, lon, **tags):
    return {"type": "node", "id": i, "lat": lat, "lon": lon, "tags": tags}


ELEMENTS = [
    _node(111, 37.9950, -0.7130, name="Hospital Universitario de Torrevieja",
          amenity="hospital", phone="+34 965 72 12 00"),
    _node(333, 37.9290, -0.7470, name="La Marejada", amenity="restaurant",
          website="https://lamarejada.example", cuisine="seafood"),
    _node(334, 37.9295, -0.7480, name="Bar Tito", amenity="bar"),
    _node(335, 37.9300, -0.7490, name="Café Central", amenity="cafe"),
    # Partage « sorties » + autre : un restaurant étiqueté aussi site touristique.
    _node(400, 37.9285, -0.7465, name="Torre Mirador", amenity="restaurant",
          tourism="attraction", phone="+34 966 400 400"),
    # Partage PAR REBOND : aire de jeux + site touristique (sight ↔ family_activity).
    _node(401, 37.9270, -0.7440, name="Parque de la Torre", tourism="attraction",
          leisure="playground"),
    # Partage entre deux catégories qui ne sont PAS des « sorties ».
    _node(402, 37.9305, -0.7505, name="Farmacia Supermercado Sol", shop="supermarket",
          amenity="pharmacy", phone="+34 966 402 402"),
    _node(222, 37.9310, -0.7510, name="Mercadona", shop="supermarket"),
    # Catégories de service (règles de service, longues en production).
    _node(403, 37.9320, -0.7520, name="Rent Costa", amenity="car_rental"),
    _node(404, 37.9325, -0.7525, name="Lavandería Sol", shop="laundry"),
]

CATS = {"hospital", "restaurant", "bar", "cafe", "sight", "family_activity",
        "supermarket", "pharmacy", "rental", "laundry"}


def _overpass(query: str, elements) -> dict:
    """Union des éléments dont une étiquette figure parmi les sélecteurs de la requête —
    comme Overpass ; le pipeline re-ventile par catégorie (un élément peut en servir
    plusieurs, c'est le cas étudié)."""
    return {"elements": [el for el in elements
                         if any(f'"{k}"="{v}"' in query for k, v in el["tags"].items())]}


def _client(elements=ELEMENTS):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "nominatim" in url:
            return httpx.Response(200, json=NOMINATIM)
        if "overpass" in url:
            import urllib.parse
            body = urllib.parse.unquote_plus(request.read().decode())
            return httpx.Response(200, json=_overpass(body, elements))
        if "/table/v1/" in url:
            return httpx.Response(200, json=_osrm_payload(url))
        return httpx.Response(404)
    settings.politeness_delay_s = 0
    return httpx.Client(transport=httpx.MockTransport(handler))


# ── IA : bouchon déterministe qui enregistre chaque prompt ───────────────────

class RecFake(WebFake):
    """`WebFake` (V2-100) + : délai PAR collecte (l'appel réputé lent), délai des règles
    de service, et journal de CHAQUE prompt reçu (avec l'instant de début et de fin)."""

    def __init__(self, *, delays: dict | None = None, service_delay: float = 0.0,
                 fail_always: str | None = None, **kw):
        super().__init__(**kw)
        self.delays = delays or {}
        self.service_delay = service_delay
        self.fail_always = fail_always
        self.prompts: list[str] = []
        self.spans: list[tuple[str, float, float]] = []

    def create(self, *, model, max_tokens, messages, tools=None, **kwargs):
        prompt = messages[0]["content"]
        name = collect_of(prompt) or ("service_rules" if "QUALIFIES des lieux" in prompt
                                      else None)
        with self.lock:
            self.prompts.append(prompt)
        t0 = time.monotonic()
        try:
            if name == "service_rules":
                time.sleep(self.service_delay)
            elif name in self.delays:
                time.sleep(self.delays[name])
            if name is not None and name == self.fail_always:
                with self.lock:
                    self.creates[name] += 1
                    self.calls.append((name, threading.current_thread().name))
                raise _rate_limit_error("1")
            return super().create(model=model, max_tokens=max_tokens, messages=messages,
                                  tools=tools, **kwargs)
        finally:
            with self.lock:
                self.spans.append((name or "?", t0, time.monotonic()))


class FakeAI:
    def __init__(self, **kw):
        self.messages = RecFake(**kw)


def _reputed_places():
    return [{"name": "Torre Mirador", "category": "restaurant",
             "address": "Paseo de la Torre 1, La Zenia",
             "reason": "Vue sur la baie, poisson du jour.", "phone": "+34 966 400 400",
             "source_url": "https://guide.example/restos", "verified_on": "2026-12-01"},
            {"name": "Brown's Cocktail Bar", "category": "bar",
             "address": "Calle Brown 1, La Zenia", "reason": "Cocktails réputés.",
             "phone": "+34 966 111 222", "website": "https://browns.example",
             "source_url": "https://guide.example/bares", "verified_on": "2026-12-01"}]


def _ai(**kw):
    kw.setdefault("reputed_places", _reputed_places())
    return FakeAI(**kw)


# ── Instantané COMPLET de ce que la génération a écrit ───────────────────────

_VOLATILE = {"id", "property_id", "created_at", "updated_at", "fetched_at", "status_at",
             "last_checked_at", "last_attempt_at", "source_state_since", "pick_id"}
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _clean(v):
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items() if k not in _VOLATILE}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, str):
        return _UUID.sub("<uuid>", v)
    return v


def _describe_prompt(prompts: list[str]) -> list[str]:
    head = claude_enrich._POI_PROMPT.split("{")[0]
    return [p for p in prompts if p.startswith(head)]


def _snapshot(pid: str, job_id: str, ai) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        pois = sorted(json.dumps(_clean({**r, "geom": None, "lat": round(r["lat"], 7),
                                         "lon": round(r["lon"], 7)}),
                                 sort_keys=True, default=str)
                      for r in c.execute("SELECT *, ST_Y(geom) lat, ST_X(geom) lon "
                                         "FROM pois WHERE property_id = %s", (pid,)))
        facts = sorted(json.dumps(_clean(r["content"]), sort_keys=True) + r["fact_type"]
                       for r in c.execute("SELECT fact_type, content FROM area_facts "
                                          "WHERE country_code = 'ES'"))
        picks = sorted(json.dumps(_clean(dict(r)), sort_keys=True, default=str)
                       for r in c.execute(
                           "SELECT name, category, reason, phone, website, locality, "
                           "round(ST_Y(geom)::numeric, 7) lat, "
                           "round(ST_X(geom)::numeric, 7) lon FROM editorial_picks "
                           "WHERE country_code = 'ES'"))
        costs = collections.Counter(
            (r["provider"], r["operation"], r["units"], str(r["cost_cts"]))
            for r in c.execute("SELECT provider, operation, units, cost_cts FROM api_costs"
                               " WHERE job_id = %s", (job_id,)))
    steps = dict(_job(job_id)["steps"])
    steps.pop("timing", None)
    wa = steps.pop("web_ahead", None) or {}
    steps["web_ahead"] = {k: v for k, v in wa.items() if k != "reordered"}
    return {"pois": pois, "facts": facts, "picks": picks, "costs": costs,
            "steps": _clean(_strip(steps)),
            "prompts": collections.Counter(_UUID.sub("<uuid>", p)
                                           for p in ai.messages.prompts),
            "describe": _describe_prompt(ai.messages.prompts)}


def _gen(world, monkeypatch, *, reorder: bool, guest: bool = True, cats=CATS,
         client=None, pre=None, ai_kw=None):
    _wipe()
    monkeypatch.setattr(settings, "harvest_reorder", reorder)
    pid = _prop(world, guest)
    if pre:
        pre(pid)
    ai = _ai(**(ai_kw or {"delays": {"reputed_sorties": 0.6}}))
    with (client or _client()) as http:
        res = pipeline.run(pid, use_claude=True, trigger="guest" if guest else "initial",
                           only_categories=cats, http_client=http, anthropic_client=ai)
    return pid, res, ai


def _reordered(job_id: str) -> dict:
    return _job(job_id)["steps"]["web_ahead"]["reordered"]


@pytest.fixture(autouse=True)
def _cap4(monkeypatch):
    monkeypatch.setattr(settings, "web_parallel", 4)
    monkeypatch.setattr(settings, "shisha_enabled", False)


def _assert_same(a: dict, b: dict) -> None:
    for key in ("pois", "facts", "picks", "costs", "steps", "prompts", "describe"):
        assert a[key] == b[key], key


# ── 1. Équivalence (bloquant) ────────────────────────────────────────────────

def test_reorder_gives_identical_guide_on_shared_elements(world, monkeypatch):
    snaps, notes = {}, {}
    for reorder in (False, True):
        pid, res, ai = _gen(world, monkeypatch, reorder=reorder)
        snaps[reorder] = _snapshot(pid, res["job_id"], ai)
        notes[reorder] = _reordered(res["job_id"])
    # Le jeu contient bien les trois cas exigés, et le réordre a bien eu lieu.
    note = notes[True]
    assert note["applied"] is True
    retained = {r["category"]: r["reason"] for r in note["retained"]}
    assert retained["restaurant"] == retained["bar"] == retained["cafe"] == "sorties"
    assert retained["sight"].startswith("partage avec restaurant (osm:node/400)")
    assert retained["family_activity"].startswith("partage avec sight (osm:node/401)")
    assert {"hospital", "supermarket", "pharmacy", "rental", "laundry"} \
        <= set(note["advanced"])
    assert notes[False] == {"applied": False, "reason": "interrupteur à 0"}
    # Les trois fiches partagées : une seule fiche chacune, dans la catégorie d'origine.
    shared = [json.loads(p) for p in snaps[True]["pois"]
              if json.loads(p)["source_ref"] in ("node/400", "node/401", "node/402")]
    assert {(p["source_ref"], p["category_code"]) for p in shared} == {
        ("node/400", "restaurant"), ("node/401", "family_activity"),
        ("node/402", "pharmacy")}
    assert len(snaps[True]["describe"]) == 1
    _assert_same(snaps[False], snaps[True])


# ── 2. Le test voit le défaut ────────────────────────────────────────────────

def test_total_reorder_would_be_caught(world, monkeypatch):
    """Réordre TOTAL (toutes les autres catégories avant les « sorties », sans tenir
    compte des partages) : le test d'équivalence échoue sur ce jeu."""
    _pid, res0, ai0 = _gen(world, monkeypatch, reorder=False)
    base = _snapshot(_pid, res0["job_id"], ai0)

    def total(wanted, grouped, *, reputed_pending, had_pois):
        if not reputed_pending:
            return wanted, None
        s = set(claude_enrich.EDITORIAL_SORTIES)
        early = [c for c in wanted if c["code"] not in s]
        late = [c for c in wanted if c["code"] in s]
        return early + late, {"applied": True, "advanced": [c["code"] for c in early],
                              "retained": []}
    monkeypatch.setattr(pipeline, "harvest_order", total)
    pid, res, ai = _gen(world, monkeypatch, reorder=True)
    bad = _snapshot(pid, res["job_id"], ai)
    with pytest.raises(AssertionError):
        _assert_same(base, bad)
    cats = {json.loads(p)["source_ref"]: json.loads(p)["category_code"]
            for p in bad["pois"]}
    assert cats["node/400"] == "sight"          # la fiche a changé de catégorie


# ── 3. L'attente est occupée ─────────────────────────────────────────────────

def test_wait_is_used_by_service_rules(world, monkeypatch):
    reputed, service = 1.2, 0.5
    t0 = time.monotonic()
    _pid, res, ai = _gen(world, monkeypatch, reorder=True,
                         ai_kw={"delays": {"reputed_sorties": reputed},
                                "service_delay": service})
    elapsed = time.monotonic() - t0
    spans = ai.messages.spans
    rep_end = max(e for n, _s, e in spans if n == "reputed_sorties")
    svc_start = min(s for n, s, _e in spans if n == "service_rules")
    assert svc_start < rep_end                 # règle de service pendant l'appel réputé
    svc_total = sum(e - s for n, s, e in spans if n == "service_rules")
    assert svc_total >= 2 * service * 0.9      # loueurs ET laveries
    assert elapsed < reputed + svc_total, (elapsed, reputed, svc_total)
    assert _reordered(res["job_id"])["applied"] is True


# ── 4. Hors condition : ordre de `wanted` ────────────────────────────────────

def _spy_order(monkeypatch) -> list[str]:
    seen: list[str] = []
    real = pipeline.db.existing_pois_for_dedup

    def spy(conn, property_id, category):
        seen.append(category)
        return real(conn, property_id, category)
    monkeypatch.setattr(pipeline.db, "existing_pois_for_dedup", spy)
    return seen


def _wanted_order(seen: list[str]) -> list[str]:
    return sorted(seen)          # `wanted` suit `poi_categories ORDER BY code`


@pytest.mark.parametrize("case", ["logement", "memoire", "parallel1", "interrupteur",
                                  "fiches"])
def test_order_unchanged_outside_condition(world, monkeypatch, case):
    seen = _spy_order(monkeypatch)
    kw: dict = {"reorder": case != "interrupteur"}
    if case == "logement":
        kw["guest"] = False
    if case == "parallel1":
        monkeypatch.setattr(settings, "web_parallel", 1)
    if case == "memoire":
        def pre(_pid):
            with psycopg.connect(settings.db_dsn) as c:
                fid = sector_mem.seed(c, "ES", pipeline.REPUTED_FACT_TYPE,
                                      {"v": pipeline.REPUTED_SCHEMA_V}, PROP_LAT, PROP_LON)
                c.execute(
                    """INSERT INTO editorial_picks (sector_fact_id, country_code, city,
                           city_norm, name, name_norm, category, reason, geom, last_seen)
                       VALUES (%s, 'ES', 'Orihuela Costa', 'orihuela costa', 'Casa Pepe',
                               'casa pepe', 'restaurant', 'Paella.',
                               ST_SetSRID(ST_MakePoint(%s, %s), 4326), now())""",
                    (fid, PROP_LON + 0.001, PROP_LAT))
                c.commit()
        kw["pre"] = pre
    if case == "fiches":
        def pre(pid):
            with psycopg.connect(settings.db_dsn) as c:
                c.execute("""INSERT INTO pois (property_id, category_code, name, geom,
                                               source, status)
                             VALUES (%s, 'beach', 'Playa propia',
                                     ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'owner',
                                     'approved')""", (pid, PROP_LON, PROP_LAT))
                c.commit()
        kw["pre"] = pre
    _pid, res, _ai = _gen(world, monkeypatch, **kw)
    assert seen and seen == _wanted_order(seen)
    note = _reordered(res["job_id"])
    assert note["applied"] is False
    assert note["reason"] == {"logement": "aucun appel réputé en attente",
                              "memoire": "aucun appel réputé en attente",
                              "parallel1": "aucun appel réputé en attente",
                              "interrupteur": "interrupteur à 0",
                              "fiches": "fiches existantes"}[case]


def test_order_is_reordered_in_condition(world, monkeypatch):
    seen = _spy_order(monkeypatch)
    _gen(world, monkeypatch, reorder=True)
    sorties_pos = [i for i, c in enumerate(seen) if c in claude_enrich.EDITORIAL_SORTIES]
    assert seen != _wanted_order(seen)
    assert all(seen.index(c) < sorties_pos[0] for c in ("rental", "laundry", "supermarket"))


# ── 5. Fiche existante d'une génération précédente (canal hors `grouped`) ────

def test_existing_rental_fiche_whose_ref_moves_to_bar_is_unchanged(world, monkeypatch):
    """Fiche `rental` suggérée d'un guide précédent (node/500) ; aujourd'hui node/500 est
    un bar. Le logement a des fiches → ordre d'origine → même résultat qu'avant V2-101."""
    elements = ELEMENTS + [_node(500, 37.9290, -0.7500, name="Rent & Bar",
                                 amenity="bar", phone="+34 966 500 500")]

    def pre(pid):
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("""INSERT INTO pois (property_id, category_code, name, geom, source,
                                           source_ref, status)
                         VALUES (%s, 'rental', 'Rent Bar', ST_SetSRID(ST_MakePoint(
                                 -0.7500, 37.9290), 4326), 'osm', 'node/500',
                                 'suggested')""", (pid,))
            c.commit()
    snaps = {}
    for reorder in (False, True):
        pid, res, ai = _gen(world, monkeypatch, reorder=reorder, pre=pre,
                            client=_client(elements))
        snaps[reorder] = _snapshot(pid, res["job_id"], ai)
        if reorder:
            assert _reordered(res["job_id"]) == {"applied": False,
                                                 "reason": "fiches existantes"}
    _assert_same(snaps[False], snaps[True])
    assert any('"node/500"' in p and '"rental"' in p for p in snaps[True]["pois"])


# ── 6. Catégorie en échec de distances pendant la passe anticipée ────────────

def test_distance_failure_in_advanced_pass_same_result(world, monkeypatch):
    real = pipeline._distances

    def distances(origin, pois, client=None):
        if any(p.get("name") == "Lavandería Sol" for p in pois):
            raise RuntimeError("panne OSRM")
        return real(origin, pois, client=client)
    monkeypatch.setattr(pipeline, "_distances", distances)
    out = {}
    for reorder in (False, True):
        pid, res, ai = _gen(world, monkeypatch, reorder=reorder)
        out[reorder] = (_snapshot(pid, res["job_id"], ai), res["failed_categories"],
                        list(res["categories"]), list(res))
        if reorder:
            assert "laundry" in _reordered(res["job_id"])["advanced"]
    assert "laundry" in out[True][1]
    _assert_same(out[False][0], out[True][0])
    assert out[False][1:] == out[True][1:]     # échecs, ordre des clés compris


# ── 7. Filet « trop de requêtes » ────────────────────────────────────────────

@pytest.fixture()
def no_retry(monkeypatch):
    monkeypatch.setattr(settings, "ai_rate_limit_retries", 0)
    monkeypatch.setattr(parallel, "_sleep", lambda _s: None)


def test_rate_limited_ahead_call_is_redone_in_main_thread(world, monkeypatch, no_retry):
    _pid, res, ai = _gen(world, monkeypatch, reorder=True,
                         ai_kw={"rate_limit_once": "markets"})
    calls = [t for n, t in ai.messages.calls if n == "markets"]
    assert len(calls) == 2
    assert calls[0].startswith("casaguide-web") and calls[1] == "MainThread"
    steps = _job(res["job_id"])["steps"]
    assert steps["markets"]["ok"] is True and steps["markets"]["created"] == 1
    assert _costs(res["job_id"])["markets"] == 1          # le 429 n'est pas facturé
    assert steps["web_ahead"]["redone"] == [
        {"step": "markets", "status": 429, "ok": True, "cost_cts": 0.0}]


def test_rate_limited_ahead_call_persistent_error(world, monkeypatch, no_retry):
    _pid, res, ai = _gen(world, monkeypatch, reorder=True,
                         ai_kw={"fail_always": "markets"})
    assert ai.messages.creates["markets"] == 2            # anticipé + refait, pas plus
    job = _job(res["job_id"])
    assert job["status"] == "done"
    assert job["steps"]["markets"]["ok"] is False and "error" in job["steps"]["markets"]
    assert _costs(res["job_id"])["markets"] == 0
    assert job["steps"]["web_ahead"]["redone"] == [
        {"step": "markets", "status": 429, "ok": False, "cost_cts": 0.0}]


def test_other_error_is_not_redone(world, monkeypatch, no_retry):
    _pid, res, ai = _gen(world, monkeypatch, reorder=True,
                         ai_kw={"markets_malformed": True})
    assert ai.messages.creates["markets"] == settings.web_search_max_attempts
    assert all(t.startswith("casaguide-web") for n, t in ai.messages.calls
               if n == "markets")
    steps = _job(res["job_id"])["steps"]
    assert steps["markets"]["ok"] is False and steps["web_ahead"]["redone"] == []
    assert _costs(res["job_id"])["markets"] == settings.web_search_max_attempts


class _PaidRateLimit(Exception):
    """429 arrivé APRÈS des essais payés (ex. 2e essai d'un JSON régénéré)."""
    status_code = 429

    def __init__(self, attempts):
        super().__init__("trop de requêtes")
        self.attempts = attempts


def test_paid_attempts_of_refused_call_counted_once(world, monkeypatch, no_retry):
    real = claude_enrich.fetch_markets
    paid = [{"units": 1400, "cost_cts": 1.5, "web_searches": 2}]
    state = {"n": 0}

    def fetch_markets(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise _PaidRateLimit(paid)
        return real(*a, **k)
    monkeypatch.setattr(claude_enrich, "fetch_markets", fetch_markets)
    _pid, res, _ai = _gen(world, monkeypatch, reorder=True)
    assert state["n"] == 2
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        rows = c.execute("SELECT units, cost_cts FROM api_costs WHERE job_id = %s AND "
                         "operation = 'markets' ORDER BY units", (res["job_id"],)
                         ).fetchall()
    assert [(r["units"], float(r["cost_cts"])) for r in rows].count((1400, 1.5)) == 1
    assert len(rows) == 2                        # l'essai payé refusé + l'appel refait
    wa = _job(res["job_id"])["steps"]["web_ahead"]
    assert wa["redone"] == [{"step": "markets", "status": 429, "ok": True,
                             "cost_cts": 1.5}]


def test_web_ahead_take_unit():
    """Unitaire : seul un 429/529 est refait ; une autre erreur est relevée telle quelle."""
    wa = web_ahead.WebAhead(limit=2)
    try:
        wa.launch([("a", 1, lambda: (_ for _ in ()).throw(_rate_limit_error("1"))),
                   ("b", 1, lambda: (_ for _ in ()).throw(ValueError("json")))])
        assert wa.pending("a") and wa.pending("b") and not wa.pending("c")
        assert wa.take("a", 1, lambda: "refait") == "refait"
        assert not wa.pending("a")
        with pytest.raises(ValueError):
            wa.take("b", 1, lambda: pytest.fail("pas de second appel"))
        assert [(r.name, r.status, r.ok) for r in wa.redone] == [("a", 429, True)]
    finally:
        wa.close()
