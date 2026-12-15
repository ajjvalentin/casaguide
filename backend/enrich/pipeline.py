"""Orchestrateur du pipeline d'enrichissement (§5.1 du CdC).

Usage :
    python -m enrich.pipeline --property-id <uuid> [--no-claude]
                              [--categories restaurant,hospital,...]

Étapes (chacune tracée dans enrichment_jobs.steps) :
    1. geocode   : adresse -> lat/lon (sauté si le logement a déjà un geom)
    2. overpass  : POI par catégorie dans le rayon du seed
    3. distances : temps à pied / en voiture (OSRM, fallback estimation)
    4. claude    : area_facts (urgences, tri, bruit) + descriptions éditoriales
    5. save      : upserts en base, statut 'suggested' -> validation propriétaire
"""
from __future__ import annotations

import argparse
import datetime as _dt
import functools
import logging
import os
import re
import sys
import time
import unicodedata
import uuid
from typing import Callable

import anthropic
import httpx

from . import (airports, claude_enrich, db, dedup, distance, fusion, geocode, judge,
               overpass, overture)
from . import (content_rules, dead_links, geocode_fallback, journal, parallel, phone_repair,
               place_memory, sector, steptime, web_ahead, web_location)
from .sector_store import SectorMemory
from .settings import settings

log = logging.getLogger("casaguide.pipeline")


def _slug(name: str, maxlen: int = 48) -> str:
    """Fragment stable pour `source_ref` d'un POI créé (baby-sitting) → l'upsert
    par (property, source, source_ref) reste idempotent d'un run à l'autre."""
    ascii_name = (unicodedata.normalize("NFKD", name or "")
                  .encode("ascii", "ignore").decode())
    s = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")
    return s[:maxlen].strip("-") or "service"


def _progress(msg: str) -> None:
    """Signe de vie d'un run (5-30 min) — OPS-4 Pièce 3. Imprimé IMMÉDIATEMENT
    (flush : le terminal/journal voit chaque étape sans attendre la fin) ET logué."""
    print(msg, flush=True)
    log.info(msg)


def _record_failed_call_cost(conn, property_id: str, job_id: str, operation: str,
                             exc: Exception) -> float:
    """Comptabilise le coût des essais d'un appel Claude qui a ÉCHOUÉ au parsing —
    chemin web (V2-07 3bis) OU sans web (V2-37 1bis, descriptions) : l'argent est
    dépensé à la réponse, pas au succès. À appeler dans le `except` best-effort,
    APRÈS le rollback du SAVEPOINT (donc sur la transaction principale ; `conn.commit()`
    par l'appelant). Renvoie le coût total (0 si l'exception ne porte pas de coût)."""
    attempts = getattr(exc, "attempts", None) or []
    db.record_costs(conn, property_id, job_id, "anthropic", operation, attempts)
    return round(sum(c["cost_cts"] for c in attempts), 4)


def sector_fact_rules() -> dict[str, tuple[int, int | None]]:
    """Règles de fraîcheur PAR TYPE de fait de secteur, telles que les passes les
    appliquent (`{type: (âge max en jours, version de contenu ou None)}`) — lues par
    l'outil de contrôle `ops/sector_memory.py`, qui doit dire ce que la génération FERAIT.
    `None` = pas de version (faits réglementaires, activités : l'âge seul décide)."""
    ce, st = claude_enrich, settings
    rules: dict[str, tuple[int, int | None]] = {
        ft: (_REGULATORY_MAX_AGE_DAYS, None) for ft in sector.REGULATORY_FACT_TYPES}
    rules.update({
        ce.FOOD_DELIVERY_FACT_TYPE: (st.food_delivery_max_age_days,
                                     ce.FOOD_DELIVERY_SCHEMA_V),
        ce.RENTAL_WEB_FACT_TYPE: (st.rental_web_max_age_days, ce.RENTAL_WEB_SCHEMA_V),
        REPUTED_FACT_TYPE: (st.reputed_max_age_days, REPUTED_SCHEMA_V),
        ce.ACTIVITIES_FACT_TYPE: (st.activities_max_age_days, None),
        ce.LOCAL_COMMERCE_FACT_TYPE: (st.local_commerce_max_age_days,
                                      ce.LOCAL_COMMERCE_SCHEMA_V),
        ce.ESTANCO_FACT_TYPE: (st.estanco_max_age_days, ce.ESTANCO_SCHEMA_V),
        ce.TOBACCO_SHOP_FACT_TYPE: (st.tobacco_shop_max_age_days,
                                    ce.TOBACCO_SHOP_SCHEMA_V),
        ce.SHISHA_FACT_TYPE: (st.shisha_max_age_days, ce.SHISHA_SCHEMA_V),
        ce.MARKET_FACT_TYPE: (st.market_max_age_days, ce.MARKET_SCHEMA_V),
        ce.BABYSITTER_FACT_TYPE: (st.babysitter_max_age_days, ce.BABYSITTER_SCHEMA_V),
    })
    for code in st.service_rule_categories:
        rules[ce.SERVICE_RULES_FACT_PREFIX + code] = (st.service_complete_max_age_days,
                                          ce.SERVICE_RULES_SCHEMA_V)
    return rules


def _distances(origin, pois, client=None):
    """Trajets OSRM, mesurés à part (V2-97 : « trajets » est une étape du job — imbriquée,
    son temps est retiré de la passe qui l'appelle)."""
    with steptime.phase("distances"):
        return distance.compute_distances(origin, pois, client=client)


def _timed(fn):
    """Pose l'horloge des étapes (V2-97) pour une exécution, si aucune n'est posée."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if steptime.current() is not None:
            return fn(*args, **kwargs)
        with steptime.clock():
            return fn(*args, **kwargs)
    return wrapper


def _record_timing(conn, job_id: str) -> None:
    """Durées réelles de l'exécution dans `steps` (best-effort : une mesure ne fait
    jamais échouer un job)."""
    clk = steptime.current()
    if clk is None:
        return
    try:
        db.job_record_timing(conn, job_id, clk.report())
    except Exception as exc:  # noqa: BLE001
        log.warning("Durées du job %s non enregistrées : %s", job_id, exc)


def _place_of(conn, prop: dict, http_client: httpx.Client | None = None, *,
              lookup: bool = True) -> tuple[dict, str]:
    """Commune officielle + libellé de lieu du POINT de la fiche (V2-97, section 3) :
    UN géocodage inverse par génération. Échec → repli sur la SAISIE normalisée (noté par
    l'appelant). `(place, source)` avec source ∈ {'reverse', 'fallback'}."""
    if lookup and prop.get("lat") is not None:
        try:
            addr = geocode.reverse(prop["lat"], prop["lon"], prop.get("country_code"),
                                   client=http_client)
        except Exception as exc:  # noqa: BLE001 — le repli suffit, jamais bloquant
            log.warning("Géocodage inverse (%s) en échec : %s", prop.get("id"), exc)
            addr = None
        place = sector.place_from_reverse(addr)
        if place is not None:
            return place, "reverse"
    return sector.place_fallback(prop.get("city")), "fallback"


def _mem(conn, prop: dict, origin: tuple | None = None) -> SectorMemory:
    """Mémoire de secteur de la génération (posée par `run`). Appel direct d'une passe
    hors `run` (tests, scripts) : construite à la volée — point de la fiche (ou `origin`),
    commune déjà connue de la fiche, sinon la saisie ; densité inconnue (rayon de base)."""
    mem = prop.get("_mem")
    if mem is not None:
        return mem
    lat, lon = prop.get("lat"), prop.get("lon")
    if (lat is None or lon is None) and origin:
        lat, lon = origin
    if (lat is None or lon is None) and prop.get("id"):
        row = conn.execute("SELECT ST_Y(geom) AS lat, ST_X(geom) AS lon FROM properties "
                           "WHERE id = %s", (prop["id"],)).fetchone()
        if row:
            lat, lon = row["lat"], row["lon"]
    if prop.get("official_commune_norm"):
        place = {"commune": prop.get("official_commune"),
                 "commune_norm": prop["official_commune_norm"],
                 "label": prop.get("place_label") or prop.get("city")}
    else:
        place = sector.place_fallback(prop.get("city"))
    mem = SectorMemory(country_code=prop.get("country_code") or "", lat=lat, lon=lon,
                       density=None, place=place, place_source="stored")
    prop["_mem"] = mem
    return mem


def _label(prop: dict) -> str:
    """Nom de lieu envoyé à l'IA (V2-97, section 7) : le libellé du POINT
    (« La Zenia, Orihuela »), jamais la saisie brute — sauf repli."""
    mem = prop.get("_mem")
    if mem is not None and mem.place.get("label"):
        return mem.place["label"]
    return prop.get("place_label") or prop.get("city") or ""


def _commune_label(prop: dict) -> str:
    """Nom envoyé à l'IA pour les faits RÉGLEMENTAIRES (urgences, tri, bruit) : la
    COMMUNE officielle — ces faits sont partagés par toute la commune, une localité dans
    la question y ferait entrer du local (La Zenia) servi ensuite à Orihuela-ville."""
    mem = prop.get("_mem")
    if mem is not None and mem.place.get("commune"):
        return mem.place["commune"]
    return prop.get("official_commune") or prop.get("city") or ""


def _check_memory_coherence(conn, job_id: str, summary: dict) -> None:
    """GARDE DE COHÉRENCE de fin de job (V2-78c) : toute passe déclarée `memory` dans
    `steps` qui a pourtant facturé dans `api_costs` est NOMMÉE — step `memory_coherence`,
    `summary["memory_contradictions"]` (repris dans les `quality_notes` du guide voyageur)
    et avertissement au journal. Jamais bloquante : une garde de mesure ne fait pas échouer
    un guide."""
    try:
        steps, costs = db.job_steps_and_costs(conn, job_id)
        contra = sector.memory_contradictions(steps, costs)
    except Exception as exc:  # noqa: BLE001 — la garde ne casse jamais le job
        log.warning("Garde de cohérence mémoire non évaluée : %s", exc)
        return
    summary["memory_contradictions"] = contra
    db.job_step(conn, job_id, "memory_coherence",
                {"ok": not contra, "contradictions": contra})
    if contra:
        detail = ", ".join(f"{c['pass']} ({c['cost_cts']:.2f} ct)" for c in contra)
        log.warning("Job %s : passe(s) déclarée(s) mémoire mais facturée(s) : %s",
                    job_id, detail)
        _progress(f"  ⚠ incohérence mémoire/coût : {detail}")


def _harvest_airports(conn, job_id: str, prop: dict, origin: tuple, http_client,
                      grouped: dict, failed: dict, harvest: dict) -> None:
    """Aéroports UTILES (V2-96, `enrich/airports.py`) : règle « vols réguliers » sur le
    fichier OurAirports local, objets OSM retrouvés par code IATA (UNE requête
    Overpass). Complète `grouped` / `failed` / `harvest["empty"]` comme une catégorie
    moissonnée ; la trace du choix va dans `steps.airports`. Un échec Overpass met la
    catégorie en échec (ré-essai différé M-18), jamais le job."""
    try:
        pois, trace = airports.harvest(
            origin, http_client,
            country_lang=overpass.country_language(prop.get("country_code")))
    except Exception as exc:  # noqa: BLE001 — catégorie en échec, ré-essayable
        msg = overpass._short(overpass.scrub(f"{type(exc).__name__}: {exc}"))
        failed["airport"] = msg
        db.job_step(conn, job_id, "airports", {"ok": False, "error": msg})
        conn.commit()
        return
    grouped["airport"] = pois
    if not pois:
        harvest.setdefault("empty", []).append("airport")
    db.job_step(conn, job_id, "airports", {"ok": True, **trace})
    conn.commit()
    chosen = ", ".join(f"{c['iata']} ({c['reason']}, {c['drive_min']:.0f} min)"
                       for c in trace.get("chosen") or []) or "aucun"
    _progress(f"  ✓ aéroports : {chosen}"
              + (f" — absents d'OSM : {', '.join(m['iata'] for m in trace['not_in_osm'])}"
                 if trace.get("not_in_osm") else "")
              # V2-112b : écartés car le service s'est rabattu loin du point demandé.
              + (" — injoignables par la route : " + ", ".join(
                  f"{u['iata']} (rabattu de {u['snap_m']} m)" for u in trace["unreachable"])
                 if trace.get("unreachable") else ""))


def _cap_by_travel(code: str, pois: list[dict]) -> list[dict]:
    """Cape certaines catégories (`overpass.NEAREST_BY_TRAVEL` : tabac, V2-89) aux N
    plus proches EN TEMPS DE TRAJET, une fois les distances calculées. L'aéroport n'y
    est plus (V2-96 : règle « vols réguliers », `enrich/airports.py`).
    `dedup._travel` = temps de trajet du candidat (repli distance à vol d'oiseau)."""
    cap = overpass.NEAREST_BY_TRAVEL.get(code)
    if cap and len(pois) > cap:
        if code == "tobacco_shop":
            # V2-89 — le plafond garde d'abord la SPÉCIALITÉ (cigares, chicha, tabac de
            # référence), la cigarette électronique ensuite — même ordre que l'affichage.
            # Sinon deux vapoteries plus proches évinçaient une cave à cigares (Nendaz).
            return sorted(pois, key=lambda p: (
                {"cigar": 0, "shisha": 1, "vape": 3}.get((p.get("subtype") or "").lower(), 2),
                dedup._travel(p)))[:cap]
        return sorted(pois, key=dedup._travel)[:cap]
    return pois


def _apply_service_rules_step(conn, code: str, pois: list[dict], prop: dict, ai,
                              job_id: str, summary: dict, today: str,
                              refresh_sector: bool = False) -> list[dict]:
    """Règles de service (V2-50) sur une catégorie de SERVICE : cherche par web le
    contact + le sous-type des POI, complète les champs MANQUANTS, puis RETIRE tout
    service à la fois non contactable ET non qualifiable. Best-effort : si le web échoue,
    on GARDE les POI tels quels (jamais de retrait faute de web) et le coût est
    comptabilisé. Renvoie la liste filtrée."""
    if code not in settings.service_rule_categories or not pois or ai is None:
        return pois
    property_id = prop["id"]
    label = db.category_label_fr(conn, code)
    step = f"service_rules_{code}"
    # MÉMOIRE DE SECTEUR (V2-78b) — la dernière passe qui n'en avait AUCUNE, et qui
    # n'écrivait même pas de `job_step` : elle coûtait 12 ct par guide, invisible au
    # récapitulatif. Sa mémoire est un DICTIONNAIRE `{nom_normalisé: {tél, site,
    # sous-type}}` : deux guides voisins partagent l'essentiel de leur moisson, mais pas
    # tout. On n'interroge donc le web que sur les lieux INCONNUS du secteur — la passe
    # coûte proportionnellement à ce qu'elle APPREND, et RIEN quand elle n'apprend rien.
    fact_type = claude_enrich.SERVICE_RULES_FACT_PREFIX + code
    mem = _mem(conn, prop)
    dec = mem.decide(
        conn, fact_type, max_age_days=settings.service_complete_max_age_days,
        schema_v=claude_enrich.SERVICE_RULES_SCHEMA_V, refresh=refresh_sector)
    known = (dec.content or {}).get("by_name") or {} if dec.use else {}
    todo = [p for p in pois
            if claude_enrich._norm_service_name(p.get("name")) not in known]
    if not todo:
        # Tout est déjà connu du secteur : aucun appel, et on le DIT.
        db.job_step(conn, job_id, step,
                    {"ok": True, **dec.step_note(), **mem.note(fact_type), "asked": 0,
                     "from_memory": len(pois)})
        conn.commit()
        kept, dropped, qualified = claude_enrich.apply_service_rules(pois, known)
        summary["service_dropped"] += len(dropped)
        summary["service_qualified"] += qualified
        return kept
    unanswered: set[int] = set()
    try:
        with conn.transaction():
            with web_location.scope(prop.get("_web_loc"), step):
                qual, meta = claude_enrich.qualify_services(
                    code, label, todo, _label(prop), prop["country_code"], ai,
                    today=today)
            db.record_costs(conn, property_id, job_id, "anthropic",
                            "service_rules", meta["attempts"])
            summary["cost_cts"] += meta["cost_cts"]
            # La mémoire s'ENRICHIT, ne se vide pas (invariant V2-78).
            # V2-78c — MÉMOIRE NÉGATIVE, clé = le nom DEMANDÉ. Un lieu pour lequel le web
            # n'a rien rendu (ou rendu sous une autre graphie) n'entrait jamais en
            # mémoire → il restait « inconnu » et relançait l'appel à CHAQUE guide (Altea :
            # trois appels, 33,5 ct). « Demandé, rien trouvé » est une réponse : on la
            # retient comme `{}` — jamais redemandée dans le délai de fraîcheur.
            # V2-112 — réponse TRONQUÉE au plafond : un lieu absent de la réponse n'a pas
            # été « demandé, rien trouvé », il n'a pas été RÉPONDU. Ni mémoire négative
            # (il sera redemandé au guide suivant), ni retrait (ci-dessous).
            truncated = bool(meta.get("truncated"))
            learned = ({} if truncated else
                       {claude_enrich._norm_service_name(p.get("name")): {} for p in todo})
            learned.update(qual)
            merged = sector.merge_map((dec.content or {}).get("by_name"), learned)
            mem.put(conn, fact_type,
                    {"by_name": merged, "v": claude_enrich.SERVICE_RULES_SCHEMA_V,
                     **claude_enrich.truncation_mark(meta)},
                    settings.anthropic_model)
            qual = merged
            if truncated:
                unanswered = {id(p) for p in todo
                              if claude_enrich._norm_service_name(p.get("name"))
                              not in merged}
            db.job_step(conn, job_id, step,
                        {"ok": True,
                         # V2-118 : servie en partie par la mémoire → elle le DIT.
                         **(dec.partial_note(meta["cost_cts"], len(todo)) if dec.use
                            else dec.step_note(meta["cost_cts"])), **mem.note(fact_type),
                         "asked": len(todo), "from_memory": len(pois) - len(todo),
                         **({"unanswered_kept": len(unanswered)} if unanswered else {})})
    except Exception as exc:  # noqa: BLE001 — best-effort : jamais de retrait faute de web
        log.warning("Règles de service (%s / %s) non résolues : %s",
                    code, prop["city"], exc)
        c = _record_failed_call_cost(conn, property_id, job_id, "service_rules", exc)
        summary["cost_cts"] += c
        db.job_step(conn, job_id, step,
                    {"ok": False, "error": overpass._short(str(exc)),
                     "cost_cts": round(c, 2)})
        conn.commit()
        return pois
    # Lieux non répondus d'une réponse tronquée : gardés tels quels, jamais retirés.
    ruled = [p for p in pois if id(p) not in unanswered]
    kept_r, dropped, qualified = claude_enrich.apply_service_rules(ruled, qual)
    if unanswered:
        keep_ids = {id(p) for p in kept_r} | unanswered
        kept = [p for p in pois if id(p) in keep_ids]
    else:
        kept = kept_r
    summary["service_dropped"] += len(dropped)
    summary["service_qualified"] += qualified
    if dropped:
        _progress(f"  ✓ règles service {code} : {qualified} qualifié(s), "
                  f"{len(dropped)} sans contact ni offre retiré(s)")
    return kept


def _place_rental(address: str | None, prop: dict, origin: tuple, radius_m: float,
                  http_client: httpx.Client | None) -> tuple[dict | None, str]:
    """Position d'un loueur trouvé sur le web (V2-116, partie B) : `(geo, motif)`.

    Avant V2-116, l'adresse BRUTE partait en recherche libre (« …, local 2, 08013
    Barcelona » : rien) et TOUT résultat était posé, sans garde. Désormais, comme les
    autres passes : (1) adresse DÉCOUPÉE (`geocode.geocode_place`, sans repli de zone) ;
    (2) position PRÉCISE (`is_precise_enough` : rue, toit — jamais « city » ni
    « mismatch ») à `radius_m` au plus du logement — le rayon maximal de la rubrique
    `rental` (`poi_categories.max_radius_m`, 25 km), celui que la passe applique déjà à
    l'OSM et à Overture ; (3) sinon SECOND RECOURS (`geocode_fallback`) dans ce rayon.
    `geo` = `{"lat", "lon", "locality", "origin"?}` ; motif « placed », « far » (trouvée
    hors du rayon), « imprecise » (centroïde, autre commune) ou « unplaced »."""
    reason = "unplaced"
    geo = None
    try:
        geo = geocode.geocode_place(address, prop["city"], prop["country_code"],
                                    http_client)
    except geocode.GeocodeError:
        geo = None
    if geo is not None:
        if not geocode.is_precise_enough(geo.get("accuracy")):
            reason = "imprecise"
        elif overpass.haversine_m(origin[0], origin[1], geo["lat"], geo["lon"]) > radius_m:
            reason = "far"
        else:
            return {"lat": geo["lat"], "lon": geo["lon"],
                    "locality": geo.get("locality")}, "placed"
    got = geocode_fallback.locate(address, pass_name="rental_web", prop=prop,
                                  origin=origin, max_m=radius_m, client=http_client)
    if got is not None:
        return {"lat": got["lat"], "lon": got["lon"], "locality": got["locality"],
                "origin": got["origin"]}, "placed"
    return None, reason


def _discover_web_rentals(conn, prop: dict, origin: tuple, ai, job_id: str,
                          http_client: httpx.Client | None, summary: dict,
                          refresh_sector: bool = False,
                          radius_m: float | None = None) -> list[dict]:
    """Découverte web des LOUEURS (V2-44 volet 2), prêts à fusionner avec l'OSM.

    Chaque loueur (vérifié avec preuve) est GÉOCODÉ par son adresse (l'adresse existe
    même quand le lieu est absent d'OSM) → position réelle + distances OSRM. Échec de
    géocodage → écarté + journalisé (jamais de POI sans position). Plafond aux N plus
    proches. `source='web'`, preuve en `completion_meta`, localité issue du géocodage
    (V2-38). Best-effort : tout échec est journalisé, le coût des essais comptabilisé,
    et renvoie []. Cadence propre par logement (mémoire via api_costs, comme le
    baby-sitting : un vide n'est pas re-cherché à chaque run)."""
    property_id = prop["id"]
    # MÉMOIRE DE SECTEUR (V2-78b) : les loueurs d'une commune sont les mêmes d'un logement
    # à l'autre — la mémoire était pourtant posée PAR LOGEMENT (`api_costs`), si bien que
    # chaque guide repayait 21 ct. La DÉCOUVERTE est mutualisée ; le géocodage, le plafond
    # et les distances restent propres au logement (ils dépendent de SON point).
    mem = _mem(conn, prop, origin)
    dec = mem.decide(conn, claude_enrich.RENTAL_WEB_FACT_TYPE,
                     max_age_days=settings.rental_web_max_age_days,
                     schema_v=claude_enrich.RENTAL_WEB_SCHEMA_V,
                     refresh=refresh_sector)
    age = dec.age_days
    today = _dt.date.today().isoformat()
    spent = 0.0
    if dec.use:
        renters = (dec.content or {}).get("renters") or []
        meta = {"cost_cts": 0.0}
    else:
      try:
        renters, meta = _web_call(prop, "rental_web", claude_enrich.fetch_rentals,
                                  _label(prop), prop["country_code"], ai, today=today)
        renters = sector.merge_items((dec.content or {}).get("renters"), renters)
        mem.put(conn, claude_enrich.RENTAL_WEB_FACT_TYPE,
                {"renters": renters, "v": claude_enrich.RENTAL_WEB_SCHEMA_V,
                 **claude_enrich.truncation_mark(meta)},
                settings.anthropic_model)
        spent = meta["cost_cts"]
      except Exception as exc:  # noqa: BLE001 — best-effort (web/parse)
        log.warning("Loueurs (web) non résolus (%s) : %s", prop["city"], exc)
        c = _record_failed_call_cost(conn, property_id, job_id, "rental_web", exc)
        summary["cost_cts"] += c
        db.job_step(conn, job_id, "rental_web",
                    {"ok": False, "error": overpass._short(str(exc)),
                     "cost_cts": round(c, 2)})
        conn.commit()
        _progress(f"  ⚠ loueurs (web) non résolus : {overpass._short(str(exc))}")
        return []
      else:
        db.record_costs(conn, property_id, job_id, "anthropic", "rental_web",
                        meta["attempts"])
        summary["cost_cts"] += spent
    # Géocodage par adresse → position ; échec → écarté journalisé. V2-116 : adresse
    # découpée, position précise dans le rayon de la rubrique, puis second recours.
    if radius_m is None:                # appel direct : le rayon de la rubrique en base
        row = conn.execute("SELECT COALESCE(max_radius_m, default_radius_m) AS r "
                           "FROM poi_categories WHERE code = 'rental'").fetchone()
        radius_m = row["r"] if row and row["r"] else claude_enrich.MARKET_MAX_DIST_M
    geocoded: list[dict] = []
    skipped_geo = 0
    skipped_why: dict[str, int] = {}
    for r in renters:
        geo, why = _place_rental(r.get("address"), prop, origin, radius_m, http_client)
        if geo is None:
            skipped_geo += 1
            skipped_why[why] = skipped_why.get(why, 0) + 1
            log.warning("Loueur web « %s » sauté : %s (%s)", r["name"],
                        {"far": "position hors du rayon de la rubrique",
                         "imprecise": "position imprécise ou dans une autre commune"}.get(
                             why, "adresse non géocodable"), r["address"])
            continue
        meta = {"_web": {"source_url": r.get("source_url"),
                         "verified_on": r.get("verified_on")}}
        if geo.get("origin"):
            meta["_geocode"] = geo["origin"]
        geocoded.append({
            "name": r["name"], "lat": geo["lat"], "lon": geo["lon"],
            "address": r["address"], "category": "rental", "source": "web",
            "phone": r.get("phone"), "website": r.get("website"),
            "locality": geo.get("locality"),   # V2-38 : commune du géocodage
            "source_ref": "web:rental:" + _slug(r["name"]),
            "crow_m": overpass.haversine_m(origin[0], origin[1], geo["lat"], geo["lon"]),
            "completion_meta": meta,
        })
    # Plafond : les N loueurs web les plus proches.
    geocoded.sort(key=lambda p: p["crow_m"])
    kept = geocoded[:settings.rental_web_max_results]
    if kept:
        try:
            _distances(origin, kept, client=http_client)
        except Exception as exc:  # noqa: BLE001 — les distances ne bloquent pas
            log.warning("Distances loueurs web non calculées : %s", exc)
    summary["rental_web_kept"] = len(kept)
    db.job_step(conn, job_id, "rental_web",
                {"ok": True, **dec.step_note(spent if not dec.use else None),
                 **mem.note(claude_enrich.RENTAL_WEB_FACT_TYPE),
                 "discovered": len(renters), "kept": len(kept),
                 "skipped_geocode": skipped_geo, "radius_m": int(radius_m),
                 **({"skipped_by_reason": skipped_why} if skipped_why else {}),
                 **geocode_fallback.step_note("rental_web")})
    conn.commit()
    _progress(f"  ✓ loueurs (web) : {len(kept)} retenu(s) / {len(renters)} trouvé(s)"
              + (f", {skipped_geo} sans position" if skipped_geo else "")
              + geocode_fallback.progress_text("rental_web")
              + (f" — mémoire du secteur (âge {age} j)" if dec.use
                 else f" — {spent:.2f} ct"))
    return kept


# Appariement par NOM des picks éditoriaux (V2-56b) : sans condition de distance
# (la position du pick n'est PAS fiable — c'est celle de la base qui fait foi), donc
# un seuil de nom PLUS EXIGEANT que le same_place géo (0,55) pour éviter un faux
# appariement ailleurs dans la commune.
_EDITORIAL_NAME_THR = 0.72
# Garde-fou anti-position aberrante d'un géocodage de rue (comme les marchés).
_EDITORIAL_MAX_DIST_M = claude_enrich.MARKET_MAX_DIST_M   # 25 km


# Version du PROMPT éditorial (V2-78) : un bump invalide la mémoire du secteur, sinon
# corriger le prompt resterait sans effet là où la mémoire est pleine (leçon V2-73b/V2-77f).
REPUTED_SCHEMA_V = 2   # V2-81 : cible calibrée sur la densité + vocabulaire de destination
REPUTED_FACT_TYPE = "reputed_sorties"


def reputed_decision(conn, mem: SectorMemory, refresh: bool = False):
    """Décision de la sélection éditoriale — partagée par la génération et
    `ops/sector_memory.py` (V2-97c). Le marqueur le plus proche VALABLE du rayon
    (`mem.decide`) ; s'il n'a aucun pick mémorisé (marqueur orphelin hérité, V2-79), ce
    n'est pas une mémoire : `empty`, on re-collecte."""
    dec = mem.decide(conn, REPUTED_FACT_TYPE, max_age_days=settings.reputed_max_age_days,
                     schema_v=REPUTED_SCHEMA_V, refresh=refresh)
    if dec.use and db.sector_editorial_count(
            conn, mem.used.get(REPUTED_FACT_TYPE), settings.reputed_max_age_days) == 0:
        dec = sector.MemoryDecision(False, dec.age_days, "empty", dec.content)
    return dec


# Fraîcheur des faits RÉGLEMENTAIRES (urgences, tri, bruit) : la règle historique
# (`area_facts_fresh`, 180 j, sans version) — V2-97 ne touche ni aux délais ni aux versions.
_REGULATORY_MAX_AGE_DAYS = 180


def _discover_editorial_sorties(conn, prop: dict, ai, job_id: str,
                                summary: dict,
                                refresh_sector: bool = False, *,
                                grouped: dict[str, list[dict]] | None = None,
                                overture_by_code: dict[str, list[dict]] | None = None,
                                origin: tuple | None = None,
                                http_client: httpx.Client | None = None
                                ) -> dict[str, list[dict]]:
    """Sélection éditoriale « sorties » (V2-56) : DÉCOUVERTE web des adresses RÉPUTÉES
    (restaurant/bar/cafe), UNE seule fois par run (couvre les trois catégories),
    mémorisée sur `summary`. Renvoie {code: [pick BRUT]} — nom/catégorie/adresse/raison/
    contacts/preuve, SANS position (le positionnement se fait au moment de la fusion
    par catégorie : appariement de NOM contre OSM/Overture, puis géocodage de rue
    strict — V2-56b). Best-effort : tout échec web journalisé, coût comptabilisé,
    renvoie {}. Cadence propre par logement."""
    if "_editorial_picks" in summary:
        return summary["_editorial_picks"]
    property_id = prop["id"]
    out: dict[str, list[dict]] = {}
    summary["_editorial_picks"] = out
    # MÉMOIRE DE SECTEUR (V2-78), pas mémoire de logement. La garde portait sur
    # `api_costs` DU LOGEMENT : deux guides d'un même secteur relançaient chacun la passe
    # la plus chère (47,8 ct en moyenne, 9 runs pour 5-6 secteurs) alors que
    # `editorial_picks` était déjà plein. La bonne question est « le SECTEUR a-t-il une
    # mémoire récente ? ». La mémoire éditoriale est consommée juste après, par catégorie
    # (`_merge_sector_picks`) — elle n'est donc jamais perdue, seulement pas re-payée.
    # La mémoire éditoriale vit dans `editorial_picks` (table, V2-56c) — qui ne porte
    # AUCUNE version. On la double donc d'un MARQUEUR area_fact `reputed_sorties` qui,
    # lui, porte la version du prompt : âge et version au même endroit, aucune migration.
    # Sans ce marqueur, un bump de prompt resterait sans effet là où la mémoire est pleine.
    # V2-97 : le secteur est un LIEU — le marqueur le plus proche dans le rayon de partage,
    # et ses picks lui sont rattachés (`editorial_picks.sector_fact_id`).
    mem = _mem(conn, prop, origin)
    dec = reputed_decision(conn, mem, refresh_sector)
    age = dec.age_days
    sector_id = mem.used.get(REPUTED_FACT_TYPE)
    summary["_editorial_sector"] = sector_id
    # V2-79 — AUTO-GUÉRISON des marqueurs orphelins. Avant V2-79, le marqueur était posé
    # AVANT le placement des picks : un secteur dont aucun pick n'était placé (Altea,
    # Jávea) se verrouillait 21 jours sur une mémoire VIDE. Un marqueur sans aucun pick
    # mémorisé n'est donc pas une mémoire : on re-collecte, et le step le DIT (`empty`).
    # Depuis V2-79 le marqueur n'est plus posé sans pick persisté (même transaction) —
    # ce cas ne vise que l'héritage.
    city_norm = mem.place["commune_norm"]
    # V2-78c — LE MARQUEUR FAIT FOI, SEUL. Une seconde condition exigeait aussi des picks
    # en `editorial_picks` : un secteur au marqueur frais mais SANS pick mémorisé (0 lieu
    # trouvé, ou aucun positionnable) retombait dans l'appel web… avec une décision
    # `use=True`, si bien que le step disait `memory` pendant qu'`api_costs` encaissait
    # 47,74 ct (Altea, 2e guide). Une collecte qui n'a rien rendu est un RÉSULTAT (« une
    # liste vide est valide ») : la redemander à chaque guide la repayerait pour la même
    # réponse. `--refresh-sector` reste la voie d'une re-collecte voulue.
    if dec.use:
        db.job_step(conn, job_id, "reputed_sorties",
                    {"ok": True, **dec.step_note(), **mem.note(REPUTED_FACT_TYPE)})
        conn.commit()
        _progress(f"  ✓ sélection éditoriale : mémoire du secteur (âge {age} j)")
        return out
    today = _dt.date.today().isoformat()
    grouped = grouped or {}
    overture_by_code = overture_by_code or {}
    # V2-79b : vivier OSM complet des sorties du secteur (une requête par collecte). V2-81 :
    # récupéré AVANT l'appel — il mesure aussi la DENSITÉ qui calibre la cible.
    # V2-97 : le vivier est déjà moissonné en tête de run (il mesure la densité qui fixe le
    # rayon de partage) — repris tel quel, jamais redemandé.
    pool = summary.get("_sorties_pool")
    if pool is None:
        pool = (overpass.fetch_named_sorties(origin[0], origin[1], client=http_client)
                if origin else [])
    density, density_src = _sorties_density(pool, overture_by_code, origin)
    target = settings.reputed_target(density)
    try:
        places, meta = _web_call(
            prop, REPUTED_FACT_TYPE, claude_enrich.fetch_reputed_places,
            _label(prop), prop["country_code"], ai, today=today,
            lang=prop.get("default_lang") or "fr", target=target)
    except Exception as exc:  # noqa: BLE001 — best-effort (web/parse)
        log.warning("Sélection éditoriale (%s) non résolue : %s", prop["city"], exc)
        c = _record_failed_call_cost(conn, property_id, job_id, "reputed_sorties", exc)
        summary["cost_cts"] += c
        db.job_step(conn, job_id, "reputed_sorties",
                    {"ok": False, "error": overpass._short(str(exc)),
                     "cost_cts": round(c, 2), "density": density, "target": target})
        conn.commit()
        _progress(f"  ⚠ sélection éditoriale non résolue : {overpass._short(str(exc))}")
        return out
    # Le coût est acquis quoi qu'il arrive ensuite (comptabilité à la réponse, V2-07 3bis).
    db.record_costs(conn, property_id, job_id, "anthropic", "reputed_sorties",
                    meta["attempts"])
    summary["cost_cts"] += meta["cost_cts"]
    conn.commit()
    for pl in places:
        out.setdefault(pl["category"], []).append(pl)   # pick BRUT
    summary["editorial_found"] = len(places)
    # V2-79 — PLACER, MÉMORISER et MARQUER dans la MÊME transaction. Avant, le marqueur
    # était écrit ICI, avant tout placement, et les picks plus loin, catégorie par
    # catégorie : si aucun ne se plaçait, le marqueur verrouillait 21 jours une mémoire
    # vide (Altea 48,11 ct, Jávea 48,95 ct : « discovered 15 », zéro ligne en base).
    # Désormais : soit les picks ET le marqueur sont écrits, soit aucun des deux.
    positioned = 0
    # V2-82 — Overture TOUTES catégories « sorties » confondues, comme le vivier OSM : la
    # catégorie d'un pick est un avis de l'IA (« bar »), celle d'Overture un autre
    # (« La Favela Bali » = bar_and_grill_restaurant → restaurant). Comparer seulement à
    # la même catégorie perdait le lieu ; la POSITION, elle, ne dépend pas de l'étiquette.
    ovt_sorties = [v for c in claude_enrich.EDITORIAL_SORTIES
                   for v in (overture_by_code.get(c) or [])]
    with conn.transaction():
        # V2-97 : les picks se rattachent au MARQUEUR du secteur. Aucun marqueur dans le
        # rayon → on le RÉSERVE ici (même transaction) ; s'il ne reçoit aucun pick, il est
        # retiré avant la fin de la transaction (V2-79 : jamais de marqueur sans pick).
        reserved = sector_id is None
        if reserved:
            sector_id = mem.put(conn, REPUTED_FACT_TYPE, {"v": 0, "reserved": True},
                                settings.anthropic_model)
        for code, raw in out.items():
            positioned += len(raw) - _memorize_fresh_picks(
                conn, prop, code, grouped.get(code) or [],
                ovt_sorties, raw, origin, http_client, city_norm, pool,
                sector_fact_id=sector_id)
        # PERSISTÉ = ce que la BASE dit avoir écrit dans CETTE transaction (`last_seen`
        # = now() = début de transaction), pas ce que le code croit avoir fait.
        persisted = db.sector_editorial_touched_now(conn, sector_id)
        if persisted > 0:
            mem.put(conn, REPUTED_FACT_TYPE,
                    {"v": REPUTED_SCHEMA_V, "discovered": len(places),
                     "persisted": persisted,
                     # V2-81 : coût RÉEL de la collecte du secteur, et ce qui l'a
                     # dimensionnée
                     "cost_cts": round(meta["cost_cts"], 2), "density": density,
                     "target": target, **claude_enrich.truncation_mark(meta)},
                    settings.anthropic_model)
        elif reserved:
            mem.forget(conn, REPUTED_FACT_TYPE, sector_id)
            sector_id = None
    summary["_editorial_sector"] = sector_id
    summary["editorial_skipped"] = len(places) - positioned
    summary["editorial_persisted"] = persisted
    step = {"ok": True, **dec.step_note(meta["cost_cts"]),
            **mem.note(REPUTED_FACT_TYPE), "discovered": len(places),
            "positioned": positioned, "persisted": persisted, "osm_pool": len(pool),
            "density": density, "density_source": density_src, "target": target,
            "marker": persisted > 0,
            "by_category": {k: len(v) for k, v in out.items()}}
    if places and not persisted:
        step["warning"] = ("aucun lieu réputé positionné : mémoire du secteur NON posée "
                           "(sera re-collectée au prochain guide)")
    db.job_step(conn, job_id, "reputed_sorties", step)
    conn.commit()
    _progress(f"  ✓ sélection éditoriale (densité {density} → cible {target}) : "
              f"{len(places)} trouvée(s), {positioned} positionnée(s), {persisted} "
              f"mémorisée(s) — {meta['cost_cts']:.2f} ct")
    return out


def _sorties_density(pool: list[dict], overture_by_code: dict, origin: tuple | None
                     ) -> tuple[int, str]:
    """Densité « sorties » du secteur (V2-81) : nombre de restaurants/bars/cafés NOMMÉS à
    moins de `reputed_density_radius_m`, selon la source qui en voit LE PLUS — le vivier
    OSM non plafonné, ou Overture (souvent plus riche hors d'Europe). La moisson par
    catégorie ne convient pas : elle est plafonnée à 8. PURE. `(densité, source)`."""
    if not origin:
        return 0, "none"
    r = settings.reputed_density_radius_m

    def near(items):
        return sum(1 for p in items or []
                   if p.get("name") and p.get("lat") is not None and p.get("lon") is not None
                   and overpass.haversine_m(origin[0], origin[1], p["lat"], p["lon"]) <= r)
    osm = near(pool)
    ovt = near([p for code in claude_enrich.EDITORIAL_SORTIES
                for p in (overture_by_code or {}).get(code) or []])
    return (ovt, "overture") if ovt > osm else (osm, "osm")


def _name_match(name: str, candidates: list[dict]) -> dict | None:
    """Meilleur candidat par SIMILARITÉ DE NOM (Dice trigrammes ≥ seuil), SANS condition
    de distance (V2-56b : la position du pick n'est pas fiable). None si rien d'assez
    proche."""
    best, best_s = None, 0.0
    for c in candidates:
        s = fusion.name_similarity(name, c.get("name"))
        if s >= _EDITORIAL_NAME_THR and s > best_s:
            best, best_s = c, s
    return best


def _compact_core(name: str | None, city_tokens: set[str]) -> str:
    """Cœur de nom COMPACT (V2-79b) : mots de type/articles retirés (`dedup._name_core`),
    nom de la commune retiré, espaces supprimés. « BonAmb » = « Bon Amb » ; « La Perla » =
    « La Perla de Jávea » ; « Restaurante Tula » = « Tula »."""
    toks = [t for t in dedup._name_core(name).split()
            if t not in city_tokens and t not in _PICK_TYPE_WORDS]
    return "".join(toks)


# Mots de type absents de `dedup._TYPE_WORDS` (FR) mais courants dans les noms d'enseigne
# rendus par la recherche web (ES/CA/IT/EN).
_PICK_TYPE_WORDS = {"restaurante", "restaurant", "ristorante", "taberna", "cafeteria",
                    "cerveceria", "arroceria", "marisqueria", "chiringuito", "gastrobar",
                    "trattoria", "osteria", "bodega", "meson", "tapas", "cocktail",
                    "lounge", "beach", "club"}


def _squash(name: str | None) -> str:
    """Nom normalisé ENTIER, sans espaces ni ponctuation (V2-82) : « Ku De Ta » → « kudeta »."""
    return "".join(dedup._norm(name).split())


def _pick_name_match(name: str, candidates: list[dict] | None,
                     city: str | list[str] | None,
                     origin: tuple | None = None) -> dict | None:
    """Appariement par NOM d'un pick éditorial (V2-79b) : similarité globale (seuil
    historique V2-56b) OU cœur compact IDENTIQUE (≥ 3 lettres). Le meilleur score gagne ;
    à égalité, le plus proche du logement. Jamais de condition de distance stricte : la
    position du pick n'est pas fiable, celle de la base fait foi."""
    if not candidates:
        return None
    # Communes à retirer des noms : celle du logement ET celle de l'adresse du pick
    # (« Xàbia » quand le logement dit « Jávea ») — « La Perla de Jávea » = « La Perla ».
    cities = city if isinstance(city, list) else [city]
    city_tokens = {t for c in cities if c for t in dedup._norm(c).split()}
    core = _compact_core(name, city_tokens)
    squash = _squash(name)
    best, best_key = None, None
    for c in candidates:
        if c.get("lat") is None or c.get("lon") is None:
            continue
        s = fusion.name_similarity(name, c.get("name"))
        if len(core) >= 3 and core == _compact_core(c.get("name"), city_tokens):
            s = max(s, 1.0)
        # V2-82 — même nom, autre découpage : « Ku De Ta » = « Kudeta » (Seminyak). Les
        # mots courts (« de », « ta ») tombent dans le cœur, et les espaces ruinent la
        # similarité trigramme (0,38). Comparé ENTIER, sans espaces ni ponctuation.
        if len(squash) >= 5 and squash == _squash(c.get("name")):
            s = max(s, 1.0)
        if s < _EDITORIAL_NAME_THR:
            continue
        d = (overpass.haversine_m(origin[0], origin[1], c["lat"], c["lon"])
             if origin else 0.0)
        key = (s, -d)
        if best_key is None or key > best_key:
            best, best_key = c, key
    return best


def _fill_editorial_contacts(target: dict, src: dict) -> None:
    """Comble les contacts NULL de `target` depuis `src` (jamais d'écrasement)."""
    for f in ("phone", "website"):
        if not target.get(f) and src.get(f):
            target[f] = src[f]


def _editorial_meta(pk: dict, origin_tag: str) -> dict:
    """Trace `_editorial` d'une fiche issue d'un pick. V2-99c : `pick_id` = l'identifiant
    du pick mémorisé (`editorial_picks.id`) d'où vient le coup de cœur — la clé de la
    mémoire de ses traductions (`enrich/pick_memory`). Absent pour un pick sans id."""
    meta = {"source_url": pk.get("source_url"), "verified_on": pk.get("verified_on"),
            "origin": origin_tag}
    if pk.get("id") is not None:
        meta["pick_id"] = str(pk["id"])
    return meta


def _mark_editorial(poi: dict, pk: dict, origin_tag: str,
                    country_code: str | None = None) -> None:
    """Marque un POI comme pick éditorial (badge « réputé » + raison), sans écraser un
    coup de cœur déjà présent. `pk` = pick BRUT (porte `reason`/`source_url`)."""
    if not poi.get("owner_comment") and pk.get("reason"):
        poi["owner_comment"] = pk["reason"]
    meta = dict(poi.get("completion_meta") or {})
    meta["_editorial"] = _editorial_meta(pk, origin_tag)
    # V2-66b cas (a) : si la fiche OSM appariée n'a pas de nom local (OSM sans name:<lang>)
    # mais que la mémoire de secteur en connaît un, le compléter (jamais l'écraser).
    if not meta.get("_name_local"):
        meta.update(overpass.local_meta_from(poi.get("name") or "", pk.get("name_local"),
                                             country_code))
    # V2-77 : la chicha relevée par la passe éditoriale complète une fiche OSM muette —
    # jamais un sous-type déjà tagué (OSM fait foi quand il parle, esprit V2-71).
    if pk.get("subtype") and not poi.get("subtype"):
        poi["subtype"] = pk["subtype"]
    poi["completion_meta"] = meta


def _build_editorial_poi(pk: dict, code: str, lat: float, lon: float,
                         locality, origin: tuple, origin_tag: str,
                         country_code: str | None = None) -> dict:
    """Construit un POI éditorial à une position FIABLE (base ou géocodage de rue).
    V2-66b cas (a) : reporte le nom LOCAL (`pk['name_local']`, écriture d'origine) en
    `completion_meta._name_local` — le nom affiché (web) est latin, l'original passe donc
    en 2e ligne copiable/prononçable (V2-66 cas A)."""
    meta = {"_editorial": _editorial_meta(pk, origin_tag)}
    meta.update(overpass.local_meta_from(pk["name"], pk.get("name_local"), country_code))
    return {
        "name": pk["name"], "lat": lat, "lon": lon,
        "address": pk.get("address"), "locality": locality,
        "category": code, "source": "web",
        "phone": pk.get("phone"), "website": pk.get("website"),
        "opening_hours": None, "cuisine": None, "description_md": None,
        # V2-77 : la caractéristique « chicha » relevée par la passe éditoriale traverse
        # jusqu'à `pois.subtype` → puce dans le guide, en 7 langues.
        "subtype": pk.get("subtype"),
        "owner_comment": pk.get("reason") or None,
        "source_ref": "web:reputed:" + _slug(pk["name"]),
        "crow_m": overpass.haversine_m(origin[0], origin[1], lat, lon),
        "completion_meta": meta,
    }


def _geocode_pick_strict(pk: dict, prop: dict, origin: tuple,
                         http_client: httpx.Client | None) -> dict | None:
    """Géocodage de rue STRICT d'un pick (V2-56b) : jamais le centroïde communal
    (refuse `accuracy='city'`, règle des marchés) ni une position aberrante. None si
    la rue ne se résout pas proprement → le pick TOMBE (jamais sept punaises empilées)."""
    addr = (pk.get("address") or "").strip()
    if not addr:
        return None
    try:
        # V2-79b : adresse DÉCOUPÉE (rue / CP / ville) et aucun repli de zone — l'adresse
        # entière passée en `street` ne résolvait jamais (Jávea : 11 picks sur 11 sautés).
        geo = geocode.geocode_place(addr, prop["city"], prop["country_code"], http_client)
    except geocode.GeocodeError:
        return None
    # V2-79b : `mismatch` = la rue a été résolue dans une AUTRE commune (homonymie, V2-46)
    # — « Carretera de Benitachell » de Jávea posée à El Poble Nou de Benitatxell, 5 km
    # plus au sud. Un pick mal placé est pire qu'absent.
    if geo.get("accuracy") in ("city", "mismatch"):
        return None
    if overpass.haversine_m(origin[0], origin[1], geo["lat"], geo["lon"]) \
            > _EDITORIAL_MAX_DIST_M:
        return None
    return geo


def _position_pick(pk: dict, pois: list[dict], ovt: list[dict] | None,
                   prop: dict, origin: tuple,
                   http_client: httpx.Client | None,
                   pool: list[dict] | None = None) -> tuple | None:
    """Position FIABLE d'un pick, cascade STRICTE (V2-56b) : appariement par NOM contre
    l'OSM moissonné PUIS Overture (sans distance — la position du pick n'est pas fiable,
    celle de la base fait foi), sinon géocodage de rue STRICT (jamais le centroïde).
    Renvoie `(lat, lon, locality, phone_base, website_base, name_local)` ou None (le pick
    tombe). `name_local` (V2-66b cas a) = nom en écriture d'origine de la fiche OSM appariée
    (elle porte `completion_meta._name_local`) ; None hors appariement OSM."""
    city = [prop.get("city"), geocode.split_address(pk.get("address"), None)["city"]]
    m = _pick_name_match(pk["name"], pois, city, origin)  # 1. OSM moissonné
    if m is not None:
        local = (m.get("completion_meta") or {}).get("_name_local")
        return m["lat"], m["lon"], m.get("locality"), m.get("phone"), m.get("website"), local
    ov = _pick_name_match(pk["name"], ovt, city, origin)  # 2. Overture (pas de nom local)
    if ov is not None:
        return (ov["lat"], ov["lon"], ov.get("locality"),
                ov.get("phone"), ov.get("website"), None)
    # 2bis. V2-79b : vivier OSM COMPLET du secteur (non plafonné) — le restaurant réputé
    # à 3 km absent des 8 plus proches de la moisson (Bon Amb, Tula, La Perla, Cala
    # Bandida à Jávea : tous dans OSM, aucun dans la moisson).
    pl = _pick_name_match(pk["name"], pool, city, origin)
    if pl is not None:
        return pl["lat"], pl["lon"], pl.get("locality"), pl.get("phone"), pl.get("website"), None
    geo = _geocode_pick_strict(pk, prop, origin, http_client)   # 3. rue stricte
    if geo is not None:
        return geo["lat"], geo["lon"], geo.get("locality"), None, None, None
    return None                                            # 4. tombe


# Placement STRICT des activités du secteur (V2-73). Une activité nomme son LIEU
# (« plage du Gurp, Grayan-et-l'Hôpital ») mais ces spots (plage, massif, spot de
# surf) sont précisément ceux ABSENTS de la moisson commerciale — d'où la passe web.
# Cascade V2-56b : (1) appariement de NOM contre l'union moissonnée OSM/Overture,
# (2) géocodage du lieu-dit STRICT, (3) abandon — JAMAIS un centroïde communal (sept
# punaises empilées au centre-ville). Le garde anti-centroïde ne peut PAS se fier au
# seul `accuracy` (une plage retombe sur « city » alors que sa position est précise) :
# on rejette d'après la CLASSE/TYPE OSM administratifs (boundary, place=city|town…).
_ACT_ADMIN_CLASSES = {"boundary"}
_ACT_ADMIN_PLACE_TYPES = {
    "city", "town", "village", "municipality", "hamlet", "county", "state",
    "region", "province", "district", "suburb", "quarter", "borough",
    "administrative", "locality", "isolated_dwelling",
}


def _geo_is_centroid(geo: dict) -> bool:
    """Vrai si un résultat de géocodage est un CENTROÏDE administratif (à rejeter pour
    une activité) : commune incohérente (`mismatch`) ou classe/type OSM administratifs.
    Un LIEU précis (plage/massif/leisure/tourism…) est accepté même si `accuracy`
    retombe sur « city » (type non cartographié dans `_ACCURACY`)."""
    if geo.get("accuracy") == "mismatch":
        return True
    cls = (geo.get("osm_class") or "").lower()
    typ = (geo.get("osm_type") or "").lower()
    return cls in _ACT_ADMIN_CLASSES or (cls == "place" and typ in _ACT_ADMIN_PLACE_TYPES)


def _activity_place(a: dict) -> tuple[str, str]:
    """Le LIEU à géocoder d'une activité (V2-73c), `(place_name, place_city)`.

    La cascade géocode ces champs STRUCTURÉS, JAMAIS la phrase `where` entière (« Plage du
    Gurp, Grayan-et-l'Hôpital (env. 10 km de Bégadan), côte atlantique » que Nominatim ne
    résout pas — cause du placed:0). Priorité aux champs fournis par la collecte ; à défaut
    (faits d'avant V2-73c), RATTRAPAGE par heuristique simple depuis `where` : 1re partie
    avant virgule = lieu, 2e = commune (parenthèse/commentaire retirés). Aucun appel LLM.
    `place_name` vide → activité DIFFUSE (aucun point)."""
    name = (a.get("place_name") or "").strip()
    city = (a.get("place_city") or "").strip()
    if name:
        return name, city
    where = (a.get("where") or "").strip()
    if not where:
        return "", ""
    parts = [p.strip() for p in where.split(",") if p.strip()]
    if not parts:
        return "", ""
    name = re.sub(r"\(.*", "", parts[0]).strip()          # « Lieu (env. 10 km) » → « Lieu »
    city = re.sub(r"\(.*", "", parts[1]).strip() if len(parts) > 1 else ""
    return name, city


def _geocode_activity_query(query: str, prop: dict, origin: tuple,
                            http_client: httpx.Client | None) -> tuple | None:
    """Géocode une requête (adresse OU « lieu, commune ») et applique le garde STRICT :
    jamais un centroïde, jamais une position aberrante (> 25 km). `(lat, lon)` ou None."""
    query = (query or "").strip()
    if not query:
        return None
    try:
        geo = geocode.geocode(address=query, country_code=prop["country_code"],
                              client=http_client)
    except geocode.GeocodeError:
        return None
    if _geo_is_centroid(geo):                              # jamais un centroïde
        return None
    if overpass.haversine_m(origin[0], origin[1], geo["lat"], geo["lon"]) \
            > _EDITORIAL_MAX_DIST_M:
        return None                                        # position aberrante
    return geo["lat"], geo["lon"]


# Appariement SOUPLE des lieux naturels (V2-73g) : « Plage du Gurp » doit s'accrocher au POI
# moissonné « Le Gurp · Plage » (position OSM vérifiée à 1,5 km de l'adresse géocodée). On
# compare le CŒUR du nom, mots de catégorie (plage/beach/lac/mont/port…) et articles retirés,
# à un seuil abaissé. Garde-fou : un cœur vide (nom = mot de catégorie seul) n'apparie rien ;
# à égalité, le candidat le plus proche du NOM COMPLET gagne (jamais deux plages distinctes).
_ACT_SOFT_NAME_THR = 0.6
_PLACE_WORDS = {
    "plage", "playa", "spiaggia", "strand", "praia", "plazh", "beach",
    "lac", "lago", "lake", "meer", "see", "liqen", "etang", "estany", "lagune", "laguna",
    "marais", "marsh", "riviere", "river", "rio",
    "mont", "montagne", "monte", "mountain", "berg", "pic", "peak", "pico", "cima", "massif",
    "sierra", "serra", "puig", "mal", "maja",
    "port", "porto", "puerto", "harbour", "harbor", "haven",
    "cap", "cape", "cabo", "capo", "pointe", "point", "punta",
    "ile", "island", "isla", "isola", "insel", "ilot", "islet",
    "reserve", "reserva", "riserva", "parc", "park", "parque", "parco",
    "foret", "forest", "bois", "wood", "selva",
    "dune", "dunes", "calanque", "crique", "cala", "baie", "bay", "bahia", "baia",
    "gorges", "gorge", "cascade", "waterfall", "grotte", "cave", "cueva",
    "sentier", "sentiers", "trail", "spot", "site", "zone", "secteur",
}
_PLACE_ARTICLES = {"le", "la", "les", "l", "du", "de", "des", "d", "un", "une", "au", "aux",
                   "el", "los", "las", "il", "lo", "gli", "der", "die", "das", "den", "het",
                   "the", "of"}


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))


