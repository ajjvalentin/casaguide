"""V2-107 — Un guide incomplet n'est jamais livré comme complet : retenir, relancer, couper.

Décision d'André (6/12) : « autant limiter l'offre plutôt que de fournir un guide
incomplet ». Pour les COLLECTES WEB et la TRADUCTION, cette règle remplace celle de V2-80
(« un guide incomplet, honnête sur ce qui manque, vaut mieux qu'un client payé sans
guide ») ; le PLANCHER VITAL (pas de pharmacie publiée dans un village) n'est pas une
panne et reste régi par V2-80.

Vocabulaire :
  · PANNE = une collecte web en échec au sens de `web_location.job_failures` (étape
    `ok: false` avec erreur) — genre `web` — ou une traduction dont des langues manquent
    après sa reprise — genre `translate`. Réglage `CASAGUIDE_GUEST_HOLD_ON` (défaut
    `web,translate` ; vide = chemin d'avant) ;
  · guide INCOMPLET = au moins une panne d'un genre retenu.

Ce module :
  · `settle` — appelé par `guest_guides.generate_guest_guide` APRÈS le pipeline (qui n'a
    rien publié, `publish_stage=None`) et la traduction : sans panne → publié `complete`
    (aucune trace de plus) ; sinon UNE relance immédiate CIBLÉE (`relaunch`), puis
    `complete` ou RETENU (publié à l'étape `preview` : le client garde tout ce qui est
    retenu, jamais `complete`, jamais source de copie) ; `steps.hold` sur le job ;
  · `relaunch` — la relance ciblée : `pipeline.run` sur LA MÊME fiche (trigger
    `guest_retry`) — les collectes réussies sont reprises de la mémoire de secteur, les
    descriptions de la mémoire par lieu, le juge ne voit que les fiches nouvelles, la
    traduction ne traite que le manquant — et la complétion 4c n'est faite que pour les
    catégories dont la complétion était elle-même en panne (jamais pour les fiches déjà
    retenues : Dublin, 6/12, ~280 ct sur 560) ;
  · `hold_order` / `deliver_order` — commande `held` (relances, courriel d'information
    unique, alerte exploitant, coupe-circuit) ou livrée (courriel habituel) ;
  · `recover_held_orders` / `retry_held_order` — le chien de garde : relances à
    intervalle croissant, puis la main à l'exploitant ;
  · `manual_relaunch` — `ops/web_failures.py --rerun <jeton> --run`.
"""
from __future__ import annotations

import datetime as _dt
import logging
import time
from typing import Callable

from enrich import db, pipeline, web_location
from enrich.settings import settings

from . import emails, guest_countries, repo

log = logging.getLogger("casaguide.guest_hold")

KINDS = ("web", "translate")
RETRY_TRIGGER = "guest_retry"     # job de relance : une GÉNÉRATION (pas dans
                                  # `web_location.NON_GENERATION_TRIGGERS`)


def kinds() -> tuple[str, ...]:
    """Genres de panne qui retiennent un guide (réglage `CASAGUIDE_GUEST_HOLD_ON`).
    Vide = chemin d'avant V2-107. Un genre inconnu est ignoré (et signalé)."""
    out = []
    for k in settings.guest_hold_on:
        if k in KINDS:
            out.append(k)
        else:
            log.warning("CASAGUIDE_GUEST_HOLD_ON : genre de panne inconnu %r ignoré", k)
    return tuple(out)


def pannes(web_failures: list[dict] | None, missing_langs: list[str] | None,
           translation_error: str | None, active: tuple[str, ...]) -> list[dict]:
    """Pannes d'un guide, des seuls genres `active` : `[{kind, step, reason}]` pour le
    web, `{kind: 'translate', langs, reason}` pour la traduction."""
    out: list[dict] = []
    if "web" in active:
        out += [{"kind": "web", "step": f.get("step"), "reason": f.get("reason")}
                for f in (web_failures or [])]
    if "translate" in active and missing_langs:
        out.append({"kind": "translate", "langs": list(missing_langs),
                    "reason": web_location.short_reason(translation_error or "?")})
    return out


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


# ── Relance ciblée ────────────────────────────────────────────────────────────

