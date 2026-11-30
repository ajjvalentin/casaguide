"""Aéroports UTILES au voyageur (V2-96) — `enrich/airports.py`, sans réseau.

Règle : un aéroport est utile s'il a des VOLS RÉGULIERS (OurAirports, fichier réduit
VERSIONNÉ `ops/data/airports.csv`). V2-96c : parmi les grands aéroports à ≤ 90 min de
route (la fenêtre), le plus FRÉQUENTÉ (Wikidata, `pax`) est principal, le suivant
second ; fenêtre vide ⇒ règle V2-96 (le plus proche, second si ≤ 1,3 ×). Régional ≤ 60
min ; repli 400 km ; trois au plus.

Le tableau des origines (test 1) part du VRAI fichier réduit et des temps de route
RÉELS mesurés le 30/11/2026 (OSRM public, vers l'aérogare OSM) — figés ici, pour que
le test reste sans réseau et dise ce que la source dit aujourd'hui.
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))

from enrich import airports as A, judge, overpass  # noqa: E402
from enrich.settings import settings  # noqa: E402

import airports_refresh as AR  # noqa: E402

ALL = A.load_airports()
BY = {a.iata: a for a in ALL}


# ── Ce que la source dit aujourd'hui (fixé, rapporté) ────────────────────────

def test_source_facts_sion_murcia_and_neighbours():
    """Sion (SIR) : `medium_airport`, SANS vols réguliers ⇒ écarté par la règle.
    Murcie (RMU) : `large_airport`, vols réguliers. Megève/Aoste : sans vols réguliers."""
    assert (BY["SIR"].type, BY["SIR"].scheduled) == ("medium_airport", False)
    assert (BY["RMU"].type, BY["RMU"].scheduled) == ("large_airport", True)
    assert BY["MVV"].scheduled is False and BY["AOT"].scheduled is False
    for code in ("GVA", "ALC", "DPS", "HND", "NRT", "BOD"):
        assert BY[code].type == "large_airport" and BY[code].scheduled, code
    assert "OurAirports" in A.source_header() and "extrait le" in A.source_header()
    assert "Wikidata" in A.source_header() and "CC0" in A.source_header()


def test_source_facts_passenger_counts():
    """Fréquentation (Wikidata, V2-96c) : Alicante NETTEMENT au-dessus de Murcie, Haneda
    au-dessus de Narita ; mesures de 2015 au moins (règle de lecture)."""
    assert BY["ALC"].pax > 10 * BY["RMU"].pax
    assert BY["HND"].pax > BY["NRT"].pax
    for code in ("ALC", "RMU", "GVA", "HND", "NRT", "BOD", "DPS", "CDG", "ORY"):
        assert BY[code].pax and BY[code].pax_year >= AR.PAX_MIN_YEAR, code
    large = [a for a in ALL if a.type == "large_airport" and a.scheduled]
    assert sum(1 for a in large if a.pax) > len(large) / 2


# ── 1. Le tableau des origines (vrai fichier, temps réels figés) ─────────────

# Temps de route (min) mesurés le 30/11/2026 vers l'aérogare OSM de chaque candidat.
MEASURED = {
    "Ardon": ((46.21, 7.26), {"GVA": 106.0, "TRN": 183.0, "MXP": 188.7, "BSL": 179.0,
                              "ZRH": 213.4, "LYS": 202.0, "BRN": 113.3, "NCY": 131.4,
                              "CMF": 160.5}),
    "La Zenia": ((37.93, -0.72), {"RMU": 43.9, "ALC": 50.2, "VLC": 156.2, "IBZ": 297.7,
                                  "LEI": 158.7}),
    "Seminyak": ((-8.69, 115.17), {"DPS": 10.3, "LOP": 309.4, "BWX": 173.9}),
    "Tokyo": ((35.681, 139.767), {"HND": 21.0, "NRT": 60.2, "IBR": 90.4, "FSZ": 163.5,
                                  "OIM": 682.6, "MMJ": 205.8, "MYE": 1155.4}),
    "Bégadan": ((45.36, -0.89), {"BOD": 70.8, "NTE": 278.6, "LRH": 187.3, "EGC": 156.7,
                                 "PIS": 220.4}),
}
EXPECTED = {
    # Genève à 106 min : fenêtre vide, règle V2-96 (ni Megève, ni Aoste, ni Sion).
    "Ardon": [("GVA", "principal")],
    # V2-96c : Murcie est plus proche (44 min) mais Alicante (50 min) traite ~20 M de
    # passagers contre < 1 M : Alicante principal, Murcie second.
    "La Zenia": [("ALC", "principal"), ("RMU", "second")],
    "Seminyak": [("DPS", "principal")],
    # V2-96c : Narita (60 min) est dans la fenêtre — le ratio (2,9 > 1,3) ne compte plus.
    "Tokyo": [("HND", "principal"), ("NRT", "second")],
    "Bégadan": [("BOD", "principal")],
}
# Règle V2-96 (fenêtre fermée) sur les mêmes temps : ce que les guides montraient avant.
EXPECTED_V2_96 = {**EXPECTED, "La Zenia": [("RMU", "principal"), ("ALC", "second")],
                  "Tokyo": [("HND", "principal")]}


@pytest.mark.parametrize("name", list(MEASURED))
def test_origin_table(name):
    origin, drive = MEASURED[name]
    cands = A.shortlist(origin, ALL)
    assert set(drive) == {a.iata for a in cands}, "la liste courte a changé"
    got = [(c.airport.iata, c.reason) for c in A.select_airports(origin, cands, drive)]
    assert got == EXPECTED[name]


@pytest.mark.parametrize("name", list(MEASURED))
def test_origin_table_without_any_pax_falls_back_to_drive_order(name):
    """Sans AUCUNE fréquentation connue, l'ordre retombe sur le temps de route : le
    principal est celui de V2-96 partout (La Zenia retrouve Murcie). Seule différence
    avec V2-96 : Tokyo garde Narita en second, parce qu'il est DANS la fenêtre (c'est la
    fenêtre, pas la donnée, qui remplace le ratio)."""
    origin, drive = MEASURED[name]
    cands = [replace(a, pax=None, pax_year=None) for a in A.shortlist(origin, ALL)]
    got = [(c.airport.iata, c.reason) for c in A.select_airports(origin, cands, drive)]
    assert got[0] == EXPECTED_V2_96[name][0]
    expected = {**EXPECTED_V2_96, "Tokyo": [("HND", "principal"), ("NRT", "second")]}
    assert got == expected[name]


@pytest.mark.parametrize("name", list(MEASURED))
def test_origin_table_window_closed_is_v2_96(name, monkeypatch):
    monkeypatch.setattr(settings, "airport_major_window_min", 0)
    origin, drive = MEASURED[name]
    got = [(c.airport.iata, c.reason)
           for c in A.select_airports(origin, A.shortlist(origin, ALL), drive)]
    assert got == EXPECTED_V2_96[name]


def test_ardon_sion_still_excluded():
    """Ardon : Genève seul grand aéroport (106 min ⇒ fenêtre vide) ; Sion (SIR) jamais
    retenu, même proposé à 12 min."""
    origin, drive = MEASURED["Ardon"]
    assert drive["GVA"] > settings.airport_major_window_min
    got = A.select_airports(origin, A.shortlist(origin, ALL) + [BY["SIR"]],
                            {**drive, "SIR": 12})
    assert [(c.airport.iata, c.reason) for c in got] == [("GVA", "principal")]


def test_ardon_never_megeve_aosta_or_sion_even_offered():
    origin, drive = MEASURED["Ardon"]
    offered = A.shortlist(origin, ALL) + [BY["MVV"], BY["AOT"], BY["SIR"]]
    got = {c.airport.iata for c in A.select_airports(
        origin, offered, {**drive, "MVV": 70, "AOT": 75, "SIR": 12})}
    assert got == {"GVA"}


# ── 2. Chaque règle isolément ────────────────────────────────────────────────

O = (40.0, 0.0)


def ap(iata, type_="large_airport", dlat=0.5, scheduled=True, **kw):
    """Aéroport factice à `dlat` degrés au nord de O (≈ 111 km par degré)."""
    return A.Airport(iata=iata, type=type_, scheduled=scheduled, name=iata,
                     lat=O[0] + dlat, lon=O[1], **kw)


def pick(cands, drive):
    return [(c.airport.iata, c.reason) for c in A.select_airports(O, cands, drive)]


def test_rule1_principal_is_fastest_large_within_radius():
    cands = [ap("AAA", dlat=0.5), ap("BBB", dlat=0.8), ap("FAR", dlat=3.0)]   # FAR ≈ 333 km
    # AAA à 95 min > 1,3 × 70 : pas second ; FAR (≈ 333 km) hors du rayon principal.
    assert pick(cands, {"AAA": 95, "BBB": 70, "FAR": 10}) == [("BBB", "principal")]


def test_rule1_medium_when_no_large_in_radius():
    cands = [ap("MED", "medium_airport", dlat=1.2), ap("FAR", dlat=3.0)]
    assert pick(cands, {"MED": 95, "FAR": 200}) == [("MED", "principal")]


def test_rule2_second_large_within_ratio_only():
    """Fenêtre vide (les deux au-delà de 90 min) : règle du ratio V2-96."""
    cands = [ap("AAA"), ap("BBB", dlat=0.6)]
    assert pick(cands, {"AAA": 100, "BBB": 130}) == [
        ("AAA", "principal"), ("BBB", "second")]
    assert pick(cands, {"AAA": 100, "BBB": 131}) == [("AAA", "principal")]    # 1,31 > 1,3


def test_rule3_regional_nearest_within_60_min_only():
    cands = [ap("BIG"), ap("REG", "small_airport", dlat=0.2),
             ap("MED", "medium_airport", dlat=0.3)]
    assert pick(cands, {"BIG": 90, "REG": 25, "MED": 30}) == [
        ("BIG", "principal"), ("REG", "regional")]
    # Le plus proche des régionaux est au-delà de 60 min : aucun régional (on ne descend
    # pas au suivant).
    assert pick(cands, {"BIG": 90, "REG": 61, "MED": 65}) == [("BIG", "principal")]


def test_rule3_principal_medium_not_counted_twice():
    cands = [ap("MED", "medium_airport", dlat=0.3), ap("SML", "small_airport", dlat=0.4)]
    assert pick(cands, {"MED": 30, "SML": 40}) == [("MED", "principal"), ("SML", "regional")]


def test_rule4_fallback_nearest_scheduled_within_400_km():
    cands = [ap("FAR", dlat=3.2), ap("FARTHER", "small_airport", dlat=3.4),
             ap("TOOFAR", dlat=4.0)]                 # ≈ 355, 378, 444 km
    assert pick(cands, {"FAR": 240, "FARTHER": 230, "TOOFAR": 100}) == [
        ("FARTHER", "fallback")]
    assert pick([ap("TOOFAR", dlat=4.0)], {"TOOFAR": 100}) == []


def test_rule5_at_most_three():
    cands = [ap("AAA"), ap("BBB", dlat=0.55), ap("CCC", dlat=0.6),
             ap("REG", "small_airport", dlat=0.1)]
    got = pick(cands, {"AAA": 40, "BBB": 41, "CCC": 42, "REG": 15})
    assert got == [("AAA", "principal"), ("BBB", "second"), ("REG", "regional")]
    assert len(got) <= A.MAX_AIRPORTS


def test_settings_drive_the_rule(monkeypatch):
    monkeypatch.setattr(settings, "airport_second_ratio", 1.5)
    monkeypatch.setattr(settings, "airport_regional_max_min", 20)
    cands = [ap("AAA"), ap("BBB", dlat=0.6), ap("REG", "small_airport", dlat=0.1)]
    assert pick(cands, {"AAA": 40, "BBB": 59, "REG": 25}) == [
        ("AAA", "principal"), ("BBB", "second")]


# ── 2bis. La fenêtre de fréquentation (V2-96c) ───────────────────────────────

def test_window_orders_by_pax_then_drive_time():
    cands = [ap("NEAR", dlat=0.3, pax=800_000), ap("BIG", dlat=0.4, pax=20_000_000),
             ap("MID", dlat=0.5, pax=5_000_000)]
    assert pick(cands, {"NEAR": 40, "BIG": 50, "MID": 60}) == [
        ("BIG", "principal"), ("MID", "second")]         # un seul second
    # À fréquentation égale (ou inconnue), le temps de route départage.
    same = [replace(c, pax=1_000) for c in cands]
    assert pick(same, {"NEAR": 40, "BIG": 50, "MID": 60}) == [
        ("NEAR", "principal"), ("BIG", "second")]


def test_window_unknown_pax_everywhere_is_drive_order():
    cands = [ap("AAA"), ap("BBB", dlat=0.6)]
    assert pick(cands, {"AAA": 21, "BBB": 60}) == [("AAA", "principal"), ("BBB", "second")]
    assert pick(cands, {"AAA": 60, "BBB": 21}) == [("BBB", "principal"), ("AAA", "second")]


def test_window_single_known_pax_goes_first():
    cands = [ap("UNK", dlat=0.3), ap("KNOWN", dlat=0.6, pax=1_000)]
    assert pick(cands, {"UNK": 20, "KNOWN": 80}) == [
        ("KNOWN", "principal"), ("UNK", "second")]


def test_window_excludes_large_beyond_window():
    """Un grand aéroport plus fréquenté mais hors fenêtre ne passe pas devant ; il peut
    seulement être second par la règle du ratio (ici 100 ≤ 1,3 × 80)."""
    cands = [ap("IN", dlat=0.5, pax=1_000_000), ap("OUT", dlat=0.9, pax=50_000_000)]
    assert pick(cands, {"IN": 80, "OUT": 100}) == [("IN", "principal"), ("OUT", "second")]
    assert pick(cands, {"IN": 60, "OUT": 100}) == [("IN", "principal")]   # 100 > 78


def test_window_setting_drives_the_rule(monkeypatch):
    cands = [ap("NEAR", dlat=0.3, pax=1_000), ap("BIG", dlat=0.6, pax=9_000_000)]
    drive = {"NEAR": 30, "BIG": 70}
    assert pick(cands, drive)[0] == ("BIG", "principal")
    monkeypatch.setattr(settings, "airport_major_window_min", 45)
    assert pick(cands, drive) == [("NEAR", "principal")]                # 70 > 1,3 × 30


def test_shortlist_reaches_dense_window_beyond_six_nearest():
    """Ontario (Californie) : LAX est le 7e grand aéroport à vol d'oiseau (92 km) mais à
    portée de la fenêtre — la liste courte doit le transmettre."""
    origin = (34.0764, -117.4188)
    larges = [a for a in A.shortlist(origin, ALL) if a.type == "large_airport"]
    assert "LAX" in {a.iata for a in larges}
    assert len(larges) <= A.MAX_LARGE_CANDIDATES


def test_missing_drive_time_falls_back_to_crow_estimate():
    cands = [ap("NEAR", dlat=0.3), ap("FAR", dlat=1.5)]
    assert pick(cands, {}) == [("NEAR", "principal")]


# ── 3. Sans vols réguliers : jamais retenu ───────────────────────────────────

def test_unscheduled_field_never_retained_even_alone_in_major_radius():
    """Seul aéroport du rayon principal, mais sans vols réguliers ⇒ écarté ; c'est la
    règle 4 (repli) qui s'applique, avec un aéroport à vols réguliers."""
    cands = [ap("ALT", "medium_airport", dlat=0.2, scheduled=False),
             ap("FAR", dlat=3.2)]
    assert pick(cands, {"ALT": 15, "FAR": 240}) == [("FAR", "fallback")]
    assert pick([ap("ALT", "large_airport", dlat=0.2, scheduled=False)], {"ALT": 15}) == []


