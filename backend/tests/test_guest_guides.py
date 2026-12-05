"""Offre « Guide Voyageur » (V2-54) — couche données : fiches guest, cache de
proximité, anti-abus, exclusion des listings/quotas. Contre le vrai PostGIS."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/

from api import repo  # noqa: E402
from enrich.settings import settings  # noqa: E402

# Alicante, loin de toute fiche existante des autres tests.
LAT, LON = 38.3452, -0.4810


@pytest.fixture()
def conn():
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        created: list[str] = []
        yield c, created
        c.rollback()  # au cas où un test a laissé la transaction en erreur
        for pid in created:
            c.execute("DELETE FROM guest_guide_generations WHERE property_id = %s", (pid,))
            c.execute("DELETE FROM properties WHERE id = %s", (pid,))
        c.execute("DELETE FROM guest_guide_generations WHERE email = %s",
                  ("abuse@test.local",))
        c.commit()


def _make_guest(c, created, *, lat=LAT, lon=LON, publish=True) -> dict:
    prop = repo.create_guest_property(
        c, name="Guide — Alicante", city="Alicante", country_code="ES",
        lat=lat, lon=lon)
    created.append(str(prop["id"]))
    if publish:
        # V2-102a : un guide voyageur publié par le pipeline est à l'étape `complete`.
        c.execute("UPDATE properties SET status='published', guest_stage='complete' "
                  "WHERE id=%s", (prop["id"],))
    c.commit()
    return prop


def test_create_guest_property_is_system_owned_and_flagged(conn):
    c, created = conn
    prop = _make_guest(c, created)
    assert prop["guest_guide"] is True
    assert prop["lat"] == pytest.approx(LAT) and prop["lon"] == pytest.approx(LON)
    # Possédée par l'owner système (résolu par e-mail, jamais un propriétaire réel).
    owner_id = c.execute("SELECT owner_id FROM properties WHERE id=%s",
                         (prop["id"],)).fetchone()["owner_id"]
    assert str(owner_id) == repo.guest_guide_owner_id(c)


def test_cache_resurfaces_recent_nearby_guide(conn):
    c, created = conn
    prop = _make_guest(c, created)
    # < 100 m (≈ 50 m au sud) et récent → resservi.
    hit = repo.find_recent_guest_guide_near(c, LAT - 0.0004, LON, 100, 30)
    assert hit is not None and str(hit["id"]) == str(prop["id"])
    # > 100 m (≈ 500 m) → aucun cache.
    assert repo.find_recent_guest_guide_near(c, LAT + 0.005, LON, 100, 30) is None
    # Trop vieux (> 30 j) → aucun cache, même à la même position.
    c.execute("UPDATE properties SET created_at = now() - interval '40 days' "
              "WHERE id=%s", (prop["id"],))
    c.commit()
    assert repo.find_recent_guest_guide_near(c, LAT, LON, 100, 30) is None


def test_demo_guide_is_flagged_excluded_from_cache_and_resolvable(conn):
    """V2-58 : le guide de DÉMO (guest_guide + demo) n'est JAMAIS resservi comme cache
    d'un achat réel voisin, et son token est résolu pour la vitrine."""
    c, created = conn
    c.execute("DELETE FROM properties WHERE demo")   # départ propre (déterminisme)
    c.commit()
    demo = repo.create_guest_property(c, name="Démo — La Zenia", city="La Zenia",
                                      country_code="ES", lat=LAT, lon=LON, demo=True)
    created.append(str(demo["id"]))
    c.execute("UPDATE properties SET status='published', guest_stage='complete' "
              "WHERE id=%s", (demo["id"],))
    c.commit()
    # Marquée demo en base.
    assert c.execute("SELECT demo FROM properties WHERE id=%s",
                     (demo["id"],)).fetchone()["demo"] is True
    # Exclue du cache anti-abus (une commande réelle au même point ne la reçoit jamais).
    assert repo.find_recent_guest_guide_near(c, LAT, LON, 100, 30) is None
    # Résoluble pour la vitrine.
    assert repo.get_demo_guide_token(c) == demo["guide_token"]
    # Une vraie fiche (non-demo) au même point EST, elle, resservie.
    real = _make_guest(c, created)
    hit = repo.find_recent_guest_guide_near(c, LAT, LON, 100, 30)
    assert hit is not None and str(hit["id"]) == str(real["id"])


def test_cache_never_resurfaces_a_preview(conn):
    """V2-102a : un APERÇU (génération encore en cours) n'est jamais une source de copie ;
    le même guide, une fois complet, l'est."""
    c, created = conn
    prop = _make_guest(c, created)
    c.execute("UPDATE properties SET guest_stage='preview' WHERE id=%s", (prop["id"],))
    c.commit()
    assert repo.find_recent_guest_guide_near(c, LAT, LON, 100, 30) is None
    c.execute("UPDATE properties SET guest_stage='complete' WHERE id=%s", (prop["id"],))
    c.commit()
    hit = repo.find_recent_guest_guide_near(c, LAT, LON, 100, 30)
    assert hit is not None and str(hit["id"]) == str(prop["id"])


def test_cache_ignores_unpublished_guides(conn):
    c, created = conn
    prop = _make_guest(c, created, publish=False)  # brouillon (génération en cours)
    assert repo.find_recent_guest_guide_near(c, LAT, LON, 100, 30) is None
    assert str(prop["id"]) in created  # bien créée, juste pas resservie


