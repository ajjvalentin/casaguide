#!/usr/bin/env python3
"""Rattrapage des fiches d'AÉROPORT existantes : gare, métro et pays (V2-96e).

Les fiches d'aéroport moissonnées avant V2-96b (gare) et V2-96e (métro) n'ont pas ces
faits dans `completion_meta._airport` : l'encart « Venir depuis l'aéroport » n'y montre
que le lien d'itinéraire. Ce script les complète SANS IA et sans regénérer le guide.

Par guide : relit les codes IATA de ses fiches d'aéroport (`_airport.iata`, à défaut
l'étiquette OSM `iata` relevée), lance UNE requête Overpass (`airports.build_osm_query`,
celle de la moisson), rattache les objets (`airports.match_osm`) et FUSIONNE dans
`completion_meta._airport` les seules clés `country`, `rail_station` et `metro_station`.
Aucun autre champ n'est touché (ni nom, ni position, ni statut, ni temps de trajet ;
`completion_meta` n'est pas un champ saisi par un humain). Une fiche dont l'aérodrome
n'est pas retrouvé dans OSM n'est PAS modifiée (on ne sait pas ⇒ on n'écrit rien).

Journalisé : écritures déclarées `system` (lot unique), et un job `enrichment_jobs`
(`trigger='backfill'`, hors quota) par guide modifié, dont `steps.airport_backfill`
porte l'avant/après de chaque fiche. NB : le déclencheur `trg_pois_journal` ne suit pas
`completion_meta` — la trace est dans le job, pas dans `content_changes`.

Rejouable sans effet : une fiche qui porte déjà les trois clés (même à null = cherché,
absent) est sautée, et un guide dont toutes les fiches sont à jour n'envoie AUCUNE
requête. Un même jeu de codes IATA déjà résolu dans le passage (guide et ses copies
V2-96e) n'est pas redemandé.

Instance Overpass À CLÉ seulement (`CASAGUIDE_OVERPASS_API_KEY`) : sans clé, le script
refuse de partir (les serveurs publics excluent l'usage commercial, V2-93b).

    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/backfill_airport_stations.py \
        --dry-run [--property <uuid>] [--max-properties N]

`--dry-run` (à lancer d'abord) : mêmes lectures Overpass, même plan affiché, AUCUNE
écriture. Le nombre de requêtes Overpass envoyées est affiché en fin de passage.
Code de sortie : 0 succès, 1 échec d'au moins un guide ou refus du compte Overpass,
2 configuration (pas de clé, base injoignable).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))                  # opsenv
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))  # enrich.*
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.backfill_airport_stations")

KEYS = ("country", "rail_station", "metro_station")


def _iata_of(poi: dict) -> str | None:
    meta = (poi.get("completion_meta") or {}).get("_airport") or {}
    code = meta.get("iata") or (poi.get("source_tags") or {}).get("iata") or ""
    code = str(code).split(";")[0].strip().upper()
    return code or None


def _is_done(poi: dict) -> bool:
    meta = (poi.get("completion_meta") or {}).get("_airport") or {}
    return all(k in meta for k in KEYS)


def plan_property(pois: list[dict], fetch, known: dict, airports_by_iata: dict,
                  timeout_s: int) -> tuple[list[dict], dict]:
    """Plan PUR d'un guide (hors lecture réseau injectée `fetch(query) -> elements`) :
    renvoie (changements [{poi_id, iata, old, new}], trace). `known` mémorise les codes
    déjà résolus dans le passage (aucune seconde requête pour eux)."""
    from enrich import airports  # noqa: PLC0415
    trace = {"queried": False, "skipped_done": 0, "unknown_iata": [], "not_in_osm": []}
    todo = []
    for p in pois:
        if _is_done(p):
            trace["skipped_done"] += 1
            continue
        code = _iata_of(p)
        if not code or code not in airports_by_iata:
            trace["unknown_iata"].append(code or f"(sans code) {p['name']}")
            continue
        todo.append((p, code))
    missing = sorted({c for _, c in todo if c not in known})
    if missing:
        cands = [airports_by_iata[c] for c in missing]
        elements = fetch(airports.build_osm_query(cands, timeout_s))
        trace["queried"] = True
        for a in airports.match_osm(cands, elements):
            known[a.iata] = a if a.osm is not None else None
    changes = []
    for p, code in todo:
        a = known.get(code)
        if a is None:
            trace["not_in_osm"].append(code)
            continue
        old = (p.get("completion_meta") or {}).get("_airport") or {}
        new = {**old, "country": (a.country or "").upper() or None,
               "rail_station": a.rail, "metro_station": a.metro}
        if new != old:
            changes.append({"poi_id": str(p["id"]), "iata": code, "old": old, "new": new})
    return changes, trace


def _guides(conn, property_id: str | None, max_properties: int | None) -> list[str]:
    rows = conn.execute(
        """SELECT DISTINCT p.property_id, pr.created_at
             FROM pois p JOIN properties pr ON pr.id = p.property_id
            WHERE p.category_code = 'airport' AND p.status <> 'rejected'
              AND (%s::uuid IS NULL OR p.property_id = %s::uuid)
            ORDER BY pr.created_at, p.property_id""",
        (property_id, property_id)).fetchall()
    ids = [str(r["property_id"]) for r in rows]
    return ids[:max_properties] if max_properties else ids


def run(conn, *, fetch, dry_run: bool, property_id: str | None = None,
        max_properties: int | None = None, airports_list=None,
        timeout_s: int = 60) -> list[dict]:
    """Un passage. Renvoie un rapport par guide (`property_id`, `changes`, `trace`,
    `job_id`). Lève `OverpassAccountError` (refus du compte) : le passage s'arrête."""
    from enrich import airports, journal  # noqa: PLC0415
    by_iata = {a.iata: a for a in (airports_list if airports_list is not None
                                   else airports.load_airports())}
    known: dict = {}
    batch_id = str(uuid.uuid4())
    reports = []
    for pid in _guides(conn, property_id, max_properties):
        pois = conn.execute(
            """SELECT id, name, completion_meta, source_tags FROM pois
                WHERE property_id = %s AND category_code = 'airport'
                  AND status <> 'rejected' ORDER BY id""", (pid,)).fetchall()
        changes, trace = plan_property(pois, fetch, known, by_iata, timeout_s)
        rep = {"property_id": pid, "changes": changes, "trace": trace, "job_id": None}
        if changes and not dry_run:
            with conn.transaction():
                job = conn.execute(
                    """INSERT INTO enrichment_jobs (property_id, trigger, status,
                                                   started_at, finished_at, steps)
                       VALUES (%s, 'backfill', 'done', now(), now(),
                               jsonb_build_object('airport_backfill', %s::jsonb))
                       RETURNING id""",
                    (pid, json.dumps({"batch_id": batch_id, "changes": changes,
                                      **trace}, default=str))).fetchone()
                journal.declare(conn, "system", batch_id=batch_id, job_id=str(job["id"]))
                for c in changes:
                    # Fusion des SEULES clés du rattrapage, côté SQL : une écriture
                    # concurrente sur une autre clé de `_airport` n'est pas perdue.
                    conn.execute(
                        """UPDATE pois SET completion_meta =
                               jsonb_set(COALESCE(completion_meta, '{}'::jsonb), '{_airport}',
                                         COALESCE(completion_meta->'_airport', '{}'::jsonb)
                                         || %s::jsonb)
                            WHERE id = %s""",
                        (json.dumps({k: c["new"][k] for k in KEYS}), c["poi_id"]))
                rep["job_id"] = str(job["id"])
            conn.commit()
        reports.append(rep)
    return reports


