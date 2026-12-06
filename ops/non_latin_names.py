#!/usr/bin/env python3
"""Noms affichés en écriture NON latine dans les guides publiés — LECTURE SEULE (V2-105).

Constat (6/12, guide voyageur d'Oía) : l'aéroport s'affichait « Διεθνής Αερολιμένας
Σαντορίνης », en grec seul. Ce script compte, sur la base, les fiches PUBLIÉES dont le nom
AFFICHÉ au client est entièrement ou majoritairement en écriture non latine, et dit pour
chacune si un nom latin était disponible (et non utilisé) ou s'il n'en existe aucun.

« Affiché » = ce que rend le `guide_page` INSTALLÉ, sur les fiches telles que les lit le
guide (`repo.guide_pois` puis `guide_page.prepare_display_pois`) :
  · aéroports, gares, gares routières → bloc de trajet (onglet « Arriver » / section
    d'arrivée) : `name` tel quel avant V2-105, la règle `name_order` après ;
  · autres fiches → `guide_page._poi_display_name` (carte de lieu, carte, `/data`) ;
  · gare et métro de l'aéroport (`completion_meta._airport.rail_station|metro_station`) →
    `guide_page._station_label`.
Le script mesure donc l'état AVANT déploiement s'il tourne sur le code de 197330e, et
l'état APRÈS s'il tourne sur V2-105 (la ligne « règle mesurée » le dit).

Nom latin disponible = un nom en écriture latine connu des sources, différent du nom
affiché : `completion_meta._name_latin` (OSM `int_name`/`name:en`/romanisation), nom
OurAirports de l'aéroport (code IATA), `name:en`/`int_name`/autre `name:*` latin des
étiquettes OSM relevées (`pois.source_tags`), `name_en` de la gare. Aucun nom n'est
inventé ni demandé à l'IA.

**Aucune écriture** (transaction en lecture seule). **Aucun réseau.**

Usage (sur le serveur) :
    sudo -u casaguide /opt/casaguide/venv/bin/python /opt/casaguide/ops/non_latin_names.py
    … --examples 40           # plus d'exemples
    … --dsn postgresql:///casaguide --env-file /opt/casaguide/backend/.env
"""
from __future__ import annotations

import argparse
import copy
import os
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                       # ops/ (import opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))    # backend/ (import api.*, enrich.*)
import opsenv  # noqa: E402


# ── Règles PURES (testées) ───────────────────────────────────────────────────

def non_latin_share(s: str | None) -> float:
    """Part des LETTRES de `s` hors écriture latine (0 si aucune lettre)."""
    letters = [ch for ch in (s or "") if ch.isalpha()]
    if not letters:
        return 0.0
    other = 0
    for ch in letters:
        try:
            other += "LATIN" not in unicodedata.name(ch)
        except ValueError:
            other += 1
    return other / len(letters)


def is_latin(s: str | None) -> bool:
    return bool((s or "").strip()) and non_latin_share(s) == 0.0


def classify(shown: str) -> str | None:
    """'entier' (aucune lettre latine), 'majoritaire' (> 50 % des lettres), sinon None."""
    share = non_latin_share(shown)
    if share >= 1.0:
        return "entier"
    if share > 0.5:
        return "majoritaire"
    return None


def source_kind(p: dict) -> str:
    if p.get("category_code") == "airport":
        return "aéroport"
    return {"osm": "osm", "overture": "overture", "web": "web", "claude": "web",
            "owner": "propriétaire"}.get(p.get("source") or "", p.get("source") or "?")


def first_latin(candidates, shown: str) -> str | None:
    """Premier candidat latin, différent du nom affiché."""
    for c in candidates:
        c = (c or "").strip()
        if c and c != shown and is_latin(c):
            return c
    return None


# ── Lecture ──────────────────────────────────────────────────────────────────

PROPS_SQL = """SELECT * FROM properties WHERE status = 'published' ORDER BY created_at"""
TAGS_SQL = """SELECT id, source_tags, completion_meta->'_airport' AS airport
                FROM pois WHERE property_id = %s AND status IN ('approved', 'edited')"""


def has_v2105(guide_page) -> bool:
    """Le `guide_page` installé applique-t-il la règle V2-105 au bloc de trajet ?"""
    return hasattr(guide_page, "_name_pair")


def _ourairports() -> dict[str, str]:
    from enrich import airports   # noqa: PLC0415
    try:
        return {a.iata: a.name for a in airports.load_airports()}
    except OSError:
        return {}


