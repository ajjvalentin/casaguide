"""Revérification planifiée des lieux auprès de leur source d'origine (V2-93).

Chaque nuit (`ops/refresh_pois.py` + timer), pour chaque logement DÛ :
  1. interroger les sources PAR IDENTIFIANT (OSM : Overpass `node(id:…)` ; Overture :
     cache de zone local uniquement) — aucun appel IA ;
  2. poser `last_checked_at`, `source_state` (+ `source_state_since` si l'état change)
     sur toutes les fiches contrôlées ;
  3. reporter `phone` / `website` / `opening_hours` selon `locks.plan_refresh` (verrou
     par champ : une saisie humaine n'est jamais écrasée, une source muette n'efface
     rien) — UNE écriture par fiche, journalisée par le déclencheur (auteur `system`,
     lot + job de l'exécution).

Périmètre : logements `published`, hors `guest_guide` (instantané figé acheté à vie,
V2-54) et hors `demo` ; fiches `approved`/`edited`, `source` ∈ {osm, overture},
`source_ref` non NULL. Les autres fiches retenues (`web`, `claude`, `owner`) n'ont pas
d'identifiant réinterrogeable : comptées « non revérifiables », jamais touchées. Une
fiche `suggested` ou `rejected` n'est jamais lue.

Un lieu FERMÉ ou DISPARU à la source est CONSTATÉ (`source_state`) et rien d'autre :
aucun champ n'est reporté depuis un élément fermé/disparu (un `opening_hours=closed`
n'est pas un horaire), et la fiche reste servie dans le guide (retrait : V2-94).

Les deux fetchers sont injectables (tests sans réseau) :
  osm_fetch(refs) -> {ref: {state, phone, website, opening_hours}}
  overture_fetch(refs, lat, lon) -> même forme, ou None (hors zone en cache).

Nouvelles tentatives (V2-93b) : la revérification n'est pas pressée — politique
`overpass.refresh_policy()` (4 passes, 30/60/120 s, `Retry-After` prioritaire) et pause
`refresh_property_pause_s` entre deux logements (attentes injectables, `sleep`). Un refus
du COMPTE Overpass (`OverpassAccountError` : quota épuisé, 401, 403) ARRÊTE le passage :
les logements restants ne sont pas tentés (ils échoueraient tous) et le bilan le dit.
"""
from __future__ import annotations

import datetime as _dt
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import db, journal, locks, overpass, overture, rematch, reviews
from .settings import settings

log = logging.getLogger("casaguide.refresh")

CHECKABLE_SOURCES = ("osm", "overture")
RETAINED = ("approved", "edited")

OsmFetch = Callable[[list[str]], dict[str, dict]]
OvertureFetch = Callable[[list[str], float, float], "dict[str, dict] | None"]


_sleep = time.sleep   # injectable (tests : aucun vrai sommeil)


def _default_osm_fetch(refs: list[str]) -> dict[str, dict]:
    # V2-94 : avec les étiquettes (détection de la requalification).
    return overpass.fetch_by_refs(refs, policy=overpass.refresh_policy(), with_tags=True)


def _default_overture_fetch(refs: list[str], lat: float, lon: float):
    return overture.fetch_cached_by_gers(refs, lat, lon)


# ── Sélection ────────────────────────────────────────────────────────────────

_SCOPE_SQL = """
    FROM properties pr JOIN pois p ON p.property_id = pr.id
    WHERE pr.status = 'published' AND NOT pr.guest_guide AND NOT pr.demo
      AND p.status IN ('approved', 'edited')
      AND p.source IN ('osm', 'overture') AND p.source_ref IS NOT NULL
"""


