#!/usr/bin/env python3
"""Noms à DEUX écritures dans les guides publiés — décompte à blanc de V2-119, LECTURE SEULE.

Constat (banc ES, Calp, 15/12) : une laverie s'affichait « Lavanda прачечная
самообслуживания ». La règle V2-119 (`content_rules.latin_part`, interrupteur
`CASAGUIDE_NAME_LATIN_PART`) n'en affiche que la partie latine (« Lavanda ») dans un pays
d'écriture latine. Ce script calcule, AVANT activation, ce que la règle FERAIT sur la base
de production — **indépendamment de l'interrupteur** (il appelle les règles pures, jamais
l'affichage installé) :

  · fiches publiées concernées, par type de guide, pays, catégorie, source ;
  · pour CHACUNE (liste complète) : jeton, catégorie, source, nom actuel → nom affiché,
    étiquettes `name:*` / `int_name` relevées (`pois.source_tags`) ;
  · à part, les noms à deux écritures laissés intacts, avec le motif ;
  · rappel : noms entièrement non latins en pays latin (hors règle).

« Publiées » = les fiches que le guide montre (`repo.guide_pois` puis la passe
d'affichage `guide_page.prepare_display_pois`, appliquée à une COPIE).

**Aucune écriture** (transaction en lecture seule). **Aucun réseau.**

Usage (sur le serveur) :
    sudo -u casaguide /opt/casaguide/venv/bin/python /opt/casaguide/ops/mixed_script_names.py
    … --dsn postgresql:///casaguide --env-file /opt/casaguide/backend/.env
"""
from __future__ import annotations

import argparse
import copy
import os
import sys
from collections import Counter
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                       # ops/ (import opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))    # backend/ (import api.*, enrich.*)
import opsenv  # noqa: E402
from enrich import content_rules as cr  # noqa: E402

# Motifs (ordre = ordre d'examen, le premier qui s'applique l'emporte).
NOT_LATIN_COUNTRY = "pays d'écriture non latine"
UNKNOWN_COUNTRY = "pays inconnu"
HUMAN = "saisie humaine"
LATIN_CANDIDATE = "candidat latin déjà utilisé"
TOO_SHORT = "reste trop court"
APPLIED = "concernée"
ENTIRELY_NON_LATIN = "entièrement non latin"


# ── Règles PURES (testées) ───────────────────────────────────────────────────

def has_both_scripts(name: str | None) -> bool:
    s = name or ""
    return cr.foreign_letters(s) and any(ch.isalpha() and not cr.foreign_letters(ch)
                                         for ch in s)


def classify(name: str | None, country_code: str | None, *, human: bool,
             latin_candidates) -> tuple[str | None, str | None]:
    """(motif, nom que la règle afficherait). Motif None : nom hors sujet (une seule
    écriture, ou entièrement non latin hors pays latin). Mêmes conditions que
    `content_rules.poi_name_order` à interrupteur posé, sans lire l'interrupteur."""
    if not has_both_scripts(name):
        if cr.foreign_letters(name) and cr.latin_part_applies(country_code):
            return ENTIRELY_NON_LATIN, None
        return None, None
    cc = (country_code or "").strip()
    if len(cc) != 2 or not cc.isalpha():
        return UNKNOWN_COUNTRY, None
    if not cr.latin_part_applies(cc):
        return NOT_LATIN_COUNTRY, None
    if human:
        return HUMAN, None
    if any(c and c.strip() and not cr.is_non_latin(c) for c in latin_candidates):
        return LATIN_CANDIDATE, None
    part = cr.latin_part(name)
    if not part:
        return TOO_SHORT, None
    return APPLIED, part


def name_tags(tags) -> dict[str, str]:
    """Étiquettes `name:*` et `int_name` d'un relevé OSM, triées."""
    if not isinstance(tags, dict):
        return {}
    return {k: str(v) for k, v in sorted(tags.items())
            if k == "int_name" or k.startswith("name:")}


def source_kind(p: dict) -> str:
    return {"osm": "osm", "overture": "overture", "web": "web", "claude": "web",
            "owner": "propriétaire"}.get(p.get("source") or "", p.get("source") or "?")


# ── Lecture ──────────────────────────────────────────────────────────────────

