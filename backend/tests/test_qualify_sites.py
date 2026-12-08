"""V2-111 — banc de qualification : CHOIX DES TROIS LIEUX D'ESSAI.

Prouvé ici :
  1. `choose_sites` (pure) sur un jeu FIXE de mailles : trois profils (ville, station,
     village), distance minimale respectée, résultat identique d'un appel à l'autre et
     quel que soit l'ordre des mailles ; la distance est levée (et dite) dans un petit
     pays ; un pays à une seule zone donne moins de trois lieux (« non concluant ») ;
  2. ancrage = centre des hébergements de la maille, libellé = commune la plus citée ;
  3. la VRAIE requête de repérage tourne dans le VRAI DuckDB sur un petit parquet local
     au schéma Overture (aucun réseau) : le moteur refuse ce que le vrai refuse ;
  4. grille en cache : un second appel ne relit pas la source ;
  5. `--sites` : lecture, refus des entrées mal formées.
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/

from api import qualify_checks as QC  # noqa: E402
from api import qualify_rules as R  # noqa: E402
from api import qualify_sites as QS  # noqa: E402


def cell(gx, gy, lodging, outings, shops, total=None, *, lat=None, lon=None, loc=None):
    return {"gx": gx, "gy": gy, "lodging": lodging, "outings": outings, "shops": shops,
            "total": total if total is not None else lodging + outings + shops + 10,
            "lat": lat if lat is not None else (gy + 0.5) * R.SITE_CELL_DEG,
            "lon": lon if lon is not None else (gx + 0.5) * R.SITE_CELL_DEG,
            "localities": [[loc or f"L{gx}_{gy}", lodging]]}


# Un pays fictif : une capitale (beaucoup de sorties), une station balnéaire (beaucoup
# d'hébergements, peu de commerces), deux villages, et du bruit.
CAPITAL = cell(60, 800, lodging=900, outings=5000, shops=6000, loc="Capitale")
SUBURB = cell(61, 800, lodging=200, outings=4000, shops=3000, loc="Banlieue")  # 4 km
RESORT_NEAR = cell(62, 801, lodging=300, outings=40, shops=5, loc="Trop-Près")  # ~10 km
RESORT = cell(100, 760, lodging=280, outings=60, shops=12, loc="Plage")
VILLAGE = cell(20, 840, lodging=22, outings=4, shops=2, loc="Hameau")
VILLAGE_NEAR = cell(101, 760, lodging=25, outings=2, shops=1, loc="Près-Plage")
NOISE = [cell(10 + i, 700 + i, lodging=2, outings=1, shops=30) for i in range(20)]
CELLS = [CAPITAL, SUBURB, RESORT_NEAR, RESORT, VILLAGE, VILLAGE_NEAR, *NOISE]


def test_three_profiles_chosen_by_the_data():
    out = QS.choose_sites(CELLS)
    got = [(s["profile"], s["label"]) for s in out["sites"]]
    assert got == [("city", "Capitale"), ("resort", "Plage"), ("village", "Hameau")]
    assert out["notes"] == []
    # La station la mieux classée (« Trop-Près ») est écartée pour la distance — le
    # pourquoi le dit ; le village le mieux fourni (« Près-Plage ») aussi.
    resort, village = out["sites"][1], out["sites"][2]
    assert "trop proches" in resort["why"]["text"]
    assert "trop proches" in village["why"]["text"]
    assert resort["why"]["figures"]["hébergements"] == 280


def test_minimum_distance_between_the_three():
    sites = QS.choose_sites(CELLS)["sites"]
    for a in sites:
        for b in sites:
            if a is not b:
                assert QS.distance_km((a["lat"], a["lon"]), (b["lat"], b["lon"])) \
                    >= R.SITE_MIN_DISTANCE_KM
    assert all(s["nearest_other_km"] >= R.SITE_MIN_DISTANCE_KM for s in sites)


def test_deterministic_whatever_the_order():
    first = QS.choose_sites(CELLS)
    for seed in range(5):
        shuffled = CELLS[:]
        random.Random(seed).shuffle(shuffled)
        assert QS.choose_sites(shuffled) == first


def test_ties_broken_by_cell_coordinates():
    a = cell(0, 0, lodging=40, outings=100, shops=10, loc="A")
    b = cell(900, 900, lodging=40, outings=100, shops=10, loc="B")
    assert QS.choose_sites([b, a])["sites"][0]["label"] == "A"
    assert QS.choose_sites([a, b])["sites"][0]["label"] == "A"


def test_anchor_is_the_lodging_centre_not_the_cell_centre():
    c = cell(5, 5, lodging=500, outings=900, shops=100, lat=0.2711, lon=0.2633,
             loc="Centre-Hébergements")
    s = QS.choose_sites([c])["sites"][0]
    assert (s["lat"], s["lon"]) == (0.2711, 0.2633)
    assert s["label"] == "Centre-Hébergements"


def test_single_zone_country_is_not_conclusive():
    """Un pays à une seule zone : un seul profil trouvé, jamais un lieu inventé."""
    out = QS.choose_sites([CAPITAL])
    assert [s["profile"] for s in out["sites"]] == ["city"]
    assert any("station" in n for n in out["notes"])
    assert any("village" in n for n in out["notes"])
    assert QC.verdict([QC.GREEN] * 10, len(out["sites"])) == "non_concluant"


def test_no_data_no_site():
    out = QS.choose_sites([])
    assert out["sites"] == [] and len(out["notes"]) == 3


def test_small_country_relaxes_distance_and_says_so():
    """Trois zones admissibles à moins de 30 km les unes des autres : la contrainte est
    levée pour le profil qui ne peut pas la tenir, et c'est écrit."""
    city = cell(0, 0, lodging=100, outings=800, shops=500, loc="Ville")
    resort = cell(1, 0, lodging=90, outings=10, shops=2, loc="Station")
    village = cell(0, 1, lodging=10, outings=1, shops=1, loc="Village")
    out = QS.choose_sites([city, resort, village])
    assert [s["label"] for s in out["sites"]] == ["Ville", "Station", "Village"]
    assert out["sites"][1]["why"].get("distance_relaxed") is True
    assert any("distance minimale levée" in n for n in out["notes"])


