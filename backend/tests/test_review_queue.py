"""File de validation, V2-95 : clôture par le juge (règle symétrique), auteur `system`
des doublons, fusion avec un remplaçant non retenu, actions permises exposées.

Contre la base réelle (déclencheurs) ; sources, remplaçants et juge FACTICES (aucun
réseau — `conftest._no_real_rematch_nor_judge`).
"""
from __future__ import annotations

import pytest

from enrich import refresh, reviews
from enrich.settings import settings
from tests.test_refresh import (FakeOSM, _poi, _property, _ref, _row,  # noqa: F401
                                _same, conn, owner, prop)
from tests.test_reviews import (REMOVE_99, FakeJudge, FakeRematch, _age, _el,  # noqa: F401
                                _no_judge, _problem_setup, _reviews, _run, api)

KEEP_95 = {"verdict": "keep", "confidence": 0.95, "reason": "Toujours ouvert, avis récents.",
           "evidence_url": "https://avis.example/jungly"}
KEEP_80 = {**KEEP_95, "confidence": 0.80}

# Colonnes de contrôle que le passage pose légitimement (tout le reste : intouché).
CONTROL = {"last_checked_at", "last_attempt_at", "source_state", "source_state_since",
           "source_tags", "updated_at"}


def _content(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in CONTROL}


def _journal(conn, poi_id) -> list[dict]:
    return conn.execute("SELECT * FROM content_changes WHERE entity_id = %s "
                        "AND action <> 'create' ORDER BY id", (poi_id,)).fetchall()


@pytest.fixture(params=[False, True], ids=["auto_apply_0", "auto_apply_1"])
def any_auto_apply(request, monkeypatch):
    monkeypatch.setattr(settings, "review_auto_apply", request.param)
    return request.param


def _unretained_case(conn, prop, *, status="rejected", human_fields=(), judge=None):
    """Fiche retenue disparue dont le remplaçant existe comme fiche NON retenue."""
    target, answers = _problem_setup(conn, prop)
    other = _poi(conn, prop, name="Casa Pepe", status=status, phone="+34 AUTRE",
                 human_fields=human_fields)
    other_ref = _ref(conn, other)
    _age(conn, target)
    _run(conn, prop, FakeOSM(answers), ask=judge or FakeJudge(REMOVE_99),
         rematch_fetch=FakeRematch([_el(other_ref, "Casa Pepe", amenity="restaurant")]))
    return target, other, other_ref, answers, _reviews(conn, target)[0]


# ── 1. « Garder » au-dessus du seuil : clôture par le juge ──────────────────

def test_keep_above_threshold_closed_by_judge_poi_untouched(conn, prop, any_auto_apply):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    before, j0 = _row(conn, target), _journal(conn, target)
    judge = FakeJudge(KEEP_95)
    rep = _run(conn, prop, FakeOSM(answers), ask=judge)
    rv = _reviews(conn, target)
    assert len(rv) == 1 and len(judge.calls) == 1
    rv = rv[0]
    assert (rv["state"], rv["resolved_by"], rv["judge_verdict"]) == ("dismissed", "judge",
                                                                     "keep")
    assert rv["resolved_at"] is not None and not rv["must_ask_owner"]
    assert rv["evidence"]["closed_by_judge"] is True
    assert rv["evidence"]["judge"]["evidence_url"] == KEEP_95["evidence_url"]
    assert rep.reviews_kept == 1 and rep.removed == 0 and rep.would_remove == 0
    after = _row(conn, target)
    assert after["status"] == "approved" and _content(after) == _content(before)
    assert _journal(conn, target) == j0                      # rien ne change dans le guide


# ── 2. Les gardes « retrait » n'empêchent pas une conservation ─────────────

