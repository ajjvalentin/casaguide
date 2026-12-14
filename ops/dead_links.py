#!/usr/bin/env python3
"""Liens morts — DÉCOMPTE À BLANC (V2-118). LECTURE SEULE, réseau borné.

Pour chaque guide publié (ou un seul, `--token`), essaie les sites web de ses fiches avec
EXACTEMENT la règle de la fabrication (`enrich.dead_links` : premier essai, second essai
des morts après l'écart réglé, garde « réseau en panne », saisies humaines épargnées) et
liste les liens qui SERAIENT retirés. N'écrit RIEN : transaction en lecture seule, aucune
mise à jour, rien n'est retiré des guides existants.

Réseau borné : `--limit` guides au plus (défaut 5), `CASAGUIDE_DEAD_LINKS_PARALLEL` essais
simultanés, délai `CASAGUIDE_DEAD_LINKS_TIMEOUT_S`, un seul second essai par mort.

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


def dry_run(conn, *, limit: int, token: str | None, check_factory) -> list[dict]:
    """Rend, par guide, ce que la fabrication retirerait. `check_factory()` → un
    `dead_links.LinkCheck` neuf (injectable : aucun réseau en test). N'écrit rien."""
    from enrich import dead_links  # noqa: PLC0415
    guides = dead_links._rows(conn, GUIDES_SQL, {"token": token, "limit": limit})
    out = []
    for g in guides:
        test, human, restored = dead_links.candidates(conn, g["id"])
        chk = check_factory()
        try:
            chk.submit(dead_links.urls_of(test))
            res = chk.finish()
        finally:
            chk.close()
        would = [] if res["network_down"] else [
            {"poi_id": str(r["id"]), "url": r["website"].strip(),
             "answers": dead_links.describe(res["probes"][r["website"].strip()])}
            for r in test
            if res["probes"].get(r["website"].strip(), {}).get("class") == dead_links.DEAD]
        out.append({"guide": g, "tally": dead_links.tally(res["probes"]),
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
                       check_factory=factory)
        conn.rollback()
    total = 0
    for r in rows:
        g, t = r["guide"], r["tally"]
        _say("%s (%s, %s) — %d site(s) : %d vivant(s), %d indéterminé(s), %d mort(s) ; "
                 "%d saisie(s) humaine(s) non essayée(s)", g["name"] or g["guide_token"],
                 g["city"], g["country_code"], t["tested"], t["alive"], t["undetermined"],
                 t["dead"], r["spared_human"])
        if r["network_down"]:
            _say("  RIEN ne serait retiré : %s", r["network_down"])
        for w in r["would_remove"]:
            _say("  serait retiré : %s (%s) — fiche %s", w["url"], w["answers"],
                     w["poi_id"])
        total += len(r["would_remove"])
    _say("À blanc : %d lien(s) seraient retirés sur %d guide(s), %.1f s. Rien n'est écrit.",
             total, len(rows), time.monotonic() - t0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
