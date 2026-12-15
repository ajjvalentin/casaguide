"""V2-119 — interrupteur à 0 : `prepare_guide_pois` rend les mêmes `name_pair`,
`display_name` et `clear_kind` qu'à `464f696`, à l'identique.

Le fichier de référence `fixtures/name_latin_part_off_464f696.json` a été ÉCRIT par CE
test lancé sur l'arbre de `464f696` (`DUMP_NAME_LATIN_PART_GOLDEN=1`, copie extraite du
commit). Ce module n'importe rien de V2-119 : il doit tourner tel quel sur `464f696`.
Fiches : noms à deux écritures (cas réel de Calp compris), entièrement non latins,
latins, saisie humaine, `name_latin`, aéroport, dans des pays latins, non latins et
inconnu.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from enrich import content_rules as cr

GOLDEN = Path(__file__).parent / "fixtures" / "name_latin_part_off_464f696.json"

_NAMES = [
    ("Lavanda прачечная самообслуживания", "laundry"),
    ("Laundry прачечная", "laundry"),
    ("Музей моря и соли", "museum"),
    ("Lavanda - прачечная", "laundry"),
    ("Lavanda (прачечная)", "laundry"),
    ("Кафе Café Niño", "cafe"),
    ("Bar 24 часа", "bar"),
    ("La кафе", "cafe"),
    ("Lavandaпрачечная", "laundry"),
    ("Lavanda Πλυντήριο", "laundry"),
    ("Pharmacy", "pharmacy"),
    ("Farmacia Central", "pharmacy"),
    ("みんなのぱんや", "bakery"),
]


def _pois() -> list[dict]:
    out = []
    i = 0
    for name, cat in _NAMES:
        for variant in ("plain", "human", "latin"):
            i += 1
            out.append({
                "id": f"p{i}", "name": name, "category_code": cat, "source": "osm",
                "name_local": None, "addr_local": None, "phone": None,
                "name_latin": "Lavanda Laundry" if variant == "latin" else None,
                "human_fields": ["name"] if variant == "human" else [],
                "locality": None, "source_places": []})
    out.append({"id": "a1", "name": "Διεθνής Αερολιμένας Σαντορίνης",
                "category_code": "airport", "source": "osm", "name_local": None,
                "addr_local": None, "phone": None, "name_latin": None, "human_fields": [],
                "airport_meta": {"iata": "JTR"}, "locality": None, "source_places": []})
    return out


def _snapshot() -> dict:
    os.environ.pop("CASAGUIDE_NAME_LATIN_PART", None)   # sans effet sur 464f696
    res = {}
    for cc in ("ES", "CH", "GR", "JP", None):
        shown = cr.prepare_guide_pois(copy.deepcopy(_pois()), country_code=cc,
                                      label_for=lambda p: f"<{p['category_code']}>",
                                      prop={"city": "Calp"})
        res[str(cc)] = {p["id"]: {"name": p["name"], "name_pair": list(p["name_pair"]),
                                  "display_name": p["display_name"],
                                  "clear_kind": p["clear_kind"]} for p in shown}
    return res


def test_switch_off_matches_464f696():
    snap = _snapshot()
    if os.getenv("DUMP_NAME_LATIN_PART_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(snap, ensure_ascii=False, indent=1, sort_keys=True)
                          + "\n", encoding="utf-8")
    assert snap == json.loads(GOLDEN.read_text(encoding="utf-8"))