def test_shortlist_only_offers_scheduled():
    origin = MEASURED["Ardon"][0]
    assert all(a.scheduled for a in A.shortlist(origin, ALL))
    assert not {"SIR", "MVV", "AOT"} & {a.iata for a in A.shortlist(origin, ALL)}


def test_category_matches_airport_requires_scheduled_service():
    gva = {"aeroway": "aerodrome", "iata": "GVA", "name": "Genève"}
    sion = {"aeroway": "aerodrome", "iata": "SIR", "name": "Sion"}
    assert overpass.category_matches("airport", gva, "CH")
    assert not overpass.category_matches("airport", sion, "CH")
    assert overpass.category_mismatch("airport", sion, "CH") == "airport_no_scheduled"
    assert overpass.category_mismatch(
        "airport", {"aeroway": "aerodrome", "name": "Aéroclub"}, "CH") == "airport_no_scheduled"
    assert overpass.category_matches("airport", {**gva, "iata": "XXX;GVA"}, "CH")


# ── 4. Militaire : toujours écarté ──────────────────────────────────────────

def test_military_always_excluded():
    cands = [ap("MIL", dlat=0.1, military=True), ap("CIV", dlat=0.9)]
    assert pick(cands, {"MIL": 5, "CIV": 80}) == [("CIV", "principal")]
    base = {"aeroway": "aerodrome", "iata": "GVA", "military": "airfield", "name": "x"}
    assert not overpass.category_matches("airport", base, "CH")
    assert overpass.category_mismatch("airport", base, "CH") == "airport_not_public"


