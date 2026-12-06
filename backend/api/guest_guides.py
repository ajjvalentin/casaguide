"""Orchestrateur de l'offre « Guide Voyageur » (V2-54, Mission A).

Socle backend d'un guide touristique auto-généré à l'adresse d'un lieu de vacances :
cache de proximité → géocodage (garde mismatch V2-46) → création de la fiche guest →
enrichissement complet (le pipeline juge et publie en fin de course) → traduction
7 langues (best-effort). Fonction PURE d'orchestration réutilisée par le script de
recette `ops/make_guest_guide.py` (Mission A) ET, plus tard, par le webhook Stripe
(Mission B) — l'entrée de génération est ici, une seule fois.

Ne fait AUCUN appel réseau lui-même : géocodage/enrichissement/traduction délèguent aux
modules `enrich.*`. Le paiement, la collecte d'e-mail et le tunnel sont hors périmètre.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from enrich import db, geocode, pipeline, translate
from enrich.settings import settings

from . import emails, guest_hold, repo
from .config import settings as api_settings

log = logging.getLogger("casaguide.guest_guides")

# Plancher vital (V2-68 p4 → V2-80) : catégories dont l'absence doit être DITE au voyageur.
# V2-80 : le plancher ne BLOQUE plus — à Seminyak (Bali), coordonnées parfaites, OSM ignore
# les apotek et les klinik : la garde calibrée sur l'Europe refusait un guide juste et
# envoyait au client un e-mail « adresse à préciser » qui le mettait sur une fausse piste.
# Un guide incomplet, HONNÊTE sur ce qui manque, vaut mieux qu'un client payé sans guide.
# V2-107 : cette règle ne vaut PLUS que pour le plancher vital (une ABSENCE, pas une
# panne). Une collecte web en échec ou une traduction manquante RETIENT le guide
# (`api/guest_hold.py`) : jamais livré comme complet.
_VITAL_CATEGORIES = ("hospital", "pharmacy", "police")
_VITAL_LABELS_FR = {"hospital": "hôpital/clinique", "pharmacy": "pharmacie",
                    "police": "police"}


def _vital_missing(property_id: str) -> list[str]:
    """Catégories vitales SANS aucun lieu PUBLIÉ (retenu par le juge) dans ce guide —
    mesuré sur la base après toutes les passes (OSM, Overture, web), jamais sur les
    compteurs de moisson."""
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT DISTINCT category_code FROM pois
               WHERE property_id = %s AND status IN ('approved','edited')
                 AND category_code = ANY(%s)""",
            (property_id, list(_VITAL_CATEGORIES))).fetchall()
    present = {r["category_code"] for r in rows}
    return [c for c in _VITAL_CATEGORIES if c not in present]


# Motif d'échec d'une commande (V2-80) — porté en tête de `guest_guide_orders.error`
# (« [address] … » / « [technical] … », aucune migration). Chaque motif a SON message :
# l'e-mail ne parle de l'adresse QUE quand l'adresse est en cause.
FAIL_ADDRESS, FAIL_TECHNICAL = "address", "technical"
_ADDRESS_CODES = {"geocode_mismatch", "imprecise_location"}


def failure_kind_of(exc: BaseException) -> str:
    """Motif d'un échec de génération : `address` seulement si l'ADRESSE est la cause
    (commune incohérente, ancrage trop imprécis) ; tout le reste est `technical`."""
    if isinstance(exc, GuestGuideError) and exc.code in _ADDRESS_CODES:
        return FAIL_ADDRESS
    return FAIL_TECHNICAL


def failure_kind_from_error(error: str | None) -> str | None:
    """Relit le motif stocké en tête de `error` (None si pas d'échec ; une erreur
    antérieure à V2-80, sans préfixe, est lue `technical` — on ne l'impute jamais à
    l'adresse sans le savoir)."""
    if not error:
        return None
    if error.startswith(f"[{FAIL_ADDRESS}]"):
        return FAIL_ADDRESS
    return FAIL_TECHNICAL


