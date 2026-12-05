"""V2-97b — juge et traduction en parallèle.

Ce qui est prouvé ici :
  * `parallel.run_all` rend les résultats dans l'ORDRE DES TÂCHES, quel que soit l'ordre
    d'arrivée ; au plafond 1, tout se passe dans le fil appelant ;
  * juge : même verdicts, mêmes essais (donc mêmes lignes `api_costs`) au plafond 1 et au
    plafond 4 avec des réponses qui arrivent dans le désordre ; un lot en échec n'emporte
    plus les autres (décision André V2-97b) et ses essais payés sont comptés ; un 429
    suivi d'un succès ne fait rien échouer ;
  * aucune écriture en base hors du fil principal (le pipeline du juge, base bouchonnée,
    vérifie le fil de CHAQUE écriture) ;
  * traduction : mêmes textes au plafond 1 et 4, une langue en échec n'emporte pas les
    autres, durée/appels/plafond écrits dans le job de traduction ;
  * durée : 8 appels d'1 s au plafond 4 ≈ 2 s.
"""
from __future__ import annotations

import random
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from enrich import claude_enrich, judge, parallel, pipeline  # noqa: E402
from enrich.settings import settings  # noqa: E402

PROP = {"name": "Villa", "city": "La Zenia", "country_code": "ES",
        "lat": 37.93, "lon": -0.73}


@pytest.fixture
def cap(monkeypatch):
    def _set(n: int) -> None:
        monkeypatch.setattr(settings, "ai_parallel", n)
    return _set


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(parallel, "_sleep", waits.append)
    return waits


def _pois(n: int) -> list[dict]:
    cats = ["supermarket", "restaurant", "pharmacy", "beach", "bar"]
    return [{"id": f"p{i:02d}", "name": f"Lieu {i}", "category_code": cats[i % 5],
             "drive_min": 3 + i % 7, "walk_min": 10 + i} for i in range(n)]


def _verdict_for(pid: str) -> dict:
    i = int(pid[1:])
    return {"id": pid, "verdict": "reject" if i % 4 == 0 else "keep",
            "confidence": 0.95 if i % 8 == 0 else 0.7, "reason": f"motif {pid}"}


def _ids(prompt: str) -> list[str]:
    return re.findall(r'id "([^"]+)"', prompt)


def _jittery_ask(fail_first: set[str] | None = None, *, sleep_max: float = 0.03):
    """Faux juge : répond après un délai ALÉATOIRE (réponses dans le désordre). Un lot
    contenant un id de `fail_first` lève UNE fois (ClaudeJSONError avec 2 essais payés)."""
    failed_once: set[str] = set()
    lock = threading.Lock()

    def ask(prompt):
        ids = _ids(prompt)
        time.sleep(random.uniform(0, sleep_max))
        key = ids[0]
        with lock:
            if fail_first and fail_first & set(ids) and key not in failed_once:
                failed_once.add(key)
                raise claude_enrich.ClaudeJSONError(
                    "illisible", attempts=[{"units": 7, "cost_cts": 0.07},
                                           {"units": 8, "cost_cts": 0.08}],
                    stop_reason="max_tokens")
        cost = round(0.01 * len(ids) + int(key[1:]) / 1000, 4)
        return ({"verdicts": [_verdict_for(i) for i in ids]},
                {"attempts": [{"units": 10 * len(ids), "cost_cts": cost}]})
    return ask


# ── run_all ───────────────────────────────────────────────────────────────────

def test_run_all_keeps_task_order_whatever_the_arrival_order():
    delays = [0.08, 0.0, 0.05, 0.01, 0.03]
    tasks = [(lambda d=d, i=i: (time.sleep(d), i)[1]) for i, d in enumerate(delays)]
    out = parallel.run_all(tasks, 4)
    assert [o.value for o in out] == [0, 1, 2, 3, 4]


def test_run_all_isolates_a_failing_task():
    def boom():
        raise ValueError("lot cassé")
    out = parallel.run_all([lambda: 1, boom, lambda: 3], 3)
    assert [o.ok for o in out] == [True, False, True]
    assert out[0].value == 1 and out[2].value == 3
    assert isinstance(out[1].error, ValueError)


def test_cap_one_runs_in_the_calling_thread_in_order():
    seen = []
    main = threading.current_thread()
    parallel.run_all([(lambda i=i: seen.append((i, threading.current_thread())))
                      for i in range(4)], 1)
    assert [i for i, _ in seen] == [0, 1, 2, 3]
    assert all(t is main for _, t in seen)