@pytest.mark.parametrize("case", ["human_fields", "vital_category", "last_in_category"])
def test_keep_closes_despite_removal_guards(conn, prop, case):
    if case == "human_fields":
        target, answers = _problem_setup(conn, prop, human_fields=["phone"])
    elif case == "vital_category":
        target, answers = _problem_setup(conn, prop, category="pharmacy")
    else:
        target, answers = _poi(conn, prop, category_code="bakery"), {}
    _age(conn, target)
    _run(conn, prop, FakeOSM(answers), ask=FakeJudge(KEEP_95))
    rv = _reviews(conn, target)[0]
    assert case in rv["evidence"]["guards"]
    assert (rv["state"], rv["resolved_by"]) == ("dismissed", "judge")
    assert _row(conn, target)["status"] == "approved"


# ── 3-4. Garde de remplaçant ; confiance insuffisante ──────────────────────

def test_keep_with_replacement_existing_stays_pending(conn, prop):
    target, other, _ref_o, _a, rv = _unretained_case(conn, prop, judge=FakeJudge(KEEP_95))
    assert "replacement_existing" in rv["evidence"]["guards"]
    assert (rv["state"], rv["judge_verdict"]) == ("pending", "keep")
    assert rv["must_ask_owner"] and rv["resolved_by"] is None


def test_keep_with_duplicate_reason_never_closed_by_judge():
    v = reviews.judge.RemovalVerdict("keep", 0.99, "x", None)
    assert not reviews.decide_keep(v, [], reason="duplicate")
    assert not reviews.decide_keep(v, ["replacement_existing"], reason="missing")
    assert reviews.decide_keep(v, ["human_fields", "vital_category"], reason="missing")


@pytest.mark.parametrize("answer", [KEEP_80, {**REMOVE_99, "confidence": 0.5}])
def test_below_threshold_stays_pending(conn, prop, answer):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=FakeJudge(answer))
    rv = _reviews(conn, target)[0]
    assert rv["state"] == "pending" and rv["resolved_by"] is None
    assert rep.reviews_kept == 0


def test_keep_threshold_is_a_setting(conn, prop, monkeypatch):
    monkeypatch.setattr(settings, "review_keep_threshold", 0.97)
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    _run(conn, prop, FakeOSM(answers), ask=FakeJudge(KEEP_95))
    assert _reviews(conn, target)[0]["state"] == "pending"


# ── 5. Épisode : pas de nouvelle demande ni d'appel au juge ────────────────

def test_judge_closure_holds_for_episode_new_episode_reopens(conn, prop):
    target, answers = _problem_setup(conn, prop)
    _age(conn, target)
    _run(conn, prop, FakeOSM(answers), ask=FakeJudge(KEEP_95))
    assert _reviews(conn, target)[0]["state"] == "dismissed"
    # Même épisode : aucun appel au juge (_no_judge lève), aucune demande.
    rep = _run(conn, prop, FakeOSM(answers), ask=_no_judge)
    assert rep.ok and rep.reviews_opened == 0 and len(_reviews(conn, target)) == 1
    # Nouvel épisode (le lieu est revenu puis a de nouveau disparu) : nouvelle demande.
    _age(conn, target, days=9)
    judge = FakeJudge(REMOVE_99)
    rep = _run(conn, prop, FakeOSM(answers), ask=judge)
    rv = _reviews(conn, target)
    assert rep.reviews_opened == 1 and len(rv) == 2 and rv[1]["state"] == "pending"
    assert len(judge.calls) == 1


# ── 6. Doublon appliqué automatiquement : auteur `system` partout ──────────

def test_duplicate_auto_applied_status_by_system(conn, prop, monkeypatch):
    monkeypatch.setattr(settings, "review_auto_apply", True)
    target, answers = _problem_setup(conn, prop)
    twin = _poi(conn, prop, name="Casa Pepe")
    twin_ref = _ref(conn, twin)
    answers[twin_ref] = _same(conn, twin)
    _age(conn, target)
    rep = _run(conn, prop, FakeOSM(answers), ask=_no_judge,
               rematch_fetch=FakeRematch([_el(twin_ref, "Casa Pepe", amenity="restaurant")]))
    assert rep.ok and rep.removed == 1, rep.error
    row = _row(conn, target)
    assert (row["status"], row["status_by"]) == ("rejected", "system")
    rv = _reviews(conn, target)[0]
    assert (rv["state"], rv["resolved_by"], rv["judge_verdict"]) == ("auto_applied",
                                                                     "system", None)
    ch = conn.execute("SELECT * FROM content_changes WHERE id = %s",
                      (rv["evidence"]["applied_change_id"],)).fetchone()
    assert ch["actor"] == "system" and ch["new_value"]["status_by"] == "system"