class GuestGuideError(Exception):
    """Génération refusée (motif métier, message FR prêt à afficher)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class GuestGuideMismatch(GuestGuideError):
    """Le point géocodé ne correspond pas à la commune/CP saisis (V2-46) : le
    vacancier doit ajuster le point sur la carte du tunnel avant de générer."""

    def __init__(self, message: str, mismatch=None):
        super().__init__("geocode_mismatch", message)
        self.mismatch = mismatch


def _check_abuse(conn, email: str | None, ip: str | None) -> None:
    """Applique les limites anti-abus par e-mail et par IP (0 = illimité)."""
    lim_e = settings.guest_max_per_email_per_day
    if email and lim_e and repo.count_guest_generations(conn, email=email) >= lim_e:
        raise GuestGuideError(
            "rate_limited_email",
            "Trop de guides générés avec cet e-mail aujourd'hui. Réessayez demain.")
    lim_ip = settings.guest_max_per_ip_per_day
    if ip and lim_ip and repo.count_guest_generations(conn, ip=ip) >= lim_ip:
        raise GuestGuideError(
            "rate_limited_ip",
            "Trop de guides générés depuis cette connexion aujourd'hui. "
            "Réessayez demain.")


def generate_guest_guide(*, city: str, country_code: str,
                         lat: float | None = None, lon: float | None = None,
                         address: str | None = None, postal_code: str | None = None,
                         region: str | None = None, name: str | None = None,
                         anchor_kind: str | None = None,
                         email: str | None = None, ip: str | None = None,
                         use_claude: bool = True, do_translate: bool = True,
                         enforce_limits: bool = True, allow_imprecise: bool = False,
                         refresh_sector: bool = False,
                         heartbeat: "Callable[[], None] | None" = None,
                         on_property: "Callable[[str], None] | None" = None,
                         guest_lang: str | None = None,
                         ops_mailer=None) -> dict:
    """Génère (ou ressert depuis le cache) un guide voyageur. Renvoie
    `{"property": <row publiée>, "cached": bool, "summary": <résumé pipeline|None>}`.

    Étapes : (0) anti-abus ; (1) position — `lat`/`lon` fournis (point ajusté dans le
    tunnel) OU géocodage de l'adresse, **refus propre sur mismatch** (V2-46) ;
    (2) **cache** — un guide guest GÉNÉRÉ (jamais une copie), publié à <
    `guest_cache_radius_m` et < `guest_cache_max_age_days`, est RECOPIÉ dans une fiche
    propre à l'acheteur (V2-96e, `repo.clone_guest_guide`, aucun appel IA) ; (3) création de la fiche guest + commit ;
    (4) `pipeline.run_with_retries` (juge auto + publication en interne) ; (5)
    `translate.run` best-effort → 7 langues. Lève `GuestGuideError`/`GuestGuideMismatch`
    sur refus métier.

    `heartbeat` (V2-64) : appelé à chaque étape lourde pour horodater la commande en
    cours (distinguer « lente » de « morte » ; no-op par défaut hors fulfillment).

    `allow_imprecise` (V2-68c) : dérogation de RECETTE — laisse passer un ancrage
    imprécis (« city ») quand l'administrateur sait ce qu'il fait (`ops/
    make_guest_guide.py --force`). Jamais utilisé par le tunnel ni le webhook.

    `on_property` (V2-102a) : appelé avec l'id de la fiche dès sa création (avant la
    génération) — la commande s'y rattache pour exposer l'aperçu avant la fin.

    `guest_lang` (V2-102a2) : langue du client (`guest_guide_orders.lang`) — l'aperçu
    est traduit vers elle seule, les autres langues à la fin. None (ligne de commande) :
    comportement V2-102a.

    `anchor_kind` (V2-96b) : comment le tunnel a obtenu le point (`address` | `placed`
    | `neighborhood`), recopié sur la fiche — l'onglet « Arriver » en déduit s'il guide
    vers le logement ou vers le secteur. Un point fourni n'est JAMAIS re-géocodé : il
    est enregistré tel quel (`accuracy='manual'`)."""
    beat = heartbeat or (lambda: None)
    with db.connect() as conn:
        # Un ACHAT payé génère toujours (le paiement EST le gate) → `enforce_limits`
        # False côté fulfillment ; les limites e-mail/IP protègent l'entrée gratuite.
        if enforce_limits:
            _check_abuse(conn, email, ip)

        # (1) Position.
        if lat is None or lon is None:
            geo = geocode.geocode(street=address, city=city, postalcode=postal_code,
                                  country_code=country_code)
            if geo["accuracy"] == "mismatch":
                mm = geo.get("mismatch")
                msg = (mm.message_fr() if mm is not None
                       else "commune/code postal incohérents avec la saisie")
                raise GuestGuideMismatch(msg, mismatch=mm)
            # V2-68 p1 : un ancrage trop imprécis (centroïde administratif « Tokyo »
            # sans rue) produit un guide vague — on REFUSE plutôt que de générer creux.
            # Garde côté tunnel ET backstop du webhook. Un point ajusté (lat/lon fournis)
            # est `manual` → toujours accepté.
            # V2-68c p4 : `allow_imprecise` est la SEULE dérogation — réservée au script
            # ops (`--force`, recette administrateur, cf. les adresses rurales que
            # Nominatim ne connaît pas). Le tunnel et le webhook ne la passent jamais.
            if not geocode.is_precise_enough(geo["accuracy"]):
                if not allow_imprecise:
                    raise GuestGuideError(
                        "imprecise_location",
                        "Adresse trop imprécise : indiquez votre rue ou ajustez le point "
                        "sur votre lieu de séjour.")
                log.warning("Ancrage imprécis ('%s') FORCÉ pour %s (%s) — le guide "
                            "couvrira un secteur large.", geo["accuracy"], city,
                            country_code)
            lat, lon, accuracy = geo["lat"], geo["lon"], geo["accuracy"]
            anchor_kind = None          # la précision du géocodage fait foi
        else:
            accuracy = "manual"         # point du client, jamais re-géocodé

        # (2) Cache de proximité — V2-96e : UNE FICHE PAR ACHETEUR. Un guide généré
        # voisin et récent n'est plus resservi tel quel (le second acheteur voyait
        # l'adresse et le point du premier dans l'onglet « Arriver ») : il sert de
        # SOURCE à la fiche propre de l'acheteur (son point, son adresse, son ancrage,
        # son lien), contenu recopié en SQL, sans IA ni recherche web.
        source = repo.find_recent_guest_guide_near(
            conn, lat, lon, settings.guest_cache_radius_m,
            settings.guest_cache_max_age_days, country_code=country_code)
        if source is not None:
            prop, trace = repo.clone_guest_guide(
                conn, source, name=name or f"Guide — {city}", city=city,
                country_code=country_code, lat=lat, lon=lon, address_line1=address,
                postal_code=postal_code, region=region, geocode_accuracy=accuracy,
                anchor_kind=anchor_kind)
            repo.record_guest_generation(conn, email, ip, str(prop["id"]))
            notes = repo.guest_order_quality_notes(conn, str(source["id"]))
            conn.commit()
            log.info("Guide voyageur %s : copie de %s (%d lieux, %.0f ms, 0 appel IA)",
                     prop["id"], source["id"], trace["pois"], trace["duration_ms"])
            return {"property": prop, "cached": True, "cloned_from": str(source["id"]),
                    "clone": trace, "summary": None,
                    "quality": {"notes": notes} if notes else None}

        # (3) Création de la fiche guest (position déjà connue).
        prop = repo.create_guest_property(
            conn, name=name or f"Guide — {city}", city=city,
            country_code=country_code, lat=lat, lon=lon, address_line1=address,
            postal_code=postal_code, region=region, geocode_accuracy=accuracy,
            anchor_kind=anchor_kind)
        property_id = str(prop["id"])
        repo.record_guest_generation(conn, email, ip, property_id)
        conn.commit()

    if on_property is not None:
        on_property(property_id)
    beat()  # fiche créée : la commande entre dans la phase longue (V2-64)
    # V2-107 : avec la retenue (`CASAGUIDE_GUEST_HOLD_ON` non vide), le pipeline juge
    # mais NE publie PAS `complete` : la décision vient après la traduction (`settle`).
    hold_kinds = guest_hold.kinds()
    # (4) Enrichissement complet — le pipeline JUGE, PUBLIE et RE-TENTE en interne
    # les paliers Overpass échoués (M-18 `run_with_retries`, plancher de qualité V2-57).
    summary = pipeline.run_with_retries(
        property_id, use_claude=use_claude, trigger="guest",
        translate_preview=do_translate, preview_lang=guest_lang,
        publish_stage=None if hold_kinds else "complete")
    # V2-104 : collectes web perdues → l'exploitant le sait (un e-mail par guide).
    # V2-107 : quand les pannes web retiennent le guide, l'alerte est celle de la
    # retenue (après la relance immédiate, `guest_hold.hold_order`).
    if "web" not in hold_kinds:
        alert_web_failures(property_id, summary, mailer=ops_mailer)
    beat()  # moisson terminée, avant la traduction (V2-64)

    # (5) Traduction 7 langues avec UNE REPRISE avant publication (V2-57) : la
    # traduction est all-or-nothing et échouait parfois sans trace (guide FR seul).
    # Best-effort : un échec PERSISTANT n'empêche pas la livraison FR — mais il est
    # NOMMÉ dans les notes de qualité (plus d'échec muet).
    missing_langs: list[str] = []
    translation_error: str | None = None
    if do_translate:
        _t0 = time.monotonic()
        tr_out: dict = {}
        missing_langs, translation_error = _translate_with_retry(property_id, tr_out)
        _record_translate_duration(summary.get("job_id"), time.monotonic() - _t0,
                                   tr_out)
        # V2-97b : la traduction figure au RÉSUMÉ (durée, appels, plafond).
        summary["translate"] = {"duration_s": round(time.monotonic() - _t0, 2),
                                **{k: tr_out[k] for k in ("calls", "chunks", "parallel")
                                   if k in tr_out}}
        if tr_out.get("job_id"):
            summary["translate"]["job_id"] = str(tr_out["job_id"])

    # V2-107 : guide complet → `complete` ; sinon UNE relance immédiate ciblée, puis
    # `complete` ou RETENU (publié à l'étape `preview`, jamais livré comme complet).
    hold = None
    if hold_kinds:
        hold = guest_hold.settle(property_id, summary, missing_langs, translation_error,
                                 beat=beat)
        missing_langs = hold["missing_langs"]
        translation_error = hold["translation_error"]
        if hold["pannes"]:
            summary["web_failures"] = hold["web_failures"]

    # V2-80 : ce qui manque côté santé/sécurité, mesuré sur les lieux PUBLIÉS.
    summary["vital_missing"] = _vital_missing(property_id)
    quality = _build_quality(summary, missing_langs, translation_error)
    with db.connect() as conn:
        published = repo.get_published_property_by_id(conn, property_id)
    out = {"property": published, "cached": False, "summary": summary,
           "quality": quality}
    if hold is not None and hold["pannes"]:
        out["hold"] = hold
    out["held"] = bool(hold and hold["state"] == "held")
    return out


def alert_web_failures(property_id: str, summary: dict | None, *, mailer=None) -> bool:
    """V2-104 : si le job du guide porte au moins une collecte web en échec
    (`summary["web_failures"]`, posé par le pipeline), UN e-mail à l'exploitant
    (`CASAGUIDE_OPS_EMAIL`, même canal que le watchdog et la sauvegarde hors site).
    Best-effort : jamais d'exception, rien ne change pour le client. Rend True si un
    e-mail est parti. `mailer` None → mailer de l'application (`deps.build_mailer`)."""
    failures = (summary or {}).get("web_failures") or []
    if not failures:
        return False
    try:
        if not api_settings.ops_alert_email:
            log.warning("Guide %s : %d collecte(s) web en échec — CASAGUIDE_OPS_EMAIL "
                        "absent, alerte non envoyée", property_id, len(failures))
            return False
        with db.connect() as conn:
            row = conn.execute(
                """SELECT p.guide_token, p.city, p.place_label, p.country_code, j.status
                     FROM properties p
                     LEFT JOIN enrichment_jobs j ON j.id = %s
                    WHERE p.id = %s""",
                (summary.get("job_id"), property_id)).fetchone()
        if row is None:
            return False
        if mailer is None:
            from .deps import build_mailer  # noqa: PLC0415 — paresseux (évite le cycle)
            mailer = build_mailer()
        mailer.send(api_settings.ops_alert_email, emails.web_failures_alert_email(
            place=row["place_label"] or row["city"] or "?",
            country=row["country_code"] or "?", token=row["guide_token"] or "",
            job_status=row["status"] or "?", failures=failures,
            location=summary.get("web_location")))
        log.warning("Guide %s : %d collecte(s) web en échec — alerte envoyée",
                    property_id, len(failures))
        return True
    except Exception:  # noqa: BLE001 — l'alerte ne bloque jamais la livraison
        log.warning("Alerte des collectes web en échec non envoyée (guide %s).",
                    property_id, exc_info=True)
        return False