def _service_complete_only(steps: dict | None, web: list[dict]) -> frozenset:
    """Catégories dont la complétion 4c était EN PANNE (seules à refaire) ; vide = 4c
    sautée (cas de toute relance où `service_complete` n'est pas en panne)."""
    if not any(p.get("step") == "service_complete" for p in web):
        return frozenset()
    errs = ((steps or {}).get("service_complete") or {}).get("errors") or {}
    return frozenset(errs.keys()) if isinstance(errs, dict) else frozenset()


def relaunch(property_id: str, *, web: list[dict], steps: dict | None = None,
             refresh_sector: bool = False) -> dict:
    """Relance CIBLÉE d'un guide voyageur sur sa fiche. `web` = pannes web à refaire
    (vide → la traduction seule est reprise) ; `steps` = journal du job où elles ont
    été constatées (catégories de 4c en panne). Le pipeline NE publie RIEN
    (`publish_stage=None`) : l'appelant décide de l'étape. Rend `{web_failures,
    missing_langs, translation_error, job_id, cost_cts, duration_s}`. Lève si le
    pipeline lève (job `failed`, rien de publié n'est retiré)."""
    from . import guest_guides  # noqa: PLC0415 — module appelant (évite le cycle)
    t0 = time.monotonic()
    out: dict = {"job_id": None, "cost_cts": 0.0, "web_failures": []}
    if web:
        only = _service_complete_only(steps, web)
        summary = pipeline.run(property_id, use_claude=True, trigger=RETRY_TRIGGER,
                               publish_stage=None, service_complete_only=only,
                               refresh_sector=refresh_sector)
        out["job_id"] = summary.get("job_id")
        out["cost_cts"] += float(summary.get("cost_cts") or 0)
        out["web_failures"] = summary.get("web_failures") or []
        out["service_complete_only"] = sorted(only)
    tr: dict = {}
    missing, err = guest_guides._translate_with_retry(property_id, tr)
    out["cost_cts"] = round(out["cost_cts"] + float(tr.get("cost_cts") or 0), 2)
    out["missing_langs"], out["translation_error"] = missing, err
    out["duration_s"] = round(time.monotonic() - t0, 1)
    return out


def _publish(property_id: str, stage: str) -> None:
    with db.connect() as conn:
        db.publish_property(conn, property_id, stage)
        conn.commit()


def _write_hold(job_id: str | None, hold: dict) -> None:
    """`steps.hold` sur le job de génération d'origine. Best-effort."""
    if not job_id:
        return
    try:
        with db.connect() as conn:
            db.job_step(conn, job_id, "hold", hold)
            conn.commit()
    except Exception:  # noqa: BLE001 — une trace ne casse jamais une livraison
        log.warning("steps.hold non écrit (job %s)", job_id, exc_info=True)


def settle(property_id: str, summary: dict, missing_langs: list[str],
           translation_error: str | None, *,
           beat: Callable[[], None] | None = None) -> dict:
    """Conclusion d'une génération voyageur (V2-107). Pipeline et traduction faits, rien
    de publié `complete`. Sans panne : `complete`, et RIEN d'autre (aucune trace : le
    journal est celui d'avant). Avec panne : relance immédiate ciblée (UNE), puis
    `complete` ou retenu (`preview`). Rend `{state, pannes, immediate, missing_langs,
    translation_error, web_failures}`."""
    beat = beat or (lambda: None)
    active = kinds()
    found = pannes(summary.get("web_failures"), missing_langs, translation_error, active)
    if not found:
        _publish(property_id, "complete")
        return {"state": "complete", "pannes": [], "missing_langs": missing_langs,
                "translation_error": translation_error,
                "web_failures": summary.get("web_failures") or []}
    web = [p for p in found if p["kind"] == "web"]
    log.warning("Guide %s incomplet (%d panne(s)) → relance immédiate ciblée",
                property_id, len(found))
    beat()
    with db.connect() as conn:
        steps, _ = db.job_steps_and_costs(conn, summary.get("job_id"))
    try:
        r = relaunch(property_id, web=web, steps=steps)
        remaining = pannes(r["web_failures"], r["missing_langs"],
                           r["translation_error"], active)
        immediate = {"done": True, "result": "complete" if not remaining else "held",
                     "cost_cts": r["cost_cts"], "duration_s": r["duration_s"],
                     "job_id": r["job_id"], "remaining": remaining,
                     **({"service_complete_only": r["service_complete_only"]}
                        if "service_complete_only" in r else {})}
        missing_langs, translation_error = r["missing_langs"], r["translation_error"]
        web_now = r["web_failures"]
    except Exception as exc:  # noqa: BLE001 — la relance ne fait jamais perdre le guide
        log.warning("Relance immédiate du guide %s en échec : %s", property_id, exc,
                    exc_info=True)
        remaining = found
        immediate = {"done": True, "result": "error",
                     "error": f"{type(exc).__name__}: {exc}"[:300], "remaining": found}
        web_now = summary.get("web_failures") or []
    beat()
    state = "complete" if not remaining else "held"
    _publish(property_id, "complete" if state == "complete" else "preview")
    hold = {"pannes": found, "immediate": immediate, "state": state,
            "attempts": [], "at": _now_iso()}
    _write_hold(summary.get("job_id"), hold)
    return {**hold, "missing_langs": missing_langs,
            "translation_error": translation_error, "web_failures": web_now}


