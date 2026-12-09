"""Scénario d'ÉQUIVALENCE V2-112b — un guide dont TOUTES les destinations OSRM sont
rabattues de MOINS de 1 000 m, joué de bout en bout (vrai `pipeline.run`, offre guide
voyageur : moisson, aéroports, distances, descriptions, juge, publication), client Claude
simulé (`tests/test_pipeline.FakeAnthropic`), base réelle.

Le faux OSRM rend la forme documentée de l'API v5 AVEC `sources[]` / `destinations[]`
(Waypoint : `hint`, `distance`, `name`, `location`) — ce que le code de V2-112b lit — et
des rabattements tous ≤ 999 m (dont un à 999,4 m, la borne).

Rend, normalisé (sans identifiants ni horodatages) : les FICHES écrites (temps, distances,
statut, méta), le JOURNAL (`steps`, durées retirées), les COÛTS (`api_costs`), les
REQUÊTES envoyées au modèle (le juge reçoit les temps de trajet) et les messages de
journal Python ≥ INFO des journaux `casaguide.*` (et `enrich.*`) (identifiants masqués).

Exécuté comme script (`python tests/v2112b_scenario.py <fichier.json>` — le pipeline
écrit sa progression sur la sortie standard), il écrit ce résultat en JSON : c'est ainsi que la référence
`fixtures/v2112b_equivalence_cab9ae3.json` a été produite, sur le code de cab9ae3 (HEAD
d'avant V2-112b). `test_osrm_snap.py` rejoue le scénario sur le code courant et compare.
Collectes web une par une (`web_parallel = 1`, leçon V2-107).
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import sys
import urllib.parse
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # backend/

LAT, LON = 37.9280, -0.7482          # Orihuela Costa (cas des tests du pipeline)
CATEGORIES = {"hospital", "supermarket", "restaurant", "airport"}
FIXED_DAY = (2026, 12, 9)

# Aérodrome OSM d'Alicante (pour que la règle des aéroports retienne une fiche).
_ALC = {"type": "way", "id": 900001, "center": {"lat": 38.2822, "lon": -0.5582},
        "tags": {"aeroway": "aerodrome", "iata": "ALC", "name": "Aeropuerto de Alicante"}}
_ALC_TERMINAL = {"type": "way", "id": 900002, "center": {"lat": 38.2856, "lon": -0.5600},
                 "tags": {"aeroway": "terminal", "name": "Terminal"}}

# Rabattements (m) servis tour à tour : tous sous le seuil, la borne 999,4 comprise.
_SNAPS = [3.1, 12.5, 999.4, 48.0, 250.7, 7.9, 610.2, 0.0]


def _table(url: str) -> dict:
    """Réponse /table OSRM v5 (`sources=0`, `annotations=duration,distance`)."""
    tail = url.split("/table/v1/driving/")[1].split("?")[0]
    pts = [tuple(float(x) for x in c.split(",")) for c in tail.split(";")]
    n = len(pts) - 1

    def wp(i, p):
        return {"hint": f"h{i}", "distance": _SNAPS[i % len(_SNAPS)], "name": "Calle",
                "location": [round(p[0], 6), round(p[1], 6)]}
    return {"code": "Ok",
            "durations": [[0.0] + [540.0 + 60 * i for i in range(n)]],
            "distances": [[0.0] + [4200.0 + 500 * i for i in range(n)]],
            "sources": [wp(0, pts[0])],
            "destinations": [wp(i, p) for i, p in enumerate(pts)]}


def handler(request: httpx.Request) -> httpx.Response:
    from tests import test_pipeline as T
    url = str(request.url)
    if "nominatim" in url:
        return httpx.Response(200, json=T.NOMINATIM)
    if "overpass" in url:
        body = urllib.parse.unquote_plus(request.read().decode())
        if '"aeroway"' in body or "aeroway" in body:
            return httpx.Response(200, json={"elements": [_ALC, _ALC_TERMINAL]})
        return httpx.Response(200, json=T._overpass_payload(body))
    if "/table/v1/" in url:
        return httpx.Response(200, json=_table(url))
    if "/route/v1/" in url:
        return httpx.Response(400, json={"code": "NoRoute",
                                         "message": "Impossible route between points"})
    return httpx.Response(404)


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record):
        if record.name.startswith(("casaguide", "enrich")):
            msg = _UUID.sub("<id>", record.getMessage())
            self.lines.append(f"{record.levelname} {record.name}: {msg}")


# Lieux FICTIFS du scénario (moisson simulée de `tests/test_pipeline.py` + ALC, et fiches
# créées par le faux Claude) : leur mémoire par lieu est oubliée avant chaque passage pour
# que descriptions et coûts ne dépendent pas des passages précédents. Rien d'autre.
_SCENARIO_REFS = ("way/111", "node/222", "node/223", "node/224", "node/333", "way/900001")
_SCENARIO_NAMES = ("Canguros Costa", "Mercadillo de La Zenia", "Mercadona", "Lidl",
                   "La Marejada", "Hospital Universitario de Torrevieja",
                   "Aeropuerto de Alicante")


def _forget_places(conn) -> None:
    where = ("country_code = 'ES' AND (ref = ANY(%s) OR (ref IS NULL AND name = ANY(%s)))")
    args = (list(_SCENARIO_REFS), list(_SCENARIO_NAMES))
    conn.execute("DELETE FROM place_memory_translations WHERE place_id IN "
                 f"(SELECT id FROM place_memory WHERE {where})", args)
    conn.execute(f"DELETE FROM place_memory WHERE {where}", args)


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def run(conn) -> dict:
    from enrich import claude_enrich, pipeline
    from enrich.settings import settings
    from tests import test_pipeline as T

    class _FixedDate(_dt.date):
        @classmethod
        def today(cls):
            return cls(*FIXED_DAY)

    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    _forget_places(conn)
    conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
    conn.execute("DELETE FROM editorial_picks WHERE country_code = 'ES'")
    conn.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'Sys')",
                 (oid, f"{oid}@test.local"))
    conn.execute(
        """INSERT INTO properties (id, owner_id, name, address_line1, city,
                                   country_code, guest_guide, geom,
                                   geocode_source, geocode_accuracy)
           VALUES (%s, %s, 'Guide — Orihuela Costa', 'Calle Ejemplo 1',
                   'Orihuela Costa', 'ES', TRUE,
                   ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'manual', 'manual')""",
        (pid, oid, LON, LAT))
    conn.commit()
    saved = (settings.web_parallel, settings.politeness_delay_s, settings.overpass_mirrors,
             claude_enrich._dt.date)
    settings.web_parallel = 1
    settings.politeness_delay_s = 0
    settings.overpass_mirrors = ()
    claude_enrich._dt.date = _FixedDate
    pipeline.distance._UNAVAILABLE.clear()
    ai = T.FakeAnthropic(reputed_places=[])
    requests: list[dict] = []
    inner = ai.messages.create

    def create(**kw):
        requests.append(json.loads(json.dumps(kw, default=str)))
        return inner(**kw)
    ai.messages.create = create
    cap = _Capture()
    root = logging.getLogger()
    prev_level = root.level
    root.addHandler(cap)
    root.setLevel(logging.INFO)
    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result = pipeline.run(pid, use_claude=True, trigger="guest",
                                  only_categories=CATEGORIES, http_client=client,
                                  anthropic_client=ai)
        jid = result["job_id"]
        steps = conn.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                             (jid,)).fetchone()["steps"]
        steps.pop("timing", None)
        for st in steps.values():
            if isinstance(st, dict):
                st.pop("duration_s", None)
        costs = [(r["operation"], r["units"], float(r["cost_cts"])) for r in conn.execute(
            "SELECT operation, units, cost_cts FROM api_costs WHERE job_id = %s "
            "ORDER BY id", (jid,))]
        pois = [dict(r) for r in conn.execute(
            "SELECT name, category_code, source, status, source_ref, walk_min, drive_min, "
            "dist_walk_m, dist_drive_m, description_md, completion_meta "
            "FROM pois WHERE property_id = %s ORDER BY category_code, name", (pid,))]
        status = conn.execute("SELECT status FROM properties WHERE id = %s",
                              (pid,)).fetchone()["status"]
        return {"pois": pois, "steps": steps, "costs": costs, "requests": requests,
                "log": cap.lines, "status": status,
                "summary": {k: result.get(k) for k in
                            ("pois", "judge_rejected", "judge_approved")}}
    finally:
        root.removeHandler(cap)
        root.setLevel(prev_level)
        (settings.web_parallel, settings.politeness_delay_s, settings.overpass_mirrors,
         claude_enrich._dt.date) = saved
        conn.rollback()
        conn.execute("DELETE FROM owners WHERE id = %s", (oid,))
        conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        conn.execute("DELETE FROM editorial_picks WHERE country_code = 'ES'")
        _forget_places(conn)
        conn.commit()


def normalized(conn) -> str:
    """Le résultat sérialisé tel que la référence le garde (comparaison à l'octet)."""
    return _UUID.sub("<id>", json.dumps(run(conn), ensure_ascii=False, indent=1,
                                        sort_keys=True, default=str))


if __name__ == "__main__":
    import psycopg
    from psycopg.rows import dict_row

    from enrich.settings import settings
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        Path(sys.argv[1]).write_text(normalized(c) + "\n", encoding="utf-8")
