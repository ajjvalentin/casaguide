"""V2-113 partie C — `ops/far_web_pois.py` : compter à blanc les lieux web posés loin du
logement et les fiches empilées. Règles pures + passage réel sur une base de test, en
transaction LECTURE SEULE (toute écriture lèverait). Positions : celles RELEVÉES à La Zenia
(centroïde d'Orihuela 38.02756,-0.91310 ; point de La Zenia de Nominatim)."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT / "backend"))

import far_web_pois as F  # noqa: E402
from enrich.settings import settings  # noqa: E402

CENTROID = (38.0275575, -0.9130957)
LA_ZENIA = (37.9281222, -0.7290681)


def test_pass_of_and_approx_of():
    assert F.pass_of("claude:local:tobacco:estanco-3") == "local"
    assert F.pass_of("claude:estancos:estanco-n-12") == "estancos"
    assert F.pass_of("osm:node/1") == "-" and F.pass_of(None) == "-"
    assert F.approx_of({"_local": {"approx": True, "source_url": "x"}}) is True
    assert F.approx_of({"_estanco": {"approx": False}}) is False
    assert F.approx_of(None) is None and F.approx_of({"x": 1}) is None


def test_stack_groups_chains_and_ignores_singletons():
    a = {"lat": 38.0, "lon": -0.9}
    b = {"lat": 38.00027, "lon": -0.9}        # ~30 m de a
    c = {"lat": 38.00054, "lon": -0.9}        # ~30 m de b, ~60 m de a → même groupe
    d = {"lat": 38.01, "lon": -0.9}           # isolé
    groups = F.stack_groups([a, b, c, d])
    assert groups == [[a, b, c]]
    assert F.stack_groups([a, d]) == []


@pytest.fixture
def zenia_guide():
    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    tok = uuid.uuid4().hex
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'T')",
                     (oid, f"{oid}@test.local"))
        conn.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                                                country_code, geom, guide_token, guest_guide)
                        VALUES (%s, %s, 'Zenia V2-113', 'Calle 1', 'Orihuela', 'ES',
                                ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s, TRUE)""",
                     (pid, oid, LA_ZENIA[1], LA_ZENIA[0], tok))
        # Sept tabacs au centroïde (l'état relevé en production) + un vrai lieu proche.
        for i in range(7):
            conn.execute(
                """INSERT INTO pois (property_id, category_code, name, geom, source, status,
                                     source_ref, completion_meta)
                   VALUES (%s, 'tobacco', %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                           'claude', 'rejected', %s, '{"_local": {"approx": true}}')""",
                (pid, f"Estanco {i}", CENTROID[1], CENTROID[0], f"claude:local:tobacco:e{i}"))
        conn.execute("""INSERT INTO pois (property_id, category_code, name, geom, source,
                                          status, source_ref)
                        VALUES (%s, 'pharmacy', 'Farmacia Zenia',
                                ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'osm', 'approved',
                                'osm:node/9')""", (pid, LA_ZENIA[1] + 0.003, LA_ZENIA[0]))
        conn.commit()
    yield tok
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM owners WHERE id = %s", (oid,))
        conn.commit()


def test_report_counts_la_zenia_read_only(zenia_guide):
    lines: list[str] = []
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        tot = F.report(conn, max_m=10000, stacked=True, token=zenia_guide,
                       out=lines.append)
        conn.rollback()
    assert tot["by_category"] == {"tobacco": 7} and tot["by_pass"] == {"local": 7}
    assert tot["stack_groups"] == 1 and tot["stacked"] == 7 and tot["guides"] == 1
    text = "\n".join(lines)
    assert "[voyageur]" in text and "approx=True" in text and "[rejected]" in text
    assert "Farmacia Zenia" not in text                # proche, non empilée


def test_main_runs_in_read_only_transaction(zenia_guide, capsys):
    F.main(["--token", zenia_guide, "--stacked", "--dsn", settings.db_dsn])
    out = capsys.readouterr().out
    # V2-114 : libellé « au-delà du rayon de leur passe » et rayon appliqué affiché.
    assert "Fiches web au-delà du rayon de leur passe : 7" in out
    assert "rayon 10 km" in out and "market 25000 m" in out
    assert "1 groupe(s), 7 fiche(s)" in out


# ── V2-114 partie D : décompte corrigé ───────────────────────────────────────

def test_stack_groups_only_same_category_or_same_point():
    """Deux fiches de catégories DIFFÉRENTES à 20 m ne forment plus un groupe (une banque,
    une pharmacie, un arrêt de bus voisins) ; deux de la MÊME catégorie à 20 m, oui ; deux
    de catégories différentes au MÊME point (à 1 m), oui."""
    bank = {"lat": 38.0, "lon": -0.9, "category": "bank"}
    pharm = {"lat": 38.00018, "lon": -0.9, "category": "pharmacy"}        # ~20 m
    assert F.stack_groups([bank, pharm]) == []
    pharm2 = {"lat": 38.00036, "lon": -0.9, "category": "pharmacy"}       # ~20 m de pharm
    assert F.stack_groups([bank, pharm, pharm2]) == [[pharm, pharm2]]
    bus = {"lat": 38.0, "lon": -0.900005, "category": "bus_station"}      # ~0,4 m de bank
    assert F.stack_groups([bank, bus]) == [[bank, bus]]


def test_pass_radius_regional_for_markets():
    radii = F.pass_radii()
    assert radii["market"] == 25000 and radii["tobacco_shops"] == 30000
    assert F.pass_radius_m("market", 10000, radii) == 25000
    assert F.pass_radius_m("local", 10000, radii) == 10000


def test_market_at_15_km_inside_its_regional_radius_is_not_far(zenia_guide):
    """Un marché web à ~15 km du logement est DANS son rayon régional (25 km) : il n'est
    plus compté lointain. Un commerce de village au même point, si."""
    at = (LA_ZENIA[0] + 0.135, LA_ZENIA[1])                     # ~15 km au nord
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        pid = conn.execute("SELECT id FROM properties WHERE guide_token = %s",
                           (zenia_guide,)).fetchone()["id"]
        conn.execute("DELETE FROM pois WHERE property_id = %s", (pid,))
        for cat, ref in (("market", "claude:market:mercadillo:4"),
                         ("pharmacy", "claude:local:pharmacy:farmacia-x")):
            conn.execute("""INSERT INTO pois (property_id, category_code, name, geom, source,
                                              status, source_ref)
                            VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                                    'claude', 'suggested', %s)""",
                         (pid, cat, ref, at[1], at[0], ref))
        conn.commit()
        lines: list[str] = []
        conn.execute("SET TRANSACTION READ ONLY")
        tot = F.report(conn, max_m=10000, stacked=False, token=zenia_guide,
                       out=lines.append)
        conn.rollback()
    assert tot["by_category"] == {"pharmacy": 1} and tot["by_pass"] == {"local": 1}
    assert "(rayon 10 km)" in "\n".join(lines)
