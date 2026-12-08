"""Banc de qualification par pays (V2-111) — CHOIX DES TROIS LIEUX D'ESSAI par les données.

But : trois lieux où des vacanciers logent réellement, de profils différents — une GRANDE
VILLE, une STATION, un VILLAGE — sans liste de villes écrite à la main, sans IA, à partir
d'Overture (thème `places`, déjà utilisé par le projet, `enrich/overture.py`).

Deux temps :
  · `scan_country` (réseau, DuckDB/S3) : UNE requête agrégée par maille de
    `SITE_CELL_DEG` sur l'emprise TERRESTRE du pays (Overture `divisions`,
    `division_area`, sous-type `country`), limitée aux lieux dont l'adresse porte le
    pays : par maille, hébergements, sorties, commerces, total, centre des hébergements,
    communes des hébergements. Le résultat est gardé en CACHE par (pays, release,
    maille) : un passage à blanc suivi de `--run` ne relit pas S3, et le choix est
    DÉTERMINISTE pour une même release.
  · `choose_sites` (PURE) : les trois profils, la distance minimale, les chiffres qui
    ont conduit au choix. Le point d'ancrage est le CENTRE DES HÉBERGEMENTS de la maille,
    jamais un centroïde administratif.

Coût mesuré du repérage (8/12, depuis un poste en Suisse, release 2026-11-18.0) : ES
285 s / 1 641 requêtes HTTP / pic 185 Mo ; FR 542 s / pic 188 Mo — sous le plafond de
la mission (10 min, 1 Go). `scan_country` mesure durée et mémoire à chaque passage et
le rapport les dit ; au-delà des gardes de `qualify_rules`, le rapport le signale.

Les distances entre mailles candidates se calculent ici en Python (grand cercle) : elles
servent au CHOIX des lieux, jamais à une distance montrée au voyageur (celles-là restent
en PostGIS).
"""
from __future__ import annotations

import json
import logging
import math
import re
import resource
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Callable

from . import qualify_rules as R

log = logging.getLogger("casaguide.qualify_sites")

PROFILES = ("city", "resort", "village")
PROFILE_FR = {"city": "grande ville", "resort": "station", "village": "village"}

_OVERTURE_S3 = "s3://overturemaps-us-west-2/release"


class ScanError(RuntimeError):
    """Le repérage du pays n'a pas pu se faire (source illisible, pays inconnu)."""


# ── Repérage (réseau) ─────────────────────────────────────────────────────────

def _divisions_src(release: str, source: str | None = None) -> str:
    return source or f"{_OVERTURE_S3}/{release}/theme=divisions/type=division_area/*"


def _places_src(release: str, source: str | None = None) -> str:
    return source or f"{_OVERTURE_S3}/{release}/theme=places/type=place/*"


def _sql_list(values) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


def country_bbox_sql(cc: str, release: str, source: str | None = None) -> str:
    return f"""SELECT bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax, is_land
                 FROM read_parquet('{_divisions_src(release, source)}', hive_partitioning=1)
                WHERE subtype = 'country' AND country = '{cc}'"""


def grid_sql(cc: str, release: str, bbox: tuple, cell: float,
             source: str | None = None) -> str:
    """Agrégat PAR MAILLE (seuls quelques milliers de lignes reviennent). Le point d'un
    lieu Overture est sa bbox (xmin = xmax) : la géométrie n'est pas lue."""
    x0, y0, x1, y1 = bbox
    lodging = f"taxonomy.hierarchy[1] IN ({_sql_list(R.LODGING_ROOTS)})"
    outing = f"taxonomy.hierarchy[1] IN ({_sql_list(R.OUTING_ROOTS)})"
    shop = f"taxonomy.hierarchy[1] IN ({_sql_list(R.SHOP_ROOTS)})"
    return f"""
        SELECT floor(bbox.xmin / {cell})::INT AS gx, floor(bbox.ymin / {cell})::INT AS gy,
               count(*) FILTER (WHERE {lodging}) AS lodging,
               count(*) FILTER (WHERE {outing})  AS outings,
               count(*) FILTER (WHERE {shop})    AS shops,
               count(*)                          AS total,
               avg(bbox.ymin) FILTER (WHERE {lodging}) AS lat,
               avg(bbox.xmin) FILTER (WHERE {lodging}) AS lon,
               list(addresses[1].locality) FILTER (WHERE {lodging}
                    AND addresses[1].locality IS NOT NULL) AS localities
          FROM read_parquet('{_places_src(release, source)}', hive_partitioning=1)
         WHERE bbox.xmin BETWEEN {x0} AND {x1} AND bbox.ymin BETWEEN {y0} AND {y1}
           AND addresses[1].country = '{cc}'
         GROUP BY ALL"""


def _peak_rss_mb() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024) if sys.platform == "darwin" else r / 1024, 1)


def _top_localities(names) -> list[list]:
    """Communes les plus citées par les hébergements d'une maille (au plus cinq), ordre
    DÉTERMINISTE : nombre décroissant puis nom."""
    c = Counter(n.strip() for n in (names or []) if n and n.strip())
    return [[n, k] for n, k in sorted(c.items(), key=lambda t: (-t[1], t[0]))[:5]]


