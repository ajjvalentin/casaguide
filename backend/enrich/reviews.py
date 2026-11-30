"""File de validation des lieux disparus, fermés ou requalifiés (V2-94, migration 045).

Ordre de traitement d'une fiche à problème (appelé par `enrich/refresh.py`) :
remplaçant d'abord (`enrich/rematch.py`) ; à défaut, PERSISTANCE du constat ; puis
juge ; puis retrait ou question au propriétaire.

**Invariant : un lieu n'est retiré d'un guide que par le propriétaire, ou par le juge
au-dessus du seuil quand aucune garde ne s'applique ; jamais par le seul constat de la
source.** Et tant que `CASAGUIDE_REVIEW_AUTO_APPLY=0` (défaut), le juge rend son avis,
il est enregistré (`evidence.would_auto_apply`), et RIEN n'est retiré.

1. Ouverture (`plan_reviews` / `open_reviews`) : un constat `missing` | `closed` |
   `requalified` qui dure depuis au moins `CASAGUIDE_REVIEW_MIN_DAYS` ouvre UNE demande
   (`kind='removal'`) ; une fiche dont le remplaçant est déjà une autre fiche RETENUE
   ouvre une demande `duplicate` (constat factuel, sans juge). Pas de seconde demande
   `pending` (index unique) ; pas de réouverture après `dismissed` pour le MÊME épisode
   (`source_state_since`) ; un NOUVEL épisode rouvre.
2. Clôture : état redevenu `ok`, ou fiche qui n'est plus retenue ⇒ `obsolete`
   (`resolved_by='system'`).
3. Gardes (`guards`) — la demande est TOUJOURS posée au propriétaire si : la fiche a un
   champ saisi par un humain ; sa catégorie est vitale (plancher V2-80) ; son retrait
   viderait la catégorie du guide. Recalculées au moment d'appliquer.
4. Juge (`judge_review`) : prompt dédié (`judge.build_removal_prompt`), recherche web,
   JSON strict validé (`judge.parse_removal_verdict`) ; coût dans `api_costs`
   (`operation='review'`) même en échec ; un échec ne retire rien ; plafond d'appels
   PAR PASSAGE (`ReviewBudget`).
5. Application (`apply_outcome`) : AUTO_APPLY=1, aucune garde, `remove` ≥ seuil ⇒ fiche
   `rejected` (`status_by='judge'`), demande `auto_applied`, journalisé et annulable.
   Sinon la demande reste `pending` et la fiche reste affichée.
6. Décisions du propriétaire (`accept` / `dismiss` / `undo`) : l'API les expose.
7. Hors critères (V2-94b, motif `criteria`) : fiche retenue autrefois, que les règles
   du jour écartent, sans que la source ait changé. Question posée UNE fois au
   propriétaire (`must_ask_owner`), le jour même, SANS juge (aucun appel IA), jamais
   appliquée automatiquement ; dès qu'une demande `criteria` existe pour une fiche,
   quel que soit son état, aucune autre de ce motif ne s'ouvre.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import judge, journal
from .settings import settings

log = logging.getLogger("casaguide.reviews")

KIND = "removal"
PROBLEM_STATES = ("missing", "closed", "requalified")
CRITERIA = "criteria"
# Motifs jamais soumis au juge : `duplicate` (constat factuel), `criteria` (question
# de pertinence posée au seul propriétaire — V2-94b).
NO_JUDGE_REASONS = ("duplicate", CRITERIA)
RETAINED = ("approved", "edited")

# Catégories VITALES : la liste du plancher vital (V2-80), réutilisée telle quelle.
from .pipeline import _VITAL_CATEGORIES as VITAL_CATEGORIES  # noqa: E402

# ask(prompt, city, country_code) -> (data JSON, meta {units, cost_cts, attempts})
JudgeAsk = Callable[[str, str, str], "tuple[dict, dict]"]


def _default_ask(prompt: str, city: str, country_code: str) -> tuple[dict, dict]:
    """Appel réel : Claude + recherche web, sur le patron des découvertes web
    (`claude_enrich._ask_web_search_json` : retry borné, coût par essai)."""
    import anthropic   # noqa: PLC0415

    from . import claude_enrich   # noqa: PLC0415
    import os   # noqa: PLC0415
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    try:
        return claude_enrich._ask_web_search_json(
            client, prompt, city=city or "", country_code=country_code or "",
            max_searches=settings.review_max_searches,
            max_tokens=settings.review_max_tokens)
    finally:
        client.close()


@dataclass
class ReviewBudget:
    """Plafond d'appels au juge pour TOUT un passage (partagé entre logements)."""
    max_calls: int
    used: int = 0

    def take(self) -> bool:
        if self.used >= self.max_calls:
            return False
        self.used += 1
        return True

    @classmethod
    def from_settings(cls) -> "ReviewBudget":
        return cls(settings.review_max_ai_calls)


