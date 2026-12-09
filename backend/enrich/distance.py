"""Calcul des distances et temps de trajet (étape 4 du pipeline, §5.1).

Stratégie : OSRM (table service) pour la voiture et la marche, avec repli
sur une estimation haversine si le service est indisponible.

Disjoncteur : un serveur OSRM qui échoue est écarté pour le reste du
processus (variable _UNAVAILABLE) — on ne perd pas un timeout par catégorie
quand un service public est en panne, l'estimation prend le relais.

Les résultats sont stockés dans pois.* : aucun appel réseau côté voyageur.
"""
from __future__ import annotations

import logging

import httpx

from .overpass import haversine_m
from .settings import settings

# Vitesses de repli (estimation)
_WALK_KMH = 4.8
_DRIVE_KMH = 40.0
_DETOUR = 1.3  # facteur route réelle / vol d'oiseau

_OSRM_TIMEOUT_S = 8
_UNAVAILABLE: set[str] = set()  # serveurs écartés après un premier échec

log = logging.getLogger("casaguide.distance")

# ── V2-112b : un point « rabattu » trop loin n'a pas de temps de route ────────
#
# Constat RÉEL (9/12, Zahora → aéroport de Tanger, router.project-osrm.org) : la table
# rend 49 min, mais `destinations[i].distance` = 41 004 m — le service ne connaît pas
# de route au point demandé (au Maroc) et se rabat, SANS LE DIRE, sur le point de son
# graphe le plus proche, sur la côte espagnole. Le temps rendu est celui jusqu'à ce
# point. API OSRM v5 : `sources[]` / `destinations[]` sont des Waypoint dont `distance`
# est « the distance, in meters, from the input coordinate to the snapped coordinate ».
# Au-delà de `settings.osrm_max_snap_m`, la destination est INJOIGNABLE par ce réseau :
# ni durée ni distance, et `UNREACHABLE` posé (≠ « le service n'a pas répondu », qui rend
# `None` pour toute la table et laisse l'estimation à vol d'oiseau prendre le relais).
UNREACHABLE = "unreachable"


def _snap_m(waypoint) -> float | None:
    """Distance de rabattement d'un Waypoint OSRM, ou None si absente/illisible."""
    if not isinstance(waypoint, dict):
        return None
    d = waypoint.get("distance")
    return float(d) if isinstance(d, (int, float)) and not isinstance(d, bool) else None


def _snap_rows(base_url: str, data: dict, n: int) -> list[dict] | None:
    """Rabattements de la réponse : pour chaque destination `{snap_m, unreachable}`, ou
    None si le contrôle est éteint (seuil 0) ou si la réponse ne porte pas ces champs
    (comportement d'avant, noté au journal). L'origine rabattue au-delà du seuil rend
    TOUTES les destinations injoignables (aucun temps de la table n'est fiable)."""
    limit = settings.osrm_max_snap_m
    if not limit or limit <= 0:
        return None
    dests = data.get("destinations")
    srcs = data.get("sources")
    snaps = ([_snap_m(w) for w in dests[1:]]
             if isinstance(dests, list) and len(dests) == n + 1 else None)
    origin_snap = (_snap_m(srcs[0]) if isinstance(srcs, list) and srcs else None)
    if snaps is None or any(s is None for s in snaps):
        log.info("OSRM %s : distances de rabattement absentes de la réponse — temps "
                 "pris tels quels (contrôle V2-112b sans effet)", base_url)
        if origin_snap is None or origin_snap <= limit:
            return None
        snaps = [None] * n
    if origin_snap is not None and origin_snap > limit:
        log.warning("OSRM %s : ORIGINE rabattue à %d m du point demandé (seuil %d m) — "
                    "aucun temps de la table n'est fiable, %d destination(s) "
                    "injoignable(s)", base_url, round(origin_snap), round(limit), n)
        return [{"snap_m": None if s is None else round(s), "origin_snap_m":
                 round(origin_snap), "unreachable": True} for s in snaps]
    out = [{"snap_m": round(s), "unreachable": s > limit} for s in snaps]
    far = [r["snap_m"] for r in out if r["unreachable"]]
    if far:
        log.warning("OSRM %s : %d destination(s) rabattue(s) au-delà de %d m (%s m) — "
                    "injoignable(s) par ce réseau", base_url, len(far), round(limit),
                    ", ".join(str(m) for m in far))
    return out