def scan_country(cc: str, release: str, *, connect: Callable,
                 cell: float = R.SITE_CELL_DEG,
                 places_source: str | None = None,
                 divisions_source: str | None = None) -> dict:
    """Repère les hébergements d'un pays (une requête d'emprise, une requête agrégée).
    `connect` rend une connexion DuckDB (celle d'`enrich.overture`, mémoire plafonnée).
    Lève `ScanError` si le pays n'a pas d'emprise dans la release."""
    cc = cc.upper()
    if not re.fullmatch(r"[A-Z]{2}", cc):
        raise ScanError(f"code pays invalide : {cc!r}")
    t0 = time.monotonic()
    con = connect()
    try:
        rows = con.execute(country_bbox_sql(cc, release, divisions_source)).fetchall()
        land = [r for r in rows if r[4]] or rows
        if not land:
            raise ScanError(f"aucune emprise pour {cc} dans Overture {release} "
                            "(divisions/division_area, sous-type country)")
        bbox = (float(min(r[0] for r in land)), float(min(r[1] for r in land)),
                float(max(r[2] for r in land)), float(max(r[3] for r in land)))
        t1 = time.monotonic()
        grid = con.execute(grid_sql(cc, release, bbox, cell, places_source)).fetchall()
    finally:
        con.close()
    t2 = time.monotonic()
    cells = []
    for gx, gy, lodging, outings, shops, total, lat, lon, locs in grid:
        cells.append({"gx": int(gx), "gy": int(gy), "lodging": int(lodging),
                      "outings": int(outings), "shops": int(shops), "total": int(total),
                      "lat": round(float(lat), 5) if lat is not None else None,
                      "lon": round(float(lon), 5) if lon is not None else None,
                      "localities": _top_localities(locs)})
    cells.sort(key=lambda c: (c["gx"], c["gy"]))
    return {"country": cc, "release": release, "cell_deg": cell,
            "bbox": [round(v, 5) for v in bbox], "cells": cells,
            "places": sum(c["total"] for c in cells),
            "lodging": sum(c["lodging"] for c in cells),
            "scan": {"seconds_bbox": round(t1 - t0, 1),
                     "seconds_grid": round(t2 - t1, 1),
                     "seconds": round(t2 - t0, 1), "peak_rss_mb": _peak_rss_mb()}}


def cache_path(cache_dir: str | Path, cc: str, release: str, cell: float) -> Path:
    return Path(cache_dir) / f"grid_{cc.upper()}_{release}_{cell:g}.json"


def load_or_scan(cc: str, release: str, *, cache_dir: str | Path, connect: Callable,
                 rescan: bool = False, cell: float = R.SITE_CELL_DEG) -> dict:
    """Grille du pays : le cache (pays, release, maille) s'il existe, sinon un repérage
    écrit en cache (écriture atomique). `from_cache` dit d'où vient la grille."""
    p = cache_path(cache_dir, cc, release, cell)
    if p.exists() and not rescan:
        data = json.loads(p.read_text(encoding="utf-8"))
        data["from_cache"] = True
        return data
    data = scan_country(cc, release, connect=connect, cell=cell)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
    data["from_cache"] = False
    return data


def scan_warnings(scan: dict | None) -> list[str]:
    """Gardes de coût du repérage (mission § 2.2 point 5)."""
    if not scan:
        return []
    out = []
    if (scan.get("seconds") or 0) > R.SCAN_MAX_SECONDS:
        out.append(f"repérage de {scan['seconds']:.0f} s, au-delà de {R.SCAN_MAX_SECONDS} s "
                   "— proposer une autre voie (grille grossière, échantillonnage)")
    if (scan.get("peak_rss_mb") or 0) > R.SCAN_MAX_MEMORY_MB:
        out.append(f"repérage à {scan['peak_rss_mb']:.0f} Mo, au-delà de "
                   f"{R.SCAN_MAX_MEMORY_MB} Mo")
    return out


# ── Choix (PUR) ───────────────────────────────────────────────────────────────

def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Grand cercle (km) entre deux points (lat, lon) — choix des lieux seulement."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 6371.0088 * 2 * math.asin(min(1.0, math.sqrt(h)))


def _point(c: dict) -> tuple[float, float]:
    return (c["lat"], c["lon"])


def _label(c: dict) -> str:
    locs = c.get("localities") or []
    return locs[0][0] if locs else f"{c['lat']:.3f}, {c['lon']:.3f}"


