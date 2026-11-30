#!/usr/bin/env python3
"""Rafraîchit le fichier réduit des aéroports OurAirports (V2-96).

Source : `https://davidmegginson.github.io/ourairports-data/airports.csv` (données
OurAirports, domaine public, « sans garantie d'exactitude » — voir
`docs/aeroports.md`). Le pipeline ne lit QUE le fichier réduit versionné
`ops/data/airports.csv` : aucune génération de guide n'appelle OurAirports.

Le fichier réduit ne garde que les lignes à code IATA et les colonnes utiles
(`iata`, `type`, `scheduled`, `name`, `lat`, `lon`, `country`, `municipality`,
`ident`). Sa première ligne dit la source et la date d'extraction.

    python ops/airports_refresh.py             # télécharge, compare, écrit
    python ops/airports_refresh.py --dry-run   # télécharge, compare, n'écrit RIEN
    python ops/airports_refresh.py --source fichier.csv   # depuis un fichier local

Garde : un fichier source anormalement petit (moins de `MIN_IATA_ROWS` lignes à code
IATA) est REFUSÉ — une source cassée ne doit jamais vider la référence (code 2).
Code de sortie : 0 écrit (ou rien à écrire) ; 0 en --dry-run ; 2 refus.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import sys
from pathlib import Path

SOURCE_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
DEFAULT_OUT = Path(__file__).resolve().parent / "data" / "airports.csv"
# ~9 000 lignes à code IATA en novembre 2026 : en deçà de 5 000, la source est cassée.
MIN_IATA_ROWS = 5000
COLUMNS = ("iata", "type", "scheduled", "name", "lat", "lon", "country",
           "municipality", "ident")
HEADER_PREFIX = "# OurAirports"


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
                    "ident": r["ident"].strip()})
    if len(out) < MIN_IATA_ROWS:
        raise RefusedSource(f"source anormalement petite : {len(out)} ligne(s) à code IATA "
                            f"(minimum {MIN_IATA_ROWS})")
    out.sort(key=lambda r: (r["iata"], r["ident"]))
    return out


def render(rows: list[dict], extracted_on: str) -> str:
    buf = io.StringIO()
    buf.write(f"{HEADER_PREFIX} ({SOURCE_URL}) — domaine public, sans garantie ; "
              f"extrait le {extracted_on} ; {len(rows)} aéroports à code IATA\n")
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
                     headers={"User-Agent": "Holaguia-ops/1.0"})
    resp.raise_for_status()
    return resp.content.decode("utf-8")


def main(argv: list[str] | None = None, *, fetch=download,
         out_path: Path = DEFAULT_OUT, today: str | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="affiche le différentiel, n'écrit rien")
    ap.add_argument("--source", help="fichier airports.csv local au lieu du téléchargement")
    ap.add_argument("--out", help="fichier réduit à écrire (défaut ops/data/airports.csv)")
    args = ap.parse_args(argv)
    out = Path(args.out) if args.out else out_path
    text = (Path(args.source).read_text(encoding="utf-8") if args.source else fetch())
    try:
        rows = reduce_rows(text)
    except RefusedSource as exc:
        print(f"REFUS : {exc} — {out} inchangé.", file=sys.stderr)
        return 2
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
    out.write_text(render(rows, today or dt.date.today().isoformat()), encoding="utf-8")
    print(f"Écrit : {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
