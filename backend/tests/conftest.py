"""Fixtures partagées de la suite backend.

Overture (V2-52) est un flux réseau sortant (DuckDB/S3) → DÉSACTIVÉ par défaut dans
toute la suite (doctrine « aucun réseau requis »). Les tests qui l'exercent l'activent
explicitement ET injectent un fetcher factice (aucun DuckDB). Cette fixture autouse
garantit qu'aucun test hérité ne déclenche un fetch réel si le flag `.env` traîne.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/

from enrich.settings import settings  # noqa: E402


@pytest.fixture(autouse=True)
def _overture_off_by_default():
    prev = settings.overture_enabled
    settings.overture_enabled = False
    try:
        yield
    finally:
        settings.overture_enabled = prev


@pytest.fixture(autouse=True)
def _web_search_countries_isolated(tmp_path_factory):
    """V2-104 : la mémoire des pays refusés par la recherche web est un FICHIER partagé
    (`backend/var/…`) — chaque test en a un vierge, jamais celui du poste."""
    from enrich import web_location
    prev = settings.web_search_countries_file
    settings.web_search_countries_file = str(
        tmp_path_factory.mktemp("websearch") / "web_search_countries.json")
    web_location.reset_process_memory()
    try:
        yield
    finally:
        settings.web_search_countries_file = prev
        web_location.reset_process_memory()


@pytest.fixture(autouse=True)
def _nominatim_no_wait():
    """V2-79b : la file d'attente Nominatim (1 req/s, backoff sur 429) ne doit jamais
    faire dormir la suite — les tests qui l'exercent injectent leur propre horloge."""
    prev = (settings.nominatim_min_interval_s, settings.nominatim_backoff_s)
    settings.nominatim_min_interval_s, settings.nominatim_backoff_s = 0.0, 0.0
    try:
        yield
    finally:
        settings.nominatim_min_interval_s, settings.nominatim_backoff_s = prev


@pytest.fixture(autouse=True)
def _overpass_public_by_default():
    """V2-93b : une clé Overpass posée dans le `.env` local (instance payante) ne doit
    NI changer le mode des tests hérités (serveur + miroirs) NI partir vers le service
    réel. Les tests du mode à clé la posent eux-mêmes (clé sentinelle)."""
    prev = (settings.overpass_api_key, settings.overpass_url)
    settings.overpass_api_key = ""
    if "overpass.ch" in (settings.overpass_url or ""):
        settings.overpass_url = "https://overpass.kumi.systems/api/interpreter"
    try:
        yield
    finally:
        settings.overpass_api_key, settings.overpass_url = prev


@pytest.fixture(autouse=True)
def _no_real_rematch_nor_judge(monkeypatch):
    """V2-94 : une fiche OSM « disparue » déclenche la recherche d'un remplaçant
    (Overpass) et une demande ouverte appelle le juge (Claude + web). Aucun test ne
    doit partir sur le réseau : les défauts lèvent ; les tests qui exercent ces
    chemins injectent leurs propres fetcher / juge."""
    from enrich import rematch, reviews

    def _no_net(*_a, **_k):
        raise RuntimeError("réseau interdit en test (remplaçant)")

    def _no_judge(*_a, **_k):
        raise RuntimeError("réseau interdit en test (juge)")
    monkeypatch.setattr(rematch, "default_fetch", _no_net)
    monkeypatch.setattr(reviews, "_default_ask", _no_judge)


@pytest.fixture()
def open_countries():
    """V2-106 — ouvre TEMPORAIREMENT des pays du registre `guest_countries` (tests du
    parcours voyageur qui exercent un autre pays que ES/CH) ; les lignes d'avant sont
    restaurées exactement à la fin (aucun événement n'est journalisé : c'est un décor de
    test, pas un geste d'exploitation). Usage : `open_countries("JP", "ID")`."""
    import psycopg

    touched: dict[str, tuple | None] = {}

    def _open(*codes: str) -> None:
        with psycopg.connect(settings.db_dsn) as conn:
            for cc in codes:
                if cc not in touched:
                    touched[cc] = conn.execute(
                        "SELECT status, note, updated_at FROM guest_countries "
                        "WHERE country_code = %s", (cc,)).fetchone()
                conn.execute(
                    "INSERT INTO guest_countries (country_code, status) VALUES (%s, 'open')"
                    " ON CONFLICT (country_code) DO UPDATE SET status = 'open'", (cc,))
            conn.commit()

    try:
        yield _open
    finally:
        if touched:
            with psycopg.connect(settings.db_dsn) as conn:
                for cc, row in touched.items():
                    if row is None:
                        conn.execute("DELETE FROM guest_countries WHERE country_code = %s",
                                     (cc,))
                    else:
                        conn.execute(
                            "UPDATE guest_countries SET status = %s, note = %s, "
                            "updated_at = %s WHERE country_code = %s", (*row, cc))
                conn.commit()