def test_match_osm_flags_military_and_picks_terminal():
    a = ap("AAA")
    els = [{"type": "way", "id": 1, "center": {"lat": a.lat, "lon": a.lon},
            "tags": {"aeroway": "aerodrome", "iata": "AAA", "name": "A",
                     "military": "airfield"}},
           {"type": "node", "id": 2, "lat": a.lat + 0.01, "lon": a.lon,
            "tags": {"aeroway": "terminal"}}]
    (m,) = A.match_osm([a], els)
    assert m.military and m.osm["id"] == 1 and m.access == (a.lat + 0.01, a.lon)
    (n,) = A.match_osm([ap("BBB")], els)
    assert n.osm is None


def test_choose_abandons_airport_missing_from_osm_and_replays():
    with_osm = replace(ap("BBB", dlat=0.8), osm={"type": "way", "id": 2})
    final, missing = A.choose(O, [ap("AAA"), with_osm], {"AAA": 40, "BBB": 70})
    assert [(c.airport.iata, c.reason) for c in missing] == [("AAA", "principal")]
    assert [(c.airport.iata, c.reason) for c in final] == [("BBB", "principal")]


# ── 5. Le juge ne peut pas rejeter l'aéroport principal ─────────────────────

def test_judge_cannot_reject_principal_airport():
    reject = judge.Verdict("reject", 0.99, "bruit")
    principal = {"category_code": "airport",
                 "completion_meta": {"_airport": {"reason": "principal"}}}
    regional = {"category_code": "airport",
                "completion_meta": {"_airport": {"reason": "regional"}}}
    assert judge.protected_reason(principal) == "principal_airport"
    assert judge.status_for(principal, reject, 0.9) == "approved"
    assert judge.status_for(regional, reject, 0.9) == "rejected"
    assert judge.status_for({"category_code": "bar"}, reject, 0.9) == "rejected"
    assert judge.status_for(principal, judge.Verdict("keep", 0.9, ""), 0.9) == "approved"


