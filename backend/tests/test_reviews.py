"""Lieux disparus ou requalifiés (V2-94) : correctif de sélection, requalification,
remplaçant (`enrich/rematch.py`), file de validation et juge (`enrich/reviews.py`),
API du propriétaire, passage à blanc.

Contre la base réelle (déclencheurs) ; sources, remplaçants et juge FACTICES injectés
(aucun réseau — `conftest._no_real_rematch_nor_judge` fait lever les défauts).
"""
from __future__ import annotations

import datetime as _dt
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from api.main import app
from enrich import journal, refresh, rematch, reviews
from enrich.settings import settings
from tests.test_refresh import (LAT, LON, FakeOSM, _load_ops, _poi,  # noqa: F401
                                _property, _ref, _row, _same, conn, owner, prop)

NOW = _dt.datetime.now(_dt.timezone.utc)


# ── Outils ───────────────────────────────────────────────────────────────────

def _el(ref: str, name: str | None, **tags) -> dict:
    t, i = ref.split("/")
    tg = dict(tags)
    if name is not None:
        tg["name"] = name
    return {"type": t, "id": int(i), "lat": LAT, "lon": LON, "tags": tg}


class FakeRematch:
    def __init__(self, elements=None, fail=False):
        self.elements, self.fail, self.calls = elements or [], fail, []

    def __call__(self, category, lat, lon, radius, cc):
        self.calls.append((category, radius, cc))
        if self.fail:
            raise RuntimeError("Overpass injoignable (test)")
        return list(self.elements)


class FakeJudge:
    """Juge factice : `answer` (dict JSON) ou `exc` (exception levée)."""

    def __init__(self, answer=None, exc=None, cost=1.25):
        self.answer, self.exc, self.cost, self.calls = answer, exc, cost, []

    def __call__(self, prompt, city, cc):
        self.calls.append(prompt)
        if self.exc is not None:
            raise self.exc
        return self.answer, {"units": 100, "cost_cts": self.cost,
                             "attempts": [{"units": 100, "cost_cts": self.cost}]}


REMOVE_99 = {"verdict": "remove", "confidence": 0.99, "reason": "Fermé définitivement.",
             "evidence_url": "https://presse.example/fermeture"}


def _no_judge(*_a, **_k):
    raise AssertionError("le juge ne doit pas être appelé")


def _run(conn, pid, osm, *, rematch_fetch=None, ask=None, budget=None, **kw):
    return refresh.refresh_property(
        conn, pid, osm_fetch=osm, overture_fetch=lambda *_: None,
        rematch_fetch=rematch_fetch or FakeRematch(), judge_ask=ask or _no_judge,
        budget=budget or reviews.ReviewBudget(20), **kw)


def _age(conn, poi_id, state="missing", days=8):
    """Simule un constat antérieur : état `state` depuis `days` jours."""
    conn.execute("UPDATE pois SET source_state = %s, "
                 "source_state_since = now() - make_interval(days => %s) WHERE id = %s",
                 (state, days, poi_id))
    conn.commit()


def _reviews(conn, poi_id) -> list[dict]:
    return conn.execute("SELECT * FROM poi_reviews WHERE poi_id = %s ORDER BY id",
                        (poi_id,)).fetchall()


def _problem_setup(conn, prop, *, category="restaurant", human_fields=(), name="Casa Pepe"):
    """Une fiche OSM à problème + une compagne de même catégorie (sinon la garde
    « dernière de sa catégorie » s'appliquerait). Renvoie (cible, réponses OSM)."""
    target = _poi(conn, prop, category_code=category, human_fields=human_fields, name=name)
    mate = _poi(conn, prop, category_code=category, name="Compagne")
    answers = {_ref(conn, mate): _same(conn, mate)}   # la cible est absente : disparue
    return target, answers


@pytest.fixture()
def auto_apply(monkeypatch):
    monkeypatch.setattr(settings, "review_auto_apply", True)


# ── 1. Correctif : logement aux fiches non contrôlables ─────────────────────