def _place_core(name: str | None) -> str:
    """Cœur du nom d'un lieu (V2-73g) : minuscules, sans accents, mots de catégorie et
    articles retirés. « Plage du Gurp » → « gurp », « Le Gurp · Plage » → « gurp ». Vide
    si le nom ne contient qu'un mot de catégorie (pas d'accroche possible)."""
    toks = re.split(r"[^0-9a-zà-ÿ]+", (name or "").lower())
    core = [ta for t in toks if t
            for ta in [_strip_accents(t)]
            if ta and ta not in _PLACE_WORDS and ta not in _PLACE_ARTICLES]
    return " ".join(core)


def _activity_name_match(place: str, candidates: list[dict] | None) -> dict | None:
    """Meilleur candidat pour une activité (V2-73g) : d'abord l'appariement STRICT existant
    (nom brut ≥ 0,72), sinon l'appariement SOUPLE sur le cœur du nom (≥ `_ACT_SOFT_NAME_THR`,
    naturels). Renvoie le candidat (dict avec lat/lon) ou None. À égalité de cœur, le plus
    proche du nom complet l'emporte (« si deux plages matchent, la plus proche du nom »)."""
    candidates = candidates or []
    m = _name_match(place, candidates)                     # strict (comportement préservé)
    if m is not None:
        return m
    core = _place_core(place)
    if not core:
        return None                                        # nom = catégorie seule → pas d'accroche
    best, best_raw = None, -1.0
    for c in candidates:
        cc = _place_core(c.get("name"))
        if not cc or fusion.name_similarity(core, cc) < _ACT_SOFT_NAME_THR:
            continue
        raw = fusion.name_similarity(place, c.get("name"))
        if raw > best_raw:
            best, best_raw = c, raw
    return best


def _position_activity(a: dict, harvested: list[dict], prop: dict, origin: tuple,
                       http_client: httpx.Client | None,
                       osm_places: list[dict] | None = None,
                       fb: dict | None = None) -> tuple | None:
    """Position FIABLE d'une activité, cascade STRICTE (V2-73/c/d/g). Géocode le LIEU
    structuré (jamais la phrase `where`). Ordre : (1) appariement de nom contre la MOISSON
    (POI déjà collectés, position OSM VÉRIFIÉE — avant le géocodage, V2-73g), (2) géocodage
    de l'ADRESSE POSTALE `place_address`, (3) géocodage « nom, commune », (4) REPLI OSM PAR
    TAG, (5) abandon. Renvoie `(lat, lon, exact, poi)` — `exact=True` seulement pour un POI
    moissonné apparié (position exacte → pas de cercle d'approximation, V2-73f/g), `poi` = la
    fiche appariée (pour le lien « voir dans le guide »). None → sans marqueur.
    V2-116 : avant l'abandon, SECOND RECOURS (`geocode_fallback`) sur l'ADRESSE POSTALE
    seule (`place_address` — « lieu, commune » n'est pas une adresse), rayon 25 km ;
    position approchée (cercle) ; `fb` reçoit la trace d'origine."""
    place, place_city = _activity_place(a)
    if not place:
        return None                                        # activité diffuse → pas de point
    m = _activity_name_match(place, harvested)             # 1. moisson (position VÉRIFIÉE)
    if m is not None and m.get("lat") is not None and m.get("lon") is not None:
        return m["lat"], m["lon"], True, m                 # exact → épingle seule, lien fiche
    addr = (a.get("place_address") or "").strip()
    if addr:                                               # 2. adresse postale de la source
        pos = _geocode_activity_query(addr, prop, origin, http_client)
        if pos is not None:
            return pos[0], pos[1], False, None             # approché → cercle
    pos = _geocode_activity_query(                         # 3. « lieu, commune »
        f"{place}, {place_city or prop['city']}", prop, origin, http_client)
    if pos is not None:
        return pos[0], pos[1], False, None
    om = _activity_name_match(place, osm_places)           # 4. repli OSM par tag
    if om is not None and om.get("lat") is not None and om.get("lon") is not None:
        return om["lat"], om["lon"], False, None           # approché → cercle
    if addr:                                               # V2-116 : second recours
        got = geocode_fallback.locate(addr, pass_name="activities", prop=prop,
                                      origin=origin, max_m=_EDITORIAL_MAX_DIST_M,
                                      client=http_client,
                                      extra_communes=(place_city,) if place_city else ())
        if got is not None:
            if fb is not None:
                fb["origin"] = got["origin"]
            return got["lat"], got["lon"], False, None     # approché → cercle
    return None                                            # 5. sinon : abandon


# Deux activités résolues à moins de ce rayon = adresse EMPRUNTÉE (V2-73e) : une diffuse
# (sentier balisé, route vicinale, marais Natura 2000) a hérité de l'adresse d'un lieu
# nommé. On ne garde qu'un marqueur au point — même défaut que les punaises empilées (V2-56b).
_ACT_DUP_DIST_M = 50


def _dedup_activity_positions(activities: list[dict]) -> None:
    """Anti-punaises empilées (V2-73e) : quand plusieurs activités résolvent au MÊME point
    (< 50 m), une seule garde le marqueur — celle dont le lieu est NOMMÉ (`place_name`
    explicite de la collecte, pas un nom dérivé de la phrase `where`) ; les autres retournent
    en liste SANS position. Déterministe (nommées d'abord, puis ordre d'origine) → idempotent
    (un re-passage garde le même gagnant, ne réanime jamais une évincée)."""
    placed = [a for a in activities if isinstance(a, dict)
              and a.get("lat") is not None and a.get("lon") is not None]
    order = sorted(range(len(placed)),
                   key=lambda i: (0 if (placed[i].get("place_name") or "").strip() else 1, i))
    kept: list[dict] = []
    for i in order:
        a = placed[i]
        if any(overpass.haversine_m(a["lat"], a["lon"], k["lat"], k["lon"])
               < _ACT_DUP_DIST_M for k in kept):
            a.pop("lat", None)
            a.pop("lon", None)                 # adresse empruntée → sans marqueur
            a.pop("geocode", None)             # V2-116 : plus de position, plus d'origine
        else:
            kept.append(a)


