"""V2-112 — une réponse TRONQUÉE n'est jamais rejouée à l'identique (`_json_retry`).

Constat (8/12, qualification de l'Espagne) : à Barcelone, la collecte des estancos
échouait quatre fois sur quatre (`stop_reason=max_tokens`, `Expecting ',' delimiter`) —
le second essai repartait avec le MÊME plafond de sortie, condamné d'avance et payé ; le
guide était retenu sans fin (V2-107), le pays coupé au deuxième.

Règle : (1) un essai tronqué relance avec un plafond doublé, borné par
`CASAGUIDE_JSON_RETRY_MAX_TOKENS` ; (2) tronqué jusqu'au bout → les objets ENTIERS déjà
reçus sont gardés, l'objet coupé écarté, `truncated: true` — pas une panne ; (3) la
récupération ne vaut que pour une troncature ; (4) une réponse qui tenait déjà dans la
limite : requêtes, coûts, journal et écritures identiques au HEAD (c38968f).

Client Claude simulé (surface lue par le code, SDK 0.116 — cf. `test_mock_fidelity.py`).
Les tests marqués « base » tournent contre la base réelle ; aucun réseau.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from enrich import claude_enrich as ce, sector, web_location  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests import v2112_scenario as S  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "v2112_equivalence_c38968f.json"


def _estancos(n: int) -> list[dict]:
    return [{"name": f"Estanco nº {i}", "place_address": f"Carrer de Balmes {i}, Barcelona",
             "phone": "", "website": "", "source_url": f"https://e{i}.test",
             "verified_on": "2026-12-08"} for i in range(1, n + 1)]


def cut_at(max_tokens: int, n: int = 400) -> str:
    """Une liste d'estancos plus LONGUE que toute limite, coupée là où le plafond coupe
    (≈ 3 caractères par jeton) — la forme exacte du constat de Barcelone."""
    full = json.dumps({"estancos": _estancos(n)}, ensure_ascii=False, indent=1)
    return full[:max_tokens * 3]


class Script:
    """Client simulé : `respond(max_tokens) -> message`, requêtes enregistrées."""

    def __init__(self, respond):
        self.calls: list[int] = []
        outer = self

        class _M:
            def create(self, *, model, max_tokens, messages, tools=None, **kw):
                outer.calls.append(max_tokens)
                return respond(max_tokens)
        self.messages = _M()


# ── 1. La relance part avec un plafond doublé ────────────────────────────────

def test_cut_at_4000_then_complete_at_8000_succeeds_both_costs_counted():
    full = json.dumps({"estancos": _estancos(3)})

    def respond(mt):
        if mt < 8000:
            return S.web_msg(full[:200], stop_reason="max_tokens", out_tokens=mt)
        return S.web_msg(full, out_tokens=900)
    cli = Script(respond)
    data, meta = ce._ask_web_search_json(cli, "p", city="Barcelona", country_code="ES",
                                         max_tokens=4000)
    assert cli.calls == [4000, 8000]
    assert len(data["estancos"]) == 3 and "truncated" not in meta
    assert len(meta["attempts"]) == 2                     # les DEUX essais sont payés
    assert meta["cost_cts"] == round(sum(a["cost_cts"] for a in meta["attempts"]), 4)
    assert meta["max_tokens"] == [4000, 8000]


def test_plain_path_without_web_also_doubles():
    """Motif COMMUN : le chemin sans recherche web (`_ask_json`) suit la même règle."""
    full = json.dumps({"verdicts": [{"id": "a", "keep": True}]})

    def respond(mt):
        return S.web_msg(full[:10] if mt < 4000 else full,
                         stop_reason="max_tokens" if mt < 4000 else "end_turn")
    cli = Script(respond)
    data, meta = ce._ask_json(cli, "p", max_tokens=2000)
    assert cli.calls == [2000, 4000] and data["verdicts"][0]["id"] == "a"


def test_ceiling_bounds_the_growth(monkeypatch):
    monkeypatch.setattr(settings, "json_retry_max_tokens", 6000)
    monkeypatch.setattr(settings, "web_search_max_attempts", 3)
    cli = Script(lambda mt: S.web_msg(cut_at(mt), stop_reason="max_tokens"))
    ce._ask_web_search_json(cli, "p", city="B", country_code="ES", max_tokens=4000)
    assert cli.calls == [4000, 6000, 6000]
    # Un plafond de départ déjà AU-DESSUS du plafond réglable n'est jamais abaissé.
    cli = Script(lambda mt: S.web_msg(cut_at(mt), stop_reason="max_tokens"))
    ce._ask_web_search_json(cli, "p", city="B", country_code="ES", max_tokens=8000)
    assert cli.calls == [8000, 8000, 8000]


def test_number_of_attempts_unchanged():
    cli = Script(lambda mt: S.web_msg(cut_at(mt), stop_reason="max_tokens"))
    ce._ask_web_search_json(cli, "p", city="B", country_code="ES", max_tokens=4000)
    assert len(cli.calls) == settings.web_search_max_attempts == 2


# ── 2. Tronqué jusqu'au bout : les objets entiers, rien d'autre ──────────────

def test_cut_up_to_ceiling_keeps_whole_objects_only(monkeypatch):
    monkeypatch.setattr(settings, "web_search_max_attempts", 3)
    cli = Script(lambda mt: S.web_msg(cut_at(mt), stop_reason="max_tokens"))
    data, meta = ce._ask_web_search_json(cli, "p", city="B", country_code="ES",
                                         max_tokens=4000)
    assert cli.calls == [4000, 8000, settings.json_retry_max_tokens]
    whole = data["estancos"]
    assert meta["truncated"] is True and meta["truncated_kept"] == len(whole) > 0
    # Chaque objet gardé est IDENTIQUE à celui de la réponse complète (rien de coupé)…
    ref = {e["name"]: e for e in _estancos(400)}
    assert all(e == ref[e["name"]] for e in whole)
    # … et l'objet coupé n'est pas là : ce sont exactement les premiers, dans l'ordre.
    assert [e["name"] for e in whole] == [f"Estanco nº {i}"
                                         for i in range(1, len(whole) + 1)]
    assert len(meta["attempts"]) == 3


def test_fetch_estancos_marks_the_fact_truncated():
    cli = Script(lambda mt: S.web_msg(cut_at(mt), stop_reason="max_tokens"))
    facts, meta = ce.fetch_estancos("L'Eixample, Barcelona", "ES", cli, today="2026-12-08")
    fact = facts[ce.ESTANCO_FACT_TYPE]
    assert fact["truncated"] is True and fact["truncated_kept"] == meta["truncated_kept"]
    assert fact["v"] == ce.ESTANCO_SCHEMA_V                  # version INCHANGÉE
    assert len(fact["estancos"]) == fact["raw"] == meta["truncated_kept"]


def test_nothing_whole_fails_as_at_head():
    """Coupé dans le PREMIER objet : rien de complet → l'échec d'aujourd'hui."""
    cut = '{"estancos": [{"name": "Estanco nº 1", "place_address": "Carrer'
    cli = Script(lambda mt: S.web_msg(cut, stop_reason="max_tokens"))
    with pytest.raises(ce.ClaudeJSONError) as e:
        ce._ask_web_search_json(cli, "p", city="B", country_code="ES", max_tokens=4000)
    assert str(e.value) == ("Réponse web_search non parsable après 2 essai(s) "
                            "(stop_reason=max_tokens)")
    assert e.value.stop_reason == "max_tokens" and len(e.value.attempts) == 2