# ── 7. ops/airports_refresh.py ───────────────────────────────────────────────

_HEAD = ('"id","ident","type","name","latitude_deg","longitude_deg","elevation_ft",'
         '"continent","iso_country","iso_region","municipality","scheduled_service",'
         '"icao_code","iata_code","gps_code","local_code","home_link","wikipedia_link",'
         '"keywords"\n')


def _src(n: int) -> str:
    rows = [f'{i},"ID{i}","large_airport","Apt {i}",1.0,2.0,0,"EU","ES","ES-X","Town",'
            f'"yes",,"{chr(65 + i // 676 % 26)}{chr(65 + i // 26 % 26)}{chr(65 + i % 26)}"'
            f',,,,,\n' for i in range(n)]
    rows.append('99999,"NOIATA","small_airport","Sans code",1,2,0,"EU","ES","ES-X","T",'
                '"no",,,,,,,\n')
    return _HEAD + "".join(rows)


def _wd_binding(iata, pax, year, *, rank="NormalRank", part=None, qid=None, icao=None,
                prec_ok=True):
    b = {"item": {"value": f"http://www.wikidata.org/entity/{qid or 'Q' + iata}"},
         "iata": {"value": iata}, "pax": {"value": str(pax)},
         "time": {"value": f"{year}-01-01T00:00:00Z"},
         "rank": {"value": f"http://wikiba.se/ontology#{rank}"}}
    if part:
        b["part"] = {"value": f"http://www.wikidata.org/entity/{part}"}
    if icao:
        b["icao"] = {"value": icao}
    return b


