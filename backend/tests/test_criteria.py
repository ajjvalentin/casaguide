"""Requalification = ce qui a CHANGÉ dans OSM ; fiche hors critères (V2-94b).

`classify_category` rejoue les règles d'aujourd'hui sur DEUX relevés de la source
(`pois.source_tags` et le relevé du contrôle) : un durcissement de nos règles ne produit
jamais `requalified`. Une fiche hors critères reste `ok`, cherche UNE fois un remplaçant,
puis ouvre UNE demande `criteria` au propriétaire — sans juge, jamais appliquée seule.

Contre la base réelle ; sources, remplaçants et juge FACTICES (aucun réseau).
"""
from __future__ import annotations

import json
import uuid

import pytest

from enrich import overpass, refresh, reviews
from tests.test_refresh import (FakeOSM, _poi, _ref, _row, _same,  # noqa: F401
                                conn, owner, prop)
from tests.test_reviews import (REMOVE_99, FakeJudge, FakeRematch, _age, _el,
                                _reviews, auto_apply, _run)  # noqa: F401

RESTO = {"name": "Casa Pepe", "amenity": "restaurant"}
SUPER = {"name": "Casa Pepe", "shop": "supermarket"}
BANK = {"name": "Casa Pepe", "amenity": "bank"}


def _ans(conn, poi, tags, **over) -> dict:
    return {**_same(conn, poi), "tags": dict(tags), **over}


def _set_prev(conn, poi, tags) -> None:
    conn.execute("UPDATE pois SET source_tags = %s::jsonb WHERE id = %s",
                 (json.dumps(tags), poi))
    conn.commit()


def _costs(conn, job_id) -> int:
    return conn.execute("SELECT count(*) AS n FROM api_costs WHERE job_id = %s",
                        (job_id,)).fetchone()["n"]


# ── 1-2. Décision pure ──────────────────────────────────────────────────────

@pytest.mark.parametrize("prev, cur, expected", [
    (RESTO, RESTO, "ok"),                 # cur satisfait
    (None, RESTO, "ok"),                  # premier relevé, satisfait
    (SUPER, RESTO, "ok"),                 # redevient conforme
    (RESTO, SUPER, "requalified"),        # OSM a changé : satisfaisait, plus maintenant
    (None, SUPER, "criteria"),            # prev absent
    (SUPER, SUPER, "criteria"),           # prev identique
    (BANK, SUPER, "criteria"),            # prev ne satisfaisait déjà pas
])
def test_classify_category_table(prev, cur, expected):
    assert refresh.classify_category("restaurant", prev, cur, "ES") == expected


def test_classify_without_tags_or_comparable_category_is_ok():
    assert refresh.classify_category("restaurant", RESTO, None, "ES") == "ok"
    assert refresh.classify_category("web_only_category", None, SUPER, "ES") == "ok"


def test_rule_hardening_gives_criteria_never_requalified(monkeypatch):
    """Même paire d'étiquettes, règle durcie (aéroport : IATA exigée) ⇒ `criteria`."""
    old = {"name": "Aeroclub", "aeroway": "aerodrome", "icao": "LELG"}
    new = {**old, "operator": "Aeroclub Mar Menor"}          # retouche anodine
    monkeypatch.setattr(overpass, "_is_public_airport", lambda tags: True)
    assert refresh.classify_category("airport", old, new, "ES") == "ok"
    monkeypatch.setattr(overpass, "_is_public_airport", lambda tags: False)
    assert refresh.classify_category("airport", old, new, "ES") == "criteria"
    assert refresh.classify_category("airport", old, old, "ES") == "criteria"
    assert refresh.classify_category("airport", None, new, "ES") == "criteria"


def test_mismatch_rule_named():
    assert overpass.category_mismatch("restaurant", RESTO, "ES") is None
    assert overpass.category_mismatch("restaurant", SUPER, "ES") == "no_category_tag"
    assert overpass.category_mismatch(
        "airport", {"aeroway": "aerodrome", "military": "airfield"}, "ES") \
        == "airport_not_public"


# ── 3. Changement réel ⇒ traitement V2-94 inchangé ─────────────────────────

