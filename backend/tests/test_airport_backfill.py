"""V2-96e — rattrapage des fiches d'aéroport (`ops/backfill_airport_stations.py`) :
gare, métro et pays fusionnés dans `completion_meta._airport`, UNE requête par guide,
aucun autre champ touché, dry-run sans écriture, second passage sans effet ni requête.
Overpass simulé, vrai PostGIS."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "ops"))

import backfill_airport_stations as bf  # noqa: E402
from api import repo  # noqa: E402
from enrich import airports, db  # noqa: E402

HND = airports.Airport(iata="HND", type="large_airport", scheduled=True,
                       name="Tokyo Haneda", lat=35.5523, lon=139.7798, country="JP")


def _elements():
    return [
        {"type": "way", "id": 1, "center": {"lat": 35.5523, "lon": 139.7798},
         "tags": {"aeroway": "aerodrome", "iata": "HND", "name": "Haneda"}},
        {"type": "way", "id": 2, "center": {"lat": 35.5490, "lon": 139.7850},
         "tags": {"aeroway": "terminal"}},
        {"type": "node", "id": 3, "lat": 35.5495, "lon": 139.7852,
         "tags": {"railway": "station", "station": "subway",
                  "name": "羽田空港第1・第2ターミナル",
                  "name:en": "Haneda Airport Terminal 1·2"}},
        {"type": "node", "id": 4, "lat": 35.5492, "lon": 139.7848,
         "tags": {"railway": "station", "station": "monorail", "monorail": "yes",
                  "name": "Monorail T1"}},
    ]


@pytest.fixture()
def guide():
    with db.connect() as c:
        prop = repo.create_guest_property(c, name="Guide — Ōta", city="Ōta",
                                          country_code="JP", lat=35.56, lon=139.72)
        pid = str(prop["id"])
        meta = {"_airport": {"reason": "principal", "iata": "HND", "pax": 1}}
        poi = c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source,
                                 source_ref, status, drive_min, completion_meta,
                                 human_fields)
               VALUES (%s, 'airport', 'Haneda', ST_SetSRID(ST_MakePoint(139.78, 35.55),
                       4326), 'osm', 'way/1', 'approved', 25, %s, '{name}')
               RETURNING id""", (pid, json.dumps(meta))).fetchone()
        c.commit()
    yield pid, str(poi["id"])
    with db.connect() as c:
        c.execute("DELETE FROM content_changes WHERE property_id=%s", (pid,))
        c.execute("DELETE FROM properties WHERE id=%s", (pid,))
        c.commit()


def _poi(poi_id):
    with db.connect() as c:
        return c.execute("SELECT name, drive_min, status, human_fields, completion_meta, "
                         "updated_at FROM pois WHERE id=%s", (poi_id,)).fetchone()


def _run(pid, *, dry_run, calls):
    def fetch(q):
        calls.append(q)
        return _elements()
    with db.connect() as c:
        return bf.run(c, fetch=fetch, dry_run=dry_run, property_id=pid,
                      airports_list=[HND])


def test_dry_run_reads_but_writes_nothing(guide):
    pid, poi_id = guide
    before = _poi(poi_id)
    calls: list = []
    reps = _run(pid, dry_run=True, calls=calls)
    assert len(calls) == 1
    assert reps[0]["changes"][0]["new"]["metro_station"]["name_en"] == \
        "Haneda Airport Terminal 1·2"
    assert _poi(poi_id) == before


def test_backfill_merges_station_metro_country_only_then_is_idempotent(guide):
    pid, poi_id = guide
    before = _poi(poi_id)
    calls: list = []
    reps = _run(pid, dry_run=False, calls=calls)
    assert len(calls) == 1 and reps[0]["job_id"]
    after = _poi(poi_id)
    meta = after["completion_meta"]["_airport"]
    assert meta["country"] == "JP"
    assert meta["rail_station"] is None                          # monorail écarté
    assert meta["metro_station"]["name"] == "羽田空港第1・第2ターミナル"
    assert meta["reason"] == "principal" and meta["pax"] == 1    # clés existantes gardées
    for k in ("name", "drive_min", "status", "human_fields"):
        assert after[k] == before[k], k
    with db.connect() as c:
        job = c.execute("SELECT trigger, steps FROM enrichment_jobs WHERE id=%s",
                        (reps[0]["job_id"],)).fetchone()
        assert job["trigger"] == "backfill"
        assert job["steps"]["airport_backfill"]["changes"][0]["iata"] == "HND"
        # Hors quota d'enrichissement.
        assert repo.count_jobs_current_month(c, pid) == 0

    # Second passage : aucun changement, AUCUNE requête Overpass.
    calls2: list = []
    reps2 = _run(pid, dry_run=False, calls=calls2)
    assert calls2 == [] and reps2[0]["changes"] == [] and reps2[0]["job_id"] is None
    assert _poi(poi_id)["completion_meta"] == after["completion_meta"]


def test_airport_not_found_in_osm_is_left_untouched(guide):
    pid, poi_id = guide
    before = _poi(poi_id)
    with db.connect() as c:
        reps = bf.run(c, fetch=lambda q: [], dry_run=False, property_id=pid,
                      airports_list=[HND])
    assert reps[0]["changes"] == [] and reps[0]["trace"]["not_in_osm"] == ["HND"]
    assert _poi(poi_id) == before


def test_main_refuses_without_keyed_instance(monkeypatch):
    from enrich.settings import settings
    monkeypatch.setattr(settings, "overpass_api_key", "")
    assert bf.main(["--dry-run"]) == 2