def due_properties(conn, *, max_age_days: int | None = None,
                   property_id: str | None = None,
                   limit: int | None = None) -> list[str]:
    """Logements du périmètre dont au moins une fiche revérifiable n'a jamais été
    TENTÉE ou ne l'a pas été depuis plus de `max_age_days`. Les plus en retard d'abord.
    `property_id` (passage à la main) : ce logement seul, QUEL QUE SOIT l'âge de ses
    contrôles, mais toujours soumis au périmètre (jamais un guide voyageur ni une
    démonstration).

    V2-94 : l'âge se mesure sur la plus récente de `last_checked_at` (dernier contrôle
    réussi) et `last_attempt_at` (dernière tentative, même infructueuse — Overture hors
    cache) : un logement aux fiches non contrôlables n'est plus « dû » chaque nuit."""
    age = settings.refresh_max_age_days if max_age_days is None else max_age_days
    sql = f"""SELECT pr.id
              {_SCOPE_SQL}
                AND (%(pid)s::uuid IS NOT NULL
                     OR GREATEST(p.last_checked_at, p.last_attempt_at) IS NULL
                     OR GREATEST(p.last_checked_at, p.last_attempt_at)
                        < now() - make_interval(days => %(age)s))
                AND (%(pid)s::uuid IS NULL OR pr.id = %(pid)s::uuid)
              GROUP BY pr.id
              ORDER BY min(COALESCE(GREATEST(p.last_checked_at, p.last_attempt_at),
                                    '-infinity')), pr.id"""
    if limit is not None:
        sql += " LIMIT %(lim)s"
    rows = conn.execute(sql, {"age": age, "pid": property_id, "lim": limit}).fetchall()
    return [str(r["id"]) for r in rows]


def _load_retained(conn, property_id: str) -> list[dict]:
    return conn.execute(
        """SELECT id, source, source_ref, phone, website, opening_hours, human_fields,
                  source_state, source_state_since, category_code, name, locality,
                  address, completion_meta, ST_Y(geom) AS lat, ST_X(geom) AS lon
           FROM pois WHERE property_id = %s AND status IN ('approved', 'edited')
           ORDER BY id""", (property_id,)).fetchall()


def _osm_refs_of(conn, property_id: str) -> dict[str, dict]:
    """Toutes les fiches OSM du logement (tous statuts), par identifiant : un remplaçant
    déjà présent ne peut pas être rattaché (unicité `property_id, source, source_ref`)."""
    return {r["source_ref"]: r for r in conn.execute(
        "SELECT id, source_ref, status FROM pois WHERE property_id = %s "
        "AND source = 'osm' AND source_ref IS NOT NULL", (property_id,)).fetchall()}


def requalified(poi: dict, tags: dict | None, country_code: str | None) -> bool:
    """Vrai si un élément OSM EXISTANT et non fermé ne correspond plus à la catégorie
    de la fiche (V2-94). PURE. Jamais si le propriétaire a classé le lieu lui-même
    (`category_code` dans `human_fields`), ni pour une catégorie sans étiquette OSM
    positive (rien à comparer), ni sans étiquettes (source qui ne les fournit pas)."""
    if tags is None or poi.get("source") != "osm":
        return False
    if "category_code" in (poi.get("human_fields") or ()):
        return False
    cat = poi.get("category_code")
    if cat not in overpass.CATEGORY_TAGS and cat not in overpass.CATEGORY_TAG_COMBOS:
        return False
    return not overpass.category_matches(cat, tags, country_code)


# ── Bilan ────────────────────────────────────────────────────────────────────

@dataclass
class PropertyReport:
    property_id: str
    job_id: str | None = None
    batch_id: str | None = None
    ok: bool = True
    error: str | None = None
    checked: int = 0
    modified: int = 0                                   # fiches modifiées
    modified_by_field: dict[str, int] = field(default_factory=dict)
    closed: int = 0
    missing: int = 0
    locked_skipped: int = 0                             # champs différents mais verrouillés
    not_recheckable: int = 0                            # web / claude / owner
    not_checked: int = 0                                # Overture hors zone en cache
    # V2-94 — remplaçants et file de validation.
    requalified: int = 0
    relinked: int = 0
    reviews_opened: int = 0
    reviews_judged: int = 0
    would_remove: int = 0
    removed: int = 0
    reviews_obsolete: int = 0
    review_cost_cts: float = 0.0
    changes: list[dict] = field(default_factory=list)   # détail (rapport, dry-run)
    problems: list[dict] = field(default_factory=list)  # V2-94 : détail des fiches à problème
    # V2-93b : échec dû au COMPTE Overpass (quota, 401, 403) → le passage s'arrête.
    fatal: bool = False
    # V2-93b : logement NON TENTÉ (passage arrêté avant lui) — aucune écriture, aucun job.
    skipped: bool = False

    def steps(self) -> dict[str, Any]:
        return {"checked": self.checked, "modified": self.modified,
                "modified_by_field": dict(sorted(self.modified_by_field.items())),
                "closed": self.closed, "missing": self.missing,
                "locked_skipped": self.locked_skipped,
                "not_recheckable": self.not_recheckable,
                "not_checked": self.not_checked,
                "requalified": self.requalified, "relinked": self.relinked,
                "reviews_opened": self.reviews_opened,
                "reviews_judged": self.reviews_judged,
                "would_remove": self.would_remove, "removed": self.removed,
                "reviews_obsolete": self.reviews_obsolete}