def main(argv: list[str] | None = None, *, fetch=None) -> int:
    parser = argparse.ArgumentParser(
        description="Complète gare, métro et pays des fiches d'aéroport (V2-96e).")
    parser.add_argument("--dry-run", action="store_true",
                        help="lectures Overpass réelles, plan affiché, AUCUNE écriture.")
    parser.add_argument("--property", dest="property_id", help="un seul guide (uuid).")
    parser.add_argument("--max-properties", type=int, default=None,
                        help="nombre maximal de guides traités.")
    parser.add_argument("--env-file", help="chemin d'un .env (défaut : backend/.env).")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    loaded = opsenv.load_env(args.env_file)
    if loaded:
        log.info("· configuration chargée depuis %s", loaded)

    import httpx
    import psycopg
    from enrich import db, overpass
    from enrich.settings import settings

    if fetch is None:
        if not settings.overpass_api_key:
            log.error("✗ instance Overpass À CLÉ requise (CASAGUIDE_OVERPASS_API_KEY) : "
                      "les serveurs publics ne sont pas utilisés pour ce rattrapage.")
            return 2
        log.info("· %s", overpass.describe_mode())
    sent_before = overpass.request_count
    tag = "[dry-run] " if args.dry_run else ""

    try:
        conn = db.connect()
    except psycopg.OperationalError as exc:
        log.error("✗ connexion à la base impossible : %s", exc)
        return 2
    client = None
    if fetch is None:
        timeout_s = settings.overpass_timeout_s
        client = httpx.Client(timeout=timeout_s + 10)

        def fetch(query: str) -> list[dict]:  # noqa: F811 — lecture réelle
            return overpass._post_overpass(client, query, timeout_s=timeout_s)
    queries = 0

    def counted(query: str) -> list[dict]:
        nonlocal queries
        queries += 1
        return fetch(query)

    code = 0
    try:
        with conn:
            reports = run(conn, fetch=counted, dry_run=args.dry_run,
                          property_id=args.property_id,
                          max_properties=args.max_properties)
    except overpass.OverpassAccountError as exc:
        log.error("%s✗ passage ARRÊTÉ — refus du compte Overpass : %s", tag,
                  overpass.scrub(str(exc)))
        reports, code = [], 1
    except Exception as exc:  # noqa: BLE001
        log.error("%s✗ passage interrompu : %s", tag,
                  overpass.scrub(f"{type(exc).__name__}: {exc}"))
        reports, code = [], 1
    finally:
        if client is not None:
            client.close()

    changed = 0
    for r in reports:
        t = r["trace"]
        if not r["changes"]:
            log.info("%s= %s — rien à compléter (%d déjà à jour%s%s)", tag,
                     r["property_id"], t["skipped_done"],
                     f", absents d'OSM : {', '.join(t['not_in_osm'])}" if t["not_in_osm"] else "",
                     f", code inconnu : {', '.join(map(str, t['unknown_iata']))}"
                     if t["unknown_iata"] else "")
            continue
        changed += 1
        for c in r["changes"]:
            st = (c["new"].get("rail_station") or {}).get("name")
            mt = (c["new"].get("metro_station") or {}).get("name")
            log.info("%s✓ %s — %s : pays %s · gare %s · métro %s", tag, r["property_id"],
                     c["iata"], c["new"].get("country"), st or "—", mt or "—")
        if r["job_id"]:
            log.info("    (job %s)", r["job_id"])
    sent = overpass.request_count - sent_before
    log.info("%s%d guide(s) examiné(s), %d à compléter%s. Requêtes Overpass : %d "
             "(dont %d envoyée(s) par le client HTTP).", tag, len(reports), changed,
             " (rien n'est écrit en dry-run)" if args.dry_run else "", queries, sent)
    return code


if __name__ == "__main__":
    sys.exit(main())