def _wd(bindings) -> str:
    import json
    return json.dumps({"results": {"bindings": bindings}})


def _wd_for_src(n: int) -> str:
    """Une mesure 2024 pour chacun des `n` aéroports factices de `_src`."""
    codes = [f"{chr(65 + i // 676 % 26)}{chr(65 + i // 26 % 26)}{chr(65 + i % 26)}"
             for i in range(n)]
    return _wd([_wd_binding(c, 1000 + i, 2024) for i, c in enumerate(codes)])


def test_refresh_dry_run_writes_nothing(tmp_path, capsys):
    out = tmp_path / "airports.csv"
    rc = AR.main(["--dry-run"], fetch=lambda: _src(AR.MIN_IATA_ROWS),
                 fetch_pax=lambda: _wd_for_src(AR.MIN_IATA_ROWS), out_path=out)
    assert rc == 0 and not out.exists()
    assert "rien n'est écrit" in capsys.readouterr().out


def test_refresh_writes_reduced_file_with_date(tmp_path):
    out = tmp_path / "airports.csv"
    assert AR.main([], fetch=lambda: _src(AR.MIN_IATA_ROWS),
                   fetch_pax=lambda: _wd_for_src(AR.MIN_IATA_ROWS), out_path=out,
                   today="2026-11-30") == 0
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# OurAirports") and "extrait le 2026-11-30" in lines[0]
    assert "Wikidata (P3872, CC0)" in lines[0]
    assert lines[1] == ",".join(AR.COLUMNS)
    assert len(lines) == 2 + AR.MIN_IATA_ROWS                 # la ligne sans IATA écartée
    loaded = A.load_airports(out)
    assert len(loaded) == AR.MIN_IATA_ROWS and loaded[0].scheduled
    assert (loaded[0].pax, loaded[0].pax_year) == (1000, 2024)