def test_remove_poi_refuses_unexpected_actor(conn, prop):
    with pytest.raises(ValueError):
        reviews.remove_poi(conn, _poi(conn, prop), actor="owner")


# ── 7-9. Fusion ─────────────────────────────────────────────────────────────

def _url(pid, rid):
    return f"/api/properties/{pid}/reviews/{rid}"


def test_merge_nominal_then_next_check_follows_new_object(api):
    h, oid = api.register()
    with refresh.db.connect() as conn:
        pid = _property(oid)
        target, other, other_ref, answers, rv = _unretained_case(conn, pid)
        conn.execute("UPDATE pois SET source_tags = %s WHERE id = %s",
                     ('{"name": "Casa Pepe", "amenity": "restaurant"}', other))
        conn.commit()
        before, j0 = _row(conn, target), len(_journal(conn, target))
        lst = api.get(f"/api/properties/{pid}/reviews?state=pending", headers=h).json()
        assert lst[0]["can_merge"] is True and lst[0]["replacement_poi"] == {
            "id": other, "name": "Casa Pepe", "status": "rejected", "relation": "unretained"}
        r = api.post(f"{_url(pid, rv['id'])}/merge", headers=h)
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["state"], body["resolved_by"]) == ("merged", "owner")
        assert not any(body[k] for k in ("can_accept", "can_dismiss", "can_merge",
                                         "can_undo"))
        conn.rollback()
        assert conn.execute("SELECT 1 FROM pois WHERE id = %s", (other,)).fetchone() is None
        after = _row(conn, target)
        assert after["source_ref"] == other_ref and after["source_state"] == "ok"
        assert after["source_tags"] == {"name": "Casa Pepe", "amenity": "restaurant"}
        assert after["last_checked_at"] > before["last_attempt_at"]
        # Aucun autre champ modifié (nom, adresse, position, description, coup de cœur…).
        same = {k: v for k, v in after.items() if k not in CONTROL | {"source_ref"}}
        assert same == {k: v for k, v in before.items() if k not in CONTROL | {"source_ref"}}
        rows = _journal(conn, target)
        assert len(rows) == j0 + 1
        assert (rows[-1]["field"], rows[-1]["actor"], rows[-1]["new_value"]) == (
            "source_ref", "owner", other_ref)
        assert api.get(f"/api/properties/{pid}/reviews/summary",
                       headers=h).json() == {"pending": 0}

        # 9. Le contrôle suivant voit la fiche `ok` et reporte ses champs simples.
        answers[other_ref] = {**_same(conn, target), "phone": "+34 NOUVEL OBJET",
                              "tags": {"name": "Casa Pepe", "amenity": "restaurant"}}
        rep = _run(conn, pid, FakeOSM(answers), ask=_no_judge)
        assert rep.ok and rep.missing == 0
        row = _row(conn, target)
        assert row["source_state"] == "ok" and row["phone"] == "+34 NOUVEL OBJET"


