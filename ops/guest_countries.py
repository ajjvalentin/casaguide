#!/usr/bin/env python3
"""Registre des pays du guide voyageur (V2-106) — on ne vend que là où l'on sait livrer.

Sans argument : liste les pays par état (ouverts, en validation, fermés inscrits), avec
date et note, puis les demandes « Mon pays n'est pas dans la liste » reçues par pays.

Changer l'état d'un pays (À BLANC par défaut — rien n'est écrit sans `--run`) :

    python ops/guest_countries.py --open FR --note "Banc passé le 12/12"
    python ops/guest_countries.py --validating IE --note "Recherche web refusée, en test"
    python ops/guest_countries.py --close GR --note "Aéroport en grec seul" --run

Chaque changement est JOURNALISÉ (`guest_country_events`, origine `ops`) avec la note
comme motif. Un pays fermé n'est plus PROPOSÉ ni VENDU ; ses commandes déjà payées sont
toujours générées, reprises et renvoyées, et ses guides restent consultables.
`ops/make_guest_guide.py` génère dans n'importe quel pays (essais, qualification).

Connexion : DSN dans `CASAGUIDE_DB` (ou --dsn) ; `backend/.env` chargé (OPS-1).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                     # ops/ (opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))  # backend/ (api.*, enrich.*)
import opsenv  # noqa: E402

_LABELS = {"open": "OUVERTS (vendus)", "validating": "EN VALIDATION (non vendus)",
           "closed": "FERMÉS inscrits (non vendus ; tout pays absent est fermé)"}


def _fmt(d) -> str:
    return d.strftime("%d/%m/%Y %H:%M") if d is not None else "—"


def _listing(conn, gc, out) -> None:
    rows = gc.registry(conn)
    for status in gc.STATUSES:
        mine = [r for r in rows if r["status"] == status]
        print(f"{_LABELS[status]} : {len(mine)}", file=out)
        for r in mine:
            note = f" — {r['note']}" if r.get("note") else ""
            print(f"  {r['country_code']}  depuis {_fmt(r['updated_at'])}{note}", file=out)
    reqs = gc.requests_by_country(conn)
    total = sum(int(r["n"]) for r in reqs)
    print(f"DEMANDES reçues : {total}", file=out)
    for r in reqs:
        print(f"  {r['country_code']}  {r['n']}  (dernière {_fmt(r['last_at'])})", file=out)


def main(argv: list[str] | None = None, out=None) -> int:
    out = out or sys.stdout
    p = argparse.ArgumentParser(description="Registre des pays du guide voyageur (V2-106).")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--open", metavar="CC", help="ouvrir un pays à la vente")
    g.add_argument("--validating", metavar="CC", help="mettre un pays en validation")
    g.add_argument("--close", metavar="CC", help="fermer un pays à la vente")
    p.add_argument("--note", default=None, help="note (aussi motif du journal)")
    p.add_argument("--run", action="store_true", help="écrire (sinon : à blanc)")
    p.add_argument("--dsn", default=None)
    p.add_argument("--env-file", default=None)
    args = p.parse_args(argv)

    opsenv.load_env(args.env_file)
    if args.dsn:
        os.environ["CASAGUIDE_DB"] = args.dsn
    from api import guest_countries as gc  # noqa: PLC0415 — après le .env
    from enrich import db  # noqa: PLC0415

    target = None
    for status, code in (("open", args.open), ("validating", args.validating),
                         ("closed", args.close)):
        if code:
            target = (status, code)
    with db.connect() as conn:
        if target is None:
            _listing(conn, gc, out)
            return 0
        status, code = target
        if not gc.valid_code(code):
            print(f"✖ code pays invalide : {code!r} (deux lettres ISO, ex. FR)", file=out)
            return 2
        cc = gc.normalize(code)
        before = gc.status_of(conn, cc)
        res = gc.set_status(conn, cc, status, origin="ops", note=args.note)
        if not res["changed"]:
            conn.rollback()
            print(f"= {cc} est déjà « {status} » (note identique) : rien à faire.", file=out)
            return 0
        if not args.run:
            conn.rollback()
            print(f"À BLANC : {cc} passerait de « {before} » à « {status} »"
                  + (f" — note : {args.note}" if args.note else "")
                  + ". Relancer avec --run pour écrire.", file=out)
            return 0
        conn.commit()
        print(f"✔ {cc} : « {before} » → « {status} » (journalisé, origine ops)"
              + (f" — note : {args.note}" if args.note else ""), file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
