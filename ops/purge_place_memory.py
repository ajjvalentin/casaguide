#!/usr/bin/env python3
"""Purge de la mémoire par lieu (V2-99b) — geste de l'EXPLOITANT.

Une erreur mémorisée (description fausse d'un lieu) se propage à chaque guide voyageur
suivant du quartier. Ce script la retire de la circulation :

    # à blanc (défaut) : lignes trouvées, langues, âge, guides qui ont reçu ce contenu
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/purge_place_memory.py --ref osm node/123
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/purge_place_memory.py \\
        --name "Bar Manolo" --lat 37.9256 --lon -0.7217
    # agir
    … --ref osm node/123 --apply

`--ref SOURCE REF` désigne un lieu à référence mondiale (toutes catégories) ; `--name`
+ `--lat`/`--lon` un lieu web (même nom normalisé, à moins du rayon de la mémoire,
`CASAGUIDE_PLACE_MEMORY_NAME_RADIUS_M`, ou `--radius`).

Agir = marquer la ligne invalidée (`invalidated_why = 'purge'`), JAMAIS la supprimer ;
le guide suivant redemandera la description. AUCUNE fiche de guide n'est modifiée (un
guide voyageur vendu reste tel qu'il a été livré) : la liste des guides concernés est
affichée pour que l'exploitant décide, au cas par cas, d'une correction à la main.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parent))          # ops/ (opsenv)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))  # enrich.*
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.purge_place_memory")


def _default_dsn() -> str:
    return os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")


def _short(text: str | None, n: int = 90) -> str:
    if text is None:
        return "(rien à dire)"
    return text if len(text) <= n else text[: n - 1] + "…"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Retire de la circulation la mémoire d'un lieu (V2-99b).")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--ref", nargs=2, metavar=("SOURCE", "REF"),
                        help="référence mondiale, ex. --ref osm node/123")
    target.add_argument("--name", help="nom d'un lieu web (avec --lat et --lon)")
    parser.add_argument("--lat", type=float)
    parser.add_argument("--lon", type=float)
    parser.add_argument("--radius", type=float, default=None,
                        help="rayon en mètres (défaut : réglage de la mémoire)")
    parser.add_argument("--apply", action="store_true",
                        help="invalider les lignes trouvées (sinon : à blanc)")
    parser.add_argument("--dsn", default=None,
                        help="DSN PostgreSQL (défaut : CASAGUIDE_DB ou postgresql:///casaguide).")
    parser.add_argument("--env-file", help="chemin d'un .env à charger (défaut : backend/.env).")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    loaded = opsenv.load_env(args.env_file)
    if loaded:
        log.info("· configuration chargée depuis %s", loaded)
    if args.name and (args.lat is None or args.lon is None):
        log.error("✗ --name exige --lat et --lon")
        return 2

    from enrich import place_memory  # noqa: PLC0415 — après le .env

    try:
        conn = psycopg.connect(args.dsn or _default_dsn(), row_factory=dict_row)
    except psycopg.OperationalError as exc:
        log.error("✗ connexion à la base impossible : %s", exc)
        return 1

    with conn:
        if args.ref:
            rows = place_memory.find_for_purge(conn, ref_source=args.ref[0], ref=args.ref[1])
            what = f"{args.ref[0]} {args.ref[1]}"
        else:
            rows = place_memory.find_for_purge(conn, name=args.name, lat=args.lat,
                                               lon=args.lon, radius_m=args.radius)
            what = f"« {args.name} » près de ({args.lat}, {args.lon})"
        tag = "" if args.apply else "[à blanc] "
        if not rows:
            log.info("%sAucune ligne de mémoire pour %s.", tag, what)
            conn.rollback()
            return 0
        log.info("%sMémoire de %s — %d ligne(s) :", tag, what, len(rows))
        for r in rows:
            state = (f"invalidée ({r['invalidated_why']})" if r["invalidated_at"]
                     else "active")
            log.info("  %s  %s/%s  %s — %.0f j, v%s, %s", r["id"], r["country_code"],
                     r["category_code"], r["name"], float(r["age_days"]), r["prompt_v"],
                     state)
            log.info("      description : %s", _short(r["description_md"]))
            log.info("      traductions : %s", ", ".join(r["langs"]) or "aucune")
        ids = [str(r["id"]) for r in rows]
        guides = place_memory.served_guides(conn, ids)
        log.info("Guides dont une fiche a reçu ce contenu : %d", len(guides))
        for g in guides:
            log.info("  %s  %s (%s, %s) — %d fiche(s), %s", g["property_id"], g["name"],
                     "voyageur" if g["guest_guide"] else "logement", g["status"],
                     g["pois"], "/".join(sorted(x for x in g["how"] if x)))
        if args.apply:
            n = place_memory.purge(conn, ids)
            conn.commit()
            log.info("Terminé : %d ligne(s) invalidée(s) (motif « purge ») ; aucune fiche "
                     "de guide modifiée.", n)
        else:
            conn.rollback()
            log.info("Terminé (à blanc, rien n'est écrit) : %d ligne(s) seraient "
                     "invalidée(s). Relancer avec --apply pour agir.", len(ids))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