def measure(conn, *, examples: int = 20) -> dict:
    from api import guide_page, repo   # noqa: PLC0415
    from enrich import overpass   # noqa: PLC0415

    v2105 = has_v2105(guide_page)
    transport = guide_page._TRANSPORT_CATEGORIES
    oa = _ourairports()
    rows: list[dict] = []
    total = Counter()
    for prop in conn.execute(PROPS_SQL).fetchall():
        prop = dict(prop)
        kind = "voyageur" if prop.get("guest_guide") else "logement"
        lang = prop.get("default_lang") or "fr"
        pois = [dict(p) for p in repo.guide_pois(conn, str(prop["id"]))]
        raw = {str(p["id"]): copy.deepcopy(p) for p in pois}
        tags = {str(r["id"]): r for r in conn.execute(TAGS_SQL, (prop["id"],)).fetchall()}
        shown_pois = guide_page.prepare_display_pois(pois, prop, lang)
        token = (prop.get("guide_token") or "")[:8]
        cc = prop.get("country_code") or "?"
        for p in shown_pois:
            pid = str(p["id"])
            before = raw.get(pid, p)
            human = "name" in (before.get("human_fields") or ())
            if p.get("category_code") in transport:
                shown = guide_page._name_pair(p)[0] if v2105 else (p.get("name") or "")
            else:
                shown = guide_page._poi_display_name(p, lang)
            total[kind] += 1
            meta = (tags.get(pid) or {}).get("airport") or p.get("airport_meta") or {}
            src_tags = (tags.get(pid) or {}).get("source_tags") or {}
            iata = (meta.get("iata") or "").upper() if isinstance(meta, dict) else ""
            cands = [oa.get(iata) if p.get("category_code") == "airport" else None,
                     before.get("name_latin"),
                     overpass._pick_latin(src_tags, p.get("name") or "")
                     if isinstance(src_tags, dict) and src_tags else None]
            _add(rows, kind, token, cc, p.get("category_code"), source_kind(before),
                 shown, first_latin(cands, shown), human)
            # Gare et métro relevés à l'aéroport.
            if isinstance(meta, dict):
                for key, label in (("rail_station", "gare d'aéroport"),
                                   ("metro_station", "métro d'aéroport")):
                    st = meta.get(key)
                    if isinstance(st, dict) and (st.get("name") or "").strip():
                        total[kind] += 1
                        st_shown = guide_page._station_label(st)
                        _add(rows, kind, token, cc, p.get("category_code"), label,
                             st_shown, first_latin([st.get("name_en")], st_shown), False)
    return {"rule": "V2-105 (name_order)" if v2105 else "197330e (avant V2-105)",
            "total": total, "rows": rows, "examples": examples}


def _add(rows, kind, token, cc, cat, src, shown, latin, human) -> None:
    level = classify(shown)
    if level:
        rows.append({"kind": kind, "token": token, "country": cc, "category": cat,
                     "source": src, "shown": shown, "latin": latin, "level": level,
                     "human": human})


# ── Rapport ──────────────────────────────────────────────────────────────────

def report(res: dict) -> str:
    out = [f"Règle mesurée : {res['rule']}", ""]
    rows = res["rows"]
    for kind in ("voyageur", "logement"):
        mine = [r for r in rows if r["kind"] == kind]
        avail = [r for r in mine if r["latin"] and not r["human"]]
        none_ = [r for r in mine if not r["latin"] and not r["human"]]
        human = [r for r in mine if r["human"]]
        out.append(f"Guides {kind} : {res['total'][kind]} fiche(s) publiée(s) affichée(s), "
                   f"dont {len(mine)} au nom non latin "
                   f"({sum(r['level'] == 'entier' for r in mine)} entièrement, "
                   f"{sum(r['level'] == 'majoritaire' for r in mine)} majoritairement)")
        out.append(f"  · nom latin disponible et non utilisé : {len(avail)}")
        out.append(f"  · aucun nom latin dans les sources    : {len(none_)}")
        out.append(f"  · nom saisi par un humain (intouché)   : {len(human)}")
        for title, key in (("catégorie", "category"), ("pays", "country"),
                           ("source", "source")):
            out.append(f"  par {title} (disponible / aucun) :")
            ca, cn = Counter(r[key] for r in avail), Counter(r[key] for r in none_)
            for k in sorted(set(ca) | set(cn), key=lambda k: -(ca[k] + cn[k])):
                out.append(f"    {k or '?':<22} {ca[k]:>5} / {cn[k]:<5}")
        out.append("")
    ex = sorted(rows, key=lambda r: (r["latin"] is None, r["kind"], r["country"]))
    out.append(f"Exemples ({min(res['examples'], len(ex))}) — jeton · catégorie · source · "
               "nom affiché → nom latin disponible :")
    for r in ex[:res["examples"]]:
        out.append(f"  {r['token']} · {r['category']} · {r['source']} · {r['shown']} → "
                   f"{r['latin'] or '(aucun)'}{' [saisie humaine]' if r['human'] else ''}")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--examples", type=int, default=20)
    ap.add_argument("--env-file", default=None, help="backend/.env à charger")
    ap.add_argument("--dsn", default=None, help="DSN PostgreSQL (défaut : CASAGUIDE_DB)")
    args = ap.parse_args()
    opsenv.load_env(args.env_file)
    dsn = args.dsn or os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        print(report(measure(conn, examples=args.examples)))
        conn.rollback()


if __name__ == "__main__":
    main()
