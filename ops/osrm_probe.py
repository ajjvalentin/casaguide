#!/usr/bin/env python3
"""Sonde OSRM — ce que le service de routage RÉPOND vraiment, LECTURE SEULE (V2-112b).

Constat (9/12, Zahora) : la table OSRM rendait 49 min « vers l'aéroport de Tanger » ; le
service s'était rabattu, sans le dire, sur un point de route à 41 km du point demandé.
Une simulation ne prouve rien tant qu'une réponse réelle n'a pas été enregistrée : ce
script interroge le service RÉEL et affiche, par destination :
  · la distance de RABATTEMENT (`destinations[i].distance`, mètres) et le verdict au seuil
    `CASAGUIDE_OSRM_MAX_SNAP_M` (celui que le pipeline appliquerait) ;
  · la durée et la distance de la table ;
  · sur demande (`--route`), les MODES de l'itinéraire détaillé (`driving`, `ferry`…),
    avec les kilomètres par mode — c'est ainsi qu'un VRAI ferry s'enregistre.
Le rabattement de l'ORIGINE (`sources[0].distance`) est affiché en tête.

**Aucune écriture en base** (transaction en lecture seule, seulement avec `--token`).
Réseau : le service OSRM configuré (`OSRM_DRIVE_URL` / `OSRM_WALK_URL`), une table par
lot de 50 destinations et, avec `--route`, un itinéraire par destination, au rythme de
`CASAGUIDE_POLITENESS_DELAY` (serveurs publics : 1 requête/s). `--save` écrit les
réponses BRUTES dans un fichier JSON local (échantillon réel, prêt pour une fixture).

Usage (sur le serveur) :
    PY=/opt/casaguide/.venv/bin/python; P=/opt/casaguide/ops/osrm_probe.py
    # Un vrai ferry : Adeje (Tenerife) → San Sebastián de La Gomera
    sudo -u casaguide $PY $P --origin 28.0880,-16.7290 \\
        --dest "28.0916,-17.1133:San Sebastián de La Gomera" --route --save /tmp/adeje.json
    # Seminyak (Bali) → Banyuwangi (Java)
    sudo -u casaguide $PY $P --origin -8.6913,115.1682 \\
        --dest "-8.2192,114.3691:Banyuwangi" --route --save /tmp/seminyak.json
    # Toutes les fiches d'un guide (jeton du lien /g/…), à pied :
    sudo -u casaguide $PY $P --token <guide_token> --profile walk
    # Les aéroports candidats d'un point (liste courte de la règle, positions OurAirports) :
    sudo -u casaguide $PY $P --origin 36.206,-6.0334 --airports --route
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import OrderedDict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                       # ops/ (import opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))    # backend/ (import enrich.*)
import opsenv  # noqa: E402

BATCH = 50          # destinations par table (le service public plafonne les coordonnées)


# ── Règles PURES (testées) ───────────────────────────────────────────────────

def parse_point(text: str) -> tuple[float, float, str | None]:
    """« lat,lon » ou « lat,lon:libellé » → (lat, lon, libellé)."""
    coords, _sep, label = text.partition(":")
    lat_s, lon_s = (x.strip() for x in coords.split(","))
    lat, lon = float(lat_s), float(lon_s)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"coordonnées hors bornes : {text!r} (attendu « lat,lon »)")
    return lat, lon, (label.strip() or None)


def table_path(origin: tuple[float, float], dests: list[tuple[float, float]]) -> str:
    """Chemin /table (lon,lat ; l'origine en premier), comme `distance._osrm_table`."""
    return "/table/v1/driving/" + ";".join(f"{lon},{lat}" for lat, lon in [origin, *dests])


TABLE_PARAMS = {"sources": "0", "annotations": "duration,distance"}
ROUTE_PARAMS = {"overview": "false", "steps": "true"}


def read_table(data: dict, n: int, limit: float) -> tuple[float | None, list[dict]]:
    """(rabattement de l'origine, une ligne par destination) d'une réponse /table.
    Ligne : `snap_m` (None si le service ne le dit pas), `dur_min`, `dist_km`, `verdict`
    (« ok », « INJOIGNABLE » au-delà de `limit`, « ? » sans rabattement ; 0 = contrôle
    éteint → « ok »)."""
    def wp_dist(w):
        d = w.get("distance") if isinstance(w, dict) else None
        return float(d) if isinstance(d, (int, float)) and not isinstance(d, bool) else None
    srcs = data.get("sources") or []
    origin_snap = wp_dist(srcs[0]) if srcs else None
    dests = data.get("destinations") or []
    dur = (data.get("durations") or [[None] * (n + 1)])[0][1:]
    dist = (data.get("distances") or [[None] * (n + 1)])[0][1:]
    rows = []
    for i in range(n):
        snap = wp_dist(dests[i + 1]) if len(dests) == n + 1 else None
        if limit and limit > 0 and origin_snap is not None and origin_snap > limit:
            verdict = "INJOIGNABLE (origine)"
        elif snap is None:
            verdict = "?"
        elif limit and limit > 0 and snap > limit:
            verdict = "INJOIGNABLE"
        else:
            verdict = "ok"
        d, t = (dist[i] if i < len(dist) else None), (dur[i] if i < len(dur) else None)
        rows.append({"snap_m": None if snap is None else round(snap),
                     "dur_min": None if t is None else round(t / 60.0, 1),
                     "dist_km": None if d is None else round(d / 1000.0, 1),
                     "verdict": verdict})
    return origin_snap, rows


def route_modes(data: dict) -> OrderedDict | None:
    """Kilomètres par mode d'un itinéraire /route (dans l'ordre de première apparition) ;
    None si le service refuse (`code` ≠ Ok) ou ne dit pas le mode d'une étape."""
    if data.get("code") != "Ok" or not data.get("routes"):
        return None
    out: OrderedDict = OrderedDict()
    for leg in data["routes"][0].get("legs") or []:
        for st in leg.get("steps") or []:
            m = st.get("mode")
            if not isinstance(m, str):
                return None
            out[m] = out.get(m, 0.0) + float(st.get("distance") or 0.0) / 1000.0
    return OrderedDict((k, round(v, 1)) for k, v in out.items())


def fmt_row(label: str, row: dict, modes=None, route_code=None) -> str:
    def f(v, unit):
        return "—" if v is None else f"{v:g} {unit}"
    line = (f"  {label[:42]:<42} rabattu {f(row['snap_m'], 'm'):>10}  {row['verdict']:<11}"
            f"  {f(row['dur_min'], 'min'):>10}  {f(row['dist_km'], 'km'):>9}")
    if modes is not None:
        line += "  modes : " + ", ".join(f"{k} {v:g} km" for k, v in modes.items())
    elif route_code is not None:
        line += f"  itinéraire : {route_code}"
    return line


# ── Destinations ─────────────────────────────────────────────────────────────

def guide_points(conn, token: str) -> tuple[tuple[float, float], list[tuple]]:
    """Point du logement et fiches (non rejetées, avec emplacement) d'un guide. LECTURE."""
    token = token.strip().rsplit("/", 1)[-1].rsplit("-", 1)[-1]   # lien /g/slug-jeton
    prop = conn.execute(
        "SELECT id, ST_Y(geom) AS lat, ST_X(geom) AS lon FROM properties "
        "WHERE guide_token = %s", (token,)).fetchone()
    if prop is None or prop["lat"] is None:
        raise SystemExit(f"Aucun guide positionné pour le jeton {token[:8]}…")
    rows = conn.execute(
        "SELECT name, category_code, ST_Y(geom) AS lat, ST_X(geom) AS lon FROM pois "
        "WHERE property_id = %s AND status <> 'rejected' "
        "AND COALESCE(has_location, TRUE) ORDER BY category_code, name",
        (prop["id"],)).fetchall()
    return ((prop["lat"], prop["lon"]),
            [(r["lat"], r["lon"], f"{r['category_code']} · {r['name']}") for r in rows])


def airport_points(origin) -> list[tuple]:
    from enrich import airports as A
    return [(a.lat, a.lon, f"{a.iata} · {a.name}")
            for a in A.shortlist(origin, A.load_airports())]


# ── Réseau ───────────────────────────────────────────────────────────────────

def probe(client, base: str, origin, dests, *, limit: float, route: bool,
          delay: float, ua: str, out=print) -> dict:
    """Interroge le service et imprime le tableau. Rend les réponses brutes."""
    raw: dict = {"base": base, "origin": list(origin), "tables": [], "routes": []}
    headers = {"User-Agent": ua}
    first = True
    for start in range(0, len(dests), BATCH):
        chunk = dests[start:start + BATCH]
        if not first:
            time.sleep(delay)
        first = False
        url = base + table_path(origin, [(d[0], d[1]) for d in chunk])
        resp = client.get(url, params=TABLE_PARAMS, headers=headers, timeout=30)
        try:
            data = resp.json()
        except ValueError:
            data = {"code": f"HTTP {resp.status_code}", "body": resp.text[:300]}
        raw["tables"].append({"request": url, "params": TABLE_PARAMS,
                              "status": resp.status_code, "response": data})
        if data.get("code") != "Ok":
            out(f"  table refusée : HTTP {resp.status_code} {data.get('code')} "
                f"{data.get('message') or ''}".rstrip())
            continue
        origin_snap, rows = read_table(data, len(chunk), limit)
        if start == 0:
            out(f"Origine {origin[0]},{origin[1]} — rabattue de "
                f"{'—' if origin_snap is None else round(origin_snap)} m"
                + ("  ⚠ AU-DELÀ DU SEUIL : aucun temps fiable"
                   if limit and origin_snap is not None and origin_snap > limit else ""))
        for (lat, lon, label), row in zip(chunk, rows):
            modes = code = None
            if route:
                time.sleep(delay)
                rurl = f"{base}/route/v1/driving/{origin[1]},{origin[0]};{lon},{lat}"
                r = client.get(rurl, params=ROUTE_PARAMS, headers=headers, timeout=30)
                try:
                    rdata = r.json()
                except ValueError:
                    rdata = {"code": f"HTTP {r.status_code}"}
                raw["routes"].append({"label": label, "request": rurl,
                                      "params": ROUTE_PARAMS, "status": r.status_code,
                                      "response": rdata})
                modes = route_modes(rdata)
                code = rdata.get("code") if modes is None else None
            out(fmt_row(label or f"{lat},{lon}", row, modes, code))
    return raw


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--origin", help="point de départ « lat,lon »")
    ap.add_argument("--dest", action="append", default=[],
                    help="destination « lat,lon[:libellé] » (répétable)")
    ap.add_argument("--token", help="jeton d'un guide : son point et ses fiches (lecture)")
    ap.add_argument("--airports", action="store_true",
                    help="ajoute la liste courte des aéroports candidats (positions "
                         "OurAirports, pas l'aérogare OSM)")
    ap.add_argument("--profile", choices=("drive", "walk"), default="drive")
    ap.add_argument("--route", action="store_true",
                    help="itinéraire détaillé par destination : modes (ferry…)")
    ap.add_argument("--save", help="fichier JSON où écrire les réponses brutes")
    ap.add_argument("--env-file", default=None, help="backend/.env à charger")
    ap.add_argument("--dsn", default=None, help="DSN PostgreSQL (défaut : CASAGUIDE_DB)")
    args = ap.parse_args(argv)
    opsenv.load_env(args.env_file)

    import httpx
    from enrich.settings import settings

    dests = [parse_point(d) for d in args.dest]
    origin = None
    if args.origin:
        lat, lon, _ = parse_point(args.origin)
        origin = (lat, lon)
    if args.token:
        import psycopg
        from psycopg.rows import dict_row
        dsn = args.dsn or os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            g_origin, g_dests = guide_points(conn, args.token)
            conn.rollback()
        origin = origin or g_origin
        dests += g_dests
    if origin is None:
        ap.error("--origin ou --token requis")
    if args.airports:
        dests += airport_points(origin)
    if not dests:
        ap.error("aucune destination (--dest, --token ou --airports)")

    base = settings.osrm_drive_url if args.profile == "drive" else settings.osrm_walk_url
    limit = settings.osrm_max_snap_m
    print(f"Service : {base} ({args.profile}) — seuil de rabattement : "
          f"{'éteint' if not limit else f'{limit:g} m'} — {len(dests)} destination(s)")
    with httpx.Client() as client:
        raw = probe(client, base, origin, dests, limit=limit, route=args.route,
                    delay=max(settings.politeness_delay_s, 1.0), ua=settings.user_agent)
    if args.save:
        raw["probed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        Path(args.save).write_text(json.dumps(raw, ensure_ascii=False, indent=1) + "\n",
                                   encoding="utf-8")
        print(f"Réponses brutes écrites : {args.save}")


if __name__ == "__main__":
    main()
