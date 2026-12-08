#!/usr/bin/env python3
"""Mémoire de secteur d'un POINT — ce que la génération ferait, EN LECTURE SEULE (V2-97).

Pour un point (lat, lon, pays) ou une fiche (`--property`), affiche : la commune officielle
et le libellé, la densité et le RAYON DE PARTAGE, puis, par type de fait, la décision que
prendrait la génération — mémoire retrouvée (distance, âge, version) ou collecte fraîche
(et pourquoi : absent, périmé, version). V2-97c : c'est la décision de la génération
elle-même (`SectorMemory.decide`) — le plus proche fait VALABLE du rayon, et les faits
plus proches écartés sont nommés.

**Aucune écriture** (transaction en lecture seule). **Aucun appel payant** : ni IA, ni web.
Réseau gratuit seulement, et seulement si demandé ou nécessaire :
  · commune d'un point nu : géocodage inverse Nominatim (public, gratuit), sauf
    `--commune` ou `--no-network` (repli : aucune commune → faits réglementaires « ? ») ;
  · densité : `--density N`, sinon celle mesurée par la dernière génération de la fiche
    (étape `sector`), sinon `--measure` (UNE requête Overpass — elle compte dans le quota
    de l'instance à clé si elle est configurée), sinon inconnue (rayon de base).

Usage :
    python ops/sector_memory.py 37.925591 -0.721669 ES
    python ops/sector_memory.py --property 1a2b3c4d
    python ops/sector_memory.py 41.3851 2.1734 ES --density 11495 --commune Barcelona
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                       # ops/ (import opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))    # backend/ (import enrich.*)
import opsenv  # noqa: E402


def _property(conn, prefix: str) -> dict:
    row = conn.execute(
        """SELECT id::text, city, country_code, ST_Y(geom) AS lat, ST_X(geom) AS lon,
                  official_commune, official_commune_norm, place_label, area_fact_ids
             FROM properties WHERE id::text LIKE %s""", (prefix + "%",)).fetchall()
    if len(row) != 1:
        sys.exit(f"❌ {len(row)} fiche(s) pour {prefix!r} (il en faut exactement une)")
    return row[0]


def _last_density(conn, pid: str) -> int | None:
    row = conn.execute(
        """SELECT steps->'sector'->>'density' AS d FROM enrichment_jobs
            WHERE property_id = %s AND steps ? 'sector'
            ORDER BY started_at DESC NULLS LAST LIMIT 1""", (pid,)).fetchone()
    return int(row["d"]) if row and row["d"] not in (None, "") else None


_WHY = {"absent": "absent", "forced": "forcé", "empty": "marqueur sans pick (orphelin)",
        "stale": "périmé", "version": "version"}


def _why(dec, row, max_age, schema_v) -> str:
    if dec.reason == "version":
        return f"version {(row['content'] or {}).get('v')}≠{schema_v}"
    if dec.reason == "stale":
        return f"périmé {dec.age_days} j > {max_age} j"
    return _WHY.get(dec.reason, dec.reason)


def decide(conn, mem, rules: dict, sector, pipeline) -> list[dict]:
    """Une ligne par type de fait : ce que la génération ferait. V2-97c : la MÊME
    décision que la génération (`SectorMemory.decide`, et `pipeline.reputed_decision`
    pour la sélection éditoriale) — aucune règle recopiée ici."""
    out = []
    for ft, (max_age, schema_v) in sorted(rules.items()):
        regulatory = sector.is_regulatory(ft)
        if regulatory and not mem.place.get("commune_norm"):
            out.append({"fact_type": ft, "nature": "commune", "action": "?",
                        "why": "commune inconnue"})
            continue
        if ft == pipeline.REPUTED_FACT_TYPE:
            dec = pipeline.reputed_decision(conn, mem)
        else:
            dec = mem.decide(conn, ft, max_age_days=max_age, schema_v=schema_v)
        row = mem._found.get(ft)
        line = {"fact_type": ft, "nature": "commune" if regulatory else "proximité"}
        if row is not None:
            content = row["content"] or {}
            line.update(id=str(row["id"])[:8], age_days=row["age_days"],
                        v=content.get("v"), dist_m=row.get("dist_m"))
        if dec.use:
            why = f"≤ {max_age} j"
        else:
            why = _why(dec, row, max_age, schema_v)
            if row is not None and dec.reason != "empty":
                why += " (fusion, même ligne)"
        passed = mem.passed_over(ft)
        if passed:
            why += " ; écarté(s) plus proche(s) : " + ", ".join(
                f"{_WHY.get(p['why'], p['why'])} à {p['dist_m']} m ({p['age_days']} j)"
                for p in passed)
        if row is not None and (row["content"] or {}).get("truncated") is True:
            # V2-112 : fait né d'une réponse tronquée au plafond — liste INCOMPLÈTE.
            why += (f" ; TRONQUÉ ({(row['content'] or {}).get('truncated_kept', '?')} "
                    f"objet(s) gardé(s))")
            line["truncated"] = True
        line.update(action="mémoire" if dec.use else "collecte", why=why)
        out.append(line)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("lat", nargs="?", type=float)
    ap.add_argument("lon", nargs="?", type=float)
    ap.add_argument("country", nargs="?")
    ap.add_argument("--property", help="id (ou préfixe) d'une fiche")
    ap.add_argument("--density", type=int, help="densité à supposer (lieux de sortie)")
    ap.add_argument("--measure", action="store_true",
                    help="mesurer la densité (UNE requête Overpass)")
    ap.add_argument("--commune", help="commune officielle à supposer (point nu)")
    ap.add_argument("--no-network", action="store_true",
                    help="aucun appel réseau (ni Nominatim, ni Overpass)")
    ap.add_argument("--env-file", default=None, help="backend/.env à charger")
    ap.add_argument("--dsn", default=None, help="DSN PostgreSQL (défaut : CASAGUIDE_DB)")
    args = ap.parse_args()
    opsenv.load_env(args.env_file)
    from enrich import geocode, overpass, pipeline, sector  # noqa: PLC0415
    from enrich.sector_store import SectorMemory  # noqa: PLC0415

    dsn = args.dsn or os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        density, density_src = args.density, "option" if args.density is not None else None
        if args.property:
            p = _property(conn, args.property)
            lat, lon, cc = p["lat"], p["lon"], p["country_code"]
            if p["official_commune_norm"]:
                place, place_src = {"commune": p["official_commune"],
                                    "commune_norm": p["official_commune_norm"],
                                    "label": p["place_label"]}, "fiche"
            else:
                place, place_src = sector.place_fallback(p["city"]), "repli saisie"
            if density is None:
                density = _last_density(conn, p["id"])
                density_src = "dernière génération" if density is not None else None
            print(f"🏠 Fiche {p['id'][:8]} — saisie « {p['city']} »")
            if p["area_fact_ids"]:
                print(f"   faits retenus par sa génération : {len(p['area_fact_ids'])}")
        else:
            if args.lat is None or args.lon is None or not args.country:
                ap.error("lat lon pays, ou --property")
            lat, lon, cc = args.lat, args.lon, args.country.upper()
            place, place_src = None, None
            if args.commune:
                c = args.commune.strip()
                place, place_src = {"commune": c, "commune_norm": sector.norm_place(c),
                                    "label": c}, "option"
            elif not args.no_network:
                place = sector.place_from_reverse(geocode.reverse(lat, lon, cc))
                place_src = "géocodage inverse" if place else None
            if place is None:
                place, place_src = {"commune": None, "commune_norm": None,
                                    "label": "?"}, "inconnue"
        if lat is None:
            sys.exit("❌ point inconnu")
        if density is None and args.measure and not args.no_network:
            pool = overpass.fetch_named_sorties(lat, lon)
            density, density_src = pipeline._sorties_density(pool, {}, (lat, lon))
            density_src = f"mesurée ({density_src})"
        mem = SectorMemory(country_code=cc, lat=lat, lon=lon, density=density or None,
                           place=place)
        print(f"📍 {lat:.6f}, {lon:.6f} ({cc}) — commune {place['commune'] or '?'} "
              f"[{place_src}], libellé « {place['label']} »")
        print(f"   densité {density if density is not None else 'inconnue'}"
              f"{' (' + density_src + ')' if density_src else ''} → rayon de partage "
              f"{mem.radius_m} m\n")
        rows = decide(conn, mem, pipeline.sector_fact_rules(), sector, pipeline)
        conn.rollback()
    print(f"{'fait':24} {'clé':9} {'décision':9} {'dist.':>7} {'âge':>5} {'v':>3}  "
          f"{'id':8}  motif")
    for r in rows:
        dist = f"{r['dist_m']} m" if r.get("dist_m") is not None else "—"
        age = f"{r['age_days']} j" if r.get("age_days") is not None else "—"
        print(f"{r['fact_type']:24} {r['nature']:9} {r['action']:9} {dist:>7} {age:>5} "
              f"{str(r.get('v') if r.get('v') is not None else '—'):>3}  "
              f"{r.get('id', '—'):8}  {r['why']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