def test_uncheckable_property_not_due_next_day_then_due_after_max_age(conn, prop):
    """Overture hors cache : la tentative est datée (`last_attempt_at`) sans poser
    `last_checked_at` ; le logement n'est plus dû le lendemain, il l'est de nouveau
    après CASAGUIDE_REFRESH_MAX_AGE_DAYS."""
    ovt = _poi(conn, prop, source="overture")
    rep = _run(conn, prop, FakeOSM())
    assert rep.not_checked == 1
    row = _row(conn, ovt)
    assert row["last_checked_at"] is None and row["last_attempt_at"] is not None
    assert prop not in refresh.due_properties(conn)
    conn.execute("UPDATE pois SET last_attempt_at = now() - make_interval(days => %s) "
                 "WHERE id = %s", (settings.refresh_max_age_days + 1, ovt))
    conn.commit()
    assert prop in refresh.due_properties(conn)


def test_network_failure_sets_no_attempt(conn, prop):
    """Une panne réseau n'écrit rien : la tentative n'est pas datée, le logement est
    repris la nuit suivante (choix V2-94)."""
    poi = _poi(conn, prop)
    rep = _run(conn, prop, FakeOSM(fail=True))
    assert not rep.ok and _row(conn, poi)["last_attempt_at"] is None


# ── 2. Requalification ──────────────────────────────────────────────────────

def test_requalification_detected_and_nothing_reported(conn, prop):
    """V2-94b : `requalified` exige un relevé précédent qui satisfaisait la catégorie."""
    poi = _poi(conn, prop, category_code="restaurant")
    ref = _ref(conn, poi)
    conn.execute("UPDATE pois SET source_tags = %s WHERE id = %s",
                 ('{"name": "Casa Pepe", "amenity": "restaurant"}', poi))
    conn.commit()
    osm = FakeOSM({ref: {**_same(conn, poi), "phone": "+34 965 23 18 43",
                         "tags": {"name": "Casa Pepe", "shop": "supermarket"}}})
    rep = _run(conn, prop, osm)
    row = _row(conn, poi)
    assert rep.requalified == 1 and row["source_state"] == "requalified"
    assert row["phone"] == "+34 965 04 18 24"                        # rien n'est reporté
    assert row["last_checked_at"] is not None


def test_requalification_ignored_when_category_locked(conn, prop):
    poi = _poi(conn, prop, category_code="restaurant", human_fields=["category_code"])
    ref = _ref(conn, poi)
    conn.execute("UPDATE pois SET source_tags = %s WHERE id = %s",
                 ('{"name": "X", "amenity": "restaurant"}', poi))
    conn.commit()
    osm = FakeOSM({ref: {**_same(conn, poi), "tags": {"name": "X", "shop": "supermarket"}}})
    rep = _run(conn, prop, osm)
    assert rep.requalified == 0 and rep.criteria == 0
    assert _row(conn, poi)["source_state"] == "ok"
    assert _reviews(conn, poi) == []


# ── 3. pick_replacement (pur) ───────────────────────────────────────────────

# V2-96 : Sion (SIR) n'a pas de vols réguliers selon OurAirports — il n'est plus une
# fiche « aéroport » valable ; le cas d'école devient Genève (GVA).
_FICHE = {"source_ref": "node/1", "name": "Aéroport de Genève", "category_code": "airport",
          "lat": LAT, "lon": LON, "country_code": "CH", "completion_meta": None}
_AIR = {"aeroway": "aerodrome", "iata": "GVA"}


def test_pick_one_strong_candidate_relinks():
    d = rematch.pick_replacement(_FICHE, [_el("way/9", "Aéroport de Genève", **_AIR),
                                          _el("node/5", "Hangar Nord", **_AIR)])
    assert d.action == "relink" and d.ref == "way/9" and d.score >= 0.85
    assert {c.ref for c in d.candidates} == {"way/9", "node/5"}


def test_pick_no_candidate():
    d = rematch.pick_replacement(_FICHE, [_el("node/5", "Hangar Nord", **_AIR)])
    assert d.action == "none" and d.reason == "no_candidate"
    assert d.evidence()["candidates"][0]["ref"] == "node/5"
    assert rematch.pick_replacement(_FICHE, []).reason == "no_candidate"


def test_pick_several_candidates_is_ambiguous():
    d = rematch.pick_replacement(_FICHE, [_el("way/9", "Aéroport de Genève", **_AIR),
                                          _el("relation/3", "Aeroport de Geneve", **_AIR)])
    assert d.action == "none" and d.reason == "ambiguous"