# ── Lecture ──────────────────────────────────────────────────────────────────

def _rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    rows = cur.fetchall()
    if rows and not isinstance(rows[0], dict):
        names = [d.name for d in cur.description]
        rows = [dict(zip(names, r)) for r in rows]
    return rows


def pending_by_poi(conn, property_id: str) -> dict[str, dict]:
    return {str(r["poi_id"]): r for r in _rows(
        conn, "SELECT * FROM poi_reviews WHERE property_id = %s AND kind = %s "
              "AND state = 'pending'", (property_id, KIND))}


def dismissed_episodes(conn, property_id: str) -> set[tuple[str, Any]]:
    """(fiche, épisode) pour lesquels le propriétaire a déjà répondu « garder »."""
    return {(str(r["poi_id"]), r["source_state_since"]) for r in _rows(
        conn, "SELECT poi_id, source_state_since FROM poi_reviews "
              "WHERE property_id = %s AND kind = %s AND state = 'dismissed'",
        (property_id, KIND))}


def criteria_asked(conn, property_id: str) -> set[str]:
    """Fiches pour lesquelles une demande `criteria` existe, QUEL QUE SOIT son état :
    la question n'est posée qu'une fois (et le remplaçant cherché qu'une fois)."""
    return {str(r["poi_id"]) for r in _rows(
        conn, "SELECT DISTINCT poi_id FROM poi_reviews WHERE property_id = %s "
              "AND kind = %s AND reason = %s", (property_id, KIND, CRITERIA))}


def guards(conn, poi_id: str) -> list[str]:
    """Gardes qui interdisent le retrait automatique (état COURANT de la base) :
    `human_fields` (un champ saisi par un humain), `vital_category` (plancher V2-80),
    `last_in_category` (le retrait viderait la catégorie du guide)."""
    r = _rows(conn, """
        SELECT p.human_fields, p.category_code,
               (SELECT count(*) FROM pois o
                 WHERE o.property_id = p.property_id AND o.id <> p.id
                   AND o.category_code = p.category_code
                   AND o.status IN ('approved', 'edited')) AS others
        FROM pois p WHERE p.id = %s""", (poi_id,))
    if not r:
        return []
    row = r[0]
    out = []
    if row["human_fields"]:
        out.append("human_fields")
    if row["category_code"] in VITAL_CATEGORIES:
        out.append("vital_category")
    if row["others"] == 0:
        out.append("last_in_category")
    return out


# ── Ouverture / clôture ──────────────────────────────────────────────────────

@dataclass
class Observation:
    """Ce que le passage a constaté sur une fiche retenue CONTRÔLÉE."""
    poi_id: str
    state: str                              # ok | missing | closed | requalified
    since: _dt.datetime | None              # début de l'épisode (source_state_since)
    source_ref: str | None = None
    rematch: dict | None = None             # Decision.evidence()
    duplicate_of: str | None = None         # remplaçant = autre fiche RETENUE
    replacement_existing: dict | None = None  # remplaçant = fiche suggested/rejected
    criteria: dict | None = None            # V2-94b : hors critères {tags, rule}, à demander
    criteria_seen: bool = False             # V2-94b : hors critères ce contrôle (demandé ou non)


@dataclass
class ReviewPlan:
    to_open: list[dict] = field(default_factory=list)
    to_obsolete: list[int] = field(default_factory=list)


