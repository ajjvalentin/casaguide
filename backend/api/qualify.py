"""Banc de qualification par pays, partie A (V2-111) — passage, guides hors vente, rapport.

Décision d'André (6 et 8/12) : on ne vend que là où l'on sait livrer complet ; la
qualification d'un pays est AUTOMATIQUE et se conclut par un rapport d'une page. Ce module
déroule un PASSAGE (`ops/qualify_country.py CC --run`) :

  1. trois lieux d'essai choisis par les données (`qualify_sites`), ou imposés ;
  2. un guide par lieu, en SÉQUENCE, par le chemin de l'exploitant
     (`guest_guides.generate_guest_guide`) — sans commande, sans paiement, sans e-mail à
     un client, retenue V2-107 ACTIVE (un guide retenu compte comme panne technique) ;
  3. les contrôles automatiques (`qualify_checks`) sur ce que voit le client ;
  4. un rapport : terminal, JSON du passage, fichier `backend/var/qualification/
     CC-AAAA-MM-JJ.md`.

Un guide de qualification est IDENTIFIABLE : `properties.qualification_id` est posé dès
la création de sa fiche (rappel `on_property`), avant toute publication — il n'est
JAMAIS source de copie (`repo.find_recent_guest_guide_near` l'écarte), n'a pas de
commande (il ne compte dans aucun compteur de guides vendus, tous lus dans
`guest_guide_orders`), et la recette le distingue. La qualification, elle, coupe le cache
de proximité pour SON processus (`guest_cache_max_age_days = 0`, rétabli ensuite) : elle
GÉNÈRE, elle ne recopie jamais un guide vendu voisin. Mémoire de secteur et mémoire par
lieu en profitent normalement (voulu).

RIEN ici n'écrit dans le registre des pays (`guest_countries`, `guest_country_events`) :
le verdict est une information pour André, jamais un état.

Reprise : un passage inachevé (`running`, ou `stopped` par le plafond) reprend au guide
suivant ; un guide terminé n'est ni refait ni repayé. Un guide interrompu EN COURS de
génération est refait (sa fiche partielle reste marquée, son coût reste compté).

Plafond : avant chaque guide, si le coût cumulé du passage (somme d'`api_costs` sur ses
fiches) atteint `max_cost_cts`, le passage s'arrête proprement (`stopped`) — il peut donc
dépasser le plafond du coût d'UN guide au plus, ce que le rapport dit.

Rejeu (V2-117, `recheck`) : les contrôles d'aujourd'hui sur les guides d'un passage
existant, relus en base — rien n'est régénéré ni payé (aucun appel IA, aucun pipeline) ;
seuls les sites web sont de nouveau relevés. Écrit un NOUVEAU fichier de rapport (l'ancien
est conservé) et, en base, seulement le rapport et le verdict du passage rejoué.
"""
from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import json
import logging
import socket
import statistics
import time
from pathlib import Path
from typing import Callable

from psycopg.types.json import Jsonb

from enrich import db, web_location
from enrich.settings import settings

from . import guest_hold, qualify_checks as QC, qualify_rules as R, qualify_sites as QS
from . import repo

log = logging.getLogger("casaguide.qualify")

REPORT_DIR = Path(__file__).resolve().parents[1] / "var" / "qualification"
LIMITS = ("Exactitude des numéros d'urgence et existence réelle des lieux : NON "
          "vérifiées — c'est le travail de l'auditeur indépendant (partie B), sur source "
          "officielle. Aucune table de numéros de référence n'est utilisée ici.")


class QualifyError(Exception):
    """Passage refusé (message FR prêt à afficher)."""


# ── Versions ─────────────────────────────────────────────────────────────────

def prompt_versions() -> dict:
    """Versions des prompts (constantes `*_V` des modules de génération) et modèles."""
    from enrich import claude_enrich, pipeline, translate  # noqa: PLC0415
    out: dict = {"model": settings.anthropic_model,
                 "translate_model": settings.translate_model}
    for mod in (claude_enrich, pipeline, translate):
        for name in sorted(dir(mod)):
            if name.endswith("_V") and name.isupper() and isinstance(getattr(mod, name), int):
                out[f"{mod.__name__.rsplit('.', 1)[-1]}.{name}"] = getattr(mod, name)
    return out


# ── Estimations (à blanc) ────────────────────────────────────────────────────

COST_DEPENDS_ON_MEMORY = (
    "Le coût réel dépend de ce qui est déjà en mémoire de secteur : un lieu dont le "
    "secteur est déjà connu coûte bien moins que la médiane, un lieu neuf davantage.")


def estimate_per_guide(conn, cc: str | None = None) -> dict:
    """Coût d'un guide = MÉDIANE des derniers guides voyageur RÉELLEMENT générés (ni copie,
    ni démo) DU PAYS `cc` (V2-117 ; le maximum surestimait d'un facteur 8 quand les
    secteurs étaient en mémoire) ; à défaut de guide dans le pays, de tous pays ; à défaut,
    les valeurs de repli. Durée : le maximum (prudence sur l'attente)."""
    def recent(country: str | None) -> list:
        return conn.execute(
            """SELECT p.id,
                      (SELECT coalesce(sum(c.cost_cts), 0) FROM api_costs c
                        WHERE c.property_id = p.id) AS cost,
                      (SELECT extract(epoch FROM max(j.finished_at) - min(j.started_at))
                         FROM enrichment_jobs j WHERE j.property_id = p.id) AS seconds
                 FROM properties p
                WHERE p.guest_guide AND NOT p.demo AND p.cloned_from IS NULL
                  AND p.status = 'published'
                  AND (%s::text IS NULL OR p.country_code = %s::text)
                ORDER BY p.created_at DESC LIMIT %s""",
            (country, country, R.ESTIMATE_HISTORY_N)).fetchall()
    where = f"en {cc.upper()}" if cc else "tous pays"
    rows = recent(cc.upper()) if cc else []
    if not [r for r in rows if r["cost"]]:
        rows, where = recent(None), "tous pays (aucun guide du pays en base)"
    costs = [float(r["cost"]) for r in rows if r["cost"]]
    secs = [float(r["seconds"]) for r in rows if r["seconds"]]
    return {"cost_cts": (round(statistics.median(costs), 2) if costs
                         else R.ESTIMATE_FALLBACK_COST_CTS),
            "duration_s": round(max(secs)) if secs else R.ESTIMATE_FALLBACK_DURATION_S,
            "basis": (f"médiane des {len(costs)} derniers guides voyageur générés, {where}"
                      if costs else "valeurs de repli (aucun guide en base)"),
            "memory_note": COST_DEPENDS_ON_MEMORY}


