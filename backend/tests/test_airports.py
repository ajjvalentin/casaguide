"""Aéroports UTILES au voyageur (V2-96) — `enrich/airports.py`, sans réseau.

Règle : un aéroport est utile s'il a des VOLS RÉGULIERS (OurAirports, fichier réduit
VERSIONNÉ `ops/data/airports.csv`). Principal = grand aéroport le plus proche en temps
de route ; second grand si ≤ 1,3 × ; régional ≤ 60 min ; repli 400 km ; trois au plus.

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
    "Ardon": [("GVA", "principal")],                      # ni Megève, ni Aoste, ni Sion
    # Murcie est plus proche en route (44 min) qu'Alicante (50 min) ; Alicante reste
    # retenu comme second grand aéroport (50 ≤ 1,3 × 44).
    "La Zenia": [("RMU", "principal"), ("ALC", "second")],
    "Seminyak": [("DPS", "principal")],
    # Narita à 60 min contre 21 pour Haneda : le ratio (2,9 > 1,3) ne le permet pas.
    "Tokyo": [("HND", "principal")],
    "Bégadan": [("BOD", "principal")],
}


@pytest.mark.parametrize("name", list(MEASURED))
def test_origin_table(name):
    origin, drive = MEASURED[name]
    cands = A.shortlist(origin, ALL)
    assert set(drive) == {a.iata for a in cands}, "la liste courte a changé"
    got = [(c.airport.iata, c.reason) for c in A.select_airports(origin, cands, drive)]
    assert got == EXPECTED[name]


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
    cands = [ap("AAA"), ap("BBB", dlat=0.6)]
    assert pick(cands, {"AAA": 40, "BBB": 52}) == [("AAA", "principal"), ("BBB", "second")]
    assert pick(cands, {"AAA": 40, "BBB": 53}) == [("AAA", "principal")]      # 1,325 > 1,3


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


def test_refresh_dry_run_writes_nothing(tmp_path, capsys):
    out = tmp_path / "airports.csv"
    rc = AR.main(["--dry-run"], fetch=lambda: _src(AR.MIN_IATA_ROWS), out_path=out)
    assert rc == 0 and not out.exists()
    assert "rien n'est écrit" in capsys.readouterr().out


def test_refresh_writes_reduced_file_with_date(tmp_path):
    out = tmp_path / "airports.csv"
    assert AR.main([], fetch=lambda: _src(AR.MIN_IATA_ROWS), out_path=out,
                   today="2026-11-30") == 0
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# OurAirports") and "extrait le 2026-11-30" in lines[0]
    assert lines[1] == ",".join(AR.COLUMNS)
    assert len(lines) == 2 + AR.MIN_IATA_ROWS                 # la ligne sans IATA écartée
    loaded = A.load_airports(out)
    assert len(loaded) == AR.MIN_IATA_ROWS and loaded[0].scheduled


def test_refresh_refuses_a_too_small_source(tmp_path, capsys):
    out = tmp_path / "airports.csv"
    out.write_text("témoin", encoding="utf-8")
    rc = AR.main([], fetch=lambda: _src(AR.MIN_IATA_ROWS - 1), out_path=out)
    assert rc == 2 and out.read_text(encoding="utf-8") == "témoin"
    assert "REFUS" in capsys.readouterr().err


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