# ── Commande : retenir, livrer ───────────────────────────────────────────────

def _send_safe(mailer, to: str, email) -> bool:
    try:
        mailer.send(to, email)
        return True
    except Exception:  # noqa: BLE001 — un e-mail ne casse jamais une livraison
        log.warning("Envoi e-mail (retenue V2-107) vers %s échoué (ignoré).", to,
                    exc_info=True)
        return False


def _ops_send(mailer, email) -> bool:
    from .config import settings as api_settings  # noqa: PLC0415
    if not api_settings.ops_alert_email:
        log.warning("CASAGUIDE_OPS_EMAIL absent : alerte « %s » non envoyée",
                    email.subject)
        return False
    return _send_safe(mailer, api_settings.ops_alert_email, email)


def _guide_url(base_url: str, token: str | None) -> str | None:
    return f"{base_url.rstrip('/')}/g/{token}" if token else None


def _prop_info(property_id: str) -> dict:
    with db.connect() as conn:
        row = conn.execute("SELECT guide_token, city, place_label, country_code "
                           "FROM properties WHERE id = %s", (property_id,)).fetchone()
    return dict(row) if row else {}


def _reason_text(found: list[dict]) -> str:
    return " ; ".join(emails._pannes_lines(found))


def next_delay_s(attempts_done: int) -> int:
    """Délai avant la relance n° `attempts_done + 1` : délai initial × facteur^n."""
    return int(round(settings.guest_hold_retry_delay_s
                     * settings.guest_hold_retry_factor ** max(0, attempts_done)))


def hold_order(order: dict, property_id: str, hold: dict, *, mailer, base_url: str,
               quality_notes: str | None = None) -> None:
    """La commande passe `held` (guide incomplet après la relance immédiate) : relance
    automatique programmée, UN courriel d'information au client (première mise en
    retenue, réglable), UNE alerte à l'exploitant, coupe-circuit du pays."""
    order_id = str(order["id"])
    remaining = (hold.get("immediate") or {}).get("remaining") or hold.get("pannes") or []
    delay = next_delay_s(0) if settings.guest_hold_retry_max > 0 else None
    with db.connect() as conn:
        first = repo.hold_guest_order(conn, order_id, property_id=property_id,
                                      reason=_reason_text(remaining),
                                      next_in_s=delay if delay is not None else 0,
                                      quality_notes=quality_notes)
        if delay is None:
            repo.reschedule_held_guest_order(conn, order_id,
                                             reason=_reason_text(remaining),
                                             next_in_s=None)
        conn.commit()
    info = _prop_info(property_id)
    log.warning("Commande %s RETENUE (guide %s incomplet) : %s", order_id,
                (info.get("guide_token") or "?")[:8], _reason_text(remaining))
    if first and settings.guest_hold_email:
        with db.connect() as conn:
            claimed = repo.claim_hold_email(conn, order_id)
            conn.commit()
        if claimed:
            _send_safe(mailer, order["email"], emails.guide_hold_email(
                lang=order.get("lang") or "fr",
                preview_url=_guide_url(base_url, info.get("guide_token"))))
    _ops_send(mailer, emails.guide_held_alert_email(
        place=info.get("place_label") or info.get("city") or order.get("city") or "?",
        country=info.get("country_code") or order.get("country_code") or "?",
        token=info.get("guide_token") or "", pannes=remaining,
        next_in_min=(round(delay / 60) if delay is not None else None),
        immediate=hold.get("immediate")))
    breaker_on_hold(order.get("country_code") or info.get("country_code"),
                    info.get("guide_token") or "", mailer=mailer)


