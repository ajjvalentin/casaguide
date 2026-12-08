"""Scénario d'ÉQUIVALENCE V2-112 — une collecte d'estancos dont la réponse tient du premier
coup, jouée de bout en bout (vrai `fetch_estancos`, vrai `_json_retry`, vraie passe
`_discover_estancos`, vrai bilan de fin de job), client Claude simulé, base réelle.

Rend, normalisé (sans identifiants ni horodatages) : les REQUÊTES envoyées au modèle
(model, max_tokens, messages, outils), le JOURNAL (`steps`, durées retirées), les COÛTS
(`api_costs`), le FAIT écrit en mémoire de secteur et les FICHES créées.

Exécuté comme script, il imprime ce résultat en JSON : c'est ainsi que la référence
`fixtures/v2112_equivalence_c38968f.json` a été produite, sur le code de c38968f (HEAD
d'avant V2-112). `test_json_truncation.py` rejoue le scénario sur le code courant et
compare à l'octet près. Plafond des collectes web à 1 (leçon V2-107).
"""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # backend/

ESTANCOS = [
    {"name": "Estanco nº 12", "place_address": "Carrer de Mallorca 12, 08029 Barcelona",
     "phone": "+34 932 00 00 12", "website": "https://estanco12.test",
     "source_url": "https://estanco12.test/contacto", "verified_on": "2026-12-08"},
    {"name": "Expendeduría nº 245", "place_address": "Carrer d'Aragó 245, 08007 Barcelona",
     "phone": "", "website": "",
     "source_url": "https://expendeduria245.test", "verified_on": "2026-12-08"},
]


def web_msg(text: str, *, stop_reason: str = "end_turn", out_tokens: int = 350,
            searches: int = 3):
    """Réponse de l'API Messages avec recherche web — surface lue par le code (SDK 0.116 :
    `content[].type/text`, `stop_reason`, `usage.input/output_tokens`,
    `usage.server_tool_use.web_search_requests`)."""
    return NS(
        stop_reason=stop_reason,
        content=[NS(type="server_tool_use", name="web_search", input={"query": "x"}),
                 NS(type="web_search_tool_result",
                    content=[NS(type="web_search_result", url="https://x", title="y")]),
                 NS(type="text", text=text)],
        usage=NS(input_tokens=1500, output_tokens=out_tokens,
                 server_tool_use=NS(web_search_requests=searches)))


class RecordingClient:
    """Client simulé : `respond(max_tokens) -> message` ; chaque requête est gardée."""

    def __init__(self, respond):
        self.requests: list[dict] = []
        outer = self

        class _M:
            def create(self, **kw):
                outer.requests.append(json.loads(json.dumps(kw, default=str)))
                return respond(kw["max_tokens"])
        self.messages = _M()


def run(conn, *, respond, label: str = "L'Eixample, Barcelona") -> dict:
    """Joue la passe estancos + le bilan de fin de job sur une fiche neuve. Rend le
    résultat normalisé ; la fiche est supprimée à la fin."""
    from enrich import db as edb, pipeline, web_location
    from enrich.settings import settings

    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
    conn.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'T')",
                 (oid, f"{oid}@test.local"))
    conn.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                                            country_code)
                    VALUES (%s, %s, 'Eixample', 'Carrer x', 'Barcelona', 'ES')""",
                 (pid, oid))
    conn.commit()
    saved = (pipeline._commune_center, pipeline._geocode_local_commerce,
             pipeline.distance.compute_distances, pipeline._label, settings.web_parallel)
    # Une position distincte par lieu (≥ 200 m d'écart : jamais « empilé »).
    positions = ((round(41.3930 + 0.002 * i, 4), round(2.1600 + 0.005 * i, 4))
                 for i in range(10_000))
    pipeline._commune_center = lambda *a, **k: (41.39, 2.16)
    pipeline._geocode_local_commerce = lambda *a, **k: (*next(positions), "Barcelona",
                                                         False)
    pipeline.distance.compute_distances = lambda *a, **k: None
    pipeline._label = lambda prop: label
    settings.web_parallel = 1
    client = RecordingClient(respond)
    try:
        jid = edb.job_start(conn, pid, "manual")
        conn.commit()
        prop = {"id": pid, "country_code": "ES", "city": "Barcelona",
                "lat": 41.3925, "lon": 2.1620, "_web_loc": web_location.JobLog()}
        summary = {"cost_cts": 0.0}
        pipeline._discover_estancos(conn, prop, client, jid, summary, None,
                                    (41.3925, 2.1620), [])
        conn.commit()
        pipeline._record_web_health(conn, prop, jid, summary)
        steps, _costs = edb.job_steps_and_costs(conn, jid)
        for st in steps.values():
            if isinstance(st, dict):
                st.pop("duration_s", None)
        costs = [(r["operation"], r["units"], float(r["cost_cts"])) for r in conn.execute(
            "SELECT operation, units, cost_cts FROM api_costs WHERE job_id = %s "
            "ORDER BY id", (jid,))]
        fact = conn.execute("SELECT content FROM area_facts WHERE country_code = 'ES' "
                            "AND fact_type = 'estancos'").fetchone()
        pois = [dict(r) for r in conn.execute(
            "SELECT name, category_code, subtype, source, status, source_ref, phone, "
            "website, address, completion_meta FROM pois WHERE property_id = %s "
            "ORDER BY name", (pid,))]
        for p in pois:   # la date de vérification par défaut est celle du jour
            for v in (p.get("completion_meta") or {}).values():
                if isinstance(v, dict):
                    v.pop("verified_on", None)
        return {"requests": client.requests, "steps": steps, "costs": costs,
                "fact": fact["content"] if fact else None, "pois": pois,
                "summary_cost": round(summary["cost_cts"], 4),
                "web_failures": summary.get("web_failures")}
    finally:
        (pipeline._commune_center, pipeline._geocode_local_commerce,
         pipeline.distance.compute_distances, pipeline._label,
         settings.web_parallel) = saved
        conn.rollback()
        conn.execute("DELETE FROM owners WHERE id = %s", (oid,))
        conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        conn.commit()


def complete_once(max_tokens: int):
    """Une réponse COMPLÈTE dès le premier essai (cas d'équivalence)."""
    return web_msg(json.dumps({"estancos": ESTANCOS}, ensure_ascii=False))


if __name__ == "__main__":
    import datetime as _dt

    import psycopg
    from psycopg.rows import dict_row

    from enrich import claude_enrich
    from enrich.settings import settings

    class _FixedDate(_dt.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 8)
    claude_enrich._dt.date = _FixedDate           # le prompt porte la date du jour
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        print(json.dumps(run(c, respond=complete_once), ensure_ascii=False, indent=1,
                         sort_keys=True, default=str))