def test_merge_refusals(api):
    h, oid = api.register()
    with refresh.db.connect() as conn:
        # Fiche non retenue portant une saisie humaine : 409, rien ne bouge.
        pid = _property(oid)
        target, other, other_ref, _a, rv = _unretained_case(conn, pid,
                                                            human_fields=["owner_comment"])
        item = api.get(f"/api/properties/{pid}/reviews", headers=h).json()[0]
        assert item["can_merge"] is False and item["replacement_has_human_fields"] is True
        r = api.post(f"{_url(pid, rv['id'])}/merge", headers=h)
        assert r.status_code == 409 and r.json()["detail"]["code"] == \
            "replacement_has_human_fields"
        assert "saisies" in r.json()["detail"]["message"]
        conn.rollback()
        assert _row(conn, other) is not None and _ref(conn, target) != other_ref
        assert _reviews(conn, target)[0]["state"] == "pending"

        # Un autre propriétaire : 404.
        h2, _ = api.register()
        assert api.post(f"{_url(pid, rv['id'])}/merge", headers=h2).status_code == 404

        # Demande sans remplaçant de ce type : 409.
        pid2 = _property(oid)
        t2, answers2 = _problem_setup(conn, pid2)
        _age(conn, t2)
        _run(conn, pid2, FakeOSM(answers2), ask=FakeJudge(REMOVE_99))
        rid2 = _reviews(conn, t2)[0]["id"]
        r = api.post(f"{_url(pid2, rid2)}/merge", headers=h)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "no_replacement"

        # Demande qui n'est plus en attente : 409.
        pid3 = _property(oid)
        _t3, _o3, _r3, _a3, rv3 = _unretained_case(conn, pid3)
        assert api.post(f"{_url(pid3, rv3['id'])}/dismiss", headers=h).status_code == 200
        r = api.post(f"{_url(pid3, rv3['id'])}/merge", headers=h)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "not_pending"


@pytest.mark.parametrize("status", ["suggested", "rejected"])
def test_merge_works_for_suggested_and_rejected(conn, prop, status):
    target, other, other_ref, _a, rv = _unretained_case(conn, prop, status=status)
    reviews.merge(conn, prop, rv["id"])
    conn.commit()
    assert _ref(conn, target) == other_ref
    assert conn.execute("SELECT 1 FROM pois WHERE id = %s", (other,)).fetchone() is None


# ── 10. Actions permises ────────────────────────────────────────────────────

def _r(**kw):
    base = {"state": "pending", "reason": "missing", "poi_status": "approved",
            "evidence": {}, "other_id": None, "other_status": None,
            "other_human_fields": []}
    base.update(kw)
    return base


REP = {"replacement_existing": {"poi_id": "x", "status": "rejected", "ref": "way/1"}}


@pytest.mark.parametrize("row,expected", [
    (_r(), (True, True, False, False)),
    (_r(reason="closed"), (True, True, False, False)),
    (_r(reason="requalified"), (True, True, False, False)),
    (_r(reason="criteria"), (True, True, False, False)),
    (_r(reason="criteria", evidence=REP, other_id="x", other_status="suggested"),
     (True, True, True, False)),
    (_r(evidence=REP, other_id="x", other_status="rejected"), (True, True, True, False)),
    (_r(evidence=REP, other_id="x", other_status="rejected",
        other_human_fields=["name"]), (True, True, False, False)),
    (_r(evidence=REP, other_id="x", other_status="approved"), (True, True, False, False)),
    (_r(evidence=REP, other_id=None), (True, True, False, False)),
    (_r(reason="duplicate", evidence={"duplicate_of": "y"}, other_id="y",
        other_status="approved"), (True, True, False, False)),
    (_r(poi_status="rejected"), (False, True, False, False)),
    (_r(state="auto_applied", poi_status="rejected", evidence={"applied_change_id": 7}),
     (False, False, False, True)),
    (_r(state="auto_applied", poi_status="rejected"), (False, False, False, False)),
    (_r(state="dismissed"), (False, False, False, False)),
    (_r(state="accepted", poi_status="rejected"), (False, False, False, False)),
    (_r(state="merged"), (False, False, False, False)),
    (_r(state="obsolete"), (False, False, False, False)),
])
def test_allowed_actions(row, expected):
    a = reviews.allowed_actions(row)
    assert (a["can_accept"], a["can_dismiss"], a["can_merge"], a["can_undo"]) == expected