def test_resort_score_uses_named_smoothing():
    c = cell(0, 0, lodging=100, outings=0, shops=0)
    assert QS.resort_score(c) == round(100 / R.RESORT_SHOP_SMOOTHING, 3)


# ── --sites ──────────────────────────────────────────────────────────────────

def test_parse_sites_arg():
    s = QS.parse_sites_arg("46.2,7.36,Sion; 46.02,7.75,Zermatt, VS ;46.29,7.13,Ovronnaz")
    assert [(x["profile"], x["label"]) for x in s] == [
        ("city", "Sion"), ("resort", "Zermatt, VS"), ("village", "Ovronnaz")]
    assert s[0]["why"]["imposed"] is True


@pytest.mark.parametrize("bad", ["", "46.2,7.3", "x,7,Y", "95,7,Nord",
                                 "1,1,a;2,2,b;3,3,c;4,4,d"])
def test_parse_sites_arg_refuses(bad):
    with pytest.raises(ValueError):
        QS.parse_sites_arg(bad)


# ── Repérage : la vraie requête dans le vrai DuckDB (aucun réseau) ───────────

duckdb = pytest.importorskip("duckdb")


def _overture_like(tmp_path: Path) -> tuple[str, str]:
    """Deux petits parquets au schéma Overture (places, divisions)."""
    con = duckdb.connect()
    places = tmp_path / "places.parquet"
    divisions = tmp_path / "divisions.parquet"
    rows = []

    def add(x, y, root, locality, country="ES"):
        rows.append(f"""({{'xmin': {x}::DOUBLE, 'xmax': {x}::DOUBLE,
               'ymin': {y}::DOUBLE, 'ymax': {y}::DOUBLE}},
            {{'primary': '{root}_x', 'hierarchy': ['{root}', '{root}_x'],
              'alternates': []}},
            [{{'freeform': NULL, 'locality': '{locality}', 'postcode': NULL,
               'region': NULL, 'country': '{country}'}}])""")
    for i in range(40):                       # ville : 40 hôtels, 200 restaurants
        add(2.17 + i * 1e-4, 41.38, "lodging", "Barna")
    for i in range(200):
        add(2.171, 41.381, "food_and_drink", "Barna")
    for i in range(50):
        add(2.172, 41.382, "shopping", "Barna")
    for i in range(35):                       # station : 35 hébergements, 1 commerce
        add(0.07 + i * 1e-4, 38.67, "lodging", "Playa" if i < 30 else "Otra")
    add(0.071, 38.671, "shopping", "Playa")
    for i in range(8):                        # village
        add(-6.02, 36.22, "lodging", "Pueblo")
    add(-1.0, 40.0, "lodging", "Fuera", country="PT")   # autre pays : exclu
    con.execute(f"""COPY (SELECT * FROM (VALUES {','.join(rows)})
                         AS t(bbox, taxonomy, addresses)) TO '{places}' (FORMAT PARQUET)""")
    con.execute(f"""COPY (SELECT * FROM (VALUES
        ({{'xmin': -18.0, 'xmax': 4.3, 'ymin': 27.6, 'ymax': 43.8}}, 'country', 'ES', TRUE),
        ({{'xmin': -19.0, 'xmax': 5.0, 'ymin': 27.0, 'ymax': 44.5}}, 'country', 'ES', FALSE),
        ({{'xmin': -9.5, 'xmax': -6.2, 'ymin': 36.9, 'ymax': 42.2}}, 'country', 'PT', TRUE))
        AS t(bbox, subtype, country, is_land)) TO '{divisions}' (FORMAT PARQUET)""")
    con.close()
    return str(places), str(divisions)


