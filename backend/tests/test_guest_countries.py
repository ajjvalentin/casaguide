"""V2-106 — Registre des pays : on ne vend que là où l'on sait livrer.

Contre le vrai PostgreSQL + l'application FastAPI, sans réseau : la passerelle Stripe, la
génération et le mailer viennent de `test_guest_pay` ; géocodage, repères et quartiers
sont remplacés par des fonctions qui ÉCHOUENT si on les appelle (« aucun appel externe »).

Couvre : `/countries` (ouverts seuls) ; refus `country_not_open` de `/geocode`,
`/neighborhoods`, `/checkout` sans appel externe ni commande ni session ; ES inchangé ;
commande payée honorée après fermeture (génération, reprise, renvoi, chien de garde) ;
copie d'un guide voisin impossible dans un pays fermé ; `ops/make_guest_guide.py` dans un
pays fermé ; demandes de pays (doublon, anti-abus) ; `ops/guest_countries.py` (à blanc /
--run journalisé) ; parcours du propriétaire inchangé.
"""
from __future__ import annotations

import io
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "ops"))

from api import guest_countries, guest_guides, repo  # noqa: E402
from api.config import settings as api_settings  # noqa: E402
from api.routers import guest_pay  # noqa: E402
from enrich import db as edb  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_guest_pay import (  # noqa: E402,F401 — fixture `pay` et outils partagés
    _CREATED_PROPS, _completed_event, _order_by_token, _recover, _set_status, _webhook,
    pay)

DUBLIN = (53.34412, -6.26722)


class _External(AssertionError):
    pass


def _no_external(*_a, **_k):
    raise _External("appel externe interdit pour un pays non ouvert")


@pytest.fixture()
def registry():
    """Pose l'état de pays le temps d'un test (`registry({"IE": "closed"})`, None =
    absent) ; lignes ET journal restaurés exactement à la fin."""
    saved: dict[str, tuple | None] = {}
    with psycopg.connect(settings.db_dsn) as conn:
        mark = conn.execute("SELECT COALESCE(max(id), 0) FROM guest_country_events"
                            ).fetchone()[0]

    def _set(states: dict[str, str | None]) -> None:
        with psycopg.connect(settings.db_dsn) as conn:
            for cc, st in states.items():
                if cc not in saved:
                    saved[cc] = conn.execute(
                        "SELECT status, note, updated_at FROM guest_countries "
                        "WHERE country_code = %s", (cc,)).fetchone()
                if st is None:
                    conn.execute("DELETE FROM guest_countries WHERE country_code = %s",
                                 (cc,))
                else:
                    conn.execute(
                        "INSERT INTO guest_countries (country_code, status) VALUES (%s, %s)"
                        " ON CONFLICT (country_code) DO UPDATE SET status = EXCLUDED.status",
                        (cc, st))
            conn.commit()

    try:
        yield _set
    finally:
        with psycopg.connect(settings.db_dsn) as conn:
            for cc, row in saved.items():
                conn.execute("DELETE FROM guest_countries WHERE country_code = %s", (cc,))
                if row is not None:
                    conn.execute("INSERT INTO guest_countries (country_code, status, note, "
                                 "updated_at) VALUES (%s, %s, %s, %s)", (cc, *row))
            conn.execute("DELETE FROM guest_country_events WHERE id > %s", (mark,))
            conn.commit()


@pytest.fixture()
def no_external(monkeypatch):
    """Géocodage, repère de départ et quartiers : tout appel échoue (et est compté)."""
    from enrich import overpass
    monkeypatch.setattr(guest_pay._geocode, "geocode", _no_external)
    monkeypatch.setattr(guest_pay._geocode, "coarse_locate", _no_external)
    monkeypatch.setattr(overpass, "nearby_neighborhoods", _no_external)


def _orders(email: str) -> int:
    with psycopg.connect(settings.db_dsn) as conn:
        return conn.execute("SELECT count(*) FROM guest_guide_orders WHERE email = %s",
                            (email,)).fetchone()[0]


# ── Lecture publique ─────────────────────────────────────────────────────────