def _record_translate_duration(job_id: str | None, seconds: float,
                               tr_summary: dict | None = None) -> None:
    """V2-97 (section 9) : la traduction tourne APRÈS le job de génération — sa durée
    réelle rejoint pourtant `steps` du job (étape `translate`) et son total. V2-97b : avec
    le nombre d'appels et le plafond de parallélisme (aussi écrits dans le job de
    traduction lui-même). Best-effort."""
    if not job_id:
        return
    try:
        with db.connect() as conn:
            extra = {k: (tr_summary or {})[k] for k in ("calls", "chunks", "parallel")
                     if k in (tr_summary or {})}
            if (tr_summary or {}).get("job_id"):
                extra["job_id"] = str(tr_summary["job_id"])
            if extra:
                db.job_step(conn, job_id, "translate", extra)
            db.job_record_timing(conn, job_id, {
                "steps": {"translate": seconds}, "total_s": seconds,
                "attributed_s": seconds, "unattributed_s": 0})
            conn.commit()
    except Exception as exc:  # noqa: BLE001 — une mesure ne casse jamais une livraison
        log.warning("Durée de traduction non enregistrée (%s) : %s", job_id, exc)


def _target_langs(property_id: str) -> list[str]:
    """Langues cibles du guide (registre publié moins la langue source)."""
    with db.connect() as conn:
        source = db.load_property(conn, property_id).get("default_lang") or "fr"
        registry = db.published_language_codes(conn)
    return [l for l in registry if l and l != source]