def test_eight_one_second_calls_at_cap_four_take_about_two_seconds():
    t0 = time.monotonic()
    parallel.run_all([(lambda: time.sleep(1.0)) for _ in range(8)], 4)
    elapsed = time.monotonic() - t0
    assert 1.9 <= elapsed < 3.0, elapsed


# ── juge : identique au séquentiel ────────────────────────────────────────────

def test_judge_same_result_sequential_and_parallel_out_of_order():
    pois = _pois(37)                                   # 3 lots de 15/15/7
    random.seed(1)
    s1: dict = {}
    v1, a1 = judge.judge_pois(PROP, pois, _jittery_ask(), batch_size=15, limit=1,
                              stats=s1)
    s4: dict = {}
    v4, a4 = judge.judge_pois(PROP, pois, _jittery_ask(), batch_size=15, limit=4,
                              stats=s4)
    assert v1 == v4 and len(v1) == 37
    assert a1 == a4                                    # mêmes essais, MÊME ORDRE
    assert s1 == {**s4, "parallel": 1} and s4["parallel"] == 4
    assert s4["batches"] == 3 and s4["failed_batches"] == 0 and s4["calls"] == 3


def test_judge_cap_one_without_failure_matches_pre_mission_behaviour():
    """Plafond 1, sans échec : chaque lot appelé dans l'ordre, dans le fil appelant,
    verdicts et essais comme le code d'avant V2-97b (boucle séquentielle)."""
    pois = _pois(31)
    calls: list[tuple[list[str], threading.Thread]] = []

    def ask(prompt):
        calls.append((_ids(prompt), threading.current_thread()))
        return ({"verdicts": [_verdict_for(i) for i in _ids(prompt)]},
                {"attempts": [{"units": 1, "cost_cts": 0.1}]})
    v, a = judge.judge_pois(PROP, pois, ask, batch_size=15, limit=1)
    # Référence : la boucle d'avant, écrite à la main.
    ref_v, ref_a = {}, []
    for i in range(0, 31, 15):
        batch = pois[i:i + 15]
        ref_v.update(judge.parse_verdicts(
            {"verdicts": [_verdict_for(p["id"]) for p in batch]}))
        ref_a.append({"units": 1, "cost_cts": 0.1})
    assert v == ref_v and a == ref_a
    assert [c[0] for c in calls] == [[p["id"] for p in pois[i:i + 15]]
                                     for i in range(0, 31, 15)]
    assert all(t is threading.current_thread() for _, t in calls)


# ── juge : un lot en échec ────────────────────────────────────────────────────

@pytest.mark.parametrize("limit", [1, 4])
def test_one_failed_batch_keeps_other_verdicts_and_counts_every_paid_attempt(limit):
    pois = _pois(45)                                   # 3 lots ; le 2e (p15…) casse
    stats: dict = {}
    v, attempts = judge.judge_pois(PROP, pois, _jittery_ask({"p15"}), batch_size=15,
                                   limit=limit, stats=stats)
    # Les lots 1 et 3 gardent LEURS verdicts ; le 2e est rattrapé par la passe retry.
    assert len(v) == 45
    for p in pois:
        assert v[p["id"]].reason == f"motif {p['id']}"
    # Coûts : 2 lots réussis + 2 essais payés du lot fautif + 1 rattrapage = 5 lignes.
    assert len(attempts) == 5
    assert {"units": 7, "cost_cts": 0.07} in attempts
    assert {"units": 8, "cost_cts": 0.08} in attempts
    assert stats["batches"] == 3 and stats["retry_batches"] == 1
    assert stats["failed_batches"] == 1 and stats["calls"] == 4
    assert stats["attempts"] == 5


def test_batch_failing_twice_gets_the_default_verdict_others_untouched():
    pois = _pois(30)

    def ask(prompt):
        ids = _ids(prompt)
        if "p15" in ids:
            raise RuntimeError("API en panne pour ce lot")
        return ({"verdicts": [_verdict_for(i) for i in ids]},
                {"attempts": [{"units": 1, "cost_cts": 0.5}]})
    stats: dict = {}
    v, attempts = judge.judge_pois(PROP, pois, ask, batch_size=15, limit=4, stats=stats)
    full, defaulted = judge.finalize_verdicts(pois, v)
    assert defaulted == [p["id"] for p in pois[15:]]
    assert all(full[f"p{i:02d}"] == judge.DEFAULT_VERDICT for i in range(15, 30))
    assert all(full[f"p{i:02d}"].reason == f"motif p{i:02d}" for i in range(15))
    assert len(attempts) == 1                          # seul le lot réussi a été payé
    assert stats["failed_batches"] == 2                # lot + son rattrapage