def _locked_differences(poi: dict, sv: dict) -> int:
    """Champs où la source dit autre chose MAIS que le propriétaire a verrouillés."""
    human = poi.get("human_fields") or ()
    return sum(1 for f in locks.REFRESH_FIELDS
               if f in human and not locks._is_empty(sv.get(f))
               and sv.get(f) != poi.get(f))


def _problem(rep: PropertyReport, p: dict, e: dict) -> dict:
    d = {"poi_id": str(p["id"]), "name": p.get("name"), "category": p.get("category_code"),
         "source_ref": p.get("source_ref"), "state": e["state_seen"]}
    dec = e.get("rematch")
    if dec is not None:
        d["rematch"] = dec.evidence()
    for k in ("relink", "duplicate_of", "replacement_existing", "rematch_error"):
        if e.get(k):
            d[k] = e[k]
    rep.problems.append(d)
    return d


# ── Un logement ──────────────────────────────────────────────────────────────

def refresh_property(conn, property_id: str, *, osm_fetch: OsmFetch | None = None,
                     overture_fetch: OvertureFetch | None = None,
                     rematch_fetch: "rematch.RematchFetch | None" = None,
                     judge_ask: "reviews.JudgeAsk | None" = None,
                     budget: "reviews.ReviewBudget | None" = None,
                     dry_run: bool = False, with_judge: bool = False,
                     now: "_dt.datetime | None" = None) -> PropertyReport:
    """Revérifie un logement. Exécution réelle : un job `trigger='refresh'` et un lot
    de journal ; aucune transaction ouverte pendant les appels réseau (Overpass, juge) ;
    les écritures du contrôle sont validées ensemble (un échec réseau n'écrit RIEN sur
    les fiches — repris la nuit suivante — et le job passe `failed` avec sa cause).

    Ordre (V2-94) : contrôle par identifiant → requalification → remplaçant (fiches
    OSM disparues ou requalifiées) → écriture (tentative, état, rattachement, champs
    simples) → ouverture / clôture des demandes → juge → application.

    `dry_run` : mêmes lectures (Overpass, remplaçants compris) et même plan, AUCUNE
    écriture ; le juge n'est appelé que si `with_judge`."""
    osm_fetch = osm_fetch or _default_osm_fetch
    overture_fetch = overture_fetch or _default_overture_fetch
    budget = budget if budget is not None else reviews.ReviewBudget.from_settings()
    rep = PropertyReport(property_id)
    if not dry_run:
        rep.job_id = db.job_start(conn, property_id, "refresh")
        rep.batch_id = str(uuid.uuid4())
        conn.commit()                       # le job survit à un échec du logement
        journal.bind(conn, "system", batch_id=rep.batch_id, job_id=rep.job_id)
    try:
        prop = db.load_property(conn, property_id)
        cc = prop.get("country_code")
        pois = _load_retained(conn, property_id)
        osm_existing = _osm_refs_of(conn, property_id)
        checkable = [p for p in pois if p["source"] in CHECKABLE_SOURCES
                     and p["source_ref"]]
        rep.not_recheckable = len(pois) - len(checkable)
        osm_refs = [p["source_ref"] for p in checkable if p["source"] == "osm"]
        ovt_refs = [p["source_ref"] for p in checkable if p["source"] == "overture"]
        # Clore la lecture AVANT le réseau : une transaction « idle in transaction »
        # pendant des minutes d'Overpass bloquerait tout verrou exclusif sur `pois`
        # (migration d'un déploiement nocturne). L'écriture se fait dans une
        # transaction neuve ; ses gardes (statut, verrou) relisent l'état courant.
        conn.rollback()
        answers: dict[tuple[str, str], dict] = {}
        if osm_refs:
            answers.update({("osm", r): v for r, v in osm_fetch(osm_refs).items()})
        ovt = None
        if ovt_refs:
            if prop.get("lat") is not None:
                ovt = overture_fetch(ovt_refs, prop["lat"], prop["lon"])
            if ovt is not None:
                answers.update({("overture", r): v for r, v in ovt.items()})

        # ── Décisions en mémoire (le réseau des remplaçants est ici, hors transaction)
        entries: list[dict] = []
        for p in checkable:
            ans = answers.get((p["source"], p["source_ref"]))
            if ans is None:     # Overture hors cache (ou ref illisible) : non contrôlée
                rep.not_checked += 1
                entries.append({"poi": p, "checked": False})
                continue
            rep.checked += 1
            state = ans.get("state") or "ok"
            if state == "ok" and requalified(p, ans.get("tags"), cc):
                state = "requalified"
            e: dict[str, Any] = {"poi": p, "checked": True, "ans": ans,
                                 "state_seen": state}
            if state == "closed":
                rep.closed += 1
            elif state == "missing":
                rep.missing += 1
            elif state == "requalified":
                rep.requalified += 1
            if state in ("missing", "requalified") and p["source"] == "osm":
                try:
                    dec = rematch.search({**p, "country_code": cc}, rematch_fetch)
                except overpass.OverpassAccountError:
                    raise
                except Exception as exc:  # noqa: BLE001 — pas de remplaçant connu ce soir
                    e["rematch_error"] = overpass._short(overpass.scrub(
                        f"{type(exc).__name__}: {exc}"))
                    dec = None
                e["rematch"] = dec
                if dec is not None and dec.action == "relink":
                    other = osm_existing.get(dec.ref)
                    if other is None:
                        e["relink"] = dec.ref
                        e["ans"] = overpass._source_entry(dec.element)
                        state = "ok"
                        rep.relinked += 1
                    elif other["status"] in RETAINED:
                        e["duplicate_of"] = str(other["id"])
                    else:
                        e["replacement_existing"] = {"poi_id": str(other["id"]),
                                                     "status": other["status"],
                                                     "ref": dec.ref}
            e["state"] = state
            if e["state_seen"] != "ok":
                _problem(rep, p, e)
            # Rien n'est reporté depuis un élément fermé, disparu ou requalifié.
            plan = locks.plan_refresh(p, e["ans"]) if state == "ok" else []
            if state == "ok":
                rep.locked_skipped += _locked_differences(p, e["ans"])
            e["plan"] = plan
            if plan:
                rep.modified += 1
                for ch in plan:
                    rep.modified_by_field[ch.field] = rep.modified_by_field.get(ch.field, 0) + 1
                    rep.changes.append({"poi_id": str(p["id"]),
                                        "source_ref": e.get("relink") or p["source_ref"],
                                        "field": ch.field, "old": ch.old, "new": ch.new})
            entries.append(e)

        now = now or _dt.datetime.now(_dt.timezone.utc)
        if dry_run:
            observations = [_observation(e, now) for e in entries
                            if e["checked"] and "rematch_error" not in e]
        else:
            observations = [o for o in (_write(conn, e) for e in entries) if o is not None]

        # ── File de validation : ouverture / clôture
        rplan = reviews.plan_reviews(conn, property_id, observations, now)
        rep.reviews_obsolete = len(rplan.to_obsolete)
        rep.reviews_opened = len(rplan.to_open)
        if not dry_run:
            rep.reviews_opened, rep.reviews_obsolete = reviews.open_reviews(
                conn, property_id, rplan)
            for rv in reviews.duplicates_to_apply(conn, property_id):
                res = reviews.apply_outcome(conn, rv, None, property_id=property_id,
                                            job_id=rep.job_id, factual=True)
                rep.would_remove += res["would_remove"]
                rep.removed += res["removed"]
            db.job_step(conn, rep.job_id, "refresh", rep.steps())
            conn.commit()
        else:
            for r in rplan.to_open:
                if r["reason"] == "duplicate" and reviews.decide(
                        None, r["evidence"]["guards"], factual=True):
                    rep.would_remove += 0 if settings.review_auto_apply else 1
                    rep.removed += 1 if settings.review_auto_apply else 0
        for r in rplan.to_open:
            for d in rep.problems:
                if d["poi_id"] == r["poi_id"]:
                    d["review"] = {"reason": r["reason"], "guards": r["evidence"]["guards"],
                                   "must_ask_owner": r["must_ask_owner"]}

        # ── Le juge (réseau : aucune transaction ouverte)
        if not dry_run or with_judge:
            todo = (reviews.to_judge(conn, property_id) if not dry_run
                    else _dry_judge_list(conn, property_id, prop, rplan, pois))
            conn.rollback()
            outcomes = []
            for rv in todo:
                if not budget.take():
                    break           # plafond du passage : jugé une nuit suivante
                outcomes.append((rv, reviews.judge_review(rv, judge_ask, now)))
            for rv, oc in outcomes:
                rep.review_cost_cts = round(rep.review_cost_cts + oc.cost_cts, 4)
                d = next((x for x in rep.problems if x["poi_id"] == str(rv["poi_id"])), None)
                if d is None:
                    d = {"poi_id": str(rv["poi_id"]), "name": rv.get("name")}
                    rep.problems.append(d)
                d["judge"] = ({"verdict": oc.verdict.verdict,
                               "confidence": oc.verdict.confidence,
                               "reason": oc.verdict.reason,
                               "evidence_url": oc.verdict.evidence_url,
                               "cost_cts": oc.cost_cts} if oc.verdict
                              else {"error": oc.error, "cost_cts": oc.cost_cts})
                if dry_run:
                    if oc.verdict is not None:
                        rep.reviews_judged += 1
                        g = list(((rv.get("evidence") or {}).get("guards")) or [])
                        if reviews.decide(oc.verdict, g):
                            rep.would_remove += 1
                    continue
                res = reviews.apply_outcome(conn, rv, oc, property_id=property_id,
                                            job_id=rep.job_id)
                rep.reviews_judged += res["judged"]
                rep.would_remove += res["would_remove"]
                rep.removed += res["removed"]
        if not dry_run:
            db.job_step(conn, rep.job_id, "refresh", rep.steps())
            db.job_finish(conn, rep.job_id, "done")
            conn.commit()
    except Exception as exc:  # noqa: BLE001 — un logement n'arrête pas les suivants
        rep.ok = False
        rep.error = overpass._short(overpass.scrub(f"{type(exc).__name__}: {exc}"))
        rep.fatal = isinstance(exc, overpass.OverpassAccountError)
        log.warning("Revérification de %s en échec : %s", property_id, rep.error)
        conn.rollback()
        if not dry_run:
            db.job_step(conn, rep.job_id, "refresh", {"ok": False, "error": rep.error})
            db.job_finish(conn, rep.job_id, "failed", rep.error)
            conn.commit()
    finally:
        if dry_run:
            conn.rollback()          # lectures seules : aucune transaction laissée ouverte
        else:
            journal.unbind(conn)
    return rep