def _translate_with_retry(property_id: str,
                          out: dict | None = None) -> tuple[list[str], str | None]:
    """Traduit le guide, avec UNE reprise avant publication (V2-57). Best-effort :
    ne lève jamais. Renvoie `(langues manquantes, dernière erreur)` — `missing` vide
    et erreur None si tout est publié. `out` (facultatif) reçoit le résumé du dernier
    passage réussi de `translate.run` (appels, plafond, job — V2-97b)."""
    target = _target_langs(property_id)
    last_error: str | None = None
    for attempt in (1, 2):
        try:
            res = translate.run(property_id)
            if out is not None and isinstance(res, dict):
                out.update(res)
            break
        except Exception as exc:  # noqa: BLE001 — jamais bloquant
            last_error = f"{type(exc).__name__}: {exc}"
            log.warning("Traduction guide %s — tentative %d échouée : %s",
                        property_id, attempt, exc)
    with db.connect() as conn:
        published = set(repo.published_langs(conn, property_id))
    missing = [l for l in target if l not in published]
    return missing, (last_error if missing else None)


def regenerate_guest_guide(property_id: str, *, use_claude: bool = True,
                           refresh_sector: bool = False, mailer=None) -> dict:
    """V2-107 : n'est PLUS le chemin de `ops/web_failures.py --rerun` (relance ciblée
    `guest_hold.manual_relaunch`) — ce chemin complet relance la complétion 4c de toutes
    les fiches retenues (Dublin, 6/12 : 560 ct dont ~280 de complétion).

    V2-104 — RE-GÉNÈRE un guide voyageur existant, SUR SA FICHE (même jeton, même
    lien déjà envoyé au client) : le chemin de ré-enrichissement existant
    (`pipeline.run_with_retries`, comme `ops/make_demo_guide.py --force` et le CLI du
    pipeline), puis la traduction avec sa reprise (`_translate_with_retry`). Jamais le
    tunnel de commande : il créerait une NOUVELLE fiche — et le cache de proximité y
    recopierait le guide dégradé. Les collectes en échec n'ont rien écrit en mémoire de
    secteur : elles sont rappelées d'elles-mêmes. Aucun e-mail au client ; alerte à
    l'exploitant si des collectes échouent encore."""
    summary = pipeline.run_with_retries(property_id, use_claude=use_claude,
                                        trigger="guest", refresh_sector=refresh_sector)
    alert_web_failures(property_id, summary, mailer=mailer)
    missing, err = _translate_with_retry(property_id)
    summary["missing_langs"] = missing
    if err:
        summary["translation_error"] = err
    return summary