def test_invalid_json_not_truncated_keeps_head_behaviour():
    """JSON invalide SANS troncature : même plafond rejoué, aucune récupération — même
    s'il y aurait des objets entiers à prendre."""
    bad = '{"estancos": [{"name": "A", "source_url": "https://a"}, oops'
    cli = Script(lambda mt: S.web_msg(bad, stop_reason="end_turn"))
    with pytest.raises(ce.ClaudeJSONError) as e:
        ce._ask_web_search_json(cli, "p", city="B", country_code="ES", max_tokens=4000)
    assert cli.calls == [4000, 4000]
    assert str(e.value).endswith("(stop_reason=end_turn)")


def test_truncation_is_noted_for_the_job_step():
    """Dans une collecte de job (`web_location.scope`), la troncature est notée pour
    l'étape — posée dans `steps.<étape>` au bilan de fin de job."""
    log_ = web_location.JobLog()
    cli = Script(lambda mt: S.web_msg(cut_at(mt), stop_reason="max_tokens"))
    with web_location.scope(log_, "estancos"):
        _d, meta = ce._ask_web_search_json(cli, "p", city="B", country_code="ES",
                                           max_tokens=4000)
    assert log_.truncated == {"estancos": meta["truncated_kept"]}


# ── 3. La récupération, pure ─────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected, n", [
    # Objet coupé au milieu d'une chaîne qui contient des accolades et des guillemets.
    ('{"a": [{"n": "x}{\\"y"}, {"n": "z", "u": "htt', {"a": [{"n": 'x}{"y'}]}, 1),
    # Clôture de code + prose : comme `_parse_strict_json`.
    ('```json\n{"a": [{"n": 1}, {"n": 2}, {"n"', {"a": [{"n": 1}, {"n": 2}]}, 2),
    # Clés entières AVANT la liste coupée : gardées ; objets imbriqués entiers.
    ('{"note": "ok", "a": [{"n": {"k": [1, 2]}}, {"n": {"k": [3',
     {"note": "ok", "a": [{"n": {"k": [1, 2]}}]}, 1),
    # Éléments qui ne sont pas des objets : écartés (un nombre coupé se lirait entier).
    ('{"a": [{"n": 1}, 12, "s", {"n": 2}, 12', {"a": [{"n": 1}, {"n": 2}]}, 2),
    # Liste ENTIÈRE, coupure plus loin (clé suivante) : la liste reste, la suite non.
    ('{"a": [{"n": 1}], "note": "coup', {"a": [{"n": 1}]}, 1),
])
def test_salvage_keeps_whole_objects(text, expected, n):
    assert ce.salvage_truncated_json(text) == (expected, n)