# ── Lieux ────────────────────────────────────────────────────────────────────

def _default_scan_loader(cc: str, release: str | None, rescan: bool) -> dict:
    from enrich import overture  # noqa: PLC0415
    rel = overture.resolve_release(release or settings.overture_release)
    return QS.load_or_scan(cc, rel, cache_dir=REPORT_DIR, connect=overture._duckdb_connect,
                           rescan=rescan)


def select_sites(cc: str, *, sites_arg: str | None = None, release: str | None = None,
                 rescan: bool = False,
                 scan_loader: Callable[[str, str | None, bool], dict] | None = None) -> dict:
    """Lieux du passage : imposés (`--sites`) ou choisis par les données. Rend
    `{sites, notes, source, data_versions, selection}`. Aucun appel IA, aucune écriture
    en base (le repérage écrit seulement son cache de grille)."""
    if sites_arg:
        return {"sites": QS.parse_sites_arg(sites_arg), "notes": [], "source": "imposed",
                "data_versions": {"sites": "imposés (--sites)"}, "selection": None}
    grid = (scan_loader or _default_scan_loader)(cc.upper(), release, rescan)
    choice = QS.choose_sites(grid["cells"])
    notes = list(choice["notes"]) + QS.scan_warnings(grid.get("scan"))
    if not grid["cells"]:
        notes.append("aucun lieu Overture pour ce pays")
    return {"sites": choice["sites"], "notes": notes, "source": "data",
            "data_versions": {"overture_release": grid["release"],
                              "cell_deg": grid["cell_deg"],
                              "grid_from_cache": bool(grid.get("from_cache")),
                              "rules": _selection_rules()},
            "selection": {"bbox": grid.get("bbox"), "places": grid.get("places"),
                          "lodging": grid.get("lodging"), "cells": len(grid["cells"]),
                          "scan": grid.get("scan")}}


def _selection_rules() -> dict:
    return {k: getattr(R, k) for k in (
        "SITE_CELL_DEG", "CITY_MIN_LODGING", "RESORT_MIN_LODGING",
        "RESORT_SHOP_SMOOTHING", "VILLAGE_MIN_LODGING", "VILLAGE_MAX_LODGING",
        "VILLAGE_MAX_SHOPS", "SITE_MIN_DISTANCE_KM")}


# ── Passages (base) ──────────────────────────────────────────────────────────

def unfinished_run(conn, cc: str) -> dict | None:
    return conn.execute(
        """SELECT * FROM guest_qualifications
            WHERE country_code = %s AND state IN ('running', 'stopped')
            ORDER BY started_at DESC LIMIT 1""", (cc.upper(),)).fetchone()


def run_sites(conn, qid) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM guest_qualification_sites WHERE qualification_id = %s ORDER BY ord",
        (str(qid),))]


def _create_run(conn, cc: str, sel: dict, max_cost_cts: float) -> str:
    row = conn.execute(
        """INSERT INTO guest_qualifications
             (country_code, sites_source, max_cost_cts, data_versions, prompt_versions,
              selection)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (cc.upper(), sel["source"], max_cost_cts, Jsonb(sel["data_versions"]),
         Jsonb(prompt_versions()), Jsonb({**(sel["selection"] or {}),
                                          "notes": sel["notes"]}))).fetchone()
    qid = str(row["id"])
    for i, s in enumerate(sel["sites"]):
        conn.execute(
            """INSERT INTO guest_qualification_sites
                 (qualification_id, ord, profile, label, lat, lon, why)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (qid, i + 1, s["profile"], s["label"], s["lat"], s["lon"],
             Jsonb({**s["why"], "nearest_other_km": s.get("nearest_other_km")})))
    return qid


def run_cost_cts(conn, qid) -> float:
    """Coût RÉEL du passage : tout ce qui a été facturé sur ses fiches (guides interrompus
    compris)."""
    r = conn.execute(
        """SELECT coalesce(sum(c.cost_cts), 0) AS c FROM api_costs c
             JOIN properties p ON p.id = c.property_id
            WHERE p.qualification_id = %s""", (str(qid),)).fetchone()
    return round(float(r["c"]), 2)


def _property_cost(conn, pid) -> float:
    r = conn.execute("SELECT coalesce(sum(cost_cts), 0) AS c FROM api_costs "
                     "WHERE property_id = %s", (str(pid),)).fetchone()
    return round(float(r["c"]), 2)


# ── Instantané d'un guide (ce que voit le client) ────────────────────────────

def _category_bounds(conn) -> dict:
    return {r["code"]: int(r["b"]) for r in conn.execute(
        "SELECT code, greatest(default_radius_m, coalesce(max_radius_m, 0)) AS b "
        "FROM poi_categories")}


def _pass_radii(conn) -> dict:
    """Rayon de rubrique tel que le PIPELINE le passe à une passe web (`max_radius_m or
    default_radius_m`, cf. l'appel des loueurs) — V2-117."""
    return {r["code"]: int(r["b"]) for r in conn.execute(
        "SELECT code, coalesce(max_radius_m, default_radius_m) AS b FROM poi_categories")
        if r["b"]}