def _build_quality(summary: dict, missing_langs: list[str],
                   translation_error: str | None) -> dict:
    """Récapitulatif de qualité du guide SERVI (V2-57) : ce qui manque, nommé. Plus
    jamais d'échec muet — la dégradation douce reste la doctrine, mais elle est tracée."""
    failed = sorted((summary.get("failed_categories") or {}).keys())
    empty = sorted(summary.get("empty_categories") or [])
    parts: list[str] = []
    if failed:
        parts.append("catégories non moissonnées (échec réseau) : " + ", ".join(failed))
    if empty:
        parts.append("catégories sans résultat : " + ", ".join(empty))
    if missing_langs:
        why = f" : {translation_error}" if translation_error else ""
        parts.append("traduction " + "/".join(missing_langs) + " échouée" + why)
    # V2-78c — garde de cohérence : une passe déclarée « mémoire » qui a facturé est
    # NOMMÉE (une mesure qui se contredit vaut moins que pas de mesure).
    # V2-80 — équipements vitaux introuvables : le guide est LIVRÉ, et le manque est dit
    # (ici pour l'exploitation ; l'onglet Urgences le dit au voyageur, numéros à l'appui).
    # NE PAS confondre ABSENCE et ÉCHEC : à Seminyak, OSM connaît 8 pharmacies, 8 hôpitaux
    # et 7 postes de police (mesuré le 05/10) — un guide qui n'en publie aucun a d'abord
    # subi un ÉCHEC de moisson (Overpass saturé) ou un rejet du juge. L'échec se dit comme
    # tel : il appelle un ré-enrichissement, pas un constat d'absence.
    vm = summary.get("vital_missing") or []
    failed_v = [c for c in vm if c in (summary.get("failed_categories") or {})]
    absent_v = [c for c in vm if c not in failed_v]
    if failed_v:
        parts.append("moisson EN ÉCHEC pour des catégories vitales (source indisponible, "
                     "ré-enrichir) : "
                     + ", ".join(_VITAL_LABELS_FR.get(c, c) for c in failed_v))
    if absent_v:
        tried = " (recherche web tentée)" if summary.get("vital_web_tried") else ""
        parts.append("équipements vitaux introuvables" + tried + " : "
                     + ", ".join(_VITAL_LABELS_FR.get(c, c) for c in absent_v)
                     + " — numéros d'urgence fournis")
    # V2-79c — Overture illisible : le guide s'est fait sur OSM seul (moins de contacts,
    # pas de comblement des catégories vides). Le dire, avec la cause.
    if summary.get("overture_error"):
        parts.append("Overture indisponible — guide généré sur OSM seul (contacts "
                     "commerciaux et comblement absents) : " + summary["overture_error"])
    # V2-79 — des lieux réputés payés mais aucun placé : le guide n'en montre aucun et la
    # mémoire n'est pas posée. Le dire plutôt que laisser « discovered: 15 » passer pour un succès.
    found = summary.get("editorial_found") or 0
    if found and not summary.get("editorial_persisted"):
        parts.append(f"sélection éditoriale : {found} lieu(x) réputé(s) trouvé(s), "
                     "aucun positionné — mémoire du secteur non posée")
    contra = summary.get("memory_contradictions") or []
    if contra:
        parts.append("mesure contradictoire — déclaré mémoire mais facturé : "
                     + ", ".join(f"{c['pass']} ({c['cost_cts']:.2f} ct)" for c in contra))
    return {"failed_categories": failed, "empty_categories": empty,
            "missing_langs": missing_langs, "translation_error": translation_error,
            "memory_contradictions": contra, "notes": " ; ".join(parts)}