def test_refresh_refuses_a_too_small_source(tmp_path, capsys):
    out = tmp_path / "airports.csv"
    out.write_text("témoin", encoding="utf-8")
    rc = AR.main([], fetch=lambda: _src(AR.MIN_IATA_ROWS - 1),
                 fetch_pax=lambda: _wd_for_src(AR.MIN_IATA_ROWS), out_path=out)
    assert rc == 2 and out.read_text(encoding="utf-8") == "témoin"
    assert "REFUS" in capsys.readouterr().err


@pytest.mark.parametrize("fetch_pax", [
    lambda: (_ for _ in ()).throw(OSError("réseau")),          # Wikidata injoignable
    lambda: '{"results": {"bindings": [',                      # réponse tronquée
    lambda: _wd_for_src(AR.MIN_PAX_ROWS - 1),                  # trop peu de mesures
])
def test_refresh_refuses_a_broken_wikidata_answer(tmp_path, capsys, fetch_pax):
    out = tmp_path / "airports.csv"
    out.write_text("témoin", encoding="utf-8")
    rc = AR.main([], fetch=lambda: _src(AR.MIN_IATA_ROWS), fetch_pax=fetch_pax,
                 out_path=out)
    assert rc == 2 and out.read_text(encoding="utf-8") == "témoin"
    assert "REFUS" in capsys.readouterr().err


def test_best_measure_reading_rules():
    """Année la plus récente ACHEVÉE et ≥ 2015 ; ordre de grandeur impossible écarté
    (et signalé) ; à année égale, le rang « preferred » d'abord."""
    absurd: list = []
    ms = [(2014, 9e6, False), (2022, 5e6, False), (2023, 2.0, False), (2026, 7e6, False)]
    assert AR.best_measure(ms, 2026, absurd) == (5_000_000, 2022)
    assert absurd == [(2023, 2.0)]
    assert AR.best_measure([(2014, 9e6, False)], 2026) is None
    assert AR.best_measure([(2022, 9e6, False), (2022, 8e6, True)], 2026) == (8_000_000, 2022)
    assert AR.best_measure([(2022, 3e8, False)], 2026) is None