@functools.lru_cache(maxsize=1)
def _ourairports_country() -> dict[str, str]:
    """Pays par code IATA (fichier versionné OurAirports, aucun réseau) — repli quand une
    fiche d'aéroport ne garde pas son pays (avant V2-96b)."""
    from enrich import airports  # noqa: PLC0415
    try:
        return {a.iata: (a.country or "").upper() for a in airports.load_airports()}
    except OSError:
        return {}


def _origin_job(conn, pid) -> dict | None:
    return conn.execute(
        """SELECT id, steps FROM enrichment_jobs WHERE property_id = %s AND trigger = 'guest'
            ORDER BY created_at LIMIT 1""", (str(pid),)).fetchone()


def job_view(steps: dict | None) -> dict:
    """Ce que le contrôle technique lit dans le journal du job `guest` d'origine : pannes
    restantes après la relance immédiate (`steps.hold`), pannes réparées, lots du juge en
    échec, étape `place`. PURE."""
    steps = steps or {}
    origin = web_location.job_failures(steps)
    hold = steps.get("hold") or {}
    if hold:
        remaining = [p for p in (hold.get("immediate") or {}).get("remaining") or []
                     if p.get("kind") == "web"]
        left = {p.get("step") for p in remaining}
        recovered = [f for f in origin if f.get("step") not in left]
    else:
        remaining, recovered = origin, []
    place = steps.get("place") or {}
    # V2-117 — alerte « mémoire/coût » du pipeline (V2-78c), et les passes qui ont
    # collecté EN PARTIE (lieux inconnus du secteur demandés) sous l'étiquette « memory ».
    from enrich import sector  # noqa: PLC0415
    coherence = steps.get("memory_coherence") or {}
    partial = sorted({sector._billed_operation(name) for name, st in steps.items()
                      if isinstance(st, dict) and st.get("source") == "memory"
                      and (st.get("asked") or 0) > 0})
    return {"web_failures_remaining": remaining, "web_failures_recovered": recovered,
            "judge_failed_batches": int((steps.get("judge") or {}).get("failed_batches")
                                        or 0),
            "place_ok": place.get("ok") if place else None,
            "place_commune": place.get("commune"), "hold_state": hold.get("state"),
            "memory_contradictions": list(coherence.get("contradictions") or []),
            "memory_partial_passes": partial,
            "airports_unreachable": list((steps.get("airports") or {}).get("unreachable")
                                         or [])}


def snapshot(conn, pid, *, profile: str, label: str, country: str) -> dict:
    """Instantané d'un guide de qualification : ses fiches telles que le guide les
    affiche (passe d'affichage du guide, `routers.guide._assemble_guide`), ses faits de
    secteur, ses traductions, son journal. Une partie illisible vaut None (→ « non
    mesurable »)."""
    from .guide_page import _TRANSPORT_CATEGORIES, _name_pair, _poi_display_name  # noqa
    from .routers import guide as guide_router  # noqa: PLC0415
    snap: dict = {"profile": profile, "label": label, "country": country,
                  "property_id": str(pid), "pois": None, "facts": None,
                  "expected_langs": None, "missing_langs": None, "job": None}
    prop = repo.get_published_property_by_id(conn, str(pid))
    job = _origin_job(conn, pid)
    if job is not None:
        snap["job"] = job_view(job["steps"])
        snap["held"] = snap["job"]["hold_state"] == "held"
    if prop is None:
        snap["generation_error"] = snap.get("generation_error") or "guide non publié"
        return snap
    snap["guide_token"] = prop.get("guide_token")
    prop_full, _s, pois, facts, _m, lang, _n = guide_router._assemble_guide(
        conn, prop, None, media_base=f"/g/{prop['guide_token']}")
    raw = {str(p["id"]): p for p in repo.guide_pois(conn, str(pid))}
    from enrich import overpass  # noqa: PLC0415
    geo = {str(r["id"]): r for r in conn.execute(
        """SELECT p.id, p.source_ref, p.has_location,
                  ST_Distance(p.geom::geography, pr.geom::geography) AS d,
                  ST_Y(p.geom) AS lat, ST_X(p.geom) AS lon,
                  ST_Y(pr.geom) AS hlat, ST_X(pr.geom) AS hlon
             FROM pois p JOIN properties pr ON pr.id = p.property_id
            WHERE p.property_id = %s
              AND p.status IN ('approved', 'edited')""", (str(pid),))}
    dist = {k: float(r["d"]) for k, r in geo.items()
            if r["has_location"] and r["d"] is not None}

    def home_m(r) -> float | None:
        # V2-117 : la distance telle que le PIPELINE la mesure pour placer une fiche web
        # (vol d'oiseau depuis le point du guide, `overpass.haversine_m`).
        if not r or not r["has_location"] or None in (r["lat"], r["hlat"]):
            return None
        return overpass.haversine_m(r["hlat"], r["hlon"], r["lat"], r["lon"])
    oa = None
    tr: dict[str, dict[str, list]] = {}
    for r in conn.execute(
            """SELECT t.poi_id, t.lang, t.description_md, t.owner_comment
                 FROM poi_translations t JOIN pois p ON p.id = t.poi_id
                WHERE p.property_id = %s""", (str(pid),)):
        d = tr.setdefault(str(r["poi_id"]), {"description_md": [], "owner_comment": []})
        for f in ("description_md", "owner_comment"):
            if (r[f] or "").strip():
                d[f].append(r["lang"])
    out = []
    for p in pois:
        pid_s = str(p["id"])
        src = raw.get(pid_s, {})
        shown = (_name_pair(p)[0] if p.get("category_code") in _TRANSPORT_CATEGORIES
                 else _poi_display_name(p, lang))
        g = geo.get(pid_s)
        extra: dict = {"source_ref": g["source_ref"] if g else None,
                       "home_m": home_m(g)}
        if p.get("category_code") == "airport":
            meta = src.get("airport_meta") if isinstance(src.get("airport_meta"),
                                                        dict) else {}
            iata = (meta.get("iata") or "").upper() or None
            cc = (meta.get("country") or "").upper()
            if not cc and iata:
                oa = oa if oa is not None else _ourairports_country()
                cc = oa.get(iata, "")
            extra.update({"airport_iata": iata, "airport_country": cc or None,
                          "airport_role": meta.get("reason"),
                          "airport_ferry": meta.get("ferry") is True,
                          "drive_min": (float(src["drive_min"])
                                        if src.get("drive_min") is not None else None)})
        out.append({"id": pid_s, "category": p.get("category_code"),
                    **extra,
                    "name": p.get("name"), "name_shown": shown,
                    "dist_m": dist.get(pid_s), "phone": p.get("phone"),
                    "website": p.get("website"), "editorial": bool(p.get("editorial")),
                    "owner_comment": p.get("owner_comment"),
                    "description_md_src": src.get("description_md"),
                    "owner_comment_src": src.get("owner_comment"),
                    "translated": tr.get(pid_s, {})})
    registry = repo.published_language_codes(conn)
    source = prop.get("default_lang") or "fr"
    expected = [l for l in registry if l != source]
    published = set(prop.get("published_langs") or [])
    snap.update({"pois": out, "facts": facts or {}, "expected_langs": expected,
                 "missing_langs": [l for l in expected if l not in published],
                 "category_bounds_m": _category_bounds(conn),
                 "pass_radius_m": _pass_radii(conn),
                 "websites_total": len(websites_of(out))})
    return snap