def deliver_order(order: dict, property_id: str, *, mailer, base_url: str,
                  quality_notes: str | None = None) -> None:
    """Livraison d'une commande dont le guide est (devenu) complet : commande terminée,
    courriel habituel « votre guide est prêt ». Le guide est déjà publié `complete`."""
    with db.connect() as conn:
        prop = repo.get_published_property_by_id(conn, property_id)
        token = (prop or {}).get("guide_token")
        repo.complete_guest_order(conn, str(order["id"]), property_id=property_id,
                                  guide_token=token, quality_notes=quality_notes)
        conn.commit()
    _send_safe(mailer, order["email"], emails.guide_purchase_email(
        url=_guide_url(base_url, token) or "", lang=order.get("lang") or "fr"))


# ── Coupe-circuit par pays ────────────────────────────────────────────────────

def breaker_on_hold(country_code: str | None, token: str, *, mailer) -> bool:
    """Un guide du pays est retenu après la relance immédiate : +1 à la série du pays
    (s'il est OUVERT). À `CASAGUIDE_GUEST_BREAKER_N` (0 = éteint), le pays passe
    `validating` (origine `coupe-circuit`, journalisé), la série repart de zéro, UN
    e-mail à l'exploitant. Rend True si le coupe-circuit a déclenché. Best-effort."""
    n = settings.guest_breaker_n
    cc = guest_countries.normalize(country_code)
    if n <= 0 or not guest_countries.valid_code(cc):
        return False
    try:
        with db.connect() as conn:
            row = conn.execute(
                """UPDATE guest_countries SET held_streak = held_streak + 1
                    WHERE country_code = %s AND status = 'open'
                RETURNING held_streak""", (cc,)).fetchone()
            if row is None or row["held_streak"] < n:
                conn.commit()
                return False
            streak = row["held_streak"]
            tokens = [r["guide_token"] for r in conn.execute(
                """SELECT p.guide_token FROM guest_guide_orders o
                     JOIN properties p ON p.id = o.property_id
                    WHERE o.country_code = %s AND o.held_at IS NOT NULL
                    ORDER BY o.held_at DESC LIMIT %s""", (cc, streak)).fetchall()]
            guest_countries.set_status(
                conn, cc, "validating", origin="coupe-circuit",
                reason=f"coupe-circuit : {streak} guide(s) consécutif(s) retenu(s) "
                       f"après la relance immédiate ("
                       + ", ".join(t[:8] for t in tokens if t) + ")")
            conn.execute("UPDATE guest_countries SET held_streak = 0 "
                         "WHERE country_code = %s", (cc,))
            conn.commit()
    except Exception:  # noqa: BLE001 — le coupe-circuit ne casse jamais une livraison
        log.warning("Coupe-circuit (%s) non appliqué.", cc, exc_info=True)
        return False
    log.warning("Coupe-circuit : %s passe en validation (%d guides retenus).", cc, streak)
    _ops_send(mailer, emails.country_breaker_email(country=cc, n=streak,
                                                   tokens=[t for t in tokens if t]))
    return True


def breaker_on_complete(country_code: str | None) -> None:
    """Un guide complet (livré sans retenue) remet la série du pays à zéro."""
    if settings.guest_breaker_n <= 0:
        return
    cc = guest_countries.normalize(country_code)
    try:
        with db.connect() as conn:
            conn.execute("UPDATE guest_countries SET held_streak = 0 "
                         "WHERE country_code = %s AND held_streak <> 0", (cc,))
            conn.commit()
    except Exception:  # noqa: BLE001
        log.warning("Série du coupe-circuit (%s) non remise à zéro.", cc, exc_info=True)


# ── Relances différées (chien de garde) et manuelles ─────────────────────────

def _current_pannes(property_id: str, active: tuple[str, ...]) -> tuple[list[dict], dict]:
    """Pannes ACTUELLES d'un guide : collectes en échec de sa dernière génération (job
    hors `NON_GENERATION_TRIGGERS`, relances comprises) + langues manquantes. Rend
    `(pannes, steps du job)`."""
    from . import guest_guides  # noqa: PLC0415
    with db.connect() as conn:
        row = conn.execute(
            """SELECT steps FROM enrichment_jobs
                WHERE property_id = %s AND trigger <> ALL(%s)
                ORDER BY created_at DESC LIMIT 1""",
            (property_id, list(web_location.NON_GENERATION_TRIGGERS))).fetchone()
        published = set(repo.published_langs(conn, property_id))
    steps = (row or {}).get("steps") or {}
    missing = [l for l in guest_guides._target_langs(property_id) if l not in published]
    return pannes(web_location.job_failures(steps), missing, None, active), steps