@pytest.mark.parametrize("text", [
    "", "pas du JSON", '{"a": [', '{"a": [{"n": 1', '{"a": "chaîne coup',
    '{"a": {"k": [{"n": 1}, {"n"',            # liste coupée dans un objet, pas une racine
    '[{"n": 1}, {"n": 2',                     # racine qui n'est pas un objet
    '{"facts": {"x": 1}, "y": 2',             # aucune liste d'objets
])
def test_salvage_nothing_recoverable(text):
    assert ce.salvage_truncated_json(text) is None


def test_truncation_mark_is_empty_for_a_complete_answer():
    assert ce.truncation_mark({"attempts": []}) == {}
    assert ce.truncation_mark(None) == {}
    assert ce.truncation_mark({"truncated": True, "truncated_kept": 7}) == {
        "truncated": True, "truncated_kept": 7}


def test_truncated_fact_stays_consumable_no_schema_change():
    """La marque n'est PAS une version : un fait tronqué reste consommé par la mémoire
    (pas repayé au guide suivant — cf. rapport V2-112)."""
    fact = {"estancos": [{"name": "A"}], "v": ce.ESTANCO_SCHEMA_V, "truncated": True,
            "truncated_kept": 1}
    dec = sector.memory_decision(fact, 2, max_age_days=21, schema_v=ce.ESTANCO_SCHEMA_V)
    assert dec.use and dec.reason == "memory"


# ── 4. Contre la base : équivalence avec le HEAD, rejeu de Barcelone ──────────

@pytest.fixture()
def db():
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        yield c


@pytest.fixture()
def today_fixed(monkeypatch):
    import datetime as _dt

    class _FixedDate(_dt.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 8)
    monkeypatch.setattr(ce._dt, "date", _FixedDate)