# ── Sites web (seule partie qui touche le réseau, bornée) ────────────────────

def websites_of(pois: list[dict]) -> list[str]:
    return sorted({(p.get("website") or "").strip() for p in pois
                   if (p.get("website") or "").strip().lower().startswith(("http://",
                                                                          "https://"))})


def sample_websites(urls: list[str], n: int = R.WEB_SAMPLE_MAX) -> list[str]:
    """Échantillon DÉTERMINISTE (empreinte de l'adresse) de `n` sites au plus."""
    return sorted(urls, key=lambda u: hashlib.sha1(u.encode()).hexdigest())[:n]


_DNS_NXDOMAIN = frozenset(e for e in (getattr(socket, "EAI_NONAME", None),
                                       getattr(socket, "EAI_NODATA", None)) if e is not None)
_DNS_TEMPORARY = frozenset(e for e in (getattr(socket, "EAI_AGAIN", None),) if e is not None)
# Textes de `gai_strerror` pour « ce nom n'existe pas » (glibc, macOS) — repli quand la
# chaîne d'exceptions a perdu le `socket.gaierror` d'origine.
_NXDOMAIN_TEXTS = ("name or service not known", "nodename nor servname provided",
                   "no address associated with hostname")


def probe_error(exc: BaseException) -> tuple[str, str]:
    """(nom, nature) d'une panne de relevé (V2-117, partie 0). `httpx.ConnectError` ne dit
    pas, par son TYPE, si le nom de domaine n'existe plus ou si le serveur refuse : la
    cause est dans la chaîne (`__cause__` / `__context__`) — `socket.gaierror` errno
    EAI_NONAME/EAI_NODATA (« Name or service not known », « nodename nor servname
    provided », « No address associated with hostname ») = nom INEXISTANT ; EAI_AGAIN
    (« Temporary failure in name resolution ») = résolveur muet, temporaire ;
    `ConnectionRefusedError` = serveur qui refuse ; `TimeoutError`/`*Timeout` = délai.
    Nature ∈ dns_nxdomain, dns_temporary, dns_other, refused, timeout, other."""
    name = type(exc).__name__
    seen, e = set(), exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, socket.gaierror):
            if e.errno in _DNS_NXDOMAIN:
                return name, "dns_nxdomain"
            if e.errno in _DNS_TEMPORARY:
                return name, "dns_temporary"
            return name, "dns_other"
        if isinstance(e, ConnectionRefusedError):
            return name, "refused"
        if isinstance(e, TimeoutError) or type(e).__name__.endswith("Timeout"):
            return name, "timeout"
        e = e.__cause__ or e.__context__
    if any(t in str(exc).lower() for t in _NXDOMAIN_TEXTS):
        return name, "dns_nxdomain"
    return name, "other"


def _probe_once(client, url: str) -> dict:
    try:
        r = client.get(url, follow_redirects=False)
        return {"url": url, "status": r.status_code, "error": None}
    except Exception as exc:  # noqa: BLE001 — toute panne réseau est un relevé
        name, kind = probe_error(exc)
        return {"url": url, "status": None, "error": name, "error_kind": kind}


def probe_websites(urls: list[str], *, client, pace_s: float = R.WEB_PACE_S,
                   retry_gap_s: float = R.WEB_RETRY_GAP_S,
                   sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """UNE requête GET par site (sans suivre les redirections : une redirection est une
    réponse), délai court (celui du client), rythme limité. V2-117 : tout site qui n'est
    pas VIVANT au premier essai est relevé une SECONDE fois, après `retry_gap_s` (même
    rythme) — le second essai est rangé sous `retry`. Rend `[{url, status, error,
    error_kind?, retry?}]`. `client` : un `httpx.Client` (injectable — aucun réseau en
    test)."""
    out = []
    for i, url in enumerate(urls):
        if i and pace_s:
            sleep(pace_s)
        out.append(_probe_once(client, url))
    again = [p for p in out if QC.website_class(p["status"], p["error"],
                                                p.get("error_kind")) != QC.ALIVE]
    for i, p in enumerate(again):
        sleep(retry_gap_s if i == 0 else pace_s)
        r = _probe_once(client, p["url"])
        r.pop("url")
        p["retry"] = r
    return out


def _default_web_client():
    import httpx  # noqa: PLC0415
    return httpx.Client(timeout=R.WEB_TIMEOUT_S,
                        headers={"User-Agent": settings.user_agent})


# ── Un guide ─────────────────────────────────────────────────────────────────

def _set_site(conn, site_id, **cols) -> None:
    sets = ", ".join(f"{k} = %s" for k in cols)
    vals = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in cols.values()]
    conn.execute(f"UPDATE guest_qualification_sites SET {sets} WHERE id = %s",
                 (*vals, str(site_id)))


