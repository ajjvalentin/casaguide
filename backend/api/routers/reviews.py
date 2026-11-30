"""File de validation des lieux disparus, fermés ou requalifiés (V2-94).

Le moteur (`enrich/reviews.py`, tâche de nuit) ouvre les demandes ; le propriétaire
les tranche ici. Aucune interface dans cette mission (écran : mission suivante).

- `GET  …/reviews?state=pending`        : demandes, nom du lieu, motif, durée du
  constat, avis du juge ;
- `POST …/reviews/{id}/accept`          : retrait accepté — fiche `rejected`
  (`status_by='owner'`, journal `owner`), demande `accepted` ;
- `POST …/reviews/{id}/dismiss`         : le lieu est gardé — demande `dismissed`
  (vaut pour cet épisode de la source) ; la fiche n'est pas touchée ;
- `POST …/reviews/{id}/undo`            : annule un retrait AUTOMATIQUE
  (`journal.revert_change`, auteur `owner`), demande `dismissed`.

Droits : `OwnedProperty` (un autre propriétaire reçoit 404) ; écritures sous
`require_write_access`.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from enrich import reviews as engine

from ..deps import Conn, OwnedProperty, require_write_access

router = APIRouter(prefix="/api/properties/{property_id}/reviews", tags=["reviews"])

_STATES = {"pending", "auto_applied", "accepted", "dismissed", "obsolete"}
_HTTP = {"not_found": status.HTTP_404_NOT_FOUND}


def _out(r: dict) -> dict:
    ev = r.get("evidence") or {}
    return {
        "id": r["id"], "poi_id": str(r["poi_id"]), "poi_name": r.get("poi_name"),
        "category_code": r.get("category_code"), "poi_status": r.get("poi_status"),
        "kind": r["kind"], "reason": r["reason"], "state": r["state"],
        "source_state_since": r.get("source_state_since"),
        "days_since": r.get("days_since"),
        "must_ask_owner": r["must_ask_owner"], "guards": ev.get("guards") or [],
        "judge": (None if r.get("judge_verdict") is None else {
            "verdict": r["judge_verdict"], "confidence": r["judge_confidence"],
            "reason": r["judge_reason"],
            "evidence_url": (ev.get("judge") or {}).get("evidence_url")}),
        "would_auto_apply": ev.get("would_auto_apply"),
        "replacement": ev.get("replacement"),
        "created_at": r.get("created_at"), "resolved_at": r.get("resolved_at"),
        "resolved_by": r.get("resolved_by"),
    }


def _one(conn, pid: str, review_id: int) -> dict:
    for r in engine.list_reviews(conn, pid):
        if r["id"] == review_id:
            return _out(r)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                        detail="Demande introuvable pour ce logement")


def _act(fn, conn, prop, review_id: int) -> dict:
    pid = str(prop["id"])
    try:
        fn(conn, pid, review_id)
    except engine.ReviewError as exc:
        raise HTTPException(status_code=_HTTP.get(exc.code, status.HTTP_409_CONFLICT),
                            detail={"code": exc.code, "message": str(exc)}) from exc
    return _one(conn, pid, review_id)


@router.get("")
def list_reviews(conn: Conn, prop: OwnedProperty,
                 state: str | None = Query(default=None)):
    if state is not None and state not in _STATES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"État invalide : {state}")
    return [_out(r) for r in engine.list_reviews(conn, str(prop["id"]), state)]


@router.post("/{review_id}/accept", dependencies=[Depends(require_write_access)])
def accept_review(review_id: int, conn: Conn, prop: OwnedProperty):
    return _act(engine.accept, conn, prop, review_id)


@router.post("/{review_id}/dismiss", dependencies=[Depends(require_write_access)])
def dismiss_review(review_id: int, conn: Conn, prop: OwnedProperty):
    return _act(engine.dismiss, conn, prop, review_id)


@router.post("/{review_id}/undo", dependencies=[Depends(require_write_access)])
def undo_review(review_id: int, conn: Conn, prop: OwnedProperty):
    return _act(engine.undo, conn, prop, review_id)