def test_pick_generic_name_never_relinks():
    fiche = {**_FICHE, "name": "Parque infantil", "category_code": "family_activity"}
    d = rematch.pick_replacement(fiche, [_el("way/9", "Parque infantil",
                                             leisure="playground")])
    assert d.action == "none" and d.reason == "generic_name"


def test_pick_closed_candidate_excluded():
    d = rematch.pick_replacement(_FICHE, [_el("way/9", "Aéroport de Genève", disused="yes",
                                              **_AIR)])
    assert d.action == "none" and d.candidates[0].excluded == "closed"


def test_pick_origin_and_wrong_category_excluded():
    d = rematch.pick_replacement(_FICHE, [_el("node/1", "Aéroport de Genève", **_AIR),
                                          _el("way/7", "Aéroport de Genève",
                                              amenity="restaurant")])
    assert d.action == "none"
    assert {c.ref: c.excluded for c in d.candidates} == {"node/1": "origin",
                                                         "way/7": "category"}


def test_pick_uses_local_name_variant():
    fiche = {**_FICHE, "name": "Tokyo Tower", "category_code": "sight",
             "completion_meta": {"_name_local": "東京タワー"}}
    d = rematch.pick_replacement(fiche, [_el("way/9", "東京タワー", tourism="attraction")])
    assert d.action == "relink"


def test_search_radius_large_for_extended_objects():
    assert rematch.search_radius("airport") == settings.rematch_radius_large_m
    assert rematch.search_radius("restaurant") == settings.rematch_radius_m


# ── 4. Rattachement ─────────────────────────────────────────────────────────

def test_relink_changes_only_ref_and_state_one_journal_row_revertible(conn, prop):
    poi = _poi(conn, prop, name="Casa Pepe")
    old_ref = _ref(conn, poi)
    before = _row(conn, poi)
    new_ref = f"way/{uuid.uuid4().int % 10**9}"
    # Le remplaçant porte les mêmes champs simples : seul l'identifiant change.
    el = _el(new_ref, "Casa Pepe", amenity="restaurant", phone="+34 965 04 18 24",
             website="https://casa.example", opening_hours="Mo-Fr 09:00-18:00")
    fr = FakeRematch([el])
    rep = _run(conn, prop, FakeOSM(), rematch_fetch=fr)
    assert rep.relinked == 1 and rep.missing == 1 and rep.reviews_opened == 0
    assert fr.calls == [("restaurant", settings.rematch_radius_m, "ES")]
    after = _row(conn, poi)
    assert after["source_ref"] == new_ref and after["source_state"] == "ok"
    assert after["source_state_since"] is not None and after["last_checked_at"] is not None
    control = {"source_ref", "source_state", "source_state_since", "last_checked_at",
               "last_attempt_at", "source_tags",
               "updated_at"}   # updated_at : vraie modification
    assert {k: v for k, v in after.items() if k not in control} == \
        {k: v for k, v in before.items() if k not in control}
    rows = conn.execute("SELECT * FROM content_changes WHERE entity_id = %s "
                        "AND action <> 'create'", (poi,)).fetchall()
    assert len(rows) == 1
    assert (rows[0]["field"], rows[0]["actor"], rows[0]["old_value"], rows[0]["new_value"]) \
        == ("source_ref", "system", old_ref, new_ref)
    assert str(rows[0]["batch_id"]) == rep.batch_id
    res = journal.revert_change(conn, rows[0]["id"], actor="support")
    conn.commit()
    assert res.outcome == "reverted" and _row(conn, poi)["source_ref"] == old_ref


def test_relink_then_simple_fields_follow_new_source_under_locks(conn, prop):
    poi = _poi(conn, prop, name="Casa Pepe", human_fields=["website"])
    new_ref = f"way/{uuid.uuid4().int % 10**9}"
    el = _el(new_ref, "Casa Pepe", amenity="restaurant", phone="+34 965 25 18 45",
             website="https://autre.example")
    _run(conn, prop, FakeOSM(), rematch_fetch=FakeRematch([el]))
    row = _row(conn, poi)
    assert row["phone"] == "+34 965 25 18 45" and row["website"] == "https://casa.example"


