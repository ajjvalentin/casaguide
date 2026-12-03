#!/usr/bin/env python3
"""Revérification planifiée des lieux auprès de leur source d'origine (V2-93).

Chaque nuit (timer systemd `casaguide-refresh-pois.timer`), ne traite que les
logements DUS : publiés (hors guide voyageur et démonstration) dont au moins une
fiche retenue OSM/Overture n'a pas été contrôlée depuis
`CASAGUIDE_REFRESH_MAX_AGE_DAYS` (7 j par défaut) — la charge s'étale d'elle-même.

Par logement : un job `enrichment_jobs` (`trigger='refresh'`, hors quota), un lot de
journal (auteur `system`) ; interrogation des sources PAR IDENTIFIANT (Overpass ;
Overture dans le cache de zone local seulement), puis report de `phone` / `website` /
`opening_hours` selon le verrou par champ (`enrich.locks.plan_refresh`). Un lieu
fermé, disparu ou requalifié à la source est constaté (`pois.source_state`) ; V2-94 :
un remplaçant est cherché (rattachement journalisé et annulable), puis, si le constat
dure, une demande de retrait entre dans la file de validation (`poi_reviews`) et le
juge IA donne son avis (coût dans `api_costs`, `operation='review'`). Rien n'est retiré
tant que `CASAGUIDE_REVIEW_AUTO_APPLY=0` (défaut). V2-94b : « requalifié » = OSM a
CHANGÉ (deux relevés comparés, `pois.source_tags`) ; une fiche que seules nos règles du
jour écartent est « hors critères » : une question au propriétaire, une fois, sans juge.
Détail : `docs/ops.md` § 5 et § 6.

    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/refresh_pois.py [--dry-run]
        [--with-judge] [--property <uuid>] [--max-properties N]

`--dry-run` : mêmes lectures (Overpass, remplaçants compris) et même plan, AUCUNE
écriture (ni job, ni fiche, ni demande) ; le juge n'est PAS appelé, sauf `--with-judge`
(appels réels, payants, non comptabilisés en base puisque rien n'est écrit — le coût
est affiché).
Code de sortie : 0 si tout s'est bien passé, 1 si au moins un logement a échoué
(il sera repris la nuit suivante) ou si le passage a été ARRÊTÉ par un refus du compte
Overpass (quota épuisé, clé refusée — V2-93b : les logements restants ne sont pas
tentés), 2 si la base n'est pas migrée (045, 046).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))                  # opsenv
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))  # enrich.*
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.refresh_pois")


def main(argv: list[str] | None = None, *, osm_fetch=None, overture_fetch=None,
         sleep=None, rematch_fetch=None, judge_ask=None) -> int:
    parser = argparse.ArgumentParser(
        description="Revérifie les lieux des guides auprès de leur source (V2-93).")
    parser.add_argument("--dry-run", action="store_true",
                        help="plan sans aucune écriture (lectures réseau réelles).")
    parser.add_argument("--property", dest="property_id",
                        help="un seul logement (quel que soit l'âge de ses contrôles).")
    parser.add_argument("--max-properties", type=int, default=None,
                        help="nombre maximal de logements traités.")
    parser.add_argument("--with-judge", action="store_true",
                        help="avec --dry-run : appelle réellement le juge (payant).")
    parser.add_argument("--env-file", help="chemin d'un .env (défaut : backend/.env).")
    parser.add_argument("--verbose", action="store_true",
                        help="détaille chaque différence trouvée.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    loaded = opsenv.load_env(args.env_file)
    if loaded:
        log.info("· configuration chargée depuis %s", loaded)

    # Imports APRÈS chargement du .env (enrich.settings lit l'environnement).
    import psycopg
    from enrich import db, overpass, refresh

    log.info("· %s", overpass.describe_mode())   # V2-93b : mode actif, jamais la clé
    sent_before = overpass.request_count

    try:
        conn = db.connect()
    except psycopg.OperationalError as exc:
        log.error("✗ connexion à la base impossible : %s", exc)
        return 1
    with conn:
        try:
            reports = refresh.run(conn, property_id=args.property_id,
                                  max_properties=args.max_properties,
                                  dry_run=args.dry_run, osm_fetch=osm_fetch,
                                  overture_fetch=overture_fetch, sleep=sleep,
                                  rematch_fetch=rematch_fetch, judge_ask=judge_ask,
                                  with_judge=args.with_judge)
        except (psycopg.errors.UndefinedColumn, psycopg.errors.UndefinedTable):
            log.error("✗ colonnes de contrôle ou file de validation absentes : appliquer "
                      "les migrations 044, 045 et 046 (deploy.sh) avant de lancer la "
                      "revérification.")
            return 2

    tag = "[dry-run] " if args.dry_run else ""
    failed = skipped = 0
    stopped_by = None
    for r in reports:
        if r.skipped:
            skipped += 1
            log.warning("%s– %s — non tenté (passage arrêté)", tag, r.property_id)
            continue
        if not r.ok:
            failed += 1
            stopped_by = r if r.fatal else stopped_by
            log.warning("%s✗ %s — échec : %s (job %s)", tag, r.property_id,
                        overpass.scrub(r.error), r.job_id)
            continue
        log.info("%s✓ %s — %s%s", tag, r.property_id,
                 json.dumps(r.steps(), ensure_ascii=False),
                 f" (job {r.job_id}, lot {r.batch_id})" if r.job_id else "")
        if args.verbose or args.dry_run:
            for c in r.changes:
                log.info("    %s %s : %r → %r", c["source_ref"], c["field"],
                         c["old"], c["new"])
            for d in r.problems:
                log.info("    ⚠ %s", json.dumps(d, ensure_ascii=False, default=str))
        if r.review_cost_cts:
            log.info("%s    coût du juge : %.2f centimes d'euro", tag, r.review_cost_cts)
    if stopped_by is not None:
        log.error("%s✗ Passage ARRÊTÉ sur %s (refus du compte Overpass : %s) — %d "
                  "logement(s) restant(s) non tenté(s). Voir docs/deploiement.md "
                  "§ Overpass.", tag, stopped_by.property_id,
                  overpass.scrub(stopped_by.error), skipped)
    by_reason: dict[str, int] = {}
    for r in reports:
        for k, n in r.reviews_opened_by_reason.items():
            by_reason[k] = by_reason.get(k, 0) + n
    log.info("%sTerminé : %d logement(s), %d en échec, %d non tenté(s) ; %d requête(s) "
             "Overpass envoyée(s) ; juge : %.2f centimes d'euro.", tag, len(reports),
             failed, skipped, overpass.request_count - sent_before,
             sum(r.review_cost_cts for r in reports))
    # V2-94b : requalifiée (OSM a changé) ≠ hors critères (règles du jour).
    log.info("%sFiches : %d requalifiée(s) (OSM a changé), %d hors critères ; "
             "%d recherche(s) de remplaçant ; demandes ouvertes par motif : %s.", tag,
             sum(r.requalified for r in reports), sum(r.criteria for r in reports),
             sum(r.rematch_searches for r in reports),
             json.dumps(dict(sorted(by_reason.items())), ensure_ascii=False))
    # V2-99b : mémoire par lieu des lieux fermés / disparus / requalifiés.
    log.info("%sMémoire par lieu : %d ligne(s) %s.", tag,
             sum(r.place_memory_invalidated for r in reports),
             "à invalider (rien n'est écrit)" if args.dry_run else "invalidée(s)")
    if not args.dry_run:
        record_passage(len(reports), failed, skipped)
    return 1 if (failed or skipped) else 0


def state_path() -> Path:
    """Fichier du dernier PASSAGE (V2-98), lu par la recette. Surchargé par
    `CASAGUIDE_REFRESH_STATE` (tests)."""
    import os   # noqa: PLC0415
    return Path(os.environ.get("CASAGUIDE_REFRESH_STATE")
                or Path(__file__).resolve().parents[1] / "backend" / "var" / "ops"
                / "refresh.json")


def record_passage(properties: int, failed: int, skipped: int, *, now=None) -> None:
    """Note le passage — MÊME sans aucun logement à contrôler (V2-98 : la recette ne
    voyait que les jobs, donc rien un soir sans logement dû). Heure en UTC, ISO avec
    fuseau. Best-effort : un échec d'écriture ne fait jamais échouer le passage."""
    import datetime as _dt   # noqa: PLC0415
    when = (now or _dt.datetime.now(_dt.timezone.utc)).isoformat(timespec="seconds")
    path = state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": when, "properties": properties, "failed": failed,
                                   "skipped": skipped}), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        log.warning("· dernier passage non enregistré (%s)", type(exc).__name__)


if __name__ == "__main__":
    raise SystemExit(main())