def _days(since: _dt.datetime | None, now: _dt.datetime) -> int | None:
    return None if since is None else max(0, (now - since).days)


def plan_reviews(conn, property_id: str, observations: list[Observation],
                 now: _dt.datetime) -> ReviewPlan:
    """Demandes à ouvrir et à clore pour un logement. LECTURES seulement (sert aussi le
    passage à blanc). Une fiche non contrôlée ce passage (absente d'`observations`)
    garde sa demande en l'état."""
    plan = ReviewPlan()
    pending = pending_by_poi(conn, property_id)
    dismissed = dismissed_episodes(conn, property_id)
    obs = {o.poi_id: o for o in observations}
    # Fiches qui ne sont plus retenues (rejetées ou supprimées à la main) : sans objet.
    retained = {str(r["id"]) for r in _rows(
        conn, "SELECT id FROM pois WHERE property_id = %s "
              "AND status IN ('approved', 'edited')", (property_id,))}
    for poi_id, rv in pending.items():
        o = obs.get(poi_id)
        if poi_id not in retained:
            plan.to_obsolete.append(rv["id"])
        elif o is None:
            continue
        elif rv["reason"] == CRITERIA:
            # Sans objet dès que la fiche n'est plus hors critères (correspond de
            # nouveau, ou autre constat : disparue, fermée, requalifiée).
            if not (o.state == "ok" and o.criteria_seen):
                plan.to_obsolete.append(rv["id"])
        elif o.state == "ok" and o.duplicate_of is None:
            plan.to_obsolete.append(rv["id"])
    obsolete = set(plan.to_obsolete)
    busy = {pid for pid, rv in pending.items() if rv["id"] not in obsolete}
    asked = criteria_asked(conn, property_id)
    min_age = _dt.timedelta(days=settings.review_min_days)
    for o in observations:
        if o.poi_id in busy:
            continue
        if o.criteria is not None and o.state == "ok":
            if o.poi_id in asked:
                continue      # une seule fois par fiche, quel que soit l'état
            evidence = {"observation": {"state": "ok", "source_ref": o.source_ref},
                        "criteria": o.criteria, "replacement": o.rematch,
                        "guards": guards(conn, o.poi_id) + [CRITERIA],
                        "would_auto_apply": False}
            if o.duplicate_of:
                evidence["duplicate_of"] = o.duplicate_of
            if o.replacement_existing:
                evidence["replacement_existing"] = o.replacement_existing
            plan.to_open.append({"poi_id": o.poi_id, "reason": CRITERIA,
                                 "since": o.since or now, "evidence": evidence,
                                 "must_ask_owner": True})
            continue
        if o.duplicate_of is None and o.state not in PROBLEM_STATES:
            continue
        if o.since is None or now - o.since < min_age:
            continue          # constat trop récent : on attend un second contrôle
        if (o.poi_id, o.since) in dismissed:
            continue          # « garder » déjà répondu pour cet épisode
        reason = "duplicate" if o.duplicate_of else o.state
        evidence: dict[str, Any] = {
            "observation": {"state": o.state, "since": o.since.isoformat(),
                            "days": _days(o.since, now), "source_ref": o.source_ref},
            "replacement": o.rematch,
        }
        if o.duplicate_of:
            evidence["duplicate_of"] = o.duplicate_of
        if o.replacement_existing:
            evidence["replacement_existing"] = o.replacement_existing
        g = guards(conn, o.poi_id)
        if o.replacement_existing:
            g = g + ["replacement_existing"]   # le propriétaire seul peut arbitrer
        evidence["guards"] = g
        plan.to_open.append({"poi_id": o.poi_id, "reason": reason, "since": o.since,
                             "evidence": evidence, "must_ask_owner": bool(g)})
    return plan


