#!/usr/bin/env python3
"""Guides voyageur aux collectes web perdues : les lister, en relancer un (V2-104).

Constat du 6/12 (guide 7fc8b72b, Grangegorman, Dublin) : neuf collectes web refusées
(« Country code IE is not supported »), guide livré comme un guide normal. Ce script
ne relance RIEN tout seul.

    python ops/web_failures.py                      # liste (dernière génération de chaque guide)
    python ops/web_failures.py --days 30            # limité aux jobs des 30 derniers jours
    python ops/web_failures.py --rerun 7fc8b72b     # À BLANC : ce qui serait relancé
    python ops/web_failures.py --rerun 7fc8b72b --run   # relance la génération

V2-107 — la relance est CIBLÉE (`api.guest_hold.manual_relaunch`), SUR LA FICHE du guide
(même jeton, même lien) : le pipeline repasse, mais seules les collectes en panne sont
repayées (les autres sont en mémoire de secteur), et la complétion 4c des fiches déjà
retenues n'est JAMAIS relancée (l'ancien chemin `regenerate_guest_guide` l'était : Dublin,
6/12, 560 ct dont ~280 de complétion). Si une COMMANDE est retenue sur ce guide et que la
relance le rend complet, il est LIVRÉ : publication `complete`, commande terminée,
courriel « votre guide est prêt » au client. Sinon aucun e-mail au client. Le jeton peut
être abrégé (8 caractères au moins) s'il est unique.

La liste montre aussi les commandes RETENUES (jeton, pays, âge, essais, prochaine
relance automatique).

Charge `backend/.env` lui-même (OPS-1). À lancer avec l'utilisateur de l'application :
    sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/web_failures.py
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                     # ops/ (opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))  # backend/ (api.*, enrich.*)
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.web_failures")

MIN_TOKEN_PREFIX = 8


def list_failed(conn, days: int | None = None) -> list[dict]:
    """Guides voyageur (copies exclues : elles n'ont fait aucun appel) dont le dernier
    job de GÉNÉRATION a au moins une collecte web en échec. `[{property_id, token, city,
    country, status, started_at, failures}]`, plus récent d'abord. Lecture seule.

    V2-104b : la traduction (et la copie, la revérification, un rattrapage) crée un job
    PLUS RÉCENT sans aucune étape de collecte — le prendre rendait la liste aveugle pour
    tout guide traduit. Seuls les jobs hors `web_location.NON_GENERATION_TRIGGERS`."""
    from enrich import web_location  # noqa: PLC0415
    rows = conn.execute(
        """SELECT DISTINCT ON (j.property_id) j.property_id::text AS property_id,
                  j.status, j.steps, j.started_at, p.guide_token, p.city,
                  p.country_code
             FROM enrichment_jobs j JOIN properties p ON p.id = j.property_id
            WHERE p.guest_guide AND NOT p.demo AND p.cloned_from IS NULL
              AND j.trigger <> ALL(%s)
              AND (%s::int IS NULL OR j.started_at > now() - make_interval(days => %s))
            ORDER BY j.property_id, j.started_at DESC NULLS LAST""",
        (list(web_location.NON_GENERATION_TRIGGERS), days, days)).fetchall()
    out = []
    for r in rows:
        fails = web_location.job_failures(r["steps"])
        if fails:
            out.append({"property_id": r["property_id"], "token": r["guide_token"],
                        "city": r["city"], "country": r["country_code"],
                        "status": r["status"], "started_at": r["started_at"],
                        "failures": fails})
    out.sort(key=lambda g: g["started_at"] or 0, reverse=True)
    return out


def find_guide(conn, token: str) -> dict:
    """Le guide voyageur dont le jeton commence par `token` (unique). ValueError sinon."""
    token = (token or "").strip().lower()
    if len(token) < MIN_TOKEN_PREFIX:
        raise ValueError(f"jeton trop court (au moins {MIN_TOKEN_PREFIX} caractères)")
    rows = conn.execute(
        """SELECT id::text AS id, guide_token, city, country_code, status, guest_stage
             FROM properties
            WHERE guest_guide AND lower(guide_token) LIKE %s""",
        (token.replace("%", "").replace("_", r"\_") + "%",)).fetchall()
    if not rows:
        raise ValueError(f"aucun guide voyageur pour le jeton {token}")
    if len(rows) > 1:
        raise ValueError(f"jeton {token} ambigu ({len(rows)} guides) : allongez-le")
    return rows[0]


def list_held(conn) -> list[dict]:
    """Commandes retenues (V2-107), plus anciennes d'abord. Lecture seule."""
    from api import repo  # noqa: PLC0415
    return [dict(r) for r in repo.held_guest_orders(conn)]


def _print_held(orders: list[dict]) -> None:
    import datetime as dt  # noqa: PLC0415
    if not orders:
        print("Aucune commande retenue.")
        return
    now = dt.datetime.now(dt.timezone.utc)
    print(f"{len(orders)} commande(s) RETENUE(S) (guide incomplet, non livré) :")
    for o in orders:
        age = (now - o["held_at"]) if o.get("held_at") else None
        nxt = (o["hold_next_at"].strftime("%d/%m %H:%M") if o.get("hold_next_at")
               else "aucune (main à l'exploitant)")
        print(f"  {(o.get('property_guide_token') or '?')[:8]}  {o.get('city') or '?'} "
              f"({o.get('country_code') or '?'})  retenue depuis "
              f"{(str(age).split('.')[0]) if age else '?'}  — {o.get('hold_attempts', 0)} "
              f"relance(s), prochaine : {nxt}")
        if o.get("hold_reason"):
            print(f"      · {o['hold_reason']}")
    print()


def _print_list(guides: list[dict]) -> None:
    if not guides:
        print("Aucun guide voyageur dont la dernière génération a perdu une collecte "
              "web.")
        return
    print(f"{len(guides)} guide(s) voyageur dont la dernière génération a perdu une "
          "collecte web :")
    for g in guides:
        when = g["started_at"].strftime("%d/%m/%Y %H:%M") if g["started_at"] else "?"
        print(f"  {(g['token'] or '?')[:8]}  {g['city'] or '?'} ({g['country'] or '?'})  "
              f"{when}  job {g['status']}  — {len(g['failures'])} collecte(s) perdue(s)")
        for f in g["failures"]:
            print(f"      · {f.get('step')} : {f.get('reason')}")
    print("\nRelance : ops/web_failures.py --rerun <jeton>   (à blanc ; --run pour relancer)")


def main(argv: list[str] | None = None, *, regenerate=None) -> int:
    ap = argparse.ArgumentParser(
        description="Guides voyageur aux collectes web perdues : liste / relance (V2-104).")
    ap.add_argument("--days", type=int, default=None,
                    help="ne regarder que les jobs des N derniers jours (défaut : tous)")
    ap.add_argument("--rerun", metavar="JETON", default=None,
                    help="guide à relancer (jeton, éventuellement abrégé)")
    ap.add_argument("--run", action="store_true",
                    help="avec --rerun : relancer VRAIMENT (sinon à blanc)")
    ap.add_argument("--refresh-sector", action="store_true",
                    help="avec --rerun : ignorer aussi la mémoire de secteur valable")
    ap.add_argument("--dsn", default=None)
    ap.add_argument("--env-file", default=None)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    opsenv.load_env(args.env_file)
    if args.dsn:
        os.environ["CASAGUIDE_DB"] = args.dsn
    if args.run and not args.rerun:
        ap.error("--run demande --rerun <jeton>")

    from enrich import db  # noqa: PLC0415 — après le .env

    with db.connect() as conn:
        if not args.rerun:
            _print_held(list_held(conn))
            _print_list(list_failed(conn, args.days))
            return 0
        try:
            guide = find_guide(conn, args.rerun)
        except ValueError as exc:
            print(f"✖ {exc}", file=sys.stderr)
            return 2
        failed = {g["property_id"]: g for g in list_failed(conn)}
    g = failed.get(guide["id"])
    print(f"Guide {guide['guide_token'][:8]} — {guide['city']} ({guide['country_code']}), "
          f"fiche {guide['id']}, {guide['status']}/{guide['guest_stage'] or '-'}")
    if g:
        print("Collectes perdues à la dernière génération : "
              + ", ".join(f["step"] for f in g["failures"]))
    else:
        print("La dernière génération de ce guide n'a perdu aucune collecte web "
              "(jobs de traduction, copie et revérification ignorés).")
    if not args.run:
        print("À BLANC : rien n'est relancé. Ajouter --run pour relancer ce guide sur sa "
              "fiche (même lien ; relance ciblée ; commande retenue livrée s'il devient "
              "complet).")
        return 0
    if regenerate is None:
        from api import guest_hold  # noqa: PLC0415
        regenerate = guest_hold.manual_relaunch
    summary = regenerate(guide["id"], refresh_sector=args.refresh_sector)
    fails = summary.get("web_failures") or []
    if summary.get("delivered"):
        print("✔ guide complet : commande livrée (publication, courriel au client).")
    print(f"✔ relance terminée — job {summary.get('job_id')}, "
          f"coût IA {float(summary.get('cost_cts') or 0):.2f} ct, "
          f"{len(fails)} collecte(s) web encore en échec"
          + (" : " + ", ".join(f["step"] for f in fails) if fails else ""))
    if summary.get("missing_langs"):
        print("  traductions manquantes : " + ", ".join(summary["missing_langs"]))
    return 1 if (fails or summary.get("missing_langs")) else 0


if __name__ == "__main__":
    raise SystemExit(main())