def test_complete_answer_identical_to_head(db, today_fixed):
    """Réponse complète du premier coup : requêtes, coûts, journal, fait mémorisé et
    fiches créées IDENTIQUES à ceux du code de c38968f (référence produite par
    `tests/v2112_scenario.py` sur ce commit), aux changements VOULUS de V2-113 près,
    énumérés et vérifiés un par un. Plafond des collectes web à 1."""
    got = json.loads(json.dumps(S.run(db, respond=S.complete_once), ensure_ascii=False,
                                sort_keys=True, default=str))
    ref = json.loads(FIXTURE.read_text(encoding="utf-8"))
    # V2-113 change VOLONTAIREMENT trois choses, et SEULEMENT celles-ci (le reste —
    # coûts, fiches créées, bilan, pannes, outils, plafonds — reste identique à l'octet) :
    #  1. le texte de la demande (les N plus proches, plus « la commune ») ;
    #  2. la version du fait mémorisé (2 → 3) ;
    #  3. le journal de l'étape gagne les compteurs du placement borné.
    got_req, ref_req = got.pop("requests"), ref.pop("requests")
    assert len(got_req) == len(ref_req) == 1
    gq, rq = dict(got_req[0]), dict(ref_req[0])
    g_msgs, r_msgs = gq.pop("messages"), rq.pop("messages")
    assert gq == rq                                     # modèle, max_tokens, outils
    assert len(g_msgs) == len(r_msgs) == 1 and g_msgs[0]["role"] == r_msgs[0]["role"]
    assert g_msgs[0]["content"] == ce._ESTANCO_PROMPT.format(
        city="L'Eixample, Barcelona", country_code="ES", today="2026-12-08",
        commune_clause=" (commune officielle : Barcelona)",
        max_items=settings.estanco_max_items)
    assert got["fact"].pop("v") == 3 and ref["fact"].pop("v") == 2
    g_step, r_step = got["steps"]["estancos"], ref["steps"]["estancos"]
    added = {k: g_step.pop(k) for k in list(g_step) if k not in r_step}
    assert added == {"skipped_far": 0, "merged_memory": False,
                     "max_items": settings.estanco_max_items, "skipped_capped": 0,
                     "max_geocode": settings.estanco_max_geocode, "geocoded": 2,
                     "skipped_geocode_budget": 0}
    assert got == ref


def test_barcelona_replay_collect_ok_guide_not_held(db, today_fixed):
    """Rejeu de Barcelone (24a9c8a4) : la liste des estancos dépasse toute limite. La
    collecte n'est plus en panne : étape `ok`, objets entiers gardés, troncature dite,
    aucune panne web → le guide n'est pas retenu (V2-107)."""
    from api import guest_hold

    res = S.run(db, respond=lambda mt: S.web_msg(cut_at(mt), stop_reason="max_tokens",
                                                 out_tokens=mt))
    assert [r["max_tokens"] for r in res["requests"]] == [4000, 8000]
    step = res["steps"]["estancos"]
    assert step["ok"] is True and "error" not in step
    assert step["truncated"] is True and step["truncated_kept"] == step["raw"] > 0
    assert step["fact_truncated"] is True
    assert res["web_failures"] == [] and res["steps"]["web_failures"]["count"] == 0
    assert guest_hold.pannes(res["web_failures"], [], None, ("web", "translate")) == []
    # Les deux essais sont payés et comptés.
    assert [c[0] for c in res["costs"]] == ["estancos", "estancos"]
    # Le fait de secteur est reconnaissable comme tronqué ; sa version n'a pas changé.
    assert res["fact"]["truncated"] is True and res["fact"]["v"] == ce.ESTANCO_SCHEMA_V
    assert res["fact"]["truncated_kept"] == len(res["fact"]["estancos"])
    # « Preuve ou rien » objet par objet : chaque fiche créée vient d'un objet entier.
    assert res["pois"] and all(p["subtype"] == "estanco" for p in res["pois"])