def test_real_osm_change_requalified_then_v294_flow(conn, prop):
    poi = _poi(conn, prop)
    mate = _poi(conn, prop, name="Compagne")
    ref, mref = _ref(conn, poi), _ref(conn, mate)
    base = {mref: _ans(conn, mate, {**RESTO, "name": "Compagne"})}
    rep = _run(conn, prop, FakeOSM({**base, ref: _ans(conn, poi, RESTO)}))
    assert rep.requalified == rep.criteria == 0
    assert _row(conn, poi)["source_tags"] == RESTO
    fr = FakeRematch()
    rep = _run(conn, prop, FakeOSM({**base, ref: _ans(conn, poi, SUPER)}),
               rematch_fetch=fr)
    row = _row(conn, poi)
    assert rep.requalified == 1 and rep.criteria == 0 and row["source_state"] == "requalified"
    assert row["source_tags"] == SUPER and len(fr.calls) == 1
    assert rep.reviews_opened == 0                          # délai de 7 jours
    # Relevé identique la semaine suivante : l'épisode `requalified` continue.
    _age(conn, poi, state="requalified", days=8)
    judge = FakeJudge(REMOVE_99)
    rep = _run(conn, prop, FakeOSM({**base, ref: _ans(conn, poi, SUPER)}),
               rematch_fetch=fr, ask=judge)
    assert rep.requalified == 1 and rep.criteria == 0 and len(fr.calls) == 2
    assert rep.reviews_opened_by_reason == {"requalified": 1} and len(judge.calls) == 1
    rv = _reviews(conn, poi)
    assert [(r["reason"], r["judge_verdict"]) for r in rv] == [("requalified", "remove")]


# ── 4-5. Demande `criteria` ─────────────────────────────────────────────────

def test_first_check_out_of_criteria_opens_criteria_same_day_no_judge(conn, prop):
    poi = _poi(conn, prop)
    judge = FakeJudge(REMOVE_99)
    rep = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)}), ask=judge)
    assert rep.criteria == 1 and rep.requalified == 0 and rep.rematch_searches == 1
    assert rep.reviews_opened_by_reason == {"criteria": 1}
    (rv,) = _reviews(conn, poi)
    assert (rv["reason"], rv["state"], rv["must_ask_owner"]) == ("criteria", "pending", True)
    assert rv["evidence"]["criteria"] == {"tags": SUPER, "rule": "no_category_tag"}
    assert rv["evidence"]["would_auto_apply"] is False
    assert rv["judge_verdict"] is None and judge.calls == []
    assert rep.reviews_judged == 0 and _costs(conn, rep.job_id) == 0
    assert _row(conn, poi)["source_state"] == "ok"


def test_auto_apply_never_applies_criteria(conn, prop, auto_apply):
    poi = _poi(conn, prop)
    _poi(conn, prop, name="Compagne")       # pas « dernière de sa catégorie »
    judge = FakeJudge(REMOVE_99)
    rep = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)}), ask=judge)
    rep2 = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)}), ask=judge)
    assert rep.removed == rep2.removed == 0 and judge.calls == []
    assert _reviews(conn, poi)[0]["state"] == "pending"
    assert _row(conn, poi)["status"] == "approved"


# ── 6. Remplaçant pour une fiche hors critères ──────────────────────────────

def test_criteria_replacement_relinks_once_no_review_no_new_search(conn, prop):
    poi = _poi(conn, prop)
    new_ref = f"way/{uuid.uuid4().int % 10**9}"
    fr = FakeRematch([_el(new_ref, "Casa Pepe", amenity="restaurant")])
    rep = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)}),
               rematch_fetch=fr)
    row = _row(conn, poi)
    assert rep.relinked == 1 and rep.reviews_opened == 0 and _reviews(conn, poi) == []
    assert row["source_ref"] == new_ref and row["source_state"] == "ok"
    assert row["source_tags"]["amenity"] == "restaurant"
    rep2 = _run(conn, prop, FakeOSM({new_ref: _ans(conn, poi, RESTO)}), rematch_fetch=fr)
    assert rep2.criteria == 0 and rep2.rematch_searches == 0 and len(fr.calls) == 1


def test_criteria_search_done_once_even_without_replacement(conn, prop):
    poi = _poi(conn, prop)
    fr = FakeRematch()
    osm = FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)})
    _run(conn, prop, osm, rematch_fetch=fr)
    rep = _run(conn, prop, osm, rematch_fetch=fr)
    assert rep.criteria == 1 and rep.rematch_searches == 0 and len(fr.calls) == 1
    assert rep.reviews_opened == 0 and len(_reviews(conn, poi)) == 1


def test_criteria_search_network_failure_retried_next_check(conn, prop):
    poi = _poi(conn, prop)
    osm = FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)})
    rep = _run(conn, prop, osm, rematch_fetch=FakeRematch(fail=True))
    assert rep.ok and rep.reviews_opened == 0
    rep = _run(conn, prop, osm, rematch_fetch=FakeRematch())
    assert rep.rematch_searches == 1 and rep.reviews_opened_by_reason == {"criteria": 1}