# ── Paiement one-shot Stripe (V2-54 Mission B) ───────────────────────────────
# Le WEBHOOK est la seule source de vérité (doctrine V2-27) : la génération ne
# démarre qu'à `checkout.session.completed` PAYÉ. La génération elle-même est lourde
# (géocodage + moisson + IA + traduction, plusieurs minutes) → JAMAIS dans le webhook
# (Stripe re-rejoue au-delà de quelques secondes) : le webhook accuse vite, la
# génération part en tâche de fond, idempotente par verrou sur la commande.

def is_guest_checkout(event: dict) -> bool:
    """Vrai si l'événement est la fin d'un Checkout de guide voyageur (mode payment,
    metadata kind='guest_guide') — à router hors du chemin abonnements."""
    obj = (event.get("data") or {}).get("object") or {}
    return (obj.get("object") == "checkout.session"
            and (obj.get("metadata") or {}).get("kind") == "guest_guide")


def on_guest_checkout_paid(conn, event: dict, background, mailer,
                           *, base_url: str) -> str:
    """`checkout.session.completed` d'un guide voyageur : confirme le paiement et
    ENQUEUE la génération (jamais inline). Idempotent : un rejeu ne relance pas une
    génération faite (le verrou de `fulfill_order_bg` tranche). Commit AVANT la tâche
    de fond (V2-16b : la commande doit être visible de sa connexion séparée)."""
    obj = (event.get("data") or {}).get("object") or {}
    if obj.get("payment_status") != "paid":
        return "guest_unpaid"          # paiement non confirmé → aucune génération
    session_id = obj.get("id")
    order = repo.get_guest_order_by_session(conn, session_id)
    if order is None:                  # repli : order_id porté par les metadata
        oid = (obj.get("metadata") or {}).get("order_id")
        order = repo.get_guest_order(conn, oid) if oid else None
    if order is None:
        log.warning("Checkout guest inconnu (session=%s)", session_id)
        return "guest_unknown"
    if order["status"] == "done":
        return "guest_already_done"
    repo.mark_guest_order_paid(conn, str(order["id"]))
    conn.commit()                      # visible pour la tâche de fond (V2-16b)
    background.add_task(fulfill_order_bg, str(order["id"]), mailer, base_url)
    return "guest_enqueued"