def test_countries_lists_only_open_codes(pay, registry):
    client, _, _ = pay
    registry({"PT": "open", "IE": "validating", "GR": "closed", "IT": None})
    r = client.get("/api/guest-guides/countries")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert set(body) == {"countries"}                  # ni notes, ni états, ni dates
    codes = body["countries"]
    assert codes == sorted(codes)
    assert {"ES", "CH", "PT"} <= set(codes)
    assert not {"IE", "GR", "IT"} & set(codes)


def test_status_of_absent_country_is_closed(registry):
    registry({"IT": None})
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        assert guest_countries.status_of(conn, "IT") == "closed"
        assert guest_countries.is_open(conn, "es") is True      # casse indifférente


# ── Refus d'un pays non ouvert, AVANT tout appel externe ─────────────────────

@pytest.mark.parametrize("state", ["closed", "validating", None])
def test_closed_country_refused_everywhere_without_external_call(pay, registry,
                                                                 no_external, state):
    client, gateway, mailer = pay
    registry({"IE": state})
    body = {"city": "Dublin", "country_code": "IE"}
    for path in ("/api/guest-guides/geocode", "/api/guest-guides/neighborhoods"):
        r = client.post(path, json=body)
        assert r.status_code == 422, (path, r.text)
        assert r.json()["detail"]["code"] == "country_not_open"
    email = "ie-closed@paytest.com"
    for extra in ({"lat": DUBLIN[0], "lon": DUBLIN[1], "anchor_kind": "placed"}, {}):
        r = client.post("/api/guest-guides/checkout",
                        json={**body, "country_code": "ie", "email": email, **extra})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "country_not_open"
    assert gateway.checkout_calls == []                # aucune session de paiement
    assert _orders(email) == 0                         # aucune commande
    assert mailer.sent == []


def test_open_country_behaves_as_before(pay, monkeypatch):
    """ES (ouvert) : géocodage, quartiers et commande exactement comme au HEAD."""
    client, gateway, _ = pay
    from enrich import overpass
    calls = []
    monkeypatch.setattr(guest_pay._geocode, "geocode",
                        lambda **kw: calls.append(kw) or {"lat": 38.35, "lon": -0.48,
                                                          "accuracy": "city"})
    monkeypatch.setattr(overpass, "nearby_neighborhoods",
                        lambda lat, lon: [{"name": "Centro", "lat": lat, "lon": lon}])
    r = client.post("/api/guest-guides/geocode", json={"city": "Alicante",
                                                       "country_code": "ES"})
    assert r.status_code == 200 and r.json()["found"] is True
    r = client.post("/api/guest-guides/neighborhoods", json={"city": "Alicante",
                                                             "country_code": "ES"})
    assert r.status_code == 200 and r.json()[0]["name"] == "Centro"
    assert [c["country_code"] for c in calls] == ["ES", "ES"]
    r = client.post("/api/guest-guides/checkout", json={
        "email": "es-open@paytest.com", "city": "Alicante", "country_code": "ES",
        "lat": 38.35, "lon": -0.48, "lang": "fr"})
    assert r.status_code == 200
    assert len(gateway.checkout_calls) == 1
    assert _order_by_token(r.json()["token"])["status"] == "pending"