def _candidates(cells: list[dict], profile: str) -> list[dict]:
    """Mailles admissibles d'un profil, triées du meilleur au moins bon (ordre TOTAL :
    les égalités se départagent par les coordonnées de maille)."""
    ok = [c for c in cells if c.get("lat") is not None and c.get("lon") is not None]
    if profile == "city":
        sel = [c for c in ok if c["lodging"] >= R.CITY_MIN_LODGING]
        return sorted(sel, key=lambda c: (-c["outings"], -c["lodging"], c["gx"], c["gy"]))
    if profile == "resort":
        sel = [c for c in ok if c["lodging"] >= R.RESORT_MIN_LODGING]
        return sorted(sel, key=lambda c: (-resort_score(c), -c["lodging"],
                                          c["gx"], c["gy"]))
    sel = [c for c in ok if R.VILLAGE_MIN_LODGING <= c["lodging"] <= R.VILLAGE_MAX_LODGING
           and c["shops"] <= R.VILLAGE_MAX_SHOPS]
    return sorted(sel, key=lambda c: (-c["lodging"], c["shops"], c["total"],
                                      c["gx"], c["gy"]))


def resort_score(c: dict) -> float:
    return round(c["lodging"] / (c["shops"] + R.RESORT_SHOP_SMOOTHING), 3)


def _why(profile: str, c: dict, rank: int, n: int) -> dict:
    figures = {"hébergements": c["lodging"], "sorties": c["outings"],
               "commerces": c["shops"], "lieux": c["total"]}
    if profile == "city":
        text = (f"maille la plus riche en sorties ({c['outings']}) parmi les {n} qui "
                f"comptent au moins {R.CITY_MIN_LODGING} hébergements")
    elif profile == "resort":
        figures["hébergements par commerce"] = resort_score(c)
        text = (f"plus forte densité d'hébergements rapportée aux commerces "
                f"({c['lodging']} hébergements pour {c['shops']} commerces) parmi les {n} "
                f"mailles d'au moins {R.RESORT_MIN_LODGING} hébergements")
    else:
        text = (f"petite zone d'hébergements ({c['lodging']}) à faible densité de "
                f"commerces ({c['shops']}), parmi {n} mailles admissibles")
    if rank:
        text += f" (rang {rank + 1} : les mieux classées étaient trop proches d'un autre lieu)"
    return {"text": text, "figures": figures, "cell": [c["gx"], c["gy"]],
            "localities": c.get("localities") or []}


def choose_sites(cells: list[dict], *,
                 min_distance_km: float = R.SITE_MIN_DISTANCE_KM) -> dict:
    """Choisit au plus trois lieux, un par profil, dans l'ordre ville → station →
    village, chacun à au moins `min_distance_km` des précédents. PURE et déterministe.

    Si aucun candidat d'un profil ne respecte la distance (petit pays), la contrainte est
    levée POUR CE PROFIL et c'est noté. Un profil sans aucun candidat est absent (jamais
    inventé) : le rapport conclut alors « non concluant »."""
    chosen: list[dict] = []
    notes: list[str] = []
    used: set[tuple[int, int]] = set()
    for profile in PROFILES:
        cands = [c for c in _candidates(cells, profile) if (c["gx"], c["gy"]) not in used]
        if not cands:
            notes.append(f"aucune maille ne répond au profil « {PROFILE_FR[profile]} »")
            continue
        pick, rank = None, 0
        for i, c in enumerate(cands):
            if all(distance_km(_point(c), (s["lat"], s["lon"])) >= min_distance_km
                   for s in chosen):
                pick, rank = c, i
                break
        relaxed = False
        if pick is None:
            pick, rank, relaxed = cands[0], 0, True
            notes.append(f"« {PROFILE_FR[profile]} » : aucun candidat à {min_distance_km:g} km "
                         "des autres lieux — distance minimale levée (pays trop petit)")
        used.add((pick["gx"], pick["gy"]))
        why = _why(profile, pick, rank, len(cands))
        if relaxed:
            why["distance_relaxed"] = True
        chosen.append({"profile": profile, "label": _label(pick),
                       "lat": pick["lat"], "lon": pick["lon"], "why": why})
    for s in chosen:
        s["nearest_other_km"] = (round(min(distance_km((s["lat"], s["lon"]),
                                                       (o["lat"], o["lon"]))
                                           for o in chosen if o is not s), 1)
                                 if len(chosen) > 1 else None)
    return {"sites": chosen, "notes": notes}


# ── Lieux imposés (`--sites`) ─────────────────────────────────────────────────

def parse_sites_arg(text: str) -> list[dict]:
    """« lat,lon,libellé;lat,lon,libellé;… » → lieux imposés (profils dans l'ordre ville,
    station, village). Lève ValueError sur une entrée mal formée ou plus de trois lieux."""
    items = [t.strip() for t in (text or "").split(";") if t.strip()]
    if not items:
        raise ValueError("--sites vide")
    if len(items) > len(PROFILES):
        raise ValueError(f"--sites : {len(PROFILES)} lieux au plus")
    out = []
    for profile, item in zip(PROFILES, items):
        parts = [p.strip() for p in item.split(",", 2)]
        if len(parts) != 3 or not parts[2]:
            raise ValueError(f"--sites : « {item} » n'est pas « lat,lon,libellé »")
        lat, lon = float(parts[0]), float(parts[1])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"--sites : coordonnées hors bornes dans « {item} »")
        out.append({"profile": profile, "label": parts[2], "lat": lat, "lon": lon,
                    "why": {"text": "lieu imposé par l'exploitant (--sites)",
                            "figures": {}, "imposed": True}})
    return out
