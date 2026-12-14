#!/usr/bin/env python3
"""Banc de qualification d'un pays, partie A (V2-111) — trois lieux, trois guides hors
vente, contrôles automatiques, rapport d'une page.

À BLANC par défaut : affiche les trois lieux retenus et pourquoi, le coût maximal et la
durée estimés. N'appelle aucune IA, ne crée aucune fiche, aucune ligne de passage (le
repérage Overture écrit seulement sa grille en cache, `backend/var/qualification/`).

    …/python ops/qualify_country.py ES                       # à blanc
    …/python ops/qualify_country.py ES --run                 # déroule et rend le rapport
    …/python ops/qualify_country.py ES --run --max-cost-cts 2000
    …/python ops/qualify_country.py CH --sites "46.2,7.3,Sion;46.0,7.7,Zermatt;46.3,7.1,Ovronnaz"
    …/python ops/qualify_country.py ES --run --restart       # abandonne le passage inachevé
    …/python ops/qualify_country.py ES --recheck ae0e522f    # rejoue les contrôles (V2-117)

Rejeu (V2-117) : `--recheck <passage>` rejoue les contrôles d'aujourd'hui sur les guides
d'un passage existant — rien n'est régénéré ni payé (aucun appel IA, aucun pipeline), seuls
les sites web sont relevés de nouveau. Rapport dans un NOUVEAU fichier
(`CC-AAAA-MM-JJ-reverif-<passage>-HHMMSS.md`, l'ancien est conservé) ; en base, seuls le
rapport et le verdict du passage rejoué changent.

Reprise : un passage inachevé (interrompu, ou arrêté par le plafond) reprend au guide
suivant avec ses lieux ; un guide terminé n'est ni refait ni repayé.

N'écrit RIEN dans le registre des pays : c'est André qui ouvre un pays, en lisant le
rapport (`ops/guest_countries.py`). Aucune commande, aucun paiement, aucun e-mail client.
Exige la retenue V2-107 active (`CASAGUIDE_GUEST_HOLD_ON`).

Rapport : terminal, JSON du passage (`guest_qualifications.report`), et
`backend/var/qualification/CC-AAAA-MM-JJ.md` (hors dépôt).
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

log = logging.getLogger("casaguide.qualify_country")


class ProgressEchoFilter(logging.Filter):
    """V2-117 — chaque ligne de progression du pipeline s'affichait DEUX fois : sa
    fonction `pipeline._progress` l'IMPRIME (stdout, OPS-4 pièce 3) ET la journalise
    (`log.info`) ; or ce script installe un gestionnaire INFO sur la racine
    (`basicConfig`), qui la réécrit sur stderr. Dans un terminal (ou un journal qui reçoit
    les deux flux), chaque ligne paraît deux fois. Le filtre, posé sur le SEUL logger du
    pipeline et pour CE processus, retire l'écho journalisé de `_progress` : la ligne
    imprimée reste, une fois. Le pipeline n'est pas modifié ; ses avertissements
    (`log.warning`, autres fonctions) passent."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.name == "casaguide.pipeline" and record.funcName == "_progress")


def install_log_dedup() -> ProgressEchoFilter:
    lg = logging.getLogger("casaguide.pipeline")
    for f in lg.filters:
        if isinstance(f, ProgressEchoFilter):
            return f
    f = ProgressEchoFilter()
    lg.addFilter(f)
    return f


