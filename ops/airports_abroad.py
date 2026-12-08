#!/usr/bin/env python3
"""Aéroports retenus dans un AUTRE PAYS que le guide — LECTURE SEULE (V2-112).

Constat (8/12, qualification de l'Espagne) : près de Barbate, la règle proposait Tanger et
Tétouan — la table OSRM emprunte les ferries comme des routes. V2-112 corrige la règle
pour les guides À VENIR ; ce script dit quels guides DÉJÀ PUBLIÉS méritent un regard.

Un aéroport étranger n'est PAS la preuve d'un ferry (Genève pour la Haute-Savoie,
Bâle-Mulhouse pour l'Alsace sont légitimes) : c'est seulement la liste à regarder. Le pays
de l'aéroport est celui que la fiche garde (`completion_meta._airport.country`, V2-96b) ;
à défaut, celui du fichier versionné OurAirports par code IATA ; sinon « ? ».

Sortie : guides voyageur et guides de logement SÉPARÉMENT — jeton court, lieu, aéroport
(IATA, nom), pays, temps affiché (et la marque ferry si V2-112 l'a posée).

**Aucune écriture** (transaction en lecture seule). **Aucun réseau.** Aucun rattrapage :
le proposer est une autre décision.

Usage (sur le serveur) :
    sudo -u casaguide /opt/casaguide/venv/bin/python /opt/casaguide/ops/airports_abroad.py
    … --dsn postgresql:///casaguide --env-file /opt/casaguide/backend/.env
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

SQL = """
SELECT p.id, p.guide_token, p.guest_guide, p.country_code, p.city, p.place_label,
       o.name AS airport_name, o.drive_min, o.completion_meta->'_airport' AS meta
  FROM properties p
  JOIN pois o ON o.property_id = p.id
 WHERE p.status = 'published'
   AND o.category_code = 'airport'
   AND o.status IN ('approved', 'edited')
 ORDER BY p.created_at, o.drive_min NULLS LAST
"""


def _ourairports_country() -> dict[str, str]:
    from enrich import airports   # noqa: PLC0415 — fichier versionné, aucun réseau
    try:
        return {a.iata: (a.country or "").upper() for a in airports.load_airports()}
    except OSError:
        return {}


def airport_country(meta: dict | None, oa: dict[str, str]) -> tuple[str | None, str]:
    """(code IATA, pays) d'une fiche d'aéroport (PURE hors `oa`) : le pays gardé par la
    fiche, sinon celui d'OurAirports, sinon « ? »."""
    meta = meta if isinstance(meta, dict) else {}
    iata = (meta.get("iata") or "").strip().upper() or None
    cc = (meta.get("country") or "").strip().upper()
    if not cc and iata:
        cc = oa.get(iata, "")
    return iata, cc or "?"


def abroad(rows: list[dict], oa: dict[str, str]) -> list[dict]:
    """Lignes des aéroports dont le pays diffère de celui du guide (PURE hors `oa`). Un
    pays inconnu (« ? ») est listé aussi : on ne sait pas, donc on regarde."""
    out = []
    for r in rows:
        iata, cc = airport_country(r.get("meta"), oa)
        home = (r.get("country_code") or "").upper()
        if cc == home:
            continue
        meta = r.get("meta") if isinstance(r.get("meta"), dict) else {}
        out.append({"kind": "voyageur" if r.get("guest_guide") else "logement",
                    "token": (r.get("guide_token") or "")[:8],
                    "place": r.get("place_label") or r.get("city") or "?",
                    "home": home or "?", "iata": iata or "—",
                    "airport": r.get("airport_name") or "?", "country": cc,
                    "drive_min": r.get("drive_min"), "reason": meta.get("reason"),
                    "ferry": meta.get("ferry") is True})
    return out


def report(lines: list[dict]) -> str:
    out: list[str] = []
    for kind in ("voyageur", "logement"):
        mine = [x for x in lines if x["kind"] == kind]
        out.append(f"Guides {kind} publiés : {len(mine)} aéroport(s) retenu(s) dans un "
                   f"autre pays que le guide"
                   f" ({len({x['token'] for x in mine})} guide(s))")
        for x in mine:
            t = f"{x['drive_min']} min" if x["drive_min"] is not None else "—"
            out.append(f"  {x['token']} · {x['place']} ({x['home']}) · {x['iata']} "
                       f"{x['airport']} · {x['country']} · {t}"
                       f"{' · ' + x['reason'] if x['reason'] else ''}"
                       f"{' · ferry (marqué)' if x['ferry'] else ''}")
        out.append("")
    out.append("Rappel : un aéroport étranger n'est pas la preuve d'un ferry (Genève, "
               "Bâle-Mulhouse sont légitimes). Aucun rattrapage n'est fait ici.")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--env-file", default=None, help="backend/.env à charger")
    ap.add_argument("--dsn", default=None, help="DSN PostgreSQL (défaut : CASAGUIDE_DB)")
    args = ap.parse_args()
    opsenv.load_env(args.env_file)
    dsn = args.dsn or os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rows = [dict(r) for r in conn.execute(SQL).fetchall()]
        conn.rollback()
    print(report(abroad(rows, _ourairports_country())))


if __name__ == "__main__":
    main()