def test_service_rules_truncated_keeps_unanswered_places(db, monkeypatch):
    """Règles de service sur une réponse tronquée : un lieu ABSENT de la réponse n'a pas
    été répondu — il n'est ni retiré (« sans contact ni offre »), ni mémorisé comme
    « demandé, rien trouvé » (il sera redemandé)."""
    import uuid

    from enrich import pipeline

    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    db.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
    db.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'T')",
               (oid, f"{oid}@test.local"))
    db.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                                          country_code)
                  VALUES (%s, %s, 'x', 'y', 'Barcelona', 'ES')""", (pid, oid))
    db.commit()
    try:
        def fake_qualify(code, label, todo, city, cc, ai, today=None):
            return ({"taxi uno": {"phone": "+34 600 000 001",
                                  "source_url": "https://t1.test"}},
                    {"cost_cts": 1.0, "attempts": [{"units": 1, "cost_cts": 1.0}],
                     "truncated": True, "truncated_kept": 1})
        monkeypatch.setattr(ce, "qualify_services", fake_qualify)
        pois = [{"name": "Taxi Uno"}, {"name": "Taxi Dos"}]
        jid = pipeline.db.job_start(db, pid, "manual")
        summary = {"cost_cts": 0.0, "service_dropped": 0, "service_qualified": 0}
        kept = pipeline._apply_service_rules_step(
            db, "taxi", pois, {"id": pid, "country_code": "ES", "city": "Barcelona",
                               "lat": 41.39, "lon": 2.16},
            object(), jid, summary, "2026-12-08")
        db.commit()
        assert [p["name"] for p in kept] == ["Taxi Uno", "Taxi Dos"]
        assert summary["service_dropped"] == 0
        fact = db.execute("SELECT content FROM area_facts WHERE fact_type = "
                          "'service_rules_taxi'").fetchone()["content"]
        assert set(fact["by_name"]) == {"taxi uno"} and fact["truncated"] is True
        steps, _ = pipeline.db.job_steps_and_costs(db, jid)
        assert steps["service_rules_taxi"]["unanswered_kept"] == 1
    finally:
        db.rollback()
        db.execute("DELETE FROM owners WHERE id = %s", (oid,))
        db.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        db.commit()


def test_service_rules_complete_answer_unchanged(db, monkeypatch):
    """Sans troncature : la mémoire négative et le retrait d'avant, inchangés."""
    import uuid

    from enrich import pipeline

    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    db.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
    db.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'T')",
               (oid, f"{oid}@test.local"))
    db.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                                          country_code)
                  VALUES (%s, %s, 'x', 'y', 'Barcelona', 'ES')""", (pid, oid))
    db.commit()
    try:
        monkeypatch.setattr(ce, "qualify_services", lambda *a, **k: (
            {"taxi uno": {"phone": "+34 600 000 001", "source_url": "https://t1.test"}},
            {"cost_cts": 1.0, "attempts": [{"units": 1, "cost_cts": 1.0}]}))
        jid = pipeline.db.job_start(db, pid, "manual")
        summary = {"cost_cts": 0.0, "service_dropped": 0, "service_qualified": 0}
        kept = pipeline._apply_service_rules_step(
            db, "taxi", [{"name": "Taxi Uno"}, {"name": "Taxi Dos"}],
            {"id": pid, "country_code": "ES", "city": "Barcelona", "lat": 41.39,
             "lon": 2.16}, object(), jid, summary, "2026-12-08")
        db.commit()
        assert [p["name"] for p in kept] == ["Taxi Uno"] and summary["service_dropped"] == 1
        fact = db.execute("SELECT content FROM area_facts WHERE fact_type = "
                          "'service_rules_taxi'").fetchone()["content"]
        assert fact["by_name"]["taxi dos"] == {} and "truncated" not in fact
    finally:
        db.rollback()
        db.execute("DELETE FROM owners WHERE id = %s", (oid,))
        db.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        db.commit()