# ── 5. Remplaçant déjà présent ──────────────────────────────────────────────

def test_replacement_already_retained_opens_duplicate_review(conn, prop):
    target, answers = _problem_setup(conn, prop)
    twin = _poi(conn, prop, name="Casa Pepe")            # autre fiche RETENUE
    twin_ref = _ref(conn, twin)
    answers[twin_ref] = _same(conn, twin)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers),
               rematch_fetch=FakeRematch([_el(twin_ref, "Casa Pepe", amenity="restaurant")]))
    assert rep.ok and rep.relinked == 0
    assert _row(conn, target)["source_ref"] != twin_ref
    rv = _reviews(conn, target)
    assert len(rv) == 1 and rv[0]["reason"] == "duplicate"
    assert rv[0]["evidence"]["duplicate_of"] == twin and rv[0]["judge_verdict"] is None
    assert rv[0]["evidence"]["would_auto_apply"] is True           # constat factuel
    assert _row(conn, target)["status"] == "approved"               # AUTO_APPLY=0


@pytest.mark.parametrize("status", ["suggested", "rejected"])
def test_replacement_present_as_unretained_goes_to_owner(conn, prop, status):
    target, answers = _problem_setup(conn, prop)
    other = _poi(conn, prop, name="Casa Pepe", status=status)
    other_ref = _ref(conn, other)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99),
               rematch_fetch=FakeRematch([_el(other_ref, "Casa Pepe", amenity="restaurant")]))
    assert rep.ok and rep.relinked == 0
    rv = _reviews(conn, target)
    assert len(rv) == 1 and rv[0]["reason"] == "missing" and rv[0]["must_ask_owner"]
    assert rv[0]["evidence"]["replacement_existing"] == {
        "poi_id": other, "status": status, "ref": other_ref}
    assert rv[0]["evidence"]["would_auto_apply"] is False


# ── 6-8. Persistance, doublons, épisodes, obsolescence ──────────────────────

def test_persistence_threshold(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target, days=3)
    rep = _run(conn, prop, FakeOSM(answers))
    assert rep.reviews_opened == 0 and _reviews(conn, target) == []
    _age(conn, target, days=settings.review_min_days)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
    assert rep.reviews_opened == 1 and len(_reviews(conn, target)) == 1


def test_first_observation_opens_nothing(conn, prop):
    target, answers = _problem_setup(conn, prop)
    rep = _run(conn, prop, FakeOSM(answers))
    assert rep.missing == 1 and rep.reviews_opened == 0
    assert _row(conn, target)["source_state"] == "missing"


