#!/usr/bin/env python3
"""Rafraîchit le fichier réduit des aéroports (OurAirports + fréquentation Wikidata).

Source : `https://davidmegginson.github.io/ourairports-data/airports.csv` (données
OurAirports, domaine public, « sans garantie d'exactitude » — voir
`docs/aeroports.md`). Le pipeline ne lit QUE le fichier réduit versionné
`ops/data/airports.csv` : aucune génération de guide n'appelle OurAirports.

Le fichier réduit ne garde que les lignes à code IATA et les colonnes utiles
(`iata`, `type`, `scheduled`, `name`, `lat`, `lon`, `country`, `municipality`,
`ident`, `pax`, `pax_year`). Sa première ligne dit les sources, leurs licences et la
date d'extraction.

Fréquentation (V2-96c) : `pax` = passagers annuels, `pax_year` = année de la mesure,
tirés de Wikidata (CC0), propriété P3872 « patronage » des éléments portant le code
IATA (P238), qualificatif P585 « point in time » à la précision ANNÉE. UNE requête
groupée au service SPARQL (jamais une par aéroport, jamais pendant une génération).
Règles de lecture (`best_measure`) :
  - mesures MENSUELLES (précision mois/jour), sans date, ou restreintes à une partie
    du trafic (P518, hors « everything ») : ignorées ;
  - année antérieure à `PAX_MIN_YEAR` (2015) ou non achevée (≥ année d'extraction) :
    ignorée ;
  - ordre de grandeur impossible (< `PAX_MIN` ou > `PAX_MAX` passagers) : ignorée, et
    listée dans la sortie ;
  - on garde l'année la plus récente ; à année égale, le rang « preferred » d'abord,
    puis la plus grande valeur ;
  - code IATA porté par plusieurs éléments Wikidata : départagé par le code OACI
    (P239 = `ident`), sinon laissé vide (ambiguïté listée).

    python ops/airports_refresh.py             # télécharge, compare, écrit
    python ops/airports_refresh.py --dry-run   # télécharge, compare, n'écrit RIEN
    python ops/airports_refresh.py --source fichier.csv   # depuis un fichier local

Garde : un fichier source anormalement petit (moins de `MIN_IATA_ROWS` lignes à code
IATA) est REFUSÉ — une source cassée ne doit jamais vider la référence (code 2). De
même pour Wikidata : requête en échec, réponse illisible, ou moins de `MIN_PAX_ROWS`
aéroports dotés d'une fréquentation ⇒ REFUS, fichier existant intact.
Code de sortie : 0 écrit (ou rien à écrire) ; 0 en --dry-run ; 2 refus.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import sys
from collections import defaultdict
from pathlib import Path

SOURCE_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
DEFAULT_OUT = Path(__file__).resolve().parent / "data" / "airports.csv"
# ~9 000 lignes à code IATA en novembre 2026 : en deçà de 5 000, la source est cassée.
MIN_IATA_ROWS = 5000
COLUMNS = ("iata", "type", "scheduled", "name", "lat", "lon", "country",
           "municipality", "ident", "pax", "pax_year")
HEADER_PREFIX = "# OurAirports"

# ── Fréquentation : Wikidata (CC0) ───────────────────────────────────────────
WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"
USER_AGENT = "Holaguia-ops/1.0 (https://holaguia.com)"
# Une seule requête : toutes les mesures ANNUELLES (précision 9) de P3872 des éléments
# à code IATA, avec rang, OACI et éventuelle restriction de périmètre (P518).
PAX_QUERY = """SELECT ?item ?iata ?icao ?pax ?time ?rank ?part WHERE {
  ?item wdt:P238 ?iata ; p:P3872 ?st .
  ?st psv:P3872 ?v ; wikibase:rank ?rank ; pqv:P585 ?tv .
  ?tv wikibase:timePrecision 9 ; wikibase:timeValue ?time .
  ?v wikibase:quantityAmount ?pax .
  OPTIONAL { ?item wdt:P239 ?icao }
  OPTIONAL { ?st pq:P518 ?part }
}"""
_WD = "http://www.wikidata.org/entity/"
_PART_EVERYTHING = _WD + "Q2165236"        # P518 = « everything » : trafic total
PAX_MIN_YEAR = 2015
# Ordre de grandeur possible d'un aéroport à vols réguliers : au-delà de 200 M (le
# premier aéroport du monde en traite ~110 M) ou en deçà de 100 passagers par an, la
# mesure est une erreur de saisie (0, 2…), pas une fréquentation.
PAX_MIN, PAX_MAX = 100, 200_000_000
# ~4 000 aéroports dotés d'une mesure en novembre 2026 : en deçà de 2 000, la réponse
# est tronquée ou la requête a changé de sens.
MIN_PAX_ROWS = 2000


class RefusedSource(RuntimeError):
    """Source rejetée (trop petite, colonnes absentes)."""


def reduce_rows(text: str) -> list[dict]:
    """Lignes réduites (code IATA seulement), triées par code. LÈVE `RefusedSource`
    si les colonnes attendues manquent ou si la source est anormalement petite. PURE."""
    reader = csv.DictReader(io.StringIO(text))
    need = {"iata_code", "type", "scheduled_service", "name", "latitude_deg",
            "longitude_deg", "iso_country", "municipality", "ident"}
    missing = need - set(reader.fieldnames or [])
    if missing:
        raise RefusedSource(f"colonnes absentes de la source : {', '.join(sorted(missing))}")
    out: list[dict] = []
    for r in reader:
        iata = (r.get("iata_code") or "").strip().upper()
        if not iata:
            continue
        out.append({"iata": iata, "type": r["type"].strip(),
                    "scheduled": "yes" if r["scheduled_service"].strip() == "yes" else "no",
                    "name": r["name"].strip(), "lat": r["latitude_deg"].strip(),
                    "lon": r["longitude_deg"].strip(), "country": r["iso_country"].strip(),
                    "municipality": (r.get("municipality") or "").strip(),
                    "ident": r["ident"].strip(), "pax": "", "pax_year": ""})
    if len(out) < MIN_IATA_ROWS:
        raise RefusedSource(f"source anormalement petite : {len(out)} ligne(s) à code IATA "
                            f"(minimum {MIN_IATA_ROWS})")
    out.sort(key=lambda r: (r["iata"], r["ident"]))
    return out


def parse_wikidata(text: str) -> dict:
    """Réponse SPARQL JSON → `{"items": {qid: {"iata": set, "icao": set,
    "measures": [(année, pax, preferred)]}}, "partial": n}`. LÈVE `RefusedSource` si la
    réponse est illisible (tronquée, HTML d'erreur). Les mesures restreintes à une
    partie du trafic (P518 ≠ « everything ») et dépréciées sont écartées ici. PURE."""
    try:
        bindings = json.loads(text)["results"]["bindings"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RefusedSource(f"réponse Wikidata illisible ({exc.__class__.__name__})") from exc
    items: dict = defaultdict(lambda: {"iata": set(), "icao": set(), "measures": []})
    partial = 0
    for b in bindings:
        try:
            qid = b["item"]["value"].rsplit("/", 1)[-1]
            it = items[qid]
            it["iata"].add(b["iata"]["value"].strip().upper())
            if "icao" in b:
                it["icao"].add(b["icao"]["value"].strip().upper())
            rank = b["rank"]["value"]
            part = (b.get("part") or {}).get("value")
            if rank.endswith("DeprecatedRank"):
                continue
            if part and part != _PART_EVERYTHING:
                partial += 1
                continue
            m = (int(b["time"]["value"].lstrip("+")[:4]), float(b["pax"]["value"]),
                 rank.endswith("PreferredRank"))
        except (KeyError, ValueError, AttributeError):
            continue
        if m not in it["measures"]:          # OACI multiples ⇒ lignes répétées
            it["measures"].append(m)
    return {"items": dict(items), "partial": partial}


def best_measure(measures: list[tuple], extraction_year: int,
                 absurd: list | None = None) -> tuple[int, int] | None:
    """La mesure retenue `(pax, année)` ou None (règles du module). PURE.
    `absurd` reçoit les mesures écartées pour ordre de grandeur impossible."""
    ok = []
    for year, pax, pref in measures:
        if year < PAX_MIN_YEAR or year >= extraction_year:
            continue
        if not PAX_MIN <= pax <= PAX_MAX:
            if absurd is not None:
                absurd.append((year, pax))
            continue
        ok.append((year, pref, pax))
    if not ok:
        return None
    year, _, pax = max(ok)
    return int(round(pax)), year


def attach_pax(rows: list[dict], wd: dict, extraction_year: int) -> dict:
    """Pose `pax`/`pax_year` sur les lignes réduites (en place) et rend le compte rendu :
    `matched`, `ambiguous` (IATA → éléments), `absurd` (IATA → mesures écartées),
    `old_only` (seules des mesures hors fenêtre d'années). PURE (hors mutation)."""
    by_iata: dict = defaultdict(list)
    for qid, it in wd["items"].items():
        for code in it["iata"]:
            by_iata[code].append(qid)
    report = {"matched": 0, "ambiguous": {}, "absurd": {}, "old_only": []}
    for r in rows:
        qids = by_iata.get(r["iata"], [])
        if len(qids) > 1:
            same = [q for q in qids if r["ident"].upper() in wd["items"][q]["icao"]]
            if len(same) != 1:
                report["ambiguous"][r["iata"]] = sorted(qids)
                continue
            qids = same
        if not qids:
            continue
        measures = wd["items"][qids[0]]["measures"]
        absurd: list = []
        got = best_measure(measures, extraction_year, absurd)
        if absurd:
            report["absurd"][r["iata"]] = sorted(absurd)
        if got is None:
            if measures and not absurd:
                report["old_only"].append(r["iata"])
            continue
        r["pax"], r["pax_year"] = str(got[0]), str(got[1])
        report["matched"] += 1
    return report


def coverage(rows: list[dict]) -> tuple[int, int]:
    """(grands aéroports à vols réguliers dotés d'un `pax`, grands à vols réguliers)."""
    large = [r for r in rows if r["type"] == "large_airport" and r["scheduled"] == "yes"]
    return sum(1 for r in large if r.get("pax")), len(large)


def render(rows: list[dict], extracted_on: str) -> str:
    buf = io.StringIO()
    n_pax = sum(1 for r in rows if r.get("pax"))
    buf.write(f"{HEADER_PREFIX} ({SOURCE_URL}) — domaine public, sans garantie ; "
              f"fréquentation : Wikidata (P3872, CC0) ; "
              f"extrait le {extracted_on} ; {len(rows)} aéroports à code IATA, "
              f"{n_pax} avec fréquentation\n")
    w = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def read_existing(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
             if not ln.startswith("#")]
    return {r["ident"]: r for r in csv.DictReader(lines)}


def diff(old: dict[str, dict], new: list[dict]) -> dict[str, list[str]]:
    """Différentiel par aéroport (clé `ident`) : ajoutés, retirés, modifiés. PURE."""
    new_by = {r["ident"]: r for r in new}
    added = sorted(f'{r["iata"]} {r["name"]}' for k, r in new_by.items() if k not in old)
    removed = sorted(f'{r["iata"]} {r["name"]}' for k, r in old.items() if k not in new_by)
    changed = []
    for k, r in new_by.items():
        o = old.get(k)
        if o is None:
            continue
        fields = [c for c in COLUMNS if (o.get(c) or "") != (r.get(c) or "")]
        if fields:
            changed.append(f'{r["iata"]} {r["name"]} : ' + ", ".join(
                f"{c} {o.get(c) or '∅'} → {r.get(c) or '∅'}" for c in fields))
    return {"added": added, "removed": removed, "changed": sorted(changed)}


def download(url: str = SOURCE_URL) -> str:
    import httpx  # noqa: PLC0415 — seul le téléchargement en a besoin
    resp = httpx.get(url, timeout=60, follow_redirects=True,
                     headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    return resp.content.decode("utf-8")


def download_pax(url: str = WIKIDATA_SPARQL_URL) -> str:
    """UNE requête SPARQL groupée (POST, ~50 Mo de JSON, ~40 s)."""
    import httpx  # noqa: PLC0415
    resp = httpx.post(url, data={"query": PAX_QUERY}, timeout=180, follow_redirects=True,
                      headers={"User-Agent": USER_AGENT,
                               "Accept": "application/sparql-results+json"})
    resp.raise_for_status()
    return resp.content.decode("utf-8")


def main(argv: list[str] | None = None, *, fetch=download, fetch_pax=download_pax,
         out_path: Path = DEFAULT_OUT, today: str | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="affiche le différentiel, n'écrit rien")
    ap.add_argument("--source", help="fichier airports.csv local au lieu du téléchargement")
    ap.add_argument("--out", help="fichier réduit à écrire (défaut ops/data/airports.csv)")
    ap.add_argument("--pax-source", help="réponse SPARQL JSON locale au lieu de la requête")
    args = ap.parse_args(argv)
    out = Path(args.out) if args.out else out_path
    text = (Path(args.source).read_text(encoding="utf-8") if args.source else fetch())
    today = today or dt.date.today().isoformat()
    try:
        rows = reduce_rows(text)
        try:
            pax_text = (Path(args.pax_source).read_text(encoding="utf-8")
                        if args.pax_source else fetch_pax())
        except Exception as exc:  # noqa: BLE001 — réseau, HTTP : même refus
            raise RefusedSource(f"Wikidata injoignable ({exc.__class__.__name__}: "
                                f"{exc})") from exc
        report = attach_pax(rows, parse_wikidata(pax_text), int(today[:4]))
        if report["matched"] < MIN_PAX_ROWS:
            raise RefusedSource(f"fréquentation anormalement rare : {report['matched']} "
                                f"aéroport(s) (minimum {MIN_PAX_ROWS})")
    except RefusedSource as exc:
        print(f"REFUS : {exc} — {out} inchangé.", file=sys.stderr)
        return 2
    have, large = coverage(rows)
    print(f"Fréquentation (Wikidata) : {report['matched']} aéroport(s) ; grands à vols "
          f"réguliers : {have}/{large} ({100 * have / max(large, 1):.1f} %).")
    for code, qids in sorted(report["ambiguous"].items()):
        print(f"  ? {code} ambigu (plusieurs éléments Wikidata : {', '.join(qids)}) : laissé vide")
    large_codes = {r["iata"] for r in rows if r["type"] == "large_airport"}
    print(f"  Mesures à l'ordre de grandeur impossible écartées : "
          f"{len(report['absurd'])} aéroport(s) (détail pour les grands seulement).")
    for code, ms in sorted(report["absurd"].items()):
        if code in large_codes:
            print(f"  ! {code} : " + ", ".join(f"{y} = {p:g}" for y, p in ms))
    d = diff(read_existing(out), rows)
    print(f"{len(rows)} aéroports à code IATA ; "
          f"{len(d['added'])} ajouté(s), {len(d['removed'])} retiré(s), "
          f"{len(d['changed'])} modifié(s).")
    for label, key in (("+", "added"), ("-", "removed"), ("~", "changed")):
        for line in d[key][:200]:
            print(f"  {label} {line}")
    if args.dry_run:
        print("--dry-run : rien n'est écrit.")
        return 0
    if not any(d.values()) and out.exists():
        print("Aucun changement : fichier conservé tel quel.")
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(rows, today), encoding="utf-8")
    print(f"Écrit : {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
