#!/usr/bin/env python3
"""Rattrapage des téléphones invraisemblables déjà en base (V2-98, corrigé V2-98b).

Deux volets, une seule exécution :

1. RETRAIT — un numéro MANIFESTEMENT faux (« +34966123456 » : suite d'au moins 6
   chiffres, ou un seul chiffre répété — `enrich.content_rules.plausible_phone`,
   V2-98b) encore en base dans `pois.phone` : l'affichage le masque, ce script le
   retire. Jamais en catégorie d'urgence/santé, jamais une saisie humaine.

2. RESTAURATION (V2-98b) — la règle V2-98 refusait de vrais numéros (Police cantonale
   vaudoise, La Poste, un numéro avec poste…). Entre le déploiement de V2-98 et celui
   de V2-98b, une fiche **encore « suggested »** remoissonnée (`db.upsert_pois`,
   `insert_service_poi`, `insert_local_commerce_poi` : `phone = EXCLUDED.phone`) a pu
   voir sa colonne `phone` VIDÉE. Une fiche retenue (approved/edited) n'a rien perdu :
   l'upsert et la revérification gardent `pois.phone` quand la source est jugée muette.
   Est restaurée une fiche :
     · `phone` vide, champ non saisi par un humain, statut ≠ rejected ;
     · dont un numéro écarté est connu : `completion_meta._phone_rejected` (posé par
       V2-98 à la moisson OSM), à défaut `source_tags.phone` / `contact:phone` (relevé
       OSM) — et seulement pour une fiche touchée depuis le déploiement (`--since`) ;
     · que la règle CORRIGÉE accepte, et que la règle V2-98 refusait (preuve que c'est
       bien elle qui l'a écarté — `_v298_refused`, copie figée de l'ancienne règle).
   Les pertes par les chemins Overture / Claude+web ne laissent AUCUNE trace en base :
   elles se rétablissent seules à la prochaine moisson (la règle corrigée les garde).

Règles communes :
  · un numéro saisi par un humain (`phone` dans `human_fields`) n'est JAMAIS touché ;
  · la valeur retirée est gardée dans `completion_meta._phone_rejected` ; une valeur
    restaurée retire cette clé ;
  · écriture JOURNALISÉE (déclencheur `trg_pois_journal`, auteur `system`, un lot
    `batch_id` par exécution → annulable par `ops/revert_changes.py`). NB : le
    déclencheur ne trace que les fiches retenues ; une fiche « suggested » restaurée
    n'y laisse pas de ligne (règle du journal, V2-92) — le script la liste ici ;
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
import re
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))                  # opsenv
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))  # enrich.*
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.fix_implausible_phones")

# Déploiement de V2-98 en production : 3/12/2026 vers 13 h 25 (Madrid) — marge prise.
V298_DEPLOYED = "2026-12-03T13:00:00+01:00"

SELECT_SQL = """
    SELECT p.id, p.property_id, p.name, p.phone, p.category_code, p.human_fields,
           pr.country_code
      FROM pois p JOIN properties pr ON pr.id = p.property_id
     WHERE p.phone IS NOT NULL AND p.phone ~ '\\S'
       AND NOT ('phone' = ANY (p.human_fields))
"""

LOST_SQL = """
    SELECT p.id, p.property_id, p.name, p.status, p.category_code, pr.country_code,
           p.completion_meta->>'_phone_rejected' AS rejected,
           CASE WHEN p.updated_at >= %(since)s
                THEN COALESCE(p.source_tags->>'phone', p.source_tags->>'contact:phone')
           END AS tag_phone
      FROM pois p JOIN properties pr ON pr.id = p.property_id
     WHERE (p.phone IS NULL OR p.phone !~ '\\S')
       AND p.status <> 'rejected'
       AND NOT ('phone' = ANY (p.human_fields))
       AND (jsonb_exists(p.completion_meta, '_phone_rejected')
            OR (p.updated_at >= %(since)s
                AND (p.source_tags ? 'phone' OR p.source_tags ? 'contact:phone')))