# ── « trop de requêtes » ──────────────────────────────────────────────────────

def _rate_limit_error(retry_after: str | None = "3"):
    headers = {"retry-after": retry_after} if retry_after else {}
    resp = httpx.Response(429, headers=headers,
                          request=httpx.Request("POST", "https://api.anthropic.com"))
    return anthropic.RateLimitError("trop de requêtes", response=resp, body=None)


class _FakeAI:
    """Client Anthropic factice : le premier appel de chaque prompt (« lot ») reçoit
    un 429, le suivant répond. Surface réelle : `messages.create`, `usage`, blocs texte."""

    def __init__(self, n_429: int = 1):
        self.n_429 = n_429
        self.seen: dict[str, int] = {}
        self.lock = threading.Lock()
        self.messages = self

    def create(self, *, model, max_tokens, messages):
        prompt = messages[0]["content"]
        ids = _ids(prompt)
        with self.lock:
            k = self.seen[ids[0]] = self.seen.get(ids[0], 0) + 1
        if k <= self.n_429:
            raise _rate_limit_error()
        import json
        text = json.dumps({"verdicts": [_verdict_for(i) for i in ids]})
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20),
                               stop_reason="end_turn")


def test_rate_limited_then_success_does_not_fail_the_judge(_no_wait):
    ai = _FakeAI(n_429=1)
    pois = _pois(30)

    def ask(prompt):
        return claude_enrich._ask_json(ai, prompt, max_tokens=4000)
    stats: dict = {}
    v, attempts = judge.judge_pois(PROP, pois, ask, batch_size=15, limit=4, stats=stats)
    assert len(v) == 30 and stats["failed_batches"] == 0
    assert len(attempts) == 2                          # un 429 n'est pas facturé
    assert _no_wait == [3.0, 3.0]                      # Retry-After respecté, par lot


def test_rate_limit_retry_is_bounded(monkeypatch, _no_wait):
    monkeypatch.setattr(settings, "ai_rate_limit_retries", 2)
    n = {"calls": 0}

    def always_429():
        n["calls"] += 1
        raise _rate_limit_error(retry_after=None)
    with pytest.raises(anthropic.RateLimitError):
        parallel.with_rate_limit_retry(always_429)
    assert n["calls"] == 3                             # 1 + 2 nouveaux essais
    assert _no_wait == [settings.ai_rate_limit_backoff_s,
                        settings.ai_rate_limit_backoff_s * 2]


def test_other_errors_are_not_retried(_no_wait):
    n = {"calls": 0}

    def bad():
        n["calls"] += 1
        raise ValueError("pas un 429")
    with pytest.raises(ValueError):
        parallel.with_rate_limit_retry(bad)
    assert n["calls"] == 1 and _no_wait == []


# ── pipeline du juge : écritures dans le fil principal ───────────────────────

class _RecordingDB:
    """Remplace les écritures de `pipeline._judge_and_publish_guest` : enregistre chaque
    écriture ET le fil qui la fait (aucune écriture ne doit quitter le fil principal)."""

    def __init__(self, pois):
        self.pois = pois
        self.writes: list[tuple] = []
        self.threads: set = set()

    def _w(self, *rec):
        self.threads.add(threading.current_thread())
        self.writes.append(rec)

    def patch(self, monkeypatch):
        db = pipeline.db
        monkeypatch.setattr(db, "load_pois_for_judge", lambda conn, pid: list(self.pois))
        monkeypatch.setattr(db, "apply_judge_verdict",
                            lambda conn, poi_id, status, meta: self._w(
                                "verdict", poi_id, status, meta["verdict"],
                                meta["confidence"], meta["reason"]))
        monkeypatch.setattr(db, "record_costs",
                            lambda conn, pid, jid, prov, op, att: self._w(
                                "costs", op, tuple((a["units"], a["cost_cts"])
                                                   for a in att)))
        monkeypatch.setattr(db, "job_step",
                            lambda conn, jid, step, state: self._w("step", step, state))
        monkeypatch.setattr(db, "publish_property",
                            lambda conn, pid, stage=None: self._w("publish", stage))


class _Conn:
    def commit(self):
        pass

    def rollback(self):
        pass