def _observation(e: dict, now: "_dt.datetime") -> "reviews.Observation":
    """Constat d'une fiche (passage à blanc : l'épisode est déduit sans écrire)."""
    p, state = e["poi"], e["state"]
    if e.get("relink"):
        since = now
    else:
        since = (p["source_state_since"] if p["source_state"] == state
                 and p["source_state_since"] is not None else now)
    dec = e.get("rematch")
    return reviews.Observation(
        str(p["id"]), state, since, p["source_ref"],
        rematch=dec.evidence() if dec is not None else None,
        duplicate_of=e.get("duplicate_of"),
        replacement_existing=e.get("replacement_existing"))


def _write(conn, e: dict) -> "reviews.Observation | None":
    """UNE écriture par fiche (transaction en cours, journal lié). Renvoie le constat
    tel qu'écrit (épisode relu en base), ou None (non contrôlée, ou plus retenue)."""
    p = e["poi"]
    if not e["checked"]:
        # V2-94 (correctif) : la tentative est datée même sans contrôle possible.
        conn.execute("UPDATE pois SET last_attempt_at = now() WHERE id = %s "
                     "AND status IN ('approved', 'edited')", (p["id"],))
        return None
    state, plan, new_ref = e["state"], e["plan"], e.get("relink")
    sets = ["last_attempt_at = now()", "last_checked_at = now()",
            "source_state_since = CASE WHEN %(relink)s OR source_state IS DISTINCT FROM "
            "%(state)s THEN now() ELSE source_state_since END",
            "source_state = %(state)s"]
    params: dict[str, Any] = {"id": p["id"], "state": state, "relink": bool(new_ref),
                              "old_ref": p["source_ref"]}
    if new_ref:
        # Rattachement : SEUL l'identifiant change (journalisé, annulable) ; les champs
        # simples suivent la nouvelle source par `plan` ci-dessous, sous les verrous.
        sets.append("source_ref = %(new_ref)s")
        params["new_ref"] = new_ref
    for ch in plan:   # noms issus de REFRESH_FIELDS (code-contrôlés)
        sets.append(f"{ch.field} = %({ch.field})s")
        params[ch.field] = ch.new
    # Garde : la fiche est toujours retenue, toujours sur le même identifiant, et le
    # champ toujours libre (une édition concurrente du propriétaire gagne).
    guard = "".join(f" AND NOT ('{ch.field}' = ANY(human_fields))" for ch in plan)
    row = conn.execute(f"UPDATE pois SET {', '.join(sets)} WHERE id = %(id)s "
                       f"AND status IN ('approved', 'edited') "
                       f"AND source_ref = %(old_ref)s{guard} "
                       f"RETURNING source_state_since", params).fetchone()
    if row is None:
        return None
    if "rematch_error" in e:
        return None          # recherche de remplaçant en échec : pas de demande ce soir
    dec = e.get("rematch")
    return reviews.Observation(
        str(p["id"]), state, row["source_state_since"], new_ref or p["source_ref"],
        rematch=dec.evidence() if dec is not None else None,
        duplicate_of=e.get("duplicate_of"),
        replacement_existing=e.get("replacement_existing"))