def open_reviews(conn, property_id: str,
                 plan: ReviewPlan) -> tuple[int, int, list[str]]:
    """Écrit le plan (sans valider). Renvoie (ouvertes, closes, motifs ouverts)."""
    closed = 0
    if plan.to_obsolete:
        closed = conn.execute(
            "UPDATE poi_reviews SET state = 'obsolete', resolved_at = now(), "
            "resolved_by = 'system' WHERE id = ANY(%s) AND state = 'pending'",
            (plan.to_obsolete,)).rowcount
    opened, reasons = 0, []
    for r in plan.to_open:
        n = conn.execute(
            """INSERT INTO poi_reviews (property_id, poi_id, kind, reason,
                                        source_state_since, evidence, must_ask_owner)
               VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
               ON CONFLICT (poi_id, kind) WHERE state = 'pending' DO NOTHING""",
            (property_id, r["poi_id"], KIND, r["reason"], r["since"],
             json.dumps(r["evidence"], default=str), r["must_ask_owner"])).rowcount
        opened += n
        reasons += [r["reason"]] * n
    return opened, closed, reasons


def to_judge(conn, property_id: str) -> list[dict]:
    """Demandes `pending` sans avis du juge (hors `duplicate`, constat factuel), avec
    ce qu'il faut pour le prompt. Les plus anciennes d'abord."""
    return _rows(conn, """
        SELECT r.id, r.poi_id, r.reason, r.source_state_since, r.evidence,
               p.name, p.category_code, p.locality, p.address, p.phone, p.website,
               p.source_state, pr.city, pr.country_code
        FROM poi_reviews r JOIN pois p ON p.id = r.poi_id
             JOIN properties pr ON pr.id = r.property_id
        WHERE r.property_id = %s AND r.kind = %s AND r.state = 'pending'
          AND r.judge_verdict IS NULL AND r.reason <> ALL(%s)
        ORDER BY r.created_at, r.id""", (property_id, KIND, list(NO_JUDGE_REASONS)))


def duplicates_to_apply(conn, property_id: str) -> list[dict]:
    """Demandes `duplicate` en attente qui n'ont pas encore été évaluées."""
    return _rows(conn, """
        SELECT id, poi_id, reason, evidence FROM poi_reviews
        WHERE property_id = %s AND kind = %s AND state = 'pending'
          AND reason = 'duplicate' AND NOT (evidence ? 'would_auto_apply')
        ORDER BY id""", (property_id, KIND))


# ── Le juge ──────────────────────────────────────────────────────────────────

@dataclass
class JudgeOutcome:
    review_id: int
    verdict: judge.RemovalVerdict | None
    attempts: list[dict]
    error: str | None = None

    @property
    def cost_cts(self) -> float:
        return round(sum(a.get("cost_cts", 0.0) for a in self.attempts), 4)


def judge_review(review: dict, ask: JudgeAsk | None = None,
                 now: _dt.datetime | None = None) -> JudgeOutcome:
    """UN appel au juge (réseau — aucune transaction ne doit être ouverte). N'écrit
    rien. Un échec (réseau, JSON, contrat) rend `verdict=None` avec le coût dépensé."""
    ask = ask or _default_ask
    now = now or _dt.datetime.now(_dt.timezone.utc)
    ev = review.get("evidence") or {}
    since = review.get("source_state_since")
    observation = {"state": (ev.get("observation") or {}).get("state")
                   or review.get("reason"),
                   "days": _days(since, now)}
    rejected = ((ev.get("replacement") or {}).get("candidates")) or []
    prompt = judge.build_removal_prompt(
        {"city": review.get("city"), "country_code": review.get("country_code")},
        review, observation, rejected)
    try:
        data, meta = ask(prompt, review.get("locality") or review.get("city") or "",
                         review.get("country_code") or "")
    except Exception as exc:  # noqa: BLE001 — un échec du juge ne retire jamais rien
        attempts = getattr(exc, "attempts", None) or []
        log.warning("Juge des retraits en échec (demande %s) : %s", review["id"], exc)
        return JudgeOutcome(review["id"], None, attempts,
                            f"{type(exc).__name__}: {str(exc)[:200]}")
    attempts = meta.get("attempts") or [{"units": meta.get("units", 0),
                                         "cost_cts": meta.get("cost_cts", 0.0)}]
    try:
        verdict = judge.parse_removal_verdict(data)
    except judge.RemovalVerdictError as exc:
        log.warning("Réponse du juge invalide (demande %s) : %s", review["id"], exc)
        return JudgeOutcome(review["id"], None, attempts, f"réponse invalide : {exc}")
    return JudgeOutcome(review["id"], verdict, attempts)


