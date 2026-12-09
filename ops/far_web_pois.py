#!/usr/bin/env python3
"""Lieux trouvés sur le web posés LOIN du logement, et fiches EMPILÉES — LECTURE SEULE (V2-113).

Constat (9/12, guide voyageur de La Zenia) : sept fiches `tobacco` de la collecte des
commerces de village, toutes au même point (le centroïde de la commune d'Orihuela), à 30 km
du logement. V2-113 empêche d'en créer de nouvelles ; ce script COMPTE ce que les guides
existants contiennent déjà, pour qu'André décide séparément de leur sort.

  · par guide (voyageur et logement) : les fiches dont `source_ref` commence par `claude:`
    situées au-delà du rayon de LEUR passe (V2-114) : `--max-m` (défaut 10 000, la règle
    V2-113) pour les passes de proximité ; le rayon RÉGIONAL de la passe sinon — marchés
    (`MARKET_MAX_DIST_M`, 25 km), boutiques de tabac (`tobacco_shop_radius_m`, 30 km).
    Le rayon appliqué est affiché, avec catégorie, nom, distance, `source_ref`, statut,
    `approx` ;
  · `--stacked` : les groupes de fiches d'un même guide à moins de 50 m les unes des autres
    ET de la MÊME catégorie, ou au MÊME point exact (à 1 m près) quelle que soit la
    catégorie (V2-114 : le décompte du 9/12 mélangeait une banque, une pharmacie et un arrêt
    de bus voisins — 1 059 groupes qui ne voulaient rien dire) ;
  · un total par catégorie et par passe en fin de sortie.

**Aucune écriture** (transaction en lecture seule), **aucun appel réseau** : les distances
sont celles de PostGIS (à vol d'oiseau, `::geography`), jamais `dist_drive_m`.

Usage (sur le serveur) :
    PY=/opt/casaguide/.venv/bin/python; P=/opt/casaguide/ops/far_web_pois.py
    sudo -u casaguide $PY $P                       # tous les guides, seuil 10 km
    sudo -u casaguide $PY $P --stacked             # + les groupes empilés
    sudo -u casaguide $PY $P --max-m 5000 --token <guide_token>
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from collections import Counter
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                       # ops/ (import opsenv)
import opsenv  # noqa: E402

STACK_M = 50.0      # même seuil que `pipeline._ACT_DUP_DIST_M`
SAME_POINT_M = 1.0  # V2-114 : « même point exact », toutes catégories confondues


# ── Règles PURES (testées) ───────────────────────────────────────────────────

def pass_of(source_ref: str | None) -> str:
    """Passe qui a créé une fiche, lue dans son `source_ref` : `claude:local:tobacco:x` →
    `local` (commerces de village), `claude:estancos:x` → `estancos`, `claude:market:…` →
    `market`. Hors `claude:` → `-`."""
    parts = (source_ref or "").split(":")
    if len(parts) < 2 or parts[0] != "claude":
        return "-"
    return parts[1] or "-"


def approx_of(meta) -> bool | None:
    """`approx` de la provenance (`completion_meta._local|_estanco|…`), None si absent."""
    if not isinstance(meta, dict):
        return None
    for v in meta.values():
        if isinstance(v, dict) and "approx" in v:
            return bool(v["approx"])
    return None


def _haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    r = 6371008.8
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def pass_radius_m(pass_name: str, default_m: float, radii: dict[str, float]) -> float:
    """Rayon au-delà duquel une fiche de la passe `pass_name` est « lointaine » (V2-114) :
    le rayon régional propre à la passe s'il existe (`radii`), sinon `default_m`. PURE."""
    return float(radii.get(pass_name, default_m))