def _dry_judge_list(conn, property_id: str, prop: dict, rplan: "reviews.ReviewPlan",
                    pois: list[dict]) -> list[dict]:
    """Passage à blanc avec juge : les demandes en attente sans avis, plus celles que
    le passage OUVRIRAIT (pas encore en base)."""
    out = reviews.to_judge(conn, property_id)
    by_id = {str(p["id"]): p for p in pois}
    for n, r in enumerate(rplan.to_open, 1):
        if r["reason"] == "duplicate":
            continue
        p = by_id[r["poi_id"]]
        out.append({"id": -n, "poi_id": r["poi_id"], "reason": r["reason"],
                    "source_state_since": r["since"], "evidence": r["evidence"],
                    "name": p["name"], "category_code": p["category_code"],
                    "locality": p["locality"], "address": p["address"],
                    "phone": p["phone"], "website": p["website"],
                    "city": prop.get("city"), "country_code": prop.get("country_code")})
    return out


def run(conn, *, property_id: str | None = None, max_properties: int | None = None,
        dry_run: bool = False, osm_fetch: OsmFetch | None = None,
        overture_fetch: OvertureFetch | None = None,
        max_age_days: int | None = None,
        sleep: "Callable[[float], None] | None" = None,
        rematch_fetch: "rematch.RematchFetch | None" = None,
        judge_ask: "reviews.JudgeAsk | None" = None,
        with_judge: bool = False) -> list[PropertyReport]:
    """Revérifie tous les logements dus (ou `property_id`), dans la limite de
    `max_properties`. Chaque logement est indépendant (échec isolé), avec une pause
    `refresh_property_pause_s` entre deux logements (transaction fermée pendant
    l'attente). Exception (V2-93b) : un refus du COMPTE Overpass (quota, 401, 403)
    arrête le passage — les logements restants sont rendus `skipped` (non tentés,
    aucune écriture). Le plafond d'appels au juge (V2-94) vaut pour TOUT le passage."""
    sleep = sleep or _sleep
    budget = reviews.ReviewBudget.from_settings()
    ids = due_properties(conn, max_age_days=max_age_days, property_id=property_id,
                         limit=max_properties)
    conn.commit()
    reports: list[PropertyReport] = []
    stop: PropertyReport | None = None
    for n, pid in enumerate(ids):
        if stop is not None:
            reports.append(PropertyReport(
                pid, ok=False, skipped=True,
                error=f"non tenté : passage arrêté après le refus du compte Overpass "
                      f"sur {stop.property_id}"))
            continue
        if n and settings.refresh_property_pause_s > 0:
            sleep(settings.refresh_property_pause_s)   # politesse entre logements
        rep = refresh_property(conn, pid, osm_fetch=osm_fetch,
                               overture_fetch=overture_fetch, dry_run=dry_run,
                               rematch_fetch=rematch_fetch, judge_ask=judge_ask,
                               budget=budget, with_judge=with_judge)
        reports.append(rep)
        if rep.fatal:
            stop = rep
            log.error("Revérification arrêtée : %s", rep.error)
    return reports