def test_nearby_guide_copy_cannot_serve_a_closed_country(pay, registry, no_external):
    """La copie d'un guide voisin (V2-96e) naît d'une commande ; la commande passe par
    `/checkout` → un pays fermé ne reçoit jamais de copie, même avec un guide généré
    récent à quelques mètres."""
    client, gateway, _ = pay
    registry({"IE": "closed"})
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        src = repo.create_guest_property(conn, name="Guide — Dublin", city="Dublin",
                                         country_code="IE", lat=DUBLIN[0], lon=DUBLIN[1])
        conn.execute("UPDATE properties SET status='published', guest_stage='complete' "
                     "WHERE id=%s", (src["id"],))
        conn.commit()
    _CREATED_PROPS.append(str(src["id"]))
    r = client.post("/api/guest-guides/checkout", json={
        "email": "ie-clone@paytest.com", "city": "Dublin", "country_code": "IE",
        "lat": DUBLIN[0] + 0.0002, "lon": DUBLIN[1], "lang": "fr"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "country_not_open"
    with psycopg.connect(settings.db_dsn) as conn:
        n = conn.execute("SELECT count(*) FROM properties WHERE cloned_from = %s",
                         (src["id"],)).fetchone()[0]
    assert n == 0 and gateway.checkout_calls == []


# ── Une commande payée est toujours honorée ──────────────────────────────────

def test_paid_order_honoured_after_its_country_closes(pay, registry, monkeypatch):
    """Commande payée en ES, puis ES fermé : génération (webhook), reprise, renvoi et
    chien de garde fonctionnent — aucun ne consulte le registre."""
    client, _, mailer = pay
    out = client.post("/api/guest-guides/checkout", json={
        "email": "es-closed@paytest.com", "city": "Alicante", "country_code": "ES",
        "lat": 38.35, "lon": -0.48, "lang": "fr"}).json()
    out2 = client.post("/api/guest-guides/checkout", json={
        "email": "es-closed2@paytest.com", "city": "Alicante", "country_code": "ES",
        "lat": 38.351, "lon": -0.481, "lang": "fr"}).json()
    registry({"ES": "closed"})
    # La preuve est double : ES est vraiment fermé en base, ET le registre lèverait s'il
    # était lu par la génération, la reprise, le renvoi ou le chien de garde.
    monkeypatch.setattr(guest_countries, "status_of", _no_external)
    order = _order_by_token(out["token"])
    r = _webhook(client, _completed_event("evt_g1", order["stripe_session_id"],
                                          str(order["id"])))
    assert r.status_code == 200
    assert _order_by_token(out["token"])["status"] == "done"
    # Reprise d'une commande payée en échec.
    _set_status(str(order["id"]), "failed")
    r = client.post(f"/api/guest-guides/orders/{out['token']}/retry",
                    json={"lat": 38.36, "lon": -0.49})
    assert r.status_code == 200
    assert _order_by_token(out["token"])["status"] == "done"
    # Renvoi.
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("UPDATE guest_guide_orders SET delivered_at = now() - interval "
                     "'1 hour' WHERE id=%s", (order["id"],))
        conn.commit()
    n = len(mailer.sent)
    r = client.post("/api/guest-guides/resend", json={"email": "es-closed@paytest.com"})
    assert r.status_code == 200 and len(mailer.sent) == n + 1
    # Chien de garde : commande payée figée en génération.
    _set_status(str(_order_by_token(out2["token"])["id"]), "generating",
                updated_ago_s=7200)
    assert _recover(mailer, older_than_s=2700) == 1
    assert _order_by_token(out2["token"])["status"] == "done"
    # Le suivi de commande reste servi.
    assert client.get(f"/api/guest-guides/orders/{out2['token']}").status_code == 200


def test_existing_guide_stays_readable_when_its_country_closes(pay, registry):
    client, _, _ = pay
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        prop = repo.create_guest_property(conn, name="Guide — Alicante", city="Alicante",
                                          country_code="ES", lat=38.3452, lon=-0.4810)
        edb.publish_property(conn, str(prop["id"]))
        conn.commit()
    _CREATED_PROPS.append(str(prop["id"]))
    registry({"ES": "closed"})
    tok = prop["guide_token"]
    assert client.get(f"/g/{tok}").status_code == 200
    assert client.get(f"/g/{tok}/data").status_code == 200


# ── L'exploitant génère partout ──────────────────────────────────────────────

def test_make_guest_guide_works_in_a_closed_country(registry, monkeypatch, capsys):
    """`ops/make_guest_guide.py` (essais, futur banc de qualification) génère dans un
    pays FERMÉ : la vraie `generate_guest_guide`, pipeline et traduction simulés, et un
    registre qui lèverait s'il était lu."""
    import make_guest_guide
    registry({"IE": "closed"})
    monkeypatch.setattr(guest_countries, "status_of", _no_external)
    monkeypatch.setattr(guest_guides.repo, "find_recent_guest_guide_near",
                        lambda *a, **kw: None)
    created: list[str] = []

    def _pipeline(property_id, **kw):
        created.append(property_id)
        with edb.connect() as conn:
            edb.publish_property(conn, property_id)
            conn.commit()
        return {"pois": 0}

    monkeypatch.setattr(guest_guides.pipeline, "run_with_retries", _pipeline)
    try:
        rc = make_guest_guide.main(["--city", "Dublin", "--country", "IE",
                                    "--lat", str(DUBLIN[0]), "--lon", str(DUBLIN[1]),
                                    "--no-claude", "--no-translate"])
        assert rc == 0
        assert len(created) == 1
        with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
            row = conn.execute("SELECT country_code, status, guest_guide FROM properties "
                               "WHERE id = %s", (created[0],)).fetchone()
        assert row == {"country_code": "IE", "status": "published", "guest_guide": True}
        assert "Guide voyageur généré" in capsys.readouterr().out
    finally:
        with psycopg.connect(settings.db_dsn) as conn:
            for pid in created:
                conn.execute("DELETE FROM guest_guide_generations WHERE property_id=%s",
                             (pid,))
                conn.execute("DELETE FROM properties WHERE id=%s", (pid,))
            conn.commit()


# ── Demandes de pays ─────────────────────────────────────────────────────────

@pytest.fixture()
def requests_clean():
    tag = uuid.uuid4().hex[:8]

    def purge():
        with psycopg.connect(settings.db_dsn) as conn:
            conn.execute("DELETE FROM guest_country_requests WHERE email LIKE %s "
                         "OR ip = %s", (f"%{tag}%", f"203.0.113.{int(tag[:2], 16) % 250}"))
            conn.commit()
    purge()
    try:
        yield tag, f"203.0.113.{int(tag[:2], 16) % 250}"
    finally:
        purge()


def _req_rows(tag: str) -> list[dict]:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        return conn.execute("SELECT country_code, place, email, lang FROM "
                            "guest_country_requests WHERE email ILIKE %s ORDER BY id",
                            (f"%{tag}%",)).fetchall()


def test_country_request_recorded_once_per_email_and_country(pay, requests_clean):
    client, gateway, mailer = pay
    tag, ip = requests_clean
    h = {"x-forwarded-for": ip}
    body = {"country_code": "ie", "place": "  Dublin, Temple Bar ",
            "email": f"ask-{tag}@example.com", "lang": "en"}
    for b in (body, {**body, "email": f"ASK-{tag}@Example.com", "place": "Cork"}):
        r = client.post("/api/guest-guides/country-requests", json=b, headers=h)
        assert r.status_code == 200 and r.json() == {"ok": True}
    r = client.post("/api/guest-guides/country-requests",
                    json={**body, "country_code": "GR", "place": None}, headers=h)
    assert r.status_code == 200
    assert _req_rows(tag) == [
        {"country_code": "IE", "place": "Dublin, Temple Bar",
         "email": f"ask-{tag}@example.com", "lang": "en"},
        {"country_code": "GR", "place": None, "email": f"ask-{tag}@example.com",
         "lang": "en"}]
    # Aucune commande, aucun paiement, aucun e-mail.
    assert gateway.checkout_calls == [] and mailer.sent == []
    assert _orders(f"ask-{tag}@example.com") == 0


def test_country_request_validation_and_ip_limit(pay, requests_clean, monkeypatch):
    client, _, _ = pay
    tag, ip = requests_clean
    h = {"x-forwarded-for": ip}
    ok = {"country_code": "IE", "email": f"v-{tag}@example.com"}
    for bad in ({**ok, "country_code": "IRL"}, {**ok, "country_code": "1E"},
                {**ok, "email": "pas-un-email"}, {**ok, "place": "x" * 201},
                {**ok, "lang": "x" * 9}):
        assert client.post("/api/guest-guides/country-requests", json=bad,
                           headers=h).status_code == 422, bad
    monkeypatch.setattr(api_settings, "guest_country_request_max_per_ip_per_day", 2)
    for i in range(2):
        r = client.post("/api/guest-guides/country-requests",
                        json={**ok, "email": f"n{i}-{tag}@example.com"}, headers=h)
        assert r.status_code == 200
    r = client.post("/api/guest-guides/country-requests",
                    json={**ok, "email": f"n9-{tag}@example.com"}, headers=h)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
    assert len(_req_rows(tag)) == 2


# ── ops/guest_countries.py ───────────────────────────────────────────────────

def _events(cc: str) -> list[tuple]:
    with psycopg.connect(settings.db_dsn) as conn:
        return conn.execute("SELECT old_status, new_status, reason, origin FROM "
                            "guest_country_events WHERE country_code = %s ORDER BY id",
                            (cc,)).fetchall()


def test_ops_dry_run_writes_nothing_and_run_writes_and_logs(registry):
    import guest_countries as ops_gc
    registry({"IE": None})
    before = _events("IE")
    out = io.StringIO()
    assert ops_gc.main(["--validating", "ie", "--note", "En test"], out=out) == 0
    assert "À BLANC" in out.getvalue() and "« closed » à « validating »" in out.getvalue()
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        assert guest_countries.status_of(conn, "IE") == "closed"
    assert _events("IE") == before

    out = io.StringIO()
    assert ops_gc.main(["--validating", "IE", "--note", "En test", "--run"], out=out) == 0
    assert "✔ IE" in out.getvalue()
    assert ops_gc.main(["--open", "IE", "--note", "Banc passé", "--run"],
                       out=io.StringIO()) == 0
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        row = conn.execute("SELECT status, note FROM guest_countries WHERE "
                           "country_code = 'IE'").fetchone()
    assert row == {"status": "open", "note": "Banc passé"}
    assert _events("IE")[len(before):] == [
        (None, "validating", "En test", "ops"), ("validating", "open", "Banc passé", "ops")]
    # Même état, même note : rien à faire, rien de journalisé.
    out = io.StringIO()
    assert ops_gc.main(["--open", "IE", "--run"], out=out) == 0
    assert "rien à faire" in out.getvalue() and len(_events("IE")) == len(before) + 2
    # Listing : par état, avec la note ; demandes par pays.
    out = io.StringIO()
    assert ops_gc.main([], out=out) == 0
    text = out.getvalue()
    assert "OUVERTS (vendus)" in text and "IE  depuis" in text and "Banc passé" in text
    assert "DEMANDES reçues" in text
    # Code invalide : refus, rien écrit.
    assert ops_gc.main(["--close", "IRL", "--run"], out=io.StringIO()) == 2


def test_set_status_rejects_unknown_status_and_origin():
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as conn:
        with pytest.raises(ValueError):
            guest_countries.set_status(conn, "IE", "sold", origin="ops")
        with pytest.raises(ValueError):
            guest_countries.set_status(conn, "IE", "open", origin="robot")
        conn.rollback()


# ── Parcours du propriétaire : inchangé ──────────────────────────────────────

def test_owner_path_ignores_the_registry(registry):
    """Un propriétaire crée, géocode et enrichit un logement dans un pays FERMÉ du guide
    voyageur : le registre ne concerne que l'offre voyageur."""
    from api.deps import get_enrichment_runner, get_geocoder
    from api.main import app
    registry({"IE": "closed"})
    ran: list[str] = []
    app.dependency_overrides[get_geocoder] = lambda: (
        lambda prop: {"lat": DUBLIN[0], "lon": DUBLIN[1], "accuracy": "rooftop"})
    app.dependency_overrides[get_enrichment_runner] = lambda: (
        lambda pid, trigger, job_id: ran.append(pid))
    email = f"{uuid.uuid4()}@casaguide-test.com"
    try:
        client = TestClient(app)
        r = client.post("/api/auth/register", json={"email": email,
                                                     "password": "password123",
                                                     "full_name": "Prop IE"})
        assert r.status_code == 201
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        r = client.post("/api/properties", headers=h, json={
            "name": "Dublin Flat", "address_line1": "1 Grafton Street", "city": "Dublin",
            "country_code": "IE"})
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        assert client.post(f"/api/properties/{pid}/geocode", headers=h).status_code == 200
        r = client.post(f"/api/properties/{pid}/enrich", headers=h, json={})
        assert r.status_code == 202, r.text
        assert ran == [pid]
    finally:
        app.dependency_overrides.pop(get_geocoder, None)
        app.dependency_overrides.pop(get_enrichment_runner, None)
        with psycopg.connect(settings.db_dsn) as conn:
            conn.execute("DELETE FROM owners WHERE email = %s", (email,))
            conn.commit()
