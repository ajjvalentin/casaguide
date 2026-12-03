#!/usr/bin/env python3
"""Rattrapage des téléphones invraisemblables déjà en base (V2-98).

Depuis V2-98, un numéro MANIFESTEMENT faux (« +34966123456 » : suite 123456, six fois
le même chiffre, longueur impossible pour le pays — `enrich.content_rules.
plausible_phone`) n'est plus ni affiché, ni moissonné, ni réintroduit par la
revérification. Les fiches DÉJÀ en base le portent encore dans `pois.phone` :
l'affichage le masque, ce script le retire.

Règles :
  · un numéro saisi par un humain (`phone` dans `human_fields`) n'est JAMAIS touché ;
  · la valeur retirée est gardée dans `completion_meta._phone_rejected` (et reste dans
    `source_tags` quand la revérification l'y a relevée) ;
  · écriture JOURNALISÉE (déclencheur `trg_pois_journal`, auteur `system`, un lot
    `batch_id` par exécution → annulable par `ops/revert_changes.py`) ;
  · idempotent : une seconde exécution ne trouve plus rien.

Lancement (à la main, sur le serveur) :

    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/fix_implausible_phones.py           # compte
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/fix_implausible_phones.py --apply   # écrit

Sans `--apply` : liste et compte, aucune écriture. Charge `backend/.env` lui-même
(OPS-1).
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

log = logging.getLogger("casaguide.fix_implausible_phones")

SELECT_SQL = """
    SELECT p.id, p.property_id, p.name, p.phone, p.human_fields, pr.country_code
      FROM pois p JOIN properties pr ON pr.id = p.property_id
     WHERE p.phone IS NOT NULL AND p.phone ~ '\\S'
       AND NOT ('phone' = ANY (p.human_fields))
"""


def find_implausible(conn) -> list[dict]:
    """Fiches dont le téléphone (non saisi par un humain) est invraisemblable."""
    from enrich import content_rules   # noqa: PLC0415 — après chargement du .env
    return [r for r in conn.execute(SELECT_SQL).fetchall()
            if not content_rules.plausible_phone(r["phone"], r["country_code"])]


def apply(conn, rows: list[dict]) -> tuple[int, str]:
    """Retire les numéros (journal `system`, un lot). Renvoie (n, batch_id)."""
    from enrich import journal   # noqa: PLC0415
    batch = str(uuid.uuid4())
    n = 0
    with conn.transaction():
        journal.declare(conn, "system", batch_id=batch)
        for r in rows:
            cur = conn.execute(
                """UPDATE pois SET phone = NULL, updated_at = now(),
                          completion_meta = COALESCE(completion_meta, '{}'::jsonb)
                                            || jsonb_build_object('_phone_rejected', %s::text)
                    WHERE id = %s AND phone = %s
                      AND NOT ('phone' = ANY (human_fields))""",
                (r["phone"], r["id"], r["phone"]))
            n += cur.rowcount
    return n, batch


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Retire les téléphones invraisemblables (V2-98).")
    ap.add_argument("--apply", action="store_true", help="écrit (sinon : compte seulement)")
    ap.add_argument("--env-file", help="chemin d'un .env (défaut : backend/.env)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    opsenv.load_env(args.env_file)
    from enrich import db   # noqa: PLC0415
    with db.connect() as conn:
        rows = find_implausible(conn)
        for r in rows:
            log.info("  %s  %s  « %s »  %s", r["country_code"], r["id"], r["name"],
                     json.dumps(r["phone"], ensure_ascii=False))
        log.info("%d fiche(s) avec un téléphone invraisemblable (hors saisie humaine).",
                 len(rows))
        if not args.apply:
            log.info("Rien n'est écrit (relancer avec --apply).")
            return 0
        n, batch = apply(conn, rows)
        conn.commit()
        log.info("%d téléphone(s) retiré(s) — journal auteur system, lot %s "
                 "(annulable : ops/revert_changes.py).", n, batch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
