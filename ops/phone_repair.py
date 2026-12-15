#!/usr/bin/env python3
"""Téléphones privés de leur indicatif — DÉCOMPTE À BLANC (V2-118b). LECTURE SEULE, SANS RÉSEAU.

Rejoue sur les guides en base EXACTEMENT la règle de la fabrication (`enrich.phone_repair` :
bibliothèque `phonenumbers`, pays de la fiche lu dans la base, saisies humaines et fiches
d'urgence/santé épargnées) et dit, PAR PAYS :

  · réécrits sans ambiguïté (ancienne → nouvelle valeur) ;
  · réécrits par la piste A (valables des deux façons, fiche du pays du guide) ;
  · ambigus laissés intacts (valables des deux façons, pays de la fiche inconnu/autre) ;
  · étrangers (valables en international seulement) ;
  · non valables (d'aucune façon) ;
  · et à part : fiches situées hors du pays du guide (réparables, jamais réparées).

N'écrit RIEN (transaction en lecture seule). Par défaut : les guides des pays OUVERTS du
registre (`guest_countries`), comme la fabrication.

    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/phone_repair.py
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/phone_repair.py --country CH --list 200
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/phone_repair.py --token <guide_token>

Rétablir un numéro réparé par la fabrication : `ops/revert_changes.py --phone-repair POI_ID`.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                     # ops/ (opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))  # enrich.*
import opsenv  # noqa: E402

GUIDES_SQL = """
    SELECT id, name, city, country_code, guide_token, status
      FROM properties
     WHERE upper(country_code) = ANY(%(countries)s)
       AND (%(token)s::text IS NULL OR guide_token = %(token)s)
     ORDER BY upper(country_code), id
"""


def dry_run(conn, *, countries: list[str] | None = None, token: str | None = None) -> dict:
    """Décompte PAR PAYS (lecture seule). Rend `{cc: {"guides", "fiches", "known_country",
    "spared": {motif: n}, "counts": {classe: n}, "items": {classe: [ligne…]}}}`."""
    from enrich import phone_repair as PR  # noqa: PLC0415
    cc_list = [c.upper() for c in (countries or sorted(PR.open_countries(conn)))]
    guides = PR._rows(conn, GUIDES_SQL, {"countries": cc_list, "token": token})
    out: dict = {}
    for g in guides:
        cc = (g["country_code"] or "").upper()
        agg = out.setdefault(cc, {"guides": 0, "fiches": 0, "known_country": 0,
                                  "spared": defaultdict(int),
                                  "items": defaultdict(list)})
        agg["guides"] += 1
        p = PR.plan(PR._rows(conn, PR.CANDIDATES_SQL, (str(g["id"]),)), cc)
        agg["fiches"] += p["fiches"]
        agg["known_country"] += p["known_country"]
        for k, n in p["spared"].items():
            agg["spared"][k] += n
        for part in p["parts"]:
            agg["items"][part["class"]].append(
                {**part, "guide": g["guide_token"], "guide_name": g["name"]})
    for agg in out.values():
        agg["counts"] = {c: len(agg["items"].get(c, [])) for c in PR.LISTED}
    return out


def _say(fmt: str, *args) -> None:
    print(fmt % args if args else fmt, flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Téléphones sans indicatif : décompte à blanc.")
    ap.add_argument("--country", action="append", default=None,
                    help="pays (répétable) ; défaut : pays ouverts du registre")
    ap.add_argument("--token", default=None, help="un seul guide (guide_token)")
    ap.add_argument("--list", type=int, default=50,
                    help="numéros détaillés par classe et par pays (défaut 50)")
    ap.add_argument("--env-file", default=None)
    args = ap.parse_args(argv)
    opsenv.load_env(args.env_file)
    from enrich import db  # noqa: PLC0415 — après le .env
    from enrich import phone_repair as PR  # noqa: PLC0415

    with db.connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        res = dry_run(conn, countries=args.country, token=args.token)
        conn.rollback()
    if not res:
        _say("Aucun guide pour ces pays. Rien n'est écrit.")
        return 0
    for cc, agg in sorted(res.items()):
        c = agg["counts"]
        _say("── %s : %d guide(s), %d fiche(s) à numéro « + »/« 00 » (pays de la fiche connu : "
             "%d) ; épargnées : %s", cc, agg["guides"], agg["fiches"], agg["known_country"],
             ", ".join(f"{k} {n}" for k, n in sorted(agg["spared"].items())) or "aucune")
        _say("   %s", " · ".join(f"{PR.LABELS[k]} {c[k]}" for k in PR.LISTED))
        for cls in PR.LISTED:
            items = agg["items"].get(cls, [])
            if not items:
                continue
            _say("   %s (%d) :", PR.LABELS[cls], len(items))
            for it in items[:max(0, args.list)]:
                tail = (f" → {it['new']}" if it.get("new") and cls in PR.REWRITES else
                        f" (lu {it['intl']}, {it['intl_region']})" if it.get("intl") else "")
                extra = (f" ; national : {it['new']}" if it.get("new") and cls not in
                         PR.REWRITES else "")
                _say("     %s%s%s — « %s », pays de la fiche %s (%s), guide %s",
                     it["number"], tail, extra, it.get("name") or "?",
                     it.get("fiche_country") or "inconnu", it.get("how"),
                     (it.get("guide") or "")[:8])
            if len(items) > args.list:
                _say("     … et %d autre(s) (--list)", len(items) - args.list)
    _say("À blanc : rien n'est écrit.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