def _place_activities(activities: list[dict], harvested: list[dict], prop: dict,
                      origin: tuple, http_client: httpx.Client | None) -> int:
    """Pose `lat`/`lon` sur chaque activité plaçable (V2-73), en place. Renvoie le
    nombre placé. Idempotent : une activité déjà positionnée n'est pas re-géocodée.

    Le REPLI OSM par tag (V2-73d) est UN SEUL appel Overpass par secteur, mutualisé entre
    toutes les activités du lot (mission §3), et seulement s'il reste au moins un lieu nommé
    à placer — jamais quand tout est déjà positionné/diffus. Une passe anti-empilement
    (V2-73e) retire ensuite les marqueurs des activités qui ont emprunté l'adresse d'une autre."""
    to_place = [a for a in activities if isinstance(a, dict)
                and a.get("lat") is None and _activity_place(a)[0]]
    osm_places: list[dict] | None = None
    if to_place:
        osm_places = overpass.fetch_natural_places(origin[0], origin[1], http_client,
                                                   radius_m=int(_EDITORIAL_MAX_DIST_M))
    for a in activities:
        if not isinstance(a, dict):
            continue
        if a.get("lat") is not None and a.get("lon") is not None:
            continue
        fb: dict = {}
        res = _position_activity(a, harvested, prop, origin, http_client, osm_places, fb=fb)
        if res is not None:
            a["lat"], a["lon"], a["exact"] = res[0], res[1], bool(res[2])
            if fb.get("origin"):
                a["geocode"] = fb["origin"]    # V2-116 : origine de la position
            poi = res[3]
            # V2-73g : accroche à un POI moissonné → lien « voir dans le guide » (cohérence
            # interne). Le POI vit dans sa catégorie (ancre `#autour/{code}`).
            if poi and poi.get("category"):
                a["poi_cat"] = poi["category"]
    _dedup_activity_positions(activities)      # V2-73e : jamais deux marqueurs au même point
    return sum(1 for a in activities if isinstance(a, dict)
               and a.get("lat") is not None and a.get("lon") is not None)


def _backfill_activity_positions(conn, prop: dict, harvested: list[dict], origin: tuple,
                                 http_client: httpx.Client | None, job_id: str,
                                 summary: dict) -> None:
    """MISE À NIVEAU d'un fait 'activities' MÉMORISÉ d'avant V2-73 (V2-73b) : le fait
    existe (mutualisé par commune, l'étape web est sautée) mais ses entrées n'ont AUCUNE
    position → sans rattrapage, `map_data.activities` reste vide et aucune épingle
    n'apparaît (le cache masque le correctif). On exécute la SEULE passe de placement
    (cascade stricte V2-56b — aucun appel web/LLM, quasi gratuit) et on met à jour le
    fait ; les guides suivants du secteur en profitent immédiatement.

    Ne s'exécute QUE si le fait n'est pas déjà au schéma courant (`v` absent = jamais
    tenté). Un fait déjà versionné n'est jamais re-tenté → pas de re-géocodage indéfini
    des activités diffuses (les 16 circuits, une route vicinale)."""
    mem = _mem(conn, prop, origin)
    fact = mem.content(conn, claude_enrich.ACTIVITIES_FACT_TYPE)
    if not fact or fact.get("v") == claude_enrich.ACTIVITIES_SCHEMA_V:
        return  # absent, ou positions déjà tentées (schéma courant) → rien à faire
    acts = fact.get("activities") or []
    # V2-73g : à la montée de schéma, ré-évaluer les positions APPROXIMATIVES (issues d'un
    # géocodage, pas d'un POI apparié) — le matching s'est amélioré (accroche à la moisson,
    # 1,5 km plus juste). Une position EXACTE (POI apparié) est conservée telle quelle.
    for a in acts:
        if isinstance(a, dict) and a.get("lat") is not None and not a.get("exact"):
            a.pop("lat", None)
            a.pop("lon", None)
            a.pop("geocode", None)
    try:
        with conn.transaction():
            n_placed = _place_activities(acts, harvested, prop, origin, http_client)
            fact["v"] = claude_enrich.ACTIVITIES_SCHEMA_V
            mem.put(conn, claude_enrich.ACTIVITIES_FACT_TYPE, fact,
                    settings.anthropic_model)
            db.job_step(conn, job_id, "activities",
                        {"ok": True, "backfilled": True,
                         "activities": len(acts), "placed": n_placed,
                         **geocode_fallback.step_note("activities")})
        _progress(f"  ✓ activités : positions rattrapées "
                  f"({n_placed}/{len(acts)} sur la carte)")
    except Exception as exc:  # noqa: BLE001 — best-effort (le SAVEPOINT annule le rattrapage)
        log.warning("Rattrapage positions activités (%s) : %s", prop["city"], exc)
        db.job_step(conn, job_id, "activities",
                    {"ok": False, "backfill_error": overpass._short(str(exc))})
        conn.commit()


# Garde de cohérence du géocodage d'un lieu trouvé sur le web (V2-74b → V2-77e → V2-113).
#
# V2-74b mesurait depuis le CENTRE DE LA COMMUNE (2 km) ; V2-77e y ajoutait le LOGEMENT
# (10 km, Costa Adeje à 5,2 km de la mairie). V2-113 — LA DISTANCE AU LOGEMENT DÉCIDE,
# SEULE. Constat de production (La Zenia, 9/12) : la commune d'un guide de La Zenia est
# Orihuela, dont le centre géocodé (`q=Orihuela` → le CENTROÏDE de la limite
# administrative, 38.02756,-0.91310, réponse brute de Nominatim relevée le 9/12) est à
# ~20 km à vol d'oiseau et 30 km de route. Sept bureaux de tabac d'Orihuela-ville
# (03300), géocodés précisément dans la vieille ville, étaient REJETÉS (à 7 km de ce
# centroïde, à ~26 km du logement) puis tous REPLIÉS sur le centroïde : sept fiches au même
# point, à 30 km. « Proche du centre de la commune » ne dit rien d'utile quand la commune
# mesure 30 km ; seul le logement ancre le guide.
#   · rayon : `settings.web_place_max_home_m` (10 km par défaut, ex-`_LOCAL_PROPERTY_MAX_M`),
#     `max_home_m` (V2-89, boutiques de tabac régionales) prioritaire ;
#   · repli au centre de la commune : seulement si ce centre est à moins de
#     `settings.local_centre_fallback_max_home_m` (3 km) du logement — le logement est
#     DANS le village ; « au village » est alors vrai. Au-delà, une adresse non placée est
#     ABANDONNÉE.
_LEADING_NUMBER_RE = re.compile(r"^\s*\d+\s*(bis|ter|quater)?\s*[,]?\s*", re.IGNORECASE)


def _point_locality(prop: dict) -> str | None:
    """LOCALITÉ du point du guide quand elle diffère de la commune officielle (V2-113) :
    « La Zenia » pour le libellé « La Zenia, Orihuela ». None si inconnue ou confondue
    avec la commune (Bégadan, Adeje)."""
    label, commune = _label(prop), _commune_label(prop)
    first = (label or "").split(",")[0].strip()
    if not first or not commune:
        return None
    if geocode._norm_place(first) == geocode._norm_place(commune):
        return None
    return first


def _locality_street(addr: str, locality: str, city: str) -> str | None:
    """Rue d'une adresse qui SE DIT dans la localité du point (« Calle San Antonio La Zenia,
    12 ») débarrassée du nom de la localité et du numéro → « Calle San Antonio ». None si
    l'adresse ne nomme pas la localité (jamais de recherche d'une rue d'Orihuela-ville à
    La Zenia : une rue homonyme y poserait le lieu à tort). PUR."""
    loc_n = geocode._norm_place(locality)
    if not loc_n or loc_n not in geocode._norm_place(addr):
        return None
    street = geocode.split_address(addr, city).get("street") or ""
    pattern = r"\s+".join(re.escape(w) for w in locality.split())
    street = re.sub(pattern, " ", street, flags=re.IGNORECASE)
    street = geocode._strip_house_number(re.sub(r"\s+", " ", street).strip(" ,-"))
    street = re.sub(r"\s+", " ", street).strip(" ,-")
    if not street or geocode._norm_place(street) == loc_n or not re.search(r"[^\W\d]", street):
        return None
    return street


def _commune_center(prop: dict, http_client: httpx.Client | None) -> tuple:
    """Centre de la commune du logement (V2-74b) : géocodage du NOM de commune (centroïde).
    `(lat, lon)` ou (None, None).

    V2-96f : plus de repli sur la position du LOGEMENT. Ce repli posait un commerce « au
    centre de la commune » exactement sur le point du client (cercle d'approximation autour
    de son adresse) — et, dans une copie, sur le point d'un autre acheteur. Commune
    introuvable ⇒ aucun centre : la garde de cohérence s'appuie sur la proximité du
    logement seule, et un commerce non placé n'entre pas (règle « commune introuvable »).

    V2-113 : pour une grande commune, ce « centre » est le centroïde de sa LIMITE
    administrative (Orihuela : 38.02756,-0.91310, ni la ville ni la côte). Il ne sert plus
    qu'au repli d'un VILLAGE, quand il est à moins de
    `settings.local_centre_fallback_max_home_m` du logement."""
    try:
        geo = geocode.geocode(city=prop["city"], country_code=prop["country_code"],
                              client=http_client)
        return geo["lat"], geo["lon"]
    except geocode.GeocodeError:
        return None, None


def _place_web_address(commerce: dict, prop: dict, commune_center: tuple,
                       http_client: httpx.Client | None,
                       origin: tuple | None = None,
                       allow_centre_fallback: bool = True,
                       max_home_m: int | None = None,
                       fallback_pass: str | None = None,
                       fallback_allowed: bool = True,
                       fb: dict | None = None) -> tuple[tuple | None, str]:
    """Position d'un lieu trouvé sur le web, et le MOTIF quand il n'est pas placé (V2-113).

    Renvoie `((lat, lon, locality, approx), "placed")`, ou `(None, "far")` (une position a
    été trouvée, mais trop loin du LOGEMENT), ou `(None, "unplaced")` (aucune position).

    (1) l'adresse (avec numéro), (2) la RUE SEULE sans numéro de tête (numéros ruraux absents
    d'OSM) : une position PRÉCISE (rue/toit) est retenue à moins de `max_home_m` (sinon
    `settings.web_place_max_home_m`) du logement ; une position IMPRÉCISE, à moins de
    `web_place_max_home_m` ET strictement plus proche du logement que le centre de la commune
    (V2-77e, 2e tier), marquée approximative. (3) V2-113 — une adresse qui SE DIT dans la
    localité du point (« Calle San Antonio La Zenia, 12 ») et ne se résout pas dans la
    commune est cherchée UNE fois dans cette localité (recherche structurée, rue sans
    numéro). (4) repli au centre de la commune, marqué approximatif, SEULEMENT pour un
    village : `allow_centre_fallback` ET centre à moins de
    `settings.local_centre_fallback_max_home_m` du logement. Sans logement (`origin`
    None), rien n'est vérifiable : rien n'est placé.

    (5) V2-116 — SECOND RECOURS (`geocode_fallback`, pays de `CASAGUIDE_GEOCODE_FALLBACK`)
    quand rien de ce qui précède n'a placé l'adresse, centre de village compris : jamais
    à la place d'une position trouvée. Même rayon que la position précise (`max_home_m`,
    sinon `web_place_max_home_m`). `fallback_pass` = nom de la passe (compteurs) ;
    `fallback_allowed=False` = borne de géocodage atteinte ; `fb` reçoit `asked` (une
    requête est partie) et `origin` (trace à poser dans la fiche)."""
    addr = (commerce.get("place_address") or "").strip()
    cc, city = prop["country_code"], prop["city"]
    if origin is None:
        return None, "unplaced"
    home_max = max_home_m or settings.web_place_max_home_m
    web_max = settings.web_place_max_home_m
    d_centre = (overpass.haversine_m(origin[0], origin[1],
                                     commune_center[0], commune_center[1])
                if commune_center and commune_center[0] is not None else float("inf"))
    far = False

    def judge(geo: dict) -> tuple | None:
        nonlocal far
        d_geo = overpass.haversine_m(origin[0], origin[1], geo["lat"], geo["lon"])
        if geocode.is_precise_enough(geo.get("accuracy")):
            if d_geo <= home_max:
                return geo["lat"], geo["lon"], geo.get("locality"), False
            far = True
            return None
        # V2-77e, 2e tier — MIEUX QUE LE CENTRE-VILLE (Adeje : « Calle París 3 » géocode en
        # `city` à 0,6 km du logement, le centre est à 5,2 km) : imprécise mais proche,
        # marquée approximative (cercle + « position approximative », V2-73f).
        if d_geo <= web_max and d_geo < d_centre:
            return geo["lat"], geo["lon"], geo.get("locality"), True
        if d_geo > web_max:
            far = True
        return None

    candidates = [addr] if addr else []
    no_num = _LEADING_NUMBER_RE.sub("", addr).strip()
    if no_num and no_num != addr:
        candidates.append(no_num)                          # escalade : rue sans numéro
    for query in candidates:
        try:
            geo = geocode.geocode_place(query, city, cc, http_client)   # V2-79b
        except geocode.GeocodeError:
            continue
        pos = judge(geo)
        if pos is not None:
            return pos, "placed"
    # (3) V2-113 — la LOCALITÉ du point plutôt que la commune : UNE requête de plus.
    locality = _point_locality(prop)
    street = _locality_street(addr, locality, city) if (addr and locality) else None
    if street:
        try:
            geo = geocode.geocode(street=street, city=locality, country_code=cc,
                                  client=http_client, area_fallback=False)
        except geocode.GeocodeError:
            geo = None
        if geo is not None:
            pos = judge(geo)
            if pos is not None:
                return pos, "placed"
    # (4) Repli au centre de la commune : RÉSERVÉ au village (V2-74b/V2-77f/V2-113).
    if (allow_centre_fallback and commune_center and commune_center[0] is not None
            and d_centre <= settings.local_centre_fallback_max_home_m):
        return (commune_center[0], commune_center[1], city, True), "placed"
    # (5) V2-116 — second recours : l'adresse n'a AUCUNE position acceptable.
    if fallback_pass and addr:
        trace: dict = {}
        got = geocode_fallback.locate(addr, pass_name=fallback_pass, prop=prop,
                                      origin=origin, max_m=home_max, client=http_client,
                                      allowed=fallback_allowed, trace=trace)
        if fb is not None:
            fb["asked"] = bool(trace.get("asked"))
        if got is not None:
            if fb is not None:
                fb["origin"] = got["origin"]
            return (got["lat"], got["lon"], got["locality"], got["approx"]), "placed"
    # « trop loin » = une position a été TROUVÉE puis écartée pour sa distance au logement ;
    # une adresse que rien ne résout reste « sans position », même quand le centre de la
    # commune (refusé, trop loin) était disponible.
    return None, ("far" if far else "unplaced")


# V2-116 : passes du moteur commun qui ont droit au second recours de géocodage (la chicha,
# rubrique supprimée par défaut — V2-96 —, n'en fait pas partie).
_FALLBACK_WEB_STEPS = frozenset({"estancos", "tobacco_shops"})


def _geocode_local_commerce(commerce: dict, prop: dict, commune_center: tuple,
                            http_client: httpx.Client | None,
                            origin: tuple | None = None,
                            allow_centre_fallback: bool = True,
                            max_home_m: int | None = None,
                            why: list | None = None,
                            fallback_pass: str | None = None,
                            fallback_allowed: bool = True,
                            fb: dict | None = None) -> tuple | None:
    """Position d'un lieu trouvé sur le web : `(lat, lon, locality, approx)` ou None. Règle
    et motifs : `_place_web_address` (V2-113) ; `why` (liste) reçoit le motif (« placed »,
    « far », « unplaced ») pour le journal des passes. `allow_centre_fallback=False`
    (V2-77f) : le régime des passes web (estanco, chicha, boutiques de tabac) — jamais de
    repli au centre. Point d'appel UNIQUE des passes (et de leurs doublures de test)."""
    pos, reason = _place_web_address(commerce, prop, commune_center, http_client, origin,
                                     allow_centre_fallback, max_home_m,
                                     fallback_pass=fallback_pass,
                                     fallback_allowed=fallback_allowed, fb=fb)
    if why is not None:
        why.append(reason)
    return pos


# Anti-empilement des lieux web (V2-77c → V2-113) : jamais deux fiches d'une même catégorie
# à moins de `_ACT_DUP_DIST_M` l'une de l'autre dans un guide — fiches posées pendant le
# passage ET fiches DÉJÀ en base pour ce guide et cette catégorie.
def _stacked(lat: float, lon: float, posed: list[tuple[float, float]]) -> bool:
    return any(overpass.haversine_m(lat, lon, plat, plon) < _ACT_DUP_DIST_M
               for plat, plon in posed)


def _void_essentials(all_harvested: list[dict], wanted_codes: set,
                     origin: tuple, proximity_m: int,
                     country_code: str | None = None, *,
                     failed=(), in_base=()) -> list[str]:
    """Catégories ESSENTIELLES (V2-74) DEMANDÉES pour ce logement mais SANS aucun POI dans le
    rayon de proximité — le vide rural qui déclenche la découverte web des commerces de
    village. On ne considère QUE les catégories `wanted` (jamais inventer un besoin non prévu ;
    et une catégorie couverte, même par un seul commerce proche, n'est pas « vide »).

    V2-87 : l'éligibilité passe par `local_commerce_categories_for`, qui inclut désormais
    le tabac dans TOUS les pays — c'est l'absence locale qui compte, pas le monopole (V2-77
    le bornait aux pays à réseau licencié ; Nendaz, CH, restait sans tabac).

    V2-114 — une rubrique EN ÉCHEC n'est pas une rubrique VIDE : une catégorie de `failed`
    (moisson Overpass ou calcul des distances en échec pour ce passage) n'est jamais
    rendue — La Zenia, 17/10 : Overpass en 502 sur toutes les catégories, quatre rubriques
    lues « vides », 25 fiches web créées, puis la reprise a ramené six pharmacies de la
    carte. Et `in_base` (fiches NON rejetées déjà en base pour ce guide) couvre une
    rubrique comme la moisson du jour, dans le même rayon."""
    eligible = claude_enrich.local_commerce_categories_for(country_code)
    failed = set(failed or ())
    present = set()
    for p in [*all_harvested, *(in_base or ())]:
        cat = p.get("category")
        if (cat in eligible
                and p.get("lat") is not None and p.get("lon") is not None
                and overpass.haversine_m(origin[0], origin[1], p["lat"], p["lon"]) <= proximity_m):
            present.add(cat)
    return [c for c in eligible if c in wanted_codes and c not in present
            and c not in failed]


def _void_plan(conn, prop: dict, all_harvested: list[dict], wanted_codes: set,
               origin: tuple, failed, dense: bool) -> dict:
    """Besoin des commerces de village (V2-114), calculé UNE fois par la même règle pour
    l'appel anticipé (`_launch_local_commerces_ahead`) et l'étape 4g : rubriques vides
    (`_void_essentials`) + plancher vital (`_vital_void`), en écartant les catégories EN
    ÉCHEC de moisson et en comptant les fiches non rejetées DÉJÀ en base. Rend
    `{"void": [...], "vital": [...], "excluded_failed": [...]}` (listes triées) ;
    `excluded_failed` = catégories qui auraient été vides sans leur échec."""
    cc = prop.get("country_code")
    failed = set(failed or ())
    cats = [*claude_enrich.local_commerce_categories_for(cc), *_VITAL_CATEGORIES]
    in_base = (db.poi_positions(conn, prop["id"], cats, exclude_rejected=True)
               if prop.get("id") else [])
    radius = settings.local_commerce_proximity_m
    void = _void_essentials(all_harvested, wanted_codes, origin, radius, cc,
                            failed=failed, in_base=in_base)
    # Sans la règle d'échec : ce qui aurait été lu « vide » — pour le journal.
    naive = _void_essentials(all_harvested, wanted_codes, origin, radius, cc,
                             in_base=in_base)
    vital_all = _vital_void([*all_harvested, *in_base], wanted_codes, dense)
    vital = [c for c in vital_all if c not in failed]
    excluded = sorted((set(naive) | set(vital_all)) & failed)
    return {"void": sorted(set(void) | set(vital)), "vital": vital,
            "excluded_failed": excluded}



_VITAL_CATEGORIES = ("hospital", "pharmacy", "police")


def _vital_void(all_harvested: list[dict], wanted_codes: set, dense: bool) -> list[str]:
    """Catégories vitales à chercher sur le web (V2-80) : seulement en zone DENSE (en rural,
    l'hôpital lointain est la norme) et seulement si AUCUNE des trois catégories vitales n'a
    été moissonnée. Renvoie les catégories cherchables (hôpital, pharmacie) demandées. PURE."""
    if not dense:
        return []
    if any(p.get("category") in _VITAL_CATEGORIES for p in all_harvested):
        return []
    return [c for c in ("pharmacy", "hospital") if c in wanted_codes]


# ── V2-77b : estancos & bars à chicha — la FAUSSE PLÉNITUDE ──────────────────
#
# V2-74 traitait le VIDE (Bégadan : aucune pharmacie moissonnée). Ici le défaut est
# inverse et plus sournois : la catégorie est PLEINE et pourtant fausse. À Adeje, le
# tabac rendait « Radikas », « La Cava La Cubana », « Tobacco Deluxe » — pas un seul
# ESTANCO, le bureau licencié où l'on achète timbres et tickets. Le système croyait avoir
# trouvé. Ces deux passes se déclenchent donc MÊME QUAND OSM A RENDU QUELQUE CHOSE.
#
# Elles s'ACCROCHENT d'abord au lieu déjà moissonné (cascade V2-73g : poser une puce sur
# le bar connu vaut mieux qu'en créer un second), et ne CRÉENT que ce qui manque.

def _geocode_priority(items: list[dict], prop: dict) -> list[dict]:
    """Ordre de géocodage d'une liste mémorisée plus longue que le budget (V2-113). PUR,
    stable, sans réseau : d'abord les adresses qui nomment le CODE POSTAL du logement ou la
    LOCALITÉ de son point (indices textuels de proximité), puis l'ordre de la mémoire — les
    lieux de la dernière collecte d'abord (`sector.merge_items` met les frais en tête), dans
    l'ordre où le modèle les a rendus (du plus proche au plus éloigné de SON point). Aucune
    position n'est mémorisée par lieu : l'ordre de la mémoire est la seule information de
    proximité disponible sans changer sa structure."""
    marks = [geocode._norm_place(m) for m in (prop.get("postal_code"), _point_locality(prop))
             if m and geocode._norm_place(m)]

    def hinted(it: dict) -> bool:
        a = f" {geocode._norm_place(it.get('place_address'))} "
        return any(f" {m} " in a for m in marks)
    return sorted(items, key=lambda it: 0 if hinted(it) else 1)


def _web_marks_and_creates(conn, prop: dict, ai, job_id: str, summary: dict, http_client,
                           origin: tuple, *, fact_type: str, items_key: str, fetch,
                           max_age_days: int, category: str, subtype: str, meta_key: str,
                           harvested: list[dict], step_name: str,
                           require_address: bool, schema_v: int,
                           create_category: str | None = None,
                           refresh_sector: bool = False,
                           max_home_m: int | None = None,
                           fetch_kwargs: dict | None = None,
                           merge_min_v: int | None = None,
                           max_items: int | None = None,
                           max_geocode: int | None = None) -> None:
    """Moteur COMMUN des passes web V2-77b. Découverte web mutualisée par secteur — un appel
    par secteur, réutilisé par tous les guides — puis, pour chaque lieu prouvé :
    (1) APPARIEMENT contre les POI déjà moissonnés de la catégorie (`_activity_name_match`,
    souple, V2-73g) → on pose le sous-type sur la fiche existante ; (2) à défaut, CRÉATION
    d'un POI 'suggested' à l'adresse géocodée (placement `_place_web_address`, V2-113 : la
    distance au LOGEMENT décide, jamais de repli au centre). Un lieu sans jumeau ET sans
    adresse est simplement écarté. Best-effort (SAVEPOINT) : un échec n'annule ni la
    moisson ni le reste du job.

    V2-113 — bornes (estancos) : `merge_min_v` — un fait mémorisé d'une version ANTÉRIEURE
    n'est pas fusionné dans la collecte fraîche (sinon la centaine d'estancos de Barcelone
    revient par `merge_items`) ; `max_geocode` — au plus M adresses géocodées par guide
    (`_geocode_priority`) ; `max_items` — au plus N lieux par guide (qualifiés + créés +
    déjà créés par un passage précédent), les plus proches du logement d'abord."""
    cc, city = prop["country_code"], prop["city"]
    mem = _mem(conn, prop, origin)
    new_cat = create_category or category      # V2-77c : créer ailleurs qu'on apparie
    try:
        with conn.transaction():
            # MÉMOIRE DE SECTEUR (V2-78) : fraîcheur + version + fusion, une seule règle
            # pour toutes les passes (`enrich/sector.py`).
            dec = mem.decide(conn, fact_type, max_age_days=max_age_days,
                             schema_v=schema_v, refresh=refresh_sector)
            spent = 0.0
            merged_old = None
            if not dec.use:
                fresh, meta = _web_call(prop, step_name, fetch, _label(prop), cc, ai,
                                        **(fetch_kwargs or {}))
                # INVARIANT V2-78/V2-56c : la mémoire s'ENRICHIT, ne se VIDE pas — ce que
                # la collecte du jour n'a pas rendu survit (le web est capricieux).
                # V2-113 : SAUF le contenu d'une version antérieure à `merge_min_v` — une
                # demande changée de nature (bornée, à proximité) ne réhérite pas de ce que
                # l'ancienne demande avait ramassé ; la ligne retrouvée est RÉÉCRITE.
                old = dec.content or {}
                old_v = old.get("v") if isinstance(old.get("v"), int) else 0
                if merge_min_v is None or old_v >= merge_min_v:
                    merged_old = old.get(items_key)
                fresh[fact_type][items_key] = sector.merge_items(
                    merged_old, fresh[fact_type].get(items_key))
                mem.put_many(conn, fresh, settings.anthropic_model)
                db.record_costs(conn, prop["id"], job_id, "anthropic", step_name,
                                meta["attempts"])
                spent = meta["cost_cts"]
                summary["cost_cts"] += spent
            fact = mem.content(conn, fact_type) or {}
            found = fact.get(items_key) or []
            # BRUT rendu par le web, mémorisé dans le fait (il survit à la mutualisation) :
            # « 0 retenu sur 7 rendus » et « 0 rendu » appellent des correctifs OPPOSÉS.
            raw_count = fact.get("raw")
            if not isinstance(raw_count, int):
                raw_count = len(found)          # faits d'avant V2-77c : brut inconnu
            # Cibles d'appariement : les POI de CETTE catégorie déjà moissonnés.
            pool = [h for h in harvested
                    if h.get("category") in (category, create_category)]
            commune_center = None
            marked = created = skipped = stacked = far = capped = budget = geocoded = 0
            # V2-77c — ANTI-PUNAISES EMPILÉES (picks éditoriaux V2-56b, activités V2-73e,
            # lieux web). Recette Adeje : trois établissements DISTINCTS au MÊME point (repli
            # au centre de la commune). Un second lieu à moins de `_ACT_DUP_DIST_M` n'est PAS
            # créé. V2-113 : le garde tient compte des fiches DÉJÀ EN BASE pour ce guide et
            # cette catégorie, pas seulement de celles posées pendant le passage.
            # (`pois.geom` est NOT NULL : un POI sans position n'est pas représentable —
            # l'abandon est la seule issue honnête, et de loin préférable à un faux point.)
            in_base = db.poi_positions(conn, prop["id"], [new_cat]) if prop.get("id") else []
            posed: list[tuple[float, float]] = [(r["lat"], r["lon"]) for r in in_base]
            base_pos = {r["source_ref"]: (r["lat"], r["lon"]) for r in in_base
                        if r.get("source_ref")}

            def home_d(lat, lon) -> float:
                if origin is None or lat is None or lon is None:
                    return float("inf")
                return overpass.haversine_m(origin[0], origin[1], lat, lon)
            # Décisions d'abord, écritures ensuite : le plafond `max_items` choisit les plus
            # proches parmi TOUS les candidats (qualifiés, créés, déjà en base).
            plan: list[tuple] = []          # (distance, nature, item, cible)
            items = _geocode_priority(found, prop) if max_geocode is not None else found
            for item in items:
                name = (item.get("name") or "").strip()
                if not name:
                    continue
                twin = _activity_name_match(name, pool)
                if twin is not None:
                    # (1) Le lieu EXISTE déjà : on le qualifie, on ne le double pas.
                    plan.append((home_d(twin.get("lat"), twin.get("lon")), "mark", item, twin))
                    continue
                addr = (item.get("place_address") or "").strip()
                if not addr:
                    skipped += 1     # sans jumeau NI adresse → rien à placer
                    continue
                ref = f"claude:{step_name}:" + _slug(name)
                if db.poi_source_ref_exists(conn, prop["id"], ref):
                    # Déjà créé par un passage précédent : occupe une place du plafond.
                    plat, plon = base_pos.get(ref, (None, None))
                    plan.append((home_d(plat, plon), "existing", item, None))
                    continue
                if max_geocode is not None and geocoded >= max_geocode:
                    budget += 1      # budget de géocodage épuisé pour ce guide
                    continue
                if commune_center is None:
                    commune_center = _commune_center(prop, http_client)
                geocoded += 1
                why: list[str] = []
                fb: dict = {}
                geo = _geocode_local_commerce(
                    {"place_address": addr}, prop, commune_center, http_client, origin,
                    allow_centre_fallback=False, max_home_m=max_home_m, why=why,
                    fallback_pass=(step_name if step_name in _FALLBACK_WEB_STEPS
                                   else None),
                    fallback_allowed=max_geocode is None or geocoded < max_geocode, fb=fb)
                if fb.get("asked"):
                    geocoded += 1      # V2-116 : la borne compte aussi le second recours
                if geo is None:
                    if why[-1:] == ["far"]:
                        far += 1
                    else:
                        skipped += 1
                    continue
                lat, lon, locality, approx = geo
                if _stacked(lat, lon, posed):
                    stacked += 1
                    continue                   # empilé sur un lieu déjà posé → abandonné
                posed.append((lat, lon))
                poi = {"name": name, "category": new_cat, "lat": lat, "lon": lon,
                       "address": addr, "phone": item.get("phone"),
                       "website": item.get("website"),
                       "locality": locality or city, "subtype": subtype, "source_ref": ref,
                       "completion_meta": {meta_key: {"source_url": item.get("source_url"),
                                                      "verified_on": item.get("verified_on"),
                                                      "approx": approx},
                                           **({"_geocode": fb["origin"]}
                                              if fb.get("origin") else {})}}
                plan.append((home_d(lat, lon), "create", item, poi))
            keep = set(range(len(plan)))
            if max_items is not None and len(plan) > max_items:
                order = sorted(range(len(plan)), key=lambda i: (plan[i][0], i))
                keep = set(order[:max_items])
                capped = len(plan) - max_items
            for i, (_d, kind, item, target) in enumerate(plan):
                if i not in keep:
                    continue
                if kind == "mark":
                    proof = {"source_url": item.get("source_url"),
                             "verified_on": item.get("verified_on")}
                    marked += db.set_poi_subtype_by_name(
                        conn, prop["id"], category, target["name"], subtype, meta_key,
                        proof, fill={"phone": item.get("phone"),
                                     "website": item.get("website")})
                elif kind == "create":
                    _distances(origin, [target], client=http_client)
                    created += db.insert_local_commerce_poi(conn, prop["id"], target)
            # V2-77c point 3 — DIAGNOSTIC : le BRUT (ce que le web a rendu) distingué du
            # RETENU (« preuve ou rien »), puis le devenir de chaque retenu. V2-113 : écartées
            # sans position / empilées / trop loin du logement, plafond et budget.
            note = {"raw": raw_count, "kept": len(found),
                    "dropped_unproven": max(raw_count - len(found), 0),
                    "marked": marked, "created": created,
                    "skipped_no_place": skipped, "skipped_stacked": stacked,
                    "skipped_far": far}
            if not dec.use and merge_min_v is not None:
                note["merged_memory"] = merged_old is not None
            if max_items is not None:
                note.update({"max_items": max_items, "skipped_capped": capped})
            if max_geocode is not None:
                note.update({"max_geocode": max_geocode, "geocoded": geocoded,
                             "skipped_geocode_budget": budget})
            db.job_step(conn, job_id, step_name,
                        {"ok": True, **dec.step_note(spent if not dec.use else None),
                         **mem.note(fact_type), **note,
                         **geocode_fallback.step_note(step_name)})
        _progress(f"  ✓ {step_name} : {raw_count} rendu(s) par le web, {len(found)} "
                  f"retenu(s) — {marked} qualifiée(s), {created} créée(s), "
                  f"{stacked} empilée(s), {far} trop loin, {skipped} sans position "
                  f"écartée(s)" + (f", {capped} au-delà du plafond" if capped else "")
                  + (f", {budget} non géocodée(s) (budget)" if budget else "")
                  + geocode_fallback.progress_text(step_name))
    except Exception as exc:  # noqa: BLE001 — best-effort, le job continue
        log.warning("Passe %s en échec (%s) : %s", step_name, city, exc, exc_info=True)
        # Coût des essais APRÈS le rollback du SAVEPOINT (V2-07 3bis) : l'argent est
        # dépensé à la réponse, pas au succès.
        summary["cost_cts"] += _record_failed_call_cost(conn, prop["id"], job_id,
                                                        step_name, exc)
        db.job_step(conn, job_id, step_name,
                    {"ok": False, "error": overpass._short(str(exc))})
        conn.commit()
        _progress(f"  ⚠ {step_name} non résolus : {overpass._short(str(exc))}")