def test_scan_country_real_duckdb_on_local_parquet(tmp_path):
    places, divisions = _overture_like(tmp_path)
    grid = QS.scan_country("es", "2026-11-18.0", connect=duckdb.connect,
                           places_source=places, divisions_source=divisions)
    assert grid["country"] == "ES" and grid["bbox"] == [-18.0, 27.6, 4.3, 43.8]
    assert grid["lodging"] == 40 + 35 + 8            # le lieu portugais est exclu
    by_loc = {c["localities"][0][0]: c for c in grid["cells"] if c["localities"]}
    assert by_loc["Barna"]["outings"] == 200 and by_loc["Barna"]["shops"] == 50
    assert by_loc["Playa"]["localities"][:2] == [["Playa", 30], ["Otra", 5]]
    # Centre des hébergements, pas centre de maille.
    assert by_loc["Playa"]["lon"] == pytest.approx(0.07 + 17 * 1e-4, abs=1e-4)
    assert grid["scan"]["seconds"] >= 0 and grid["scan"]["peak_rss_mb"] > 0
    out = QS.choose_sites(grid["cells"])
    assert [(s["profile"], s["label"]) for s in out["sites"]] == [
        ("city", "Barna"), ("resort", "Playa"), ("village", "Pueblo")]


def test_scan_country_unknown_country_raises(tmp_path):
    places, divisions = _overture_like(tmp_path)
    with pytest.raises(QS.ScanError):
        QS.scan_country("FR", "2026-11-18.0", connect=duckdb.connect,
                        places_source=places, divisions_source=divisions)
    with pytest.raises(QS.ScanError):
        QS.scan_country("E1", "2026-11-18.0", connect=duckdb.connect)


def test_grid_sql_is_refused_on_a_schema_without_taxonomy(tmp_path):
    """Un parquet d'ancien schéma (sans `taxonomy`) : DuckDB refuse la requête, comme le
    ferait la vraie source — jamais une grille vide silencieuse."""
    p = tmp_path / "old.parquet"
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT {{'xmin': 1.0, 'xmax': 1.0, 'ymin': 1.0, 'ymax': 1.0}}
                         AS bbox) TO '{p}' (FORMAT PARQUET)""")
    with pytest.raises(duckdb.Error):
        con.execute(QS.grid_sql("ES", "r", (0, 0, 2, 2), 0.05, str(p))).fetchall()
    con.close()


def test_grid_cache_second_call_reads_no_source(tmp_path, monkeypatch):
    calls = []

    def fake_scan(cc, release, *, connect, cell):
        calls.append(cc)
        return {"country": cc, "release": release, "cell_deg": cell, "bbox": [0, 0, 1, 1],
                "cells": [CAPITAL], "places": 1, "lodging": 1, "scan": {"seconds": 1}}
    monkeypatch.setattr(QS, "scan_country", fake_scan)
    a = QS.load_or_scan("ES", "2026-11-18.0", cache_dir=tmp_path, connect=None)
    b = QS.load_or_scan("ES", "2026-11-18.0", cache_dir=tmp_path, connect=None)
    assert calls == ["ES"] and a["from_cache"] is False and b["from_cache"] is True
    assert a["cells"] == b["cells"]
    QS.load_or_scan("ES", "2026-11-18.0", cache_dir=tmp_path, connect=None, rescan=True)
    assert calls == ["ES", "ES"]
    # Autre release : autre grille (le choix est déterministe PAR release).
    QS.load_or_scan("ES", "2026-12-16.0", cache_dir=tmp_path, connect=None)
    assert calls == ["ES", "ES", "ES"]


def test_scan_warnings_named_thresholds():
    assert QS.scan_warnings({"seconds": R.SCAN_MAX_SECONDS - 1, "peak_rss_mb": 10}) == []
    w = QS.scan_warnings({"seconds": R.SCAN_MAX_SECONDS + 1,
                          "peak_rss_mb": R.SCAN_MAX_MEMORY_MB + 1})
    assert len(w) == 2