def _run_judge_pipeline(monkeypatch, cap_n, ask_impl):
    pois = _pois(40)
    rec = _RecordingDB(pois)
    rec.patch(monkeypatch)
    monkeypatch.setattr(settings, "ai_parallel", cap_n)
    ask_threads: set = set()

    def fake_ask_json(ai, prompt, *, max_tokens=None):
        ask_threads.add(threading.current_thread())
        return ask_impl(prompt)
    monkeypatch.setattr(claude_enrich, "_ask_json", fake_ask_json)
    summary = {"cost_cts": 0.0}
    pipeline._judge_and_publish_guest(_Conn(), {**PROP, "id": "prop-1"}, object(),
                                      "job-1", summary, True)
    return rec, summary, ask_threads


def test_pipeline_judge_identical_at_cap_1_and_4_and_writes_stay_in_main_thread(
        monkeypatch):
    random.seed(7)
    r1, s1, t1 = _run_judge_pipeline(monkeypatch, 1, _jittery_ask())
    r4, s4, t4 = _run_judge_pipeline(monkeypatch, 4, _jittery_ask())
    main = threading.current_thread()
    assert r1.threads == {main} and r4.threads == {main}     # écritures : fil principal
    assert t1 == {main} and main not in t4                   # appels : pool au plafond 4
    strip = [w for w in r1.writes if w[0] != "step"]
    assert strip == [w for w in r4.writes if w[0] != "step"]  # verdicts & coûts identiques
    assert s1["judge_approved"] == s4["judge_approved"]
    assert s1["judge_rejected"] == s4["judge_rejected"] > 0
    assert s1["judge"] == {**s4["judge"], "parallel": 1}
    step = next(w[2] for w in r4.writes if w[0] == "step" and w[1] == "judge")
    assert step["parallel"] == 4 and step["calls"] == 3 and step["batches"] == 3
    assert step["failed_batches"] == 0 and step["approved_by_default"] == 0


def test_pipeline_judge_one_failed_batch_is_reported_and_costed(monkeypatch):
    def ask(prompt):
        ids = _ids(prompt)
        if "p15" in ids:
            raise claude_enrich.ClaudeJSONError(
                "illisible", attempts=[{"units": 5, "cost_cts": 0.2}] * 2,
                stop_reason="max_tokens")
        return ({"verdicts": [_verdict_for(i) for i in ids]},
                {"attempts": [{"units": 10, "cost_cts": 0.3}]})
    rec, summary, _ = _run_judge_pipeline(monkeypatch, 4, ask)
    costs = next(w[2] for w in rec.writes if w[0] == "costs")
    # 2 lots réussis (0,3) + lot fautif (2 × 0,2) + rattrapage fautif (2 × 0,2).
    assert sorted(costs) == sorted([(10, 0.3)] * 2 + [(5, 0.2)] * 4)
    assert round(summary["cost_cts"], 4) == 1.4
    verdicts = {w[1]: w for w in rec.writes if w[0] == "verdict"}
    assert len(verdicts) == 40
    for i in range(40):
        w = verdicts[f"p{i:02d}"]
        if 15 <= i < 30:                                # lot fautif : défaut, conservé
            assert w[2] == "approved" and w[4] == 0.0
        else:                                           # autres lots : leur verdict
            assert w[5] == f"motif p{i:02d}"
    j = summary["judge"]
    assert j["failed_batches"] == 2 and j["approved_by_default"] == 15
    assert j["batches"] == 3 and j["retry_batches"] == 1
    step = next(w[2] for w in rec.writes if w[0] == "step" and w[1] == "judge")
    assert step["ok"] is True and step["approved_by_default"] == 15


# ── traduction (base réelle) ─────────────────────────────────────────────────

def _make_guest_with_texts(n_pois: int) -> str:
    from api import repo
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        prop = repo.create_guest_property(conn, name="T97b", city="La Zenia",
                                          country_code="ES", lat=37.93, lon=-0.73)
        pid = str(prop["id"])
        for i in range(n_pois):
            conn.execute(
                """INSERT INTO pois (property_id, category_code, name, geom,
                                     description_md, source, source_ref, status)
                   VALUES (%s, 'restaurant', %s,
                           ST_SetSRID(ST_MakePoint(-0.73, 37.93), 4326),
                           %s, 'osm', %s, 'approved')""",
                (pid, f"R{i}", f"Texte numéro {i}", f"n:t97b{i}"))
        conn.commit()
    return pid


def _translations(pid: str) -> tuple[dict, list]:
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        rows = conn.execute(
            """SELECT p.name, t.lang, t.description_md FROM poi_translations t
               JOIN pois p ON p.id = t.poi_id WHERE p.property_id = %s""",
            (pid,)).fetchall()
        pub = conn.execute("SELECT published_langs FROM properties WHERE id=%s",
                           (pid,)).fetchone()["published_langs"] or []
    return {(r["name"], r["lang"]): r["description_md"] for r in rows}, sorted(pub)