PROPS_SQL = """SELECT * FROM properties WHERE status = 'published' ORDER BY created_at"""
TAGS_SQL = """SELECT id, source_tags FROM pois
               WHERE property_id = %s AND status IN ('approved', 'edited')"""


def measure(conn) -> dict:
    from api import guide_page, repo   # noqa: PLC0415

    rows: list[dict] = []
    for prop in conn.execute(PROPS_SQL).fetchall():
        prop = dict(prop)
        kind = "voyageur" if prop.get("guest_guide") else "logement"
        lang = prop.get("default_lang") or "fr"
        pois = [dict(p) for p in repo.guide_pois(conn, str(prop["id"]))]
        shown_ids = {str(p["id"]) for p in
                     guide_page.prepare_display_pois(copy.deepcopy(pois), prop, lang)}
        tags = {str(r["id"]): r["source_tags"]
                for r in conn.execute(TAGS_SQL, (prop["id"],)).fetchall()}
        cc = prop.get("country_code")
        for p in pois:
            pid = str(p["id"])
            if pid not in shown_ids:
                continue
            human = "name" in (p.get("human_fields") or ())
            reason, shown = classify(
                p.get("name"), cc, human=human,
                latin_candidates=(cr.airport_source_name(p), p.get("name_latin")))
            if reason is None:
                continue
            rows.append({"kind": kind, "token": (prop.get("guide_token") or "")[:8],
                         "country": cc or "?", "category": p.get("category_code") or "?",
                         "source": source_kind(p), "name": p.get("name"), "shown": shown,
                         "reason": reason, "tags": name_tags(tags.get(pid))})
    return {"rows": rows}


# ── Rapport ──────────────────────────────────────────────────────────────────

def report(res: dict) -> str:
    rows = res["rows"]
    applied = [r for r in rows if r["reason"] == APPLIED]
    kept = [r for r in rows if r["reason"] not in (APPLIED, ENTIRELY_NON_LATIN)]
    whole = [r for r in rows if r["reason"] == ENTIRELY_NON_LATIN]
    out = [f"V2-119 — décompte à blanc (indépendant de {cr.NAME_LATIN_PART_ENV} ; "
           f"seuil {cr.NAME_LATIN_PART_MIN_LETTERS} lettres latines)", "",
           f"Fiches publiées concernées : {len(applied)}"]
    for title, key in (("type de guide", "kind"), ("pays", "country"),
                       ("catégorie", "category"), ("source", "source")):
        out.append(f"  par {title} :")
        for k, n in Counter(r[key] for r in applied).most_common():
            out.append(f"    {k:<22} {n:>5}")
    out += ["", "Liste complète — jeton · type · pays · catégorie · source · nom actuel → "
            "nom affiché · étiquettes :"]
    for r in sorted(applied, key=lambda r: (r["kind"], r["country"], r["token"])):
        out.append(f"  {r['token']} · {r['kind']} · {r['country']} · {r['category']} · "
                   f"{r['source']} · {r['name']} → {r['shown']} · {r['tags'] or '{}'}")
    out += ["", f"Noms à deux écritures laissés intacts : {len(kept)}"]
    for reason, n in Counter(r["reason"] for r in kept).most_common():
        out.append(f"  {reason:<30} {n:>5}")
    for r in sorted(kept, key=lambda r: (r["reason"], r["kind"], r["country"])):
        out.append(f"  [{r['reason']}] {r['token']} · {r['kind']} · {r['country']} · "
                   f"{r['category']} · {r['source']} · {r['name']} · {r['tags'] or '{}'}")
    out += ["", f"Rappel — noms ENTIÈREMENT non latins en pays latin (hors règle, restent "
            f"signalés par le banc) : {len(whole)}"]
    for k, n in Counter(r["kind"] for r in whole).most_common():
        out.append(f"  {k:<22} {n:>5}")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--env-file", default=None, help="backend/.env à charger")
    ap.add_argument("--dsn", default=None, help="DSN PostgreSQL (défaut : CASAGUIDE_DB)")
    args = ap.parse_args()
    opsenv.load_env(args.env_file)
    dsn = args.dsn or os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")
    import psycopg   # noqa: PLC0415
    from psycopg.rows import dict_row   # noqa: PLC0415
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        print(report(measure(conn)))
        conn.rollback()


if __name__ == "__main__":
    main()