# ── Application ──────────────────────────────────────────────────────────────

def decide(verdict: judge.RemovalVerdict | None, g: list[str], *,
           factual: bool = False) -> bool:
    """Vrai si la demande PEUT être appliquée sans le propriétaire : aucune garde et
    (constat factuel, ou verdict `remove` à confiance ≥ seuil). PURE."""
    if g:
        return False
    if factual:
        return True
    return (verdict is not None and verdict.verdict == "remove"
            and verdict.confidence >= settings.review_remove_threshold)


def remove_poi(conn, poi_id: str, *, actor: str) -> int | None:
    """Passe la fiche `rejected` (`status_by='judge'`) ; renvoie l'id de la ligne de
    journal `status` (pour l'annulation), ou None si la fiche n'était plus retenue."""
    with journal.acting(conn, actor):
        row = conn.execute(
            "UPDATE pois SET status = 'rejected', status_by = 'judge', status_at = now() "
            "WHERE id = %s AND status IN ('approved', 'edited') RETURNING id",
            (poi_id,)).fetchone()
    if row is None:
        return None
    ch = _rows(conn, "SELECT id FROM content_changes WHERE entity_id = %s "
                     "AND action = 'status' ORDER BY id DESC LIMIT 1", (poi_id,))
    return ch[0]["id"] if ch else None


def apply_outcome(conn, review: dict, outcome: JudgeOutcome | None, *,
                  property_id: str, job_id: str | None,
                  factual: bool = False) -> dict[str, Any]:
    """Enregistre l'avis du juge (ou le constat factuel) et applique s'il y a lieu.
    Sans valider. Renvoie {judged, would_remove, removed}."""
    res = {"judged": 0, "would_remove": 0, "removed": 0}
    if review.get("reason") == CRITERIA:
        return res       # V2-94b : jamais de juge, jamais d'application automatique
    if outcome is not None and outcome.attempts and job_id is not None:
        from . import db   # noqa: PLC0415
        db.record_costs(conn, property_id, job_id, "anthropic", "review",
                        outcome.attempts)
    rid, poi_id = review["id"], str(review["poi_id"])
    if outcome is not None and outcome.verdict is None:
        conn.execute(
            "UPDATE poi_reviews SET evidence = evidence || %s::jsonb WHERE id = %s",
            (json.dumps({"judge_error": outcome.error,
                         "judged_failed_at": _dt.date.today().isoformat(),
                         "judge_cost_cts": outcome.cost_cts}), rid))
        return res
    verdict = outcome.verdict if outcome is not None else None
    g = guards(conn, poi_id)
    if "replacement_existing" in ((review.get("evidence") or {}).get("guards") or []):
        g.append("replacement_existing")
    can = decide(verdict, g, factual=factual)
    patch: dict[str, Any] = {"guards": g, "would_auto_apply": can}
    if verdict is not None:
        res["judged"] = 1
        patch["judge"] = {"evidence_url": verdict.evidence_url,
                          "cost_cts": outcome.cost_cts}
    if can and not settings.review_auto_apply:
        res["would_remove"] = 1
    applied = None
    if can and settings.review_auto_apply:
        applied = remove_poi(conn, poi_id, actor="system" if factual else "judge")
        if applied is not None:
            patch["applied_change_id"] = applied
            res["removed"] = 1
    conn.execute(
        """UPDATE poi_reviews SET evidence = evidence || %(p)s::jsonb,
               judge_verdict = %(v)s, judge_confidence = %(c)s, judge_reason = %(r)s,
               must_ask_owner = %(m)s,
               state = CASE WHEN %(applied)s THEN 'auto_applied' ELSE state END,
               resolved_at = CASE WHEN %(applied)s THEN now() ELSE resolved_at END,
               resolved_by = CASE WHEN %(applied)s THEN %(by)s ELSE resolved_by END
           WHERE id = %(id)s""",
        {"p": json.dumps(patch), "id": rid,
         "v": verdict.verdict if verdict else None,
         "c": verdict.confidence if verdict else None,
         "r": verdict.reason if verdict else None,
         "m": bool(g), "applied": applied is not None,
         "by": "system" if factual else "judge"})
    return res