def _distinct_commune(prop: dict) -> str | None:
    """Commune officielle du lieu quand elle est connue ET distincte du libellé du point
    (La Zenia → « Orihuela » ; Bégadan → None). Partagée par les demandes bornées."""
    commune = _commune_label(prop)
    label = _label(prop)
    if not commune or geocode._norm_place(commune) == geocode._norm_place(label):
        return None
    return commune


def _estanco_kwargs(prop: dict) -> dict:
    """Arguments nommés de `fetch_estancos` (V2-113) — les MÊMES pour l'appel anticipé
    (`_launch_web_ahead`) et l'appel de l'étape : la clé d'un appel anticipé compare les
    arguments, une différence ferait payer deux fois. Commune officielle quand elle est
    connue (et distincte du libellé), nombre maximal."""
    return {"commune": _distinct_commune(prop), "max_items": settings.estanco_max_items}


def _local_commerce_kwargs(prop: dict) -> dict:
    """Arguments nommés de `fetch_local_commerces` (V2-114) — les MÊMES pour l'appel
    anticipé (`_launch_local_commerces_ahead`) et l'étape 4g (sinon payée deux fois) :
    langue, commune officielle quand elle est distincte du libellé, nombre maximal par
    catégorie."""
    return {"lang": prop.get("default_lang") or "fr", "commune": _distinct_commune(prop),
            "max_per_cat": settings.local_commerce_max_per_cat}


def _discover_estancos(conn, prop, ai, job_id, summary, http_client, origin,
                       harvested: list[dict], refresh_sector: bool = False) -> None:
    """Estancos les plus PROCHES du lieu du guide (V2-77b, bornés V2-113) — UNIQUEMENT dans
    les pays à réseau licencié, donc recensé (`TOBACCO_LICENSED_COUNTRIES`). Ailleurs, aucun
    appel : il n'y a pas d'annuaire d'estancos aux Pays-Bas. Se déclenche même si la
    catégorie tabac est PLEINE. V2-113 : demande bornée à `estanco_max_items`, au plus
    autant d'estancos par guide, au plus `estanco_max_geocode` géocodages ; un fait de
    version antérieure n'est pas fusionné."""
    if (prop.get("country_code") or "").upper() not in claude_enrich.TOBACCO_LICENSED_COUNTRIES:
        return
    _web_marks_and_creates(
        conn, prop, ai, job_id, summary, http_client, origin,
        fact_type=claude_enrich.ESTANCO_FACT_TYPE, items_key="estancos",
        fetch=claude_enrich.fetch_estancos,
        max_age_days=settings.estanco_max_age_days,
        category="tobacco", subtype="estanco", meta_key="_estanco",
        harvested=harvested, step_name="estancos", require_address=True,
        schema_v=claude_enrich.ESTANCO_SCHEMA_V, refresh_sector=refresh_sector,
        fetch_kwargs=_estanco_kwargs(prop), merge_min_v=claude_enrich.ESTANCO_SCHEMA_V,
        max_items=settings.estanco_max_items, max_geocode=settings.estanco_max_geocode)


def _discover_tobacco_shops(conn, prop, ai, job_id, summary, http_client, origin,
                            harvested: list[dict], refresh_sector: bool = False) -> None:
    """Boutiques de tabac SPÉCIALISÉES (V2-89) — passe web RÉGIONALE, seulement quand OSM
    n'en connaît AUCUNE dans le rayon de la rubrique (le « local manque ») : La Bouffarde
    (Sion) pour Nendaz. Aucune garde pays : une cave à cigares existe partout. Position
    acceptée jusqu'à `tobacco_shop_radius_m` du logement (destination, pas dépannage)."""
    if any(h.get("category") == "tobacco_shop" for h in harvested):
        return
    _web_marks_and_creates(
        conn, prop, ai, job_id, summary, http_client, origin,
        fact_type=claude_enrich.TOBACCO_SHOP_FACT_TYPE, items_key="shops",
        fetch=claude_enrich.fetch_tobacco_shops,
        max_age_days=settings.tobacco_shop_max_age_days,
        category="tobacco_shop", subtype=None, meta_key="_tobacco_shop",
        harvested=harvested, step_name="tobacco_shops", require_address=True,
        schema_v=claude_enrich.TOBACCO_SHOP_SCHEMA_V, refresh_sector=refresh_sector,
        max_home_m=settings.tobacco_shop_radius_m)


def _discover_shisha_bars(conn, prop, ai, job_id, summary, http_client, origin,
                          harvested: list[dict], refresh_sector: bool = False) -> None:
    """Bars à CHICHA de la commune (V2-77b/V2-77c). Aucune garde pays : un shisha lounge
    existe partout où il y a du tourisme.

    DEUX DEVENIRS, et c'est voulu (V2-77c) : un lieu que le web nomme ET qu'OSM connaît
    DÉJÀ COMME BAR est un bar qui fait AUSSI la chicha — il reste dans « bar » avec sa puce
    (cas MIXTE, `match_category='bar'`). Un lieu inconnu de la moisson entre dans la
    rubrique DÉDIÉE `shisha` (`create_category`) : c'est la création qui encombrait « bar »
    à Adeje (3 shisha bars sur 6 places). La puce ne sert donc plus que le mixte."""
    _web_marks_and_creates(
        conn, prop, ai, job_id, summary, http_client, origin,
        fact_type=claude_enrich.SHISHA_FACT_TYPE, items_key="bars",
        fetch=claude_enrich.fetch_shisha_bars,
        max_age_days=settings.shisha_max_age_days,
        category="bar", subtype="shisha", meta_key="_shisha",
        harvested=harvested, step_name="shisha_bars", require_address=False,
        schema_v=claude_enrich.SHISHA_SCHEMA_V, create_category="shisha",
        refresh_sector=refresh_sector)



def _discover_and_materialize_local_commerces(conn, prop: dict, ai, job_id: str,
                                              summary: dict, http_client, void_codes: list[str],
                                              origin: tuple,
                                              refresh_sector: bool = False,
                                              excluded_failed=()) -> None:
    """Commerces & services ESSENTIELS de village (V2-74) : découverte web MUTUALISÉE par
    commune (cache area_facts, fenêtre propre) PUIS matérialisation en POI 'suggested' par
    logement, UNIQUEMENT pour les catégories VIDES localement (OSM couvre déjà les autres).
    Adresse géocodée STRICTEMENT (cascade V2-56b — jamais un centroïde) ; sans position fiable,
    le commerce n'entre pas. Idempotent (source_ref). Best-effort (SAVEPOINT). `locality` =
    commune → honnêteté de la distance (V2-38). Le juge (guest) publie derrière.

    V2-114 — bornes : la demande vise les `local_commerce_max_per_cat` plus PROCHES du lieu
    par catégorie (`_local_commerce_kwargs`) ; un fait mémorisé d'une version ANTÉRIEURE à
    `LOCAL_COMMERCE_SCHEMA_V` n'est pas fusionné (les commerces d'Orihuela-ville ne
    reviennent pas) ; au plus `local_commerce_max_geocode` adresses géocodées par guide
    (ordre `_geocode_priority`) ; au plus N fiches par catégorie et par guide (créées + déjà
    créées par un passage précédent), les plus proches du logement. `excluded_failed` :
    rubriques écartées du vide parce qu'en échec de moisson (journal seulement)."""
    cc, city = prop["country_code"], prop["city"]
    mem = _mem(conn, prop, origin)
    ft = claude_enrich.LOCAL_COMMERCE_FACT_TYPE
    merge_min_v = claude_enrich.LOCAL_COMMERCE_SCHEMA_V
    max_n = settings.local_commerce_max_per_cat
    max_geo = settings.local_commerce_max_geocode
    try:
        with conn.transaction():
            dec = mem.decide(
                conn, ft, max_age_days=settings.local_commerce_max_age_days,
                schema_v=claude_enrich.LOCAL_COMMERCE_SCHEMA_V, refresh=refresh_sector)
            spent = 0.0
            merged_old = None
            if not dec.use:
                fact, meta = _web_call(
                    prop, ft, claude_enrich.fetch_local_commerces,
                    _label(prop), cc, ai, **_local_commerce_kwargs(prop))
                # V2-78 : la mémoire s'ENRICHIT — SAUF le contenu d'une version antérieure
                # (V2-114, comme les estancos V2-113) : une demande changée de nature
                # (bornée, à proximité) ne réhérite pas de ce que l'ancienne avait ramassé.
                old = dec.content or {}
                old_v = old.get("v") if isinstance(old.get("v"), int) else 0
                if old_v >= merge_min_v:
                    merged_old = old.get("commerces")
                fact[ft]["commerces"] = sector.merge_items(
                    merged_old, fact[ft].get("commerces"))
                mem.put_many(conn, fact, settings.anthropic_model)
                db.record_costs(conn, prop["id"], job_id, "anthropic",
                                "local_commerces", meta["attempts"])
                spent = meta["cost_cts"]
                summary["cost_cts"] += spent
            fact = mem.content(conn, ft) or {}
            discovered = fact.get("commerces") or []
            commune_center = _commune_center(prop, http_client)   # V2-74b : garde de cohérence
            created = skipped_pos = skipped_far = skipped_stacked = 0
            capped = budget = geocoded = 0
            # V2-113 — JAMAIS DEUX FICHES AU MÊME POINT (constat La Zenia : sept tabacs au
            # même centroïde). Le garde des 50 m (`_ACT_DUP_DIST_M`) s'applique aussi ici,
            # par catégorie, contre les fiches DÉJÀ EN BASE pour ce guide et contre celles
            # posées pendant le passage. Le repli au centre d'un village reste permis UNE fois
            # par catégorie : une seconde adresse non résolue s'y empilerait → écartée.
            wanted_cats = sorted({c.get("category") for c in discovered
                                  if c.get("category") in void_codes})
            posed: dict[str, list[tuple[float, float]]] = {c: [] for c in wanted_cats}
            base_pos: dict[str, tuple[float, float]] = {}
            for r in db.poi_positions(conn, prop["id"], wanted_cats):
                posed.setdefault(r["category"], []).append((r["lat"], r["lon"]))
                if r.get("source_ref"):
                    base_pos[r["source_ref"]] = (r["lat"], r["lon"])

            def home_d(lat, lon) -> float:
                if origin is None or lat is None or lon is None:
                    return float("inf")
                return overpass.haversine_m(origin[0], origin[1], lat, lon)
            # Décisions d'abord, écritures ensuite (V2-114) : le plafond par catégorie
            # choisit les plus proches du logement parmi les créations du passage ET les
            # fiches déjà créées par un passage précédent (qui ne sont jamais supprimées).
            plan: dict[str, list[tuple]] = {}          # cat → [(distance, nature, poi)]
            candidates = [c for c in discovered if c.get("category") in void_codes]
            for c in _geocode_priority(candidates, prop):
                cat = c.get("category")
                ref = "claude:local:" + cat + ":" + _slug(c["name"])
                if db.poi_source_ref_exists(conn, prop["id"], ref):
                    # Déjà matérialisé (idempotent, pas de géocodage) : occupe une place.
                    plat, plon = base_pos.get(ref, (None, None))
                    plan.setdefault(cat, []).append((home_d(plat, plon), "existing", None))
                    continue
                if geocoded >= max_geo:
                    budget += 1                # borne de géocodage atteinte pour ce guide
                    continue
                geocoded += 1
                # V2-74b/V2-113 : la distance au logement décide ; repli au centre réservé
                # au village (centre à moins de `local_centre_fallback_max_home_m`).
                why: list[str] = []
                fb: dict = {}
                geo = _geocode_local_commerce(c, prop, commune_center, http_client, origin,
                                              why=why, fallback_pass="local_commerces",
                                              fallback_allowed=geocoded < max_geo, fb=fb)
                if fb.get("asked"):
                    geocoded += 1      # V2-116 : la borne compte aussi le second recours
                if geo is None:
                    if why[-1:] == ["far"]:
                        skipped_far += 1       # trouvé, mais trop loin du logement
                    else:
                        skipped_pos += 1       # aucune position
                    continue
                lat, lon, locality, approx = geo
                if _stacked(lat, lon, posed.setdefault(cat, [])):
                    skipped_stacked += 1
                    continue                   # empilé sur une fiche de la même catégorie
                posed[cat].append((lat, lon))
                poi = {"name": c["name"], "category": cat, "lat": lat, "lon": lon,
                       "address": c.get("place_address"), "phone": c.get("phone"),
                       "locality": locality or city, "source_ref": ref,
                       "completion_meta": {"_local": {"source_url": c.get("source_url"),
                                                      "verified_on": c.get("verified_on"),
                                                      "approx": approx},
                                           **({"_geocode": fb["origin"]}
                                              if fb.get("origin") else {})}}
                plan.setdefault(cat, []).append((home_d(lat, lon), "create", poi))
            for cat in sorted(plan):
                lst = plan[cat]
                order = sorted(range(len(lst)), key=lambda i: (lst[i][0], i))
                keep = set(order[:max_n])
                capped += len(lst) - len(keep)
                for i, (_d, kind, poi) in enumerate(lst):
                    if i in keep and kind == "create":
                        _distances(origin, [poi], client=http_client)
                        created += db.insert_local_commerce_poi(conn, prop["id"], poi)
            summary["local_commerces_created"] += created
            note = {"void": sorted(void_codes), "excluded_failed": sorted(excluded_failed),
                    "discovered": len(discovered),
                    "created": created, "skipped_position": skipped_pos,
                    "skipped_far": skipped_far, "skipped_stacked": skipped_stacked,
                    "max_per_cat": max_n, "skipped_capped": capped,
                    "max_geocode": max_geo, "geocoded": geocoded,
                    "skipped_geocode_budget": budget,
                    **geocode_fallback.step_note("local_commerces")}
            if not dec.use:
                note["merged_memory"] = merged_old is not None
            db.job_step(conn, job_id, "local_commerces",
                        {"ok": True, **dec.step_note(spent if not dec.use else None),
                         **mem.note(ft), **note})
        _progress(f"  ✓ commerces de village : {created} créé(s), {skipped_pos} sans "
                  f"position, {skipped_stacked} empilé(s), {skipped_far} trop loin écarté(s)"
                  + (f", {capped} au-delà du plafond" if capped else "")
                  + (f", {budget} non géocodé(s) (borne)" if budget else "")
                  + geocode_fallback.progress_text("local_commerces")
                  + f" (catégories vides : {', '.join(sorted(void_codes))}"
                  + (f" ; exclues car en échec : {', '.join(sorted(excluded_failed))}"
                     if excluded_failed else "") + ")")
    except Exception as exc:  # noqa: BLE001 — best-effort (web/parse)
        log.warning("Commerces de village (%s) non résolus : %s", city, exc)
        c = _record_failed_call_cost(conn, prop["id"], job_id, "local_commerces", exc)
        summary["cost_cts"] += c
        db.job_step(conn, job_id, "local_commerces",
                    {"ok": False, "error": overpass._short(str(exc)), "cost_cts": round(c, 2),
                     "void": sorted(void_codes), "excluded_failed": sorted(excluded_failed)})
        conn.commit()
        _progress(f"  ⚠ commerces de village non résolus : {overpass._short(str(exc))}")


def _memorize_fresh_picks(conn, prop: dict, code: str, pois: list[dict],
                          ovt: list[dict] | None, raw_picks: list[dict],
                          origin: tuple, http_client: httpx.Client | None,
                          city_norm: str, pool: list[dict] | None = None, *,
                          sector_fact_id: str) -> int:
    """Positionne les picks FRAIS du run et les MÉMORISE pour le secteur (V2-56c) :
    chaque run enrichit la mémoire commune. Un pick non positionnable TOMBE (jamais un
    centroïde). Renvoie le nombre écarté (sans position)."""
    skipped = 0
    for pk in raw_picks:
        pos = _position_pick(pk, pois, ovt, prop, origin, http_client, pool)
        if pos is None:
            skipped += 1
            log.warning("Pick réputé « %s » sauté : position non fiable (%s)",
                        pk["name"], pk.get("address"))
            continue
        lat, lon, locality, base_phone, base_web, base_local = pos
        # Nom local (V2-66b cas a) : celui de la fiche OSM appariée d'abord (vrai nom OSM),
        # sinon celui fourni par la recherche web (le modèle connaît 銀座 久兵衛).
        name_local = base_local or (pk.get("name_local") or None)
        # V2-98 : un nom local n'entre en mémoire que dans l'écriture du pays.
        if name_local and not content_rules.local_name_allowed(name_local,
                                                               prop.get("country_code")):
            name_local = None
        db.upsert_editorial_pick(
            conn, sector_fact_id=sector_fact_id, country_code=prop["country_code"],
            city=_mem(conn, prop).place["commune"] or prop.get("city") or "",
            city_norm=city_norm, name=pk["name"], name_norm=dedup._norm(pk["name"]),
            category=code, reason=pk.get("reason"), source_url=pk.get("source_url"),
            verified_on=pk.get("verified_on"), lat=lat, lon=lon, locality=locality,
            phone=pk.get("phone") or base_phone,
            website=pk.get("website") or base_web, name_local=name_local)
    return skipped


def _merge_sector_picks(pois: list[dict], memory: list[dict], origin: tuple,
                        http_client: httpx.Client | None, *, preferred_m: int,
                        hard_cap: int | None,
                        country_code: str | None = None) -> tuple[list[dict], int]:
    """Fusionne l'UNION mémorisée du secteur (V2-56c) dans le guide : chaque pick est
    DÉJÀ positionné (mémoire). Apparié par nom à l'OSM courant → MARQUE la fiche (pas
    de doublon) ; sinon entre comme sa propre fiche à sa position mémorisée. Distances
    relatives à CE logement + cap de distance famille F. Renvoie `(pois, n_placés)`."""
    matched = 0
    new_pois: list[dict] = []
    for mp in memory:
        m = _name_match(mp["name"], pois)
        if m is not None:
            _mark_editorial(m, mp, "sector_memory", country_code)
            _fill_editorial_contacts(m, mp)
            matched += 1
            continue
        new_pois.append(_build_editorial_poi(
            mp, mp["category"], mp["lat"], mp["lon"], mp.get("locality"),
            origin, "sector_memory", country_code))
    if new_pois:
        try:
            _distances(origin, new_pois, client=http_client)
        except Exception as exc:  # noqa: BLE001 — les distances ne bloquent pas
            log.warning("Distances picks éditoriaux non calculées : %s", exc)
        new_pois, _dropped = overpass.apply_drive_cap(new_pois, preferred_m, hard_cap)
    pois.extend(new_pois)
    return pois, matched + len(new_pois)


def _cap_guest_sorties(pois: list[dict], target: int) -> list[dict]:
    """Cape une catégorie « sorties » d'un guide voyageur (V2-56) à `target` en
    GARANTISSANT les picks éditoriaux (les réputés), puis en complétant par les plus
    proches. Ne jette jamais un réputé (le cap ne descend pas sous leur nombre)."""
    def _is_ed(p: dict) -> bool:
        return bool((p.get("completion_meta") or {}).get("_editorial"))
    ed = [p for p in pois if _is_ed(p)]
    rest = sorted((p for p in pois if not _is_ed(p)), key=dedup._travel)
    return ed + rest[:max(0, target - len(ed))]


def _fill_market_twin(conn, twin: dict, mk: dict) -> None:
    """Un marché web qui DOUBLE un marché existant ne crée rien : il COMPLÈTE le survivant
    (jour, précision horaire) là où il manque — le survivant garde ce qu'il a (V2-90)."""
    if twin.get("id") is not None:
        db.fill_market_poi(conn, twin["id"], weekday=mk.get("weekday"),
                           weekday_note=mk.get("weekday_note"))


def _normalize_market_pois(conn, property_id: str, prop: dict,
                           http_client: httpx.Client | None) -> None:
    """Complète les POI `market` du logement (V2-90), sans rien écraser : (1) le JOUR, lu
    dans des horaires OSM qui n'en nomment qu'un (`single_weekday_from_hours`) ; (2) la
    COMMUNE, par géocodage INVERSE du point (file Nominatim partagée, V2-79b) — les marchés
    web et OSM n'en portaient pas, et « Marché hebdomadaire » (Martigny, 40 min) s'affichait
    sans dire où. Best-effort : un géocodage raté laisse simplement la commune vide."""
    for m in db.existing_market_pois(conn, property_id):
        wd = (claude_enrich.single_weekday_from_hours(m.get("opening_hours"))
              if m.get("weekday") is None else None)
        loc = None
        if not m.get("locality") and m.get("lat") is not None:
            try:
                addr = geocode.reverse(m["lat"], m["lon"], prop.get("country_code"),
                                       client=http_client) or {}
                loc = (addr.get("city") or addr.get("town") or addr.get("village")
                       or addr.get("municipality"))
            except Exception:  # noqa: BLE001 — la commune est un plus, jamais bloquant
                log.info("Commune du marché « %s » introuvable", m.get("name"), exc_info=True)
        if wd or loc:
            db.fill_market_poi(conn, m["id"], weekday=wd, locality=loc)


def _resolve_market_position(market: dict, prop: dict,
                             http_client: httpx.Client | None,
                             fb: dict | None = None
                             ) -> tuple[float | None, float | None]:
    """Position FIABLE d'un marché (V2-07 volet 3) — sinon (None, None) et l'appelant
    saute + journalise. Règle de précision : (1) coordonnées de la SOURCE si
    plausibles (à ≤ MARKET_MAX_DIST_M du logement — garde-fou anti-hallucination) ;
    (2) sinon géocodage de l'adresse par le module existant, accepté SEULEMENT si la
    précision N'EST PAS « city » (jamais de marqueur au niveau ville — un marché mal
    placé est pire qu'absent) et reste dans le rayon plausible. (3) V2-116 — sans
    position acceptable, SECOND RECOURS (`geocode_fallback`) dans le même rayon ; `fb`
    reçoit la trace d'origine (`origin`) à poser dans la fiche."""
    plat, plon = prop["lat"], prop["lon"]
    lat, lon = market.get("lat"), market.get("lon")
    if lat is not None and lon is not None:
        if overpass.haversine_m(plat, plon, lat, lon) <= claude_enrich.MARKET_MAX_DIST_M:
            return lat, lon
        log.warning("Marché « %s » : coordonnées de source aberrantes (%.4f,%.4f) — "
                    "repli géocodage", market.get("name"), lat, lon)
    addr = (market.get("address") or "").strip()
    if addr:
        try:
            geo = geocode.geocode_place(addr, prop["city"], prop["country_code"],
                                        http_client)
        except geocode.GeocodeError:
            geo = None
        if (geo is not None and geo["accuracy"] != "city"
                and overpass.haversine_m(plat, plon, geo["lat"], geo["lon"])
                <= claude_enrich.MARKET_MAX_DIST_M):
            return geo["lat"], geo["lon"]
        got = geocode_fallback.locate(addr, pass_name="markets", prop=prop,
                                      origin=(plat, plon),
                                      max_m=claude_enrich.MARKET_MAX_DIST_M,
                                      client=http_client)
        if got is not None:
            if fb is not None:
                fb["origin"] = got["origin"]
            return got["lat"], got["lon"]
    return None, None


def _default_overture_fetch(lat: float, lon: float, radius_m: int
                            ) -> tuple[list[dict], dict]:
    """Fetcher Overture de PRODUCTION : cache de zone LOCAL d'abord, S3 sinon (V2-84).
    Renvoie `(lieux, trace)`. Injectable via le paramètre `overture_fetch` de `run` (les
    fetchers de test rendent une simple liste : accepté, sans trace)."""
    return overture.fetch_places_traced(lat, lon, radius_m,
                                        release=settings.overture_release)


def _overture_source_note(trace: dict | None) -> str:
    """Libellé humain de la provenance Overture (V2-84) : « cache local (zone X, release Y,
    âge N j) » ou « lecture S3 (release Y) »."""
    if not trace:
        return ""
    if trace.get("source") == "cache":
        age = trace.get("age_days")
        return (f"cache local (zone {trace.get('zone')}, release {trace.get('release')}, "
                f"âge {age if age is not None else '?'} j)")
    return f"lecture S3 (release {trace.get('release')})"



# ── V2-118 : liens morts (`enrich/dead_links.py`) ─────────────────────────────
# Trois points d'accroche, tous sans effet à `CASAGUIDE_DEAD_LINKS=0` (aucun essai,
# aucune étape) : `_dead_links_start` à la fin de la moisson (les premiers essais partent
# en arrière-plan pendant les passes web), `_dead_links_feed` après la complétion 4c et
# avant le juge (les sites ajoutés depuis partent pendant le juge), `_dead_links_finish`
# avant la publication (seconds essais des morts, retrait tracé, étape `dead_links`).
# Jamais bloquant pour le guide : une panne du contrôle est notée, rien n'est retiré.

def _dead_links_start(conn, prop: dict) -> None:
    if not settings.dead_links_enabled:
        return
    try:
        prop["_dead_links"] = dead_links.from_settings(settings)
        prop["_dead_links_t0"] = time.monotonic()
        _dead_links_feed(conn, prop)
    except Exception as exc:  # noqa: BLE001 — le contrôle ne casse jamais un guide
        log.warning("Liens morts : contrôle non lancé (%s)", exc)
        chk = prop.pop("_dead_links", None)
        if chk is not None:
            chk.close()


def _dead_links_feed(conn, prop: dict) -> None:
    chk = prop.get("_dead_links")
    if chk is None:
        return
    try:
        test, _h, _r = dead_links.candidates(conn, prop["id"])
        chk.submit(dead_links.urls_of(test))
    except Exception as exc:  # noqa: BLE001
        log.warning("Liens morts : sites non relus (%s)", exc)


def _dead_links_finish(conn, prop: dict, job_id: str, summary: dict) -> None:
    chk = prop.get("_dead_links")
    if chk is None:
        return
    try:
        test, human, restored = dead_links.candidates(conn, prop["id"])
        chk.submit(dead_links.urls_of(test))          # derniers venus
        res = chk.finish()
        # SAVEPOINT : un échec ici n'annule que ce bloc (jamais les verdicts du juge,
        # validés par l'appelant avec la publication).
        with conn.transaction():
            removed = ([] if res["network_down"] else
                       dead_links.remove_dead(conn, test, res["probes"], job_id=job_id))
            step = dead_links.step_report(
                res, removed, fiches_tested=len(test), spared_human=len(human),
                spared_restored=len(restored),
                duration_s=time.monotonic() - prop.get("_dead_links_t0", time.monotonic()))
            db.job_step(conn, job_id, "dead_links", step)
        summary["dead_links_removed"] = len(removed)
        _progress(f"  ✓ liens morts : {step['tested']} site(s) essayé(s), "
                  f"{step['dead_removed']} retiré(s), {step['undetermined']} "
                  f"indéterminé(s)"
                  + (f" dont {step['second_try_too_soon']} trop tôt pour juger"
                     if step["second_try_too_soon"] else "")
                  + f", {step['spared_human']} saisie(s) humaine(s) "
                  f"épargnée(s), attente ajoutée {step['wait_s']:.1f} s"
                  + (f" — RIEN RETIRÉ : {res['network_down']}"
                     if res["network_down"] else ""))
    except Exception as exc:  # noqa: BLE001
        log.warning("Liens morts : contrôle en échec (%s)", exc)
        db.job_step(conn, job_id, "dead_links",
                    {"ok": False, "error": overpass._short(f"{type(exc).__name__}: {exc}")})
    finally:
        prop.pop("_dead_links", None)
        chk.close()


# ── V2-118b : téléphone privé de son indicatif (`enrich/phone_repair.py`) ──────
# Sans effet à `CASAGUIDE_PHONE_REPAIR=0` (aucune lecture, aucune étape). À 1 : au même
# point que `_dead_links_finish` (voyageur : après le juge, avant la publication ;
# logement : après les passes). Jamais bloquant : une panne est notée, rien n'est réécrit.

def _phone_repair_finish(conn, prop: dict, job_id: str, summary: dict) -> None:
    if not settings.phone_repair_enabled:
        return
    try:
        with conn.transaction():                     # SAVEPOINT (comme les liens morts)
            step = phone_repair.run(conn, prop, job_id=job_id)
            db.job_step(conn, job_id, "phone_repair", step)
        summary["phones_repaired"] = step.get("repaired", 0)
        if not step.get("skipped"):
            _progress(f"  ✓ téléphones sans indicatif : {step['repaired']} réécrit(s) "
                      f"({step[phone_repair.REWRITE_CLEAR]} sans ambiguïté, "
                      f"{step[phone_repair.REWRITE_PLACE]} par le pays de la fiche), "
                      f"{step[phone_repair.AMBIGUOUS]} ambigu(s) laissé(s) intact(s)")
    except Exception as exc:  # noqa: BLE001 — la réparation ne casse jamais un guide
        log.warning("Téléphones sans indicatif : réparation en échec (%s)", exc)
        db.job_step(conn, job_id, "phone_repair",
                    {"ok": False, "error": overpass._short(f"{type(exc).__name__}: {exc}")})


def _before_publish(conn, prop: dict, job_id: str, summary: dict):
    """Ce qui se fait après le juge et avant la publication d'un guide voyageur : liens
    morts (V2-118), téléphones (V2-118b). None quand les deux sont coupés (chemin d'avant)."""
    dl = prop.get("_dead_links") is not None
    if not dl and not settings.phone_repair_enabled:
        return None

    def go() -> None:
        if dl:
            _dead_links_finish(conn, prop, job_id, summary)
        _phone_repair_finish(conn, prop, job_id, summary)
    return go


