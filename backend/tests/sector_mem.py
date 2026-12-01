"""Aides de test pour la mémoire de secteur V2-97 (retrouvée par le LIEU).

Avant V2-97, les tests semaient la mémoire par `(pays, nom de commune)`. Désormais un fait
GÉOGRAPHIQUE porte un point ; un fait RÉGLEMENTAIRE, une commune normalisée. Ces aides
écrivent et relisent directement en SQL (comme le ferait la base de production).
"""
from __future__ import annotations

import json

from enrich import sector


def seed(conn, cc: str, fact_type: str, content: dict, lat: float, lon: float, *,
         admin_area: str | None = None, days_old: int = 0,
         density: int | None = None) -> str:
    """Sème un fait GÉOGRAPHIQUE au point (lat, lon), âgé de `days_old` jours."""
    row = conn.execute(
        """INSERT INTO area_facts (country_code, admin_area, fact_type, content, source,
                                   fetched_at, geom, density)
           VALUES (%s, %s, %s, %s, 'seed', now() - make_interval(days => %s),
                   ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s) RETURNING id""",
        (cc, admin_area, fact_type, json.dumps(content), days_old, lon, lat,
         density)).fetchone()
    return str(row["id"] if isinstance(row, dict) else row[0])


def seed_commune(conn, cc: str, commune: str, fact_type: str, content: dict, *,
                 days_old: int = 0) -> str:
    """Sème un fait RÉGLEMENTAIRE (référence de la commune normalisée)."""
    row = conn.execute(
        """INSERT INTO area_facts (country_code, admin_area, fact_type, content, source,
                                   fetched_at, commune_norm)
           VALUES (%s, %s, %s, %s, 'seed', now() - make_interval(days => %s), %s)
           RETURNING id""",
        (cc, commune, fact_type, json.dumps(content), days_old,
         sector.norm_place(commune))).fetchone()
    return str(row["id"] if isinstance(row, dict) else row[0])


def near(conn, cc: str, fact_type: str, lat: float, lon: float, radius_m: float = 50):
    """Contenu du fait géographique le plus proche du point (None si aucun)."""
    row = conn.execute(
        """SELECT content FROM area_facts
            WHERE country_code = %s AND fact_type = %s AND geom IS NOT NULL
              AND superseded_at IS NULL
              AND ST_DWithin(geom::geography,
                             ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)
            ORDER BY ST_Distance(geom::geography,
                                 ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography)
            LIMIT 1""",
        (cc, fact_type, lon, lat, radius_m, lon, lat)).fetchone()
    if row is None:
        return None
    return row["content"] if isinstance(row, dict) else row[0]


def count(conn, cc: str, fact_type: str) -> int:
    row = conn.execute("SELECT count(*) AS n FROM area_facts WHERE country_code = %s "
                       "AND fact_type = %s", (cc, fact_type)).fetchone()
    return int(row["n"] if isinstance(row, dict) else row[0])


def latest(conn, cc: str, fact_type: str):
    """Contenu du fait le plus récent de ce type dans le pays (None si aucun) — pour les
    tests à un seul secteur."""
    row = conn.execute(
        "SELECT content FROM area_facts WHERE country_code = %s AND fact_type = %s "
        "AND superseded_at IS NULL ORDER BY fetched_at DESC LIMIT 1",
        (cc, fact_type)).fetchone()
    if row is None:
        return None
    return row["content"] if isinstance(row, dict) else row[0]