def _origin_job(property_id: str) -> str | None:
    """Job de la génération d'origine (`guest`), porteur de `steps.hold`."""
    with db.connect() as conn:
        row = conn.execute(
            """SELECT id::text AS id FROM enrichment_jobs
                WHERE property_id = %s AND trigger = 'guest'
                ORDER BY created_at DESC LIMIT 1""", (property_id,)).fetchone()
    return row["id"] if row else None


def _append_attempt(property_id: str, attempt: dict, state: str) -> None:
    job_id = _origin_job(property_id)
    if not job_id:
        return
    try:
        with db.connect() as conn:
            steps, _ = db.job_steps_and_costs(conn, job_id)
            hold = dict(steps.get("hold") or {})
            hold["attempts"] = list(hold.get("attempts") or []) + [attempt]
            hold["state"] = state
            db.job_step(conn, job_id, "hold", hold)
            conn.commit()
    except Exception:  # noqa: BLE001
        log.warning("steps.hold non mis à jour (guide %s)", property_id, exc_info=True)


def relaunch_held(property_id: str, *, origin: str,
                  refresh_sector: bool = False) -> dict:
    """Une relance d'un guide retenu (chien de garde ou exploitant), par le chemin de
    la relance immédiate. Publie `complete` si le guide l'est devenu (sinon il reste à
    l'étape `preview`). Trace l'essai dans `steps.hold.attempts`. Rend `{state, pannes,
    remaining, cost_cts, duration_s, job_id}`."""
    active = kinds()
    found, steps = _current_pannes(property_id, active)
    r: dict = {"cost_cts": 0.0, "duration_s": 0.0, "job_id": None}
    if found:
        try:
            r = relaunch(property_id, web=[p for p in found if p["kind"] == "web"],
                         steps=steps, refresh_sector=refresh_sector)
            remaining = pannes(r["web_failures"], r["missing_langs"],
                               r["translation_error"], active)
        except Exception as exc:  # noqa: BLE001 — la commande reste retenue
            log.warning("Relance du guide retenu %s en échec : %s", property_id, exc,
                        exc_info=True)
            remaining = found
            r["error"] = f"{type(exc).__name__}: {exc}"[:300]
    else:
        remaining = []          # rien à refaire (réglage vidé, panne résorbée à la main)
    state = "complete" if not remaining else "held"
    if state == "complete":
        _publish(property_id, "complete")
    attempt = {"at": _now_iso(), "origin": origin, "result": state,
               "cost_cts": r.get("cost_cts", 0.0), "duration_s": r.get("duration_s", 0.0),
               "job_id": r.get("job_id"), "remaining": remaining,
               **({"error": r["error"]} if r.get("error") else {})}
    _append_attempt(property_id, attempt, state)
    return {"state": state, "pannes": found, **attempt}


def retry_held_order(order: dict, *, mailer, base_url: str) -> str:
    """Relance différée d'une commande retenue (prise par `claim_held_guest_orders`,
    essai déjà compté). Complet → livré ; sinon prochaine relance, ou — dernier essai
    fait — plus de relance automatique et UNE alerte à l'exploitant. Rend l'état."""
    order_id, pid = str(order["id"]), order.get("property_id")
    if pid is None:
        with db.connect() as conn:
            repo.reschedule_held_guest_order(conn, order_id, reason="commande sans fiche",
                                             next_in_s=None)
            conn.commit()
        return "held"
    pid = str(pid)
    res = relaunch_held(pid, origin="chien de garde")
    if res["state"] == "complete":
        deliver_order(order, pid, mailer=mailer, base_url=base_url,
                      quality_notes=order.get("quality_notes"))
        log.info("Commande retenue %s livrée à la relance n° %s.", order_id,
                 order.get("hold_attempts"))
        return "done"
    done_n = int(order.get("hold_attempts") or 0)
    last = done_n >= settings.guest_hold_retry_max
    with db.connect() as conn:
        repo.reschedule_held_guest_order(
            conn, order_id, reason=_reason_text(res["remaining"]),
            next_in_s=None if last else next_delay_s(done_n))
        conn.commit()
    if last:
        info = _prop_info(pid)
        _ops_send(mailer, emails.guide_hold_exhausted_email(
            place=info.get("place_label") or info.get("city") or "?",
            country=info.get("country_code") or "?", token=info.get("guide_token") or "",
            pannes=res["remaining"], attempts=done_n))
    return "held"