# ── Décisions du propriétaire (API) ──────────────────────────────────────────

class ReviewError(Exception):
    """Décision impossible. `code` : not_found | not_pending | not_auto_applied |
    poi_not_retained | revert_conflict."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_LIST_SQL = """
    SELECT r.id, r.poi_id, r.kind, r.reason, r.state, r.source_state_since,
           r.judge_verdict, r.judge_confidence, r.judge_reason, r.must_ask_owner,
           r.evidence, r.created_at, r.resolved_at, r.resolved_by,
           p.name AS poi_name, p.category_code, p.status AS poi_status,
           p.source_ref,
           CASE WHEN r.source_state_since IS NULL THEN NULL
                ELSE (current_date - r.source_state_since::date) END AS days_since
    FROM poi_reviews r JOIN pois p ON p.id = r.poi_id
    WHERE r.property_id = %(pid)s
"""


def list_reviews(conn, property_id: str, state: str | None = None) -> list[dict]:
    sql = _LIST_SQL + (" AND r.state = %(st)s" if state else "") + " ORDER BY r.id"
    return _rows(conn, sql, {"pid": property_id, "st": state})


def _get(conn, property_id: str, review_id: int, *, lock: bool = True) -> dict:
    r = _rows(conn, "SELECT * FROM poi_reviews WHERE id = %s AND property_id = %s"
                    + (" FOR UPDATE" if lock else ""), (review_id, property_id))
    if not r:
        raise ReviewError("not_found", "Demande introuvable pour ce logement")
    return r[0]


def _resolve(conn, review_id: int, state: str) -> None:
    conn.execute("UPDATE poi_reviews SET state = %s, resolved_at = now(), "
                 "resolved_by = 'owner' WHERE id = %s", (state, review_id))


def accept(conn, property_id: str, review_id: int) -> dict:
    """Le propriétaire accepte le retrait : fiche `rejected` (`status_by='owner'`,
    journal `owner`), demande `accepted`. Sans valider."""
    rv = _get(conn, property_id, review_id)
    if rv["state"] != "pending":
        raise ReviewError("not_pending", "Cette demande n'est plus en attente")
    with journal.acting(conn, "owner"):
        row = conn.execute(
            "UPDATE pois SET status = 'rejected', status_by = 'owner', status_at = now() "
            "WHERE id = %s AND property_id = %s AND status IN ('approved', 'edited') "
            "RETURNING id", (rv["poi_id"], property_id)).fetchone()
    if row is None:
        raise ReviewError("poi_not_retained", "Ce lieu n'est plus affiché dans le guide")
    _resolve(conn, review_id, "accepted")
    return _get(conn, property_id, review_id, lock=False)


def dismiss(conn, property_id: str, review_id: int) -> dict:
    """Le propriétaire garde le lieu : demande `dismissed` (vaut pour cet épisode),
    la fiche n'est pas touchée. Sans valider."""
    rv = _get(conn, property_id, review_id)
    if rv["state"] != "pending":
        raise ReviewError("not_pending", "Cette demande n'est plus en attente")
    _resolve(conn, review_id, "dismissed")
    return _get(conn, property_id, review_id, lock=False)


def undo(conn, property_id: str, review_id: int) -> dict:
    """Annule un retrait automatique : `journal.revert_change` (auteur `owner`) sur la
    ligne de statut enregistrée, puis demande `dismissed`. Sans valider."""
    rv = _get(conn, property_id, review_id)
    if rv["state"] != "auto_applied":
        raise ReviewError("not_auto_applied", "Seul un retrait automatique s'annule")
    change_id = (rv["evidence"] or {}).get("applied_change_id")
    if change_id is None:
        raise ReviewError("revert_conflict", "Retrait sans trace au journal")
    res = journal.revert_change(conn, int(change_id), actor="owner")
    if res.outcome != "reverted":
        raise ReviewError("revert_conflict",
                          f"Annulation impossible ({res.reason or res.outcome})")
    _resolve(conn, review_id, "dismissed")
    return _get(conn, property_id, review_id, lock=False)