def test_anti_abuse_generation_counters(conn):
    c, created = conn
    assert repo.count_guest_generations(c, email="abuse@test.local") == 0
    repo.record_guest_generation(c, "abuse@test.local", "1.2.3.4", None)
    repo.record_guest_generation(c, "abuse@test.local", "1.2.3.4", None)
    c.commit()
    assert repo.count_guest_generations(c, email="abuse@test.local") == 2
    assert repo.count_guest_generations(c, ip="1.2.3.4") == 2
    # Fenêtre : rien au-delà de l'horizon demandé (0 h → aucune).
    assert repo.count_guest_generations(c, email="abuse@test.local", within_hours=0) == 0


def test_guest_guides_excluded_from_owner_listings_and_quota(conn):
    c, created = conn
    prop = _make_guest(c, created)
    sys_id = repo.guest_guide_owner_id(c)
    # L'owner système ne « voit » aucun guide voyageur dans ses listings/quota
    # (défense en profondeur — il ne se connecte jamais au back-office de toute façon).
    listed_ids = {str(p["id"]) for p in repo.list_properties(c, sys_id)}
    assert str(prop["id"]) not in listed_ids
    assert repo.count_properties(c, sys_id) == 0


# ── V2-68 pièce 1 : refus d'un ancrage imprécis (garde script ops) ────────────

def test_generate_refuses_imprecise_anchor(monkeypatch):
    """V2-68 p1 : sans point fourni, un géocodage imprécis (centroïde administratif
    « Tokyo » → accuracy 'city') fait REFUSER la génération (GuestGuideError) — jamais un
    guide creux. Garde côté script ops ET backstop du webhook. Un point (lat/lon) ne
    passe jamais par ce chemin."""
    from api import guest_guides
    monkeypatch.setattr(guest_guides.geocode, "geocode",
                        lambda **kw: {"lat": 35.6, "lon": 139.7, "accuracy": "city",
                                      "mismatch": None})
    with pytest.raises(guest_guides.GuestGuideError):
        guest_guides.generate_guest_guide(city="Tokyo", country_code="JP")


# ── V2-68c pièce 4 : dérogation de recette (--force) ──────────────────────────

def test_generate_forced_accepts_imprecise_anchor(monkeypatch):
    """V2-68c p4 : le garde de précision bloquait AUSSI l'administrateur en recette
    (adresses rurales que Nominatim ignore — « 18Bis rue du huit mai, Bégadan »).
    `allow_imprecise` (drapeau `--force` de `ops/make_guest_guide.py`) le laisse passer ;
    le tunnel et le webhook ne passent jamais ce drapeau, la garde reste entière."""
    from api import guest_guides
    monkeypatch.setattr(guest_guides.geocode, "geocode",
                        lambda **kw: {"lat": 45.3, "lon": -0.87, "accuracy": "city",
                                      "mismatch": None})
    # On s'arrête au cache de proximité : la preuve cherchée est d'avoir PASSÉ la garde.
    monkeypatch.setattr(guest_guides.repo, "find_recent_guest_guide_near",
                        lambda *a, **kw: {"id": "cached", "guide_token": "tok"})
    monkeypatch.setattr(guest_guides.repo, "record_guest_generation",
                        lambda *a, **kw: None)
    # V2-96e : le cache recopie dans une fiche propre (simulée ici).
    monkeypatch.setattr(guest_guides.repo, "clone_guest_guide",
                        lambda *a, **kw: ({"id": "copy", "guide_token": "tok2"},
                                          {"pois": 0, "duration_ms": 0.0}))
    monkeypatch.setattr(guest_guides.repo, "guest_order_quality_notes",
                        lambda *a, **kw: None)
    res = guest_guides.generate_guest_guide(city="Bégadan", country_code="FR",
                                            allow_imprecise=True)
    assert res["cached"] is True


# ── V2-96b : le point du client n'est JAMAIS re-géocodé ; l'ancrage est gardé ───

class _StopAfterCreate(Exception):
    pass


@pytest.mark.parametrize("kind", ["address", "placed", "neighborhood", None])
def test_client_point_is_stored_as_is_with_its_anchor(conn, monkeypatch, kind):
    from api import guest_guides
    c, created = conn

    def _no_geocode(**kw):
        raise AssertionError("re-géocodage interdit : le point du client fait foi")

    monkeypatch.setattr(guest_guides.geocode, "geocode", _no_geocode)
    monkeypatch.setattr(guest_guides.repo, "find_recent_guest_guide_near",
                        lambda *a, **kw: None)

    def _stop(property_id, **kw):
        created.append(property_id)
        raise _StopAfterCreate

    monkeypatch.setattr(guest_guides.pipeline, "run_with_retries", _stop)
    with pytest.raises(_StopAfterCreate):
        guest_guides.generate_guest_guide(
            city="Alicante", country_code="ES", lat=38.3461, lon=-0.4822,
            address="Calle Mayor 1", anchor_kind=kind, enforce_limits=False,
            do_translate=False, use_claude=False)
    row = c.execute("SELECT anchor_kind, geocode_accuracy, ST_Y(geom) AS lat, "
                    "ST_X(geom) AS lon FROM properties WHERE id=%s",
                    (created[-1],)).fetchone()
    assert row["anchor_kind"] == kind
    assert row["geocode_accuracy"] == "manual"
    assert (round(row["lat"], 4), round(row["lon"], 4)) == (38.3461, -0.4822)