def test_api_exposes_actions_summary_and_poi_source_state(api, monkeypatch):
    h, oid = api.register()
    with refresh.db.connect() as conn:
        pid = _property(oid)
        target, answers = _problem_setup(conn, pid)
        _age(conn, target)
        _run(conn, pid, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
        base = f"/api/properties/{pid}"
        assert api.get(f"{base}/reviews/summary", headers=h).json() == {"pending": 1}
        assert api.get(f"{base}/stats", headers=h).json()["reviews_pending"] == 1
        item = api.get(f"{base}/reviews?state=pending", headers=h).json()[0]
        assert (item["can_accept"], item["can_dismiss"], item["can_merge"],
                item["can_undo"]) == (True, True, False, False)
        assert item["replacement_poi"] is None
        pois = {p["id"]: p for p in api.get(f"{base}/pois", headers=h).json()}
        assert pois[target]["source_state"] == "missing"
        assert pois[target]["last_checked_at"] is not None
        h2, _ = api.register()
        assert api.get(f"{base}/reviews/summary", headers=h2).status_code == 404
        assert api.get(f"{base}/reviews?state=merged", headers=h).status_code == 200


def test_api_undo_flag_on_auto_applied(api, monkeypatch):
    monkeypatch.setattr(settings, "review_auto_apply", True)
    h, oid = api.register()
    with refresh.db.connect() as conn:
        pid = _property(oid)
        target, answers = _problem_setup(conn, pid)
        _age(conn, target)
        _run(conn, pid, FakeOSM(answers), ask=FakeJudge(REMOVE_99))
        item = api.get(f"/api/properties/{pid}/reviews?state=auto_applied",
                       headers=h).json()[0]
        assert (item["can_accept"], item["can_dismiss"], item["can_merge"],
                item["can_undo"]) == (False, False, False, True)


@pytest.mark.parametrize("evidence, expected", [
    ({"criteria": {"rule": "airport_not_public", "tags": {"military": "airfield"}}},
     "airport_not_public"),
    ({"criteria": {"tags": {}}}, None),
    ({}, None),
])
def test_api_exposes_criteria_rule_not_tags(api, evidence, expected):
    """V2-95b : la règle `criteria` est exposée pour l'écran ; les étiquettes brutes non."""
    import json
    h, oid = api.register()
    with refresh.db.connect() as conn:
        pid = _property(oid)
        poi = _poi(conn, pid, name="Base Aérea", status="approved")
        conn.execute("INSERT INTO poi_reviews (property_id, poi_id, reason, evidence, "
                     "must_ask_owner) VALUES (%s, %s, 'criteria', %s::jsonb, TRUE)",
                     (pid, poi, json.dumps(evidence)))
        conn.commit()
    item = api.get(f"/api/properties/{pid}/reviews?state=pending", headers=h).json()[0]
    assert item["reason"] == "criteria" and item["criteria_rule"] == expected
    assert "military" not in json.dumps(item)


def test_migration_047_and_schema():
    from tests.test_refresh import ROOT
    for path in (ROOT / "db" / "migrations" / "047_review_merge.sql",
                 ROOT / "db" / "schema.sql"):
        t = " ".join(path.read_text().split())
        assert "'obsolete', 'merged'" in t, path
        assert "('owner', 'judge', 'system')" in t, path
    # deploy.sh REJOUE toutes les migrations : la 042 ne doit jamais rétrécir la
    # contrainte (sinon un déploiement échoue dès qu'une fiche porte 'system').
    t042 = (ROOT / "db" / "migrations" / "042_poi_provenance.sql").read_text()
    assert "('owner', 'judge', 'system')" in t042
    # Idem pour la 044 (V2-95b) : 'requalified' ajouté par la 045.
    t044 = " ".join((ROOT / "db" / "migrations" / "044_poi_source_check.sql").read_text().split())
    assert "('ok', 'closed', 'missing', 'requalified')" in t044