def recover_held_orders(conn, *, mailer, base_url: str,
                        spawn: Callable[[Callable[[], None]], None]) -> int:
    """Chien de garde (V2-107) : relance chaque commande retenue dont la relance est
    due. `spawn(fn)` exécute la relance (synchrone dans `ops/recover_orders.py`)."""
    orders = repo.claim_held_guest_orders(conn, lease_s=settings.guest_hold_lease_s,
                                          max_attempts=settings.guest_hold_retry_max)
    conn.commit()
    for order in orders:
        log.warning("Commande retenue %s → relance n° %d.", order["id"],
                    order["hold_attempts"])
        spawn(lambda o=dict(order): retry_held_order(o, mailer=mailer,
                                                      base_url=base_url))
    return len(orders)


def manual_relaunch(property_id: str, *, refresh_sector: bool = False, mailer=None,
                    base_url: str | None = None) -> dict:
    """`ops/web_failures.py --rerun <jeton> --run` (V2-107) : relance CIBLÉE (jamais la
    complétion 4c des fiches retenues). Si une commande est retenue sur ce guide et que
    la relance le rend complet : livraison (publication, commande terminée, courriel au
    client). Le calendrier des relances automatiques n'est pas modifié. Rend le résumé
    attendu par le script (`job_id`, `cost_cts`, `web_failures`, `missing_langs`,
    `state`, `delivered`)."""
    from .config import settings as api_settings  # noqa: PLC0415
    with db.connect() as conn:
        order = repo.held_order_for_property(conn, property_id)
    if order is None:
        # Guide sans commande retenue (déjà livré, essai) : relance ciblée seule ; un
        # guide encore à l'étape `preview` passe `complete` s'il l'est devenu.
        active = kinds() or KINDS
        found, steps = _current_pannes(property_id, active)
        r = relaunch(property_id, web=[p for p in found if p["kind"] == "web"],
                     steps=steps, refresh_sector=refresh_sector)
        remaining = pannes(r["web_failures"], r["missing_langs"], r["translation_error"],
                           active)
        with db.connect() as conn:
            row = conn.execute("SELECT guest_stage FROM properties WHERE id = %s",
                               (property_id,)).fetchone()
        if not remaining and row and row["guest_stage"] == "preview":
            _publish(property_id, "complete")
        if found:
            _append_attempt(property_id, {"at": _now_iso(), "origin": "exploitant",
                                          "result": "complete" if not remaining
                                          else "held", "cost_cts": r["cost_cts"],
                                          "duration_s": r["duration_s"],
                                          "job_id": r["job_id"], "remaining": remaining},
                            "complete" if not remaining else "held")
        return {**r, "state": "complete" if not remaining else "held",
                "delivered": False}
    res = relaunch_held(property_id, origin="exploitant", refresh_sector=refresh_sector)
    delivered = False
    if res["state"] == "complete":
        if mailer is None:
            from .deps import build_mailer  # noqa: PLC0415
            mailer = build_mailer()
        deliver_order(order, property_id, mailer=mailer,
                      base_url=base_url or api_settings.public_base_url
                      or "https://holaguia.com",
                      quality_notes=order.get("quality_notes"))
        delivered = True
    else:
        with db.connect() as conn:
            conn.execute("UPDATE guest_guide_orders SET hold_reason = %s, "
                         "updated_at = now() WHERE id = %s AND status = 'held'",
                         (_reason_text(res["remaining"])[:500], order["id"]))
            conn.commit()
    web_left = [{"step": p["step"], "reason": p["reason"]}
                for p in res["remaining"] if p["kind"] == "web"]
    langs = [l for p in res["remaining"] if p["kind"] == "translate"
             for l in p.get("langs") or []]
    return {"job_id": res.get("job_id"), "cost_cts": res.get("cost_cts", 0.0),
            "web_failures": web_left, "missing_langs": langs, "state": res["state"],
            "delivered": delivered}
