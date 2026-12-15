#!/usr/bin/env python3
"""Liens morts — DÉCOMPTE À BLANC (V2-118). LECTURE SEULE, réseau borné.

Pour chaque guide publié (ou un seul, `--token`), essaie les sites web de ses fiches avec
EXACTEMENT la règle de la fabrication (`enrich.dead_links` : premier essai, second essai
des morts après l'écart réglé, garde « réseau en panne », saisies humaines épargnées) et
liste les liens qui SERAIENT retirés. N'écrit RIEN : transaction en lecture seule, aucune
mise à jour, rien n'est retiré des guides existants.

Réseau borné : `--limit` guides au plus (défaut 5), `CASAGUIDE_DEAD_LINKS_PARALLEL` essais
simultanés, délai `CASAGUIDE_DEAD_LINKS_TIMEOUT_S`, un seul second essai par mort.

V2-118b — BUDGET PROPRE. En fabrication, les premiers essais partent des minutes avant
`finish` (pendant les passes web et le juge) : le budget de 4 s
(`CASAGUIDE_DEAD_LINKS_MAX_WAIT_S`) n'a qu'à couvrir le second essai. Ici, tout part au
moment du décompte : avec 4 s, l'écart de 20 s n'avait jamais le temps de s'écouler et
chaque mort était classé « trop tôt pour juger » (production 15/12 : 0 mort en 10 s, 22
avec 120 s). Le script prend donc `dead_links.unhurried_budget` (assez pour les premiers
essais, l'écart et le second essai — sans réglage à passer) ; `finish` n'attend que ce qui
manque. Les « trop tôt pour juger » restants sont affichés.

    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/dead_links.py --limit 3
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/dead_links.py --token <guide_token>

Rétablir un lien retiré par la fabrication : `ops/revert_changes.py --dead-link POI_ID`.
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                     # ops/ (opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))  # enrich.*
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.dead_links_ops")

GUIDES_SQL = """
    SELECT id, name, city, country_code, guide_token
      FROM properties
     WHERE status = 'published' AND (%(token)s::text IS NULL OR guide_token = %(token)s)
     ORDER BY updated_at DESC NULLS LAST, id
     LIMIT %(limit)s
"""


def judge_urls(chk, urls: list[str], *, timeout_s: float) -> dict:
    """Premier essai, écart, second essai des morts, dans un budget qui laisse tout juger
    (`dead_links.unhurried_budget`, jamais inférieur au budget réglé). Rend `finish()`."""
    from enrich import dead_links  # noqa: PLC0415
    chk.submit(urls)
    chk.max_wait_s = max(chk.max_wait_s, dead_links.unhurried_budget(
        chk.submitted, parallel=chk.parallel, timeout_s=timeout_s,
        retry_gap_s=chk.retry_gap_s))
    return chk.finish()


def dry_run(conn, *, limit: int, token: str | None, check_factory,
            timeout_s: float = 5.0) -> list[dict]:
    """Rend, par guide, ce que la fabrication retirerait. `check_factory()` → un
    `dead_links.LinkCheck` neuf (injectable : aucun réseau en test). N'écrit rien."""
    from enrich import dead_links  # noqa: PLC0415
    guides = dead_links._rows(conn, GUIDES_SQL, {"token": token, "limit": limit})
    out = []
    for g in guides:
        test, human, restored = dead_links.candidates(conn, g["id"])
        chk = check_factory()
        try:
            res = judge_urls(chk, dead_links.urls_of(test), timeout_s=timeout_s)
            budget = chk.max_wait_s
        finally:
            chk.close()
        would = [] if res["network_down"] else [
            {"poi_id": str(r["id"]), "url": r["website"].strip(),
             "answers": dead_links.describe(res["probes"][r["website"].strip()])}
            for r in test
            if res["probes"].get(r["website"].strip(), {}).get("class") == dead_links.DEAD]
        out.append({"guide": g, "tally": dead_links.tally(res["probes"]), "budget_s": budget,
                    "wait_s": res["wait_s"],
                    "spared_human": len(human), "spared_restored": len(restored),
                    "network_down": res["network_down"], "would_remove": would})
    return out


def _say(fmt: str, *args) -> None:
    print(fmt % args if args else fmt, flush=True)


def main(argv: list[str] | None = None, *, check_factory=None) -> int:
    ap = argparse.ArgumentParser(description="Liens morts : décompte à blanc (lecture seule).")
    ap.add_argument("--limit", type=int, default=5, help="guides au plus (défaut 5)")
    ap.add_argument("--token", default=None, help="un seul guide (guide_token)")
    ap.add_argument("--env-file", default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)      # une ligne par essai sinon
    opsenv.load_env(args.env_file)
    from enrich import db, dead_links  # noqa: PLC0415 — après le .env
    from enrich.settings import settings  # noqa: PLC0415

    factory = check_factory or (lambda: dead_links.from_settings(settings))
    t0 = time.monotonic()
    with db.connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rows = dry_run(conn, limit=max(1, args.limit), token=args.token,
                       check_factory=factory, timeout_s=settings.dead_links_timeout_s)
        conn.rollback()
    total = too_soon = 0
    for r in rows:
        g, t = r["guide"], r["tally"]
        _say("%s (%s, %s) — %d site(s) : %d vivant(s), %d indéterminé(s)%s, %d mort(s) ; "
                 "%d saisie(s) humaine(s) non essayée(s) ; attente %.1f s (budget %.0f s)",
                 g["name"] or g["guide_token"], g["city"], g["country_code"], t["tested"],
                 t["alive"], t["undetermined"],
                 f" dont {t['too_soon']} trop tôt pour juger" if t["too_soon"] else "",
                 t["dead"], r["spared_human"], r["wait_s"], r["budget_s"])
        too_soon += t["too_soon"]
        if r["network_down"]:
            _say("  RIEN ne serait retiré : %s", r["network_down"])
        for w in r["would_remove"]:
            _say("  serait retiré : %s (%s) — fiche %s", w["url"], w["answers"],
                     w["poi_id"])
        total += len(r["would_remove"])
    if too_soon:
        _say("%d lien(s) « trop tôt pour juger » (second essai hors budget) : ni morts ni "
             "vivants, à relancer.", too_soon)
    _say("À blanc : %d lien(s) seraient retirés sur %d guide(s), %.1f s. Rien n'est écrit.",
             total, len(rows), time.monotonic() - t0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