def test_criteria_with_retained_twin_asks_owner_with_duplicate_evidence(conn, prop):
    poi = _poi(conn, prop)
    twin = _poi(conn, prop, name="Casa Pepe")
    tref = _ref(conn, twin)
    rep = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER),
                                    tref: _ans(conn, twin, RESTO)}),
               rematch_fetch=FakeRematch([_el(tref, "Casa Pepe", amenity="restaurant")]))
    (rv,) = _reviews(conn, poi)
    assert rep.relinked == 0 and rv["reason"] == "criteria" and rv["must_ask_owner"]
    assert rv["evidence"]["duplicate_of"] == twin


# ── 7-8. Une seule fois par fiche ───────────────────────────────────────────

def _criteria_once(conn, prop):
    poi = _poi(conn, prop)
    osm = FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)})
    _run(conn, prop, osm)
    (rv,) = _reviews(conn, poi)
    return poi, osm, rv["id"]


def test_no_reopen_after_dismiss(conn, prop):
    poi, osm, rid = _criteria_once(conn, prop)
    reviews.dismiss(conn, prop, rid)
    conn.commit()
    rep = _run(conn, prop, osm)
    assert rep.reviews_opened == 0 and rep.rematch_searches == 0
    assert [r["state"] for r in _reviews(conn, poi)] == ["dismissed"]


def test_no_reopen_after_accept_then_manual_reapproval(conn, prop):
    poi, osm, rid = _criteria_once(conn, prop)
    reviews.accept(conn, prop, rid)
    conn.commit()
    assert _row(conn, poi)["status"] == "rejected"
    conn.execute("UPDATE pois SET status = 'approved', status_by = 'owner' WHERE id = %s",
                 (poi,))
    conn.commit()
    rep = _run(conn, prop, osm)
    assert rep.reviews_opened == 0 and [r["state"] for r in _reviews(conn, poi)] == ["accepted"]


def test_no_reopen_after_obsolete(conn, prop):
    poi, osm, rid = _criteria_once(conn, prop)
    conn.execute("UPDATE pois SET status = 'rejected' WHERE id = %s", (poi,))
    conn.commit()
    assert _run(conn, prop, osm).reviews_obsolete == 1
    conn.execute("UPDATE pois SET status = 'approved' WHERE id = %s", (poi,))
    conn.commit()
    rep = _run(conn, prop, osm)
    assert rep.reviews_opened == 0 and [r["state"] for r in _reviews(conn, poi)] == ["obsolete"]


def test_pending_criteria_obsolete_when_element_matches_again(conn, prop):
    poi, _osm, rid = _criteria_once(conn, prop)
    rep = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(conn, poi, RESTO)}))
    assert rep.reviews_obsolete == 1 and _reviews(conn, poi)[0]["state"] == "obsolete"


def test_real_change_after_dismissed_criteria_opens_requalified(conn, prop):
    poi, osm, rid = _criteria_once(conn, prop)
    _poi(conn, prop, name="Compagne")
    reviews.dismiss(conn, prop, rid)
    conn.commit()
    ref = _ref(conn, poi)
    _run(conn, prop, FakeOSM({ref: _ans(conn, poi, RESTO)}))        # redevient conforme
    rep = _run(conn, prop, FakeOSM({ref: _ans(conn, poi, BANK)}))   # puis change
    assert rep.requalified == 1 and rep.criteria == 0
    _age(conn, poi, state="requalified", days=8)
    rep = _run(conn, prop, FakeOSM({ref: _ans(conn, poi, BANK)}), ask=FakeJudge(REMOVE_99))
    assert rep.reviews_opened_by_reason == {"requalified": 1}
    assert [(r["reason"], r["state"]) for r in _reviews(conn, poi)] == [
        ("criteria", "dismissed"), ("requalified", "pending")]


# ── 9-10. Champs simples, verrou ────────────────────────────────────────────

def test_criteria_poi_stays_ok_and_simple_fields_follow_source(conn, prop):
    poi = _poi(conn, prop)
    rep = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(
        conn, poi, SUPER, phone="+34 965 23 18 43", opening_hours="Mo-Su 10:00-22:00")}))
    row = _row(conn, poi)
    assert rep.criteria == 1 and row["source_state"] == "ok"
    assert (row["phone"], row["opening_hours"]) == ("+34 965 23 18 43", "Mo-Su 10:00-22:00")


def test_category_locked_neither_requalified_nor_criteria(conn, prop):
    poi = _poi(conn, prop, human_fields=["category_code"])
    rep = _run(conn, prop, FakeOSM({_ref(conn, poi): _ans(conn, poi, SUPER)}))
    assert rep.criteria == rep.requalified == rep.rematch_searches == 0
    assert _reviews(conn, poi) == [] and _row(conn, poi)["source_tags"] == SUPER


# ── 11. `source_tags` ───────────────────────────────────────────────────────