def fulfill_order_bg(order_id: str, mailer, base_url: str) -> None:
    """Tâche de fond : génère le guide d'une commande PAYÉE puis livre le lien par
    e-mail ; sur échec, e-mail de reprise (ajuster le point, sans re-paiement).
    Idempotente par verrou atomique `paid|failed → generating`.

    V2-107 : guide INCOMPLET après la relance immédiate → commande `held` (aucun
    courriel « prêt », relances par le chien de garde, `guest_hold.hold_order`)."""
    with db.connect() as conn:
        if not repo.lock_guest_order_for_generation(conn, order_id):
            conn.commit()
            return                     # déjà en cours / déjà faite ailleurs
        order = repo.get_guest_order(conn, order_id)
        conn.commit()
    if order is None:
        return

    def _beat() -> None:
        """Battement de cœur (V2-64) : horodate la commande à chaque étape lourde, sur
        une connexion propre (la génération n'en garde aucune ouverte). Best-effort."""
        try:
            with db.connect() as c:
                repo.touch_guest_order_generating(c, order_id)
                c.commit()
        except Exception:  # noqa: BLE001 — un battement raté ne fait jamais échouer la génération
            log.debug("Battement de cœur commande %s ignoré.", order_id, exc_info=True)

    def _fail_and_offer_retry(reason: str, kind: str) -> None:
        """Marque la commande 'failed' + e-mail de reprise (sans re-paiement). V2-80 :
        le MOTIF (`address` | `technical`) choisit le message — l'e-mail n'invite à
        ajuster l'adresse que si l'adresse est en cause."""
        log.warning("Guide voyageur (commande %s) non livré [%s] : %s",
                    order_id, kind, reason)
        with db.connect() as conn:
            repo.fail_guest_order(conn, order_id, f"[{kind}] {reason}")
            conn.commit()
        retry_url = f"{base_url.rstrip('/')}/#/voyageur/reprise/{order['token']}"
        _send_bg_safe(mailer, order["email"],
                      emails.guide_retry_email(retry_url=retry_url,
                                               lang=order["lang"], kind=kind))

    def _link(property_id: str) -> None:
        """V2-102a : la commande connaît sa fiche dès sa création (aperçu exposé par
        `GET /orders/{token}` avant la fin). Best-effort : un rattachement raté prive
        seulement le client de l'aperçu, jamais du guide."""
        try:
            with db.connect() as c:
                repo.link_guest_order_property(c, order_id, property_id)
                c.commit()
        except Exception:  # noqa: BLE001
            log.warning("Commande %s : rattachement de la fiche %s ignoré.", order_id,
                        property_id, exc_info=True)

    try:
        res = generate_guest_guide(
            city=order["city"], country_code=order["country_code"],
            lat=order["lat"], lon=order["lon"], address=order["address_line1"],
            postal_code=order["postal_code"], region=order["region"],
            anchor_kind=order.get("anchor_kind"),
            email=order["email"], ip=order["ip"],
            use_claude=True, do_translate=True, enforce_limits=False,
            heartbeat=_beat, on_property=_link, guest_lang=order.get("lang"),
            ops_mailer=mailer)
    except Exception as exc:  # noqa: BLE001 — mismatch/pipeline : jamais de re-paiement
        _fail_and_offer_retry(f"{type(exc).__name__}: {exc}", failure_kind_of(exc))
        return
    # V2-80 — le PLANCHER VITAL ne bloque plus la livraison : un guide sans pharmacie/
    # hôpital/police publiés est LIVRÉ, le manque dit dans ses quality_notes et dans
    # l'onglet Urgences (numéros d'urgence toujours présents). L'ancrage imprécis (le
    # centroïde de Tokyo, raison d'être de V2-68 p4) est déjà refusé EN AMONT par la garde
    # de précision du géocodage (V2-68 p1) — le plancher n'était plus qu'un faux positif.
    token = (res.get("property") or {}).get("guide_token")
    pid = (res.get("property") or {}).get("id")
    notes = (res.get("quality") or {}).get("notes") or None
    if res.get("held"):
        # V2-107 — guide INCOMPLET après la relance immédiate : commande RETENUE, aucun
        # courriel « prêt » ; relances par le chien de garde. L'aperçu reste servi.
        guest_hold.hold_order(order, str(pid), res["hold"], mailer=mailer,
                              base_url=base_url, quality_notes=notes)
        return
    if guest_hold.kinds() and not res.get("cached"):
        guest_hold.breaker_on_complete(order.get("country_code"))
    with db.connect() as conn:
        repo.complete_guest_order(conn, order_id, property_id=str(pid),
                                  guide_token=token, quality_notes=notes)
        conn.commit()
    if notes:
        log.info("Guide voyageur %s livré AVEC réserves : %s", order_id, notes)
    url = f"{base_url.rstrip('/')}/g/{token}"
    _send_bg_safe(mailer, order["email"],
                  emails.guide_purchase_email(url=url, lang=order["lang"]))