def _judge_guest_pois(conn, prop: dict, ai, job_id: str, summary: dict,
                      use_claude: bool, pois: list[dict], *,
                      zone_type: str | None = None) -> dict:
    """Arbitre AUTOMATIQUEMENT les fiches `pois` (encore `suggested`) d'un guide voyageur
    (V2-54) : chaque fiche est jugée (juge IA V2-45) ; un `reject` à confiance ≥
    `judge_reject_threshold` est écarté (statut 'rejected', motif tracé dans
    `completion_meta._judge`), tout le reste est `approved`. ROBUSTE : un échec du juge
    approuve les fiches restées `suggested` PARMI `pois` (le doute garde, rien de
    détruit). Rend le compte rendu de la passe (journal, sans l'écrire).

    V2-102a : appelée une fois (chemin d'avant) ou deux (aperçu puis fin) ; `zone_type` =
    signal rural/urbain calculé par l'appelant (sinon sur `pois`, comme avant)."""
    property_id = prop["id"]
    threshold = settings.judge_reject_threshold
    approved = rejected = 0
    judge_cost = 0.0
    ok = True
    ids = {p["id"] for p in pois}

    def _approve_all(remaining: list[dict], reason: str) -> int:
        n = 0
        for p in remaining:
            db.apply_judge_verdict(conn, p["id"], "approved",
                                   {"verdict": "keep", "confidence": 0.0,
                                    "reason": reason, "threshold": threshold})
            n += 1
        return n

    jstats: dict = {}
    defaulted: list[str] = []
    if pois and use_claude and ai is not None:
        try:
            # V2-97b : `ask` ne fait QUE l'appel Claude (fils parallèles) — verdicts,
            # coûts et journal s'écrivent ci-dessous, dans CE fil, sur `conn`.
            def ask(prompt: str):
                return claude_enrich._ask_json(
                    ai, prompt, max_tokens=settings.judge_max_tokens)
            # V2-97 : le juge reçoit le LIBELLÉ du lieu, jamais la saisie brute.
            verdicts, attempts = judge.judge_pois(
                {**prop, "city": _label(prop)}, pois, ask,
                batch_size=settings.judge_batch_size, limit=parallel.cap(),
                stats=jstats, zone_type=zone_type)
            # V2-97b : un lot en échec ne fait plus tomber le juge — ses fiches ont
            # reçu le verdict par défaut (keep, confiance 0) après le rattrapage.
            verdicts, defaulted = judge.finalize_verdicts(pois, verdicts)
            db.record_costs(conn, property_id, job_id, "anthropic", "judge", attempts)
            judge_cost = round(sum(a.get("cost_cts", 0.0) for a in attempts), 4)
            summary["cost_cts"] += judge_cost
            for p in pois:
                v = verdicts[p["id"]]
                # V2-96 : l'aéroport principal ne peut pas être écarté par le juge.
                status = judge.status_for(p, v, threshold)
                jmeta = {"verdict": v.verdict, "confidence": v.confidence,
                         "reason": v.reason, "threshold": threshold}
                if judge.protected_reason(p):
                    jmeta["protected"] = judge.protected_reason(p)
                db.apply_judge_verdict(conn, p["id"], status, jmeta)
                if status == "rejected":
                    rejected += 1
                else:
                    approved += 1
        except Exception as exc:  # noqa: BLE001 — le juge ne bloque JAMAIS la livraison
            log.warning("Juge (guide voyageur %s) non résolu : %s", property_id, exc)
            c = _record_failed_call_cost(conn, property_id, job_id, "judge", exc)
            summary["cost_cts"] += c
            judge_cost += c
            ok = False
            # Approve-all sur ce qui reste `suggested` (parmi les fiches de la passe) :
            # rien de détruit.
            approved += _approve_all(
                [p for p in db.load_pois_for_judge(conn, property_id) if p["id"] in ids],
                "juge indisponible → approuvé par défaut")
    elif pois:
        # Chemin sans IA (--no-claude) : approuver tout, publier (guide FR minimal).
        approved += _approve_all(pois, "juge non exécuté (sans IA)")

    # V2-97b : ce qui s'est passé, dans `steps` ET dans le résumé.
    jrun = {"batches": jstats.get("batches", 0),
            "retry_batches": jstats.get("retry_batches", 0),
            "failed_batches": jstats.get("failed_batches", 0),
            "approved_by_default": len(defaulted),
            "calls": jstats.get("calls", 0), "attempts": jstats.get("attempts", 0),
            "parallel": jstats.get("parallel", parallel.cap())}
    step = {"ok": ok, "judged": len(pois), "approved": approved,
            "rejected": rejected, "threshold": threshold,
            "cost_cts": round(judge_cost, 2), **jrun}
    return {"step": step, "run": jrun, "cost": judge_cost, "ids": ids}


# Champs repris tels quels (jamais additionnés) quand deux passes se cumulent (V2-102a).
_PASS_KEEP = frozenset({"threshold", "parallel"})


def _sum_passes(a: dict, b: dict) -> dict:
    """Totaux de deux passes d'une même étape (V2-102a) : nombres additionnés, booléens
    en ET, dictionnaires cumulés récursivement ; `threshold`/`parallel` et toute autre
    valeur : celle de la seconde passe. PURE."""
    out: dict = {}
    for k in list(a) + [k for k in b if k not in a]:
        if k not in b:
            out[k] = a[k]
            continue
        if k not in a:
            out[k] = b[k]
            continue
        x, y = a[k], b[k]
        if k in _PASS_KEEP:
            out[k] = y
        elif isinstance(x, bool) and isinstance(y, bool):
            out[k] = x and y
        elif isinstance(x, (int, float)) and isinstance(y, (int, float)) \
                and not isinstance(x, bool) and not isinstance(y, bool):
            out[k] = round(x + y, 4) if isinstance(x, float) or isinstance(y, float) \
                else x + y
        elif isinstance(x, dict) and isinstance(y, dict):
            out[k] = _sum_passes(x, y)
        else:
            out[k] = y
    return out


def _two_passes(step1: dict, cost1: float, step2: dict, cost2: float,
                d1: float | None = None, d2: float | None = None) -> dict:
    """Journal d'une étape faite en deux passes (V2-102a) : totaux (coût arrondi sur la
    somme exacte) + `passes.preview` / `passes.complete`. V2-102a2 : `duration_s` de
    chaque passe (`d1`, `d2`), dans `passes` seulement."""
    total = _sum_passes(step1, step2)
    total["cost_cts"] = round(cost1 + cost2, 2)
    total["passes"] = {"preview": _with_duration(step1, d1),
                       "complete": _with_duration(step2, d2)}
    return total


def _judge_and_publish_guest(conn, prop: dict, ai, job_id: str,
                             summary: dict, use_claude: bool, *,
                             first: dict | None = None,
                             publish_stage: str | None = "complete",
                             before_publish: Callable[[], None] | None = None) -> None:
    """Offre « Guide Voyageur » (V2-54) : arbitre AUTOMATIQUEMENT les POI encore
    `suggested` (`_judge_guest_pois`) puis publie la fiche — un guide FR utile vaut
    mieux qu'un échec. Idempotent (n'agit que sur les 'suggested').

    V2-102a : la fiche est publiée à l'étape `complete`. `first` = compte rendu de la
    passe de l'aperçu : alors le signal rural/urbain est RECALCULÉ sur toutes les fiches
    du guide (passe 1 + passe 2, fiches tardives comprises — l'ensemble que le juge
    d'avant voyait) et le journal porte les deux passes et leurs totaux.

    V2-107 : `publish_stage` None = le juge arbitre mais NE publie PAS — l'orchestrateur
    du guide voyageur (`api.guest_guides` / `api.guest_hold`) décide, après la traduction,
    si le guide est `complete` ou retenu (`preview`). « complete » (défaut) = chemin
    d'avant."""
    property_id = prop["id"]
    pois = db.load_pois_for_judge(conn, property_id)
    zone = (judge.zone_hint(db.load_pois_for_zone(conn, property_id))
            if first is not None else None)
    t = steptime._now()
    r = _judge_guest_pois(conn, prop, ai, job_id, summary, use_claude, pois,
                          zone_type=zone)
    if first is None:
        step, jrun = r["step"], r["run"]
    else:
        step = _two_passes(first["step"], first["cost"], r["step"], r["cost"],
                           first.get("duration_s"), round(steptime._now() - t, 2))
        jrun = {k: step[k] for k in r["run"]}
    approved, rejected = step["approved"], step["rejected"]
    summary["judge_approved"] = approved
    summary["judge_rejected"] = rejected
    summary["judge"] = jrun
    db.job_step(conn, job_id, "judge", step)
    if before_publish is not None:          # V2-118 : liens morts, avant la publication
        before_publish()
    if publish_stage is not None:
        db.publish_property(conn, property_id, publish_stage)
    if first is not None:
        # V2-102a (recette) : instant et contenu du guide COMPLET, à côté de l'aperçu.
        clk = steptime.current()
        # V2-102a2 : écart du signal rural/urbain entre l'aperçu (fiches connues alors)
        # et la fin (toutes les fiches) — mesuré, jamais une alerte.
        db.job_step_merge(conn, job_id, "preview", {
            "complete_at_s": (round(steptime._now() - clk.t0, 2)
                              if clk is not None else None),
            "complete_approved": approved,
            "zone_hint_complete": zone,
            "zone_hint_changed": first.get("zone") != zone})
    conn.commit()
    _progress(f"  ✓ juge : {approved} approuvé(s), {rejected} rejeté(s) "
              f"(seuil {step['threshold']}) — {step['cost_cts']:.2f} ct ; "
              f"{jrun['calls']} appel(s), {jrun['parallel']} en parallèle, "
              f"{jrun['failed_batches']} lot(s) en échec, {jrun['approved_by_default']} "
              f"par défaut ; "
              + ("guide publié" if publish_stage is not None
                 else "publication laissée à l'orchestrateur (V2-107)"))


# ── V2-100 : collectes web ANTICIPÉES (`enrich/web_ahead.py`) ──────────────────
#
# Chaque collecte garde, À SA PLACE, sa décision de mémoire, son `try`, sa fusion, ses
# écritures. Seul change le moment où l'appel PART : `_launch_web_ahead` (fin de la phase
# `sector`) et `_launch_local_commerces_ahead` (fin de la moisson) reprennent les MÊMES
# conditions d'entrée et la MÊME décision de mémoire (sans trace : `mem.preview`), et
# lancent en arrière-plan l'appel de chaque collecte qui DOIT appeler. À sa place, l'étape
# appelle `_web_call` : le résultat anticipé si l'appel est parti avec les MÊMES arguments,
# sinon l'appel comme avant. Ce qui a été lancé et jamais consommé est soldé par
# `_settle_web_ahead` (coût dans `api_costs`, `steps.web_ahead.unconsumed`).

def _web_key(fetch, args: tuple, kwargs: dict) -> tuple:
    """Clé d'arguments d'un appel de collecte : la fonction, ses arguments positionnels
    (le client IA y figure, comparé par identité) et nommés."""
    return (fetch, args, tuple(sorted(kwargs.items())))


def _web_call(prop: dict, name: str, fetch, *args, **kwargs):
    """Appel `fetch(*args, **kwargs)` de la collecte `name` — ou le résultat de l'appel
    anticipé identique (attendu s'il tourne ; son exception relevée ICI, dans le `try` de
    l'étape). Hors exécution (pas de `_web_ahead`) : l'appel direct."""
    return web_ahead.take(prop.get("_web_ahead"), name, _web_key(fetch, args, kwargs),
                          _located(prop, name, fetch, args, kwargs))


def _located(prop: dict, name: str, fetch, args: tuple, kwargs: dict):
    """L'appel `fetch`, rattaché à la collecte `name` dans le journal du pays retiré
    (V2-104, `web_location.scope`) — dans le fil qui l'exécute. Hors exécution (pas de
    `_web_loc`) : l'appel nu."""
    job_log = prop.get("_web_loc")

    def call():
        with web_location.scope(job_log, name):
            return fetch(*args, **kwargs)
    return call


def _web_job(name: str, fetch, *args, job_log=None, **kwargs) -> tuple:
    """(collecte, clé, appel) pour `WebAhead.launch` — l'appel NE fait QUE `fetch` : aucune
    connexion, aucune écriture, ni `mem`, ni `summary`, ni horloge. Seule exception
    (V2-104) : le journal du pays retiré (`job_log`, sous verrou) et la mémoire des refus."""
    return (name, _web_key(fetch, args, kwargs),
            _located({"_web_loc": job_log}, name, fetch, args, kwargs))


def _launch_web_ahead(conn, prop: dict, ai, summary: dict, wanted_codes: set,
                      overture_by_code: dict, origin: tuple,
                      refresh_sector: bool, *, had_pois: bool = True) -> list[str]:
    """Lancement anticipé (fin de la phase `sector`) : pour chaque collecte, les conditions
    d'entrée et la décision de mémoire de SON étape, prises sans trace ; un appel part
    seulement pour une collecte qui appellerait aujourd'hui. `local_commerces` (besoin
    connu après la moisson) et `tobacco_shops` (dépend des fiches moissonnées) n'en sont
    pas : voir `_launch_local_commerces_ahead` / séquentiel."""
    ahead: web_ahead.WebAhead | None = prop.get("_web_ahead")
    if ahead is None or not ahead.enabled or ai is None:
        return []
    ce, st = claude_enrich, settings
    mem = prop["_mem"]
    cc = prop["country_code"]
    label = _label(prop)
    lang = prop.get("default_lang") or "fr"
    today = _dt.date.today().isoformat()
    jobs = []
    jl = prop.get("_web_loc")

    def _job(*a, **kw):
        return _web_job(*a, job_log=jl, **kw)

    def must_call(fact_type, max_age, schema_v, refresh=refresh_sector) -> bool:
        return not mem.decide(conn, fact_type, max_age_days=max_age, schema_v=schema_v,
                              refresh=refresh).use

    with mem.preview():
        # Sélection éditoriale (boucle de moisson, 1re catégorie « sorties » demandée).
        if (prop.get("guest_guide") and wanted_codes & set(ce.EDITORIAL_SORTIES)
                and "_editorial_picks" not in summary
                and not reputed_decision(conn, mem, refresh_sector).use):
            density, _src = _sorties_density(summary.get("_sorties_pool") or [],
                                             overture_by_code, origin)
            jobs.append(_job(REPUTED_FACT_TYPE, ce.fetch_reputed_places, label, cc, ai,
                                 today=today, lang=lang,
                                 target=st.reputed_target(density)))
        # Loueurs (boucle de moisson, catégorie `rental`).
        if "rental" in wanted_codes and must_call(ce.RENTAL_WEB_FACT_TYPE,
                                                  st.rental_web_max_age_days,
                                                  ce.RENTAL_WEB_SCHEMA_V):
            jobs.append(_job("rental_web", ce.fetch_rentals, label, cc, ai, today=today))
        # 4a. Faits réglementaires : les trois présents et de moins de 180 jours.
        reg_ages = [mem.get(conn, ft)[1] for ft in sector.REGULATORY_FACT_TYPES]
        if any(a is None or a > _REGULATORY_MAX_AGE_DAYS for a in reg_ages):
            jobs.append(_job("area_facts", ce.fetch_area_facts,
                                 _commune_label(prop), cc, ai))
        # 4a-bis, 4d, 4e, 4f.
        if must_call(ce.FOOD_DELIVERY_FACT_TYPE, st.food_delivery_max_age_days,
                     ce.FOOD_DELIVERY_SCHEMA_V):
            jobs.append(_job("food_delivery", ce.fetch_food_delivery, label, cc, ai))
        if prop.get("lat") is not None and must_call(ce.BABYSITTER_FACT_TYPE,
                                                     st.babysitter_max_age_days,
                                                     ce.BABYSITTER_SCHEMA_V):
            jobs.append(_job("babysitter", ce.fetch_babysitters, label, cc, ai,
                                 today=today))
        if must_call(ce.MARKET_FACT_TYPE, st.market_max_age_days, ce.MARKET_SCHEMA_V):
            jobs.append(_job("markets", ce.fetch_markets, label, cc, ai, today=today))
        # Activités : âge seul, jamais forcées par `--refresh-sector` (inchangé).
        if must_call(ce.ACTIVITIES_FACT_TYPE, st.activities_max_age_days, None,
                     refresh=False):
            jobs.append(_job("activities", ce.fetch_activities, label, cc, ai,
                                 lang=lang))
        # (4h) Estancos & chicha : catégorie demandée (+ pays licencié / réglage).
        if ("tobacco" in wanted_codes
                and (cc or "").upper() in ce.TOBACCO_LICENSED_COUNTRIES
                and must_call(ce.ESTANCO_FACT_TYPE, st.estanco_max_age_days,
                              ce.ESTANCO_SCHEMA_V)):
            jobs.append(_job("estancos", ce.fetch_estancos, label, cc, ai,
                             **_estanco_kwargs(prop)))
        if ("bar" in wanted_codes and st.shisha_enabled
                and must_call(ce.SHISHA_FACT_TYPE, st.shisha_max_age_days,
                              ce.SHISHA_SCHEMA_V)):
            jobs.append(_job("shisha_bars", ce.fetch_shisha_bars, label, cc, ai))
    return ahead.launch(jobs, first=web_ahead_first(
        prop, reputed=any(j[0] == REPUTED_FACT_TYPE for j in jobs), had_pois=had_pois))


def web_ahead_first(prop: dict, *, reputed: bool, had_pois: bool) -> tuple[str, ...]:
    """V2-102a3 : collectes soumises en tête de file (`CASAGUIDE_WEB_AHEAD_FIRST`) —
    seulement quand un aperçu consommant les faits de secteur est ATTENDU : guide
    voyageur, aperçu allumé, faits dans l'aperçu, hors démo, et les conditions du réordre
    connues au lancement (`harvest_order` : interrupteur allumé, première génération,
    appel réputé lancé). Sinon () : ordre de 243ad62 — l'aperçu allumé hors condition
    reste identique à l'aperçu éteint (V2-102a)."""
    if (prop.get("guest_guide") and settings.guest_preview
            and settings.guest_preview_area_facts and not prop.get("demo")
            and settings.harvest_reorder and not had_pois and reputed):
        return tuple(settings.web_ahead_first)
    return ()


def _launch_local_commerces_ahead(conn, prop: dict, ai, summary: dict,
                                  wanted_codes: set, all_harvested: list[dict],
                                  origin: tuple, refresh_sector: bool) -> list[str]:
    """Commerces de village (4g) : leur besoin (`_void_essentials` + plancher vital) n'est
    connu qu'APRÈS la moisson — l'appel part dès qu'il l'est, jamais avant (aucun appel
    spéculatif). Même calcul et même décision de mémoire que l'étape 4g."""
    ahead: web_ahead.WebAhead | None = prop.get("_web_ahead")
    if ahead is None or not ahead.enabled or ai is None:
        return []
    # V2-114 : même calcul que l'étape 4g (`_void_plan`), échecs de moisson compris.
    void = _void_plan(conn, prop, all_harvested, wanted_codes, origin,
                      summary.get("failed_categories") or {},
                      bool(summary.get("dense")))["void"]
    if not void:
        return []
    mem = prop["_mem"]
    with mem.preview():
        if mem.decide(conn, claude_enrich.LOCAL_COMMERCE_FACT_TYPE,
                      max_age_days=settings.local_commerce_max_age_days,
                      schema_v=claude_enrich.LOCAL_COMMERCE_SCHEMA_V,
                      refresh=refresh_sector).use:
            return []
    return ahead.launch([_web_job(
        claude_enrich.LOCAL_COMMERCE_FACT_TYPE, claude_enrich.fetch_local_commerces,
        _label(prop), prop["country_code"], ai, job_log=prop.get("_web_loc"),
        **_local_commerce_kwargs(prop))])


def _settle_one(conn, prop: dict, job_id: str, summary: dict,
                u: web_ahead.Unconsumed) -> dict:
    """Un appel anticipé jamais consommé : son coût (réponse OU essais payés d'un échec)
    dans `api_costs` sous l'opération de sa collecte ; une ligne de `web_ahead.unconsumed`.
    Un appel annulé avant de partir n'a rien coûté."""
    if u.cancelled:
        return {"step": u.name, "status": "cancelled", "cost_cts": 0.0}
    if u.error is not None:
        attempts = getattr(u.error, "attempts", None) or []
    else:
        attempts = (u.value[1] or {}).get("attempts") or []
    db.record_costs(conn, prop["id"], job_id, "anthropic", u.name, attempts)
    cost = round(sum(c["cost_cts"] for c in attempts), 4)
    summary["cost_cts"] += cost
    log.warning("Collecte anticipée %s jamais consommée — %.2f ct enregistrés", u.name, cost)
    return {"step": u.name, "status": "error" if u.error is not None else "ok",
            "cost_cts": round(cost, 2), "call_s": round(u.call_s, 2)}


def _settle_web_ahead(conn, prop: dict, job_id: str, summary: dict) -> None:
    """Solde des collectes anticipées (fin de job, succès OU échec — après le rollback) :
    attend les appels lancés et non consommés, enregistre LEUR coût dans `api_costs` sous
    leur opération (rien n'est écrit en mémoire de secteur), note `steps.web_ahead`, et
    pose `call_s` (durée de l'appel, dans son fil) dans l'étape de chaque collecte.
    Best-effort : une mesure ne fait jamais échouer un job."""
    ahead: web_ahead.WebAhead | None = prop.pop("_web_ahead", None)
    if ahead is None:
        return
    unconsumed: list[dict] = []
    redone: list[dict] = []
    try:
        with steptime.phase("web_ahead"):    # l'attente du solde est du temps de job
            for u in ahead.drain():
                unconsumed.append(_settle_one(conn, prop, job_id, summary, u))
            # V2-101 : collectes refaites après un 429/529 de leur appel anticipé. L'essai
            # refusé n'est pas facturé ; s'il portait des essais PAYÉS, ils sont comptés
            # ICI, une fois (le second appel, lui, est compté par son étape).
            for r in ahead.redone:
                db.record_costs(conn, prop["id"], job_id, "anthropic", r.name, r.attempts)
                cost = round(sum(c["cost_cts"] for c in r.attempts), 4)
                summary["cost_cts"] += cost
                redone.append({"step": r.name, "status": r.status, "ok": r.ok,
                               "cost_cts": round(cost, 2)})
            db.job_step(conn, job_id, "web_ahead", ahead.report(unconsumed, redone))
            for name, sec in ahead.call_s.items():
                db.job_step_merge(conn, job_id, name, {"call_s": round(sec, 2)})
            conn.commit()
    except Exception as exc:  # noqa: BLE001 — la mesure ne casse jamais un job
        log.warning("Solde des collectes anticipées non enregistré : %s", exc)
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        ahead.close()
    if unconsumed:
        summary["web_ahead_unconsumed"] = unconsumed


# ── V2-104 : collectes web en échec, pays retiré — dans `steps`, jamais tu ─────

def _record_web_health(conn, prop: dict, job_id: str, summary: dict) -> None:
    """Fin de job (succès OU échec, après le solde des collectes anticipées) :
    `location_dropped` dans chaque collecte partie sans pays, résumé `steps.
    web_location` (si au moins une), et `steps.web_failures` = `{count, failures}`
    (collectes web en échec, liste vide si tout va bien ; un OBJET, comme toute étape,
    pour porter `duration_s`) — la liste aussi dans le résumé. Best-effort : une mesure
    ne fait jamais échouer un job."""
    try:
        job_log: web_location.JobLog | None = prop.get("_web_loc")
        loc = job_log.summary() if job_log is not None else None
        if loc:
            with steptime.phase("web_location"):
                for name, e in sorted(job_log.by_step.items()):
                    mark = {"location_dropped": e["country"]}
                    if e.get("parent"):          # V2-104b : pays de rattachement
                        mark["location_parent"] = e["parent"]
                    db.job_step_merge(conn, job_id, name, mark)
                db.job_step(conn, job_id, "web_location", loc)
            summary["web_location"] = loc
        # V2-112 : réponses restées TRONQUÉES au plafond — objets entiers gardés, étape
        # `ok` (ce n'est pas une panne) ; l'étape le dit.
        trunc = dict(job_log.truncated) if job_log is not None else {}
        for name, kept in sorted(trunc.items()):
            db.job_step_merge(conn, job_id, name,
                              {"truncated": True, "truncated_kept": kept})
        if trunc:
            summary["web_truncated"] = trunc
            _progress("  ⚠ réponse(s) tronquée(s) au plafond, objets entiers gardés : "
                      + ", ".join(f"{k} ({v})" for k, v in sorted(trunc.items())))
        with steptime.phase("web_failures"):
            steps, _costs = db.job_steps_and_costs(conn, job_id)
            failures = web_location.web_failures(steps)
            db.job_step(conn, job_id, "web_failures",
                        {"count": len(failures), "failures": failures})
        summary["web_failures"] = failures
        conn.commit()
        if failures:
            _progress(f"  ⚠ {len(failures)} collecte(s) web en échec : "
                      + ", ".join(f"{f['step']} ({f['reason']})" for f in failures))
    except Exception as exc:  # noqa: BLE001 — la mesure ne casse jamais un job
        log.warning("Bilan des collectes web non enregistré : %s", exc)
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass


# ── V2-101 : occuper l'attente des adresses réputées ──────────────────────────
#
# Tant que l'appel anticipé `reputed_sorties` tourne, la boucle de moisson traite d'abord
# les catégories INDÉPENDANTES des « sorties », puis le reste dans l'ordre de `wanted`.
# Le traitement d'une catégorie est le même code ; seul l'ordre change, et le résultat
# (listes, compteurs, fiches, prompts) est réassemblé dans l'ordre de `wanted`.
#
# Deux catégories sont DÉPENDANTES si elles partagent un élément de `grouped` : même objet
# Python (Overpass met le même dict dans chaque catégorie dont les étiquettes collent) OU
# même référence (source, source_ref) — l'upsert d'une référence déjà écrite garde la
# catégorie du PREMIER écrivain et l'objet partagé est modifié par les deux traitements.
# La dépendance se propage par rebond (composante connexe) : toute catégorie reliée, même
# indirectement, à une « sorties » garde sa place relative (seconde passe).
#
# Seulement à une PREMIÈRE génération (aucune fiche du logement en base au début du job) :
# une fiche laissée par une génération précédente peut relier deux catégories sans passer
# par `grouped` (ex. fiche `rental` dont la référence passe dans `bar`) — décision de
# l'architecte (4/12) : on ne réordonne pas du tout dans ce cas.

def _shared_links(codes: list[str], grouped: dict) -> dict[str, dict[str, str]]:
    """{code: {code voisin: référence partagée}} — partage d'un élément de `grouped` par
    identité d'objet OU par (source, source_ref)."""
    owners: dict[tuple, list[str]] = {}
    labels: dict[tuple, str] = {}
    for code in codes:
        for p in grouped.get(code) or []:
            keys = [("obj", id(p))]
            if p.get("source_ref"):
                keys.append(("ref", p.get("source"), p["source_ref"]))
            for k in keys:
                lst = owners.setdefault(k, [])
                if code not in lst:
                    lst.append(code)
                labels.setdefault(k, f"{p.get('source') or '?'}:"
                                     f"{p.get('source_ref') or p.get('name') or '?'}")
    links: dict[str, dict[str, str]] = {c: {} for c in codes}
    for k, cs in owners.items():
        for a in cs:
            for b in cs:
                if a != b:
                    links[a].setdefault(b, labels[k])
    return links


def harvest_order(wanted: list[dict], grouped: dict, *, reputed_pending: bool,
                  had_pois: bool) -> tuple[list[dict], dict | None]:
    """Ordre de traitement de la boucle de moisson et son journal (`reordered`).

    Hors condition (interrupteur à 0, aucun appel réputé en attente, fiches existantes) :
    `wanted` tel quel. Sinon : d'abord les catégories sans lien (direct ou par rebond)
    avec une « sorties », puis les autres, chaque groupe dans l'ordre de `wanted`."""
    if not reputed_pending:
        return wanted, None
    if not settings.harvest_reorder:
        return wanted, {"applied": False, "reason": "interrupteur à 0"}
    if had_pois:
        return wanted, {"applied": False, "reason": "fiches existantes"}
    codes = [c["code"] for c in wanted]
    links = _shared_links(codes, grouped)
    sorties = set(claude_enrich.EDITORIAL_SORTIES)
    retained: dict[str, str] = {}
    queue: list[str] = []
    for c in codes:
        if c in sorties:
            retained[c] = "sorties"
            queue.append(c)
    while queue:                                   # parcours en largeur : rebonds
        cur = queue.pop(0)
        for nb, ref in links[cur].items():
            if nb not in retained:
                retained[nb] = f"partage avec {cur} ({ref})"
                queue.append(nb)
    early = [c for c in wanted if c["code"] not in retained]
    late = [c for c in wanted if c["code"] in retained]
    note = {"applied": bool(early), "advanced": [c["code"] for c in early],
            "retained": [{"category": c["code"], "reason": retained[c["code"]]}
                         for c in late]}
    if not early:
        note["reason"] = "aucune catégorie indépendante"
    return early + late, note


def preview_after(wanted: list[dict], grouped: dict, reorder_note: dict | None,
                  after_codes) -> list[dict]:
    """V2-102a2 — catégories AVANCÉES (`harvest_order`) qui passent APRÈS l'aperçu : celles
    de `after_codes` (`settings.guest_preview_after`, défaut : les catégories à règle de
    service) et, par rebond, toute catégorie avancée qui partage un lieu avec l'une d'elles
    (mêmes liens que `harvest_order`, `_shared_links`). Rend `[{category, reason}]` dans
    l'ordre de `wanted`. PURE. Vide si le réordre n'est pas appliqué."""
    advanced = set((reorder_note or {}).get("advanced") or [])
    if not advanced or not after_codes:
        return []
    codes = [c["code"] for c in wanted]
    links = _shared_links(codes, grouped)
    seeds = set(after_codes)
    after: dict[str, str] = {}
    queue: list[str] = []
    for c in codes:
        if c in advanced and c in seeds:
            after[c] = "règle de service"
            queue.append(c)
    while queue:                                   # parcours en largeur : rebonds
        cur = queue.pop(0)
        for nb, ref in links[cur].items():
            # Les catégories avancées forment des composantes fermées (aucun lien avec
            # une « sorties ») : le rebond ne sort jamais des avancées ; garde explicite.
            if nb in advanced and nb not in after:
                after[nb] = f"partage avec {cur} ({ref})"
                queue.append(nb)
    return [{"category": c, "reason": after[c]} for c in codes if c in after]


def _restore_key_order(d: dict, before: list, created: list[list]) -> None:
    """Réinsère les clés de `d` dans l'ordre qu'elles auraient eu dans l'ordre de `wanted`
    : clés présentes avant la boucle, puis celles créées par chaque catégorie, catégorie
    après catégorie dans l'ordre de `wanted`. Valeurs inchangées, même objet."""
    order = list(before)
    seen = set(order)
    for keys in created:
        for k in keys:
            if k not in seen:
                order.append(k)
                seen.add(k)
    order += [k for k in d if k not in seen]
    items = [(k, d[k]) for k in order if k in d]
    d.clear()
    d.update(items)


# ── V2-102a : livraison en deux temps du guide voyageur ───────────────────────
#
# Pendant l'attente des adresses réputées (réordre V2-101 appliqué), le fil principal
# prépare un APERÇU : il consomme les faits réglementaires (4a), décrit, juge et traduit
# les fiches des catégories avancées déjà moissonnées, puis publie la fiche à l'étape
# `preview`. Le traitement reprend ensuite son cours ; à la fin, les fiches restantes
# sont décrites, jugées (signal rural/urbain recalculé sur TOUTES les fiches du guide) et
# la fiche passe à l'étape `complete`. Chaque fiche est décrite, jugée et traduite UNE
# fois. Interrupteur `CASAGUIDE_GUEST_PREVIEW` (0 par défaut : chemin d'avant).