def format_plan(p: dict) -> str:
    from api import qualify_sites as QS  # noqa: PLC0415
    L = [f"=== Qualification {p['country']} — À BLANC (aucun appel IA, aucune fiche) ==="]
    if p.get("resume"):
        L.append(f"Passage inachevé {p['resume']} : reprise au guide suivant "
                 f"({p['todo']} restant(s), {p['spent_cts']:.2f} ct déjà dépensés).")
    dv = p.get("data_versions") or {}
    if dv.get("overture_release"):
        scan = (p.get("selection") or {}).get("scan") or {}
        L.append(f"Overture {dv['overture_release']} — maille {dv.get('cell_deg')}° — "
                 + ("grille en cache" if dv.get("grid_from_cache") else
                    f"repérage {scan.get('seconds')} s, pic {scan.get('peak_rss_mb')} Mo"))
        sel = p.get("selection") or {}
        if sel:
            L.append(f"  {sel.get('places')} lieux, {sel.get('lodging')} hébergements, "
                     f"{sel.get('cells')} mailles")
    L.append("")
    if not p["sites"]:
        L.append("Aucun lieu retenu.")
    for i, s in enumerate(p["sites"], 1):
        why = s.get("why") or {}
        state = f" [{s['state']}]" if s.get("state") else ""
        L.append(f"{i}. {QS.PROFILE_FR.get(s['profile'], s['profile'])} — {s['label']} "
                 f"({s['lat']:.4f}, {s['lon']:.4f}){state}")
        L.append(f"   pourquoi : {why.get('text', '—')}")
        if why.get("figures"):
            L.append("   chiffres : " + ", ".join(f"{k} {v}" for k, v in
                                                 why["figures"].items()))
        if why.get("localities"):
            L.append("   communes : " + ", ".join(f"{n} ({k})" for n, k in
                                                 why["localities"]))
        if s.get("nearest_other_km") is not None:
            L.append(f"   lieu retenu le plus proche : {s['nearest_other_km']} km")
    est = p["estimate"]
    L += ["",
          f"Coût estimé : {p['cost_max_cts']:.0f} ct (par guide {est['cost_cts']:.0f} ct — "
          f"{est['basis']} ; plafond {p['max_cost_cts']:.0f} ct)",
          f"  {est.get('memory_note') or ''}".rstrip(),
          f"Durée estimée : {p['duration_s'] / 60:.0f} min au plus "
          f"({est['duration_s'] / 60:.0f} min par guide)"]
    for n in p.get("notes") or []:
        L.append(f"⚠ {n}")
    if p.get("conclusive") is False:
        L.append("⚠ moins de trois lieux : le verdict sera « non concluant ».")
    L.append("\nPour lancer : ajouter --run.")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("country", help="code ISO 3166-1 alpha-2 (ES, CH…)")
    ap.add_argument("--run", action="store_true", help="déroule (sinon à blanc)")
    ap.add_argument("--sites", default=None,
                    help="« lat,lon,libellé;… » : impose les lieux (ville, station, village)")
    ap.add_argument("--max-cost-cts", type=float, default=None,
                    help="plafond du coût cumulé (défaut CASAGUIDE_QUALIFY_MAX_COST_CTS "
                         "ou 1500)")
    ap.add_argument("--release", default=None, help="release Overture (défaut : dernière)")
    ap.add_argument("--rescan", action="store_true",
                    help="ignorer la grille en cache et relire Overture")
    ap.add_argument("--restart", action="store_true",
                    help="abandonner le passage inachevé et en commencer un nouveau")
    ap.add_argument("--recheck", metavar="PASSAGE", default=None,
                    help="rejouer les contrôles sur les guides d'un passage existant "
                         "(identifiant ou ses 8 premiers caractères) — rien n'est "
                         "régénéré ni payé")
    ap.add_argument("--dsn", default=None)
    ap.add_argument("--env-file", default=None)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    install_log_dedup()
    opsenv.load_env(args.env_file)
    if args.dsn:
        os.environ["CASAGUIDE_DB"] = args.dsn
    from api import qualify, qualify_rules  # noqa: PLC0415 — après le .env

    cap = args.max_cost_cts
    if cap is None:
        cap = float(os.getenv("CASAGUIDE_QUALIFY_MAX_COST_CTS")
                    or qualify_rules.DEFAULT_MAX_COST_CTS)
    if args.recheck and (args.run or args.sites or args.restart):
        log.error("✖ --recheck ne se combine ni avec --run, ni --sites, ni --restart")
        return 2
    try:
        if args.recheck:
            rep = qualify.recheck(args.country, args.recheck)
            print(rep["markdown"])
            print(f"\nRapport du rejeu écrit : {rep['report_path']} (passage "
                  f"{rep['qualification_id']} ; rapport d'origine conservé)")
            return 0
        if not args.run:
            print(format_plan(qualify.plan(args.country, sites_arg=args.sites,
                                           release=args.release, rescan=args.rescan,
                                           max_cost_cts=cap)))
            return 0
        opsenv.log_overpass_mode(log)
        rep = qualify.run(args.country, max_cost_cts=cap, sites_arg=args.sites,
                          release=args.release, rescan=args.rescan, restart=args.restart)
    except (qualify.QualifyError, ValueError) as exc:
        log.error("✖ %s", exc)
        return 2
    print(rep["markdown"])
    print(f"\nRapport écrit : {rep['report_path']} (passage {rep['qualification_id']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