"""


# ── Règle V2-98 FIGÉE (déployée le 3/12, remplacée par V2-98b) ───────────────
# Sert UNIQUEMENT à prouver qu'un numéro à restaurer a bien été écarté par elle : on
# ne restaure jamais un vide qui aurait une autre cause.
_V298_CALLING = {
    "34": ({9}, False), "33": ({9}, True), "41": ({9}, True), "81": ({9, 10}, True),
    "39": (set(range(6, 12)), False), "351": ({9}, False), "44": ({9, 10}, True),
    "49": (set(range(5, 14)), True), "43": (set(range(4, 14)), True),
    "32": ({8, 9}, True), "31": ({9}, True), "352": (set(range(4, 12)), False),
    "30": ({10}, False), "385": ({8, 9}, True), "212": ({9}, True), "66": ({8, 9}, True),
    "82": (set(range(8, 11)), True), "86": (set(range(7, 12)), True), "1": ({10}, False),
}
_V298_CC = {"ES": "34", "FR": "33", "CH": "41", "JP": "81", "IT": "39", "PT": "351",
            "GB": "44", "DE": "49", "AT": "43", "BE": "32", "NL": "31", "LU": "352",
            "GR": "30", "HR": "385", "MA": "212", "TH": "66", "KR": "82", "CN": "86",
            "US": "1", "CA": "1"}


def _v298_run(d: str) -> bool:
    same = up = down = 1
    for a, b in zip(d, d[1:]):
        x, y = int(a), int(b)
        same = same + 1 if y == x else 1
        up = up + 1 if y == x + 1 else 1
        down = down + 1 if y == x - 1 else 1
        if max(same, up, down) >= 6:
            return True
    return False


def _v298_ok_one(raw: str, cc: str | None) -> bool:
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return True
    if raw.strip().startswith("+") or digits.startswith("00"):
        digits = digits[2:] if digits.startswith("00") else digits
        code = next((c for c in (digits[:3], digits[:2], digits[:1])
                     if c in _V298_CALLING), None)
        if code is None:
            return 7 <= len(digits) <= 15 and not _v298_run(digits)
        lens, trunk = _V298_CALLING[code]
        nsn = digits[len(code):]
        if trunk and nsn.startswith("0"):
            nsn = nsn[1:]
        return len(nsn) in lens and not _v298_run(nsn)
    if len(digits) <= 6:
        return not _v298_run(digits)
    code = _V298_CC.get((cc or "").upper())
    if code is None:
        return len(digits) <= 15 and not _v298_run(digits)
    lens, trunk = _V298_CALLING[code]
    if digits.startswith(code) and len(digits) - len(code) in lens:
        nsn = digits[len(code):]
    elif trunk:
        if not digits.startswith("0"):
            return False
        nsn = digits[1:]
    else:
        nsn = digits
    return len(nsn) in lens and not _v298_run(nsn)


def _v298_refused(number: str | None, cc: str | None) -> bool:
    """Vrai si la règle V2-98 (sans garde de catégorie) refusait ce numéro."""
    if not number or not str(number).strip():
        return False
    parts = [p for p in re.split(r"[;,]|\s/\s", str(number)) if p.strip()]
    return not all(_v298_ok_one(p, cc) for p in parts)


# ── Volet 1 : retrait ────────────────────────────────────────────────────────

def find_implausible(conn) -> list[dict]:
    """Fiches dont le téléphone (non saisi par un humain, hors urgence/santé) est
    invraisemblable selon la règle corrigée."""
    from enrich import content_rules   # noqa: PLC0415 — après chargement du .env
    return [r for r in conn.execute(SELECT_SQL).fetchall()
            if not content_rules.plausible_phone(r["phone"], r["country_code"],
                                                 r["category_code"])]


# ── Volet 2 : restauration ───────────────────────────────────────────────────

def find_lost(conn, since: str = V298_DEPLOYED) -> list[dict]:
    """Fiches dont la colonne `phone` a été vidée à tort par V2-98. Chaque ligne porte
    `restore` (la valeur à remettre) et `from` (`_phone_rejected` | `source_tags`)."""
    from enrich import content_rules   # noqa: PLC0415
    out = []
    for r in conn.execute(LOST_SQL, {"since": since}).fetchall():
        for origin, value in (("_phone_rejected", r["rejected"]),
                              ("source_tags", r["tag_phone"])):
            if (value and value.strip()
                    and content_rules.plausible_phone(value, r["country_code"],
                                                      r["category_code"])
                    and _v298_refused(value, r["country_code"])):
                out.append({**r, "restore": value, "from": origin})
                break
    return out


def apply(conn, rows: list[dict], lost: list[dict] | None = None) -> tuple[int, int, str]:
    """Retire les numéros faux et restaure les numéros perdus (journal `system`, un
    lot). Renvoie (retirés, restaurés, batch_id)."""
    from enrich import journal   # noqa: PLC0415
    batch = str(uuid.uuid4())
    n = m = 0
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
        for r in lost or ():
            cur = conn.execute(
                """UPDATE pois SET phone = %s, updated_at = now(),
                          completion_meta = NULLIF(completion_meta - '_phone_rejected',
                                                   '{}'::jsonb)
                    WHERE id = %s AND (phone IS NULL OR phone !~ '\\S')
                      AND status <> 'rejected'
                      AND NOT ('phone' = ANY (human_fields))""",
                (r["restore"], r["id"]))
            m += cur.rowcount
    return n, m, batch


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Retire les téléphones invraisemblables et restaure ceux que V2-98 "
                    "a écartés à tort (V2-98b).")
    ap.add_argument("--apply", action="store_true", help="écrit (sinon : compte seulement)")
    ap.add_argument("--since", default=V298_DEPLOYED,
                    help="début de la fenêtre V2-98 pour la reprise depuis source_tags "
                         f"(défaut {V298_DEPLOYED})")
    ap.add_argument("--env-file", help="chemin d'un .env (défaut : backend/.env)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    opsenv.load_env(args.env_file)
    from enrich import db   # noqa: PLC0415
    with db.connect() as conn:
        rows = find_implausible(conn)
        for r in rows:
            log.info("  retrait     %s  %s  « %s »  %s", r["country_code"], r["id"],
                     r["name"], json.dumps(r["phone"], ensure_ascii=False))
        log.info("%d fiche(s) avec un téléphone invraisemblable (hors saisie humaine, "
                 "hors urgence/santé).", len(rows))
        lost = find_lost(conn, args.since)
        for r in lost:
            log.info("  restauration %s  %s  « %s » (%s)  %s  ← %s", r["country_code"],
                     r["id"], r["name"], r["status"],
                     json.dumps(r["restore"], ensure_ascii=False), r["from"])
        log.info("%d fiche(s) dont le téléphone a été écarté à tort par V2-98.", len(lost))
        if not args.apply:
            log.info("Rien n'est écrit (relancer avec --apply).")
            return 0
        n, m, batch = apply(conn, rows, lost)
        conn.commit()
        log.info("%d téléphone(s) retiré(s), %d restauré(s) — journal auteur system, "
                 "lot %s (annulable : ops/revert_changes.py).", n, m, batch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