def test_no_second_pending_no_reopen_after_dismiss_reopen_on_new_episode(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    judge = FakeJudge({"verdict": "keep", "confidence": 0.8, "reason": "Ouvert.",
                       "evidence_url": None})
    _run(conn, prop, FakeOSM(answers), ask=judge)
    _run(conn, prop, FakeOSM(answers), ask=judge)
    rv = _reviews(conn, target)
    assert len(rv) == 1 and rv[0]["state"] == "pending"
    reviews.dismiss(conn, prop, rv[0]["id"])
    conn.commit()
    _run(conn, prop, FakeOSM(answers), ask=judge)
    assert len(_reviews(conn, target)) == 1                       # même épisode
    _age(conn, target, state="closed", days=9)                     # nouvel épisode
    osm = FakeOSM({**answers, _ref(conn, target): {**_same(conn, target),
                                                    "state": "closed"}})
    rep = _run(conn, prop, osm, ask=judge)
    rv = _reviews(conn, target)
    assert rep.reviews_opened == 1 and [r["state"] for r in rv] == ["dismissed", "pending"]
    assert rv[1]["reason"] == "closed"


def test_state_back_to_ok_makes_review_obsolete(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
    rep = _run(conn, prop, FakeOSM({**answers, _ref(conn, target): _same(conn, target)}))
    rv = _reviews(conn, target)
    assert rep.reviews_obsolete == 1
    assert (rv[0]["state"], rv[0]["resolved_by"]) == ("obsolete", "system")


def test_review_obsolete_when_owner_rejected_poi_meanwhile(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
    conn.execute("UPDATE pois SET status = 'rejected' WHERE id = %s", (target,))
    conn.commit()
    rep = _run(conn, prop, FakeOSM(answers))
    assert rep.reviews_obsolete == 1 and _reviews(conn, target)[0]["state"] == "obsolete"


def test_unique_pending_enforced_by_database(conn, prop):
    target = _poi(conn, prop)
    conn.execute("INSERT INTO poi_reviews (property_id, poi_id, reason) "
                 "VALUES (%s, %s, 'missing')", (prop, target))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO poi_reviews (property_id, poi_id, reason) "
                     "VALUES (%s, %s, 'closed')", (prop, target))
    conn.rollback()


# ── 9-13. Gardes, AUTO_APPLY, seuils, échecs ────────────────────────────────

@pytest.mark.parametrize("case", ["human_fields", "vital_category", "last_in_category"])
def test_each_guard_forces_owner_even_with_remove_099(conn, prop, auto_apply, case):
    if case == "human_fields":
        target, answers = _problem_setup(conn, prop, human_fields=["phone"])
    elif case == "vital_category":
        target, answers = _problem_setup(conn, prop, category="pharmacy")
    else:
        target = _poi(conn, prop, category_code="bakery")
        answers = {}
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
    rv = _reviews(conn, target)[0]
    assert rv["must_ask_owner"] and case in rv["evidence"]["guards"]
    assert rv["judge_verdict"] == "remove" and rv["state"] == "pending"
    assert rep.removed == 0 and _row(conn, target)["status"] == "approved"


def test_auto_apply_off_records_would_auto_apply_removes_nothing(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
    rv = _reviews(conn, target)[0]
    assert rv["evidence"]["would_auto_apply"] is True and rv["state"] == "pending"
    assert not rv["must_ask_owner"] and float(rv["judge_confidence"]) == pytest.approx(0.99)
    assert rv["evidence"]["judge"]["evidence_url"] == REMOVE_99["evidence_url"]
    assert rep.would_remove == 1 and rep.removed == 0 and rep.reviews_judged == 1
    assert _row(conn, target)["status"] == "approved"


def test_auto_apply_on_removes_journals_and_undo_restores(conn, prop, auto_apply):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
    row = _row(conn, target)
    assert rep.removed == 1 and (row["status"], row["status_by"]) == ("rejected", "judge")
    rv = _reviews(conn, target)[0]
    assert (rv["state"], rv["resolved_by"]) == ("auto_applied", "judge")
    ch = conn.execute("SELECT * FROM content_changes WHERE id = %s",
                      (rv["evidence"]["applied_change_id"],)).fetchone()
    assert (ch["action"], ch["actor"], str(ch["job_id"])) == ("status", "judge", rep.job_id)
    reviews.undo(conn, prop, rv["id"])
    conn.commit()
    assert _row(conn, target)["status"] == "approved"
    assert _reviews(conn, target)[0]["state"] == "dismissed"
    rev = conn.execute("SELECT actor FROM content_changes WHERE reverts_id = %s",
                       (ch["id"],)).fetchone()
    assert rev["actor"] == "owner"


@pytest.mark.parametrize("answer", [
    {"verdict": "remove", "confidence": 0.89, "reason": "Peut-être fermé.",
     "evidence_url": None},
    # V2-95 : un `keep` AU-DESSUS du seuil clôt la demande (test_judge_keep.py) ; sous
    # le seuil, le propriétaire décide.
    {"verdict": "keep", "confidence": 0.80, "reason": "Peut-être toujours ouvert.",
     "evidence_url": "https://x.example"},
])
def test_below_threshold_or_keep_stays_pending(conn, prop, auto_apply, answer):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(answer))
    rv = _reviews(conn, target)[0]
    assert rv["state"] == "pending" and rv["judge_verdict"] == answer["verdict"]
    assert rep.removed == 0 and _row(conn, target)["status"] == "approved"


@pytest.mark.parametrize("judge", [
    FakeJudge({"verdict": "delete", "confidence": 0.99, "reason": "x"}),
    FakeJudge({"verdict": "remove", "confidence": "très", "reason": "x"}),
    FakeJudge({"verdict": "remove", "confidence": 1.5, "reason": "x"}),
    FakeJudge({"verdict": "remove", "confidence": 0.99, "reason": ""}),
    FakeJudge({"verdict": "remove", "confidence": 0.99, "reason": "x",
               "evidence_url": "javascript:alert(1)"}),
    FakeJudge(exc=RuntimeError("API indisponible")),
])
def test_invalid_answer_or_failure_removes_nothing(conn, prop, auto_apply, judge):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=judge)
    rv = _reviews(conn, target)[0]
    assert rep.ok and rv["state"] == "pending" and rv["judge_verdict"] is None
    assert rv["evidence"]["judge_error"] and rep.removed == 0
    assert _row(conn, target)["status"] == "approved"


def test_failed_parse_with_attempts_still_costs(conn, prop):
    from enrich.claude_enrich import ClaudeJSONError
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    exc = ClaudeJSONError("non parsable", attempts=[{"units": 5, "cost_cts": 0.7},
                                                    {"units": 5, "cost_cts": 0.8}],
                          stop_reason="end_turn")
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(exc=exc))
    n = conn.execute("SELECT count(*) AS n, sum(cost_cts) AS c FROM api_costs "
                     "WHERE job_id = %s AND operation = 'review'", (rep.job_id,)).fetchone()
    assert n["n"] == 2 and float(n["c"]) == pytest.approx(1.5)