def _drop(pid: str) -> None:
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM api_costs WHERE property_id=%s", (pid,))
        conn.execute("DELETE FROM properties WHERE id=%s", (pid,))
        conn.commit()


class _SlowTranslator:
    def __init__(self, fail_lang: str | None = None):
        self.fail_lang = fail_lang
        self.threads: set = set()
        self.calls = 0
        self.lock = threading.Lock()

    def translate(self, texts, *, target_lang, source_lang):
        with self.lock:
            self.calls += 1
            self.threads.add(threading.current_thread())
        time.sleep(random.uniform(0, 0.02))
        if target_lang == self.fail_lang:
            raise RuntimeError("langue en panne")
        return ({k: f"[{target_lang}] {v}" for k, v in texts.items()},
                {"units": len(texts), "cost_cts": 0.01 * len(texts)})


def test_translation_same_texts_at_cap_1_and_4(monkeypatch):
    from enrich import translate
    monkeypatch.setattr(settings, "translate_batch_size", 3)
    results = {}
    for n in (1, 4):
        monkeypatch.setattr(settings, "ai_parallel", n)
        pid = _make_guest_with_texts(8)                # 8 textes → 3 lots par langue
        try:
            tr = _SlowTranslator()
            summary = translate.run(pid, target_langs=["en", "es", "de"], translator=tr)
            texts, pub = _translations(pid)
            with psycopg.connect(settings.db_dsn,
                                 row_factory=psycopg.rows.dict_row) as conn:
                costs = conn.execute(
                    "SELECT units, cost_cts FROM api_costs WHERE property_id=%s "
                    "AND operation='translate' ORDER BY units, cost_cts",
                    (pid,)).fetchall()
                steps = conn.execute("SELECT steps FROM enrichment_jobs WHERE id=%s",
                                     (summary["job_id"],)).fetchone()["steps"]
            results[n] = (texts, pub, [(c["units"], float(c["cost_cts"])) for c in costs],
                          summary["langs"])
            assert tr.calls == 9 and summary["chunks"] == 9 and summary["parallel"] == n
            assert steps["translate"]["parallel"] == n
            assert steps["translate"]["chunks"] == 9 and steps["translate"]["calls"] == 9
            assert steps["translate"]["duration_s"] >= 0
            assert steps["timing"]["total_s"] == steps["translate"]["duration_s"]
            if n == 4:
                assert threading.current_thread() not in tr.threads
        finally:
            _drop(pid)
    assert results[1] == results[4]
    texts, pub, costs, langs = results[4]
    assert pub == ["de", "en", "es"] and len(texts) == 24
    assert texts[("R3", "es")] == "[es] Texte numéro 3"
    assert len(costs) == 3                             # une ligne par langue, comme avant


def test_translation_one_failed_language_does_not_block_others(monkeypatch):
    from enrich import translate
    monkeypatch.setattr(settings, "translate_batch_size", 2)
    monkeypatch.setattr(settings, "ai_parallel", 4)
    pid = _make_guest_with_texts(5)
    try:
        summary = translate.run(pid, target_langs=["en", "de", "es"],
                                translator=_SlowTranslator(fail_lang="de"))
        texts, pub = _translations(pid)
    finally:
        _drop(pid)
    assert pub == ["en", "es"]
    assert str(summary["langs"]["de"]).startswith("failed")
    assert summary["langs"]["en"] == 5 and summary["langs"]["es"] == 5
    assert not any(lang == "de" for _, lang in texts)


def test_translation_rate_limited_chunk_then_success(monkeypatch, _no_wait):
    """ClaudeTranslator réel, client factice : un 429 puis un succès → lot traduit."""
    from enrich import translate
    import json as _j
    n = {"c": 0}

    class _Msgs:
        def create(self, *, model, max_tokens, messages):
            n["c"] += 1
            if n["c"] == 1:
                raise _rate_limit_error("1")
            payload = _j.loads(messages[0]["content"].rsplit("Objet à traduire :", 1)[-1])
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=_j.dumps(
                    {k: "T:" + v for k, v in payload.items()}))],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5))

    out, meta = translate.ClaudeTranslator(SimpleNamespace(messages=_Msgs())).translate(
        {"1": "a", "2": "b"}, target_lang="en", source_lang="fr")
    assert out == {"1": "T:a", "2": "T:b"} and meta["calls"] == 1
    assert _no_wait == [1.0]