def test_source_tags_written_each_check_not_journaled_no_updated_at(conn, prop):
    poi = _poi(conn, prop)
    ref = _ref(conn, poi)
    before = _row(conn, poi)
    n0 = conn.execute("SELECT count(*) AS n FROM content_changes WHERE entity_id = %s",
                      (poi,)).fetchone()["n"]
    _run(conn, prop, FakeOSM({ref: _ans(conn, poi, RESTO)}))
    assert _row(conn, poi)["source_tags"] == RESTO
    later = {**RESTO, "cuisine": "spanish"}
    _run(conn, prop, FakeOSM({ref: _ans(conn, poi, later)}))
    after = _row(conn, poi)
    assert after["source_tags"] == later and after["updated_at"] == before["updated_at"]
    assert conn.execute("SELECT count(*) AS n FROM content_changes WHERE entity_id = %s",
                        (poi,)).fetchone()["n"] == n0
    rep = _run(conn, prop, FakeOSM(fail=True))
    assert not rep.ok and _row(conn, poi)["source_tags"] == later


def test_missing_element_keeps_previous_tags(conn, prop):
    poi = _poi(conn, prop)
    _set_prev(conn, poi, RESTO)
    _run(conn, prop, FakeOSM())
    assert _row(conn, poi)["source_tags"] == RESTO


# ── 12. Passage à blanc ─────────────────────────────────────────────────────

def test_dry_run_writes_nothing_including_source_tags(conn, prop):
    crit = _poi(conn, prop)
    req = _poi(conn, prop, name="Bar Sol")
    _set_prev(conn, req, {"name": "Bar Sol", "amenity": "restaurant"})
    answers = {_ref(conn, crit): _ans(conn, crit, SUPER),
               _ref(conn, req): _ans(conn, req, {"name": "Bar Sol", "amenity": "bank"})}
    snap = {i: _row(conn, i) for i in (crit, req)}
    n_rv = conn.execute("SELECT count(*) AS n FROM poi_reviews WHERE property_id = %s",
                        (prop,)).fetchone()["n"]
    dry = _run(conn, prop, FakeOSM(answers), dry_run=True)
    assert {i: _row(conn, i) for i in snap} == snap
    assert conn.execute("SELECT count(*) AS n FROM poi_reviews WHERE property_id = %s",
                        (prop,)).fetchone()["n"] == n_rv
    assert (dry.criteria, dry.requalified, dry.reviews_opened_by_reason) == \
        (1, 1, {"criteria": 1})
    real = _run(conn, prop, FakeOSM(answers))
    for k in ("criteria", "requalified", "rematch_searches", "reviews_opened",
              "reviews_opened_by_reason", "checked"):
        assert dry.steps()[k] == real.steps()[k], k


# ── V2-96 : aéroport sans vols réguliers dans un guide propriétaire existant ──

SION = {"name": "Aéroport de Sion", "aeroway": "aerodrome", "iata": "SIR"}


def test_existing_unscheduled_airport_opens_one_criteria_request(conn, prop, owner):
    """Sion (SIR) n'a pas de vols réguliers selon OurAirports : la fiche d'un guide
    propriétaire existant ouvre UNE demande `criteria`, règle `airport_no_scheduled`
    (libellé « Cet aéroport n'a pas, ou presque pas, de vols réguliers. ») ; un guide voyageur, lui, est
    figé (hors périmètre de la revérification)."""
    from tests.test_refresh import _property
    poi = _poi(conn, prop, category_code="airport", name="Aéroport de Sion")
    _set_prev(conn, poi, SION)                      # relevé d'hier = relevé du jour
    osm = FakeOSM({_ref(conn, poi): _ans(conn, poi, SION)})
    judge = FakeJudge(REMOVE_99)
    rep = _run(conn, prop, osm, ask=judge)
    rep2 = _run(conn, prop, osm, ask=judge)
    rv = _reviews(conn, poi)
    assert rep.reviews_opened_by_reason == {"criteria": 1} and rep2.reviews_opened == 0
    assert len(rv) == 1 and rv[0]["reason"] == "criteria" and rv[0]["state"] == "pending"
    assert rv[0]["evidence"]["criteria"]["rule"] == "airport_no_scheduled"
    assert judge.calls == [] and _row(conn, poi)["status"] == "approved"
    listed = reviews.list_reviews(conn, prop)
    # Ce que l'écran « À vérifier » reçoit (`routers/reviews` → `criteria_rule`).
    assert [(r["evidence"] or {}).get("criteria", {}).get("rule")
            for r in listed if str(r["poi_id"]) == poi] == ["airport_no_scheduled"]

    guest = _property(owner, guest_guide=True)
    assert guest not in refresh.due_properties(conn, property_id=guest)