def generate_site(qid: str, site: dict, cc: str, *, generate: Callable,
                  web_client=None, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Génère le guide d'un lieu d'essai, le contrôle, et enregistre le résultat sur la
    ligne du lieu. Ne lève pas : une génération en échec est un résultat (rouge)."""
    with db.connect() as conn:
        _set_site(conn, site["id"], state="generating",
                  started_at=_dt.datetime.now(_dt.timezone.utc), error=None)
        conn.commit()

    def on_property(pid: str) -> None:
        # Posé AVANT toute publication : le guide n'est jamais une source de copie.
        with db.connect() as c:
            c.execute("UPDATE properties SET qualification_id = %s WHERE id = %s",
                      (qid, pid))
            _set_site(c, site["id"], property_id=pid)
            c.commit()
        site["property_id"] = pid

    t0 = time.monotonic()
    prev_age = settings.guest_cache_max_age_days
    settings.guest_cache_max_age_days = 0       # générer, jamais recopier un guide vendu
    error, res = None, None
    try:
        res = generate(city=site["label"], country_code=cc, lat=site["lat"],
                       lon=site["lon"], use_claude=True, do_translate=True,
                       enforce_limits=False, on_property=on_property)
        if res.get("cached"):
            error = "copie d'un guide voisin au lieu d'une génération (inattendu)"
    except Exception as exc:  # noqa: BLE001 — le passage continue au lieu suivant
        log.warning("Qualification %s : génération du lieu %s en échec", qid,
                    site["label"], exc_info=True)
        error = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        settings.guest_cache_max_age_days = prev_age
    duration = round(time.monotonic() - t0, 1)
    pid = site.get("property_id")
    with db.connect() as conn:
        cost = _property_cost(conn, pid) if pid else 0.0
        if pid:
            snap = snapshot(conn, pid, profile=site["profile"], label=site["label"],
                            country=cc)
        else:
            snap = {"profile": site["profile"], "label": site["label"], "country": cc,
                    "pois": None, "facts": None, "job": None}
        if error:
            snap["generation_error"] = error
    snap["held"] = bool(snap.get("held") or (res or {}).get("held"))
    snap["duration_s"], snap["cost_cts"] = duration, cost
    if snap.get("pois") is not None:
        urls = sample_websites(websites_of(snap["pois"]))
        client = web_client or _default_web_client()
        try:
            snap["web_probes"] = probe_websites(urls, client=client, sleep=sleep)
        finally:
            if web_client is None:
                client.close()
    results = QC.run_site_checks(snap)
    stored = {"results": results,
              "emergency_items": QC.emergency_items(snap),
              "guide_token": snap.get("guide_token")}
    with db.connect() as conn:
        _set_site(conn, site["id"], state="failed" if error and not pid else "done",
                  finished_at=_dt.datetime.now(_dt.timezone.utc), duration_s=duration,
                  cost_cts=cost, held=snap["held"], checks=stored, error=error)
        conn.commit()
    return stored


# ── Passage ──────────────────────────────────────────────────────────────────

def plan(cc: str, *, sites_arg: str | None = None, release: str | None = None,
         rescan: bool = False, max_cost_cts: float = R.DEFAULT_MAX_COST_CTS,
         scan_loader=None) -> dict:
    """À BLANC : lieux retenus et pourquoi, coût maximal et durée estimés. Aucun appel
    IA, aucune fiche, aucune ligne de passage."""
    cc = cc.upper()
    with db.connect() as conn:
        pending = unfinished_run(conn, cc)
        est = estimate_per_guide(conn, cc)
        if pending is not None:
            sites = run_sites(conn, pending["id"])
            todo = [s for s in sites if s["state"] != "done"]
            spent = run_cost_cts(conn, pending["id"])
            return {"country": cc, "resume": str(pending["id"]),
                    "sites": [_site_public(s) for s in sites],
                    "todo": len(todo), "spent_cts": spent, "estimate": est,
                    "max_cost_cts": max(float(pending["max_cost_cts"]), max_cost_cts),
                    "cost_max_cts": round(min(max_cost_cts + est["cost_cts"],
                                              spent + est["cost_cts"] * len(todo)), 2),
                    "duration_s": est["duration_s"] * len(todo), "notes": [],
                    "data_versions": pending["data_versions"]}
    sel = select_sites(cc, sites_arg=sites_arg, release=release, rescan=rescan,
                       scan_loader=scan_loader)
    n = len(sel["sites"])
    return {"country": cc, "resume": None, "sites": sel["sites"], "todo": n,
            "spent_cts": 0.0, "estimate": est, "max_cost_cts": max_cost_cts,
            # Le plafond s'applique AVANT chaque guide : un guide entamé va à son terme.
            "cost_max_cts": round(min(est["cost_cts"] * n,
                                      max_cost_cts + est["cost_cts"]), 2),
            "duration_s": est["duration_s"] * n, "notes": sel["notes"],
            "data_versions": sel["data_versions"], "selection": sel["selection"],
            "conclusive": n >= R.SITES_PER_COUNTRY}


def _site_public(s: dict) -> dict:
    return {"profile": s["profile"], "label": s["label"], "lat": s["lat"],
            "lon": s["lon"], "why": s.get("why") or {}, "state": s.get("state")}


def run(cc: str, *, max_cost_cts: float = R.DEFAULT_MAX_COST_CTS,
        sites_arg: str | None = None, release: str | None = None, rescan: bool = False,
        restart: bool = False, generate: Callable | None = None, scan_loader=None,
        web_client=None, report_dir: Path | None = None,
        sleep: Callable[[float], None] = time.sleep) -> dict:
    """Déroule (ou reprend) un passage et rend son rapport (dict, aussi enregistré)."""
    cc = cc.upper()
    if not guest_hold.kinds():
        raise QualifyError("la retenue V2-107 est éteinte (CASAGUIDE_GUEST_HOLD_ON vide) : "
                           "un guide incomplet ne serait pas vu comme tel — passage refusé")
    if generate is None:
        from .guest_guides import generate_guest_guide as generate  # noqa: PLC0415
    t0 = time.monotonic()
    with db.connect() as conn:
        pending = unfinished_run(conn, cc)
        if pending is not None and restart:
            conn.execute("UPDATE guest_qualifications SET state = 'failed', "
                         "finished_at = now(), error = 'abandonné (--restart)' "
                         "WHERE id = %s", (pending["id"],))
            pending = None
        if pending is not None:
            if sites_arg:
                raise QualifyError(f"un passage inachevé existe pour {cc} "
                                   f"({pending['id']}) : il reprend avec SES lieux. "
                                   "Pour imposer d'autres lieux : --restart.")
            qid = str(pending["id"])
            conn.execute("UPDATE guest_qualifications SET state = 'running', "
                         "max_cost_cts = %s WHERE id = %s", (max_cost_cts, qid))
            log.info("Reprise du passage %s", qid)
        else:
            sel = select_sites(cc, sites_arg=sites_arg, release=release, rescan=rescan,
                               scan_loader=scan_loader)
            qid = _create_run(conn, cc, sel, max_cost_cts)
        conn.commit()
        sites = run_sites(conn, qid)
    stopped = False
    for site in sites:
        if site["state"] == "done":
            continue                       # reprise : jamais refait ni repayé
        with db.connect() as conn:
            spent = run_cost_cts(conn, qid)
        if spent >= max_cost_cts:
            stopped = True
            log.warning("Plafond atteint (%.2f ≥ %.2f ct) : arrêt avant « %s »", spent,
                        max_cost_cts, site["label"])
            break
        log.info("Guide %d/%d — %s (%s)", site["ord"], len(sites), site["label"],
                 site["profile"])
        generate_site(qid, site, cc, generate=generate, web_client=web_client,
                      sleep=sleep)
    return finish(qid, stopped=stopped, elapsed_s=time.monotonic() - t0,
                  report_dir=report_dir)


def finish(qid: str, *, stopped: bool, elapsed_s: float,
           report_dir: Path | None = None) -> dict:
    """Contrôle des urgences sur les trois, verdict, rapport (JSON + fichier)."""
    with db.connect() as conn:
        q = conn.execute("SELECT * FROM guest_qualifications WHERE id = %s",
                         (qid,)).fetchone()
        sites = run_sites(conn, qid)
        cost = run_cost_cts(conn, qid)
        done = [s for s in sites if s["state"] in ("done", "failed") and s["checks"]]
        guides = [{"facts": None if s["checks"].get("emergency_items") is None else
                   {"emergency_numbers": {"items": s["checks"]["emergency_items"]}}}
                  for s in done]
        em = QC.run_country_checks(guides)
        for s, e in zip(done, em):
            s["results"] = list(s["checks"]["results"]) + [e]
        statuses = [r["status"] for s in done for r in s["results"]]
        complete = (len(done) == len(sites) and not stopped)
        # Passage incomplet (plafond, guide manquant) : jamais un verdict de couleur.
        verdict = QC.verdict(statuses, len(done) if complete else 0)
        report = build_report(q, sites, cost=cost, verdict=verdict, stopped=stopped,
                              elapsed_s=elapsed_s)
        md = render_markdown(report)
        out_dir = Path(report_dir or REPORT_DIR)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{q['country_code']}-{_dt.date.today().isoformat()}.md"
        path.write_text(md, encoding="utf-8")
        report["report_path"] = str(path)
        conn.execute(
            """UPDATE guest_qualifications SET state = %s, verdict = %s, cost_cts = %s,
                      report = %s, report_path = %s, finished_at = now()
                WHERE id = %s""",
            ("stopped" if stopped else "done", verdict, cost, Jsonb(report), str(path),
             qid))
        conn.commit()
    report["markdown"] = md
    return report


# ── Rejeu des contrôles (V2-117) ─────────────────────────────────────────────

def find_run(conn, cc: str, ref: str) -> dict:
    """Le passage `ref` (identifiant complet ou début, 8 caractères au moins) du pays."""
    ref = (ref or "").strip().lower()
    if len(ref) < 8:
        raise QualifyError("passage à rejouer : donner au moins les 8 premiers caractères "
                           "de son identifiant (ex. ae0e522f)")
    rows = conn.execute(
        """SELECT * FROM guest_qualifications
            WHERE country_code = %s AND id::text LIKE %s
            ORDER BY started_at DESC""", (cc.upper(), ref + "%")).fetchall()
    if not rows:
        raise QualifyError(f"aucun passage {cc.upper()} dont l'identifiant commence par "
                           f"{ref}")
    if len(rows) > 1:
        raise QualifyError(f"{len(rows)} passages {cc.upper()} commencent par {ref} : "
                           "préciser l'identifiant")
    return rows[0]


def recheck(cc: str, ref: str, *, web_client=None, report_dir: Path | None = None,
            sleep: Callable[[float], None] = time.sleep) -> dict:
    """Rejoue les contrôles D'AUJOURD'HUI sur les guides d'un passage existant (V2-117).

    Rien n'est régénéré ni payé : aucun appel IA, aucun pipeline, aucune écriture sur les
    fiches, les journaux ou les lieux du passage (`guest_qualification_sites` garde les
    résultats d'origine). Les guides sont relus en base (`snapshot`), les sites web
    relevés de nouveau (deux essais). Coût et durée d'un guide : ceux relevés au passage.
    Écrit un NOUVEAU fichier (`CC-AAAA-MM-JJ-reverif-<passage>-HHMMSS.md`, l'ancien reste)
    et, en base, seulement `report`, `report_path` et `verdict` du passage rejoué."""
    cc = cc.upper()
    t0 = time.monotonic()
    with db.connect() as conn:
        q = find_run(conn, cc, ref)
        qid = str(q["id"])
        sites = run_sites(conn, qid)
        cost = run_cost_cts(conn, qid)
        snaps: list[tuple[dict, dict]] = []
        for site in sites:
            if not site.get("property_id"):
                continue
            snap = snapshot(conn, site["property_id"], profile=site["profile"],
                            label=site["label"], country=cc)
            if site.get("error"):
                snap["generation_error"] = site["error"]
            snap["held"] = bool(snap.get("held") or site.get("held"))
            snap["duration_s"] = (float(site["duration_s"])
                                  if site.get("duration_s") is not None else None)
            snap["cost_cts"] = (float(site["cost_cts"])
                                if site.get("cost_cts") is not None else None)
            snaps.append((site, snap))
        conn.rollback()                    # lecture seule jusqu'ici
    client = web_client
    try:
        for _site, snap in snaps:
            if snap.get("pois") is None:
                continue
            client = client or _default_web_client()
            snap["web_probes"] = probe_websites(sample_websites(websites_of(snap["pois"])),
                                                client=client, sleep=sleep)
    finally:
        if web_client is None and client is not None:
            client.close()
    em = QC.run_country_checks([snap for _s, snap in snaps])
    by_id = {}
    for (site, snap), e in zip(snaps, em):
        by_id[site["id"]] = (QC.run_site_checks(snap) + [e], snap.get("guide_token"))
    for site in sites:
        if site["id"] in by_id:
            site["results"], tok = by_id[site["id"]]
            site["checks"] = {**(site.get("checks") or {}), "guide_token": tok}
        else:                              # guide jamais créé : résultats d'origine
            site["results"] = list((site.get("checks") or {}).get("results") or [])
    statuses = [r["status"] for s in sites for r in s["results"]]
    done = [s for s in sites if s["state"] in ("done", "failed") and s["results"]]
    complete = len(done) == len(sites) and q["state"] == "done"
    verdict = QC.verdict(statuses, len(done) if complete else 0)
    report = build_report(q, sites, cost=cost, verdict=verdict,
                          stopped=q["state"] == "stopped", elapsed_s=time.monotonic() - t0)
    prev = q.get("report") or {}
    report["recheck"] = {
        "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "previous_verdict": q.get("verdict"),
        "previous_report_path": q.get("report_path"),
        "previous_date": prev.get("date"),
        "run_date": (q["started_at"].date().isoformat() if q.get("started_at") else None)}
    md = render_markdown(report)
    out_dir = Path(report_dir or REPORT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    path = out_dir / f"{cc}-{stamp[:10]}-reverif-{qid[:8]}-{stamp[11:]}.md"
    n = 1
    while path.exists():                   # jamais d'écrasement
        n += 1
        path = out_dir / f"{cc}-{stamp[:10]}-reverif-{qid[:8]}-{stamp[11:]}-{n}.md"
    path.write_text(md, encoding="utf-8")
    report["report_path"] = str(path)
    with db.connect() as conn:
        conn.execute("UPDATE guest_qualifications SET verdict = %s, report = %s, "
                     "report_path = %s WHERE id = %s",
                     (verdict, Jsonb(report), str(path), qid))
        conn.commit()
    report["markdown"] = md
    return report


# ── Rapport ──────────────────────────────────────────────────────────────────

VERDICT_FR = {"vert": "VERT", "orange": "ORANGE", "rouge": "ROUGE",
              "non_concluant": "NON CONCLUANT"}
_MARK = {QC.GREEN: "🟢 vert", QC.ORANGE: "🟠 orange", QC.RED: "🔴 rouge",
         QC.NM: "⚪ non mesurable"}


def build_report(q: dict, sites: list[dict], *, cost: float, verdict: str,
                 stopped: bool, elapsed_s: float) -> dict:
    notes = list(((q.get("selection") or {}).get("notes")) or [])
    if stopped:
        notes.append(f"passage arrêté par le plafond de coût ({float(q['max_cost_cts']):.0f} "
                     "ct) — relancer la même commande avec un plafond plus haut le reprend")
    if len(sites) < R.SITES_PER_COUNTRY:
        notes.append(f"{len(sites)} lieu(x) seulement : verdict non concluant")
    return {
        "qualification_id": str(q["id"]), "country": q["country_code"],
        "date": _dt.date.today().isoformat(),
        "started_at": q["started_at"].isoformat() if q.get("started_at") else None,
        "verdict": verdict, "stopped": stopped,
        "cost_cts": cost, "max_cost_cts": float(q["max_cost_cts"]),
        "duration_s": round(sum(float(s["duration_s"] or 0) for s in sites), 1),
        "elapsed_s": round(elapsed_s, 1),
        "data_versions": q.get("data_versions") or {},
        "prompt_versions": q.get("prompt_versions") or {},
        "selection": q.get("selection") or {},
        "sites": [{"ord": s["ord"], "profile": s["profile"], "label": s["label"],
                   "lat": s["lat"], "lon": s["lon"], "why": s.get("why") or {},
                   "state": s["state"], "property_id": str(s["property_id"])
                   if s.get("property_id") else None,
                   "guide_token": (s.get("checks") or {}).get("guide_token"),
                   "cost_cts": float(s["cost_cts"]) if s.get("cost_cts") is not None
                   else None,
                   "duration_s": float(s["duration_s"]) if s.get("duration_s") is not None
                   else None,
                   "held": s.get("held"), "error": s.get("error"),
                   "results": s.get("results") or []} for s in sites],
        "notes": notes, "limits": LIMITS,
        "registry": "Ce verdict ne change AUCUN état du registre des pays : c'est André "
                    "qui ouvre un pays, en lisant ce rapport.",
    }


def render_markdown(rep: dict) -> str:
    """Le rapport d'une page, en français, pour un lecteur non développeur."""
    from enrich import web_location as wl  # noqa: PLC0415
    name = wl.country_name_fr(rep["country"]) or rep["country"]
    L = [f"# Qualification — {name} ({rep['country']}), {rep['date']}", ""]
    rc = rep.get("recheck")
    if rc:
        prev = VERDICT_FR.get(rc.get("previous_verdict"), rc.get("previous_verdict") or "—")
        L += [f"**Contrôles REJOUÉS** sur le passage {rep['qualification_id'][:8]} du "
              f"{rc.get('run_date') or '—'} (V2-117) : aucun guide régénéré, rien payé ; "
              "sites web relevés de nouveau. Verdict d'origine : "
              f"{prev}" + (f" (rapport {rc['previous_report_path']}, conservé)"
                           if rc.get("previous_report_path") else "") + ".", ""]
    L += [f"**Verdict des contrôles automatiques : {VERDICT_FR.get(rep['verdict'], rep['verdict'])}**",
          "", rep["registry"], "", "## Les lieux d'essai", ""]
    for s in rep["sites"]:
        why = (s.get("why") or {}).get("text") or ""
        L.append(f"{s['ord']}. **{QS.PROFILE_FR.get(s['profile'], s['profile']).capitalize()}"
                 f" — {s['label']}** ({s['lat']:.4f}, {s['lon']:.4f}) : {why}.")
    L += ["", "## Contrôles", ""]
    cols = [s for s in rep["sites"] if s.get("results")]
    if cols:
        L.append("| Contrôle | " + " | ".join(s["label"] for s in cols) + " |")
        L.append("|---|" + "---|" * len(cols))
        order = [r["key"] for r in cols[0]["results"]]
        for key in order:
            by = [next((r for r in s["results"] if r["key"] == key), None) for s in cols]
            label = next(r["label"] for r in by if r)
            L.append(f"| {label} | "
                     + " | ".join(_MARK.get(r["status"], r["status"]) if r else "—"
                                  for r in by) + " |")
    else:
        L.append("Aucun guide contrôlé.")
    L += ["", "## Défauts trouvés", ""]
    any_defect = False
    for s in cols:
        for r in s["results"]:
            if not r["defects"] and r["status"] != QC.NM:
                continue
            any_defect = True
            more = (f" (et {r['defects_total'] - len(r['defects'])} autre(s))"
                    if r["defects_total"] > len(r["defects"]) else "")
            head = f"- **{s['label']} — {r['label']}** ({r['status']}){more}"
            if r["status"] == QC.NM and r.get("note"):
                head += f" : {r['note']}"
            L.append(head)
            L += [f"  - {d}" for d in r["defects"]]
    if not any_defect:
        L.append("Aucun.")
    # V2-117 — ce que les contrôles ont vu SANS que cela pèse sur la couleur.
    L += ["", "## À vérifier par l'auditeur", "",
          "Relevé sans effet sur le verdict : numéros propres à un guide (locaux), sites "
          "indéterminés (refus d'automate, 5xx, délai, connexion refusée), aéroports "
          "écartés par le pipeline ou de pays inconnu.", ""]
    any_audit = False
    for s in cols:
        for r in s["results"]:
            if not r.get("to_audit"):
                continue
            any_audit = True
            more = (f" (et {r['to_audit_total'] - len(r['to_audit'])} autre(s))"
                    if r.get("to_audit_total", 0) > len(r["to_audit"]) else "")
            L.append(f"- **{s['label']} — {r['label']}**{more}")
            L += [f"  - {d}" for d in r["to_audit"]]
    if not any_audit:
        L.append("Rien.")
    airports = [(s["label"], r) for s in cols for r in s["results"]
                if r["key"] == "airports" and (r.get("figures") or {}).get("aéroports")]
    if airports:
        L += ["", "## Aéroports retenus", ""]
        L += [f"- {label} : {r['figures']['aéroports']}" for label, r in airports]
    L += ["", "## Coût et durée", "",
          f"- Coût total : {rep['cost_cts']:.2f} ct (plafond {rep['max_cost_cts']:.0f} ct ;"
          " le plafond se vérifie avant chaque guide, un guide entamé va à son terme)"]
    for s in rep["sites"]:
        c = f"{s['cost_cts']:.2f} ct" if s.get("cost_cts") is not None else "—"
        d = f"{s['duration_s']:.0f} s" if s.get("duration_s") is not None else "—"
        held = " — RETENU" if s.get("held") else ""
        err = f" — échec : {s['error']}" if s.get("error") else ""
        L.append(f"- {s['label']} : {c}, {d}{held}{err}")
    dv = rep.get("data_versions") or {}
    scan = (rep.get("selection") or {}).get("scan") or {}
    L += ["", "## Données et versions", "",
          f"- Overture : release {dv.get('overture_release', '—')}"
          + (f", repérage {scan.get('seconds')} s, pic {scan.get('peak_rss_mb')} Mo"
             if scan else "")
          + (" (grille en cache)" if dv.get("grid_from_cache") else ""),
          f"- Modèles : {rep['prompt_versions'].get('model', '—')} / "
          f"{rep['prompt_versions'].get('translate_model', '—')}"]
    if rep["notes"]:
        L += ["", "## Remarques", ""] + [f"- {n}" for n in rep["notes"]]
    L += ["", "## Limites", "", rep["limits"], ""]
    return "\n".join(L)


# ── Recette ──────────────────────────────────────────────────────────────────

def last_runs(conn) -> list[dict]:
    """Dernier passage TERMINÉ par pays (date, verdict, coût) — lu par la recette."""
    return [dict(r) for r in conn.execute(
        """SELECT DISTINCT ON (country_code) country_code, finished_at, verdict, cost_cts,
                  state
             FROM guest_qualifications WHERE state IN ('done', 'stopped')
            ORDER BY country_code, finished_at DESC NULLS LAST""")]