def test_parse_and_attach_pax():
    """Mesure partielle (P518 ≠ « everything ») écartée ; « everything » gardée ; code
    IATA partagé par deux éléments : départagé par l'OACI, sinon laissé vide."""
    wd = AR.parse_wikidata(_wd([
        _wd_binding("AAA", 5_000_000, 2023),
        _wd_binding("AAA", 1_000_000, 2024, part="Q3427953"),         # « reste du monde »
        _wd_binding("BBB", 2_000_000, 2024, part="Q2165236"),         # « everything »
        _wd_binding("CCC", 100_000, 2024, qid="Q1", icao="LECC"),
        _wd_binding("CCC", 900_000, 2024, qid="Q2", icao="XXXX"),
        _wd_binding("DDD", 100_000, 2024, qid="Q3"),
        _wd_binding("DDD", 200_000, 2024, qid="Q4"),
    ]))
    rows = [{"iata": c, "ident": f"LE{c[:2]}", "type": "large_airport", "scheduled": "yes",
             "pax": "", "pax_year": ""} for c in ("AAA", "BBB", "CCC", "DDD", "EEE")]
    report = AR.attach_pax(rows, wd, 2026)
    got = {r["iata"]: (r["pax"], r["pax_year"]) for r in rows}
    assert got == {"AAA": ("5000000", "2023"), "BBB": ("2000000", "2024"),
                   "CCC": ("100000", "2024"), "DDD": ("", ""), "EEE": ("", "")}
    assert report["matched"] == 3 and list(report["ambiguous"]) == ["DDD"]
    assert wd["partial"] == 1
    assert AR.coverage(rows) == (3, 5)


def test_parse_wikidata_refuses_garbage():
    with pytest.raises(AR.RefusedSource):
        AR.parse_wikidata("<html>timeout</html>")


def test_load_tolerates_empty_pax_and_old_file_without_columns(tmp_path):
    new = tmp_path / "new.csv"
    new.write_text("# x\n" + ",".join(AR.COLUMNS) + "\n"
                   "AAA,large_airport,yes,A,1,2,ES,T,LEAA,,\n"
                   "BBB,large_airport,yes,B,1,2,ES,T,LEBB,123456,2024\n"
                   "CCC,large_airport,yes,C,1,2,ES,T,LECC,n/a,\n", encoding="utf-8")
    got = {a.iata: (a.pax, a.pax_year) for a in A.load_airports(new)}
    assert got == {"AAA": (None, None), "BBB": (123456, 2024), "CCC": (None, None)}
    old = tmp_path / "old.csv"
    old.write_text("# x\niata,type,scheduled,name,lat,lon,country,municipality,ident\n"
                   "AAA,large_airport,yes,A,1,2,ES,T,LEAA\n", encoding="utf-8")
    (a,) = A.load_airports(old)
    assert (a.iata, a.pax, a.pax_year) == ("AAA", None, None)


def test_versioned_file_is_the_real_extraction():
    assert len(ALL) > AR.MIN_IATA_ROWS
    assert A.csv_path().name == "airports.csv" and A.csv_path().parent.name == "data"


# ── harvest : chemin CLI sans client fourni (constat de la validation réelle) ─

def test_harvest_without_client_opens_and_closes_its_own(monkeypatch):
    """`python -m enrich.pipeline` ne passe aucun client HTTP : `harvest` doit en ouvrir
    un (et le fermer) — le premier run réel a échoué sur `None.post`."""
    import httpx
    a = ap("AAA")
    els = [{"type": "way", "id": 7, "center": {"lat": a.lat, "lon": a.lon},
            "tags": {"aeroway": "aerodrome", "iata": "AAA", "name": "Aéroport A"}}]

    def handler(req):
        if "/table/v1/" in str(req.url):
            return httpx.Response(200, json={"code": "Ok", "durations": [[0, 2400.0]],
                                             "distances": [[0, 50000.0]]})
        return httpx.Response(200, json={"elements": els})
    made = []
    real = httpx.Client

    def factory(*args, **kw):
        c = real(transport=httpx.MockTransport(handler))
        made.append(c)
        return c
    monkeypatch.setattr(httpx, "Client", factory)
    monkeypatch.setattr(settings, "politeness_delay_s", 0)
    pois, trace = A.harvest(O, None, airports_list=[a])
    assert [p["source_ref"] for p in pois] == ["way/7"]
    assert trace["chosen"][0]["reason"] == "principal"
    assert len(made) == 1 and made[0].is_closed