def _preview_wanted(prop: dict, use_claude: bool, ai, reorder_note: dict | None
                    ) -> dict | None:
    """None si l'aperçu doit être préparé ; sinon le journal de son absence — `{}` (rien
    à journaliser : pas un guide voyageur, interrupteur à 0) ou `{applied: False,
    reason}`."""
    if not prop.get("guest_guide") or not settings.guest_preview:
        return {}
    if prop.get("demo"):
        # V2-102a2 : la démo de la vitrine est publiée directement `complete` — une
        # régénération ne la montre jamais à moitié.
        return {"applied": False, "reason": "guide de démonstration"}
    if not use_claude or ai is None:
        return {"applied": False, "reason": "sans IA"}
    if not (reorder_note or {}).get("applied"):
        why = (reorder_note or {}).get("reason") or "aucun appel réputé en attente"
        return {"applied": False, "reason": f"réordre de la moisson non appliqué ({why})"}
    return None


def _later_completed(prop: dict, wanted_codes: set, harvested: list[dict],
                     origin: tuple, dense: bool) -> dict[str, str]:
    """Catégories qu'une étape POSTÉRIEURE à l'aperçu peut encore compléter, avec
    l'étape : 4d baby-sitting, 4e marchés, 4g commerces de village (catégories vides à
    proximité, plancher vital), 4h estancos, boutiques de tabac, chicha. Même calcul
    que ces étapes, sur ce que la passe anticipée a moissonné (une catégorie encore à
    moissonner est de toute façon hors de l'aperçu)."""
    out: dict[str, str] = {}
    if prop.get("lat") is not None:
        out["babysitter"] = "4d baby-sitting"
    out["market"] = "4e marchés"
    void = set(_void_essentials(harvested, wanted_codes, origin,
                                settings.local_commerce_proximity_m,
                                prop.get("country_code")))
    void |= set(_vital_void(harvested, wanted_codes, dense))
    for c in sorted(void):
        out.setdefault(c, "4g commerces de village")
    cc = (prop.get("country_code") or "").upper()
    if "tobacco" in wanted_codes and cc in claude_enrich.TOBACCO_LICENSED_COUNTRIES:
        out.setdefault("tobacco", "4h estancos")
    if "tobacco_shop" in wanted_codes \
            and not any(h.get("category") == "tobacco_shop" for h in harvested):
        out.setdefault("tobacco_shop", "4h boutiques de tabac")
    if "bar" in wanted_codes and settings.shisha_enabled:
        out.setdefault("shisha", "4h chicha")
    return out


def guest_preview_plan(prop: dict, wanted_codes: list[str], reorder_note: dict,
                       harvested: list[dict], origin: tuple, dense: bool) -> dict:
    """Contenu de l'aperçu (PURE hors réglages) : `categories` admises (avancées par
    `harvest_order`, restreintes par `guest_preview_categories` si posé, moins
    `guest_preview_exclude`, moins les catégories complétées plus tard si
    `guest_preview_exclude_later`) ; `pending` = catégories « en préparation » (toute
    catégorie demandée hors de l'aperçu, et toute catégorie qu'une étape à venir doit
    compléter, même si elle montre déjà des fiches) ; `pending_facts` = faits de
    secteur pas encore disponibles ; `later` = {catégorie: étape qui la complète}."""
    advanced = [c for c in wanted_codes if c in set(reorder_note.get("advanced") or [])]
    if settings.guest_preview_categories:
        advanced = [c for c in advanced if c in settings.guest_preview_categories]
    later = _later_completed(prop, set(wanted_codes), harvested, origin, dense)
    excluded = set(settings.guest_preview_exclude)
    cats = [c for c in advanced if c not in excluded
            and not (settings.guest_preview_exclude_later and c in later)]
    pending = sorted((set(wanted_codes) - set(cats)) | set(later))
    facts = [claude_enrich.FOOD_DELIVERY_FACT_TYPE, claude_enrich.MARKET_FACT_TYPE,
             claude_enrich.ACTIVITIES_FACT_TYPE]
    if not settings.guest_preview_area_facts:
        facts = list(sector.REGULATORY_FACT_TYPES) + facts
    return {"categories": cats, "pending": pending, "pending_facts": facts,
            "later": later}


def _preview_translate(property_id: str, ai,
                       target_langs: list[str] | None = None) -> dict:
    """Traduction des fiches de l'aperçu : la même fonction que la fin
    (`translate.run`, qui ne traite que le manquant/périmé — la fin ne retraduit donc
    pas ce qui l'a été ici). Son propre job `translate`. V2-102a2 : `target_langs` =
    la langue du client seule ; None = toutes (registre). NB : `translate.run` REMPLACE
    `published_langs` par les langues livrées — pendant l'aperçu, la langue du client ;
    la traduction de fin (registre complet) la remet à l'identique de V2-102a."""
    from . import translate          # import différé : module lourd, hors chemin d'avant
    return translate.run(property_id, anthropic_client=ai, target_langs=target_langs)


def _preview_translate_plan(prop: dict, preview_lang: str | None, conn
                            ) -> tuple[list[str] | None, str | None]:
    """Langues de la traduction de l'aperçu (V2-102a2) : `(cibles, motif d'absence)`.
    Cibles None = toutes (registre, comportement V2-102a). Réglage `1` + langue du client
    connue et publiée : elle seule ; égale à la langue source : rien (motif). Langue
    inconnue (ligne de commande) ou hors registre publié : toutes."""
    if settings.guest_preview_translate != "1" or not preview_lang:
        return None, None
    source = prop.get("default_lang") or "fr"
    if preview_lang == source:
        return [], "langue du client = langue source — rien à traduire pour l'aperçu"
    if preview_lang not in db.published_language_codes(conn):
        return None, None
    return [preview_lang], None


def _guest_preview_pass(conn, prop: dict, property_id: str, ai, job_id: str,
                        summary: dict, *, wanted: list[dict], reorder_note: dict,
                        parts: dict, harvest: dict, origin: tuple,
                        refresh_sector: bool, translate_preview: bool,
                        service_after: list[dict] | None = None,
                        preview_lang: str | None = None) -> dict:
    """Passe 1 (aperçu), dans le fil principal, pendant l'attente des adresses réputées.
    Rend l'état que la fin consomme : `area_facts` (4a déjà fait), `described`
    (identités des fiches décrites), `describe` (journal, coût), `describe_s`, `judge`
    (compte rendu, avec `duration_s` et `zone`), `ids` (fiches jugées), `published`.

    V2-102a2 : `service_after` = catégories avancées qui passent après l'aperçu (règles
    de service et liées) — en préparation, motif dans `later` ; `preview_lang` = langue
    du client (traduction de l'aperçu vers elle seule)."""
    clk = steptime.current()
    t0 = steptime._now()
    started_s = round(t0 - clk.t0, 2) if clk is not None else None
    service_after = service_after or []
    codes = [c["code"] for c in wanted]
    harvested = [h for c in codes if c in parts for h in parts[c][1]]
    plan = guest_preview_plan(prop, codes, reorder_note, harvested, origin,
                              bool(harvest.get("dense")))
    later = dict(plan["later"])
    if service_after:
        # Jamais moissonnées à ce stade : hors de l'aperçu par construction (absentes de
        # `parts`) ; le motif dit pourquoi. Il REMPLACE un éventuel « 4g » : pas encore
        # moissonnée, la catégorie paraît vide au calcul des vides, à tort.
        after = {a["category"] for a in service_after}
        plan["categories"] = [c for c in plan["categories"] if c not in after]
        plan["pending"] = sorted(set(plan["pending"]) | after)
        for a in service_after:
            later[a["category"]] = "après l'aperçu (" + a["reason"] + ")"
    cats = set(plan["categories"])
    note = {"categories": plan["categories"], "pending": plan["pending"],
            "pending_facts": plan["pending_facts"], "started_s": started_s,
            **({"service_rules_after": [a["category"] for a in service_after]}
               if service_after else {})}
    if not cats:
        db.job_step(conn, job_id, "preview",
                    {"applied": False, "reason": "aucune catégorie admise", **note})
        conn.commit()
        return {"applied": False}
    _progress("  ▶ aperçu : " + ", ".join(plan["categories"]))
    state: dict = {"applied": True}
    timings: dict = {}

    ahead = prop.get("_web_ahead")

    def area_facts() -> None:
        # Faits réglementaires (4a) : le même appel (anticipé, même clé) et la même
        # décision de mémoire qu'à leur place — consommés plus tôt seulement.
        # V2-102a3 : mesures — durée propre de l'appel, instant de son rendu, attente.
        waited0 = ahead.waited_s if ahead is not None else 0.0
        t = steptime._now()
        with steptime.phase("area_facts"):
            _area_facts_step(conn, prop, property_id, job_id, summary, ai)
        timings["area_facts_s"] = round(steptime._now() - t, 2)
        if ahead is not None:
            timings["area_facts_wait_s"] = round(ahead.waited_s - waited0, 2)
            call = ahead.call_s.get("area_facts")
            timings["area_facts_call_s"] = round(call, 2) if call is not None else None
            done = ahead.done_at("area_facts")
            timings["area_facts_done_s"] = (round(done - clk.t0, 2)
                                             if done is not None and clk is not None
                                             else None)
        state["area_facts"] = True

    # 1. Faits d'abord (ordre de 243ad62) — ou, V2-102a3, après le juge (ci-dessous) :
    # ni les descriptions ni le juge ne les lisent ; l'appel anticipé tourne pendant.
    facts_last = settings.guest_preview_facts_last
    if settings.guest_preview_area_facts and not facts_last:
        area_facts()

    # 2. Descriptions des fiches éditoriales de l'aperçu (même fonction que 4b ; liste
    # dans l'ordre de `wanted`, sous-suite exacte de la liste d'avant).
    editorial = [p for c in codes if c in cats and c in parts for p in parts[c][0]]
    described = 0
    if editorial:
        t = steptime._now()
        with steptime.phase("describe_pois"):
            d_step, d_cost = _describe_step(conn, prop, property_id, ai, job_id, summary,
                                            editorial, refresh_sector)
        timings["describe_s"] = state["describe_s"] = round(steptime._now() - t, 2)
        state["describe"] = (d_step, d_cost)
        state["described"] = {id(p) for p in editorial}
        described = int(d_step.get("described") or 0)
        db.job_step(conn, job_id, "describe_pois",
                    {**d_step, "passes": {"preview": _with_duration(
                        d_step, state["describe_s"])}})
    conn.commit()

    # 3. Juge : signal rural/urbain calculé sur TOUTES les fiches connues maintenant
    # (catégories écartées de l'aperçu comprises), fiches de l'aperçu seules jugées.
    known = db.load_pois_for_judge(conn, property_id)
    zone = judge.zone_hint(known)
    pois = [p for p in known if p["category_code"] in cats]
    t = steptime._now()
    with steptime.phase("judge"):
        r = _judge_guest_pois(conn, prop, ai, job_id, summary, True, pois,
                              zone_type=zone)
    timings["judge_s"] = r["duration_s"] = round(steptime._now() - t, 2)
    r["zone"] = zone
    state["judge"] = r
    state["ids"] = set(r["ids"])
    db.job_step(conn, job_id, "judge",
                {**r["step"], "passes": {"preview": _with_duration(
                    r["step"], r["duration_s"])}})
    conn.commit()

    # 3 bis. V2-102a3 : faits réglementaires consommés ICI (après descriptions et juge,
    # avant traduction et publication). Même étape, même appel, même décision.
    if settings.guest_preview_area_facts and facts_last:
        area_facts()

    # 4. Traduction (reportée à la fin si l'appel réputé a déjà rendu : elle retarderait
    # le guide complet). V2-102a2 : vers la seule langue du client si elle est connue.
    tr: dict = {}
    targets, why_not = _preview_translate_plan(prop, preview_lang, conn)
    if not translate_preview:
        tr["translate_deferred"] = "traduction confiée à la fin par l'appelant"
    elif settings.guest_preview_translate == "0":
        tr["translate_deferred"] = "réglage CASAGUIDE_GUEST_PREVIEW_TRANSLATE=0"
    elif why_not:
        tr["translate_deferred"] = why_not
    elif ahead is not None and ahead.finished(REPUTED_FACT_TYPE):
        tr["translate_deferred"] = "appel réputé déjà fini — reportée à la fin"
        _progress("  ⚠ aperçu : traduction reportée à la fin (appel réputé déjà fini)")
    else:
        t = steptime._now()
        try:
            with steptime.phase("preview_translate"):
                res = _preview_translate(property_id, ai, targets)
            tr["translated"] = int(res.get("translated") or 0)
            tr["translate_langs"] = list((res.get("langs") or {}).keys())
            if res.get("job_id"):
                tr["translate_job_id"] = str(res["job_id"])
        except Exception as exc:  # noqa: BLE001 — la fin retraduira le manquant
            log.warning("Traduction de l'aperçu (%s) en échec : %s", property_id, exc)
            tr["translate_error"] = overpass._short(f"{type(exc).__name__}: {exc}")
        timings["translate_s"] = round(steptime._now() - t, 2)

    # 5. Publication : faits disponibles maintenant, étape `preview`.
    mem = prop.get("_mem")
    if mem is not None and mem.used:
        db.save_property_fact_ids(conn, property_id, mem.used)
    db.publish_property(conn, property_id, "preview")
    state["published"] = True
    jstep = r["step"]
    now = steptime._now()
    at_s = round(now - clk.t0, 2) if clk is not None else None
    done_at = ahead.done_at(REPUTED_FACT_TYPE) if ahead is not None else None
    reputed_done_s = (round(done_at - clk.t0, 2)
                      if done_at is not None and clk is not None else None)
    db.job_step(conn, job_id, "preview", {
        "applied": True, "at_s": at_s, **note,
        **({"later": later} if later else {}),
        "described": described, "judged": jstep["judged"],
        "approved": jstep["approved"], "rejected": jstep["rejected"],
        "translated": tr.get("translated", 0),
        **{k: v for k, v in tr.items() if k != "translated"},
        "area_fact_ids": sorted((mem.used if mem is not None else {}).keys()),
        "zone_hint": zone,
        "area_facts_s": timings.get("area_facts_s"),
        "area_facts_call_s": timings.get("area_facts_call_s"),
        "area_facts_done_s": timings.get("area_facts_done_s"),
        "area_facts_wait_s": timings.get("area_facts_wait_s"),
        "describe_s": timings.get("describe_s"),
        "judge_s": timings.get("judge_s"),
        "translate_s": timings.get("translate_s"),
        "reputed_done_s": reputed_done_s,
        "duration_s": round(now - t0, 2)})
    conn.commit()
    _progress(f"  ✓ aperçu publié à {at_s} s : {jstep['approved']} fiche(s), "
              f"{len(plan['pending'])} catégorie(s) en préparation")
    return state


def _with_duration(step: dict, duration_s: float | None) -> dict:
    """Journal d'UNE passe avec sa durée (V2-102a2). Seulement dans `passes` : la durée
    de l'étape entière est posée par `steptime` (`db.job_record_timing`)."""
    return step if duration_s is None else {**step, "duration_s": duration_s}


def _area_facts_step(conn, prop: dict, property_id: str, job_id: str, summary: dict,
                     ai) -> None:
    """4a. Faits RÉGLEMENTAIRES (urgences, tri, bruit) — V2-97 : clé = pays + COMMUNE
    OFFICIELLE du point, quelle que soit la saisie. Règle de fraîcheur inchangée : les
    trois présents et de moins de 180 jours. Non best-effort (fondation du guide).
    V2-102a : extraite telle quelle pour être consommée avant l'aperçu."""
    mem = prop["_mem"]
    reg_ages = [mem.get(conn, ft)[1] for ft in sector.REGULATORY_FACT_TYPES]
    reg_note = mem.note(sector.REGULATORY_FACT_TYPES[0])
    if any(a is None or a > _REGULATORY_MAX_AGE_DAYS for a in reg_ages):
        why = "absent" if all(a is None for a in reg_ages) else "stale"
        facts, meta = _web_call(prop, "area_facts",
                                claude_enrich.fetch_area_facts,
                                _commune_label(prop), prop["country_code"], ai)
        mem.put_many(conn, facts, settings.anthropic_model)
        db.record_cost(conn, property_id, job_id, "anthropic",
                       "area_facts", meta["units"], meta["cost_cts"])
        summary["cost_cts"] += meta["cost_cts"]
        db.job_step(conn, job_id, "area_facts",
                    {"ok": True, "source": "fresh", "why": why,
                     "cost_cts": round(meta["cost_cts"], 2), **reg_note})
        _progress(f"  ✓ données locales (urgences/tri/bruit) — "
                  f"{meta['cost_cts']:.2f} ct")
    else:
        db.job_step(conn, job_id, "area_facts",
                    {"ok": True, "source": "memory",
                     "age_days": max(reg_ages), **reg_note})
    summary["area_facts"] = True
    conn.commit()


def _describe_step(conn, prop: dict, property_id: str, ai, job_id: str, summary: dict,
                   pois: list[dict], refresh_sector: bool) -> tuple[dict, float]:
    """4b. Descriptions courtes des POI éditoriaux — BEST-EFFORT (V2-37 1bis) : une
    réponse non parsable ne tue plus le JOB (Ardon 16/08). SAVEPOINT comme 4c/4d :
    l'échec est journalisé (compteur + raison), le coût des essais est comptabilisé, et
    le pipeline continue. V2-102a : extraite telle quelle (appelée une fois, ou deux :
    aperçu puis fin) ; rend le journal écrit et le coût exact de l'appel."""
    try:
        with conn.transaction():
            # V2-99b : mémoire par lieu (chemin voyageur seul) — les
            # lieux repris ne sont pas redemandés ; la SORTIE de l'appel
            # est mémorisée (vides compris). Hors voyageur : inchangé.
            n_desc, meta, pm = place_memory.describe(
                conn, prop, pois,
                lambda lst: claude_enrich.describe_pois(
                    lst, _label(prop), prop["country_code"], ai),
                refresh=refresh_sector)
            # V2-102a (décision 5/12) : catégories dans l'ordre de la liste, jamais
            # celui d'un ensemble (graine tirée au démarrage) — un lieu partagé entre
            # deux catégories décrites gardait le trajet d'une catégorie tirée au sort.
            for code in dict.fromkeys(p["category"] for p in pois):
                db.upsert_pois(conn, property_id, code,
                               [p for p in pois
                                if p["category"] == code],
                               country_code=prop.get("country_code"))
            if meta.get("attempts") or pm is None:
                db.record_costs(conn, property_id, job_id, "anthropic",
                                "describe_pois", meta["attempts"])
            summary["cost_cts"] += meta["cost_cts"]
            step = {"ok": True, "described": n_desc,
                    "cost_cts": round(meta["cost_cts"], 2),
                    **({} if pm is None else {"place_memory": pm})}
            db.job_step(conn, job_id, "describe_pois", step)
        _progress(f"  ✓ descriptions : {n_desc} POI — "
                  f"{meta['cost_cts']:.2f} ct"
                  + ("" if pm is None else
                     f" (mémoire : {pm['reused'] + pm['reused_empty']} "
                     f"repris, {pm['asked']} demandés)"))
        return step, meta["cost_cts"]
    except Exception as de_exc:  # noqa: BLE001 — best-effort
        log.warning("Descriptions (%s) non résolues : %s",
                    prop["city"], de_exc)
        c = _record_failed_call_cost(conn, property_id, job_id,
                                     "describe_pois", de_exc)
        summary["cost_cts"] += c
        step = {"ok": False, "described": 0,
                "error": overpass._short(str(de_exc)),
                "cost_cts": round(c, 2)}
        db.job_step(conn, job_id, "describe_pois", step)
        conn.commit()
        _progress(f"  ⚠ descriptions non résolues : "
                  f"{overpass._short(str(de_exc))} ({c:.2f} ct)")
        return step, c