def _osrm_table(base_url: str, origin: tuple[float, float],
                dests: list[tuple[float, float]], client: httpx.Client) -> list[dict] | None:
    """Interroge le service /table d'OSRM. Retourne [{dist_m, dur_s}] ou None si échec.

    V2-112b : une destination rabattue au-delà de `settings.osrm_max_snap_m` (ou toutes,
    si c'est l'origine) rend `{dist_m: None, dur_s: None, status: UNREACHABLE, snap_m}`.
    Les autres lignes gardent la forme d'avant, plus `snap_m` quand la réponse le dit."""
    if base_url in _UNAVAILABLE:
        return None
    coords = ";".join(f"{lon},{lat}" for lat, lon in [origin, *dests])
    url = f"{base_url}/table/v1/driving/{coords}"
    try:
        resp = client.get(url, params={
            "sources": "0",
            "annotations": "duration,distance",
        }, headers={"User-Agent": settings.user_agent}, timeout=_OSRM_TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != "Ok":
            return None
        durations = data["durations"][0][1:]   # ligne 0 = origine -> chaque destination
        distances = data["distances"][0][1:]
        rows = [
            {"dist_m": round(d) if d is not None else None,
             "dur_s": round(t) if t is not None else None}
            for d, t in zip(distances, durations)
        ]
    except (httpx.HTTPError, KeyError, IndexError, TypeError):
        _UNAVAILABLE.add(base_url)  # disjoncteur : plus d'appels vers ce serveur
        return None
    snaps = _snap_rows(base_url, data, len(rows))
    if snaps is None:
        return rows
    for r, sn in zip(rows, snaps):
        if sn["snap_m"] is not None:
            r["snap_m"] = sn["snap_m"]
        if sn["unreachable"]:
            r.update(dist_m=None, dur_s=None, status=UNREACHABLE)
            if "origin_snap_m" in sn:
                r["origin_snap_m"] = sn["origin_snap_m"]
    return rows


def is_unreachable(row: dict | None) -> bool:
    """Ligne de table « injoignable par ce réseau » (V2-112b) — jamais « service muet »."""
    return bool(row) and row.get("status") == UNREACHABLE


def compute_distances(origin: tuple[float, float], pois: list[dict],
                      client: httpx.Client | None = None) -> None:
    """Complète chaque POI avec dist_walk_m / walk_min / dist_drive_m / drive_min.

    Modifie les dicts en place. `origin` = (lat, lon) du logement.

    V2-112b : un mode INJOIGNABLE (point rabattu au-delà du seuil, `_osrm_table`) laisse
    sa durée et sa distance à None — jamais l'estimation à vol d'oiseau, réservée au
    service muet — et pose `p["_unreachable"][mode] = distance de rabattement` (clé de
    travail, jamais écrite en base ; lue par `overpass.apply_drive_cap`).
    """
    if not pois:
        return
    own_client = client is None
    client = client or httpx.Client(timeout=_OSRM_TIMEOUT_S)
    try:
        dests = [(p["lat"], p["lon"]) for p in pois]
        drive = _osrm_table(settings.osrm_drive_url, origin, dests, client)
        walk = _osrm_table(settings.osrm_walk_url, origin, dests, client)

        for i, p in enumerate(pois):
            p.pop("_unreachable", None)      # V2-112b : état du dernier calcul seulement
            crow = p.get("crow_m") or haversine_m(origin[0], origin[1], p["lat"], p["lon"])
            est_m = round(crow * _DETOUR)

            d = drive[i] if drive else None
            if is_unreachable(d):
                p["dist_drive_m"] = p["drive_min"] = None
                p.setdefault("_unreachable", {})["drive"] = d.get("snap_m")
            else:
                p["dist_drive_m"] = (d or {}).get("dist_m") or est_m
                dur = (d or {}).get("dur_s")
                p["drive_min"] = round(dur / 60) if dur else max(1, round(est_m / 1000 / _DRIVE_KMH * 60))

            w = walk[i] if walk else None
            if is_unreachable(w):
                p["dist_walk_m"] = p["walk_min"] = None
                p.setdefault("_unreachable", {})["walk"] = w.get("snap_m")
            else:
                p["dist_walk_m"] = (w or {}).get("dist_m") or est_m
                wdur = (w or {}).get("dur_s")
                p["walk_min"] = round(wdur / 60) if wdur else max(1, round(est_m / 1000 / _WALK_KMH * 60))
    finally:
        if own_client:
            client.close()