# ── 14-15. Plafond et coûts ─────────────────────────────────────────────────

def test_budget_cap_leaves_remaining_reviews_unjudged(conn, prop):
    a, answers = _problem_setup(conn, prop, name="Casa Uno")
    b = _poi(conn, prop, name="Casa Dos")
    _age(conn, a)
    _age(conn, b)
    judge = FakeJudge(REMOVE_99)
    rep = _run(conn, prop, FakeOSM(answers), ask=judge, budget=reviews.ReviewBudget(1))
    assert rep.reviews_opened == 2 and rep.reviews_judged == 1 and len(judge.calls) == 1
    verdicts = sorted(str(r["judge_verdict"]) for r in conn.execute(
        "SELECT judge_verdict FROM poi_reviews WHERE property_id = %s", (prop,)))
    assert verdicts == ["None", "remove"]
    # La nuit suivante, la demande restée sans avis est jugée.
    rep2 = _run(conn, prop, FakeOSM(answers), ask=judge, budget=reviews.ReviewBudget(1))
    assert rep2.reviews_judged == 1 and len(judge.calls) == 2


def test_judge_cost_recorded_on_job_and_none_without_review(conn, prop):
    target, answers = _problem_setup(conn, prop)
    rep0 = _run(conn, prop, FakeOSM(answers))
    assert conn.execute("SELECT count(*) AS n FROM api_costs WHERE job_id = %s",
                        (rep0.job_id,)).fetchone()["n"] == 0
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(REMOVE_99, cost=2.5))
    rows = conn.execute("SELECT * FROM api_costs WHERE job_id = %s", (rep.job_id,)).fetchall()
    assert [(r["operation"], r["provider"], float(r["cost_cts"]), str(r["property_id"]))
            for r in rows] == [("review", "anthropic", 2.5, prop)]
    assert rep.review_cost_cts == pytest.approx(2.5)