def _nominatim_job_cache(fn):
    """V2-79b : un job = un cache des requêtes Nominatim identiques (le centroïde d'une
    commune ne change pas pendant un run — il était redemandé une fois PAR pick)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        # V2-116 : et une session du second recours (hors jeu après trois échecs, compteurs).
        with geocode.request_cache(), geocode_fallback.session():
            return fn(*args, **kwargs)
    return wrapper


@_nominatim_job_cache
@_timed
def run(property_id: str, *, use_claude: bool = True, trigger: str = "manual",
        only_categories: set[str] | None = None,
        job_id: str | None = None,
        http_client: httpx.Client | None = None,
        anthropic_client: anthropic.Anthropic | None = None,
        overture_fetch: Callable[[float, float, int], list[dict]] | None = None,
        refresh_sector: bool = False, translate_preview: bool = False,
        preview_lang: str | None = None,
        publish_stage: str | None = "complete",
        service_complete_only: frozenset | None = None) -> dict:
    """Exécute le pipeline pour un logement. Retourne un résumé.

    Si `job_id` est fourni (job 'pending' pré-créé par l'API pour renvoyer un
    identifiant immédiat), il est réutilisé ; sinon un nouveau job est créé.

    V2-102a : `translate_preview` — l'appelant traduira le guide à la fin (orchestrateur
    du guide voyageur) ; l'aperçu peut alors être traduit avant sa publication.
    V2-102a2 : `preview_lang` — langue du client (commande) ; l'aperçu n'est alors
    traduit que vers elle (`CASAGUIDE_GUEST_PREVIEW_TRANSLATE=1`). None : toutes.

    V2-107 : `publish_stage` — étape posée par le juge d'un guide voyageur (« complete »,
    défaut = chemin d'avant) ; None = l'orchestrateur publie lui-même après la traduction
    (retenue d'un guide incomplet). `service_complete_only` — RELANCE CIBLÉE : None =
    complétion 4c normale ; un ensemble = 4c limitée à ces catégories (celles dont la
    complétion était EN PANNE) ; vide = 4c sautée. Une relance ne paie jamais la
    complétion des fiches déjà retenues (Dublin, 6/12 : ~280 ct sur 560).
    """
    summary: dict = {"pois": 0, "categories": {}, "area_facts": False,
                     "cost_cts": 0.0, "services_completed": 0, "babysitters": 0,
                     "markets_created": 0, "local_commerces_created": 0,
                     "duplicates_merged": 0,
                     "rental_web_kept": 0, "hard_cap_dropped": 0,
                     "network_dropped": 0, "service_dropped": 0,
                     "service_qualified": 0,
                     "overture_added": 0, "overture_contacts": 0,
                     "editorial_found": 0, "editorial_added": 0,
                     "editorial_skipped": 0, "editorial_persisted": 0}
    # OPS-4 Pièce 4 (sortie propre) : si le client Anthropic est créé ICI (CLI), il
    # DOIT être fermé — son pool de connexions httpx, laissé ouvert, empêchait le
    # process de rendre la main après le commit final (~1 h de terminal muet le 12/08).
    # Fermé dans le `finally` de l'étape (ci-dessous), quel que soit le dénouement.
    ai: anthropic.Anthropic | None = None
    owns_ai = False
    # V2-102a : état de la passe de l'APERÇU (guide voyageur) — vide si elle n'a pas eu
    # lieu : chemin d'avant la mission à l'identique.
    preview: dict = {}

    with db.connect() as conn:
        prop = db.load_property(conn, property_id)
        # V2-104 : collectes parties sans pays (refusé par la recherche web).
        prop["_web_loc"] = web_location.JobLog()
        # V2-101 : compté AVANT toute étape qui écrit des fiches — seule une PREMIÈRE
        # génération (aucune fiche) peut réordonner la boucle de moisson.
        had_pois = db.property_has_pois(conn, property_id)
        if job_id is None:
            job_id = db.job_start(conn, property_id, trigger)
        else:
            db.job_mark_running(conn, job_id)
        conn.commit()
        # Journal V2-92 : une exécution = un lot, auteur `system`, rattachée au job.
        # Lié à la CONNEXION (reposé à chaque transaction : le pipeline valide ~30 fois).
        batch_id = str(uuid.uuid4())
        journal.bind(conn, "system", batch_id=batch_id, job_id=job_id)
        _progress(f"▶ Enrichissement {prop.get('name') or property_id} "
                  f"({prop['city']}, {prop['country_code']}) — job {job_id}, lot {batch_id}")

        try:
            # ── 1. Géocodage ────────────────────────────────────────────────
            steptime.begin("geocode")
            if prop["lat"] is None:
                geo = geocode.geocode(
                    country_code=prop["country_code"], client=http_client,
                    street=prop["address_line1"], postalcode=prop["postal_code"],
                    city=prop["city"])
                db.save_geocode(conn, property_id, geo["lat"], geo["lon"],
                                geo["source"], geo["accuracy"])
                prop["lat"], prop["lon"] = geo["lat"], geo["lon"]
                # V2-46 : commune/CP incohérents avec la saisie (rue homonyme) → NE PAS
                # moissonner (132 POI hors sujet, cas CASA MURCIA). La position est
                # enregistrée en 'mismatch' pour l'ajustement propriétaire, et le job
                # s'arrête proprement (échec motivé, aucune corruption).
                if geo["accuracy"] == "mismatch":
                    mm = geo.get("mismatch")
                    reason = mm.message_fr() if mm is not None else \
                        "commune/code postal incohérents avec la saisie"
                    db.job_step(conn, job_id, "geocode",
                                {"ok": False, "accuracy": "mismatch", "reason": reason})
                    conn.commit()
                    _progress(f"  ✖ géocodage incohérent : {reason}")
                    raise geocode.GeocodeError(reason)
                db.job_step(conn, job_id, "geocode",
                            {"ok": True, "accuracy": geo["accuracy"]})
                _progress(f"  ✓ géocodage : {geo['accuracy']} "
                          f"({geo['lat']:.4f}, {geo['lon']:.4f})")
            else:
                db.job_step(conn, job_id, "geocode", {"ok": True, "skipped": True})
                _progress("  ✓ géocodage : déjà positionné")
            conn.commit()  # progression visible en temps réel
            steptime.end("geocode")
            origin = (prop["lat"], prop["lon"])

            # ── 1bis. Lieu du point (V2-97) : commune officielle + libellé, par UN
            # géocodage inverse. Colonnes SYSTÈME de la fiche — `city` et l'adresse
            # saisis ne sont jamais réécrits. Échec → repli sur la saisie, noté.
            with steptime.phase("place"):
                place, place_src = _place_of(conn, prop, http_client)
                if place_src == "reverse":
                    db.save_property_place(conn, property_id, place)
                db.job_step(conn, job_id, "place",
                            {"ok": place_src == "reverse", "source": place_src,
                             "commune": place["commune"],
                             "commune_norm": place["commune_norm"],
                             "label": place["label"],
                             **({} if place_src == "reverse" else
                                {"fallback": "géocodage inverse en échec : clé = "
                                             "saisie normalisée"})})
                conn.commit()
            _progress(f"  ✓ lieu : {place['label']} (commune {place['commune']}, "
                      f"{'géocodage inverse' if place_src == 'reverse' else 'repli saisie'})")

            # Client Claude créé TÔT : la découverte web des loueurs (V2-44 volet 2)
            # en a besoin DANS la boucle de catégories (fusion avant la passe V2-40),
            # bien avant l'étape 4. Sans use_claude il reste None. Fermé dans le
            # `finally` (owns_ai) — un client PASSÉ n'est jamais fermé par le pipeline.
            if use_claude:
                ai = anthropic_client or anthropic.Anthropic(
                    api_key=os.environ["ANTHROPIC_API_KEY"])
                owns_ai = anthropic_client is None

            # ── 2 + 3. POI Overpass puis distances ─────────────────────────
            # Overpass : une requête par palier de rayon (union de sélecteurs),
            # résultats re-ventilés par catégorie via leurs tags (perf, M-01).
            categories = db.load_categories(conn)
            hidden = set(settings.hidden_poi_categories())   # V2-96 : chicha supprimée
            wanted = [c for c in categories
                      if (not only_categories or c["code"] in only_categories)
                      and c["code"] not in overpass.CLAUDE_ONLY_CATEGORIES
                      and c["code"] not in hidden
                      # V2-88 : pas de rubrique tabac hors pays à réseau licencié.
                      and (c["code"] != "tobacco"
                           or claude_enrich.tobacco_rubric_applies(prop.get("country_code")))]
            with steptime.phase("overpass"):
                grouped, failed_categories, harvest = overpass.fetch_grouped(
                    [c for c in wanted if c["code"] != "airport"],
                    origin[0], origin[1], client=http_client,
                    # Nom local pour le chauffeur (V2-66) : langue du pays → capture du
                    # nom/adresse en écriture d'origine (JP → name:ja…), non latin.
                    country_lang=overpass.country_language(prop.get("country_code")),
                    country_code=prop.get("country_code"))     # V2-87 : par pays
            # V2-96 : l'aéroport suit sa propre règle (vols réguliers, OurAirports local).
            if any(c["code"] == "airport" for c in wanted):
                with steptime.phase("airports"):
                    _harvest_airports(conn, job_id, prop, origin, http_client,
                                      grouped, failed_categories, harvest)

            # ── V2-52 volet 1 : acquisition Overture (une seule extraction bbox) ──
            # Décision de sources (benchmark 2026-09-09) : OSM le factuel, Overture le
            # commercial. Best-effort ABSOLU : tout échec (S3/duckdb/mapping) est tracé
            # et le pipeline CONTINUE sur OSM seul (jamais un job cassé par la source
            # secondaire). Gardé par le flag `overture_enabled` (dark-launch).
            fetch_ovt = overture_fetch or (
                _default_overture_fetch if settings.overture_enabled else None)
            overture_by_code: dict[str, list[dict]] = {}
            wanted_scope = {c["code"] for c in wanted} & fusion.SCOPE
            steptime.begin("overture")
            if fetch_ovt is not None and wanted_scope:
                try:
                    max_r = min(settings.overture_bbox_max_radius_m,
                                max(c["default_radius_m"] for c in wanted
                                    if c["code"] in wanted_scope))
                    raw = fetch_ovt(origin[0], origin[1], max_r)
                    trace = None
                    if isinstance(raw, tuple):          # fetcher de production (V2-84)
                        raw, trace = raw
                    cmap = overture.load_category_map()
                    for v in raw:
                        code = overture.map_overture_place(v, cmap)   # V2-79c
                        if code in fusion.SCOPE:
                            overture_by_code.setdefault(code, []).append(v)
                    mapped = sum(len(x) for x in overture_by_code.values())
                    step = {"ok": True, "fetched": len(raw), "mapped": mapped,
                            "by_category": {k: len(v)
                                            for k, v in overture_by_code.items()}}
                    # V2-84 — TRAÇABILITÉ : d'où l'on a lu, et un cache périmé se VOIT.
                    if trace:
                        step.update({k: trace[k] for k in
                                     ("source", "zone", "release", "age_days", "seconds")
                                     if k in trace})
                        step["read_from"] = _overture_source_note(trace)
                        if trace.get("stale"):
                            step["stale"] = True
                            step["warning"] = (
                                f"cache Overture de plus de "
                                f"{settings.overture_cache_max_age_days} j — reconstruire "
                                f"(ops/overture_cache.py --zone {trace.get('zone')})")
                        summary["overture_source"] = step["read_from"]
                    db.job_step(conn, job_id, "overture", step)
                    _progress(f"  ✓ Overture : {len(raw)} lieu(x), "
                              f"{mapped} en périmètre commercial"
                              + (f" — {step['read_from']}" if trace else ""))
                except Exception as exc:  # noqa: BLE001 — dégradation douce sur OSM seul
                    # V2-79c : la dégradation reste douce, mais elle se VOIT — step
                    # `unavailable` + `summary.overture_error`, repris dans les
                    # quality_notes du guide voyageur (avant : une ligne de journal que
                    # personne ne lisait, et des guides sans contacts commerciaux).
                    err = overpass._short(str(exc), 300)
                    summary["overture_error"] = err
                    log.warning("Overture indisponible — OSM seul : %s", err)
                    db.job_step(conn, job_id, "overture",
                                {"ok": False, "unavailable": True, "error": err})
                    _progress(f"  ⚠ Overture indisponible "
                              f"({overpass._short(str(exc))}) — OSM seul")
                    overture_by_code = {}
                conn.commit()
            steptime.end("overture")

            # ── V2-97 : DENSITÉ du secteur, mesurée UNE fois et TÔT — avant les passes
            # web de la boucle (loueurs, règles de service, sélection éditoriale) qui en
            # ont besoin pour leur rayon de partage. Même mesure que V2-81 (vivier OSM non
            # plafonné ou Overture, lieux de sortie nommés dans 5 km) ; le vivier est
            # repris par la passe éditoriale (jamais redemandé). Échec → densité inconnue
            # → rayon de base.
            if use_claude:
                with steptime.phase("sector"):
                    try:
                        pool = overpass.fetch_named_sorties(origin[0], origin[1],
                                                            client=http_client)
                    except Exception as exc:  # noqa: BLE001 — jamais bloquant
                        log.warning("Vivier des sorties indisponible : %s", exc)
                        pool = []
                    summary["_sorties_pool"] = pool
                    density, density_src = _sorties_density(pool, overture_by_code, origin)
                    if density <= 0:
                        density_src = "none"
                    prop["_mem"] = SectorMemory(
                        country_code=prop["country_code"], lat=origin[0], lon=origin[1],
                        density=density or None, place=place,
                        density_source=density_src, place_source=place_src)
                    db.job_step(conn, job_id, "sector",
                                {"ok": True, **prop["_mem"].describe(),
                                 "osm_pool": len(pool)})
                    conn.commit()
                _progress(f"  ✓ secteur : densité {density} ({density_src}) → rayon de "
                          f"partage {prop['_mem'].radius_m} m")
                # V2-100 : collectes web ANTICIPÉES — tout ce qu'il faut à leurs appels
                # (mémoire de secteur, libellé du lieu, densité) existe désormais.
                # Plafond 1 : `_launch_web_ahead` ne fait rien (aucun fil, aucune décision).
                prop["_web_ahead"] = web_ahead.WebAhead()
                with steptime.phase("web_ahead"):
                    launched = _launch_web_ahead(
                        conn, prop, ai, summary, {c["code"] for c in wanted},
                        overture_by_code, origin, refresh_sector, had_pois=had_pois)
                if launched:
                    _progress(f"  ✓ collectes web lancées en arrière-plan "
                              f"({prop['_web_ahead'].limit} à la fois) : "
                              + ", ".join(launched))
            else:
                prop["_mem"] = SectorMemory(
                    country_code=prop["country_code"], lat=origin[0], lon=origin[1],
                    density=None, place=place, place_source=place_src)

            all_editorial: list[dict] = []
            # V2-73 : union des POI moissonnés (nom+position), source du 1er échelon de
            # la cascade STRICTE de placement des activités (appariement de NOM contre
            # OSM/Overture — une activité « surf/plage du Gurp » se pose sur la fiche
            # plage déjà récoltée plutôt que d'être re-géocodée).
            all_harvested: list[dict] = []
            capped_empty: set[str] = set()   # V2-44 v3 : vidées par le plafond de pertinence
            steptime.begin("harvest")

            def _harvest_one(cat: dict) -> tuple[list[dict], list[dict]]:
                """Une catégorie de la moisson (corps de boucle d'avant V2-101, inchangé) :
                rend sa part de `all_editorial` et de `all_harvested`, que l'appelant
                assemble dans l'ordre de `wanted` quel que soit l'ordre de traitement."""
                editorial: list[dict] = []
                harvested: list[dict] = []
                code = cat["code"]
                pois = grouped.get(code) or []
                if pois:
                    try:
                        _distances(origin, pois, client=http_client)
                    except Exception as exc:
                        # Un échec de distances ne doit pas faire perdre la catégorie :
                        # on la trace (ré-enrichissable) ; on garde une éventuelle
                        # découverte web (loueurs) qui a, elle, ses distances.
                        failed_categories[code] = f"{type(exc).__name__}: {exc}"[:120]
                        pois = []
                    for p in pois:
                        p["category"] = code
                # ── V2-44 volet 2 : découverte web des LOUEURS ────────────────
                # Le loueur du village (Kassteele) est ABSENT d'OSM → introuvable
                # par les tags. Une recherche web (avec preuve) le trouve, on le
                # géocode et on le fusionne AVEC l'OSM avant la passe V2-40 (un
                # loueur trouvé des deux côtés ne fait qu'une fiche, le web — qui
                # apporte tél+site — gagne souvent).
                if code == "rental" and use_claude and ai is not None:
                    with steptime.phase("rental_web"):
                        pois = pois + _discover_web_rentals(
                            conn, prop, origin, ai, job_id, http_client, summary,
                            refresh_sector,
                            radius_m=cat.get("max_radius_m") or cat["default_radius_m"])
                # ── V2-52 volet 1 : fusion Overture (contacts + comblement) ──
                # Gain 3 : enrichir les contacts des POI OSM appariés (tél/site NULL).
                # Gain 1 : `atm` AUGMENTÉ des banques Overture (toujours). Gain 2 : les
                # autres catégories commerciales COMBLÉES seulement si vides/sous le
                # minimum. Les candidats ajoutés reçoivent leurs distances puis passent
                # par TOUTE la chaîne (pertinence, dédup V2-40, règles V2-50, upsert).
                ovt_contributed = False
                ovt = overture_by_code.get(code) or []
                if ovt and code in fusion.SCOPE:
                    today = _dt.date.today().isoformat()
                    pois, enriched, consumed = fusion.enrich_osm_contacts(
                        pois, ovt, today=today)
                    summary["overture_contacts"] += enriched
                    min_needed = overpass.target_for(code).min_results
                    if code == "atm" or len(pois) < min_needed:
                        radius_m = cat.get("max_radius_m") or cat["default_radius_m"]
                        fill = fusion.build_fill_candidates(
                            ovt, consumed, code=code, lat0=origin[0], lon0=origin[1],
                            radius_m=radius_m, limit=settings.max_pois_per_category,
                            today=today)
                        if fill:
                            try:
                                _distances(origin, fill,
                                                           client=http_client)
                            except Exception:  # noqa: BLE001 — garde crow_m en repli
                                pass
                            pois = pois + fill
                            summary["overture_added"] += len(fill)
                            ovt_contributed = True
                # ── V2-44 volet 3 : plafond de PERTINENCE ────────────────────
                # Retire les résultats amenés par l'escalade (hors rayon de préférence)
                # trop LOIN EN ROUTE pour combler le quota — un commissariat à 30 min
                # quand le quota vise le plus proche (le drive_min vient d'être calculé).
                # Mieux vaut une catégorie honnête (voire vide, signalée) que remplie de
                # lieux inutiles.
                if pois:
                    tgt = overpass.target_for(code)
                    pois, capped = overpass.apply_drive_cap(
                        pois, cat["default_radius_m"], tgt.hard_cap_drive_min)
                    if capped:
                        summary["hard_cap_dropped"] += capped
                        if not pois:            # la catégorie devient vide PAR le cap
                            capped_empty.add(code)
                # V2-56 : une catégorie « sorties » VIDE côté OSM/Overture (le cas
                # constaté : bars/restos réputés absents d'OSM) doit tout de même
                # atteindre la passe éditoriale ci-dessous — on ne `continue` pas.
                is_guest_sorties = (prop.get("guest_guide") and use_claude
                                    and ai is not None
                                    and code in claude_enrich.EDITORIAL_SORTIES)
                if not pois and not is_guest_sorties:
                    return editorial, harvested
                # ── Dédoublonnage à la suggestion (V2-40) ────────────────────
                # OSM porte le même lieu en plusieurs éléments (Alicante « (ALC) »
                # + « Miguel Hernández », gare bilingue…) — et un loueur peut venir
                # d'OSM ET du web. On dédoublonne le lot (le mieux renseigné survit)
                # PUIS on retire ce qui double une fiche déjà arbitrée — jamais un
                # successeur légitime (sentinelle XiaoWu).
                # V2-96 : les aéroports retenus sont déjà UN par code IATA — la dédup
                # du lot (noms proches « Aeropuerto de … ») pourrait en fusionner deux.
                in_batch = 0
                if code != "airport":
                    pois, in_batch = dedup.deduplicate(pois)
                existing = db.existing_pois_for_dedup(conn, property_id, code)
                pois, vs_existing = dedup.filter_against_existing(pois, existing)
                summary["duplicates_merged"] += in_batch + vs_existing
                # V2-44/V2-89 : plafond aux N plus proches (tabac ; plus l'aéroport, V2-96).
                pois = _cap_by_travel(code, pois)
                # V2-44 volet 2 : rental a DEUX sources (OSM + web) → réconcilie avec
                # les fiches suggested d'un AUTRE source_ref pour ne jamais laisser un
                # doublon inter-run quand le gagnant OSM/web bascule.
                if code == "rental":
                    existing_sugg = db.existing_suggested_pois(conn, property_id, code)
                    pois, stale_ids = dedup.reconcile_suggested(pois, existing_sugg)
                    db.delete_pois(conn, stale_ids)
                # ── V2-50 : contactabilité + qualification des SERVICES ──────
                # Un loueur/taxi/laverie sans tél NI site NI sous-type est du bruit —
                # mais on cherche son contact/offre sur le web AVANT de le retirer (le cas
                # Gregorio : « loue fourgonnettes/camions »). Best-effort.
                if use_claude and code in settings.service_rule_categories:
                    with steptime.phase(f"service_rules_{code}"):
                        pois = _apply_service_rules_step(
                            conn, code, pois, prop, ai, job_id, summary,
                            _dt.date.today().isoformat(), refresh_sector)
                    if not pois:
                        return editorial, harvested
                # ── V2-56 : sélection éditoriale « sorties » (GUIDE VOYAGEUR) ──
                # OSM/Overture pauvres sur le commercial touristique + aucun signal de
                # notoriété → on ajoute les adresses RÉPUTÉES (blogs/presse/guides),
                # appariées à OSM/Overture (contacts, position sûre) ou géocodées. Un
                # pick apparié marque la fiche existante ; un pick nouveau entre. Puis
                # cap ENRICHI (restaurant 10, bar 8, cafe 6). Les guides propriétaires
                # ne changent pas (curation humaine). Le juge (guest) passe derrière.
                guest_capped = False
                if is_guest_sorties:
                    # A. Découvrir, positionner et MÉMORISER pour le secteur — une seule
                    # fois par run, les trois catégories ensemble, picks + marqueur dans
                    # la même transaction (V2-79). Appariement de nom contre la moisson
                    # OSM/Overture BRUTE de chaque catégorie.
                    with steptime.phase("reputed_sorties"):
                        _discover_editorial_sorties(
                            conn, prop, ai, job_id, summary,
                            refresh_sector=refresh_sector, grouped=grouped,
                            overture_by_code=overture_by_code, origin=origin,
                            http_client=http_client)
                    # B. Consommer l'UNION mémorisée du secteur (frais + anciens < 90 j).
                    memory = db.sector_editorial_picks(
                        conn, summary.get("_editorial_sector"), code,
                        settings.reputed_max_age_days)
                    if memory:
                        pois, n_ed = _merge_sector_picks(
                            pois, memory, origin, http_client,
                            preferred_m=cat["default_radius_m"],
                            hard_cap=overpass.target_for(code).hard_cap_drive_min,
                            country_code=prop.get("country_code"))
                        summary["editorial_added"] = (
                            summary.get("editorial_added", 0) + n_ed)
                    pois = _cap_guest_sorties(pois, settings.guest_sorties_target(code))
                    guest_capped = True
                # V2-52 : quand Overture a AUGMENTÉ la catégorie (atm, comblement),
                # replafonner aux plus pertinents (banques devant crypto, proche devant
                # lointain) — l'union OSM+Overture peut dépasser le plafond de moisson.
                # Jamais appliqué sur une catégorie OSM seule (déjà plafonnée) →
                # non-régression des catégories pleines. (Le cap guest a déjà tranché.)
                if ovt_contributed and not guest_capped:
                    pois = fusion.cap_after_fusion(pois, settings.max_pois_per_category)
                # V2-74b : dédup INTER-SOURCES par cœur de nom, APRÈS la fusion des picks
                # éditoriaux (OSM + web à positions distinctes que la dédup par distance
                # rate : « Le Canoé »/« Restaurant Le Canoe »). Position OSM préférée au web.
                pois, name_merged = dedup.dedupe_name_core(pois)
                summary["duplicates_merged"] += name_merged
                if code in settings.describe_categories:
                    editorial.extend(pois)
                # V2-73 : mémorise nom+position (+ catégorie, V2-73g : lien « voir dans le
                # guide ») pour l'appariement des activités — seules les fiches géolocalisées
                # servent de cible d'ancrage.
                harvested.extend(
                    {"name": p.get("name"), "lat": p.get("lat"), "lon": p.get("lon"),
                     "category": code}
                    for p in pois if p.get("lat") is not None and p.get("lon") is not None)
                n = db.upsert_pois(conn, property_id, code, pois,
                                   country_code=prop.get("country_code"))
                summary["categories"][code] = n
                summary["pois"] += n
                conn.commit()  # les POI de cette catégorie sont acquis
                db.job_step(conn, job_id, "overpass",
                            {"ok": False, "in_progress": code,
                             "pois": summary["pois"], "failed": failed_categories})
                conn.commit()
                return editorial, harvested

            # V2-101 : pendant l'appel des adresses réputées, d'abord les catégories
            # indépendantes des « sorties » (`harvest_order`) ; résultat réassemblé dans
            # l'ordre de `wanted` (listes, clés de `summary`, `categories`, échecs).
            ahead = prop.get("_web_ahead")
            order, reorder_note = harvest_order(
                wanted, grouped, had_pois=had_pois,
                reputed_pending=ahead is not None and ahead.pending(REPUTED_FACT_TYPE))
            if ahead is not None:
                ahead.reordered = reorder_note or {
                    "applied": False, "reason": "aucun appel réputé en attente"}
            if reorder_note and reorder_note.get("applied"):
                _progress("  ✓ moisson pendant l'attente des adresses réputées : "
                          + ", ".join(reorder_note["advanced"]))
            tracked = (summary, summary["categories"], failed_categories)
            keys_before = [list(d) for d in tracked]
            created: dict[str, list[list]] = {}
            parts: dict[str, tuple[list[dict], list[dict]]] = {}
            # V2-102a : l'aperçu se prépare entre la passe anticipée (catégories
            # avancées) et la seconde passe (catégories retenues), pendant l'attente.
            pv_note = _preview_wanted(prop, use_claude, ai, reorder_note)
            # V2-102a2 : l'aperçu passe AVANT les catégories avancées à règle de service
            # (et celles qui leur sont liées) — ordre : avancées sans elles, aperçu, elles,
            # retenues. Chaque groupe dans l'ordre de `wanted` ; tout est réassemblé dans
            # l'ordre de `wanted` ci-dessous, comme pour V2-101.
            svc_after = (preview_after(wanted, grouped, reorder_note,
                                       settings.guest_preview_after)
                         if pv_note is None else [])
            after_codes = {a["category"] for a in svc_after}
            advanced = set((reorder_note or {}).get("advanced") or [])
            if after_codes:
                early = [c for c in order if c["code"] in advanced]   # ordre de `wanted`
                order = ([c for c in early if c["code"] not in after_codes]
                         + [c for c in early if c["code"] in after_codes]
                         + [c for c in order if c["code"] not in advanced])
            in_preview = advanced - after_codes
            for cat in order:
                if pv_note is None and not preview and cat["code"] not in in_preview:
                    preview = _guest_preview_pass(
                        conn, prop, property_id, ai, job_id, summary, wanted=wanted,
                        reorder_note=reorder_note, parts=parts, harvest=harvest,
                        origin=origin, refresh_sector=refresh_sector,
                        translate_preview=translate_preview, service_after=svc_after,
                        preview_lang=preview_lang)
                keys0 = [set(d) for d in tracked]
                parts[cat["code"]] = _harvest_one(cat)
                created[cat["code"]] = [[k for k in d if k not in k0]
                                        for d, k0 in zip(tracked, keys0)]
            for cat in wanted:
                ed, hv = parts[cat["code"]]
                all_editorial.extend(ed)
                all_harvested.extend(hv)
            if pv_note is not None and pv_note.get("reason"):
                db.job_step(conn, job_id, "preview", pv_note)
                conn.commit()
            elif pv_note is None and not preview:
                db.job_step(conn, job_id, "preview",
                            {"applied": False, "reason": "aucune catégorie retenue"})
                conn.commit()
            if order is not wanted:
                for n, d in enumerate(tracked):
                    _restore_key_order(d, keys_before[n],
                                       [created[c["code"]][n] for c in wanted])
            steptime.end("harvest")
            summary["failed_categories"] = failed_categories
            # V2-44 : catégories SANS résultat (rien trouvé, mais pas une erreur) —
            # celles vides à la moisson (volet 1) ET celles VIDÉES par le plafond de
            # pertinence (volet 3). Une catégorie qui a fini avec des POI (ex. rental
            # garni par le web) n'est PAS vide, même si l'OSM n'a rien donné.
            empty_categories = sorted(
                (set(harvest.get("empty") or []) | capped_empty)
                - set(summary["categories"]))
            summary["empty_categories"] = empty_categories
            summary["generic_dropped"] = harvest.get("generic_dropped", 0)
            summary["network_dropped"] = harvest.get("network_dropped", 0)
            # Densité déduite de la moisson (V2-68 p3) : sert au PLANCHER VITAL (p4) —
            # une zone urbaine sans hôpital/pharmacie/police proche = mauvais ancrage.
            summary["dense"] = bool(harvest.get("dense"))
            # V2-100 : le besoin des commerces de village est connu — leur appel part.
            if use_claude and prop.get("_web_ahead") is not None \
                    and prop["_web_ahead"].enabled:
                with steptime.phase("web_ahead"):
                    _launch_local_commerces_ahead(
                        conn, prop, ai, summary, {c["code"] for c in wanted},
                        all_harvested, origin, refresh_sector)
            db.job_step(conn, job_id, "overpass",
                        {"ok": not failed_categories or summary["pois"] > 0,
                         "pois": summary["pois"],
                         "duplicates_merged": summary["duplicates_merged"],
                         "empty": empty_categories,
                         "generic_dropped": summary["generic_dropped"],
                         "network_dropped": summary["network_dropped"],
                         "hard_cap_dropped": summary["hard_cap_dropped"],
                         "failed": failed_categories})
            db.job_step(conn, job_id, "distances", {"ok": True})
            conn.commit()
            _dead_links_start(conn, prop)          # V2-118 (sans effet à 0)
            _progress(f"  ✓ Overpass : {summary['pois']} POI"
                      + (f", {summary['duplicates_merged']} doublon(s) fusionné(s)"
                         if summary["duplicates_merged"] else "")
                      + (f", {summary['generic_dropped']} sans-nom écarté(s)"
                         if summary["generic_dropped"] else "")
                      + (f", {summary['network_dropped']} station(s) réseau réduite(s)"
                         if summary["network_dropped"] else "")
                      + (f", {summary['hard_cap_dropped']} hors plafond de route"
                         if summary["hard_cap_dropped"] else "")
                      + (f", +{summary['overture_added']} Overture"
                         if summary["overture_added"] else "")
                      + (f", {summary['overture_contacts']} contact(s) Overture"
                         if summary["overture_contacts"] else "")
                      + (f" — {len(failed_categories)} catégorie(s) en échec : "
                         + ", ".join(sorted(failed_categories))
                         if failed_categories else " — 0 échec")
                      + (f" ; sans résultat : " + ", ".join(sorted(empty_categories))
                         if empty_categories else ""))

            # ── 4. Enrichissement Claude ────────────────────────────────────
            # Le client `ai` est déjà créé plus haut (la découverte web des loueurs
            # en avait besoin dans la boucle) ; ici on l'utilise seulement.
            # Étape « claude » : son temps PROPRE (récapitulatif, recalculs) — chaque passe
            # web s'y mesure à part (phases imbriquées, temps exclusif).
            steptime.begin("claude")
            if use_claude:
                mem = prop["_mem"]
                # 4a. Faits RÉGLEMENTAIRES (urgences, tri, bruit) — V2-97 : clé = pays +
                # COMMUNE OFFICIELLE du point, quelle que soit la saisie. Règle de
                # fraîcheur inchangée : les trois présents et de moins de 180 jours.
                # V2-102a : déjà consommés avant l'aperçu (même appel, même résultat).
                if not preview.get("area_facts"):
                    steptime.begin("area_facts")
                    _area_facts_step(conn, prop, property_id, job_id, summary, ai)
                    steptime.end("area_facts")

                # 4a-bis. Livraison de repas par zone (V2-07 volet 1) : appel
                # SÉPARÉ (recherche web, cadence de rafraîchissement propre),
                # mutualisé par (pays, commune). Best-effort : un JSON malformé ou
                # un échec réseau n'écrit rien et NE fait PAS échouer le job (le
                # reste de l'enrichissement est déjà acquis) — « rejeté sans
                # écriture », doctrine du prompt intacte (« N'invente jamais »).
                steptime.begin("food_delivery")
                fd_dec = mem.decide(
                    conn, claude_enrich.FOOD_DELIVERY_FACT_TYPE,
                    max_age_days=settings.food_delivery_max_age_days,
                    schema_v=claude_enrich.FOOD_DELIVERY_SCHEMA_V, refresh=refresh_sector)
                if not fd_dec.use:
                    try:
                        # SAVEPOINT : un échec ici n'annule QUE ce bloc — les
                        # area_facts et POI déjà écrits dans cette transaction
                        # restent intacts (sinon un pépin de livraison ruinerait
                        # tout l'enrichissement).
                        with conn.transaction():
                            fd, meta = _web_call(prop, "food_delivery",
                                                 claude_enrich.fetch_food_delivery,
                                                 _label(prop), prop["country_code"], ai)
                            # La mémoire s'ENRICHIT, ne se vide pas (invariant V2-78).
                            _ft = claude_enrich.FOOD_DELIVERY_FACT_TYPE
                            fd[_ft]["platforms"] = sector.merge_items(
                                (fd_dec.content or {}).get("platforms"),
                                fd[_ft].get("platforms"))
                            n_plat = len(fd[_ft]["platforms"])
                            mem.put_many(conn, fd, settings.anthropic_model)
                            db.record_costs(conn, property_id, job_id, "anthropic",
                                            "food_delivery", meta["attempts"])
                            summary["cost_cts"] += meta["cost_cts"]
                            db.job_step(conn, job_id, "food_delivery",
                                        {"ok": True, "platforms": n_plat,
                                         **fd_dec.step_note(meta["cost_cts"]),
                                         **mem.note(claude_enrich.FOOD_DELIVERY_FACT_TYPE)})
                        _progress(f"  ✓ livraison de repas : {n_plat} plateforme(s) "
                                  f"— {meta['cost_cts']:.2f} ct")
                    except Exception as fd_exc:  # noqa: BLE001 — best-effort
                        log.warning("Livraison de repas (%s) non résolue : %s",
                                    prop["city"], fd_exc)
                        # Coût des essais PAYÉS malgré l'échec (volet 3bis).
                        c = _record_failed_call_cost(conn, property_id, job_id,
                                                     "food_delivery", fd_exc)
                        summary["cost_cts"] += c
                        db.job_step(conn, job_id, "food_delivery",
                                    {"ok": False, "error": overpass._short(str(fd_exc)),
                                     "cost_cts": round(c, 2)})
                        conn.commit()
                        _progress(f"  ⚠ livraison de repas non résolue : "
                                  f"{overpass._short(str(fd_exc))}")
                else:
                    db.job_step(conn, job_id, "food_delivery",
                                {"ok": True, **fd_dec.step_note(),
                                 **mem.note(claude_enrich.FOOD_DELIVERY_FACT_TYPE)})
                    conn.commit()
                steptime.end("food_delivery")

                # 4b. Descriptions courtes des POI éditoriaux — BEST-EFFORT (V2-37 1bis) :
                # une réponse non parsable ne tue plus le JOB (elle le tuait — Ardon
                # 16/08 : JSONDecodeError char 0 → job en échec). SAVEPOINT comme 4c/4d :
                # l'échec est journalisé (compteur + raison), le coût des essais est
                # comptabilisé, et le pipeline continue (complétions, marchés, save).
                steptime.begin("describe_pois")
                # V2-102a : les fiches décrites pour l'aperçu ne sont pas redemandées.
                rest_editorial = [p for p in all_editorial
                                  if id(p) not in preview.get("described", ())]
                if rest_editorial:
                    t_d = steptime._now()
                    d_step, d_cost = _describe_step(conn, prop, property_id, ai, job_id,
                                                    summary, rest_editorial,
                                                    refresh_sector)
                    if preview.get("describe"):
                        p_step, p_cost = preview["describe"]
                        db.job_step(conn, job_id, "describe_pois",
                                    _two_passes(p_step, p_cost, d_step, d_cost,
                                                preview.get("describe_s"),
                                                round(steptime._now() - t_d, 2)))
                        conn.commit()
                elif preview.get("describe"):
                    p_step, p_cost = preview["describe"]
                    db.job_step(conn, job_id, "describe_pois",
                                {**p_step, "passes": {"preview": _with_duration(
                                    p_step, preview.get("describe_s"))}})
                    conn.commit()

                # 4c. Complétion des fiches de SERVICE (V2-07 volet 2) : tel / site /
                # horaires par recherche web, AVEC PREUVE. Coût maîtrisé : UN appel
                # par catégorie/commune, et UNIQUEMENT pour les fiches RETENUES
                # (approved/edited) auxquelles il manque un champ du périmètre (les
                # 'suggested'/'rejected' ne sont jamais touchées). La complétion ne
                # remplit que les champs NULL (COALESCE) et ne change ni le `status`
                # ni le `source`. Best-effort par catégorie (SAVEPOINT) : un échec
                # n'annule ni le reste ni le job.
                steptime.end("describe_pois")
                steptime.begin("service_complete")
                today = _dt.date.today().isoformat()
                completed = 0
                svc_by_cat: dict[str, int] = {}   # compteur PAR catégorie (journal)
                svc_cost = 0.0
                svc_errors: dict[str, str] = {}
                for cat in claude_enrich.SERVICE_COMPLETE_CATEGORIES:
                    # V2-107 : relance ciblée — seules les catégories en panne.
                    if (service_complete_only is not None
                            and cat not in service_complete_only):
                        continue
                    todo = db.pois_needing_completion(
                        conn, property_id, cat, claude_enrich.service_fields(cat),
                        settings.service_complete_max_age_days)
                    # V2-102a (décision 5/12) : les fiches jugées pour l'aperçu sont
                    # retenues AVANT 4c ; elles n'y entrent pas — sur une première
                    # génération, 4c reste sans effet, comme avant.
                    if preview.get("ids"):
                        todo = [p for p in todo if str(p["id"]) not in preview["ids"]]
                    if not todo:
                        continue
                    try:
                        with conn.transaction():
                            label = db.category_label_fr(conn, cat)
                            with web_location.scope(prop.get("_web_loc"),
                                                    "service_complete"):
                                done, meta = claude_enrich.complete_service_pois(
                                    cat, label, todo, _label(prop),
                                    prop["country_code"], ai, today=today)
                            filled: set[str] = set()
                            for p in todo:
                                res = done.get(p["id"])
                                if not res:
                                    continue
                                if db.apply_poi_completion(
                                        conn, p["id"], res["fields"],
                                        res["source_url"], res["verified_on"], today,
                                        category_code=cat):
                                    filled.add(p["id"])
                                    completed += 1
                            # Fiches restées introuvables → marquées revérifiées
                            # (pas de re-appel avant l'échéance).
                            db.mark_pois_checked(
                                conn, [p["id"] for p in todo if p["id"] not in filled],
                                today)
                            db.record_costs(conn, property_id, job_id, "anthropic",
                                            "service_complete", meta["attempts"])
                            summary["cost_cts"] += meta["cost_cts"]
                            svc_by_cat[cat] = len(filled)
                            svc_cost += meta["cost_cts"]
                        _progress(f"  ✓ complétion {cat} : {len(filled)}/{len(todo)} "
                                  f"fiche(s) — {meta['cost_cts']:.2f} ct")
                    except Exception as sc_exc:  # noqa: BLE001 — best-effort
                        log.warning("Complétion services (%s / %s) non résolue : %s",
                                    cat, prop["city"], sc_exc)
                        c = _record_failed_call_cost(conn, property_id, job_id,
                                                     "service_complete", sc_exc)
                        summary["cost_cts"] += c
                        svc_cost += c
                        svc_errors[cat] = overpass._short(str(sc_exc))
                        _progress(f"  ⚠ complétion {cat} non résolue : "
                                  f"{overpass._short(str(sc_exc))}")
                summary["services_completed"] = completed
                _dead_links_feed(conn, prop)       # V2-118 : sites complétés
                # 4c au journal : compteurs par catégorie + coût + erreurs éventuelles.
                if service_complete_only is not None and not (svc_by_cat or svc_errors):
                    db.job_step(conn, job_id, "service_complete",
                                {"ok": True, "completed": 0, "cost_cts": 0.0,
                                 "skipped": "relance ciblée (V2-107)",
                                 "only": sorted(service_complete_only)})
                    conn.commit()
                elif svc_by_cat or svc_errors:
                    db.job_step(conn, job_id, "service_complete",
                                {"ok": not svc_errors, "by_category": svc_by_cat,
                                 "completed": completed, "cost_cts": round(svc_cost, 2),
                                 **({"errors": svc_errors} if svc_errors else {})})
                    conn.commit()

                # 4d. Baby-sitting (V2-07 volet 2) : CRÉATION de fiches par recherche
                # web (source='claude', status='suggested' → validation propriétaire).
                # Position = celle du logement (service TÉLÉPHONIQUE). Cadence propre
                # par logement, mémorisée via api_costs (un VIDE est un résultat
                # valide qu'on ne re-cherche pas à chaque run). Best-effort.
                # MÉMOIRE DE SECTEUR (V2-78b) : les services de baby-sitting d'une
                # commune sont les mêmes d'un logement à l'autre. La DÉCOUVERTE est
                # mutualisée ; la MATÉRIALISATION reste propre au logement (le POI est
                # posé à SA position — service téléphonique) et tourne donc TOUJOURS,
                # mémoire ou pas : sans quoi le 2e guide du secteur n'aurait aucun POI.
                steptime.end("service_complete")
                steptime.begin("babysitter")
                if prop["lat"] is not None:
                    bs_dec = mem.decide(
                        conn, claude_enrich.BABYSITTER_FACT_TYPE,
                        max_age_days=settings.babysitter_max_age_days,
                        schema_v=claude_enrich.BABYSITTER_SCHEMA_V,
                        refresh=refresh_sector)
                    try:
                        with conn.transaction():
                            if bs_dec.use:
                                sitters = (bs_dec.content or {}).get("sitters") or []
                                meta = {"cost_cts": 0.0, "attempts": []}
                            else:
                                sitters, meta = _web_call(
                                    prop, "babysitter", claude_enrich.fetch_babysitters,
                                    _label(prop), prop["country_code"], ai, today=today)
                                sitters = sector.merge_items(
                                    (bs_dec.content or {}).get("sitters"), sitters)
                                mem.put(conn, claude_enrich.BABYSITTER_FACT_TYPE,
                                        {"sitters": sitters,
                                         "v": claude_enrich.BABYSITTER_SCHEMA_V,
                                         **claude_enrich.truncation_mark(meta)},
                                        settings.anthropic_model)
                            created = 0
                            for s in sitters:
                                created += db.insert_service_poi(
                                    conn, property_id, "babysitter", s["name"],
                                    prop["lat"], prop["lon"], phone=s.get("phone"),
                                    website=s.get("website"),
                                    source_ref="claude:babysitter:" + _slug(s["name"]),
                                    completion_meta={"_created": {
                                        "source_url": s.get("source_url"),
                                        "verified_on": s.get("verified_on")}})
                            db.record_costs(conn, property_id, job_id, "anthropic",
                                            "babysitter", meta["attempts"])
                            summary["cost_cts"] += meta["cost_cts"]
                            summary["babysitters"] = created
                            db.job_step(conn, job_id, "babysitter",
                                        {"ok": True, "created": created,
                                         "known": len(sitters),
                                         **bs_dec.step_note(
                                             meta["cost_cts"] if not bs_dec.use else None),
                                         **mem.note(claude_enrich.BABYSITTER_FACT_TYPE)})
                        _progress(f"  ✓ baby-sitting : {created} créé(s) "
                                  + (f"— mémoire du secteur (âge {bs_dec.age_days} j)"
                                     if bs_dec.use else f"— {meta['cost_cts']:.2f} ct"))
                    except Exception as bs_exc:  # noqa: BLE001 — best-effort
                        log.warning("Baby-sitting (%s) non résolu : %s",
                                    prop["city"], bs_exc)
                        c = _record_failed_call_cost(conn, property_id, job_id,
                                                     "babysitter", bs_exc)
                        summary["cost_cts"] += c
                        db.job_step(conn, job_id, "babysitter",
                                    {"ok": False, "error": overpass._short(str(bs_exc)),
                                     "cost_cts": round(c, 2)})
                        conn.commit()
                        _progress(f"  ⚠ baby-sitting non résolu : "
                                  f"{overpass._short(str(bs_exc))}")

                # 4e. Marchés hebdomadaires (V2-07 volet 3) : DÉCOUVERTE mutualisée par
                # commune (cache area_facts, fenêtre propre) PUIS MATÉRIALISATION en POI
                # 'market' suggested par logement — idempotents (source_ref), dédoublonnés
                # contre l'existant (owner edited/rejected jamais touchés), position FIABLE
                # exigée (jamais un marqueur ville). Best-effort (SAVEPOINT).
                steptime.end("babysitter")
                steptime.begin("markets")
                try:
                    with conn.transaction():
                        mk_dec = mem.decide(
                            conn, claude_enrich.MARKET_FACT_TYPE,
                            max_age_days=settings.market_max_age_days,
                            schema_v=claude_enrich.MARKET_SCHEMA_V,
                            refresh=refresh_sector)
                        if not mk_dec.use:
                            mk_fact, meta = _web_call(
                                prop, "markets", claude_enrich.fetch_markets,
                                _label(prop), prop["country_code"], ai, today=today)
                            _mt = claude_enrich.MARKET_FACT_TYPE
                            mk_fact[_mt]["markets"] = sector.merge_items(
                                (mk_dec.content or {}).get("markets"),
                                mk_fact[_mt].get("markets"))
                            mem.put_many(conn, mk_fact, settings.anthropic_model)
                            db.record_costs(conn, property_id, job_id, "anthropic",
                                            "markets", meta["attempts"])
                            summary["cost_cts"] += meta["cost_cts"]
                            mk_cost = meta["cost_cts"]
                        else:
                            mk_cost = 0.0  # mémoire du secteur : aucune dépense
                        # Matérialisation depuis le fait (frais ou fraîchement écrit).
                        fact = mem.content(conn, claude_enrich.MARKET_FACT_TYPE) or {}
                        discovered = fact.get("markets") or []
                        # V2-90 : les marchés DÉJÀ là (OSM `amenity=marketplace` compris)
                        # reçoivent leur jour (lu dans les horaires) et leur commune AVANT
                        # la comparaison — sans jour, « Marché de la vieille ville » (OSM,
                        # « Fr 08:00-14:00 ») ne se reconnaissait pas dans son jumeau web.
                        _normalize_market_pois(conn, property_id, prop, http_client)
                        existing = [dict(r) for r in
                                    db.existing_market_pois(conn, property_id)]
                        m_created = m_dup = m_nopos = 0
                        for mk in discovered:
                            ref = ("claude:market:" + _slug(mk["name"]) + ":"
                                   + str(mk["weekday"]))
                            if db.poi_source_ref_exists(conn, property_id, ref):
                                continue  # déjà matérialisé (idempotent, pas de géocodage)
                            # Pré-dédup par NOM (avant tout géocodage).
                            twin = claude_enrich.market_matches_existing(
                                mk["name"], mk["weekday"], None, None, existing)
                            if twin:
                                _fill_market_twin(conn, twin, mk)       # V2-90
                                m_dup += 1
                                continue
                            mk_fb: dict = {}
                            lat, lon = _resolve_market_position(mk, prop, http_client,
                                                                fb=mk_fb)
                            if lat is None:
                                m_nopos += 1
                                log.warning("Marché « %s » sauté : position non fiable",
                                            mk["name"])
                                continue
                            # Dédup par POSITION (même jour, même place, ou cœur de nom
                            # commun à moins de 3 km — V2-90).
                            twin = claude_enrich.market_matches_existing(
                                mk["name"], mk["weekday"], lat, lon, existing)
                            if twin:
                                _fill_market_twin(conn, twin, mk)       # V2-90
                                m_dup += 1
                                continue
                            poi = {"name": mk["name"], "lat": lat, "lon": lon,
                                   "weekday": mk["weekday"],
                                   "weekday_note": mk.get("weekday_note"),
                                   "address": mk.get("address"), "source_ref": ref,
                                   "completion_meta": {"_market": {
                                       "source_url": mk.get("source_url"),
                                       "verified_on": mk.get("verified_on"),
                                       "doubtful": mk.get("doubtful", False)},
                                   **({"_geocode": mk_fb["origin"]}
                                      if mk_fb.get("origin") else {})}}
                            _distances(origin, [poi], client=http_client)
                            m_created += db.insert_market_poi(conn, property_id, poi)
                            existing.append({"name": mk["name"], "weekday": mk["weekday"],
                                             "lat": lat, "lon": lon})
                        # V2-90 : chaque marché créé porte sa COMMUNE (affichée si elle
                        # diffère de celle du guide — acquis V2-38).
                        _normalize_market_pois(conn, property_id, prop, http_client)
                        summary["markets_created"] = m_created
                        db.job_step(conn, job_id, "markets",
                                    {"ok": True,
                                     **mk_dec.step_note(mk_cost if not mk_dec.use else None),
                                     **mem.note(claude_enrich.MARKET_FACT_TYPE),
                                     "discovered": len(discovered),
                                     "created": m_created, "skipped_duplicate": m_dup,
                                     "skipped_position": m_nopos,
                                     **geocode_fallback.step_note("markets")})
                    _progress(
                        f"  ✓ marchés : {m_created} créé(s), {m_dup} doublon(s), "
                        f"{m_nopos} sans position — {mk_cost:.2f} ct")
                except Exception as mk_exc:  # noqa: BLE001 — best-effort
                    log.warning("Marchés (%s) non résolus : %s", prop["city"], mk_exc)
                    # Appel(s) web PAYÉ(S) malgré l'échec de parsing (volet 3bis) : le
                    # coût est comptabilisé (zéro écriture de données pour autant).
                    c = _record_failed_call_cost(conn, property_id, job_id,
                                                 "markets", mk_exc)
                    summary["cost_cts"] += c
                    db.job_step(conn, job_id, "markets",
                                {"ok": False, "error": overpass._short(str(mk_exc)),
                                 "cost_cts": round(c, 2)})
                    conn.commit()
                    _progress(f"  ⚠ marchés non résolus : "
                              f"{overpass._short(str(mk_exc))} "
                              f"({c:.2f} ct comptabilisé)")

                # 4f. Activités du secteur (V2-71) : passe web « que fait-on ici ? »,
                # mutualisée par commune (area_fact), best-effort SAVEPOINT (patron
                # food_delivery). Preuve ou rien ; liste vide = résultat valide.
                steptime.end("markets")
                steptime.begin("activities")
                # Règle de fraîcheur INCHANGÉE (âge seul, la version est rattrapée par
                # `_backfill_activity_positions`) ; V2-97 : retrouvée par la proximité, et
                # une collecte fraîche FUSIONNE avec le fait retrouvé (la mémoire
                # s'enrichit, ne se vide pas).
                # V2-97c : la règle (âge seul, `schema_v=None`) est celle de
                # `memory_decision`, et le fait retenu le plus proche VALABLE du rayon.
                ac_dec = mem.decide(conn, claude_enrich.ACTIVITIES_FACT_TYPE,
                                    max_age_days=settings.activities_max_age_days,
                                    schema_v=None)
                # (`--refresh-sector` n'a jamais forcé les activités : inchangé.)
                ac_memo, ac_age = ac_dec.content, ac_dec.age_days
                if not ac_dec.use:
                    ac_why = ac_dec.reason
                    try:
                        with conn.transaction():
                            act, meta = _web_call(
                                prop, "activities", claude_enrich.fetch_activities,
                                _label(prop), prop["country_code"], ai,
                                lang=prop.get("default_lang") or "fr")
                            acts = act[claude_enrich.ACTIVITIES_FACT_TYPE]["activities"]
                            n_act = len(acts)
                            # V2-73 : placer les activités sur la carte (cascade stricte,
                            # jamais un centroïde) AVANT de mémoriser le fait de zone.
                            n_placed = _place_activities(acts, all_harvested, prop,
                                                         origin, http_client)
                            act[claude_enrich.ACTIVITIES_FACT_TYPE]["activities"] = \
                                sector.merge_items((ac_memo or {}).get("activities"),
                                                   acts, key=sector.activity_key)
                            mem.put_many(conn, act, settings.anthropic_model)
                            db.record_costs(conn, property_id, job_id, "anthropic",
                                            "activities", meta["attempts"])
                            summary["cost_cts"] += meta["cost_cts"]
                            db.job_step(conn, job_id, "activities",
                                        {"ok": True, "activities": n_act,
                                         "placed": n_placed, "source": "fresh",
                                         **geocode_fallback.step_note("activities"),
                                         "why": ac_why,
                                         **({"previous_age_days": ac_age}
                                            if ac_age is not None else {}),
                                         "cost_cts": round(meta["cost_cts"], 2),
                                         **mem.note(claude_enrich.ACTIVITIES_FACT_TYPE)})
                        _progress(f"  ✓ activités du secteur : {n_act} "
                                  f"({n_placed} sur la carte) — "
                                  f"{meta['cost_cts']:.2f} ct")
                    except Exception as ac_exc:  # noqa: BLE001 — best-effort
                        log.warning("Activités (%s) non résolues : %s",
                                    prop["city"], ac_exc)
                        c = _record_failed_call_cost(conn, property_id, job_id,
                                                     "activities", ac_exc)
                        summary["cost_cts"] += c
                        db.job_step(conn, job_id, "activities",
                                    {"ok": False, "error": overpass._short(str(ac_exc)),
                                     "cost_cts": round(c, 2)})
                        conn.commit()
                        _progress(f"  ⚠ activités non résolues : "
                                  f"{overpass._short(str(ac_exc))}")
                else:
                    db.job_step(conn, job_id, "activities",
                                {"ok": True, "source": "memory", "age_days": ac_age,
                                 **mem.note(claude_enrich.ACTIVITIES_FACT_TYPE)})
                    conn.commit()
                    # V2-73b : le fait existe déjà (étape web sautée) — rattraper les
                    # positions s'il date d'avant V2-73 (aucun appel web/LLM).
                    _backfill_activity_positions(conn, prop, all_harvested, origin,
                                                 http_client, job_id, summary)
                steptime.end("activities")

                # 4g. Commerces de village (V2-74) : quand une catégorie ESSENTIELLE demandée
                # est VIDE dans le rayon de proximité (OSM muet sur le village), découverte web
                # mutualisée + matérialisation. En zone dense, aucune catégorie n'est vide →
                # l'étape ne part pas (contre-épreuve La Zenia/Tokyo : aucun changement).
                # V2-80 — PLANCHER VITAL : en zone DENSE sans AUCUN hôpital/pharmacie/
                # police moissonné (Seminyak, Bali : OSM ignore apotek et klinik), on
                # interroge le web AVANT de renoncer — même passe, même appel (un seul
                # coût), catégories vitales ajoutées aux catégories vides.
                # V2-114 : une catégorie EN ÉCHEC de moisson n'est jamais « vide », et les
                # fiches non rejetées déjà en base couvrent leur rubrique (`_void_plan`).
                vp = _void_plan(conn, prop, all_harvested, {c["code"] for c in wanted},
                                origin, summary.get("failed_categories") or {},
                                bool(summary.get("dense")))
                void_codes = vp["void"]
                if vp["vital"]:
                    summary["vital_web_tried"] = vp["vital"]
                if vp["excluded_failed"]:
                    summary["local_commerces_excluded_failed"] = vp["excluded_failed"]
                if void_codes:
                    with steptime.phase("local_commerces"):
                        _discover_and_materialize_local_commerces(
                            conn, prop, ai, job_id, summary, http_client, void_codes,
                            origin, refresh_sector=refresh_sector,
                            excluded_failed=vp["excluded_failed"])
                elif vp["excluded_failed"]:
                    # Aucune rubrique vide, mais des rubriques EXCLUES pour échec : le
                    # journal le dit (aucun appel, aucune fiche).
                    db.job_step(conn, job_id, "local_commerces",
                                {"ok": True, "source": "skipped", "void": [],
                                 "excluded_failed": vp["excluded_failed"], "created": 0})
                    conn.commit()
                    _progress("  · commerces de village : aucune rubrique vide ; exclues "
                              "car en échec de moisson : "
                              + ", ".join(vp["excluded_failed"]))

                # (4h) V2-77b — ESTANCOS & CHICHA : la FAUSSE plénitude. Contrairement à
                # 4g, ces passes ne regardent PAS si la catégorie est vide : à Adeje elle
                # était pleine et pourtant sans un seul estanco. Elles ne partent que si la
                # catégorie concernée est DEMANDÉE (jamais inventer un besoin non prévu).
                wanted_codes = {c["code"] for c in wanted}
                if "tobacco" in wanted_codes:
                    with steptime.phase("estancos"):
                        _discover_estancos(conn, prop, ai, job_id, summary, http_client,
                                           origin, all_harvested, refresh_sector)
                # V2-96 : passe `shisha_bars` coupée tant que la rubrique est supprimée
                # (`CASAGUIDE_SHISHA_ENABLED=0`) — aucun appel, aucun coût, aucune mémoire.
                if "bar" in wanted_codes and settings.shisha_enabled:
                    with steptime.phase("shisha_bars"):
                        _discover_shisha_bars(conn, prop, ai, job_id, summary,
                                              http_client, origin, all_harvested,
                                              refresh_sector)
                if "tobacco_shop" in wanted_codes:              # V2-89
                    with steptime.phase("tobacco_shops"):
                        _discover_tobacco_shops(conn, prop, ai, job_id, summary,
                                                http_client, origin, all_harvested,
                                                refresh_sector)

                # V2-77f — LE RÉCAPITULATIF DOIT DIRE LA BASE. `empty_categories` est
                # calculé à la fin de la moisson, AVANT les passes web : une rubrique
                # garnie par le web (chicha, estanco, commerce de village, marché) était
                # annoncée « sans résultat ». On le recalcule ici, contre la base, une fois
                # TOUTES les passes passées.
                garnies = db.categories_with_pois(conn, property_id)
                summary["empty_categories"] = sorted(
                    set(summary.get("empty_categories") or []) - garnies)

                db.job_step(conn, job_id, "claude",
                            {"ok": True, "cost_cts": round(summary["cost_cts"], 2)})
            else:
                db.job_step(conn, job_id, "claude", {"ok": True, "skipped": True})
            steptime.end("claude")

            # ── 5. Guide voyageur (V2-54) : arbitrage auto par le juge + publication ─
            # UNIQUEMENT pour une fiche guest (les fiches propriétaires gardent leurs
            # POI 'suggested' pour l'arbitrage humain — invariant 1 intact).
            _dead_links_feed(conn, prop)           # V2-118 : essais pendant le juge
            if prop.get("guest_guide"):
                with steptime.phase("judge"):
                    _judge_and_publish_guest(
                        conn, prop, ai, job_id, summary, use_claude,
                        first=preview.get("judge"), publish_stage=publish_stage,
                        before_publish=_before_publish(conn, prop, job_id, summary))
            if prop.get("_dead_links") is not None:     # guide de propriétaire
                with steptime.phase("dead_links"):
                    _dead_links_finish(conn, prop, job_id, summary)
                conn.commit()
            if not prop.get("guest_guide") and settings.phone_repair_enabled:
                with steptime.phase("phone_repair"):     # V2-118b, guide de propriétaire
                    _phone_repair_finish(conn, prop, job_id, summary)
                conn.commit()

            # V2-97 (section 6) : la fiche garde les faits que SA génération a retenus —
            # l'affichage les lit tels quels, sans nouvelle recherche.
            mem = prop.get("_mem")
            if mem is not None and mem.used:
                db.save_property_fact_ids(conn, property_id, mem.used)
                summary["area_fact_ids"] = dict(mem.used)
            _settle_web_ahead(conn, prop, job_id, summary)
            _record_web_health(conn, prop, job_id, summary)
            with steptime.phase("memory_coherence"):
                _check_memory_coherence(conn, job_id, summary)
            _record_timing(conn, job_id)
            db.job_finish(conn, job_id, "done")
            conn.commit()
            _progress(
                f"✔ job {job_id} terminé — {summary['pois']} POI suggérés, "
                f"{summary['duplicates_merged']} doublon(s) fusionné(s), "
                f"{summary['services_completed']} fiche(s) complétée(s), "
                f"{summary['babysitters']} baby-sitting créé(s), "
                f"{summary['markets_created']} marché(s) créé(s), "
                f"{summary['local_commerces_created']} commerce(s) de village créé(s), "
                f"coût IA {summary['cost_cts']:.2f} ct")
        except Exception as exc:  # échec -> job 'failed', rien de corrompu
            conn.rollback()
            # V2-102a : un aperçu ne survit pas à un échec — dépublié avec l'échec du job.
            if preview.get("published"):
                db.unpublish_guest_preview(conn, property_id)
            # V2-100 : un appel payé n'est jamais perdu de vue — les collectes anticipées
            # non consommées sont attendues et leur coût enregistré (aucune mémoire écrite).
            _settle_web_ahead(conn, prop, job_id, summary)
            _record_web_health(conn, prop, job_id, summary)
            _record_timing(conn, job_id)
            db.job_finish(conn, job_id, "failed", error=f"{type(exc).__name__}: {exc}")
            conn.commit()
            _progress(f"✖ job {job_id} en échec : {type(exc).__name__}: {exc}")
            raise
        finally:
            # V2-100 : jamais un fil d'appel laissé derrière (sortie par BaseException).
            leftover = prop.pop("_web_ahead", None)
            if leftover is not None:
                leftover.close()
            dl_left = prop.pop("_dead_links", None)     # V2-118
            if dl_left is not None:
                dl_left.close()
            # OPS-4 Pièce 4 : fermeture EXPLICITE du client Anthropic créé ici (son
            # pool httpx laissé ouvert bloquait la sortie du process). Quel que soit
            # le dénouement (succès, échec, re-levée).
            if owns_ai and ai is not None:
                try:
                    ai.close()
                except Exception:  # noqa: BLE001 — la fermeture ne doit jamais lever
                    log.warning("Fermeture du client Anthropic ignorée")

    summary["job_id"] = job_id
    summary.pop("_sorties_pool", None)      # vivier brut : interne au run
    timing = steptime.current().report() if steptime.current() else None
    if timing:
        summary["timing"] = {k: timing[k] for k in
                             ("total_s", "attributed_s", "unattributed_s")}
    return summary


# ── Fiabilisation de la moisson : ré-essai différé des catégories manquantes ──
# (M-18). Après un job terminé « normalement » mais avec des catégories en échec
# (échecs Overpass transitoires : 406/timeout, surtout le palier aéroport 100 km),
# on rejoue UNIQUEMENT les catégories manquantes, jusqu'à `max_retries` fois, avec
# un délai entre tentatives. C'est le MÊME job logique (même job_id, quota
# inchangé) ; chaque passage est journalisé dans `enrichment_jobs.steps`
# (`retry_1`, `retry_2`…). Aucun POI arbitré n'est touché : l'upsert ne réécrit
# que les POI `status='suggested'` (invariant 1).

RETRY_DELAY_S = 180        # 3 minutes entre tentatives (constat prod)
MAX_RETRIES = 3


def run_with_retries(property_id: str, *, use_claude: bool = True,
                     trigger: str = "manual", job_id: str | None = None,
                     only_categories: set[str] | None = None,
                     http_client: httpx.Client | None = None,
                     anthropic_client: anthropic.Anthropic | None = None,
                     max_retries: int = MAX_RETRIES,
                     retry_delay_s: int = RETRY_DELAY_S,
                     sleep: Callable[[float], None] = time.sleep,
                     refresh_sector: bool = False,
                     translate_preview: bool = False,
                     preview_lang: str | None = None,
                     publish_stage: str | None = "complete",
                     service_complete_only: frozenset | None = None) -> dict:
    """Exécute le pipeline puis, si des catégories ont échoué, les rejoue en
    différé (mêmes réglages, même job). `sleep` est injectable pour les tests.
    V2-107 : `publish_stage` / `service_complete_only` passés à `run`."""
    summary = run(property_id, use_claude=use_claude, trigger=trigger, job_id=job_id,
                  only_categories=only_categories, http_client=http_client,
                  anthropic_client=anthropic_client, refresh_sector=refresh_sector,
                  translate_preview=translate_preview, preview_lang=preview_lang,
                  publish_stage=publish_stage,
                  service_complete_only=service_complete_only)
    job_id = summary["job_id"]
    failed = set((summary.get("failed_categories") or {}).keys())
    attempt = 0
    while failed and attempt < max_retries:
        attempt += 1
        sleep(retry_delay_s)
        failed = set(_retry_failed(
            property_id, job_id, failed, attempt, use_claude=use_claude,
            http_client=http_client, anthropic_client=anthropic_client).keys())
    summary["retries"] = attempt
    summary["failed_categories"] = {c: "encore en échec" for c in failed}
    return summary


@_nominatim_job_cache
@_timed
def _retry_failed(property_id: str, job_id: str, categories: set[str], attempt: int,
                  *, use_claude: bool, http_client: httpx.Client | None,
                  anthropic_client: anthropic.Anthropic | None) -> dict[str, str]:
    """Rejoue la moisson des seules `categories` manquantes et journalise l'étape
    `retry_{attempt}`. N'altère PAS le statut du job (il reste 'done') ni les POI
    arbitrés. Retourne le dict des catégories encore en échec."""
    got = 0
    merged_dups = 0
    resolved: list[str] = []
    with db.connect() as conn:
        # Journal V2-92 : chaque passe de reprise est sa propre exécution → son lot.
        journal.bind(conn, "system", batch_id=str(uuid.uuid4()), job_id=job_id)
        prop = db.load_property(conn, property_id)
        steptime.begin(f"retry_{attempt}")
        try:
            if prop["lat"] is None:  # jamais en pratique (geocode fait au 1er run)
                db.job_step(conn, job_id, f"retry_{attempt}",
                            {"ok": False, "error": "logement sans position"})
                conn.commit()
                return {c: "logement sans position" for c in categories}
            origin = (prop["lat"], prop["lon"])
            all_cats = db.load_categories(conn)
            hidden = set(settings.hidden_poi_categories())   # V2-96
            wanted = [c for c in all_cats if c["code"] in categories
                      and c["code"] not in overpass.CLAUDE_ONLY_CATEGORIES
                      and c["code"] not in hidden
                      and (c["code"] != "tobacco"     # V2-88
                           or claude_enrich.tobacco_rubric_applies(prop.get("country_code")))]
            grouped, failed, _harvest = overpass.fetch_grouped(
                [c for c in wanted if c["code"] != "airport"],
                origin[0], origin[1], client=http_client,
                country_lang=overpass.country_language(prop.get("country_code")),
                country_code=prop.get("country_code"))     # V2-87 : catégories par pays
            if any(c["code"] == "airport" for c in wanted):     # V2-96
                _harvest_airports(conn, job_id, prop, origin, http_client,
                                  grouped, failed, _harvest)

            editorial: list[dict] = []
            for cat in wanted:
                code = cat["code"]
                pois = grouped.get(code) or []
                if not pois:
                    continue
                try:
                    _distances(origin, pois, client=http_client)
                except Exception as exc:
                    failed[code] = f"{type(exc).__name__}: {exc}"[:120]
                    continue
                for p in pois:
                    p["category"] = code
                # V2-44 volet 3 : plafond de pertinence (comme le run initial).
                pois, _capped = overpass.apply_drive_cap(
                    pois, cat["default_radius_m"],
                    overpass.target_for(code).hard_cap_drive_min)
                if not pois:
                    continue
                # Dédoublonnage à la suggestion (V2-40), comme le run initial.
                in_batch = 0
                if code != "airport":                # V2-96 : un par code IATA déjà
                    pois, in_batch = dedup.deduplicate(pois)
                existing = db.existing_pois_for_dedup(conn, property_id, code)
                pois, vs_existing = dedup.filter_against_existing(pois, existing)
                merged_dups += in_batch + vs_existing
                pois = _cap_by_travel(code, pois)   # V2-89 : tabac → 4 plus proches
                if code in settings.describe_categories:
                    editorial.extend(pois)
                got += db.upsert_pois(conn, property_id, code, pois,
                                      country_code=prop.get("country_code"))
                resolved.append(code)
                conn.commit()

            # Descriptions IA pour les catégories éditoriales récupérées au retry.
            pm = None
            if use_claude and editorial:
                owns_ai = anthropic_client is None  # fermer si créé ici (Pièce 4)
                ai = anthropic_client or anthropic.Anthropic(
                    api_key=os.environ["ANTHROPIC_API_KEY"])
                try:
                    # V2-99b : même fonction commune que l'étape 4b (mémoire par lieu).
                    _n, meta, pm = place_memory.describe(
                        conn, prop, editorial,
                        lambda lst: claude_enrich.describe_pois(
                            lst, _label(prop), prop["country_code"], ai))
                finally:
                    if owns_ai:
                        try:
                            ai.close()
                        except Exception:  # noqa: BLE001
                            log.warning("Fermeture du client Anthropic ignorée")
                # V2-102a2 : catégories dans l'ordre de la liste (comme `_describe_step`),
                # jamais celui d'un ensemble — l'ordre dépendait de la graine de hachage.
                for code in dict.fromkeys(p["category"] for p in editorial):
                    db.upsert_pois(conn, property_id, code,
                                   [p for p in editorial if p["category"] == code],
                                   country_code=prop.get("country_code"))
                if meta.get("attempts") or pm is None:
                    db.record_costs(conn, property_id, job_id, "anthropic",
                                    "describe_pois", meta["attempts"])

            db.job_step(conn, job_id, f"retry_{attempt}",
                        {"ok": not failed, "pois": got,
                         "duplicates_merged": merged_dups,
                         "resolved": resolved, "failed": failed,
                         **({} if pm is None else {"place_memory": pm})})
            steptime.end(f"retry_{attempt}")
            _record_timing(conn, job_id)       # V2-97 : la reprise s'ajoute au total
            conn.commit()
            return failed
        except Exception as exc:  # un retry ne doit jamais casser le job 'done'
            conn.rollback()
            db.job_step(conn, job_id, f"retry_{attempt}",
                        {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:120]})
            conn.commit()
            return {c: "erreur de retry" for c in categories}


def main() -> None:
    parser = argparse.ArgumentParser(description="Pipeline d'enrichissement CasaGuide")
    parser.add_argument("--property-id", required=True)
    parser.add_argument("--no-claude", action="store_true",
                        help="sauter l'étape IA (test des étapes géo)")
    parser.add_argument("--categories", default=None,
                        help="liste de catégories séparées par des virgules")
    parser.add_argument("--refresh-sector", action="store_true",
                        help="ignorer la mémoire de secteur et re-collecter (recette, ou "
                             "signalement client d'une information périmée)")
    parser.add_argument("--trigger", default="manual",
                        choices=["manual", "initial", "refresh"])
    args = parser.parse_args()

    cats = set(args.categories.split(",")) if args.categories else None
    result = run(args.property_id, use_claude=not args.no_claude,
                 trigger=args.trigger, only_categories=cats,
                 refresh_sector=args.refresh_sector)
    # Résumé final ÉTENDU (OPS-4 Pièce 3) : POI moissonnés PAR catégorie, complétions
    # de service, créations baby-sitting, coût total, et échecs éventuels EN CLAIR.
    print(f"\n=== Job {result['job_id']} terminé ===", flush=True)
    print(f"  POI suggérés          : {result['pois']}")
    print(f"  Doublons fusionnés    : {result.get('duplicates_merged', 0)}")
    for cat, n in sorted(result["categories"].items()):
        print(f"    {cat:<18} {n}")
    print(f"  Fiches complétées     : {result.get('services_completed', 0)}")
    print(f"  Baby-sitting créés    : {result.get('babysitters', 0)}")
    print(f"  Marchés créés         : {result.get('markets_created', 0)}")
    print(f"  Commerces de village  : {result.get('local_commerces_created', 0)}")
    print(f"  Loueurs (web) retenus : {result.get('rental_web_kept', 0)}")
    if result.get("editorial_found"):
        print(f"  Picks réputés (web)   : {result.get('editorial_found', 0)} trouvés, "
              f"{result.get('editorial_added', 0)} ajoutés")
    if result.get("overture_added"):
        print(f"  Overture ajoutés      : {result['overture_added']}")
    if result.get("overture_contacts"):
        print(f"  Contacts Overture     : {result['overture_contacts']}")
    if result.get("generic_dropped"):
        print(f"  Sans-nom écartés      : {result['generic_dropped']}")
    if result.get("network_dropped"):
        print(f"  Stations réseau réduites : {result['network_dropped']}")
    if result.get("hard_cap_dropped"):
        print(f"  Hors plafond de route : {result['hard_cap_dropped']}")
    print(f"  Coût IA               : {result['cost_cts']:.2f} ct")
    failed = result.get("failed_categories") or {}
    if failed:
        print(f"  Catégories en échec   : {len(failed)}")
        for cat, msg in sorted(failed.items()):
            print(f"    {cat:<18} {msg}")
    else:
        print("  Catégories en échec   : 0")
    # V2-44 : catégories sans AUCUN résultat (rien à signaler comme erreur, mais bon
    # à savoir — plage, laverie… absentes du rayon).
    empty = result.get("empty_categories") or []
    if empty:
        print(f"  Catégories sans résultat : " + ", ".join(sorted(empty)))
    sys.stdout.flush()


if __name__ == "__main__":
    # Pièce 4 : la sortie doit être NETTE. Les clients réseau (Anthropic, httpx) sont
    # fermés dans `run()` ; ce garde-fou force la fin du process après le résumé même
    # si un finaliseur tiers s'attardait (aucun thread non-daemon ne doit survivre).
    main()
    sys.exit(0)