def pass_radii() -> dict[str, float]:
    """Rayons RÉGIONAUX des passes, lus dans le code du pipeline (aucune copie) : marchés
    (`claude:market:`, `MARKET_MAX_DIST_M`) et boutiques de tabac spécialisées
    (`claude:tobacco_shops:`, `tobacco_shop_radius_m`, V2-89). Import paresseux : le
    `.env` est chargé avant (`main`)."""
    sys.path.insert(0, str(_HERE.parent / "backend"))
    from enrich import claude_enrich
    from enrich.settings import settings
    return {"market": float(claude_enrich.MARKET_MAX_DIST_M),
            "tobacco_shops": float(settings.tobacco_shop_radius_m)}


def _linked(a: dict, b: dict, max_m: float) -> bool:
    """Deux fiches forment un empilement : même catégorie à moins de `max_m`, ou même point
    exact (à `SAME_POINT_M` près) quelle que soit la catégorie (V2-114)."""
    d = _haversine_m((a["lat"], a["lon"]), (b["lat"], b["lon"]))
    if d < SAME_POINT_M:
        return True
    return d < max_m and a.get("category") == b.get("category")


def stack_groups(rows: list[dict], max_m: float = STACK_M) -> list[list[dict]]:
    """Groupes (≥ 2) de fiches EMPILÉES, de proche en proche (union-find : A–B à 30 m et
    B–C à 30 m forment UN groupe). Lien (V2-114) : même catégorie à moins de `max_m`, ou
    même point exact (1 m) quelle que soit la catégorie — une banque, une pharmacie et un
    arrêt de bus voisins ne sont PAS un empilement. `rows` : dicts avec `lat`, `lon`,
    `category`. Ordre stable (celui de `rows`)."""
    parent = list(range(len(rows)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            if _linked(rows[i], rows[j], max_m):
                parent[find(j)] = find(i)
    groups: dict[int, list[dict]] = {}
    for i, r in enumerate(rows):
        groups.setdefault(find(i), []).append(r)
    return [g for g in groups.values() if len(g) > 1]


# ── Lecture ──────────────────────────────────────────────────────────────────

def _guides(conn, token: str | None) -> list[dict]:
    sql = ("SELECT id, name, guide_token, COALESCE(guest_guide, FALSE) AS guest, "
           "ST_Y(geom) AS lat, ST_X(geom) AS lon FROM properties WHERE geom IS NOT NULL")
    args: tuple = ()
    if token:
        token = token.strip().rsplit("/", 1)[-1].rsplit("-", 1)[-1]   # lien /g/slug-jeton
        sql += " AND guide_token = %s"
        args = (token,)
    return conn.execute(sql + " ORDER BY guest_guide, name, id", args).fetchall()


def far_pois(conn, property_id, max_m: float,
             radii: dict[str, float] | None = None) -> list[dict]:
    """Fiches `claude:` au-delà du rayon de LEUR passe (vol d'oiseau, PostGIS) : `max_m`
    par défaut, `radii[passe]` pour une passe régionale (V2-114). Chaque fiche porte
    `radius_m`, le rayon appliqué. LECTURE."""
    radii = radii or {}
    floor = min([max_m, *radii.values()])
    rows = conn.execute(
        """SELECT p.category_code AS category, p.name, p.source_ref, p.status,
                  p.completion_meta,
                  ST_Distance(p.geom::geography, pr.geom::geography) AS dist_m
             FROM pois p JOIN properties pr ON pr.id = p.property_id
            WHERE p.property_id = %s AND p.source_ref LIKE 'claude:%%'
              AND COALESCE(p.has_location, TRUE)
              AND ST_Distance(p.geom::geography, pr.geom::geography) > %s
            ORDER BY dist_m DESC, p.category_code, p.name""",
        (property_id, floor)).fetchall()
    out = []
    for r in rows:
        rad = pass_radius_m(pass_of(r["source_ref"]), max_m, radii)
        if r["dist_m"] > rad:
            out.append({**r, "radius_m": rad})
    return out


def located_pois(conn, property_id) -> list[dict]:
    return conn.execute(
        """SELECT category_code AS category, name, source_ref, status,
                  ST_Y(geom) AS lat, ST_X(geom) AS lon
             FROM pois WHERE property_id = %s AND COALESCE(has_location, TRUE)
            ORDER BY category_code, name, id""", (property_id,)).fetchall()


def report(conn, *, max_m: float, stacked: bool, token: str | None = None,
           out=print, radii: dict[str, float] | None = None) -> dict:
    """Écrit le rapport ; rend les totaux (pour les tests). LECTURE SEULE. `radii` : rayons
    régionaux par passe (défaut : `pass_radii()`, ceux du pipeline)."""
    if radii is None:
        radii = pass_radii()
    by_cat: Counter = Counter()
    by_pass: Counter = Counter()
    n_stack_groups = n_stacked = 0
    guides = _guides(conn, token)
    for g in guides:
        far = far_pois(conn, g["id"], max_m, radii)
        groups = stack_groups(located_pois(conn, g["id"])) if stacked else []
        if not far and not groups:
            continue
        kind = "voyageur" if g["guest"] else "logement"
        out(f"\n■ {g['name']} [{kind}] — {g['id']} (jeton {str(g['guide_token'])[:8]}…)")
        for p in far:
            by_cat[p["category"]] += 1
            by_pass[pass_of(p["source_ref"])] += 1
            ap = approx_of(p["completion_meta"])
            out(f"  {p['dist_m'] / 1000:7.1f} km (rayon {p['radius_m'] / 1000:g} km)  "
                f"{p['category']:<14} {p['name']}  "
                f"[{p['status']}]  {p['source_ref']}  approx={'-' if ap is None else ap}")
        for grp in groups:
            n_stack_groups += 1
            n_stacked += len(grp)
            out(f"  ▲ {len(grp)} fiches empilées (même catégorie < {STACK_M:g} m, ou même "
                f"point) "
                f"({grp[0]['lat']:.5f}, {grp[0]['lon']:.5f}) :")
            for p in grp:
                out(f"      {p['category']:<14} {p['name']}  [{p['status']}]  "
                    f"{p['source_ref'] or '-'}")
    out(f"\n══ Fiches web au-delà du rayon de leur passe : {sum(by_cat.values())} "
        f"(sur {len(guides)} guide(s) lus)")
    out(f"   rayons appliqués : {max_m:g} m par défaut"
        + "".join(f", {k} {v:g} m" for k, v in sorted(radii.items())))
    for cat, n in sorted(by_cat.items(), key=lambda x: (-x[1], x[0])):
        out(f"   catégorie {cat:<14} {n}")
    for ps, n in sorted(by_pass.items(), key=lambda x: (-x[1], x[0])):
        out(f"   passe     {ps:<14} {n}")
    if stacked:
        out(f"══ Groupes empilés (même catégorie < {STACK_M:g} m, ou même point) : "
            f"{n_stack_groups} groupe(s), "
            f"{n_stacked} fiche(s)")
    return {"by_category": dict(by_cat), "by_pass": dict(by_pass),
            "stack_groups": n_stack_groups, "stacked": n_stacked, "guides": len(guides)}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max-m", type=float, default=10000.0,
                    help="seuil de distance au logement des passes de proximité, en "
                         "mètres (défaut 10 000) ; marchés et boutiques de tabac : leur "
                         "rayon régional")
    ap.add_argument("--stacked", action="store_true",
                    help="liste aussi les groupes empilés (même catégorie à moins de "
                         "50 m, ou même point)")
    ap.add_argument("--token", help="un seul guide (jeton ou lien /g/…)")
    ap.add_argument("--env-file", default=None, help="backend/.env à charger")
    ap.add_argument("--dsn", default=None, help="DSN PostgreSQL (défaut : CASAGUIDE_DB)")
    args = ap.parse_args(argv)
    opsenv.load_env(args.env_file)

    import psycopg
    from psycopg.rows import dict_row
    dsn = args.dsn or os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        try:
            report(conn, max_m=args.max_m, stacked=args.stacked, token=args.token)
        finally:
            conn.rollback()


if __name__ == "__main__":
    main()