def test_prompt_carries_fiche_observation_and_rejected_candidates(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    judge = FakeJudge(REMOVE_99)
    _run(conn, prop, FakeOSM(answers), ask=judge,
         rematch_fetch=FakeRematch([_el("way/77", "Casa Pepa Bis", amenity="restaurant")]))
    p = judge.calls[0]
    assert "Casa Pepe" in p and "restaurant" in p and "SUPPRIMÉ" in p
    assert "Casa Pepa Bis" in p and "+34 965 04 18 24" in p and "https://casa.example" in p


# ── 16. API ─────────────────────────────────────────────────────────────────

@pytest.fixture()
def api():
    emails: list[str] = []
    c = TestClient(app)

    def register():
        email = f"{uuid.uuid4()}@casaguide-test.com"
        r = c.post("/api/auth/register", json={"email": email, "password": "password123",
                                                "full_name": "Prop"})
        assert r.status_code == 201, r.text
        emails.append(email)
        tok = r.json()["access_token"]
        me = c.get("/api/auth/me", headers={"Authorization": f"Bearer {tok}"}).json()
        return {"Authorization": f"Bearer {tok}"}, me["id"]
    c.register = register
    yield c
    with psycopg.connect(settings.db_dsn) as conn:
        for e in emails:
            conn.execute("DELETE FROM owners WHERE email = %s", (e,))
        conn.commit()


def _api_case(conn, owner_id, *, auto=False, monkeypatch=None):
    pid = _property(owner_id)
    target, answers = _problem_setup(conn, pid)
    _age(conn, target)
    if auto:
        monkeypatch.setattr(settings, "review_auto_apply", True)
    _run(conn, pid, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
    return pid, target, _reviews(conn, target)[0]["id"]


def test_api_rights_list_accept(api, monkeypatch):
    h, oid = api.register()
    with refresh.db.connect() as conn:
        pid, target, rid = _api_case(conn, oid)
        url = f"/api/properties/{pid}/reviews"
        lst = api.get(f"{url}?state=pending", headers=h)
        assert lst.status_code == 200, lst.text
        item = lst.json()[0]
        assert (item["poi_name"], item["reason"], item["days_since"]) == ("Casa Pepe",
                                                                         "missing", 8)
        assert item["judge"]["verdict"] == "remove" and item["would_auto_apply"] is True
        h2, _ = api.register()
        assert api.get(url, headers=h2).status_code == 404
        assert api.post(f"{url}/{rid}/accept", headers=h2).status_code == 404
        assert api.get(f"{url}?state=bogus", headers=h).status_code == 422
        r = api.post(f"{url}/{rid}/accept", headers=h)
        assert r.status_code == 200 and r.json()["state"] == "accepted"
        assert r.json()["resolved_by"] == "owner"
        conn.rollback()
        row = _row(conn, target)
        assert (row["status"], row["status_by"]) == ("rejected", "owner")
        ch = conn.execute("SELECT actor FROM content_changes WHERE entity_id = %s "
                          "AND action = 'status' ORDER BY id DESC LIMIT 1",
                          (target,)).fetchone()
        assert ch["actor"] == "owner"
        assert api.post(f"{url}/{rid}/dismiss", headers=h).status_code == 409
        assert api.post(f"{url}/999999999/accept", headers=h).status_code == 404


def test_api_dismiss_keeps_poi(api):
    h, oid = api.register()
    with refresh.db.connect() as conn:
        pid, target, rid = _api_case(conn, oid)
        n0 = conn.execute("SELECT count(*) AS n FROM content_changes WHERE entity_id = %s",
                          (target,)).fetchone()["n"]
        r = api.post(f"/api/properties/{pid}/reviews/{rid}/dismiss", headers=h)
        assert r.status_code == 200 and r.json()["state"] == "dismissed"
        assert r.json()["resolved_by"] == "owner"
        conn.rollback()
        assert _row(conn, target)["status"] == "approved"
        # Rien ne change dans le guide : aucune ligne de journal de contenu.
        assert conn.execute("SELECT count(*) AS n FROM content_changes WHERE entity_id = %s",
                            (target,)).fetchone()["n"] == n0


def test_api_undo_auto_applied(api, monkeypatch):
    h, oid = api.register()
    with refresh.db.connect() as conn:
        pid, target, rid = _api_case(conn, oid, auto=True, monkeypatch=monkeypatch)
        assert _row(conn, target)["status"] == "rejected"
        url = f"/api/properties/{pid}/reviews/{rid}"
        r = api.post(f"{url}/undo", headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "dismissed"
        conn.rollback()
        assert _row(conn, target)["status"] == "approved"
        assert conn.execute("SELECT actor FROM content_changes WHERE entity_id = %s "
                            "AND action = 'revert'", (target,)).fetchone()["actor"] == "owner"
        assert api.post(f"{url}/undo", headers=h).status_code == 409


# ── 17. Passage à blanc ─────────────────────────────────────────────────────

def test_dry_run_writes_nothing_calls_no_judge_consistent_report(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    relinkable = _poi(conn, prop, name="Bar Sol", category_code="bar")
    mate_bar = _poi(conn, prop, name="Otro Bar", category_code="bar")
    answers[_ref(conn, mate_bar)] = _same(conn, mate_bar)
    new_ref = f"way/{uuid.uuid4().int % 10**9}"
    fr = FakeRematch([_el(new_ref, "Bar Sol", amenity="bar")])
    snap = {i: _row(conn, i) for i in (target, relinkable)}
    counts = conn.execute("SELECT (SELECT count(*) FROM content_changes WHERE property_id = %(p)s) a, "
                          "(SELECT count(*) FROM poi_reviews WHERE property_id = %(p)s) b, "
                          "(SELECT count(*) FROM enrichment_jobs WHERE property_id = %(p)s) c",
                          {"p": prop}).fetchone()
    dry = _run(conn, prop, FakeOSM(answers), rematch_fetch=fr, dry_run=True)
    assert {i: _row(conn, i) for i in snap} == snap
    assert conn.execute("SELECT (SELECT count(*) FROM content_changes WHERE property_id = %(p)s) a, "
                        "(SELECT count(*) FROM poi_reviews WHERE property_id = %(p)s) b, "
                        "(SELECT count(*) FROM enrichment_jobs WHERE property_id = %(p)s) c",
                        {"p": prop}).fetchone() == counts
    assert dry.relinked == 1 and dry.reviews_opened == 1 and dry.reviews_judged == 0
    real = _run(conn, prop, FakeOSM(answers), rematch_fetch=fr, ask=FakeJudge(REMOVE_99))
    for k in ("checked", "missing", "relinked", "reviews_opened", "requalified"):
        assert dry.steps()[k] == real.steps()[k], k


def test_dry_run_with_judge_judges_would_open_reviews_without_writing(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    judge = FakeJudge(REMOVE_99)
    rep = _run(conn, prop, FakeOSM(answers), ask=judge, dry_run=True, with_judge=True)
    assert len(judge.calls) == 1 and rep.reviews_judged == 1 and rep.would_remove == 1
    assert rep.review_cost_cts == pytest.approx(1.25) and _reviews(conn, target) == []
    assert conn.execute("SELECT count(*) AS n FROM api_costs WHERE property_id = %s",
                        (prop,)).fetchone()["n"] == 0


def test_ops_script_dry_run_flags(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    ops = _load_ops()
    code = ops.main(["--dry-run", "--property", prop, "--env-file", "/nonexistent"],
                    osm_fetch=FakeOSM(answers), overture_fetch=lambda *_: None,
                    rematch_fetch=FakeRematch(), judge_ask=_no_judge)
    assert code == 0 and _reviews(conn, target) == []
    judge = FakeJudge(REMOVE_99)
    code = ops.main(["--dry-run", "--with-judge", "--property", prop,
                     "--env-file", "/nonexistent"],
                    osm_fetch=FakeOSM(answers), overture_fetch=lambda *_: None,
                    rematch_fetch=FakeRematch(), judge_ask=judge)
    assert code == 0 and len(judge.calls) == 1 and _reviews(conn, target) == []


# ── 18. Guide voyageur et démonstration ─────────────────────────────────────

@pytest.mark.parametrize("kind", ["guest_guide", "demo"])
def test_guest_guide_and_demo_never_concerned(conn, owner, kind):
    pid = _property(owner, **{kind: True})
    target, answers = _problem_setup(conn, pid)
    _age(conn, target)
    judge = FakeJudge(REMOVE_99)
    reports = refresh.run(conn, property_id=pid, osm_fetch=FakeOSM(answers),
                          overture_fetch=lambda *_: None, rematch_fetch=FakeRematch(),
                          judge_ask=judge)
    assert reports == [] and judge.calls == [] and _reviews(conn, target) == []
    assert pid not in refresh.due_properties(conn)


# ── Migration ───────────────────────────────────────────────────────────────

def test_migration_045_and_schema_declare_reviews():
    from tests.test_refresh import ROOT
    for path in (ROOT / "db" / "migrations" / "045_poi_reviews.sql",
                 ROOT / "db" / "schema.sql"):
        t = path.read_text()
        for tok in ("last_attempt_at", "'requalified'", "CREATE TABLE IF NOT EXISTS poi_reviews",
                    "uq_poi_reviews_pending", "'source_ref'];"):
            assert tok in t, (path, tok)