def retry_paid_order(order: dict, background, mailer, *, base_url: str,
                     lat: float | None = None, lon: float | None = None,
                     address: str | None = None) -> None:
    """Reprise d'une commande PAYÉE non aboutie (§3) : ajuste le point si fourni puis
    ré-enqueue la génération. Jamais de re-paiement. À appeler sur une commande
    'paid'/'failed' uniquement (garanti par le routeur)."""
    with db.connect() as conn:
        if lat is not None and lon is not None:
            repo.update_guest_order_point(conn, str(order["id"]), lat=lat, lon=lon,
                                          address_line1=address)
        conn.commit()
    background.add_task(fulfill_order_bg, str(order["id"]), mailer, base_url)


def recover_stuck_orders(conn, *, mailer, base_url: str, older_than_s: int,
                         spawn: Callable[[Callable[[], None]], None]) -> int:
    """Chien de garde des commandes voyageur (V2-64) : reprend toute commande PAYÉE
    orpheline (tâche de fond morte — cause typique : redémarrage de déploiement en
    pleine génération) et RELANCE sa génération. Renvoie le nombre de commandes reprises.

    Sûreté de la relance : une commande bloquée en `generating` signifie TOUJOURS un
    processus mort — une erreur du pipeline est rattrapée et passe la commande en
    `failed` (jamais bloquée). La relance ne peut donc pas boucler sur un pipeline
    fautif. Le verrou atomique `lock_guest_order_for_generation` (dans `fulfill_order_bg`)
    garantit qu'une même commande n'est jamais générée deux fois, même si `spawn` est
    appelé en double.

    `spawn(fn)` exécute la reprise : un thread au démarrage de l'app (non bloquant), un
    appel synchrone dans le script ops périodique. `older_than_s=0` au démarrage (toute
    commande `generating` est alors orpheline) ; un seuil (ex. 45 min) en périodique."""
    orders = repo.reclaim_stuck_guest_orders(conn, older_than_s)
    conn.commit()
    for order in orders:
        oid = str(order["id"])
        log.warning("Commande voyageur %s orpheline → génération relancée.", oid)
        spawn(lambda oid=oid: fulfill_order_bg(oid, mailer, base_url))
    return len(orders)


def resend_guide(conn, email: str, *, mailer, base_url: str) -> None:
    """Renvoie le dernier guide livré pour un e-mail (endpoint « renvoyer mon
    guide »). Silencieux si rien à renvoyer ou si la cadence anti-abus n'est pas
    respectée (l'endpoint répond 200 constant, anti-énumération)."""
    order = repo.latest_delivered_order_for_email(conn, email)
    if order is None or not order.get("guide_token"):
        return
    if not repo.guest_resend_allowed(conn, str(order["id"]),
                                     api_settings.guest_resend_min_interval_s):
        return
    repo.touch_guest_order_delivered(conn, str(order["id"]))
    conn.commit()
    url = f"{base_url.rstrip('/')}/g/{order['guide_token']}"
    _send_bg_safe(mailer, email,
                  emails.guide_purchase_email(url=url, lang=order["lang"],
                                              resend=True))


def _send_bg_safe(mailer, to: str, email) -> None:
    """Envoi best-effort (jamais bloquant) — même doctrine que auth._send_email_bg."""
    try:
        mailer.send(to, email)
    except Exception:  # noqa: BLE001
        log.warning("Envoi e-mail guide voyageur vers %s échoué (ignoré).", to,
                    exc_info=True)
