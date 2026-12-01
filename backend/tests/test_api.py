"""Tests d'intégration de l'API FastAPI contre le vrai PostgreSQL/PostGIS.

Sur le modèle de test_pipeline.py : la base est réelle (schéma + seed chargés),
les API externes du pipeline (Nominatim, Overpass, OSRM, Claude) sont simulées.
Le reste — routers, auth JWT, chiffrement des secrets, isolation multi-tenant,
tâche de fond d'enrichissement, validation des POI, guide public — est le code
de production exécuté pour de vrai.

Couvre notamment les invariants du CLAUDE.md :
  #1  un POI arbitré n'est pas réécrit (statuts approved/edited/rejected) ;
  #4  aucun appel externe côté voyageur (le guide ne lit que la base) ;
  #5  secrets chiffrés en base, jamais exposés sur l'endpoint public.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sys
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path
from types import SimpleNamespace

# Environnement AVANT import des modules api (config/crypto lisent l'env à l'import)
os.environ.setdefault("CASAGUIDE_DB", "postgresql://localhost/casaguide")
os.environ.setdefault("CASAGUIDE_JWT_SECRET",
                      "test-secret-not-for-prod-0123456789-abcdefghij")  # ≥ 32 o
os.environ.setdefault(
    "CASAGUIDE_SECRET_KEY",
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")  # 32 o (hex)
os.environ.setdefault("CASAGUIDE_PBKDF2_ITER", "10000")  # tests plus rapides
# Racine des médias isolée pour les tests (M-12)
os.environ.setdefault("MEDIA_ROOT",
                      os.path.join(tempfile.gettempdir(), "casaguide-test-media"))

import httpx  # noqa: E402
import psycopg  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from api import billing_stripe, care, crypto, guidesend, repo  # noqa: E402
from api.config import settings as api_settings  # noqa: E402
from api.deps import (  # noqa: E402
    get_distance_computer, get_enrichment_runner, get_stripe,
    get_translation_runner)
from api.main import app  # noqa: E402
from enrich import pipeline, translate  # noqa: E402
from enrich.overpass import haversine_m  # noqa: E402
from enrich.settings import settings  # noqa: E402

PROP_LAT, PROP_LON = 37.9280, -0.7482  # Orihuela Costa

# ── Simulations réseau (reprises de test_pipeline) ───────────────────────────

NOMINATIM = [{"lat": str(PROP_LAT), "lon": str(PROP_LON),
              "type": "house", "category": "building", "place_rank": 30,
              "display_name": "Calle Ejemplo 1, Orihuela Costa"}]

OVERPASS_BY_CATEGORY = {
    "hospital": [
        {"type": "way", "id": 111, "center": {"lat": 37.9950, "lon": -0.7130},
         "tags": {"name": "Hospital Universitario de Torrevieja",
                  "phone": "+34 965 72 12 00", "amenity": "hospital"}},
    ],
    "supermarket": [
        {"type": "node", "id": 222, "lat": 37.9310, "lon": -0.7510,
         "tags": {"name": "Mercadona", "shop": "supermarket",
                  "opening_hours": "Mo-Sa 09:00-21:30"}},
        {"type": "node", "id": 223, "lat": 37.9330, "lon": -0.7550,
         "tags": {"name": "Lidl", "shop": "supermarket"}},
    ],
    "restaurant": [
        {"type": "node", "id": 333, "lat": 37.9290, "lon": -0.7470,
         "tags": {"name": "La Marejada", "amenity": "restaurant",
                  "website": "https://lamarejada.example"}},
    ],
}


def _overpass_payload(query: str) -> dict:
    # Requêtes groupées par palier de rayon : union des catégories présentes.
    elements: list[dict] = []
    for cat, sel in {"hospital": '"amenity"="hospital"',
                     "supermarket": '"shop"="supermarket"',
                     "restaurant": '"amenity"="restaurant"'}.items():
        if sel in query:
            elements.extend(OVERPASS_BY_CATEGORY[cat])
    return {"elements": elements}


def _osrm_payload(url: str) -> dict:
    n = url.split("/table/v1/driving/")[1].split("?")[0].count(";")
    return {"code": "Ok",
            "durations": [[0] + [540.0 + 60 * i for i in range(n)]],
            "distances": [[0] + [4200.0 + 500 * i for i in range(n)]]}


def _mock_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "nominatim" in url:
        return httpx.Response(200, json=NOMINATIM)
    if "overpass" in url:
        body = urllib.parse.unquote_plus(request.read().decode())
        return httpx.Response(200, json=_overpass_payload(body))
    if "/table/v1/" in url:
        return httpx.Response(200, json=_osrm_payload(url))
    return httpx.Response(404)


class FakeMessages:
    def create(self, *, model, max_tokens, messages):
        prompt = messages[0]["content"]
        if "emergency_numbers" in prompt:
            payload = {
                "emergency_numbers": {"items": [
                    {"label": "Urgences (UE)", "number": "112"},
                    {"label": "Guardia Civil", "number": "062"}],
                    "notes": "Le 112 fonctionne dans toute l'Espagne."},
                "waste_rules": {"summary": "Tri par conteneurs de couleur.",
                                "containers": [
                                    {"color_or_type": "jaune", "accepts": "emballages"}]},
                "noise_rules": {"summary": "Bruit limité la nuit.",
                                "quiet_hours": "23h00-08h00"},
            }
        else:
            payload = {"node/333": "Restaurant de poissons face à la plage."}
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(payload))],
            usage=SimpleNamespace(input_tokens=800, output_tokens=350),
        )


class FakeAnthropic:
    messages = FakeMessages()


def _test_distance_computer(origin, pois) -> None:
    """Recalcul de distances sans réseau (haversine × détour), pour M-05."""
    for p in pois:
        m = round(haversine_m(origin[0], origin[1], p["lat"], p["lon"]) * 1.3)
        p["dist_walk_m"] = m
        p["walk_min"] = max(1, round(m / 1000 / 4.8 * 60))
        p["dist_drive_m"] = m
        p["drive_min"] = max(1, round(m / 1000 / 40 * 60))


def _test_runner(property_id: str, trigger: str, job_id: str) -> None:
    """Exécuteur d'enrichissement sans réseau, injecté à la place du vrai pipeline."""
    settings.politeness_delay_s = 0
    with httpx.Client(transport=httpx.MockTransport(_mock_handler)) as c:
        pipeline.run(property_id, use_claude=True, trigger=trigger, job_id=job_id,
                     only_categories={"hospital", "supermarket", "restaurant"},
                     http_client=c, anthropic_client=FakeAnthropic())


class FakeTranslator:
    """Traducteur sans réseau (M-09) : préfixe chaque valeur par sa langue cible,
    ce qui rend la traduction observable dans les tests. Compte les appels pour
    vérifier le ciblage (re-traduction du seul périmé)."""

    def __init__(self):
        self.calls: list[dict] = []

    def translate(self, texts, *, target_lang, source_lang):
        self.calls.append(dict(texts))
        out = {k: f"[{target_lang}] {v}" for k, v in texts.items()}
        # Méta plausible (comptabilisée dans api_costs, operation='translate')
        return out, {"units": 10 * len(texts) or 1, "cost_cts": 0.05}


# Traducteur partagé par le runner de test (inspectable dans les assertions).
LAST_TRANSLATOR = FakeTranslator()


def _test_translation_runner(property_id: str, job_id: str,
                             target_langs: list) -> None:
    """Exécuteur de traduction sans réseau, injecté à la place du vrai. Reçoit
    les langues cibles déjà plafonnées par le plan (V2-05a) et les propage."""
    translate.run(property_id, job_id=job_id, target_langs=target_langs,
                  translator=LAST_TRANSLATOR)


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture()
def client():
    app.dependency_overrides[get_enrichment_runner] = lambda: _test_runner
    app.dependency_overrides[get_distance_computer] = lambda: _test_distance_computer
    app.dependency_overrides[get_translation_runner] = lambda: _test_translation_runner
    emails: list[str] = []
    c = TestClient(app)
    c.created_emails = emails  # type: ignore[attr-defined]
    yield c
    app.dependency_overrides.clear()
    with psycopg.connect(settings.db_dsn) as conn:
        for email in emails:
            conn.execute("DELETE FROM owners WHERE email = %s", (email,))
        conn.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        conn.commit()


def register(client, **over) -> dict:
    """Inscrit un propriétaire unique, renvoie {email, token, headers}."""
    email = over.pop("email", f"{uuid.uuid4()}@casaguide-test.com")
    body = {"email": email, "password": "password123", "full_name": "Prop Test"}
    body.update(over)
    r = client.post("/api/auth/register", json=body)
    assert r.status_code == 201, r.text
    client.created_emails.append(email)
    token = r.json()["access_token"]
    return {"email": email, "token": token,
            "headers": {"Authorization": f"Bearer {token}"}}


def set_owner_plan(email: str, plan_id: str) -> None:
    """Fixe le plan d'un compte de test (V2-05a) en écrivant directement en base
    (l'abonnement d'essai créé à l'inscription est un 'free'). Sert à exercer les
    quotas des offres payantes (traductions multilingues, quota d'enrichissement)."""
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute(
            """UPDATE subscriptions SET plan_id = %s, status = 'active'
               WHERE owner_id = (SELECT id FROM owners WHERE email = %s)""",
            (plan_id, email))
        conn.commit()


def make_property(client, headers, **over) -> dict:
    body = {"name": "Villa Mar Azul", "address_line1": "Calle Ejemplo 1",
            "city": "Orihuela Costa", "country_code": "ES"}
    body.update(over)
    r = client.post("/api/properties", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


# ── Auth ─────────────────────────────────────────────────────────────────────

def test_register_login_me(client):
    owner = register(client)
    # /me renvoie le profil + l'essai de 21 jours attribué à l'inscription (V2-18a)
    me = client.get("/api/auth/me", headers=owner["headers"])
    assert me.status_code == 200
    body = me.json()
    assert body["email"] == owner["email"]
    assert body["plan_id"] == "trial"
    assert body["on_trial"] is True and body["trial_expired"] is False
    assert body["trial_ends_at"] is not None
    # V2-26 : la porte « Équipe d'entretien » de la carte lit staff_access depuis
    # /me. L'essai a l'aperçu du cahier staff (features.staff_guide='preview').
    assert body["staff_access"] is True

    # Connexion avec les mêmes identifiants
    r = client.post("/api/auth/login",
                    json={"email": owner["email"], "password": "password123"})
    assert r.status_code == 200 and r.json()["access_token"]


def test_register_duplicate_and_bad_login(client):
    owner = register(client)
    dup = client.post("/api/auth/register", json={
        "email": owner["email"], "password": "password123", "full_name": "X"})
    assert dup.status_code == 409

    bad = client.post("/api/auth/login",
                      json={"email": owner["email"], "password": "wrong-pass"})
    assert bad.status_code == 401

    unknown = client.post("/api/auth/login",
                          json={"email": "nobody@casaguide-test.com",
                                "password": "whatever12"})
    assert unknown.status_code == 401


def test_requires_auth(client):
    assert client.get("/api/properties").status_code == 401
    assert client.get("/api/properties",
                      headers={"Authorization": "Bearer garbage"}).status_code == 401


# ── CRUD logements & isolation multi-tenant ──────────────────────────────────

def test_property_crud(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    assert prop["status"] == "draft"
    assert len(prop["guide_token"]) >= 32  # token secret ≥ 128 bits (hex)

    # Lecture
    got = client.get(f"/api/properties/{pid}", headers=owner["headers"])
    assert got.status_code == 200 and got.json()["name"] == "Villa Mar Azul"

    # Mise à jour partielle + placement manuel du point
    patch = client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                         json={"name": "Villa Renommée", "lat": PROP_LAT,
                               "lon": PROP_LON})
    assert patch.status_code == 200
    assert patch.json()["name"] == "Villa Renommée"
    assert patch.json()["lat"] == pytest.approx(PROP_LAT)
    assert patch.json()["geocode_source"] == "manual"

    # Liste
    lst = client.get("/api/properties", headers=owner["headers"])
    assert lst.status_code == 200 and len(lst.json()) == 1

    # Suppression
    assert client.delete(f"/api/properties/{pid}",
                         headers=owner["headers"]).status_code == 204
    assert client.get(f"/api/properties/{pid}",
                      headers=owner["headers"]).status_code == 404


def test_multitenant_isolation(client):
    alice = register(client)
    bob = register(client)
    prop = make_property(client, alice["headers"])
    pid = prop["id"]

    # Bob ne voit pas et n'atteint pas le logement d'Alice
    assert client.get("/api/properties", headers=bob["headers"]).json() == []
    assert client.get(f"/api/properties/{pid}",
                      headers=bob["headers"]).status_code == 404
    assert client.patch(f"/api/properties/{pid}", headers=bob["headers"],
                        json={"name": "Pirate"}).status_code == 404
    assert client.delete(f"/api/properties/{pid}",
                         headers=bob["headers"]).status_code == 404
    assert client.post(f"/api/properties/{pid}/enrich", headers=bob["headers"],
                       json={"trigger": "manual"}).status_code == 404


# ── Données sensibles chiffrées (invariant 5) ────────────────────────────────

def test_secrets_encrypted_and_owner_only(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]

    put = client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
                     json={"wifi_ssid": "VillaMarAzul",
                           "wifi_pass": "SuperSecret!42",
                           "keybox_code": "7391",
                           "keybox_notes": "À gauche de la porte"})
    assert put.status_code == 200

    # Le propriétaire récupère les secrets en clair
    got = client.get(f"/api/properties/{pid}/secrets", headers=owner["headers"])
    assert got.status_code == 200
    assert got.json()["wifi_pass"] == "SuperSecret!42"
    assert got.json()["keybox_code"] == "7391"

    # En base : colonnes BYTEA chiffrées, jamais le clair
    with psycopg.connect(settings.db_dsn) as conn:
        row = conn.execute(
            "SELECT wifi_pass_enc, keybox_code_enc FROM property_secrets "
            "WHERE property_id = %s", (pid,)).fetchone()
        wifi_enc = bytes(row[0])
        assert b"SuperSecret" not in wifi_enc
        assert crypto.decrypt(wifi_enc) == "SuperSecret!42"
        assert crypto.decrypt(bytes(row[1])) == "7391"

    # Un autre propriétaire ne peut pas lire les secrets
    intruder = register(client)
    assert client.get(f"/api/properties/{pid}/secrets",
                      headers=intruder["headers"]).status_code == 404


# ── Enrichissement en tâche de fond + validation des POI ─────────────────────

def _enrich_and_wait(client, headers, pid) -> None:
    r = client.post(f"/api/properties/{pid}/enrich", headers=headers,
                    json={"trigger": "initial"})
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    # Avec TestClient, la tâche de fond s'exécute avant le retour de la requête
    job = client.get(f"/api/properties/{pid}/jobs/{job_id}", headers=headers)
    assert job.status_code == 200
    assert job.json()["status"] == "done", job.json()
    for step in ("geocode", "overpass", "distances", "claude"):
        assert job.json()["steps"][step]["ok"]


def test_enrich_then_validate_pois(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]

    _enrich_and_wait(client, owner["headers"], pid)

    # 4 POI suggérés (hôpital + 2 supermarchés + restaurant), distances pré-calculées
    suggested = client.get(f"/api/properties/{pid}/pois?status=suggested",
                           headers=owner["headers"]).json()
    assert len(suggested) == 4
    assert all(p["walk_min"] and p["drive_min"] for p in suggested)
    assert all(p["source"] == "osm" for p in suggested)
    by_name = {p["name"]: p for p in suggested}

    # Le propriétaire arbitre : approuve, édite, rejette
    hosp = by_name["Hospital Universitario de Torrevieja"]
    assert client.post(f"/api/properties/{pid}/pois/{hosp['id']}/approve",
                       headers=owner["headers"]).json()["status"] == "approved"

    resto = by_name["La Marejada"]
    edited = client.patch(f"/api/properties/{pid}/pois/{resto['id']}",
                          headers=owner["headers"],
                          json={"owner_comment": "Notre cantine préférée"})
    assert edited.status_code == 200 and edited.json()["status"] == "edited"

    lidl = by_name["Lidl"]
    assert client.post(f"/api/properties/{pid}/pois/{lidl['id']}/reject",
                       headers=owner["headers"]).json()["status"] == "rejected"

    # POI d'un autre logement/propriétaire : 404
    intruder = register(client)
    assert client.post(f"/api/properties/{pid}/pois/{hosp['id']}/approve",
                       headers=intruder["headers"]).status_code == 404


def test_edit_poi_recategorises_and_rejects_unknown_category(client):
    """V2-37 volet 2 : la modale Modifier requalifie la CATÉGORIE (un champ de plus) —
    persistée, statut « Modifié » ; une catégorie inconnue → 422 (validée contre
    poi_categories)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    _enrich_and_wait(client, owner["headers"], pid)
    suggested = client.get(f"/api/properties/{pid}/pois?status=suggested",
                           headers=owner["headers"]).json()
    resto = next(p for p in suggested if p["name"] == "La Marejada")
    assert resto["category_code"] == "restaurant"

    # Catégorie inconnue → 422 (jamais persistée).
    bad = client.patch(f"/api/properties/{pid}/pois/{resto['id']}",
                       headers=owner["headers"], json={"category_code": "licorne"})
    assert bad.status_code == 422

    # Requalification valide → statut « Modifié ».
    ok = client.patch(f"/api/properties/{pid}/pois/{resto['id']}",
                      headers=owner["headers"], json={"category_code": "cafe"})
    assert ok.status_code == 200 and ok.json()["status"] == "edited"

    # Persistance + effet automatique (V2-24) : le POI est désormais un café, et sa
    # métadonnée de catégorie (nom, mode de trajet via join poi_categories) suit.
    got = next(p for p in client.get(f"/api/properties/{pid}/pois",
                                     headers=owner["headers"]).json()
               if p["id"] == resto["id"])
    assert got["category_code"] == "cafe" and got["status"] == "edited"
    assert got["category_name"]["fr"] == "Café"          # la métadonnée suit la catégorie


def test_enrich_quota_enforced(client):
    """Le plan gratuit autorise 1 enrichissement/mois (§5.2). Refus propre 402
    `quota_exceeded` au-delà (V2-05a)."""
    owner = register(client)
    set_owner_plan(owner["email"], "free")          # plan gratuit historique (1/mois)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    _enrich_and_wait(client, owner["headers"], pid)
    # Deuxième déclenchement le même mois -> 402 quota_exceeded
    second = client.post(f"/api/properties/{pid}/enrich", headers=owner["headers"],
                         json={"trigger": "refresh"})
    assert second.status_code == 402
    assert second.json()["detail"]["code"] == "quota_exceeded"


# ── M-22 : ajout manuel de POI (recherche Nominatim + création owner) ─────────

def test_poi_search_maps_category_and_isolates(client):
    """La recherche mappe class/type OSM → category_code et reste étanche
    (un autre propriétaire n'y accède pas). Searcher injecté (aucun réseau)."""
    from api.deps import get_poi_searcher

    seen: list[tuple] = []

    def fake_searcher(q, lat, lon):
        seen.append((q, lat, lon))
        return [{"name": "El Meson de la Costa", "address": "Av. de la Costa, Torrevieja",
                 "lat": 37.978, "lon": -0.682, "category_code": "restaurant",
                 "phone": "+34 966 00 00 00", "website": None}]

    app.dependency_overrides[get_poi_searcher] = lambda: fake_searcher
    try:
        owner = register(client)
        prop = make_property(client, owner["headers"])
        pid = prop["id"]
        client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                     json={"lat": PROP_LAT, "lon": PROP_LON})

        r = client.get(f"/api/properties/{pid}/pois/search?q=Meson Costa",
                       headers=owner["headers"])
        assert r.status_code == 200
        cands = r.json()
        assert cands[0]["name"] == "El Meson de la Costa"
        assert cands[0]["category_code"] == "restaurant"
        # Le biais géographique reçoit la position du logement
        assert seen[-1] == ("Meson Costa", pytest.approx(PROP_LAT), pytest.approx(PROP_LON))

        # Étanchéité : un autre propriétaire ne peut pas chercher sur ce logement
        intruder = register(client)
        assert client.get(f"/api/properties/{pid}/pois/search?q=x",
                          headers=intruder["headers"]).status_code == 404
    finally:
        app.dependency_overrides.pop(get_poi_searcher, None)


def test_poi_search_function_biases_and_guesses(client):
    """Test unitaire de poi_search.search avec un transport httpx simulé : biais
    viewbox, User-Agent requis, mappage class/type, extratags → téléphone/site."""
    from api import poi_search

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["ua"] = request.headers.get("User-Agent")
        return httpx.Response(200, json=[{
            "lat": "37.978", "lon": "-0.682", "category": "amenity", "type": "restaurant", "place_rank": 30,
            "name": "El Meson de la Costa", "display_name": "El Meson…, Torrevieja",
            "address": {"road": "Calle Mayor", "town": "Torrevieja",
                        "state": "Alicante"},   # V2-38 : Nominatim porte la commune
            "extratags": {"contact:phone": "+34 966 11 22 33",
                          "website": "https://meson.example"}}])

    settings.politeness_delay_s = 0
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        out = poi_search.search("Meson", PROP_LAT, PROP_LON, client=c)
    assert "viewbox=" in captured["url"] and "extratags=1" in captured["url"]
    assert captured["ua"] == settings.user_agent          # politesse : UA obligatoire
    assert out[0]["category_code"] == "restaurant"
    assert out[0]["phone"] == "+34 966 11 22 33"
    assert out[0]["website"] == "https://meson.example"
    assert out[0]["locality"] == "Torrevieja"             # commune pré-remplie (V2-38)
    # Mappage direct : class/type inconnu → repli 'sight'
    assert poi_search.guess_category("tourism", "artwork") == "sight"
    assert poi_search.guess_category("aeroway", "aerodrome") == "airport"


def test_create_manual_poi_computes_distances_shows_in_guide_off_quota(client):
    """Création manuelle : distances calculées à l'insertion, source='owner',
    status='approved', visible dans le guide publié, et AUCUN job d'enrichissement
    créé (hors quota)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"lat": PROP_LAT, "lon": PROP_LON})

    body = {"category_code": "restaurant", "name": "El Meson de la Costa",
            "lat": 37.9290, "lon": -0.7470, "address": "Av. de la Costa, Torrevieja",
            "phone": "+34 966 00 00 00", "cuisine": "seafood",
            "owner_comment": "Notre cantine à Torrevieja"}
    r = client.post(f"/api/properties/{pid}/pois", headers=owner["headers"], json=body)
    assert r.status_code == 201, r.text
    poi = r.json()
    assert poi["source"] == "owner" and poi["status"] == "approved"
    assert poi["map_color"] == "#EF6C00"                  # catégorie jointe (chapitre F)
    # Distances calculées à l'insertion (computer de test = haversine × 1,3)
    expected = round(haversine_m(PROP_LAT, PROP_LON, 37.9290, -0.7470) * 1.3)
    assert poi["dist_walk_m"] == expected and poi["walk_min"] >= 1

    # Hors quota : la création manuelle n'ouvre AUCUN job d'enrichissement
    # (vérifié avant toute publication, qui elle enfile une traduction).
    with psycopg.connect(settings.db_dsn) as conn:
        n_jobs = conn.execute("SELECT count(*) FROM enrichment_jobs "
                              "WHERE property_id = %s", (pid,)).fetchone()[0]
    assert n_jobs == 0

    # Apparaît dans « Retenus » (approved) de l'écran de validation
    kept = client.get(f"/api/properties/{pid}/pois?status=approved",
                      headers=owner["headers"]).json()
    assert any(p["name"] == "El Meson de la Costa" for p in kept)

    # Publié → visible dans le guide voyageur comme les autres POI
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})
    data = client.get(f"/g/{token}/data").json()
    meson = next(p for p in data["pois"] if p["name"] == "El Meson de la Costa")
    assert meson["cuisine"] == "seafood" and meson["owner_comment"]


# ── Jour du marché (V2-33 volet 1) ───────────────────────────────────────────

def test_create_and_edit_poi_carries_weekday(client):
    """Le jour du marché est saisi à la création et modifiable à l'édition ; il est
    servi dans le guide sous forme de badge traduit (« samedi » pour weekday=6)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"lat": PROP_LAT, "lon": PROP_LON})
    r = client.post(f"/api/properties/{pid}/pois", headers=owner["headers"], json={
        "category_code": "market", "name": "Mercadillo del Puerto",
        "lat": 37.929, "lon": -0.747, "weekday": 3, "weekday_note": "soir (été)"})
    assert r.status_code == 201, r.text
    poi = r.json()
    assert poi["weekday"] == 3 and poi["weekday_note"] == "soir (été)"
    # Édition : on change le jour.
    r2 = client.patch(f"/api/properties/{pid}/pois/{poi['id']}",
                      headers=owner["headers"], json={"weekday": 6})
    assert r2.status_code == 200
    got = client.get(f"/api/properties/{pid}/pois", headers=owner["headers"]).json()
    edited = next(p for p in got if p["id"] == poi["id"])
    assert edited["weekday"] == 6
    # Jour hors bornes ISO → 422 (validation Pydantic 1..7).
    r3 = client.post(f"/api/properties/{pid}/pois", headers=owner["headers"], json={
        "category_code": "market", "name": "X", "lat": 37.9, "lon": -0.74, "weekday": 8})
    assert r3.status_code == 422
    # Guide publié : badge du jour rendu et TRADUIT (weekday=6 → « samedi » en FR).
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})
    page = client.get(f"/g/{token}").text
    assert "market-badge" in page and "samedi" in page


def test_create_and_edit_poi_carries_locality(client):
    """V2-38 : la commune/localité est saisie à la création et modifiable à l'édition
    (l'édition classe « Modifié ») ; elle est servie sur la carte du guide quand elle
    diffère de la commune du logement."""
    owner = register(client)
    prop = make_property(client, owner["headers"])   # logement à « Orihuela Costa »
    pid, token = prop["id"], prop["guide_token"]
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"lat": PROP_LAT, "lon": PROP_LON})
    r = client.post(f"/api/properties/{pid}/pois", headers=owner["headers"], json={
        "category_code": "restaurant", "name": "Caveau Régence",
        "lat": 37.929, "lon": -0.747, "locality": "Torrevieja"})
    assert r.status_code == 201, r.text
    poi = r.json()
    assert poi["locality"] == "Torrevieja"
    # Édition : on corrige la commune → statut « Modifié ».
    r2 = client.patch(f"/api/properties/{pid}/pois/{poi['id']}",
                      headers=owner["headers"], json={"locality": "Vétroz"})
    assert r2.status_code == 200 and r2.json()["status"] == "edited"
    got = next(p for p in client.get(f"/api/properties/{pid}/pois",
                                     headers=owner["headers"]).json()
               if p["id"] == poi["id"])
    assert got["locality"] == "Vétroz"
    # Guide publié : la commune (≠ celle du logement) est rendue sur la carte du lieu.
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})
    page = client.get(f"/g/{token}").text
    assert "poi-loc" in page and "Vétroz" in page


def test_migration_029_backfills_market_day_from_name(client):
    """La migration 029 sort le jour du NOM des marchés : « Samedi · X » → weekday=6
    + nom nettoyé ; « Mercredi soir (été) · X » → weekday=3 + note « soir (été) ».
    Idempotente. Ne touche NI un marché sans préfixe NI un restaurant homonyme."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    migration = (Path(__file__).resolve().parents[2]
                 / "db" / "migrations" / "029_poi_weekday.sql").read_text()
    with _dbdict() as conn:
        def mk(cat, name):
            return str(conn.execute(
                """INSERT INTO pois (property_id, category_code, name, geom,
                       source, status)
                   VALUES (%s, %s, %s,
                       ST_SetSRID(ST_MakePoint(-0.74, 37.9), 4326), 'owner', 'approved')
                   RETURNING id""", (pid, cat, name)).fetchone()["id"])
        samedi = mk("market", "Samedi · Mercadillo de Zoco")
        mercredi = mk("market", "Mercredi soir (été) · Mercadillo del Puerto")
        plain = mk("market", "Mercadillo sans jour")
        resto = mk("restaurant", "Lundi au Soleil")
        conn.commit()

        def snapshot():
            return {str(r["id"]): r for r in conn.execute(
                "SELECT id, name, weekday, weekday_note FROM pois "
                "WHERE property_id = %s", (pid,)).fetchall()}

        conn.execute(migration); conn.commit()      # ADD COLUMN no-op + backfill
        rows = snapshot()
        conn.execute(migration); conn.commit()      # rejeu → idempotent
        rows2 = snapshot()

    s = rows[samedi]
    assert s["weekday"] == 6 and s["name"] == "Mercadillo de Zoco"
    assert s["weekday_note"] is None
    m = rows[mercredi]
    assert m["weekday"] == 3 and m["name"] == "Mercadillo del Puerto"
    assert m["weekday_note"] == "soir (été)"
    assert rows[plain]["weekday"] is None and rows[plain]["name"] == "Mercadillo sans jour"
    assert rows[resto]["weekday"] is None and rows[resto]["name"] == "Lundi au Soleil"
    # Idempotence : le rejeu ne re-nettoie rien (le nom n'a plus de préfixe).
    assert rows2[samedi]["name"] == "Mercadillo de Zoco" and rows2[samedi]["weekday"] == 6
    assert rows2[mercredi]["weekday_note"] == "soir (été)"


def test_undo_restores_previous_poi_status(client):
    """M-23 : l'annulation d'un Approuver/Rejeter restaure le statut précédent
    (y compris 'suggested') via POST /pois/{id}/status."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    _enrich_and_wait(client, owner["headers"], pid)
    poi = client.get(f"/api/properties/{pid}/pois?status=suggested",
                     headers=owner["headers"]).json()[0]
    pid_poi = poi["id"]

    # Approuver puis annuler → retour à 'suggested'
    assert client.post(f"/api/properties/{pid}/pois/{pid_poi}/approve",
                       headers=owner["headers"]).json()["status"] == "approved"
    back = client.post(f"/api/properties/{pid}/pois/{pid_poi}/status",
                       headers=owner["headers"], json={"status": "suggested"})
    assert back.status_code == 200 and back.json()["status"] == "suggested"

    # Statut invalide → 422 ; POI d'un autre propriétaire → 404
    assert client.post(f"/api/properties/{pid}/pois/{pid_poi}/status",
                       headers=owner["headers"], json={"status": "bogus"}).status_code == 422
    intruder = register(client)
    assert client.post(f"/api/properties/{pid}/pois/{pid_poi}/status",
                       headers=intruder["headers"],
                       json={"status": "suggested"}).status_code == 404


def test_create_manual_poi_rejects_unknown_category(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    r = client.post(f"/api/properties/{pid}/pois", headers=owner["headers"],
                    json={"category_code": "not_a_category", "name": "X",
                          "lat": 37.9, "lon": -0.7})
    assert r.status_code == 422


def test_create_manual_poi_without_property_position(client):
    """Sans position du logement, le POI est créé mais sans distances (jamais
    d'erreur : le propriétaire peut recalculer après avoir placé le logement)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]  # logement non positionné
    r = client.post(f"/api/properties/{pid}/pois", headers=owner["headers"],
                    json={"category_code": "beach", "name": "Playa de la Zenia",
                          "lat": 37.93, "lon": -0.735})
    assert r.status_code == 201
    assert r.json()["walk_min"] is None and r.json()["source"] == "owner"


# ── Guide public (invariants 4 et 5) ─────────────────────────────────────────

def test_public_guide(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]

    # Un guide non publié n'est pas servi (on ne révèle pas son existence).
    # La page HTML répond 404 « propre » (pas d'erreur JSON) ; /data aussi.
    draft = client.get(f"/g/{token}")
    assert draft.status_code == 404
    assert "text/html" in draft.headers["content-type"]
    assert client.get(f"/g/{token}/data").status_code == 404

    _enrich_and_wait(client, owner["headers"], pid)
    pois = client.get(f"/api/properties/{pid}/pois", headers=owner["headers"]).json()
    by_name = {p["name"]: p for p in pois}

    # Arbitrage : hôpital approuvé, restaurant édité, un supermarché rejeté,
    # l'autre reste 'suggested' (donc absent du guide)
    client.post(f"/api/properties/{pid}/pois/{by_name['Hospital Universitario de Torrevieja']['id']}/approve",
                headers=owner["headers"])
    client.patch(f"/api/properties/{pid}/pois/{by_name['La Marejada']['id']}",
                 headers=owner["headers"], json={"owner_comment": "Coup de cœur"})
    client.post(f"/api/properties/{pid}/pois/{by_name['Lidl']['id']}/reject",
                headers=owner["headers"])

    # Sections : une visible, une masquée
    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=owner["headers"],
               json={"content": {"checkin_from": "16:00"}, "body_md": "Arrivée dès 16h",
                     "is_visible": True, "completed": True})
    client.put(f"/api/properties/{pid}/sections/A_keybox", headers=owner["headers"],
               json={"content": {"location": "Sous le pot"}, "is_visible": False})
    # A_arrival visible → héberge l'adresse & le GPS copiables (M-19)
    client.put(f"/api/properties/{pid}/sections/A_arrival", headers=owner["headers"],
               json={"content": {"from_airport": "Prenez l'AP-7"}, "is_visible": True})

    # Secrets renseignés — ne doivent JAMAIS apparaître dans le guide public
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_ssid": "VillaMarAzul", "wifi_pass": "MotDePasseUltraSecret"})

    # Publication
    pub = client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                       json={"status": "published"})
    assert pub.status_code == 200

    # ── Page HTML voyageur (M-08) ─────────────────────────────────────────────
    page = client.get(f"/g/{token}")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert page.headers["X-Robots-Tag"].startswith("noindex")
    assert "max-age" in page.headers.get("Cache-Control", "")
    assert "Villa Mar Azul" in page.text                 # nom du logement rendu
    assert "Check-in" in page.text                       # section visible rendue (SSR)
    assert "Sous le pot" not in page.text                # section A_keybox masquée : absente du HTML
    # Aucun secret dans la page HTML (déchiffrement réservé à /secrets)
    assert "MotDePasseUltraSecret" not in page.text
    # M-19 : adresse & GPS copiables rendus dans A_arrival (position géocodée)
    assert 'class="arrival-meta"' in page.text
    assert 'data-copy="Calle Ejemplo 1, Orihuela Costa"' in page.text
    assert 'data-copy="37.928000, -0.748200"' in page.text  # GPS 6 décimales

    # ── Guide JSON (/data) : charset explicite, sans secret ──────────────────
    g = client.get(f"/g/{token}/data")
    assert g.status_code == 200
    assert g.headers["content-type"] == "application/json; charset=utf-8"
    assert g.headers["X-Robots-Tag"].startswith("noindex")
    data = g.json()

    # Infos logement, sans secret
    assert data["property"]["name"] == "Villa Mar Azul"
    assert "MotDePasseUltraSecret" not in g.text
    assert "wifi_pass" not in g.text and "keybox_code" not in g.text

    # POI : approuvé + édité présents ; rejeté & suggéré absents
    names = {p["name"]: p for p in data["pois"]}
    assert set(names) == {"Hospital Universitario de Torrevieja", "La Marejada"}
    assert names["Hospital Universitario de Torrevieja"]["status"] == "approved"
    assert names["La Marejada"]["status"] == "edited"
    assert names["La Marejada"]["owner_comment"] == "Coup de cœur"
    # Chaque POI porte la catégorie (icône/couleur du seed) et ses distances
    assert names["Hospital Universitario de Torrevieja"]["map_color"] == "#C62828"
    assert names["La Marejada"]["walk_min"]

    # Sections : la visible seulement
    codes = {s["code"] for s in data["sections"]}
    assert "A_checkin" in codes and "A_keybox" not in codes

    # area_facts locaux présents (urgences, tri, bruit)
    assert set(data["area_facts"]) == {"emergency_numbers", "waste_rules", "noise_rules"}
    assert data["area_facts"]["emergency_numbers"]["items"][0]["number"] == "112"

    # ── Secrets (mode 'link') servis à la demande, jamais dans /data ni le HTML ─
    s = client.get(f"/g/{token}/secrets")
    assert s.status_code == 200
    assert s.headers["content-type"] == "application/json; charset=utf-8"
    assert "no-store" in s.headers.get("Cache-Control", "")   # jamais mis en cache HTTP partagé
    secrets = s.json()
    assert secrets["wifi_ssid"] == "VillaMarAzul"
    assert secrets["wifi_pass"] == "MotDePasseUltraSecret"


# ── Sections vierges : un fait de zone rend même sans ligne (V2-07 volet 1bis) ─

def test_zone_fact_renders_even_without_saved_section(client):
    """Invariant « sections vierges » (contre l'ÉTAT RÉEL en base) : une section
    qui déclare un fait de zone (`E_food_delivery` → `food_delivery`) porte son
    encart dans le guide MÊME si le propriétaire ne l'a JAMAIS enregistrée (aucune
    ligne `property_sections`) — bug prouvé en prod 11/08 (`guide_sections` sautait
    les sections sans ligne). La tuile de service (Pièce 2) apparaît de même. Un
    `is_visible=FALSE` explicite masque toujours (choix du propriétaire)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]

    # Fait de zone retenu par la génération du guide (comme le pipeline V2-97 l'aurait
    # stocké : le fait + son identifiant sur la fiche).
    with psycopg.connect(settings.db_dsn) as conn:
        fid = conn.execute(
            "INSERT INTO area_facts (country_code, admin_area, fact_type, content) "
            "VALUES ('ES', 'Orihuela Costa', 'food_delivery', %s) RETURNING id",
            (json.dumps({"platforms": [{"name": "Glovo", "url": "https://glovoapp.com/es"},
                                       {"name": "Just Eat", "url": "https://just-eat.es"}],
                         "note": ""}),)).fetchone()[0]
        conn.execute("UPDATE properties SET area_fact_ids = %s WHERE id = %s",
                     (json.dumps({"food_delivery": str(fid)}), pid))
        conn.commit()
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    # E_food_delivery JAMAIS enregistrée → l'encart ET la tuile sont pourtant là.
    page = client.get(f"/g/{token}")
    assert page.status_code == 200
    assert 'id="E_food_delivery"' in page.text            # carte de section
    assert 'class="facts food-delivery"' in page.text     # encart rendu
    assert ">Glovo<" in page.text and ">Just Eat<" in page.text
    assert 'class="svc-tile" href="#E_food_delivery"' in page.text  # tuile → ancre
    data = client.get(f"/g/{token}/data").json()
    assert "E_food_delivery" in {s["code"] for s in data["sections"]}

    # is_visible=FALSE explicite → masquée malgré le fait présent (Pièce 1, cas 3).
    client.put(f"/api/properties/{pid}/sections/E_food_delivery",
               headers=owner["headers"], json={"content": {}, "is_visible": False})
    hidden = client.get(f"/g/{token}").text
    assert 'id="E_food_delivery"' not in hidden
    assert "food-delivery" not in hidden and "svc-tile" not in hidden
    codes = {s["code"] for s in client.get(f"/g/{token}/data").json()["sections"]}
    assert "E_food_delivery" not in codes


# ── Quota : les jobs en échec ne comptent pas (M-01, tâche 3) ────────────────

def test_quota_excludes_failed_jobs(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("INSERT INTO enrichment_jobs (property_id, trigger, status) "
                     "VALUES (%s, 'manual', 'failed')", (pid,))
        conn.execute("INSERT INTO enrichment_jobs (property_id, trigger, status) "
                     "VALUES (%s, 'manual', 'failed')", (pid,))
        conn.execute("INSERT INTO enrichment_jobs (property_id, trigger, status) "
                     "VALUES (%s, 'manual', 'done')", (pid,))
        conn.commit()
    # Seul le job 'done' est décompté ; les deux 'failed' sont ignorés
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        assert repo.count_jobs_current_month(conn, pid) == 1


# ── Requalification des jobs orphelins au démarrage (M-01, tâche 4) ──────────

def test_startup_requeues_orphan_running_jobs(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    with psycopg.connect(settings.db_dsn) as conn:
        row = conn.execute(
            "INSERT INTO enrichment_jobs (property_id, trigger, status, started_at) "
            "VALUES (%s, 'manual', 'running', now()) RETURNING id", (pid,)).fetchone()
        conn.commit()
    job_id = str(row[0])

    # Entrer dans le context manager déclenche l'événement de démarrage (lifespan)
    with TestClient(app):
        pass

    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as conn:
        job = conn.execute("SELECT status, error FROM enrichment_jobs WHERE id = %s",
                           (job_id,)).fetchone()
    assert job["status"] == "failed"
    assert job["error"] == "interrompu par redémarrage"


# ── Encodage : le guide public préserve l'UTF-8 (M-01, tâche 7) ──────────────

def test_public_guide_preserves_utf8(client):
    """Le stockage est en UTF-8 (vérifié en base) ; on garde une garde de
    non-régression sur le chemin d'export (l'endpoint public sert le JSON)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute(
            """INSERT INTO pois (property_id, category_code, name, geom,
                                 description_md, source, status)
               VALUES (%s, 'beach', 'Playa Cala Bosque',
                       ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                       'Petite plage de sable encadrée de rochers, idéale pour la baignade.',
                       'owner', 'approved')""",
            (pid, PROP_LON, PROP_LAT))
        conn.commit()
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    # Page HTML : UTF-8 préservé, charset déclaré
    page = client.get(f"/g/{token}")
    assert page.status_code == 200
    assert "charset=utf-8" in page.headers["content-type"]
    assert "encadrée" in page.text and "�" not in page.text

    # JSON public : charset explicite (mojibake Safari) et contenu intact
    g = client.get(f"/g/{token}/data")
    assert g.status_code == 200
    assert g.headers["content-type"] == "application/json; charset=utf-8"
    assert "�" not in g.text            # aucun caractère de remplacement
    desc = g.json()["pois"][0]["description_md"]
    assert "encadrée" in desc and "�" not in desc


# ── Indicateurs de complétude et de POI (back-office M-03/M-04) ───────────────

def test_property_stats(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]

    # Logement vierge : aucune section complétée, aucun POI
    s0 = client.get(f"/api/properties/{pid}/stats", headers=owner["headers"])
    assert s0.status_code == 200
    assert s0.json()["completion_pct"] == 0
    assert s0.json()["sections_total"] == 46  # catalogue complet du seed (M-30 : + H_fuel)
    assert s0.json()["pois_total"] == 0

    # Deux sections complétées puis enrichissement (4 POI suggérés)
    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=owner["headers"],
               json={"content": {"checkin_from": "16:00"}, "completed": True})
    client.put(f"/api/properties/{pid}/sections/B_wifi", headers=owner["headers"],
               json={"content": {"router_location": "Salon"}, "completed": True})
    _enrich_and_wait(client, owner["headers"], pid)

    s1 = client.get(f"/api/properties/{pid}/stats", headers=owner["headers"]).json()
    assert s1["sections_done"] == 2
    assert s1["completion_pct"] == round(2 / 46 * 100)
    assert s1["pois_total"] == 4 and s1["pois_suggested"] == 4

    # Un autre propriétaire n'accède pas aux indicateurs (isolation)
    intruder = register(client)
    assert client.get(f"/api/properties/{pid}/stats",
                      headers=intruder["headers"]).status_code == 404


def test_property_exposes_journey_measuring_substance(client):
    """Le fil des 7 étapes (V2-31, volet 2) est exposé sur la liste ET le détail,
    et mesure la SUBSTANCE : un logement publié avec des lieux validés est au bout
    du chemin, jamais « étape 1 » (le mensonge que l'audit dénonce)."""
    owner = register(client)
    prop = make_property(client, owner["headers"], contact_email="h@ex.com")
    pid = prop["id"]

    # Vierge (ni position, ni secrets, ni POI) : étape 1 courante, rien de fait.
    j = prop["journey"]
    assert j is not None
    assert j["current_step"] == 1 and j["sent"] is False
    assert j["total"] == 7 and j["done_count"] == 0
    # L'étape 5 est TOUJOURS facultative (jamais un état binaire).
    assert next(s for s in j["steps"] if s["n"] == 5)["state"] == "optional"
    # Un manque de l'étape 2 est dit en langage humain (pour la confirmation de publication).
    step2 = next(s for s in j["steps"] if s["n"] == 2)
    assert any("wifi" in m.lower() for m in step2["missing"])

    # Renseigner les indispensables + enrichir (géocode → position, POI suggérés).
    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=owner["headers"],
               json={"content": {"instructions": "Digicode 1234"}})
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_networks": [{"label": "Maison", "ssid": "Casa", "pass": "secret12"}],
                     "keybox_code": "4590"})
    _enrich_and_wait(client, owner["headers"], pid)

    # Étape 4 courante (des suggestions attendent l'arbitrage) ; 1-3 faites.
    d = client.get(f"/api/properties/{pid}", headers=owner["headers"]).json()["journey"]
    assert d["current_step"] == 4
    st = {s["n"]: s["state"] for s in d["steps"]}
    assert st[1] == "done" and st[2] == "done" and st[3] == "done"
    assert next(s for s in d["steps"] if s["n"] == 4)["detail"] == "4 à examiner"

    # Tout arbitrer (approuver les 4 suggestions) → étape 4 faite.
    for p in client.get(f"/api/properties/{pid}/pois?status=suggested",
                        headers=owner["headers"]).json():
        client.post(f"/api/properties/{pid}/pois/{p['id']}/approve", headers=owner["headers"])
    # Publier → étape 6 faite, étape 7 (envoyer) courante.
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})
    lst = client.get("/api/properties", headers=owner["headers"]).json()
    jf = next(p for p in lst if p["id"] == pid)["journey"]
    assert jf["current_step"] == 7           # jamais « étape 1 » pour un guide publié+validé
    assert jf["done_count"] == 6 and jf["sent"] is False
    assert {s["n"]: s["state"] for s in jf["steps"]}[6] == "done"


def test_list_pois_carries_category_metadata(client):
    """L'écran de validation reçoit libellé, icône et couleur de chaque POI."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    _enrich_and_wait(client, owner["headers"], pid)

    pois = client.get(f"/api/properties/{pid}/pois", headers=owner["headers"]).json()
    hosp = next(p for p in pois if p["category_code"] == "hospital")
    assert hosp["map_color"] == "#C62828"
    assert hosp["chapter"] == "D"
    assert hosp["category_name"]["fr"] == "Hôpital"
    assert hosp["category_icon"] == "cross"


# ── Recalcul des distances après repositionnement manuel (M-05) ──────────────

def test_recompute_distances_after_manual_move(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    _enrich_and_wait(client, owner["headers"], pid)

    # Le propriétaire déplace le point du logement (placement manuel)
    moved_lat, moved_lon = PROP_LAT + 0.05, PROP_LON + 0.05
    patch = client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                         json={"lat": moved_lat, "lon": moved_lon})
    assert patch.status_code == 200
    assert patch.json()["geocode_source"] == "manual"

    # Recalcul des distances de tous les POI depuis la nouvelle position
    rc = client.post(f"/api/properties/{pid}/recompute-distances",
                     headers=owner["headers"])
    assert rc.status_code == 200
    assert rc.json()["updated"] == 4  # les 4 POI suggérés

    # Les distances reflètent la nouvelle origine (recalcul hermétique haversine)
    pois = client.get(f"/api/properties/{pid}/pois", headers=owner["headers"]).json()
    hosp = next(p for p in pois if p["category_code"] == "hospital")
    expected = round(haversine_m(moved_lat, moved_lon, hosp["lat"], hosp["lon"]) * 1.3)
    assert hosp["dist_walk_m"] == expected

    # Sans position, le recalcul est refusé proprement ; isolation respectée
    intruder = register(client)
    assert client.post(f"/api/properties/{pid}/recompute-distances",
                       headers=intruder["headers"]).status_code == 404


def test_recompute_distances_without_position(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]  # jamais géocodé -> pas de geom
    rc = client.post(f"/api/properties/{pid}/recompute-distances",
                     headers=owner["headers"])
    assert rc.status_code == 409


# ── Médias par section : upload, service, isolation, visibilité (M-12) ────────

def _png_bytes(color=(200, 60, 60), size=(12, 12)) -> bytes:
    """Petit PNG valide (magic bytes corrects), généré via Pillow."""
    from io import BytesIO

    from PIL import Image
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


# PDF minimal valide (magic bytes `%PDF-` suffisants pour `media_files.sniff`).
_PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _upload(client, headers, pid, *, data=None, filename="photo.png",
            content_type="image/png", section_code=None, caption=None):
    files = {"file": (filename, data if data is not None else _png_bytes(), content_type)}
    form = {}
    if section_code is not None:
        form["section_code"] = section_code
    if caption is not None:
        form["caption"] = caption
    return client.post(f"/api/properties/{pid}/media", headers=headers,
                       files=files, data=form)


def test_media_upload_list_and_serve(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]

    r = _upload(client, owner["headers"], pid, section_code="A_keybox",
                caption="Boîte à clés, à gauche de la porte")
    assert r.status_code == 201, r.text
    m = r.json()
    assert m["kind"] == "photo" and m["section_code"] == "A_keybox"
    assert m["caption"].startswith("Boîte à clés")
    assert m["sort_order"] == 0

    # Liste filtrée par section
    lst = client.get(f"/api/properties/{pid}/media?section_code=A_keybox",
                     headers=owner["headers"]).json()
    assert len(lst) == 1 and lst[0]["id"] == m["id"]
    # Section sans média -> liste vide
    assert client.get(f"/api/properties/{pid}/media?section_code=A_checkin",
                      headers=owner["headers"]).json() == []

    # Service du fichier au propriétaire (image ré-encodée => toujours un PNG)
    f = client.get(m["url"], headers=owner["headers"])
    assert f.status_code == 200
    assert f.headers["content-type"] == "image/png"
    assert f.content[:8] == b"\x89PNG\r\n\x1a\n"

    # Mise à jour de la légende
    upd = client.patch(f"/api/properties/{pid}/media/{m['id']}",
                       headers=owner["headers"], json={"caption": "Nouvelle légende"})
    assert upd.status_code == 200 and upd.json()["caption"] == "Nouvelle légende"

    # Suppression
    assert client.delete(f"/api/properties/{pid}/media/{m['id']}",
                         headers=owner["headers"]).status_code == 204
    assert client.get(f"/api/properties/{pid}/media",
                      headers=owner["headers"]).json() == []


def test_media_rejects_bad_type(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    r = _upload(client, owner["headers"], pid, data=b"ceci n'est pas une image",
                filename="notes.txt", content_type="text/plain")
    assert r.status_code == 415, r.text
    # Un Content-Type mensonger ne suffit pas : le type réel est sniffé
    r2 = _upload(client, owner["headers"], pid, data=b"pas un vrai PNG",
                 filename="fake.png", content_type="image/png")
    assert r2.status_code == 415


def test_media_rejects_too_large(client, monkeypatch):
    from api.config import settings as api_settings
    monkeypatch.setattr(api_settings, "max_upload_bytes", 512)
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    big = _png_bytes(size=(200, 200))
    assert len(big) > 512
    r = _upload(client, owner["headers"], pid, data=big)
    assert r.status_code == 413, r.text


def test_media_isolation(client):
    alice = register(client)
    bob = register(client)
    prop = make_property(client, alice["headers"])
    pid = prop["id"]
    up = _upload(client, alice["headers"], pid, section_code="A_keybox")
    assert up.status_code == 201
    mid = up.json()["id"]

    # Bob n'atteint ni la liste, ni l'upload, ni le fichier, ni la suppression
    assert client.get(f"/api/properties/{pid}/media",
                      headers=bob["headers"]).status_code == 404
    assert _upload(client, bob["headers"], pid).status_code == 404
    assert client.get(f"/api/properties/{pid}/media/{mid}/file",
                      headers=bob["headers"]).status_code == 404
    assert client.delete(f"/api/properties/{pid}/media/{mid}",
                         headers=bob["headers"]).status_code == 404
    # Le média d'Alice est intact
    assert len(client.get(f"/api/properties/{pid}/media",
                          headers=alice["headers"]).json()) == 1


def test_media_reorder(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    ids = [_upload(client, owner["headers"], pid, section_code="A_keybox").json()["id"]
           for _ in range(3)]
    reordered = list(reversed(ids))
    r = client.post(f"/api/properties/{pid}/media/reorder", headers=owner["headers"],
                    json={"ids": reordered})
    assert r.status_code == 200
    order = {m["id"]: m["sort_order"] for m in r.json()}
    assert order[reordered[0]] == 0 and order[reordered[2]] == 2


def test_media_public_guide_visibility(client):
    """Un média n'apparaît dans le guide public que si le logement est publié et
    sa section visible ; jamais pour une section masquée."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]

    # Média sur une section visible, une masquée, et un média au niveau logement
    vis = _upload(client, owner["headers"], pid, section_code="A_checkin",
                  caption="Façade").json()
    hid = _upload(client, owner["headers"], pid, section_code="A_keybox").json()
    gen = _upload(client, owner["headers"], pid).json()  # sans section

    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=owner["headers"],
               json={"content": {"checkin_from": "16:00"}, "is_visible": True,
                     "completed": True})
    client.put(f"/api/properties/{pid}/sections/A_keybox", headers=owner["headers"],
               json={"content": {"location": "Sous le pot"}, "is_visible": False})

    # Avant publication : le média public n'est pas servi
    assert client.get(f"/g/{token}/media/{vis['id']}").status_code == 404

    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    g = client.get(f"/g/{token}/data")
    assert g.status_code == 200
    data = g.json()
    # La section visible porte son média ; la masquée est absente des sections
    sec = {s["code"]: s for s in data["sections"]}
    assert "A_checkin" in sec and "A_keybox" not in sec
    assert [m["id"] for m in sec["A_checkin"]["media"]] == [vis["id"]]
    # Le média au niveau logement est exposé
    assert [m["id"] for m in data["media"]] == [gen["id"]]

    # Service public : visible OK, masqué 404 (on ne révèle rien)
    fv = client.get(f"/g/{token}/media/{vis['id']}")
    assert fv.status_code == 200 and fv.headers["content-type"] == "image/png"
    assert fv.headers["X-Robots-Tag"].startswith("noindex")
    assert client.get(f"/g/{token}/media/{hid['id']}").status_code == 404


# ── Guide voyageur PWA (M-08) ────────────────────────────────────────────────

def test_guide_page_404_is_clean_html(client):
    """Token inconnu → page 404 HTML propre (jamais une trace JSON brute)."""
    r = client.get("/g/tokeninexistant0000")
    assert r.status_code == 404
    assert "text/html" in r.headers["content-type"]
    assert r.headers["X-Robots-Tag"].startswith("noindex")
    assert "Guide introuvable" in r.text
    # Le lien CSS doit être interpolé (f-string), jamais littéral.
    assert "/guide/guide.css" in r.text
    assert "{versioned" not in r.text


def test_guide_secrets_only_link_mode(client):
    """Les secrets ne sont servis qu'en mode d'accès 'link' (MVP). En mode 'pin'
    (V2), l'endpoint renvoie un objet vide sans rien divulguer."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_ssid": "Reseau", "wifi_pass": "secret-wifi-xyz",
                     "keybox_code": "4321"})
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    # Mode 'link' : secrets déchiffrés
    s = client.get(f"/g/{token}/secrets").json()
    assert s["wifi_pass"] == "secret-wifi-xyz" and s["keybox_code"] == "4321"

    # Bascule en mode 'pin' → plus aucun secret exposé publiquement
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"access_mode": "pin"})
    s2 = client.get(f"/g/{token}/secrets")
    assert s2.status_code == 200
    body = s2.json()
    assert body == {"wifi_networks": [], "wifi_ssid": None, "wifi_pass": None,
                    "keybox_code": None, "keybox_notes": None}
    assert "secret-wifi-xyz" not in s2.text

    # Guide non publié : 404 même en mode 'link'
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"access_mode": "link", "status": "draft"})
    # (le token reste valide mais le guide n'est plus publié)
    assert client.get(f"/g/{token}/secrets").json()["wifi_pass"] is None


# ── Multi-wifi (M-15) ────────────────────────────────────────────────────────

def test_multi_wifi_roundtrip_encrypted_and_legacy_mirror(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    nets = [{"label": "Maison", "ssid": "Villa-Interieur", "pass": "dedans-2026"},
            {"label": "Terrasse", "ssid": "Villa-Exterieur", "pass": "dehors-2026"}]
    r = client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
                   json={"wifi_networks": nets})
    assert r.status_code == 200
    out = r.json()
    # La liste revient telle quelle (clé « pass »).
    assert [(n["label"], n["ssid"], n["pass"]) for n in out["wifi_networks"]] == [
        ("Maison", "Villa-Interieur", "dedans-2026"),
        ("Terrasse", "Villa-Exterieur", "dehors-2026")]
    # Champs legacy alimentés depuis le réseau n°1 (rétrocompat).
    assert out["wifi_ssid"] == "Villa-Interieur" and out["wifi_pass"] == "dedans-2026"

    # GET renvoie la même liste.
    g = client.get(f"/api/properties/{pid}/secrets", headers=owner["headers"]).json()
    assert [n["label"] for n in g["wifi_networks"]] == ["Maison", "Terrasse"]
    assert g["wifi_pass"] == "dedans-2026"

    # Invariant 5 : rien en clair en base (ni pass, ni SSID chiffré via la liste).
    with psycopg.connect(settings.db_dsn) as conn:
        row = conn.execute(
            "SELECT wifi_networks_enc, wifi_pass_enc FROM property_secrets "
            "WHERE property_id = %s", (pid,)).fetchone()
    blob = bytes(row[0])
    assert blob and b"dedans-2026" not in blob and b"dehors-2026" not in blob
    assert bytes(row[1]) and b"dedans-2026" not in bytes(row[1])


def test_legacy_single_wifi_becomes_network_one(client):
    """Donnée pré-migration (colonnes legacy, wifi_networks_enc NULL) : l'ancien
    wifi devient le réseau n°1 « Wifi » sans re-saisie (M-15)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    # Simule une ligne écrite AVANT M-15 : seulement les colonnes historiques.
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute(
            "INSERT INTO property_secrets (property_id, wifi_ssid, wifi_pass_enc) "
            "VALUES (%s, %s, %s)",
            (pid, "AncienReseau", crypto.encrypt("ancien-mdp-123")))
        conn.commit()

    g = client.get(f"/api/properties/{pid}/secrets", headers=owner["headers"]).json()
    assert g["wifi_networks"] == [
        {"label": "Wifi", "ssid": "AncienReseau", "pass": "ancien-mdp-123"}]
    assert g["wifi_ssid"] == "AncienReseau" and g["wifi_pass"] == "ancien-mdp-123"


def test_backward_compat_single_wifi_fields_still_accepted(client):
    """Un client qui n'envoie que wifi_ssid/wifi_pass (ancien format) fonctionne :
    le wifi devient le réseau n°1 (M-15, rétrocompat PUT)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_ssid": "SoloNet", "wifi_pass": "solo-pass"})
    g = client.get(f"/api/properties/{pid}/secrets", headers=owner["headers"]).json()
    assert [n["label"] for n in g["wifi_networks"]] == ["Wifi"]
    assert g["wifi_networks"][0]["ssid"] == "SoloNet"
    assert g["wifi_pass"] == "solo-pass"


def test_guide_public_secrets_expose_wifi_networks(client):
    """Le guide voyageur (mode 'link') reçoit la liste multi-wifi ; jamais dans /data."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    nets = [{"label": "Maison", "ssid": "In", "pass": "in-pass-99"},
            {"label": "Jardin", "ssid": "Out", "pass": "out-pass-99"}]
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_networks": nets})
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    s = client.get(f"/g/{token}/secrets").json()
    assert [(n["label"], n["ssid"], n["pass"]) for n in s["wifi_networks"]] == [
        ("Maison", "In", "in-pass-99"), ("Jardin", "Out", "out-pass-99")]
    assert s["wifi_pass"] == "in-pass-99"  # rétrocompat : réseau n°1

    # Jamais dans le JSON public /data ni la page HTML.
    assert "in-pass-99" not in client.get(f"/g/{token}/data").text
    assert "out-pass-99" not in client.get(f"/g/{token}").text


def test_guide_manifest_is_per_guide(client):
    owner = register(client)
    prop = make_property(client, owner["headers"], name="Casa Bonita")
    pid, token = prop["id"], prop["guide_token"]
    assert client.get(f"/g/{token}/manifest.webmanifest").status_code == 404  # brouillon
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})
    m = client.get(f"/g/{token}/manifest.webmanifest")
    assert m.status_code == 200
    assert "application/manifest+json" in m.headers["content-type"]
    man = m.json()
    assert man["start_url"] == f"/g/{token}" and man["scope"] == f"/g/{token}"
    assert "Casa Bonita" in man["name"]
    assert any(ic["src"].startswith("/guide/icon") for ic in man["icons"])


def test_service_worker_scope_header(client):
    """Le service worker est servi avec Service-Worker-Allowed: / (portée '/g/…')."""
    r = client.get("/guide/sw.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    assert r.headers.get("Service-Worker-Allowed") == "/"
    assert "addEventListener" in r.text


# ── Versionnage des assets & cache-busting (M-11) ─────────────────────────────

def test_index_injects_asset_version(client, monkeypatch):
    """La page d'accueil du back-office porte ?v=<sha> sur ses assets locaux et
    n'est jamais mise en cache dur (revalidation)."""
    monkeypatch.setenv("CASAGUIDE_ASSET_VERSION", "abc1234")
    r = client.get("/")
    assert r.status_code == 200
    assert "css/app.css?v=abc1234" in r.text
    assert "js/app.js?v=abc1234" in r.text
    assert "no-cache" in r.headers.get("Cache-Control", "")


def test_static_assets_revalidate(client):
    """Les assets statiques du front sont servis en no-cache (revalidation ETag)
    → un module modifié est toujours re-téléchargé après déploiement."""
    r = client.get("/css/app.css")
    assert r.status_code == 200
    assert "no-cache" in r.headers.get("Cache-Control", "")
    assert r.headers.get("ETag")  # validateur présent pour les 304


def test_es_modules_revalidate(client):
    """OPS-2 : les modules ES importés relativement (jamais couverts par ?v=sha)
    revalident bien (no-cache) — un hotfix déployé n'est jamais masqué par le
    cache navigateur."""
    for path in ("/js/views/subscription.js", "/js/components/dynform.js",
                 "/guide/app.js"):
        r = client.get(path)
        assert r.status_code == 200, path
        cc = r.headers.get("Cache-Control", "")
        assert "no-cache" in cc and "must-revalidate" in cc, (path, cc)
        assert r.headers.get("ETag"), path


def test_static_images_cache_long(client):
    """Les images/polices (immuables ou peu critiques) restent en cache long :
    inutile de les revalider à chaque vue (OPS-2 : distinct du code)."""
    r = client.get("/guide/icon-192.png")
    assert r.status_code == 200
    cc = r.headers.get("Cache-Control", "")
    assert "max-age=2592000" in cc and "no-cache" not in cc


def test_service_worker_carries_deploy_version(client, monkeypatch):
    """Le SHA du déploiement est injecté dans le nom des caches du service worker
    (le placeholder est toujours remplacé → busting auto à chaque déploiement)."""
    monkeypatch.setenv("CASAGUIDE_ASSET_VERSION", "deadbee")
    r = client.get("/guide/sw.js")
    assert r.status_code == 200
    assert "__ASSET_VERSION__" not in r.text
    assert "deadbee" in r.text


def test_guide_page_versions_local_assets(client):
    """La page guide voyageur (SSR) porte ?v=<sha> sur guide.css et app.js."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=owner["headers"],
               json={"content": {"checkin_from": "16:00"}, "is_visible": True,
                     "completed": True})
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})
    r = client.get(f"/g/{token}")
    assert r.status_code == 200
    assert "/guide/guide.css?v=" in r.text
    assert "/guide/app.js?v=" in r.text


# ── Cahier « équipe d'entretien » + étanchéité guest/staff (M-13) ─────────────

def test_staff_and_guest_are_watertight_both_ways(client):
    """INVARIANT 7 : les sections 'staff' ne sortent JAMAIS sur /g ni /g/data ;
    les sections 'guest' ne sortent JAMAIS sur /s. Testé dans les deux sens."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, gtoken, staff_token = prop["id"], prop["guide_token"], prop["staff_token"]
    # Le staff_token est un second lien secret, distinct du lien voyageur
    assert len(staff_token) >= 32 and staff_token != gtoken

    # Contenu voyageur (guest) et contenu équipe d'entretien (staff)
    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=owner["headers"],
               json={"content": {"checkin_from": "16:00"}, "body_md": "Arrivée GUESTMARK",
                     "is_visible": True, "completed": True})
    client.put(f"/api/properties/{pid}/sections/S_checklist", headers=owner["headers"],
               json={"content": {"tasks": [{"task": "Nettoyer STAFFMARK", "details": "robot piscine"}]},
                     "is_visible": True, "completed": True})
    client.put(f"/api/properties/{pid}/sections/S_special", headers=owner["headers"],
               json={"content": {"wishes": "Arroser les plantes WISHMARK"}, "is_visible": True})

    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    # ── Sens 1 : /g et /g/data ne contiennent QUE du 'guest' ─────────────────
    page = client.get(f"/g/{gtoken}")
    assert page.status_code == 200
    assert "GUESTMARK" in page.text
    assert "STAFFMARK" not in page.text and "WISHMARK" not in page.text
    data = client.get(f"/g/{gtoken}/data")
    codes = {s["code"] for s in data.json()["sections"]}
    assert "A_checkin" in codes
    assert not any(c.startswith("S_") for c in codes)  # aucune section staff
    assert "STAFFMARK" not in data.text and "WISHMARK" not in data.text

    # ── Sens 2 : /s ne contient QUE du 'staff' (jamais guest, secrets, POI) ───
    s = client.get(f"/s/{staff_token}")
    assert s.status_code == 200
    assert "text/html" in s.headers["content-type"]
    assert s.headers["X-Robots-Tag"].startswith("noindex")
    assert "charset=utf-8" in s.headers["content-type"]
    assert "STAFFMARK" in s.text and "WISHMARK" in s.text
    assert "Arroser les plantes" in s.text          # accents/UTF-8 préservés
    assert "GUESTMARK" not in s.text                # aucune section voyageur
    assert 'id="map"' not in s.text                 # jamais de carte
    assert "secret-slot" not in s.text              # jamais d'emplacement secret


def test_staff_cahier_accessible_in_draft(client):
    """Le cahier /s est accessible AVANT publication (l'équipe prépare en amont),
    alors que le guide voyageur /g reste 404 tant que le logement est en brouillon."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, gtoken, staff_token = prop["id"], prop["guide_token"], prop["staff_token"]
    assert prop["status"] == "draft"

    client.put(f"/api/properties/{pid}/sections/S_checklist", headers=owner["headers"],
               json={"content": {"tasks": [{"task": "Tâche DRAFTMARK"}]}, "is_visible": True})

    s = client.get(f"/s/{staff_token}")
    assert s.status_code == 200 and "DRAFTMARK" in s.text
    # Le guide voyageur, lui, n'est pas encore servi
    assert client.get(f"/g/{gtoken}").status_code == 404

    # Token inconnu → 404 HTML propre (on ne révèle rien)
    nf = client.get("/s/inconnu00000000000000000000")
    assert nf.status_code == 404
    assert "text/html" in nf.headers["content-type"]
    assert "introuvable" in nf.text.lower()


def test_staff_cahier_never_exposes_secrets(client):
    """Même renseignés, wifi et code boîte à clés n'apparaissent jamais sur /s."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, staff_token = prop["id"], prop["staff_token"]
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_ssid": "Reseau", "wifi_pass": "MotDePasseStaffXYZ",
                     "keybox_code": "9137"})
    client.put(f"/api/properties/{pid}/sections/S_checklist", headers=owner["headers"],
               json={"content": {"tasks": [{"task": "x"}]}, "is_visible": True})
    s = client.get(f"/s/{staff_token}")
    assert s.status_code == 200
    assert "MotDePasseStaffXYZ" not in s.text and "9137" not in s.text


def test_staff_media_watertight(client):
    """Un média de section 'staff' est servi sur /s mais JAMAIS sur /g, et
    n'apparaît pas dans /g/data (invariant 7 étendu aux médias, M-12)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, gtoken, staff_token = prop["id"], prop["guide_token"], prop["staff_token"]

    sm = _upload(client, owner["headers"], pid, section_code="S_welcome_pack",
                 caption="Panier de bienvenue").json()
    client.put(f"/api/properties/{pid}/sections/S_welcome_pack", headers=owner["headers"],
               json={"content": {"contents": "café + eau + petit mot"}, "is_visible": True})
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    # Servi sur le cahier staff
    fs = client.get(f"/s/{staff_token}/media/{sm['id']}")
    assert fs.status_code == 200 and fs.headers["content-type"] == "image/png"
    # Jamais servi sur le guide voyageur (média d'une section staff)
    assert client.get(f"/g/{gtoken}/media/{sm['id']}").status_code == 404
    # Absent des données publiques voyageur (ni section staff, ni média logement)
    data = client.get(f"/g/{gtoken}/data").json()
    assert not any(c.startswith("S_") for c in {s["code"] for s in data["sections"]})
    assert data["media"] == []


def _set_grandfather(email: str, value: bool) -> None:
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute(
            """UPDATE subscriptions SET staff_grandfathered = %s
               WHERE owner_id = (SELECT id FROM owners WHERE email = %s)""",
            (value, email))
        conn.commit()


def test_staff_guide_gated_to_pro_with_grandfather(client):
    """Gating V2-18b : le cahier /s/ est servi sous essai (aperçu) et Pro, verrouillé
    sous solo/gratuit — sauf clause de grand-père (invariant 3). Jamais d'erreur
    brute : une page sobre d'upsell (pas un 500)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, staff_token = prop["id"], prop["staff_token"]
    client.put(f"/api/properties/{pid}/sections/S_checklist", headers=owner["headers"],
               json={"content": {"tasks": [{"task": "Aérer"}]}, "is_visible": True})

    # Essai (à l'inscription) : aperçu → cahier servi.
    r = client.get(f"/s/{staff_token}")
    assert r.status_code == 200 and "Aérer" in r.text

    # Solo : verrouillé (page sobre, jamais de contenu du cahier).
    set_owner_plan(owner["email"], "solo")
    _set_grandfather(owner["email"], False)
    locked = client.get(f"/s/{staff_token}")
    assert locked.status_code == 200
    assert "offre" in locked.text.lower() and "Pro" in locked.text
    assert "Aérer" not in locked.text

    # Pro : de nouveau servi.
    set_owner_plan(owner["email"], "pro")
    assert "Aérer" in client.get(f"/s/{staff_token}").text

    # Gratuit grand-périsé : servi malgré le plan (invariant 3).
    set_owner_plan(owner["email"], "free")
    _set_grandfather(owner["email"], True)
    assert "Aérer" in client.get(f"/s/{staff_token}").text


def test_staff_section_edit_gated_to_pro(client):
    """L'édition d'une section du cahier équipe suit le même droit : refus 402
    `staff_locked` (intercepté par handlePlanLimit côté front) sous solo, autorisé
    sous Pro / grand-père. Les sections voyageur ne sont jamais bloquées."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]

    set_owner_plan(owner["email"], "solo")
    _set_grandfather(owner["email"], False)
    r = client.put(f"/api/properties/{pid}/sections/S_checklist",
                   headers=owner["headers"],
                   json={"content": {"tasks": [{"task": "x"}]}, "is_visible": True})
    assert r.status_code == 402 and r.json()["detail"]["code"] == "staff_locked"
    # Une section voyageur reste éditable sous solo (pas de gating staff).
    g = client.put(f"/api/properties/{pid}/sections/A_checkin",
                   headers=owner["headers"], json={"content": {"checkin_from": "16:00"}})
    assert g.status_code == 200

    # Grand-père → l'édition staff repasse.
    _set_grandfather(owner["email"], True)
    r2 = client.put(f"/api/properties/{pid}/sections/S_checklist",
                    headers=owner["headers"],
                    json={"content": {"tasks": [{"task": "y"}]}, "is_visible": True})
    assert r2.status_code == 200


def test_property_stats_excludes_staff_sections(client):
    """La complétude du guide (dashboard) ne compte QUE les sections voyageur :
    compléter une section staff ne fait pas bouger le pourcentage voyageur."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    # 46 sections voyageur au catalogue ; les 5 sections staff n'y comptent pas
    s0 = client.get(f"/api/properties/{pid}/stats", headers=owner["headers"]).json()
    assert s0["sections_total"] == 46

    # Compléter une section staff ne change ni le total ni le pourcentage voyageur
    client.put(f"/api/properties/{pid}/sections/S_checklist", headers=owner["headers"],
               json={"content": {"tasks": [{"task": "x"}]}, "completed": True, "is_visible": True})
    s1 = client.get(f"/api/properties/{pid}/stats", headers=owner["headers"]).json()
    assert s1["sections_total"] == 46
    assert s1["sections_done"] == 0 and s1["completion_pct"] == 0


# ── Affiche « QR code à imprimer » (M-07) ────────────────────────────────────

def test_guide_poster_pdf(client):
    owner = register(client)
    prop = make_property(client, owner["headers"], name="Villa Mar Azul")
    pid = prop["id"]

    r = client.get(f"/api/properties/{pid}/guide-poster.pdf", headers=owner["headers"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert "attachment" in r.headers.get("content-disposition", "")
    assert r.content[:5] == b"%PDF-"

    # Variante A4
    r4 = client.get(f"/api/properties/{pid}/guide-poster.pdf?size=a4",
                    headers=owner["headers"])
    assert r4.status_code == 200 and r4.content[:5] == b"%PDF-"

    # Taille non prévue → 422 (validation Literal)
    assert client.get(f"/api/properties/{pid}/guide-poster.pdf?size=a3",
                      headers=owner["headers"]).status_code == 422

    # Réservé au propriétaire du logement (isolation multi-tenant) + auth requise
    intruder = register(client)
    assert client.get(f"/api/properties/{pid}/guide-poster.pdf",
                      headers=intruder["headers"]).status_code == 404
    assert client.get(f"/api/properties/{pid}/guide-poster.pdf").status_code == 401


def test_guide_poster_qr_encodes_public_guide_link(client, monkeypatch):
    """Le QR encode le lien PUBLIC du guide (/g/{token}) — jamais un secret."""
    from api.config import settings as api_settings
    monkeypatch.setattr(api_settings, "public_base_url", "https://casaguide.example")
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]

    # Secrets renseignés : ils ne doivent surtout pas finir dans le PDF
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_ssid": "Reseau", "wifi_pass": "Poster-Secret-Wifi"})
    r = client.get(f"/api/properties/{pid}/guide-poster.pdf", headers=owner["headers"])
    assert r.status_code == 200
    assert b"Poster-Secret-Wifi" not in r.content     # aucun secret dans le PDF

    # Le QR décode exactement l'URL publique du guide (vérif OpenCV si dispo)
    try:
        import cv2  # noqa: F401
        import numpy as np
        from pdf2image import convert_from_bytes  # noqa: F401
    except Exception:
        return  # dépendances de vérif d'image absentes : on s'arrête au PDF
    _assert_pdf_qr_decodes(r.content, f"https://casaguide.example/g/{token}")


def _assert_pdf_qr_decodes(pdf_bytes: bytes, expected: str) -> None:  # pragma: no cover
    import cv2
    import numpy as np
    from pdf2image import convert_from_bytes
    img = convert_from_bytes(pdf_bytes, dpi=200)[0]
    arr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    data, _pts, _ = cv2.QRCodeDetector().detectAndDecode(arr)
    assert data == expected, f"QR décodé={data!r}"


# ── Multilingue FR/EN/ES (M-09, §9) ──────────────────────────────────────────

def _publish_guide_with_content(client, headers, pid):
    """Enrichit, arbitre des POI, saisit une section visible, puis publie.
    Renvoie une fois la (re)traduction de fond terminée (TestClient synchrone)."""
    _enrich_and_wait(client, headers, pid)
    pois = client.get(f"/api/properties/{pid}/pois", headers=headers).json()
    by_name = {p["name"]: p for p in pois}
    client.post(f"/api/properties/{pid}/pois/{by_name['Hospital Universitario de Torrevieja']['id']}/approve",
                headers=headers)
    # La Marejada : POI 'edited' porteur d'une description IA + d'un coup de cœur
    client.patch(f"/api/properties/{pid}/pois/{by_name['La Marejada']['id']}",
                 headers=headers, json={"owner_comment": "Notre coup de cœur"})
    # Section visible avec texte libre + champ structuré (heure)
    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=headers,
               json={"content": {"checkin_from": "16:00"},
                     "body_md": "Arrivée dès 16h, clés dans la boîte.",
                     "is_visible": True, "completed": True})
    pub = client.patch(f"/api/properties/{pid}", headers=headers,
                       json={"status": "published"})
    assert pub.status_code == 200
    return by_name


def test_publish_generates_translations_and_serves_es(client):
    LAST_TRANSLATOR.calls.clear()
    owner = register(client)
    set_owner_plan(owner["email"], "pro")  # multilingue autorisé (langs=5, V2-05a)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)

    # La publication a rempli published_langs (pilote le sélecteur)
    p = client.get(f"/api/properties/{pid}", headers=owner["headers"]).json()
    assert set(p["published_langs"]) == {"en", "es"}

    # ── Page HTML espagnole ───────────────────────────────────────────────────
    es = client.get(f"/g/{token}?lang=es")
    assert es.status_code == 200
    assert 'lang="es"' in es.text
    assert "Tu guía de estancia" in es.text          # libellé fixe localisé
    assert "[es] Arrivée dès 16h, clés dans la boîte." in es.text  # body traduit
    assert "[es] Notre coup de cœur" in es.text       # coup de cœur POI traduit
    # Champ structuré (heure) inchangé — jamais traduit
    assert "16:00" in es.text
    assert "[es] 16:00" not in es.text

    # ── JSON /data espagnol ───────────────────────────────────────────────────
    data = client.get(f"/g/{token}/data?lang=es").json()
    assert data["lang"] == "es"
    checkin = next(s for s in data["sections"] if s["code"] == "A_checkin")
    assert checkin["body_md"] == "[es] Arrivée dès 16h, clés dans la boîte."
    assert checkin["content"]["checkin_from"] == "16:00"   # structuré : intact
    resto = next(x for x in data["pois"] if x["name"] == "La Marejada")
    assert resto["owner_comment"] == "[es] Notre coup de cœur"
    assert resto["description_md"].startswith("[es] ")     # description IA traduite

    # ── Repli élégant : langue non publiée / absente → français, jamais de trou ─
    fr = client.get(f"/g/{token}").text
    assert "Votre guide de séjour" in fr
    assert "Arrivée dès 16h, clés dans la boîte." in fr and "[es]" not in fr
    de = client.get(f"/g/{token}?lang=de").text        # 'de' non publié → fr
    assert 'lang="fr"' in de and "[es]" not in de


def test_languages_endpoint_lists_only_published(client):
    """`GET /languages` (V2-21a) : uniquement les langues publiées du registre,
    ordonnées par sort_order ; jamais les brouillons (nl/de/it/sq)."""
    r = client.get("/languages")
    assert r.status_code == 200
    rows = r.json()
    codes = [x["code"] for x in rows]
    assert codes == ["fr", "en", "es"]                 # publiées, dans l'ordre
    assert all(x["published"] is True for x in rows)
    assert {"nl", "de", "it", "sq"}.isdisjoint(codes)  # brouillons invisibles
    fr = next(x for x in rows if x["code"] == "fr")
    assert fr["name_native"] == "Français"


def _set_language_status(code: str, status: str) -> None:
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("UPDATE languages SET status = %s WHERE code = %s",
                     (status, code))
        conn.commit()


def test_unpublishing_a_language_removes_it_everywhere(client):
    """TEST CLÉ V2-21a : passer une langue de `published` à `draft` EN BASE la fait
    disparaître partout (endpoint, sélecteur du guide, /data) SANS redéploiement —
    le registre est la source unique (invariant 8 étendu aux langues)."""
    LAST_TRANSLATOR.calls.clear()
    owner = register(client)
    set_owner_plan(owner["email"], "pro")
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)

    # État de départ : 'es' publiée → présente dans l'endpoint, le sélecteur et /data.
    assert "es" in [x["code"] for x in client.get("/languages").json()]
    assert 'data-lang="es"' in client.get(f"/g/{token}").text
    assert "es" in client.get(f"/g/{token}/data").json()["property"]["published_langs"]

    try:
        _set_language_status("es", "draft")   # dépublication à chaud, sans redéploiement

        # 1) Endpoint public : 'es' a disparu.
        assert "es" not in [x["code"] for x in client.get("/languages").json()]
        # 2) Sélecteur du guide (SSR) : plus de lien ?lang=es.
        html = client.get(f"/g/{token}").text
        assert 'data-lang="es"' not in html
        # 3) /data : published_langs filtré par le registre.
        assert "es" not in client.get(f"/g/{token}/data").json()["property"]["published_langs"]
        # 4) ?lang=es demandé explicitement → repli élégant sur la source (fr).
        forced = client.get(f"/g/{token}?lang=es")
        assert 'lang="fr"' in forced.text and "[es]" not in forced.text
    finally:
        _set_language_status("es", "published")  # restauration pour les autres tests


def test_static_ui_labels_served_for_published_language(client):
    """V2-21a volet 2 — livraison : le SSR sert les libellés STATIQUES traduits
    (ui_translations) pour une langue publiée supplémentaire ; le non-traduit
    retombe sur le FR. Test de bout en bout via l'endpoint public /g."""
    owner = register(client)
    set_owner_plan(owner["email"], "pro")
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)

    try:
        with psycopg.connect(settings.db_dsn) as conn:
            # Publie 'de' au registre + ajoute 'de' aux langues du logement.
            conn.execute("UPDATE languages SET status='published' WHERE code='de'")
            conn.execute(
                "UPDATE properties SET published_langs = "
                "array(SELECT DISTINCT unnest(published_langs || ARRAY['de'])) "
                "WHERE id = %s", (pid,))
            # Libellés statiques traduits (comme après un i18n_import).
            for key, text in [("ui.eyebrow", "Ihr Aufenthaltsführer"),
                              ("chapter.A", "Ankunft & Abreise")]:
                conn.execute(
                    "INSERT INTO ui_translations (lang, key, text) VALUES "
                    "('de', %s, %s) ON CONFLICT (lang, key) DO UPDATE SET "
                    "text = EXCLUDED.text", (key, text))
            conn.commit()

        de = client.get(f"/g/{token}?lang=de")
        assert de.status_code == 200
        assert 'lang="de"' in de.text
        assert "Ihr Aufenthaltsführer" in de.text          # libellé UI overlayé
        assert "Ankunft &amp; Abreise" in de.text          # chapitre overlayé (échappé)
        # Le sélecteur propose bien 'de' (registre + published_langs du logement).
        assert 'data-lang="de"' in de.text
        # Un libellé non traduit retombe sur le FR (repli, jamais de trou).
        assert "Tous les numéros utiles" in de.text or "numéros" in de.text
        # Non-régression : le rendu FR n'est pas contaminé par l'overlay 'de'.
        assert "Ihr Aufenthaltsführer" not in client.get(f"/g/{token}").text
    finally:
        with psycopg.connect(settings.db_dsn) as conn:
            conn.execute("DELETE FROM ui_translations WHERE lang='de'")
            conn.execute("UPDATE languages SET status='draft' WHERE code='de'")
            conn.commit()


def test_translation_cost_recorded_and_no_secret_translated(client):
    owner = register(client)
    set_owner_plan(owner["email"], "pro")  # multilingue autorisé (V2-05a)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    # Secret wifi : ne doit jamais transiter par la traduction ni le guide
    client.put(f"/api/properties/{pid}/secrets", headers=owner["headers"],
               json={"wifi_ssid": "VillaMarAzul", "wifi_pass": "SecretWifi42"})
    _publish_guide_with_content(client, owner["headers"], pid)

    # Coûts comptabilisés (operation='translate') — invariant 6
    with psycopg.connect(settings.db_dsn) as conn:
        rows = conn.execute(
            "SELECT operation, count(*) AS n FROM api_costs "
            "WHERE property_id = %s GROUP BY operation", (pid,)).fetchall()
    ops = {op: n for op, n in rows}
    assert ops.get("translate", 0) >= 1

    # Aucun secret dans le guide traduit
    es = client.get(f"/g/{token}?lang=es").text
    assert "SecretWifi42" not in es
    # Le secret n'a jamais été soumis au traducteur
    for batch in LAST_TRANSLATOR.calls:
        assert not any("SecretWifi42" in v for v in batch.values())


def test_translation_is_stale_and_retranslation_is_targeted(client):
    owner = register(client)
    set_owner_plan(owner["email"], "pro")  # multilingue autorisé (V2-05a)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)

    # Après publication : tout est à jour
    st = client.get(f"/api/properties/{pid}/translation-status",
                    headers=owner["headers"]).json()
    assert st["up_to_date"] is True and st["outdated"] == 0
    assert set(st["langs"]) == {"en", "es"}

    # Édition d'une SEULE section → ses traductions deviennent périmées
    client.put(f"/api/properties/{pid}/sections/A_checkin", headers=owner["headers"],
               json={"content": {"checkin_from": "17:00"},
                     "body_md": "Nouvel horaire : arrivée dès 17h.",
                     "is_visible": True, "completed": True})
    st2 = client.get(f"/api/properties/{pid}/translation-status",
                     headers=owner["headers"]).json()
    assert st2["outdated"] > 0
    # La langue es n'est plus totalement à jour (1 section périmée)
    assert st2["langs"]["es"]["stale"] >= 1

    # Le guide es retombe sur le français pour la section périmée (pas d'info obsolète)
    es_stale = client.get(f"/g/{token}?lang=es").text
    assert "Nouvel horaire : arrivée dès 17h." in es_stale   # source fr affichée
    assert "[es] Nouvel horaire" not in es_stale

    # Re-traduction ciblée : ne retraite QUE le périmé
    LAST_TRANSLATOR.calls.clear()
    r = client.post(f"/api/properties/{pid}/translate", headers=owner["headers"])
    assert r.status_code == 202
    # Deux appels au plus (en + es), chacun ne portant QUE le segment ré-édité
    assert len(LAST_TRANSLATOR.calls) <= 2
    for batch in LAST_TRANSLATOR.calls:
        assert all("Nouvel horaire" in v for v in batch.values())

    st3 = client.get(f"/api/properties/{pid}/translation-status",
                     headers=owner["headers"]).json()
    assert st3["up_to_date"] is True
    es_fresh = client.get(f"/g/{token}?lang=es").text
    assert "[es] Nouvel horaire : arrivée dès 17h." in es_fresh


# ── V2-41 : le badge de traductions dit vrai (parité stricte du prédicat) ─────

def _dict_conn():
    return psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row)


def test_translation_status_orphan_fresh_row_never_masks_a_stale_element(client):
    """LE CŒUR (V2-41) : une ligne de traduction FRAÎCHE ORPHELINE (son parent a perdu
    son texte à une purge, mais la ligne subsiste) ne doit JAMAIS masquer un élément
    réellement périmé. Avant le correctif, `translation_status` la comptait fraîche puis
    plafonnait `fresh = min(fresh, total)` → « à jour » MENSONGER (rouge sur l'ancien
    code, vert sur le neuf)."""
    owner = register(client)
    pid = make_property(client, owner["headers"])["id"]
    with _dict_conn() as conn:
        # Section guest À TEXTE, dont la traduction 'es' est PÉRIMÉE.
        sid = conn.execute(
            "INSERT INTO property_sections (property_id, template_code, content, body_md) "
            "VALUES (%s, 'A_checkin', '{}'::jsonb, 'Arrivée dès 16h') RETURNING id",
            (pid,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO section_translations (section_id, lang, body_md, is_stale) "
            "VALUES (%s, 'es', '[es] Arrivée', TRUE)", (sid,))
        # ORPHELINE : POI retenu SANS texte (description/coup de cœur NULL) mais avec
        # une traduction 'es' encore FRAÎCHE (relique d'une purge de description).
        poid = conn.execute(
            "INSERT INTO pois (property_id, category_code, name, geom, source, status, "
            "description_md, owner_comment) VALUES (%s, 'restaurant', 'Ex-resto', "
            "ST_SetSRID(ST_MakePoint(-0.7,37.9),4326), 'owner', 'approved', NULL, NULL) "
            "RETURNING id", (pid,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO poi_translations (poi_id, lang, description_md, is_stale) "
            "VALUES (%s, 'es', '[es] fantôme', FALSE)", (poid,))
        conn.commit()
        st = repo.translation_status(conn, pid, ["es"])
    assert st["total"] == 1                 # seule la section à texte compte
    assert st["up_to_date"] is False        # la périmée n'est PLUS masquée
    assert st["outdated"] == 1
    assert st["langs"]["es"] == {"fresh": 0, "stale": 1}


def test_translation_status_lone_orphan_counts_nothing(client):
    """Une orpheline SEULE (parent sans texte, ligne fraîche) ne compte NI au total, NI
    aux fraîches, NI aux périmées — total juste, badge « aucun texte à traduire »."""
    owner = register(client)
    pid = make_property(client, owner["headers"])["id"]
    with _dict_conn() as conn:
        poid = conn.execute(
            "INSERT INTO pois (property_id, category_code, name, geom, source, status, "
            "description_md, owner_comment) VALUES (%s, 'restaurant', 'Ex', "
            "ST_SetSRID(ST_MakePoint(-0.7,37.9),4326), 'owner', 'approved', NULL, NULL) "
            "RETURNING id", (pid,)).fetchone()["id"]
        conn.execute("INSERT INTO poi_translations (poi_id, lang, is_stale) "
                     "VALUES (%s, 'es', FALSE)", (poid,))
        conn.commit()
        st = repo.translation_status(conn, pid, ["es"])
    assert st["total"] == 0 and st["outdated"] == 0 and st["up_to_date"] is True
    assert st["langs"]["es"] == {"fresh": 0, "stale": 0}


def test_translation_status_predicate_parity_ignores_staff_and_rejected(client):
    """Parité stricte total ⇄ fraîches : une section STAFF ou un POI REJETÉ, même avec
    une ligne de traduction fraîche, ne comptent RIEN — ni au total, ni aux fraîches."""
    owner = register(client)
    pid = make_property(client, owner["headers"])["id"]
    with _dict_conn() as conn:
        # Section STAFF (audience='staff') à texte + traduction fraîche.
        sid = conn.execute(
            "INSERT INTO property_sections (property_id, template_code, body_md) "
            "VALUES (%s, 'S_checklist', 'Check-list') RETURNING id", (pid,)).fetchone()["id"]
        conn.execute("INSERT INTO section_translations (section_id, lang, is_stale) "
                     "VALUES (%s, 'es', FALSE)", (sid,))
        # POI REJETÉ à texte + traduction fraîche.
        poid = conn.execute(
            "INSERT INTO pois (property_id, category_code, name, geom, source, status, "
            "description_md) VALUES (%s, 'restaurant', 'Rej', "
            "ST_SetSRID(ST_MakePoint(-0.7,37.9),4326), 'owner', 'rejected', 'desc') "
            "RETURNING id", (pid,)).fetchone()["id"]
        conn.execute("INSERT INTO poi_translations (poi_id, lang, is_stale) "
                     "VALUES (%s, 'es', FALSE)", (poid,))
        conn.commit()
        st = repo.translation_status(conn, pid, ["es"])
    assert st["total"] == 0 and st["outdated"] == 0
    assert st["langs"]["es"]["fresh"] == 0


# ── V2-42 : titre de rubrique personnalisable par logement ───────────────────

def _put_pool(client, headers, pid, title):
    r = client.put(f"/api/properties/{pid}/sections/B_pool", headers=headers,
                   json={"content": {}, "body_md": "Barbecue au fond du jardin.",
                         "is_visible": True, "completed": True,
                         "title_override": title})
    assert r.status_code == 200, r.text
    return r.json()


def test_section_title_override_fr_render_and_empty_is_byte_identical(client):
    """V2-42 : le titre personnalisé remplace le nom du modèle au rendu FR (le mot
    « jacuzzi » du modèle disparaît) ; vidé → rendu BYTE-IDENTIQUE à aujourd'hui."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    secs = client.get(f"/api/properties/{pid}/sections",
                      headers=owner["headers"]).json()["sections"]
    model = next(s for s in secs if s["code"] == "B_pool")["name_i18n"]["fr"]
    assert "jacuzzi" in model.lower()          # le CONSTAT : le modèle promet un jacuzzi

    _put_pool(client, owner["headers"], pid, None)   # sans override
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})
    page_model = client.get(f"/g/{token}").text
    assert f"<h3>{model}</h3>" in page_model    # titre du modèle rendu (aujourd'hui)

    # Avec override → le titre du modèle DISPARAÎT (name_i18n ignoré), jacuzzi parti.
    _put_pool(client, owner["headers"], pid, "Piscine & barbecue")
    page_over = client.get(f"/g/{token}").text
    assert "<h3>Piscine &amp; barbecue</h3>" in page_over
    assert model not in page_over and "jacuzzi" not in page_over.lower()

    # Vidage (chaîne blanche → NULL) → rendu byte-identique au cas sans override.
    _put_pool(client, owner["headers"], pid, "   ")
    assert client.get(f"/g/{token}").text == page_model


def test_section_title_override_translated_repli_and_marks_stale(client):
    """V2-42 : l'override voyage dans le pipeline de traduction (guide EN porte
    l'override TRADUIT) ; l'éditer périme la traduction (marquage V2-41) et le guide
    EN retombe alors sur la SOURCE (repli élégant, jamais un titre traduit périmé)."""
    owner = register(client)
    set_owner_plan(owner["email"], "pro")   # multilingue autorisé (V2-05a)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _put_pool(client, owner["headers"], pid, "Piscine & barbecue")
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})   # publier → traduit (FakeTranslator)

    en = client.get(f"/g/{token}?lang=en").text
    assert "<h3>[en] Piscine &amp; barbecue</h3>" in en   # override TRADUIT rendu
    assert "jacuzzi" not in en.lower() and "Hot tub" not in en   # nom du modèle EN ignoré

    # Éditer l'override → ses traductions deviennent périmées (le marquage existant
    # l'attrape : c'est ce que le bandeau V2-41 « Retraduire maintenant » proposera).
    _put_pool(client, owner["headers"], pid, "Piscine et grill")
    st = client.get(f"/api/properties/{pid}/translation-status",
                    headers=owner["headers"]).json()
    assert st["outdated"] > 0

    # Avant re-traduction, le guide EN retombe sur la SOURCE (jamais la trad périmée).
    en2 = client.get(f"/g/{token}?lang=en").text
    assert "<h3>Piscine et grill</h3>" in en2
    assert "[en] Piscine &amp; barbecue" not in en2


def test_section_title_override_validation_trims_and_bounds(client):
    """Validation (V2-42) : trim ; blanc → NULL ; > 80 caractères → 422."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    got = _put_pool(client, owner["headers"], pid, "  Piscine & barbecue  ")
    assert got["title_override"] == "Piscine & barbecue"     # trimé
    assert _put_pool(client, owner["headers"], pid, "")["title_override"] is None
    too_long = "x" * 81
    r = client.put(f"/api/properties/{pid}/sections/B_pool", headers=owner["headers"],
                   json={"content": {}, "body_md": "x", "is_visible": True,
                         "completed": True, "title_override": too_long})
    assert r.status_code == 422


def test_translate_excluded_from_enrich_quota(client):
    """Traduire ne consomme pas le quota d'enrichissement (M-09). Plan solo
    (enrich_quota=3, langs=5 → traduction autorisée)."""
    owner = register(client)
    set_owner_plan(owner["email"], "solo")
    prop = make_property(client, owner["headers"])
    pid = prop["id"]
    # Consomme tout le quota d'enrichissement du plan solo (3 jobs)
    for _ in range(3):
        _enrich_and_wait(client, owner["headers"], pid)
    # Plusieurs traductions n'entament pas ce quota (jobs trigger='translate')
    for _ in range(3):
        assert client.post(f"/api/properties/{pid}/translate",
                           headers=owner["headers"]).status_code == 202
    # Un enrichissement supplémentaire reste refusé (quota solo = 3) → 402
    r = client.post(f"/api/properties/{pid}/enrich", headers=owner["headers"],
                    json={"trigger": "refresh"})
    assert r.status_code == 402
    assert r.json()["detail"]["code"] == "quota_exceeded"


# ── V2-05a : plans & quotas appliqués côté serveur (volet 2) ─────────────────

def test_property_quota_402_then_more_on_pro(client):
    """Le plan gratuit plafonne à 1 logement (402 `quota_exceeded`) ; le passage
    en Pro relève le plafond à 6 (grille V2-18b, l'add-on le monte au-delà)."""
    owner = register(client)
    set_owner_plan(owner["email"], "free")          # free : max_properties = 1
    make_property(client, owner["headers"])         # 1er logement : OK (201)
    second = client.post("/api/properties", headers=owner["headers"],
                         json={"name": "Second", "address_line1": "Rue X",
                               "city": "Ville", "country_code": "ES"})
    assert second.status_code == 402
    body = second.json()
    assert body["detail"]["code"] == "quota_exceeded"
    assert "offre" in body["detail"]["message"].lower()   # message FR affichable

    set_owner_plan(owner["email"], "pro")           # 6 logements inclus
    ok = client.post("/api/properties", headers=owner["headers"],
                     json={"name": "Second", "address_line1": "Rue X",
                           "city": "Ville", "country_code": "ES"})
    assert ok.status_code == 201


def test_all_plans_publish_translations_langs_uncapped(client):
    """Grille V2-18b : le plafond de langues est supprimé sur TOUS les plans
    (`features.langs='all'`). Même le plan gratuit publie désormais ses
    traductions, et /translate n'est plus refusé pour cause de plafond."""
    LAST_TRANSLATOR.calls.clear()
    owner = register(client)
    set_owner_plan(owner["email"], "free")          # free : langs = 'all' désormais
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)

    p = client.get(f"/api/properties/{pid}", headers=owner["headers"]).json()
    assert set(p["published_langs"]) == {"en", "es"}   # langues publiées
    assert LAST_TRANSLATOR.calls != []                 # traducteur bien sollicité

    # /translate accepté (plus de refus 402 par plafond de langues)
    r = client.post(f"/api/properties/{pid}/translate", headers=owner["headers"])
    assert r.status_code == 202

    # Le guide sert bien la version traduite
    es = client.get(f"/g/{token}?lang=es").text
    assert 'lang="es"' in es and "[es] " in es


def test_downgrade_preserves_data_and_existing_translations(client):
    """Un downgrade ne supprime RIEN (invariant 1) : logements et traductions
    déjà publiées restent lisibles/servis ; seule la création de NOUVEAU contenu
    est bloquée, et aucune nouvelle traduction n'est régénérée."""
    owner = register(client)
    set_owner_plan(owner["email"], "pro")
    p1 = make_property(client, owner["headers"])
    make_property(client, owner["headers"], name="Second")   # 2 logements (pro)
    pid, token = p1["id"], p1["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)
    assert set(client.get(f"/api/properties/{pid}",
                          headers=owner["headers"]).json()["published_langs"]) == {"en", "es"}

    set_owner_plan(owner["email"], "free")          # ── DOWNGRADE ──

    # 1) Aucune donnée supprimée : les 2 logements restent listés et lisibles
    props = client.get("/api/properties", headers=owner["headers"]).json()
    assert len(props) == 2
    assert client.get(f"/api/properties/{pid}", headers=owner["headers"]).status_code == 200

    # 2) Créer un logement de plus est refusé (quota free = 1, déjà dépassé)
    over = client.post("/api/properties", headers=owner["headers"],
                       json={"name": "Trop", "address_line1": "X", "city": "Y",
                             "country_code": "ES"})
    assert over.status_code == 402

    # 3) Les traductions déjà publiées restent servies (jamais effacées)
    es = client.get(f"/g/{token}?lang=es")
    assert 'lang="es"' in es.text and "[es] " in es.text

    # 4) Re-publier en free ne régénère ni n'efface les traductions existantes
    LAST_TRANSLATOR.calls.clear()
    rep = client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                       json={"status": "published"})
    assert rep.status_code == 200
    assert LAST_TRANSLATOR.calls == []              # aucune (re)traduction lancée
    assert set(client.get(f"/api/properties/{pid}",
                          headers=owner["headers"]).json()["published_langs"]) == {"en", "es"}


def test_watermark_present_on_trial_and_solo_absent_on_pro(client):
    """Le pied de page « Créé avec Holaguia » apparaît sur ESSAI et SOLO
    (features.watermark, décision 25/07 — le watermark est l'échelle de la
    marque) ; seul PRO en est exempt. La marque disparaît uniquement en Pro."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)

    # Essai (plan 'trial' → watermark)
    set_owner_plan(owner["email"], "trial")
    trial_html = client.get(f"/g/{token}").text
    assert "Créé avec Holaguia" in trial_html
    assert 'class="watermark"' in trial_html

    # Solo (payant mais avec watermark désormais)
    set_owner_plan(owner["email"], "solo")
    solo_html = client.get(f"/g/{token}").text
    assert "Créé avec Holaguia" in solo_html

    # Pro (marque blanche du pied de page)
    set_owner_plan(owner["email"], "pro")
    pro_html = client.get(f"/g/{token}").text
    assert "Créé avec Holaguia" not in pro_html


def test_plans_catalogue_is_public_and_from_db(client):
    """`GET /api/plans` sert le catalogue (sans auth) — prix lus en base, jamais
    codés en dur côté front."""
    r = client.get("/api/plans")
    assert r.status_code == 200
    by_id = {p["id"]: p for p in r.json()}
    # V2-18a : le catalogue expose aussi le plan d'essai ('trial', non achetable).
    assert set(by_id) == {"trial", "free", "solo", "pro"}
    assert by_id["free"]["price_month_cts"] == 0
    assert by_id["trial"]["price_month_cts"] == 0
    assert by_id["trial"]["features"]["pdf_export"] is False   # verrou export (V2-14)
    # Grille V2-18b : Pro plafonné à 6 logements (+ add-on 3 €/mois), fin de l'illimité.
    assert by_id["pro"]["max_properties"] == 6
    assert by_id["pro"]["addon_property_price_cts"] == 300
    assert by_id["pro"]["price_month_cts"] == 2400
    # Plafond de langues supprimé sur tous les plans (langs='all' → illimité).
    assert by_id["solo"]["features"]["langs"] == "all"
    assert by_id["free"]["features"]["langs"] == "all"
    # Guide équipe : exclusif Pro (aperçu pendant l'essai).
    assert by_id["pro"]["features"]["staff_guide"] is True
    assert by_id["trial"]["features"]["staff_guide"] == "preview"
    assert by_id["solo"]["features"]["staff_guide"] is False
    # ordre par prix croissant puis id (déterministe malgré les deux prix 0)
    assert [p["id"] for p in r.json()] == ["free", "trial", "solo", "pro"]


def test_subscription_reports_plan_and_usage(client):
    """`GET /api/subscription` (auth) : plan courant + jauges d'utilisation."""
    assert client.get("/api/subscription").status_code == 401   # auth requise
    owner = register(client)
    make_property(client, owner["headers"])
    body = client.get("/api/subscription", headers=owner["headers"]).json()
    # Inscription = essai 21 j (V2-18a) : 3 logements ; langues illimitées (V2-18b).
    assert body["plan"]["id"] == "trial" and body["status"] == "trialing"
    assert body["on_trial"] is True and body["trial_expired"] is False
    assert body["trial_ends_at"] is not None
    assert body["usage"]["properties"] == {"used": 1, "limit": 3}
    assert body["usage"]["enrichments"]["limit"] == 3          # /logement/mois
    assert body["usage"]["langs"]["limit"] is None             # illimité (grille V2-18b)
    # Passage pro : 6 logements inclus (+ add-on), langues illimitées.
    set_owner_plan(owner["email"], "pro")
    body2 = client.get("/api/subscription", headers=owner["headers"]).json()
    assert body2["plan"]["id"] == "pro"
    assert body2["usage"]["properties"]["limit"] == 6
    assert body2["usage"]["langs"]["limit"] is None


# ── Essai : expiration → lecture seule (V2-18a) ──────────────────────────────

def _set_subscription(email, *, plan_id, status, trial_ends_at=None):
    """Écrit directement l'abonnement d'un compte de test (essai en cours/expiré,
    plan payant…). L'expiration est calculée à la lecture — il suffit de poser
    un `trial_ends_at` passé sur un abonnement 'trialing'."""
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute(
            """UPDATE subscriptions SET plan_id = %s, status = %s, trial_ends_at = %s
               WHERE owner_id = (SELECT id FROM owners WHERE email = %s)""",
            (plan_id, status, trial_ends_at, email))
        conn.commit()


def test_expired_trial_is_read_only_but_keeps_serving(client):
    """À l'expiration de l'essai : back-office en LECTURE SEULE (écritures → 403
    `trial_expired`), mais les lectures et le guide voyageur restent servis
    (rien n'est supprimé, invariant V2-18a). Souscrire réactive les écritures."""
    from datetime import datetime, timedelta, timezone
    owner = register(client)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)  # guide en ligne

    # Expiration de l'essai (échéance dans le passé).
    _set_subscription(owner["email"], plan_id="trial", status="trialing",
                      trial_ends_at=datetime.now(timezone.utc) - timedelta(days=1))

    # /me reflète l'expiration (pilote le bandeau front).
    me = client.get("/api/auth/me", headers=owner["headers"]).json()
    assert me["trial_expired"] is True and me["on_trial"] is False

    # Lectures TOUJOURS servies.
    assert client.get("/api/properties", headers=owner["headers"]).status_code == 200
    assert client.get(f"/api/properties/{pid}", headers=owner["headers"]).status_code == 200
    assert client.get(f"/api/properties/{pid}/sections",
                      headers=owner["headers"]).status_code == 200
    # Guide voyageur maintenu en ligne AVEC watermark (le guide devient la pub).
    g = client.get(f"/g/{token}")
    assert g.status_code == 200 and "Créé avec Holaguia" in g.text

    # Écritures REFUSÉES en 403 `trial_expired` (detail objet, comme le quota).
    def _assert_blocked(resp):
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["code"] == "trial_expired"

    _assert_blocked(client.post("/api/properties", headers=owner["headers"],
                                json={"name": "Autre", "address_line1": "X",
                                      "city": "Y", "country_code": "ES"}))
    _assert_blocked(client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                                 json={"status": "draft"}))
    _assert_blocked(client.put(f"/api/properties/{pid}/sections/A_checkin",
                               headers=owner["headers"],
                               json={"content": {}, "completed": True}))
    _assert_blocked(client.post(f"/api/properties/{pid}/enrich",
                                headers=owner["headers"], json={"trigger": "manual"}))
    _assert_blocked(client.delete(f"/api/properties/{pid}", headers=owner["headers"]))

    # Le logement n'a PAS été supprimé (la lecture le retrouve intact).
    assert client.get(f"/api/properties/{pid}",
                      headers=owner["headers"]).status_code == 200

    # Souscrire (webhook simulé : plan payant, statut actif) réactive les écritures.
    _set_subscription(owner["email"], plan_id="solo", status="active",
                      trial_ends_at=None)
    r = client.post("/api/properties", headers=owner["headers"],
                    json={"name": "Réactivé", "address_line1": "X", "city": "Y",
                          "country_code": "ES"})
    assert r.status_code == 201, r.text


# ── Fiche du logement éditable : (re)géocodage explicite (M-24) ──────────────

def test_geocode_endpoint_repositions_from_address(client):
    """POST /geocode re-localise depuis l'adresse et repasse geocode_source à
    'nominatim' (jamais automatique — c'est un geste explicite du propriétaire)."""
    from api.deps import get_geocoder
    app.dependency_overrides[get_geocoder] = lambda: (
        lambda prop: {"lat": 38.077, "lon": -0.703, "accuracy": "street",
                      "source": "nominatim"})
    try:
        owner = register(client)
        prop = make_property(client, owner["headers"])
        pid = prop["id"]
        r = client.post(f"/api/properties/{pid}/geocode", headers=owner["headers"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["accuracy"] == "street"
        assert body["property"]["lat"] == pytest.approx(38.077)
        assert body["property"]["lon"] == pytest.approx(-0.703)
        assert body["property"]["geocode_source"] == "nominatim"
    finally:
        app.dependency_overrides.pop(get_geocoder, None)


def test_geocode_endpoint_422_when_address_not_found(client):
    """Adresse introuvable → 422, la position existante est préservée."""
    from api.deps import get_geocoder
    from enrich.geocode import GeocodeError

    def _boom(prop):
        raise GeocodeError("introuvable")

    app.dependency_overrides[get_geocoder] = lambda: _boom
    try:
        owner = register(client)
        prop = make_property(client, owner["headers"])
        pid = prop["id"]
        # Position manuelle préalable : ne doit pas être écrasée par l'échec.
        client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                     json={"lat": 38.0, "lon": -0.7})
        r = client.post(f"/api/properties/{pid}/geocode", headers=owner["headers"])
        assert r.status_code == 422
        cur = client.get(f"/api/properties/{pid}", headers=owner["headers"]).json()
        assert cur["lat"] == pytest.approx(38.0)
        assert cur["geocode_source"] == "manual"
    finally:
        app.dependency_overrides.pop(get_geocoder, None)


def test_geocode_endpoint_isolated_by_owner(client):
    """Un tiers ne peut pas re-géocoder le logement d'autrui (404)."""
    owner = register(client)
    prop = make_property(client, owner["headers"])
    intruder = register(client)
    r = client.post(f"/api/properties/{prop['id']}/geocode",
                    headers=intruder["headers"])
    assert r.status_code == 404


def test_geocode_mismatch_is_surfaced_and_blocks_enrich(client):
    """V2-46 : un géocodage incohérent (rue homonyme dans une autre commune) →
    accuracy='mismatch', alerte détaillée renvoyée, et l'enrichissement REFUSE tant
    que ce n'est pas résolu (cas CASA MURCIA)."""
    from api.deps import get_geocoder
    from enrich.geocode import Mismatch
    # Géocodeur qui reproduit CASA MURCIA → Torre-Pacheco.
    app.dependency_overrides[get_geocoder] = lambda: (lambda prop: {
        "lat": 37.74, "lon": -0.95, "accuracy": "mismatch", "source": "nominatim",
        "mismatch": Mismatch(input_city="Murcia", input_postcode="30007",
                             result_locality="Torre-Pacheco", result_postcode="30700")})
    try:
        owner = register(client)
        prop = make_property(client, owner["headers"], city="Murcia",
                             postal_code="30007",
                             address_line1="Príncipe de Asturias 38")
        pid = prop["id"]
        r = client.post(f"/api/properties/{pid}/geocode", headers=owner["headers"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["accuracy"] == "mismatch"          # jamais « précis »
        assert body["mismatch"] is not None
        assert body["mismatch"]["result_locality"] == "Torre-Pacheco"
        assert "Torre-Pacheco" in body["mismatch"]["message"]
        # La position stockée reflète l'état 'mismatch'.
        cur = client.get(f"/api/properties/{pid}", headers=owner["headers"]).json()
        assert cur["geocode_accuracy"] == "mismatch"
        # L'enrichissement est REFUSÉ (409) tant que l'écart n'est pas résolu.
        e = client.post(f"/api/properties/{pid}/enrich", headers=owner["headers"],
                        json={"trigger": "manual"})
        assert e.status_code == 409
        assert e.json()["detail"]["code"] == "geocode_mismatch"
        # Résolution par placement manuel → 'rooftop'/'manual' → l'enrichissement passe.
        client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                     json={"lat": 37.98, "lon": -1.13})
        e2 = client.post(f"/api/properties/{pid}/enrich", headers=owner["headers"],
                         json={"trigger": "manual"})
        assert e2.status_code == 202
    finally:
        app.dependency_overrides.pop(get_geocoder, None)


# ── Liens de partage élégants : Open Graph + slug (M-25) ─────────────────────

def test_share_open_graph_and_slug_link(client):
    """La page publiée porte des balises Open Graph/Twitter (vignette de partage)
    et accepte le lien lisible /g/{slug}-{token} ; noindex conservé."""
    owner = register(client)
    prop = make_property(client, owner["headers"], name="Villa Mar Azul")
    pid, token = prop["id"], prop["guide_token"]
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    page = client.get(f"/g/{token}")
    assert page.status_code == 200
    assert page.headers["X-Robots-Tag"].startswith("noindex")  # noindex conservé
    assert '<meta property="og:title" content="Villa Mar Azul — Guide du logement">' in page.text
    assert '<meta property="og:description"' in page.text
    assert '<meta property="og:image"' in page.text
    assert '<meta name="twitter:card" content="summary_large_image">' in page.text
    # og:url porte le slug lisible
    assert f"/g/villa-mar-azul-{token}" in page.text
    # Aucune photo → og:image = image de marque générée
    assert f"/g/{token}/og-image.png" in page.text

    # Le lien de partage avec slug résout le MÊME guide (le slug est décoratif)
    slug_page = client.get(f"/g/villa-mar-azul-{token}")
    assert slug_page.status_code == 200
    assert "Villa Mar Azul" in slug_page.text
    # Le corps porte le token RÉEL (pas le slug) → fetches internes corrects
    assert f'data-token="{token}"' in slug_page.text

    # L'ancien lien nu reste valide à jamais
    assert client.get(f"/g/{token}").status_code == 200
    # Slug erroné mais token correct : toujours valide (token = autorité)
    assert client.get(f"/g/nimporte-quoi-{token}").status_code == 200


def test_og_image_is_generated_png(client):
    """L'image de marque (aucune photo) est un vrai PNG 1200×630, noindex."""
    owner = register(client)
    prop = make_property(client, owner["headers"], name="Casa del Sol")
    pid, token = prop["id"], prop["guide_token"]
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "published"})

    img = client.get(f"/g/{token}/og-image.png")
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/png"
    assert img.headers["X-Robots-Tag"].startswith("noindex")
    assert img.content[:8] == b"\x89PNG\r\n\x1a\n"  # signature PNG
    # Brouillon : 404 propre (jamais l'image d'un guide non publié)
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"status": "draft"})
    assert client.get(f"/g/{token}/og-image.png").status_code == 404


def test_og_image_follows_page_language(client):
    """V2-62b — la vignette de partage suit la langue du lien partagé.
    (1) sur-titre peint dans la langue (`og_eyebrow`, 7 langues + repli FR) ;
    (2) la balise og:image porte `?lang=` = langue de la PAGE (pas la défaut) ;
    (3) l'endpoint honore `?lang=` → PNG valide au CONTENU différent par langue ;
    (4) la clé de cache HTTP est l'URL (query comprise) → une langue scrapée ne
        fige jamais les autres (vignette générée, jamais un fichier partagé)."""
    from api import guide_page as gp
    # (1) sur-titre auto-suffisant en code (l'endpoint n'a pas d'overlay i18n).
    assert gp.og_eyebrow("es") == "TU GUÍA DE ESTANCIA"
    assert gp.og_eyebrow("en") == "YOUR STAY GUIDE"
    assert gp.og_eyebrow("fr") == "VOTRE GUIDE DE SÉJOUR"
    assert gp.og_eyebrow("xx") == gp.og_eyebrow(None) == gp.og_eyebrow("fr")  # repli FR

    owner = register(client)
    set_owner_plan(owner["email"], "pro")            # multilingue (langs)
    prop = make_property(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    _publish_guide_with_content(client, owner["headers"], pid)  # published_langs = en, es

    # (2) la balise og:image porte la langue de la page — jamais la défaut sur ?lang=es.
    fr_page = client.get(f"/g/{token}")
    assert f"/g/{token}/og-image.png?lang=fr" in fr_page.text
    es_page = client.get(f"/g/{token}?lang=es")
    assert f"/g/{token}/og-image.png?lang=es" in es_page.text
    assert f"/g/{token}/og-image.png?lang=fr" not in es_page.text

    # (3) l'endpoint honore ?lang= : PNG valide, contenu DIFFÉRENT (sur-titre peint).
    img_fr = client.get(f"/g/{token}/og-image.png?lang=fr")
    img_es = client.get(f"/g/{token}/og-image.png?lang=es")
    assert img_fr.status_code == img_es.status_code == 200
    assert img_fr.content[:8] == img_es.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert img_fr.content != img_es.content           # langue → vignette différente
    # (4) sans lang → repli FR (identique à ?lang=fr) : cache par URL, pas de gel.
    assert client.get(f"/g/{token}/og-image.png").content == img_fr.content


# ── Langue du QR PDF (M-26) ──────────────────────────────────────────────────

def test_guide_poster_localised(client):
    """Le poster QR sort dans la langue demandée (fr|en|es), en un vrai PDF ;
    langue inconnue → 422 (Literal)."""
    owner = register(client)
    prop = make_property(client, owner["headers"], name="Villa Mar Azul")
    pid = prop["id"]
    for lang in ("fr", "en", "es"):
        r = client.get(f"/api/properties/{pid}/guide-poster.pdf?lang={lang}",
                       headers=owner["headers"])
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/pdf"
        assert r.content[:4] == b"%PDF"
        assert f"-{lang}.pdf" in r.headers.get("content-disposition", "")
    r = client.get(f"/api/properties/{pid}/guide-poster.pdf", headers=owner["headers"])
    assert r.status_code == 200 and "-fr.pdf" in r.headers.get("content-disposition", "")
    assert client.get(f"/api/properties/{pid}/guide-poster.pdf?lang=de",
                      headers=owner["headers"]).status_code == 422


# ═════════════════════════════════════════════════════════════════════════════
# Facturation Stripe : Checkout & webhooks (V2-05b, volet 2)
# ═════════════════════════════════════════════════════════════════════════════

STRIPE_WEBHOOK_SECRET = "whsec_test_billing_0123456789abcdef0123456789abcd"


class _FakeStripeGateway(billing_stripe.LiveStripeGateway):
    """Passerelle de test : la vérification de signature webhook est celle du
    vrai code (héritée, pur calcul HMAC), seules les opérations réseau sont
    simulées → aucun appel réseau, mais les 400 de signature sont exercés pour
    de vrai."""

    def __init__(self):
        super().__init__(api_key="sk_test_x", webhook_secret=STRIPE_WEBHOOK_SECRET)
        self.checkout_calls: list[dict] = []
        self.portal_calls: list[dict] = []
        self.addon_calls: list[dict] = []
        self.change_plan_calls: list[dict] = []
        self.schedule_downgrade_calls: list[dict] = []
        self.cancel_scheduled_calls: list[dict] = []

    def get_or_create_customer(self, *, owner_id, email, existing_customer_id):
        return existing_customer_id or f"cus_test_{owner_id[:8]}"

    def create_checkout_session(self, *, customer_id, price_id, owner_id,
                                success_url, cancel_url):
        self.checkout_calls.append({
            "customer_id": customer_id, "price_id": price_id,
            "owner_id": owner_id, "success_url": success_url,
            "cancel_url": cancel_url})
        return "https://checkout.stripe.test/pay/cs_test_123"

    def create_portal_session(self, *, customer_id, return_url):
        self.portal_calls.append({"customer_id": customer_id,
                                  "return_url": return_url})
        return "https://billing.stripe.test/session/bps_test_123"

    def set_addon_quantity(self, *, subscription_id, addon_price_id, quantity):
        # Ne touche à rien : le webhook (simulé à part) est seul à écrire addon_qty.
        self.addon_calls.append({"subscription_id": subscription_id,
                                 "addon_price_id": addon_price_id,
                                 "quantity": quantity})

    def change_plan(self, *, subscription_id, new_price_id, addon_price_id,
                    remove_addon):
        # Ne touche à rien : le webhook (simulé à part) pose plan_id/addon_qty.
        self.change_plan_calls.append({"subscription_id": subscription_id,
                                       "new_price_id": new_price_id,
                                       "addon_price_id": addon_price_id,
                                       "remove_addon": remove_addon})

    def schedule_downgrade(self, *, subscription_id, new_price_id):
        # Ne touche à rien : le webhook (schedule + transition) pose le programmé.
        self.schedule_downgrade_calls.append({"subscription_id": subscription_id,
                                              "new_price_id": new_price_id})

    def cancel_scheduled_change(self, *, subscription_id):
        # Ne touche à rien : le webhook `subscription_schedule.released` efface.
        self.cancel_scheduled_calls.append({"subscription_id": subscription_id})


@pytest.fixture()
def billing(client):
    """Active Stripe (fausse passerelle + secret webhook + prix synchronisés),
    restaure tout en fin de test (non destructif)."""
    gateway = _FakeStripeGateway()
    app.dependency_overrides[get_stripe] = lambda: gateway
    prev_secret = api_settings.stripe_webhook_secret
    api_settings.stripe_webhook_secret = STRIPE_WEBHOOK_SECRET
    with psycopg.connect(settings.db_dsn) as conn:
        rows = conn.execute(
            "SELECT id, stripe_price_id, addon_stripe_price_id FROM plans").fetchall()
        snapshot = {r[0]: r[1] for r in rows}
        addon_snapshot = {r[0]: r[2] for r in rows}
        conn.execute("UPDATE plans SET stripe_price_id='price_test_solo' WHERE id='solo'")
        conn.execute("UPDATE plans SET stripe_price_id='price_test_pro', "
                     "addon_stripe_price_id='price_test_pro_addon' WHERE id='pro'")
        conn.commit()
    yield client, gateway
    api_settings.stripe_webhook_secret = prev_secret
    with psycopg.connect(settings.db_dsn) as conn:
        for pid, price in snapshot.items():
            conn.execute("UPDATE plans SET stripe_price_id=%s WHERE id=%s", (price, pid))
        for pid, addon in addon_snapshot.items():
            conn.execute("UPDATE plans SET addon_stripe_price_id=%s WHERE id=%s",
                         (addon, pid))
        conn.execute("DELETE FROM stripe_events WHERE id LIKE 'evt_test_%'")
        conn.commit()


def _owner_id(email: str) -> str:
    with psycopg.connect(settings.db_dsn) as conn:
        return str(conn.execute(
            "SELECT id FROM owners WHERE email=%s", (email,)).fetchone()[0])


def _sub_row(email: str) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=__import__("psycopg").rows.dict_row) as conn:
        return conn.execute(
            """SELECT plan_id, status, stripe_customer_id, stripe_subscription_id,
                      current_period_end, trial_ends_at
               FROM subscriptions
               WHERE owner_id=(SELECT id FROM owners WHERE email=%s)
               ORDER BY created_at DESC LIMIT 1""", (email,)).fetchone()


def _evt(event_id: str, etype: str, obj: dict) -> dict:
    return {"id": event_id, "object": "event", "type": etype,
            "data": {"object": obj}}


def _subscription_obj(customer, sub_id, price_id, *, status="active",
                      period_end=2_000_000_000, addon_price_id=None, addon_qty=0):
    """Objet subscription Stripe réaliste. `addon_qty > 0` ajoute un SECOND item
    (add-on « logement supplémentaire ») → payload multi-items (V2-18b)."""
    items = [{"id": "si_1", "price": {"id": price_id}, "quantity": 1}]
    if addon_price_id and addon_qty:
        items.append({"id": "si_addon", "price": {"id": addon_price_id},
                      "quantity": addon_qty})
    return {"id": sub_id, "object": "subscription", "customer": customer,
            "status": status, "current_period_end": period_end,
            "items": {"object": "list", "data": items}}


# Bornes de phases : la phase courante commence dans le PASSÉ, la phase future
# (downgrade programmé) dans le FUTUR lointain (> maintenant) → détectée comme
# « à venir » quel que soit le moment du test (V2-18e).
_PHASE_PAST = 1_600_000_000     # 2020
_PHASE_BOUNDARY = 2_000_000_000  # 2033 (fin de période courante = début phase 2)
_PHASE_FUTURE_END = 2_100_000_000


def _schedule_obj(customer, sub_id, *, current_price, next_price,
                  addon_price_id=None, addon_qty=0, next_start=_PHASE_BOUNDARY):
    """Objet Subscription Schedule réaliste (V2-18e) : phase 1 = offre courante
    (+ add-ons éventuels) jusqu'à la frontière, phase 2 = offre programmée. Dans
    une phase de schedule, `item.price` est l'id (chaîne)."""
    cur_items = [{"price": current_price, "quantity": 1}]
    if addon_price_id and addon_qty:
        cur_items.append({"price": addon_price_id, "quantity": addon_qty})
    return {
        "id": "sub_sched_test_1", "object": "subscription_schedule",
        "customer": customer, "subscription": sub_id, "status": "active",
        "phases": [
            {"start_date": _PHASE_PAST, "end_date": next_start, "items": cur_items},
            {"start_date": next_start, "end_date": _PHASE_FUTURE_END,
             "items": [{"price": next_price, "quantity": 1}]},
        ],
    }


def _post_event(client, event: dict, *, valid_sig=True):
    payload = json.dumps(event).encode()
    if valid_sig:
        ts = int(time.time())
        sig = hmac.new(STRIPE_WEBHOOK_SECRET.encode(),
                       f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        header = f"t={ts},v1={sig}"
    else:
        header = "t=1,v1=deadbeef"
    return client.post("/api/stripe/webhook", content=payload,
                       headers={"stripe-signature": header,
                                "content-type": "application/json"})


def _link_customer(client, email) -> tuple[str, str]:
    """Simule la fin du Checkout (relie customer↔owner). Renvoie (owner_id, customer)."""
    oid = _owner_id(email)
    cust = f"cus_test_{oid[:8]}"
    r = _post_event(client, _evt(
        f"evt_test_link_{oid[:6]}", "checkout.session.completed",
        {"object": "checkout.session", "customer": cust,
         "client_reference_id": oid, "subscription": "sub_test_1",
         "mode": "subscription"}))
    assert r.status_code == 200, r.text
    return oid, cust


# ── Checkout ─────────────────────────────────────────────────────────────────

def test_billing_checkout_creates_session_and_links_customer(billing):
    client, gateway = billing
    owner = register(client)
    r = client.post("/api/billing/checkout", json={"plan": "solo"},
                    headers=owner["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["url"].startswith("https://checkout.stripe.test/")
    call = gateway.checkout_calls[-1]
    assert call["price_id"] == "price_test_solo"
    assert "checkout=success" in call["success_url"]
    assert "checkout=cancel" in call["cancel_url"]
    # Le Customer est rattaché en base AVANT toute confirmation, mais le plan reste
    # inchangé ('trial' à l'inscription) : le success_url ne modifie jamais
    # l'abonnement (invariant 9 — seul le webhook fait autorité).
    row = _sub_row(owner["email"])
    assert row["stripe_customer_id"]
    assert row["plan_id"] == "trial"


def test_billing_checkout_rejects_free_and_unknown_plan(billing):
    client, _ = billing
    owner = register(client)
    for bad in ("free", "gold"):
        r = client.post("/api/billing/checkout", json={"plan": bad},
                        headers=owner["headers"])
        assert r.status_code == 422, (bad, r.status_code)


def test_billing_checkout_503_when_plan_not_synced(billing):
    client, _ = billing
    owner = register(client)
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("UPDATE plans SET stripe_price_id=NULL WHERE id='solo'")
        conn.commit()
    r = client.post("/api/billing/checkout", json={"plan": "solo"},
                    headers=owner["headers"])
    assert r.status_code == 503


def test_billing_checkout_503_when_stripe_disabled(billing):
    client, _ = billing
    app.dependency_overrides[get_stripe] = lambda: None
    owner = register(client)
    r = client.post("/api/billing/checkout", json={"plan": "pro"},
                    headers=owner["headers"])
    assert r.status_code == 503


def test_billing_checkout_requires_auth(billing):
    client, _ = billing
    assert client.post("/api/billing/checkout",
                       json={"plan": "solo"}).status_code == 401


# ── Webhooks : la source de vérité ───────────────────────────────────────────

def test_webhook_activates_solo_subscription(billing):
    client, _ = billing
    owner = register(client)
    oid, cust = _link_customer(client, owner["email"])
    r = _post_event(client, _evt(
        "evt_test_sub1", "customer.subscription.created",
        _subscription_obj(cust, "sub_test_1", "price_test_solo")))
    assert r.status_code == 200 and r.json()["received"] is True
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub["plan"]["id"] == "solo" and sub["status"] == "active"
    row = _sub_row(owner["email"])
    assert row["stripe_subscription_id"] == "sub_test_1"
    assert row["current_period_end"] is not None


def test_webhook_paid_ends_trial_and_reactivates_writes(billing):
    """Sortie d'essai par le paiement (V2-18a) : un essai EXPIRÉ (back-office en
    lecture seule) qui souscrit voit, à réception du webhook, son `trial_ends_at`
    purgé, son plan devenir payant et ses écritures RÉACTIVÉES."""
    from datetime import datetime, timedelta, timezone
    client, _ = billing
    owner = register(client)
    prop = make_property(client, owner["headers"])  # créé pendant l'essai

    # Essai expiré → écriture refusée (403 trial_expired).
    _set_subscription(owner["email"], plan_id="trial", status="trialing",
                      trial_ends_at=datetime.now(timezone.utc) - timedelta(days=1))
    blocked = client.post("/api/properties", headers=owner["headers"],
                          json={"name": "Bloqué", "address_line1": "X",
                                "city": "Y", "country_code": "ES"})
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "trial_expired"

    # Souscription payante via le webhook (seule autorité).
    _, cust = _link_customer(client, owner["email"])
    r = _post_event(client, _evt(
        "evt_test_trial_exit", "customer.subscription.created",
        _subscription_obj(cust, "sub_trial_exit", "price_test_solo")))
    assert r.status_code == 200

    row = _sub_row(owner["email"])
    assert row["plan_id"] == "solo" and row["trial_ends_at"] is None
    me = client.get("/api/auth/me", headers=owner["headers"]).json()
    assert me["trial_expired"] is False and me["on_trial"] is False

    # Écritures de nouveau autorisées.
    ok = client.post("/api/properties", headers=owner["headers"],
                     json={"name": "Réactivé", "address_line1": "X",
                           "city": "Y", "country_code": "ES"})
    assert ok.status_code == 201, ok.text
    # Le logement d'essai n'a jamais été supprimé.
    assert client.get(f"/api/properties/{prop['id']}",
                      headers=owner["headers"]).status_code == 200


def test_register_starts_21_day_trial(client):
    """L'inscription démarre un essai de 21 jours (V2-18a) : plan 'trial',
    statut 'trialing', échéance ≈ now + 21 j."""
    from datetime import datetime, timezone
    owner = register(client)
    row = _sub_row(owner["email"])
    assert row["plan_id"] == "trial" and row["status"] == "trialing"
    assert row["trial_ends_at"] is not None
    remaining = (row["trial_ends_at"] - datetime.now(timezone.utc)).total_seconds()
    assert 20.5 * 86400 < remaining <= 21 * 86400   # ~21 jours


def test_webhook_is_idempotent(billing):
    client, _ = billing
    owner = register(client)
    _, cust = _link_customer(client, owner["email"])
    ev = _evt("evt_test_dup", "customer.subscription.updated",
              _subscription_obj(cust, "sub_test_1", "price_test_pro"))
    r1 = _post_event(client, ev)
    r2 = _post_event(client, ev)
    assert r1.json().get("duplicate") is not True
    assert r2.json().get("duplicate") is True
    # Traité une seule fois : une seule ligne stripe_events, plan = pro.
    with psycopg.connect(settings.db_dsn) as conn:
        n = conn.execute("SELECT count(*) FROM stripe_events WHERE id='evt_test_dup'"
                         ).fetchone()[0]
    assert n == 1
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["plan"]["id"] == "pro"


def test_webhook_maps_status_past_due(billing):
    client, _ = billing
    owner = register(client)
    _, cust = _link_customer(client, owner["email"])
    r = _post_event(client, _evt(
        "evt_test_pastdue", "customer.subscription.updated",
        _subscription_obj(cust, "sub_test_1", "price_test_solo",
                          status="past_due")))
    assert r.status_code == 200
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub["status"] == "past_due" and sub["plan"]["id"] == "solo"


def test_webhook_upgrade_solo_to_pro(billing):
    client, _ = billing
    owner = register(client)
    _, cust = _link_customer(client, owner["email"])
    _post_event(client, _evt("evt_test_up1", "customer.subscription.created",
                _subscription_obj(cust, "sub_test_1", "price_test_solo")))
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["plan"]["id"] == "solo"
    _post_event(client, _evt("evt_test_up2", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_pro")))
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["plan"]["id"] == "pro"


def test_webhook_deleted_returns_to_free_without_data_loss(billing):
    client, _ = billing
    owner = register(client)
    prop = make_property(client, owner["headers"])
    _, cust = _link_customer(client, owner["email"])
    _post_event(client, _evt("evt_test_del1", "customer.subscription.created",
                _subscription_obj(cust, "sub_test_1", "price_test_solo")))
    # Annulation effective → retour au plan gratuit.
    r = _post_event(client, _evt(
        "evt_test_del2", "customer.subscription.deleted",
        _subscription_obj(cust, "sub_test_1", "price_test_solo",
                          status="canceled")))
    assert r.status_code == 200
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub["plan"]["id"] == "free" and sub["status"] == "active"
    # Aucune donnée supprimée : le logement existe toujours (invariant downgrade).
    assert client.get(f"/api/properties/{prop['id']}",
                      headers=owner["headers"]).status_code == 200
    row = _sub_row(owner["email"])
    assert row["stripe_subscription_id"] is None   # abonnement Stripe détaché


# ── Add-on « logement supplémentaire » (V2-18b) ──────────────────────────────

ADDON_PRICE = "price_test_pro_addon"


def _go_pro(client, owner) -> str:
    """Amène un compte à un abonnement Pro actif via le webhook. Renvoie le
    customer Stripe."""
    _, cust = _link_customer(client, owner["email"])
    r = _post_event(client, _evt(
        f"evt_test_pro_{owner['email'][:6]}", "customer.subscription.created",
        _subscription_obj(cust, "sub_test_1", "price_test_pro")))
    assert r.status_code == 200, r.text
    return cust


def test_webhook_reads_addon_qty_from_items_raises_property_limit(billing):
    """Le webhook lit la quantité d'add-on dans les items de l'abonnement (seule
    autorité, invariant 1) : Pro + 3 add-ons → addon_qty=3, plafond 6+3=9."""
    client, _ = billing
    owner = register(client)
    cust = _go_pro(client, owner)
    # Pro seul : plafond 6.
    body = client.get("/api/subscription", headers=owner["headers"]).json()
    assert body["usage"]["properties"]["limit"] == 6 and body["addon_qty"] == 0

    # Pro + 3 add-ons (payload multi-items).
    r = _post_event(client, _evt(
        "evt_test_addon3", "customer.subscription.updated",
        _subscription_obj(cust, "sub_test_1", "price_test_pro",
                          addon_price_id=ADDON_PRICE, addon_qty=3)))
    assert r.status_code == 200
    assert _sub_row(owner["email"])["plan_id"] == "pro"
    with psycopg.connect(settings.db_dsn) as conn:
        aq = conn.execute("SELECT addon_qty FROM subscriptions WHERE owner_id="
                          "(SELECT id FROM owners WHERE email=%s) ORDER BY created_at "
                          "DESC LIMIT 1", (owner["email"],)).fetchone()[0]
    assert aq == 3
    body2 = client.get("/api/subscription", headers=owner["headers"]).json()
    assert body2["addon_qty"] == 3 and body2["usage"]["properties"]["limit"] == 9


def test_webhook_addon_decrease_and_removal_preserve_data(billing):
    """Baisse puis suppression de l'add-on : addon_qty suit, l'excédent devient
    LECTURE SEULE (402 à la création) sans qu'aucun logement ne soit supprimé."""
    client, _ = billing
    owner = register(client)
    cust = _go_pro(client, owner)
    # Monte à Pro + 2 add-ons (plafond 8), crée 8 logements.
    _post_event(client, _evt("evt_test_a2", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_pro",
                                  addon_price_id=ADDON_PRICE, addon_qty=2)))
    for i in range(8):
        make_property(client, owner["headers"], name=f"Logement {i}")
    assert len(client.get("/api/properties", headers=owner["headers"]).json()) == 8

    # Baisse à 1 add-on (plafond 7) : rien supprimé, création refusée (402).
    _post_event(client, _evt("evt_test_a1", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_pro",
                                  addon_price_id=ADDON_PRICE, addon_qty=1)))
    props = client.get("/api/properties", headers=owner["headers"]).json()
    assert len(props) == 8                                   # aucune donnée perdue
    over = client.post("/api/properties", headers=owner["headers"],
                       json={"name": "Trop", "address_line1": "X", "city": "Y",
                             "country_code": "ES"})
    assert over.status_code == 402
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub["addon_qty"] == 1 and sub["usage"]["properties"]["limit"] == 7

    # Suppression complète (aucun item add-on) → addon_qty 0, plafond 6.
    _post_event(client, _evt("evt_test_a0", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_pro")))
    sub2 = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub2["addon_qty"] == 0 and sub2["usage"]["properties"]["limit"] == 6
    assert len(client.get("/api/properties", headers=owner["headers"]).json()) == 8


def test_addons_endpoint_requires_pro_active_and_writes_nothing(billing):
    """POST /api/billing/addons : 409 hors Pro actif ; en Pro, appelle Stripe mais
    n'écrit RIEN en base (le webhook est seul à poser addon_qty, invariant 1)."""
    client, gateway = billing
    owner = register(client)

    # Compte en essai : pas de Pro actif → 409.
    r = client.post("/api/billing/addons", json={"quantity": 2},
                    headers=owner["headers"])
    assert r.status_code == 409

    # Passe Pro actif, puis demande 2 add-ons.
    _go_pro(client, owner)
    r2 = client.post("/api/billing/addons", json={"quantity": 2},
                     headers=owner["headers"])
    assert r2.status_code == 200, r2.text
    assert r2.json() == {"requested_quantity": 2, "status": "pending"}
    call = gateway.addon_calls[-1]
    assert call["quantity"] == 2 and call["addon_price_id"] == ADDON_PRICE
    assert call["subscription_id"] == "sub_test_1"
    # Rien écrit en base tant que le webhook n'a pas confirmé.
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["addon_qty"] == 0

    # Le webhook confirme → addon_qty devient 2.
    _post_event(client, _evt("evt_test_ep", "customer.subscription.updated",
                _subscription_obj("cus_test_"+_owner_id(owner["email"])[:8],
                                  "sub_test_1", "price_test_pro",
                                  addon_price_id=ADDON_PRICE, addon_qty=2)))
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["addon_qty"] == 2


def test_addons_endpoint_requires_auth(billing):
    client, _ = billing
    assert client.post("/api/billing/addons",
                       json={"quantity": 1}).status_code == 401


# ── Changement d'offre in-place d'un abonné payant actif (V2-18d) ────────────

def _go_solo(client, owner) -> str:
    """Amène un compte à un abonnement Solo actif via le webhook. Renvoie le
    customer Stripe."""
    _, cust = _link_customer(client, owner["email"])
    r = _post_event(client, _evt(
        f"evt_test_solo_{owner['email'][:6]}", "customer.subscription.created",
        _subscription_obj(cust, "sub_test_1", "price_test_solo")))
    assert r.status_code == 200, r.text
    return cust


def test_checkout_blocked_for_active_paid_subscriber(billing):
    """Garde V2-18d : un abonné payant DÉJÀ actif ne repasse jamais par le
    Checkout (risque de double abonnement) → 409 `already_subscribed`. Il doit
    passer par /billing/change-plan."""
    client, _ = billing
    owner = register(client)
    _go_solo(client, owner)
    r = client.post("/api/billing/checkout", json={"plan": "pro"},
                    headers=owner["headers"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "already_subscribed"


def test_change_plan_requires_active_paid_subscription(billing):
    """change-plan est réservé à un abonné payant actif : un compte en essai
    (jamais souscrit) reçoit 409 `not_subscribed`."""
    client, _ = billing
    owner = register(client)
    r = client.post("/api/billing/change-plan", json={"plan": "pro"},
                    headers=owner["headers"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "not_subscribed"


def test_downgrade_pro_to_solo_takes_effect_at_period_end_read_only_excess(billing):
    """Pro (+2 add-ons) → Solo est un DOWNGRADE : PROGRAMMÉ à l'échéance (V2-18e),
    jamais immédiat. L'endpoint demande la programmation à Stripe sans RIEN écrire
    (toujours Pro d'ici là) ; à la transition de phase (webhook Solo), l'excédent
    de logements passe en lecture seule sans qu'aucun ne soit supprimé (inv. 8/12)."""
    client, gateway = billing
    owner = register(client)
    cust = _go_pro(client, owner)
    # Pro + 2 add-ons (plafond 8), 5 logements créés.
    _post_event(client, _evt("evt_test_cp_a2", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_pro",
                                  addon_price_id=ADDON_PRICE, addon_qty=2)))
    for i in range(5):
        make_property(client, owner["headers"], name=f"Logement {i}")
    assert len(client.get("/api/properties", headers=owner["headers"]).json()) == 5

    # Demande de bascule vers Solo : PROGRAMMÉE (pas de swap immédiat, rien en base).
    r = client.post("/api/billing/change-plan", json={"plan": "solo"},
                    headers=owner["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["direction"] == "downgrade"
    assert r.json()["target_plan"] == "solo"
    call = gateway.schedule_downgrade_calls[-1]
    assert call["subscription_id"] == "sub_test_1"
    assert call["new_price_id"] == "price_test_solo"
    assert gateway.change_plan_calls == []          # jamais de swap immédiat
    # Rien écrit tant que la transition n'a pas eu lieu : toujours Pro + 2 add-ons.
    body = client.get("/api/subscription", headers=owner["headers"]).json()
    assert body["plan"]["id"] == "pro" and body["addon_qty"] == 2

    # À l'échéance : la phase bascule → webhook Solo sans item d'add-on.
    _post_event(client, _evt("evt_test_cp_solo", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_solo")))
    final = client.get("/api/subscription", headers=owner["headers"]).json()
    assert final["plan"]["id"] == "solo" and final["addon_qty"] == 0
    assert final["usage"]["properties"]["limit"] == 3

    # Excédent (5 > 3) : lecture seule, rien supprimé.
    assert len(client.get("/api/properties", headers=owner["headers"]).json()) == 5
    over = client.post("/api/properties", headers=owner["headers"],
                       json={"name": "Trop", "address_line1": "X", "city": "Y",
                             "country_code": "ES"})
    assert over.status_code == 402
    assert over.json()["detail"]["code"] == "quota_exceeded"


def test_change_plan_solo_to_pro_swaps_price_and_keeps_addon(billing):
    """Solo → Pro : swap du price principal, add-ons conservés (remove_addon=False).
    Le webhook consécutif pose le plan Pro."""
    client, gateway = billing
    owner = register(client)
    _go_solo(client, owner)
    r = client.post("/api/billing/change-plan", json={"plan": "pro"},
                    headers=owner["headers"])
    assert r.status_code == 200, r.text
    call = gateway.change_plan_calls[-1]
    assert call["new_price_id"] == "price_test_pro"
    assert call["remove_addon"] is False
    # Solo n'a pas d'add-on → addon_price_id du plan courant est None (aucun item
    # à retirer de toute façon).
    assert call["addon_price_id"] is None

    cust = f"cus_test_{_owner_id(owner['email'])[:8]}"
    _post_event(client, _evt("evt_test_cp_pro", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_pro")))
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["plan"]["id"] == "pro"


def test_change_plan_same_plan_rejected(billing):
    """Basculer vers l'offre déjà en cours est refusé (409 `already_on_plan`)."""
    client, _ = billing
    owner = register(client)
    _go_solo(client, owner)
    r = client.post("/api/billing/change-plan", json={"plan": "solo"},
                    headers=owner["headers"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "already_on_plan"


def test_change_plan_requires_auth(billing):
    client, _ = billing
    assert client.post("/api/billing/change-plan",
                       json={"plan": "pro"}).status_code == 401


def test_change_plan_503_when_stripe_disabled(billing):
    client, _ = billing
    owner = register(client)
    _go_solo(client, owner)
    app.dependency_overrides[get_stripe] = lambda: None
    r = client.post("/api/billing/change-plan", json={"plan": "pro"},
                    headers=owner["headers"])
    assert r.status_code == 503


# ── Changement d'offre : dates explicites & downgrade à l'échéance (V2-18e) ──

def test_subscription_exposes_current_period_end(billing):
    """La page abonnement expose la fin de période payée (date de référence des
    dialogues de changement d'offre, V2-18e)."""
    client, _ = billing
    owner = register(client)
    _go_solo(client, owner)   # webhook pose current_period_end
    body = client.get("/api/subscription", headers=owner["headers"]).json()
    assert body["current_period_end"] is not None
    assert body["scheduled_change"] is None   # rien de programmé au départ


def test_upgrade_solo_to_pro_is_immediate_with_proration(billing):
    """UPGRADE (solo→pro, prix cible > actuel) : effet IMMÉDIAT via change_plan
    (proration), JAMAIS de programmation. Réponse `direction='upgrade'`,
    `effective_at=None`."""
    client, gateway = billing
    owner = register(client)
    _go_solo(client, owner)
    r = client.post("/api/billing/change-plan", json={"plan": "pro"},
                    headers=owner["headers"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["direction"] == "upgrade" and body["effective_at"] is None
    assert body["target_plan"] == "pro"
    # Modification immédiate de l'abonnement Stripe, aucune programmation.
    assert len(gateway.change_plan_calls) == 1
    assert gateway.schedule_downgrade_calls == []
    assert gateway.change_plan_calls[-1]["new_price_id"] == "price_test_pro"


def test_downgrade_pro_to_solo_is_scheduled_at_period_end(billing):
    """DOWNGRADE (pro→solo, prix cible < actuel) : programmé À L'ÉCHÉANCE via
    schedule_downgrade — JAMAIS de swap immédiat. Réponse `direction='downgrade'`
    + `effective_at` (fin de période). Rien ne change en base : toujours Pro."""
    client, gateway = billing
    owner = register(client)
    cust = _go_pro(client, owner)
    _post_event(client, _evt("evt_test_e_a2", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_pro",
                                  addon_price_id=ADDON_PRICE, addon_qty=2)))

    r = client.post("/api/billing/change-plan", json={"plan": "solo"},
                    headers=owner["headers"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["direction"] == "downgrade" and body["target_plan"] == "solo"
    assert body["effective_at"] is not None       # fin de période en cours
    # Programmation Stripe, aucun swap immédiat.
    assert len(gateway.schedule_downgrade_calls) == 1
    assert gateway.change_plan_calls == []
    assert gateway.schedule_downgrade_calls[-1]["new_price_id"] == "price_test_solo"
    assert gateway.schedule_downgrade_calls[-1]["subscription_id"] == "sub_test_1"
    # Rien n'a changé en base : toujours Pro + 2 add-ons (le webhook fait autorité).
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub["plan"]["id"] == "pro" and sub["addon_qty"] == 2


def test_schedule_webhook_records_scheduled_change(billing):
    """Le webhook `subscription_schedule.updated` mémorise l'offre programmée +
    sa date d'effet, exposées sur /api/subscription (V2-18e, invariant 12)."""
    client, _ = billing
    owner = register(client)
    cust = _go_pro(client, owner)

    r = _post_event(client, _evt(
        "evt_test_e_sched", "subscription_schedule.updated",
        _schedule_obj(cust, "sub_test_1", current_price="price_test_pro",
                      next_price="price_test_solo")))
    assert r.status_code == 200, r.text

    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    sc = sub["scheduled_change"]
    assert sc is not None
    assert sc["plan"] == "solo" and sc["plan_name"] == "Solo"
    assert sc["effective_at"] is not None
    # L'accès n'a PAS changé : toujours Pro jusqu'à l'échéance (invariant 12).
    assert sub["plan"]["id"] == "pro"


def test_scheduled_change_cleared_on_transition_at_period_end(billing):
    """À l'échéance, la bascule de phase arrive par `customer.subscription.updated`
    (offre Solo) : le plan devient Solo ET le changement programmé est effacé
    (bandeau retiré) — même avant l'événement `.released` (V2-18e)."""
    client, _ = billing
    owner = register(client)
    cust = _go_pro(client, owner)
    # Programmation.
    _post_event(client, _evt("evt_test_e_s1", "subscription_schedule.updated",
                _schedule_obj(cust, "sub_test_1", current_price="price_test_pro",
                              next_price="price_test_solo")))
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["scheduled_change"] is not None

    # Transition : l'abonnement reflète désormais Solo (sans add-on).
    _post_event(client, _evt("evt_test_e_s2", "customer.subscription.updated",
                _subscription_obj(cust, "sub_test_1", "price_test_solo")))
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub["plan"]["id"] == "solo" and sub["addon_qty"] == 0
    assert sub["scheduled_change"] is None      # programmé consommé


def test_scheduled_change_cleared_on_schedule_release(billing):
    """L'événement `subscription_schedule.released` (annulation Stripe) efface le
    changement programmé sans rien détruire d'autre (V2-18e)."""
    client, _ = billing
    owner = register(client)
    cust = _go_pro(client, owner)
    _post_event(client, _evt("evt_test_e_r1", "subscription_schedule.updated",
                _schedule_obj(cust, "sub_test_1", current_price="price_test_pro",
                              next_price="price_test_solo")))
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["scheduled_change"] is not None

    _post_event(client, _evt("evt_test_e_r2", "subscription_schedule.released",
                {"object": "subscription_schedule", "customer": cust,
                 "subscription": "sub_test_1", "phases": []}))
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    assert sub["scheduled_change"] is None and sub["plan"]["id"] == "pro"


def test_cancel_scheduled_change_calls_stripe_and_writes_nothing(billing):
    """POST /api/billing/cancel-scheduled-change : demande la libération du
    schedule à Stripe mais n'écrit RIEN (le webhook `.released` efface). 409 s'il
    n'y a aucun changement programmé (V2-18e, invariant 12)."""
    client, gateway = billing
    owner = register(client)
    cust = _go_pro(client, owner)

    # Aucun changement programmé → 409 `no_scheduled_change`.
    r0 = client.post("/api/billing/cancel-scheduled-change", headers=owner["headers"])
    assert r0.status_code == 409, r0.text
    assert r0.json()["detail"]["code"] == "no_scheduled_change"

    # Programme un downgrade, puis annule.
    _post_event(client, _evt("evt_test_e_c1", "subscription_schedule.updated",
                _schedule_obj(cust, "sub_test_1", current_price="price_test_pro",
                              next_price="price_test_solo")))
    r = client.post("/api/billing/cancel-scheduled-change", headers=owner["headers"])
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "pending"}
    assert gateway.cancel_scheduled_calls[-1]["subscription_id"] == "sub_test_1"
    # Rien effacé en base tant que le webhook n'a pas confirmé : toujours programmé.
    assert client.get("/api/subscription",
                      headers=owner["headers"]).json()["scheduled_change"] is not None


def test_cancel_scheduled_change_requires_active_paid_subscription(billing):
    """Sans abonnement payant actif (essai) : 409 `not_subscribed`."""
    client, _ = billing
    owner = register(client)
    r = client.post("/api/billing/cancel-scheduled-change", headers=owner["headers"])
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "not_subscribed"


def test_cancel_scheduled_change_requires_auth(billing):
    client, _ = billing
    assert client.post("/api/billing/cancel-scheduled-change").status_code == 401


def test_webhook_payment_failed_sets_past_due_keeping_plan(billing):
    client, _ = billing
    owner = register(client)
    _, cust = _link_customer(client, owner["email"])
    _post_event(client, _evt("evt_test_pf1", "customer.subscription.created",
                _subscription_obj(cust, "sub_test_1", "price_test_solo")))
    r = _post_event(client, _evt(
        "evt_test_pf2", "invoice.payment_failed",
        {"object": "invoice", "customer": cust}))
    assert r.status_code == 200
    sub = client.get("/api/subscription", headers=owner["headers"]).json()
    # Accès conservé (plan solo), seul le statut bascule.
    assert sub["status"] == "past_due" and sub["plan"]["id"] == "solo"


def test_webhook_rejects_invalid_signature(billing):
    client, _ = billing
    r = _post_event(client, _evt("evt_test_bad", "checkout.session.completed",
                    {"object": "checkout.session"}), valid_sig=False)
    assert r.status_code == 400


def test_webhook_unknown_event_is_acknowledged(billing):
    client, _ = billing
    r = _post_event(client, _evt("evt_test_unknown", "customer.updated",
                    {"object": "customer", "id": "cus_x"}))
    assert r.status_code == 200 and r.json()["received"] is True


def test_webhook_503_without_secret(billing):
    client, _ = billing
    api_settings.stripe_webhook_secret = None
    r = client.post("/api/stripe/webhook", content=b"{}",
                    headers={"stripe-signature": "x"})
    assert r.status_code == 503


# ── Portail client (V2-05b, volet 3) ─────────────────────────────────────────

def test_billing_portal_returns_url_when_customer_exists(billing):
    client, gateway = billing
    owner = register(client)
    # Un Checkout crée d'abord le lien Customer.
    client.post("/api/billing/checkout", json={"plan": "solo"},
                headers=owner["headers"])
    r = client.post("/api/billing/portal", headers=owner["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["url"].startswith("https://billing.stripe.test/")
    assert gateway.portal_calls[-1]["return_url"].endswith("#/abonnement")


def test_billing_portal_409_without_customer(billing):
    client, _ = billing
    owner = register(client)   # jamais de Checkout → pas de Customer Stripe
    r = client.post("/api/billing/portal", headers=owner["headers"])
    assert r.status_code == 409


def test_billing_portal_503_when_stripe_disabled(billing):
    client, _ = billing
    app.dependency_overrides[get_stripe] = lambda: None
    owner = register(client)
    r = client.post("/api/billing/portal", headers=owner["headers"])
    assert r.status_code == 503


def test_billing_portal_requires_auth(billing):
    client, _ = billing
    assert client.post("/api/billing/portal").status_code == 401


def test_subscription_exposes_has_stripe_customer(billing):
    client, _ = billing
    owner = register(client)
    before = client.get("/api/subscription", headers=owner["headers"]).json()
    assert before["has_stripe_customer"] is False
    client.post("/api/billing/checkout", json={"plan": "solo"},
                headers=owner["headers"])
    after = client.get("/api/subscription", headers=owner["headers"]).json()
    assert after["has_stripe_customer"] is True


# ── Lien de séjour /b/ & lien vitrine /v/ (V2-23c, volet 1 refactoré — §1.5) ──
# Le lien de SÉJOUR a son propre préfixe `/b/{stay_token}` : le logement est
# résolu côté serveur, le `guide_token` éternel ne voyage jamais dans l'URL du
# locataire. Les cas morts des NOUVEAUX préfixes (`/b/` et `/v/`) servent la MÊME
# page neutre. `_real_token()` ne s'applique pas à `/b/` (lien envoyé, jamais
# retapé). Préfixes réservés : /g/ maison · /s/ équipe · /v/ vitrine · /b/ séjour.

from datetime import date as _date, timedelta as _td  # noqa: E402

from api import guide_page as _gp  # noqa: E402


def _dbdict():
    return psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row)


def _publish_prop(client, headers, **over):
    """Logement publié minimal (pas d'enrichissement requis pour /b/ et /v/)."""
    prop = make_property(client, headers, **over)
    r = client.patch(f"/api/properties/{prop['id']}", headers=headers,
                     json={"status": "published"})
    assert r.status_code == 200, r.text
    return prop


def _make_booking(client, headers, pid, **over):
    body = {"starts_on": str(_date.today() - _td(days=1)),
            "ends_on": str(_date.today() + _td(days=5)), "nature": "reservation"}
    body.update(over)
    r = client.post(f"/api/properties/{pid}/bookings", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _stay_token(pid, booking_id):
    with _dbdict() as conn:
        tok = repo.ensure_stay_token(conn, pid, booking_id)
        conn.commit()
    return tok


def _showcase_token(email, pid):
    with _dbdict() as conn:
        owner = conn.execute("SELECT id FROM owners WHERE email = %s",
                             (email,)).fetchone()
        tok = repo.ensure_showcase_token(conn, str(owner["id"]), pid)
        conn.commit()
    return tok


def test_stay_link_served_before_expiry_j6(client):
    """J+6 après le départ (dans la fenêtre de 7 j) → guide servi, accueil séjour."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"], guest_name="Tracy",
                      starts_on=str(_date.today() - _td(days=10)),
                      ends_on=str(_date.today() - _td(days=6)))
    tok = _stay_token(prop["id"], b["id"])
    r = client.get(f"/b/{tok}")
    assert r.status_code == 200
    assert prop["name"] in r.text
    assert "Tracy" in r.text           # accueil personnalisé
    # Le guide de séjour porte son PROPRE token (data-token) + le préfixe d'API.
    assert f'data-token="{tok}"' in r.text
    assert f'data-api-base="/b/{tok}"' in r.text


def test_stay_page_never_leaks_guide_token_in_dom(client):
    """LE test de la mission (volet 1bis) : le HTML rendu de `/b/{stay_token}` ne
    contient le `guide_token` éternel NULLE PART (recherche dans le corps complet).
    Ni `data-token`, ni URL de média, ni og, ni manifeste — l'app charge tout sur
    `/b/{stay_token}/…`. Afficher la source ne doit plus révéler les vrais codes."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    guide_token = prop["guide_token"]
    b = _make_booking(client, owner["headers"], prop["id"], guest_name="Tracy")
    tok = _stay_token(prop["id"], b["id"])
    r = client.get(f"/b/{tok}")
    assert r.status_code == 200
    assert guide_token not in r.text          # nulle part dans le DOM
    assert "/g/" not in r.text                # aucun préfixe maison ne fuite
    # Le JSON de données du séjour non plus (médias servis via /b/).
    d = client.get(f"/b/{tok}/data")
    assert d.status_code == 200
    assert guide_token not in d.text and "/g/" not in d.text


def test_stay_link_expired_j8_serves_neutral_page(client):
    """J+8 après le départ → page neutre (aucune donnée du logement, pas le nom)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"], guest_name="Tracy",
                      starts_on=str(_date.today() - _td(days=12)),
                      ends_on=str(_date.today() - _td(days=8)))
    tok = _stay_token(prop["id"], b["id"])
    r = client.get(f"/b/{tok}")
    assert r.status_code == 404
    assert r.text == _gp.render_stay_expired()
    assert prop["name"] not in r.text and "Tracy" not in r.text


def test_stay_link_cancelled_serves_neutral_page(client):
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"])
    tok = _stay_token(prop["id"], b["id"])
    client.patch(f"/api/properties/{prop['id']}/bookings/{b['id']}",
                 headers=owner["headers"], json={"status": "cancelled"})
    r = client.get(f"/b/{tok}")
    assert r.status_code == 404 and r.text == _gp.render_stay_expired()


def test_stay_and_showcase_dead_cases_share_same_neutral_page(client):
    """Préfixes croisés : un guide_token/showcase_token sous /b/, un stay_token/
    guide_token sous /v/ → TOUS la même page neutre, jamais un guide."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"])
    stay = _stay_token(prop["id"], b["id"])
    show = _showcase_token(owner["email"], prop["id"])
    guide = prop["guide_token"]
    neutral = _gp.render_stay_expired()
    for path in (f"/b/{guide}", f"/b/{show}", f"/b/unknown-nope",
                 f"/v/{stay}", f"/v/{guide}", f"/v/unknown-nope"):
        r = client.get(path)
        assert r.status_code == 404, path
        assert r.text == neutral, path
    # Contrôle : les vrais liens fonctionnent (200), jamais confondus.
    assert client.get(f"/b/{stay}").status_code == 200
    assert client.get(f"/v/{show}").status_code == 200


def test_showcase_has_no_secrets_route_and_not_swallowed_by_spa(client):
    """§1.5 : aucune route secrets sous /v/ (404 de l'API), et un chemin /v/…
    non capté ne tombe pas en silence dans l'attrape-tout de la SPA (index.html)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    show = _showcase_token(owner["email"], prop["id"])
    r = client.get(f"/v/{show}/secrets")
    assert r.status_code == 404
    # La SPA renverrait 200 + index.html : on vérifie qu'elle n'avale pas /v/….
    assert "<title>Holaguia" not in r.text and "js/app.js" not in r.text


def test_b_captured_by_api_not_spa(client):
    """/b/ est capté par l'API (page neutre), pas par l'attrape-tout SPA (200)."""
    r = client.get("/b/definitely-not-a-token")
    assert r.status_code == 404
    assert r.text == _gp.render_stay_expired()
    assert "js/app.js" not in r.text


def test_b_ignores_decorative_slug(client):
    """`_real_token()` NE s'applique PAS à /b/ : un lien de séjour est envoyé,
    jamais retapé → `/b/{slug}-{token}` n'est pas rattrapé (page neutre)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"])
    tok = _stay_token(prop["id"], b["id"])
    assert client.get(f"/b/{tok}").status_code == 200          # token nu → servi
    r = client.get(f"/b/villa-mar-azul-{tok}")                 # slug décoratif
    assert r.status_code == 404 and r.text == _gp.render_stay_expired()


def test_service_request_on_dead_stay_token_returns_404(client):
    """Demande de service sur un `stay_token` mort → 404, jamais de rattachement (on
    ne devine pas le séjour sur un token cassé). Volet 1bis : la demande passe
    désormais par la ROUTE `POST /b/{stay_token}/requests` (plus de champ de corps)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    # Section « sur demande » visible (B_cleaning est requestable au seed).
    client.put(f"/api/properties/{pid}/sections/B_cleaning", headers=owner["headers"],
               json={"content": {}, "is_visible": True})
    b = _make_booking(client, owner["headers"], pid)
    tok = _stay_token(pid, b["id"])
    client.patch(f"/api/properties/{pid}/bookings/{b['id']}",
                 headers=owner["headers"], json={"status": "cancelled"})
    with _dbdict() as conn:
        before = conn.execute("SELECT count(*) AS n FROM booking_requests "
                              "WHERE booking_id = %s", (b["id"],)).fetchone()["n"]
    r = client.post(f"/b/{tok}/requests", json={"section": "B_cleaning"})
    assert r.status_code == 404
    assert "séjour n'est plus actif" in r.json()["detail"]
    with _dbdict() as conn:
        after = conn.execute("SELECT count(*) AS n FROM booking_requests "
                             "WHERE booking_id = %s", (b["id"],)).fetchone()["n"]
    assert after == before  # aucun rattachement deviné


def test_stay_request_attaches_to_token_booking(client):
    """`POST /b/{stay_token}/requests` : rattachement CERTAIN au séjour du token,
    sans dépendre du `guide_token` (volet 1bis)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    client.put(f"/api/properties/{pid}/sections/B_cleaning", headers=owner["headers"],
               json={"content": {}, "is_visible": True})
    b = _make_booking(client, owner["headers"], pid, guest_name="Tracy")
    tok = _stay_token(pid, b["id"])
    r = client.post(f"/b/{tok}/requests", json={"section": "B_cleaning",
                                                "note": "Draps mercredi"})
    assert r.status_code == 200, r.text
    with _dbdict() as conn:
        rows = conn.execute("SELECT booking_id, origin, status, note FROM "
                            "booking_requests WHERE booking_id = %s",
                            (b["id"],)).fetchall()
    assert len(rows) == 1 and rows[0]["origin"] == "guest"
    assert rows[0]["status"] == "pending" and rows[0]["note"] == "Draps mercredi"


def test_stay_secrets_served_during_stay_and_dead_at_j8(client):
    """`/b/{t}/secrets` : servi pendant le séjour (J-7, J+6), **404 à J+8** et sur
    séjour annulé/inconnu — les secrets meurent avec la page (volet 1bis)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    # J-7 (à venir) → servi ; J+6 (dans la fenêtre) → servi.
    live = _make_booking(client, owner["headers"], pid,
                         starts_on=str(_date.today() + _td(days=7)),
                         ends_on=str(_date.today() + _td(days=14)))
    live_tok = _stay_token(pid, live["id"])
    assert client.get(f"/b/{live_tok}/secrets").status_code == 200
    recent = _make_booking(client, owner["headers"], pid,
                           starts_on=str(_date.today() - _td(days=10)),
                           ends_on=str(_date.today() - _td(days=6)))
    assert client.get(f"/b/{_stay_token(pid, recent['id'])}/secrets").status_code == 200
    # J+8 → 404 (mort avec la page).
    dead = _make_booking(client, owner["headers"], pid,
                         starts_on=str(_date.today() - _td(days=12)),
                         ends_on=str(_date.today() - _td(days=8)))
    assert client.get(f"/b/{_stay_token(pid, dead['id'])}/secrets").status_code == 404
    # Inconnu → 404.
    assert client.get("/b/nope-not-a-token/secrets").status_code == 404


def test_stay_no_manifest_route(client):
    """Aucun manifest sous `/b/` (volet 1bis, §3) : une PWA installée sur un lien
    qui meurt à J+7 serait cassée. La page séjour ne pose pas de lien de manifeste."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"])
    tok = _stay_token(prop["id"], b["id"])
    r = client.get(f"/b/{tok}")
    assert r.status_code == 200
    assert "manifest" not in r.text.lower()
    # Pas de route manifest sous /b/ (l'API ne la sert pas → SPA/attrape-tout).
    m = client.get(f"/b/{tok}/manifest.webmanifest")
    assert "application/manifest+json" not in m.headers.get("content-type", "")


def test_stay_media_and_og_served_via_b_prefix(client):
    """Médias et og servis via `/b/…` (jamais `/g/{guide_token}`) : l'og-image du
    séjour répond, et le HTML pointe l'og vers `/b/…`."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"])
    tok = _stay_token(prop["id"], b["id"])
    # L'og-image du séjour est servie (aucune photo → image de marque).
    assert client.get(f"/b/{tok}/og-image.png").status_code == 200
    # Le HTML référence l'og sur /b/ (jamais /g/).
    r = client.get(f"/b/{tok}")
    assert f"/b/{tok}/og-image.png" in r.text
    # Un média sur un token mort → 404.
    assert client.get("/b/nope-not-a-token/media/deadbeef").status_code == 404


def test_stay_link_defaults_to_guest_lang_without_query(client):
    """guest_lang='de' → guide servi en allemand sans ?lang= ; un ?lang= explicite
    garde la priorité. La langue doit être publiée au registre (invariant 15)."""
    with _dbdict() as conn:
        conn.execute("UPDATE languages SET status = 'published' WHERE code = 'de'")
        conn.commit()
    try:
        owner = register(client)
        prop = _publish_prop(client, owner["headers"])
        # Le logement offre l'allemand (rempli à la publication en prod ; ici direct).
        with _dbdict() as conn:
            conn.execute("UPDATE properties SET published_langs = %s WHERE id = %s",
                         (["de"], prop["id"]))
            conn.commit()
        b = _make_booking(client, owner["headers"], prop["id"], guest_lang="de")
        tok = _stay_token(prop["id"], b["id"])
        r = client.get(f"/b/{tok}")
        assert r.status_code == 200
        assert '<html lang="de"' in r.text and 'data-lang="de"' in r.text
        # ?lang= explicite garde la priorité (repli langue source ici : fr).
        r2 = client.get(f"/b/{tok}?lang=fr")
        assert '<html lang="fr"' in r2.text
    finally:
        with _dbdict() as conn:
            conn.execute("UPDATE languages SET status = 'draft' WHERE code = 'de'")
            conn.commit()


# ── Surcharge du code de boîte à clés par séjour (V2-23c, volet 2) ───────────
# Le logement porte le code par défaut (property_secrets) ; un séjour peut le
# REMPLACER le temps de sa fenêtre. La surcharge n'est servie que par
# /b/{stay_token}/secrets (elle meurt à J+8 avec la page) ; /g/ (lien maison) et un
# AUTRE séjour du même logement servent le code du logement. Elle ne transite JAMAIS
# par GET /calendar ni BookingOut, et est chiffrée en base (invariant 5).

def _set_property_keybox(client, headers, pid, code):
    r = client.put(f"/api/properties/{pid}/secrets", headers=headers,
                   json={"wifi_ssid": "Net", "wifi_pass": "pw", "keybox_code": code})
    assert r.status_code == 200, r.text


def test_stay_keybox_override_served_only_on_its_stay(client):
    """Surcharge posée → /b/ du séjour la sert ; /b/ d'un AUTRE séjour du même
    logement et /g/ (lien maison) servent le code du logement."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    _set_property_keybox(client, owner["headers"], pid, "1111")   # code du logement
    a = _make_booking(client, owner["headers"], pid, keybox_code="9999")  # surchargé
    b = _make_booking(client, owner["headers"], pid)                       # sans
    tok_a, tok_b = _stay_token(pid, a["id"]), _stay_token(pid, b["id"])
    assert client.get(f"/b/{tok_a}/secrets").json()["keybox_code"] == "9999"
    assert client.get(f"/b/{tok_b}/secrets").json()["keybox_code"] == "1111"
    assert client.get(
        f"/g/{prop['guide_token']}/secrets").json()["keybox_code"] == "1111"
    # Lecture d'édition (chemin réservé au propriétaire) → la surcharge en clair.
    k = client.get(f"/api/properties/{pid}/bookings/{a['id']}/keybox",
                   headers=owner["headers"])
    assert k.status_code == 200 and k.json()["keybox_code"] == "9999"


def test_stay_keybox_override_cleared_falls_back(client):
    """Surcharge vidée (champ vide → NULL) → repli sur le code du logement."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    _set_property_keybox(client, owner["headers"], pid, "1111")
    a = _make_booking(client, owner["headers"], pid, keybox_code="9999")
    tok = _stay_token(pid, a["id"])
    assert client.get(f"/b/{tok}/secrets").json()["keybox_code"] == "9999"
    r = client.patch(f"/api/properties/{pid}/bookings/{a['id']}",
                     headers=owner["headers"], json={"keybox_code": ""})
    assert r.status_code == 200
    assert client.get(f"/b/{tok}/secrets").json()["keybox_code"] == "1111"
    assert client.get(f"/api/properties/{pid}/bookings/{a['id']}/keybox",
                      headers=owner["headers"]).json()["keybox_code"] is None


def test_stay_keybox_override_dies_at_j8(client):
    """La surcharge meurt avec la page : à J+8, /b/{t}/secrets répond 404 (le vrai
    code du séjour disparaît avec le lien — LE progrès de sécurité du séjour)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    _set_property_keybox(client, owner["headers"], pid, "1111")
    dead = _make_booking(client, owner["headers"], pid, keybox_code="9999",
                         starts_on=str(_date.today() - _td(days=12)),
                         ends_on=str(_date.today() - _td(days=8)))
    tok = _stay_token(pid, dead["id"])
    assert client.get(f"/b/{tok}/secrets").status_code == 404


def test_stay_keybox_never_in_calendar_or_booking_out(client):
    """La surcharge ne fuit JAMAIS : ni le code ni le bytea dans BookingOut (create/
    patch) ni dans GET /calendar (invariant : lecture d'édition dédiée uniquement)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    a = _make_booking(client, owner["headers"], pid, keybox_code="9999")
    assert "9999" not in json.dumps(a) and "keybox" not in json.dumps(a)
    patched = client.patch(f"/api/properties/{pid}/bookings/{a['id']}",
                           headers=owner["headers"], json={"guest_name": "X"})
    assert "9999" not in patched.text and "keybox" not in patched.text
    cal = client.get(f"/api/properties/{pid}/calendar", headers=owner["headers"])
    assert cal.status_code == 200
    assert "9999" not in cal.text and "keybox" not in cal.text


def test_stay_keybox_encrypted_in_db(client):
    """Chiffrement effectif : la colonne bookings.keybox_code_enc n'est pas le clair
    (même vérification que property_secrets / ical_url_enc)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    a = _make_booking(client, owner["headers"], prop["id"], keybox_code="9999")
    with psycopg.connect(settings.db_dsn) as conn:
        row = conn.execute("SELECT keybox_code_enc FROM bookings WHERE id = %s",
                           (a["id"],)).fetchone()
    enc = bytes(row[0])
    assert b"9999" not in enc and crypto.decrypt(enc) == "9999"


def test_stay_keybox_multi_tenant(client):
    """Un intrus ne peut ni lire ni écrire la surcharge d'un séjour étranger → 404
    (le logement, dans l'URL, n'est pas possédé)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    a = _make_booking(client, owner["headers"], pid, keybox_code="9999")
    intruder = register(client)
    assert client.get(f"/api/properties/{pid}/bookings/{a['id']}/keybox",
                      headers=intruder["headers"]).status_code == 404
    assert client.patch(f"/api/properties/{pid}/bookings/{a['id']}",
                        headers=intruder["headers"],
                        json={"keybox_code": "0000"}).status_code == 404


# ── Fenêtre « Envoyer le guide » (V2-23c, volet 3) ───────────────────────────

def _hex128(tok: str) -> bool:
    """Token = hex 128 bits (même fabrique que guide_token) : 32 caractères hex."""
    return len(tok) == 32 and all(c in "0123456789abcdef" for c in tok)


def test_stay_link_endpoint_generates_hex_token_idempotent(client):
    """`POST …/bookings/{bid}/stay-link` : token hex 128 bits, URL `/b/{token}`
    (sans slug), généré au 1er usage puis réutilisé (double appel = même token)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"], guest_name="Tracy")
    r1 = client.post(f"/api/properties/{prop['id']}/bookings/{b['id']}/stay-link",
                     headers=owner["headers"])
    assert r1.status_code == 200, r1.text
    tok = r1.json()["token"]
    assert _hex128(tok)
    assert r1.json()["url"].endswith(f"/b/{tok}")
    # Idempotence : deuxième appel → MÊME token.
    r2 = client.post(f"/api/properties/{prop['id']}/bookings/{b['id']}/stay-link",
                     headers=owner["headers"])
    assert r2.json()["token"] == tok
    # Le lien mène bien au guide de séjour.
    assert client.get(f"/b/{tok}").status_code == 200


def test_showcase_link_endpoint_generates_hex_token_idempotent(client):
    """`POST …/showcase-link` : token hex 128 bits, URL `/v/{token}`, idempotent."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    r1 = client.post(f"/api/properties/{prop['id']}/showcase-link",
                     headers=owner["headers"])
    assert r1.status_code == 200, r1.text
    tok = r1.json()["token"]
    assert _hex128(tok) and r1.json()["url"].endswith(f"/v/{tok}")
    r2 = client.post(f"/api/properties/{prop['id']}/showcase-link",
                     headers=owner["headers"])
    assert r2.json()["token"] == tok
    assert client.get(f"/v/{tok}").status_code == 200


def test_share_link_endpoints_require_auth(client):
    """Le token n'est JAMAIS créé ni renvoyé par une route publique : sans jeton
    propriétaire, les endpoints de lien répondent 401, et aucun token n'est posé."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"])
    assert client.post(f"/api/properties/{prop['id']}/showcase-link").status_code == 401
    assert client.post(
        f"/api/properties/{prop['id']}/bookings/{b['id']}/stay-link").status_code == 401
    with _dbdict() as conn:
        row = conn.execute(
            "SELECT p.showcase_token AS s, b.stay_token AS t FROM properties p "
            "JOIN bookings b ON b.property_id = p.id WHERE p.id = %s",
            (prop["id"],)).fetchone()
    assert row["s"] is None and row["t"] is None   # rien généré par la tentative anonyme


def test_stay_link_endpoint_multi_tenant_guard(client):
    """Un séjour qui n'appartient pas au logement (ou à un autre propriétaire) →
    404, jamais un token étranger généré."""
    o1 = register(client)
    p1 = _publish_prop(client, o1["headers"])
    o2 = register(client)
    p2 = _publish_prop(client, o2["headers"])
    b2 = _make_booking(client, o2["headers"], p2["id"])
    # o1 tente de générer le lien du séjour de o2 via SON logement → 404 (séjour absent).
    r = client.post(f"/api/properties/{p1['id']}/bookings/{b2['id']}/stay-link",
                    headers=o1["headers"])
    assert r.status_code == 404
    # o1 sur le logement de o2 → 404 (OwnedProperty, multi-tenant).
    r2 = client.post(f"/api/properties/{p2['id']}/bookings/{b2['id']}/stay-link",
                     headers=o1["headers"])
    assert r2.status_code == 404


def test_stay_page_exposes_guest_lang_only_when_offered(client):
    """§3.5 : la fiche expose `data-guest-lang` au DOM du séjour **si et seulement
    si** la langue du locataire est réellement offerte par le guide (une seule
    source de vérité pour app.js). guest_lang vide OU non offerte → attribut absent
    (M-09 intact côté client)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    with _dbdict() as conn:                       # le logement offre l'anglais (publié)
        conn.execute("UPDATE properties SET published_langs = %s WHERE id = %s",
                     (["en"], pid))
        conn.commit()
    # (a) guest_lang='en' offerte → data-guest-lang="en" présent, servi en anglais.
    b = _make_booking(client, owner["headers"], pid, guest_lang="en")
    tok = _stay_token(pid, b["id"])
    r = client.get(f"/b/{tok}")
    assert 'data-guest-lang="en"' in r.text and 'data-lang="en"' in r.text
    # (b) guest_lang vide → attribut absent (branche M-09).
    b2 = _make_booking(client, owner["headers"], pid,
                       starts_on=str(_date.today() + _td(days=30)),
                       ends_on=str(_date.today() + _td(days=35)))
    r2 = client.get(f"/b/{_stay_token(pid, b2['id'])}")
    assert "data-guest-lang" not in r2.text
    # (c) guest_lang non offerte (es non publiée sur ce logement) → attribut absent.
    b3 = _make_booking(client, owner["headers"], pid, guest_lang="es",
                       starts_on=str(_date.today() + _td(days=40)),
                       ends_on=str(_date.today() + _td(days=45)))
    r3 = client.get(f"/b/{_stay_token(pid, b3['id'])}")
    assert "data-guest-lang" not in r3.text


def test_send_templates_localized(client):
    """`GET /send-templates?lang=` renvoie les gabarits d'envoi résolus (FR/EN/ES
    depuis le code, langues supplémentaires via ui_translations). Public, jamais un
    libellé en dur côté front."""
    r_en = client.get("/send-templates?lang=en")
    assert r_en.status_code == 200
    en = r_en.json()
    assert en["subject"] == "Your guide — {property}"
    assert "{name}" in en["hello"]
    fr = client.get("/send-templates?lang=fr").json()
    assert fr["subject"] == "Votre guide — {property}" and fr != en
    # Langue inconnue → repli FR propre (jamais de trou).
    assert client.get("/send-templates?lang=zz").json()["subject"] == fr["subject"]


# ── « Envoyer par Holaguia » : email HTML du guide, backend (V2-23d, volet 1) ──
# L'email part du serveur (synchrone). Le token est assuré côté serveur ; le
# `guide_token` éternel ne figure JAMAIS dans le lien envoyé. Chaque envoi réussi
# est tracé (`guide_sends`) ; une panne SMTP → 502 propre, aucune trace.

from api.deps import get_mailer  # noqa: E402
from api.mailer import ConsoleMailer  # noqa: E402


def _use_mailer(m):
    app.dependency_overrides[get_mailer] = lambda: m


class _BoomMailer:
    """Mailer qui échoue toujours (panne SMTP simulée)."""
    def __init__(self):
        self.sent = []

    def send(self, to, email):
        raise RuntimeError("SMTP down")


def _offer_langs(pid, langs):
    """Force les langues publiées d'un logement (sans passer par l'enrichissement)
    — suffisant pour exercer l'offre de langues de l'envoi."""
    with _dbdict() as conn:
        conn.execute("UPDATE properties SET published_langs = %s WHERE id = %s",
                     (langs, pid))
        conn.commit()


def test_send_guide_requires_auth(client):
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    b = _make_booking(client, owner["headers"], prop["id"], guest_email="g@ex.com")
    r = client.post(f"/api/properties/{prop['id']}/send-guide",
                    json={"kind": "stay", "booking_id": b["id"]})
    assert r.status_code == 401


def test_send_guide_foreign_property_404(client):
    """Multi-tenant : un autre propriétaire ne peut pas envoyer le guide d'un
    logement qui n'est pas le sien (OwnedProperty → 404)."""
    owner1 = register(client)
    prop = _publish_prop(client, owner1["headers"])
    b = _make_booking(client, owner1["headers"], prop["id"], guest_email="g@ex.com")
    owner2 = register(client)
    r = client.post(f"/api/properties/{prop['id']}/send-guide",
                    headers=owner2["headers"],
                    json={"kind": "stay", "booking_id": b["id"]})
    assert r.status_code == 404


def test_send_guide_foreign_booking_404(client):
    """Un séjour d'un AUTRE logement du même propriétaire → 404 (get_booking filtre
    par logement)."""
    owner = register(client)
    propa = _publish_prop(client, owner["headers"])
    propb = _publish_prop(client, owner["headers"], name="Casa B")
    b = _make_booking(client, owner["headers"], propb["id"], guest_email="g@ex.com")
    r = client.post(f"/api/properties/{propa['id']}/send-guide",
                    headers=owner["headers"],
                    json={"kind": "stay", "booking_id": b["id"]})
    assert r.status_code == 404


def test_send_guide_stay_email_content_and_trace(client):
    """Séjour : email HTML soigné, bon token /b/, bonne langue, JAMAIS le
    guide_token ; trace écrite et exposée par /last-send."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid, guide_token = prop["id"], prop["guide_token"]
    _offer_langs(pid, ["fr", "en", "es"])
    b = _make_booking(client, owner["headers"], pid, guest_name="Tracy Russel",
                      guest_email="tracy@ex.com", guest_lang="fr")
    m = ConsoleMailer()          # installé APRÈS l'inscription (email de vérif à part)
    _use_mailer(m)

    r = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                    json={"kind": "stay", "booking_id": b["id"], "lang": "en"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["recipient"] == "tracy@ex.com" and out["lang"] == "en"
    assert out["kind"] == "stay" and out["sent_at"]

    assert len(m.sent) == 1
    to, email = m.sent[0]
    assert to == "tracy@ex.com"
    tok = _stay_token(pid, b["id"])              # idempotent → le token servi
    assert f"/b/{tok}" in email.html
    assert "lang=en" in email.html               # langue choisie forcée sur le lien
    assert "Open the guide" in email.html        # bouton EN
    assert "Tracy" in email.html                 # accueil personnalisé
    # Le guide_token éternel ne fuite JAMAIS (ni HTML ni texte).
    assert guide_token not in email.html and guide_token not in email.text
    assert "/g/" not in email.html

    # Trace écrite + exposée par /last-send.
    ls = client.get(f"/api/properties/{pid}/last-send",
                    headers=owner["headers"],
                    params={"kind": "stay", "booking_id": b["id"]}).json()
    assert ls["sent"] is True and ls["recipient"] == "tracy@ex.com"
    assert ls["lang"] == "en" and ls["sent_at"]


def test_send_guide_showcase_differs_and_requires_recipient(client):
    """Vitrine : destinataire OBLIGATOIRE (422 sinon) ; gabarit distinct du séjour ;
    lien /v/, jamais le guide_token."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid, guide_token = prop["id"], prop["guide_token"]
    m = ConsoleMailer()
    _use_mailer(m)

    # Sans destinataire → 422 (aucun email de fiche pour la vitrine).
    r0 = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                     json={"kind": "showcase"})
    assert r0.status_code == 422
    assert not m.sent

    r = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                    json={"kind": "showcase", "recipient": "buyer@ex.com"})
    assert r.status_code == 200, r.text
    to, email = m.sent[0]
    assert to == "buyer@ex.com"
    show = _showcase_token(owner["email"], pid)
    assert f"/v/{show}" in email.html
    assert guide_token not in email.html and "/g/" not in email.html
    # Distinct du gabarit séjour (sujet & corps de vente).
    assert "visite guidée" in email.subject.lower()
    assert "avant même de réserver" in email.html

    ls = client.get(f"/api/properties/{pid}/last-send", headers=owner["headers"],
                    params={"kind": "showcase"}).json()
    assert ls["sent"] is True and ls["recipient"] == "buyer@ex.com"


def test_send_guide_smtp_failure_is_clean_and_leaves_no_trace(client):
    """Panne SMTP → 502 propre (jamais un 500 nu), AUCUNE ligne guide_sends."""
    boom = _BoomMailer()
    _use_mailer(boom)
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    b = _make_booking(client, owner["headers"], pid, guest_email="g@ex.com")
    r = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                    json={"kind": "stay", "booking_id": b["id"]})
    assert r.status_code == 502
    # Aucune trace : /last-send ne voit rien.
    ls = client.get(f"/api/properties/{pid}/last-send", headers=owner["headers"],
                    params={"kind": "stay", "booking_id": b["id"]}).json()
    assert ls["sent"] is False
    with _dbdict() as conn:
        n = conn.execute("SELECT count(*) AS n FROM guide_sends WHERE property_id = %s",
                         (pid,)).fetchone()["n"]
    assert n == 0


def test_send_guide_rejects_unoffered_language(client):
    """Langue non offerte par le guide → 422 (invariant 15 : jamais une promesse
    intenable)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    b = _make_booking(client, owner["headers"], pid, guest_email="g@ex.com")
    m = ConsoleMailer()
    _use_mailer(m)
    # published_langs vide → seule la langue source est offerte ; 'de' non offerte.
    r = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                    json={"kind": "stay", "booking_id": b["id"], "lang": "de"})
    assert r.status_code == 422
    assert not m.sent


def test_send_templates_kind_aware(client):
    """`/send-templates?kind=` : séjour & vitrine ont des copies distinctes (celles
    de l'email HTML), la maison garde le gabarit utilitaire générique."""
    house = client.get("/send-templates?lang=fr").json()
    stay = client.get("/send-templates?lang=fr&kind=stay").json()
    show = client.get("/send-templates?lang=fr&kind=showcase").json()
    assert house["subject"] == "Votre guide — {property}"
    assert "séjour du" in stay["subject"] and "{start}" in stay["subject"]
    assert "visite guidée" in show["subject"].lower()
    assert show["signoff"] and not stay["signoff"]  # signoff : vitrine seulement
    # EN aussi (repli jamais un trou).
    en_stay = client.get("/send-templates?lang=en&kind=stay").json()
    assert "stay from" in en_stay["subject"]


# ── Envoi automatique du guide à J-7 (V2-23d, volet 2) ──────────────────────
# `guidesend.run_auto_send` contre le vrai PostgreSQL, mailer injecté. Trace
# origin='auto' APRÈS envoi réussi + commit ; le registre est le verrou
# d'idempotence ; un échec SMTP ne trace rien et n'arrête pas la boucle.

class _SelectiveMailer:
    """Mailer inspectable : échoue pour les destinataires de `fail_for`. Enregistre le
    Cci (V2-36 pièce 2) aligné sur `sent`."""
    def __init__(self, fail_for=()):
        self.sent = []
        self.bccs = []
        self.fail_for = set(fail_for)

    def send(self, to, email, *, bcc=None):
        if to in self.fail_for:
            raise RuntimeError("SMTP down for " + to)
        self.sent.append((to, email))
        self.bccs.append(bcc)

    def bcc_of(self, to):
        """Cci enregistré pour le premier envoi à `to` (None si aucun)."""
        for (t, _e), b in zip(self.sent, self.bccs):
            if t == to:
                return b
        return None


def _auto_booking(client, headers, pid, **over):
    """Séjour dans la fenêtre J-7 (arrivée à J+3)."""
    body = {"starts_on": str(_date.today() + _td(days=3)),
            "ends_on": str(_date.today() + _td(days=8)), "nature": "reservation"}
    body.update(over)
    r = client.post(f"/api/properties/{pid}/bookings", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_auto_send_end_to_end_traces_origin_auto_and_is_idempotent(client):
    """Bout-en-bout : email envoyé (bon /b/ token, jamais le guide_token), trace
    origin='auto' + langue ; re-run = zéro double (le registre verrouille).

    `run_auto_send` balaie TOUS les logements (rattrapage ops) → les assertions
    sont **scopées** au séjour créé (destinataire unique), jamais aux compteurs
    globaux d'un `AutoSendReport` partagé avec d'éventuels restes de base."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid, guide_token = prop["id"], prop["guide_token"]
    _offer_langs(pid, ["fr", "en", "es"])
    rcpt = f"e2e-{uuid.uuid4().hex[:8]}@ex.com"
    b = _auto_booking(client, owner["headers"], pid, guest_name="Tracy Russel",
                      guest_email=rcpt, guest_lang="en")
    m = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                today=_date.today())
    email = next(e for to, e in m.sent if to == rcpt)   # scopé au destinataire
    tok = _stay_token(pid, b["id"])
    # EN est la langue « naturelle » du lien (guest_lang offerte) → lien nu, corps EN.
    assert f"/b/{tok}" in email.html and "Open the guide" in email.html
    assert guide_token not in email.html and "/g/" not in email.html

    with _dbdict() as conn:
        row = conn.execute(
            "SELECT origin, lang, recipient FROM guide_sends "
            "WHERE booking_id = %s", (b["id"],)).fetchone()
    assert row["origin"] == "auto" and row["lang"] == "en" and row["recipient"] == rcpt

    # Re-run le même jour : le registre verrouille → aucun nouvel envoi ni trace.
    m2 = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m2, base_url="https://holaguia.com",
                                today=_date.today())
    assert rcpt not in [to for to, _ in m2.sent]
    with _dbdict() as conn:
        n = conn.execute("SELECT count(*) AS n FROM guide_sends WHERE booking_id = %s",
                         (b["id"],)).fetchone()["n"]
    assert n == 1


def test_auto_send_falls_back_to_source_lang_when_guest_lang_unoffered(client):
    """guest_lang non offerte par le guide → repli langue source (invariant 15)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])   # published_langs vide → fr seule
    pid = prop["id"]
    b = _auto_booking(client, owner["headers"], pid,
                      guest_email=f"fb-{uuid.uuid4().hex[:8]}@ex.com",
                      guest_lang="de")               # 'de' non offerte
    m = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                today=_date.today())
    with _dbdict() as conn:
        row = conn.execute("SELECT lang FROM guide_sends WHERE booking_id = %s",
                           (b["id"],)).fetchone()
    assert row["lang"] == "fr"


def test_auto_send_manual_send_suppresses_auto(client):
    """Un envoi MANUEL préexistant (verrou du registre) supprime l'automatique."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    rcpt = f"manu-{uuid.uuid4().hex[:8]}@ex.com"
    b = _auto_booking(client, owner["headers"], pid, guest_email=rcpt)
    _use_mailer(ConsoleMailer())
    r = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                    json={"kind": "stay", "booking_id": b["id"]})
    assert r.status_code == 200
    m = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                today=_date.today())
    assert rcpt not in [to for to, _ in m.sent]      # jamais renvoyé
    with _dbdict() as conn:
        rows = conn.execute("SELECT origin FROM guide_sends WHERE booking_id = %s",
                            (b["id"],)).fetchall()
    assert [r["origin"] for r in rows] == ["manual"]  # une seule trace, manuelle


def test_auto_send_smtp_failure_leaves_no_trace_and_continues(client):
    """Un échec SMTP sur un séjour : aucune trace, réessai demain ; les AUTRES
    séjours continuent (un échec n'arrête pas la boucle)."""
    owner = register(client)
    propa = _publish_prop(client, owner["headers"])
    propb = _publish_prop(client, owner["headers"], name="Casa B")
    boom = f"boom-{uuid.uuid4().hex[:8]}@ex.com"
    okr = f"ok-{uuid.uuid4().hex[:8]}@ex.com"
    ba = _auto_booking(client, owner["headers"], propa["id"], guest_email=boom)
    bb = _auto_booking(client, owner["headers"], propb["id"], guest_email=okr)
    m = _SelectiveMailer(fail_for=[boom])
    with _dbdict() as conn:
        rep = guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                      today=_date.today())
    assert okr in [to for to, _ in m.sent]           # l'autre séjour continue
    assert boom not in [to for to, _ in m.sent]
    assert str(ba["id"]) in rep.failures
    with _dbdict() as conn:
        traced = {str(r["booking_id"]) for r in conn.execute(
            "SELECT booking_id FROM guide_sends WHERE origin = 'auto'").fetchall()}
    assert str(bb["id"]) in traced                   # ok tracé
    assert str(ba["id"]) not in traced               # échec : jamais tracé


def test_auto_send_dry_run_sends_nothing(client):
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    b = _auto_booking(client, owner["headers"], pid, guest_email="g@ex.com")
    m = _SelectiveMailer()
    with _dbdict() as conn:
        rep = guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                      today=_date.today(), dry_run=True)
    assert rep.sent >= 1 and not m.sent          # planifié, jamais envoyé
    with _dbdict() as conn:
        n = conn.execute("SELECT count(*) AS n FROM guide_sends WHERE booking_id = %s",
                         (b["id"],)).fetchone()["n"]
    assert n == 0                                # dry-run ne trace jamais


# ── V2-36 : filets de l'envoi automatique J-7 ───────────────────────────────

def _stay_at(client, headers, pid, days_out, **over):
    """Séjour arrivant à J+`days_out` (contrôle fin de la fenêtre)."""
    body = {"starts_on": str(_date.today() + _td(days=days_out)),
            "ends_on": str(_date.today() + _td(days=days_out + 5)),
            "nature": "reservation"}
    body.update(over)
    r = client.post(f"/api/properties/{pid}/bookings", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_auto_send_bcc_owner_on_automatic_email(client):
    """Pièce 2 — l'envoi automatique met le PROPRIÉTAIRE en Cci (email du compte) :
    preuve de service rendu. Le Cci est dans l'enveloppe SMTP, jamais dans le corps."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    _offer_langs(pid, ["fr", "en"])
    rcpt = f"guest-{uuid.uuid4().hex[:8]}@ex.com"
    _stay_at(client, owner["headers"], pid, 3, guest_email=rcpt, guest_lang="en")
    m = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                today=_date.today())
    assert rcpt in [to for to, _ in m.sent]
    assert m.bcc_of(rcpt) == owner["email"]          # Cci = email du compte
    email = next(e for to, e in m.sent if to == rcpt)
    assert owner["email"] not in email.html          # jamais dans le corps


def test_lang_reminder_at_j8_recorded_pastille_no_send_and_idempotent(client):
    """Pièce 1 — un séjour à J+8 sans langue déclenche une relance « langue non
    précisée » (journal + pastille calendrier), SANS envoi anticipé (hors fenêtre
    d'envoi J-7) ; la relance est idempotente au run suivant (registre)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    _offer_langs(pid, ["fr", "en"])
    rcpt = f"lang-{uuid.uuid4().hex[:8]}@ex.com"
    # J+8 : la VEILLE de l'entrée dans la fenêtre d'envoi, langue vide.
    b = _stay_at(client, owner["headers"], pid, 8, guest_name="Tracy Taylor",
                 guest_email=rcpt, guest_lang=None)

    m = _SelectiveMailer()
    with _dbdict() as conn:
        rep = guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                      today=_date.today())
    assert rep.lang_reminders >= 1
    assert rcpt not in [to for to, _ in m.sent]      # J+8 : hors fenêtre → jamais envoyé
    with _dbdict() as conn:
        n = conn.execute(
            "SELECT count(*) AS n FROM guide_reminders "
            "WHERE booking_id = %s AND code = 'lang_missing'", (b["id"],)).fetchone()["n"]
        gs = conn.execute("SELECT count(*) AS n FROM guide_sends WHERE booking_id = %s",
                          (b["id"],)).fetchone()["n"]
    assert n == 1 and gs == 0

    # Pastille au calendrier (même grammaire que « email manquant »).
    view = client.get(f"/api/properties/{pid}/calendar", headers=owner["headers"]).json()
    row = next(x for x in view["bookings"] if x["id"] == b["id"])
    assert "auto_send_lang_missing" in {mi["code"] for mi in row["missing_info"]}

    # Run suivant le même jour : relance idempotente (registre) → toujours UNE ligne,
    # jamais une par jour (la NEUVE-té est verrouillée par UNIQUE (booking_id, code)).
    m2 = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m2, base_url="https://holaguia.com",
                                today=_date.today())
    with _dbdict() as conn:
        n2 = conn.execute(
            "SELECT count(*) AS n FROM guide_reminders "
            "WHERE booking_id = %s AND code = 'lang_missing'", (b["id"],)).fetchone()["n"]
    assert n2 == 1


def test_auto_send_lang_selection_both_branches(client):
    """§3.5 acté — la langue de l'email : `guest_lang` renseignée & offerte gagne
    (sa langue) ; `guest_lang` vide → repli langue du logement (le cas du 16/08)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])   # langue source fr
    pid = prop["id"]
    _offer_langs(pid, ["fr", "en"])
    en_rcpt = f"en-{uuid.uuid4().hex[:8]}@ex.com"
    fr_rcpt = f"empty-{uuid.uuid4().hex[:8]}@ex.com"
    b_en = _stay_at(client, owner["headers"], pid, 3, guest_email=en_rcpt,
                    guest_lang="en")
    b_fr = _stay_at(client, owner["headers"], pid, 4, guest_email=fr_rcpt,
                    guest_lang=None)               # langue vide → logement (fr)
    m = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                today=_date.today())
    with _dbdict() as conn:
        lang_en = conn.execute("SELECT lang FROM guide_sends WHERE booking_id = %s",
                               (b_en["id"],)).fetchone()["lang"]
        lang_fr = conn.execute("SELECT lang FROM guide_sends WHERE booking_id = %s",
                               (b_fr["id"],)).fetchone()["lang"]
    assert lang_en == "en"       # renseignée & offerte → sa langue
    assert lang_fr == "fr"       # vide → langue du logement (repli §3.5)


def test_auto_send_opt_out_skips_property(client):
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    r = client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                     json={"auto_send_guide": False})
    assert r.status_code == 200 and r.json()["auto_send_guide"] is False
    rcpt = f"optout-{uuid.uuid4().hex[:8]}@ex.com"
    b = _auto_booking(client, owner["headers"], pid, guest_email=rcpt)
    m = _SelectiveMailer()
    with _dbdict() as conn:
        guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                today=_date.today())
    assert rcpt not in [to for to, _ in m.sent]  # logement opt-out : pas d'envoi
    with _dbdict() as conn:
        n = conn.execute("SELECT count(*) AS n FROM guide_sends WHERE booking_id = %s",
                         (b["id"],)).fetchone()["n"]
    assert n == 0


def test_auto_send_logs_stay_in_human_terms_not_uuid(client, caplog):
    """Journal du J-7 en langage humain (audit UX V2-31, principe 0.4) : la ligne
    d'envoi nomme le séjour « séjour <nom> · <dates> · <logement> », jamais l'UUID.
    Un échec SMTP produit un `failure_labels` lisible (repris par le rapport CLI)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"], name="Villa Ballarin")
    pid = prop["id"]
    rcpt = f"human-{uuid.uuid4().hex[:8]}@ex.com"
    b = _auto_booking(client, owner["headers"], pid, guest_name="Tracy Russel",
                      guest_email=rcpt)
    m = _SelectiveMailer()
    with caplog.at_level(logging.INFO, logger="casaguide.guidesend"):
        with _dbdict() as conn:
            guidesend.run_auto_send(conn, m, base_url="https://holaguia.com",
                                    today=_date.today())
    line = next(r.getMessage() for r in caplog.records if rcpt in r.getMessage())
    assert "séjour Tracy Russel · " in line       # nom effectif, pas l'UUID
    assert "Villa Ballarin" in line                # logement nommé
    assert str(b["id"]) not in line                # aucun identifiant technique

    # Un séjour sans nom → « sans nom » (jamais un trou). Et l'échec est lisible.
    boom = f"boom-{uuid.uuid4().hex[:8]}@ex.com"
    bb = _auto_booking(client, owner["headers"], pid, guest_email=boom)
    mf = _SelectiveMailer(fail_for=[boom])
    with _dbdict() as conn:
        rep = guidesend.run_auto_send(conn, mf, base_url="https://holaguia.com",
                                      today=_date.today())
    assert str(bb["id"]) in rep.failures           # id gardé (programmatique)
    label = next(l for l in rep.failure_labels if "sans nom" in l)
    assert "Villa Ballarin" in label and str(bb["id"]) not in label


def test_manual_send_guide_rejects_cancelled_booking(client):
    """Garde de bon sens (volet 2) : un séjour annulé → 422 (lien mort)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    b = _make_booking(client, owner["headers"], pid, guest_email="g@ex.com")
    r0 = client.patch(f"/api/properties/{pid}/bookings/{b['id']}",
                      headers=owner["headers"], json={"status": "cancelled"})
    assert r0.status_code == 200
    _use_mailer(ConsoleMailer())
    r = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                    json={"kind": "stay", "booking_id": b["id"]})
    assert r.status_code == 422


def test_property_out_exposes_and_updates_auto_send_guide(client):
    owner = register(client)
    prop = make_property(client, owner["headers"])
    assert prop["auto_send_guide"] is True           # défaut activé
    r = client.patch(f"/api/properties/{prop['id']}", headers=owner["headers"],
                     json={"auto_send_guide": False})
    assert r.status_code == 200 and r.json()["auto_send_guide"] is False
    r2 = client.get(f"/api/properties/{prop['id']}", headers=owner["headers"])
    assert r2.json()["auto_send_guide"] is False     # persistée


def test_calendar_missing_info_flags_auto_send_email(client):
    """La relance §0.6 « email manquant pour l'envoi automatique » remonte dans le
    calendrier quand l'option est active, disparaît quand on la coupe."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    b = _auto_booking(client, owner["headers"], pid, guest_name="Sans Email")
    view = client.get(f"/api/properties/{pid}/calendar", headers=owner["headers"]).json()
    row = next(x for x in view["bookings"] if x["id"] == b["id"])
    codes = {mi["code"] for mi in row["missing_info"]}
    assert "auto_send_email_missing" in codes
    # On coupe l'envoi automatique → le motif disparaît.
    client.patch(f"/api/properties/{pid}", headers=owner["headers"],
                 json={"auto_send_guide": False})
    view2 = client.get(f"/api/properties/{pid}/calendar", headers=owner["headers"]).json()
    row2 = next(x for x in view2["bookings"] if x["id"] == b["id"])
    assert "auto_send_email_missing" not in {mi["code"] for mi in row2["missing_info"]}


# ── Photo de couverture du logement (V2-30) ─────────────────────────────────

def test_cover_set_from_existing_photo_and_validation(client):
    """Désigner une couverture : photo de CE logement acceptée ; média étranger →
    422 ; média non-photo (PDF) → 422 ; PropertyOut expose cover_media_id."""
    alice = register(client)
    prop = make_property(client, alice["headers"])
    pid = prop["id"]
    # Une photo rattachée à une section (choisie parmi les photos du guide).
    photo = _upload(client, alice["headers"], pid, section_code="A_keybox").json()

    r = client.put(f"/api/properties/{pid}/cover", headers=alice["headers"],
                   json={"media_id": photo["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["cover_media_id"] == photo["id"]
    # GET du logement expose bien la couverture.
    assert client.get(f"/api/properties/{pid}", headers=alice["headers"]) \
        .json()["cover_media_id"] == photo["id"]

    # Média d'un AUTRE logement → 422 (garde multi-tenant + cohérence).
    other = make_property(client, alice["headers"], name="Autre")
    foreign = _upload(client, alice["headers"], other["id"]).json()
    rf = client.put(f"/api/properties/{pid}/cover", headers=alice["headers"],
                    json={"media_id": foreign["id"]})
    assert rf.status_code == 422

    # Média non-photo (PDF) → 422 (une couverture est une image).
    pdf = _upload(client, alice["headers"], pid, data=_PDF_BYTES,
                  filename="doc.pdf", content_type="application/pdf").json()
    rp = client.put(f"/api/properties/{pid}/cover", headers=alice["headers"],
                    json={"media_id": pdf["id"]})
    assert rp.status_code == 422

    # Retirer : NULL, sans supprimer le média.
    r0 = client.put(f"/api/properties/{pid}/cover", headers=alice["headers"],
                    json={"media_id": None})
    assert r0.status_code == 200 and r0.json()["cover_media_id"] is None
    assert client.get(f"/api/properties/{pid}/media/{photo['id']}/file",
                      headers=alice["headers"]).status_code == 200


def test_cover_drives_og_on_three_prefixes(client):
    """La couverture passe en premier dans l'og-image des trois préfixes (/g/, /b/,
    /v/) — la carte de prévisualisation de tout lien partagé."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    # Une photo de section (visible) + une photo de couverture DÉDIÉE (sans section).
    section_photo = _upload(client, owner["headers"], pid,
                            section_code="A_keybox").json()
    cover = _upload(client, owner["headers"], pid).json()   # section_id NULL
    client.put(f"/api/properties/{pid}/cover", headers=owner["headers"],
               json={"media_id": cover["id"]})

    # /g/ : og:image = la couverture (pas la photo de section, pas l'image générée).
    page = client.get(f"/g/{token}")
    assert f'og:image" content="' in page.text
    assert f"/g/{token}/media/{cover['id']}" in page.text
    assert f"/g/{token}/og-image.png" not in page.text

    # /v/ (vitrine) : même couverture, servie via le préfixe /v/.
    show = _showcase_token(owner["email"], pid)
    vpage = client.get(f"/v/{show}")
    assert f"/v/{show}/media/{cover['id']}" in vpage.text

    # /b/ (séjour) : idem via /b/.
    b = _make_booking(client, owner["headers"], pid, guest_email="g@ex.com")
    tok = _stay_token(pid, b["id"])
    bpage = client.get(f"/b/{tok}")
    assert f"/b/{tok}/media/{cover['id']}" in bpage.text
    assert token not in bpage.text                       # jamais le guide_token

    # La couverture est bien servable par les routes médias publiques des 3 préfixes.
    assert client.get(f"/g/{token}/media/{cover['id']}").status_code == 200
    assert client.get(f"/v/{show}/media/{cover['id']}").status_code == 200
    assert client.get(f"/b/{tok}/media/{cover['id']}").status_code == 200


def test_cover_media_without_section_never_leaks_into_section_render(client):
    """Un média sans section (couverture dédiée) ne fuit dans AUCUN rendu de
    section du guide : il n'apparaît que dans l'og-image, jamais comme galerie."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    section_photo = _upload(client, owner["headers"], pid,
                            section_code="A_keybox").json()
    cover = _upload(client, owner["headers"], pid).json()   # sans section
    client.put(f"/api/properties/{pid}/cover", headers=owner["headers"],
               json={"media_id": cover["id"]})

    page = client.get(f"/g/{token}").text
    # La photo de SECTION est bien rendue en galerie.
    assert f'<img src="/g/{token}/media/{section_photo["id"]}"' in page
    # La couverture (sans section) n'est JAMAIS rendue comme contenu de section.
    assert f'<img src="/g/{token}/media/{cover["id"]}"' not in page
    assert f'data-full="/g/{token}/media/{cover["id"]}"' not in page
    # Elle n'apparaît que dans l'og-image (URL absolue de la meta).
    assert f"/g/{token}/media/{cover['id']}" in page


def test_cover_deleted_sets_null_and_falls_back(client):
    """Suppression du média de couverture → cover_media_id repasse à NULL (ON DELETE
    SET NULL) et l'og retombe sur la première photo."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    first = _upload(client, owner["headers"], pid, section_code="A_keybox").json()
    cover = _upload(client, owner["headers"], pid).json()
    client.put(f"/api/properties/{pid}/cover", headers=owner["headers"],
               json={"media_id": cover["id"]})

    # Supprimer le média de couverture.
    assert client.delete(f"/api/properties/{pid}/media/{cover['id']}",
                         headers=owner["headers"]).status_code == 204
    assert client.get(f"/api/properties/{pid}", headers=owner["headers"]) \
        .json()["cover_media_id"] is None
    # Repli : la première photo (ici celle de la section visible) pilote l'og.
    page = client.get(f"/g/{token}").text
    assert f"/g/{token}/media/{first['id']}" in page
    assert f"/g/{token}/og-image.png" not in page


def test_cover_drives_email_thumbnail(client):
    """La vignette des emails d'envoi (séjour ET vitrine) prend la couverture en
    premier ; à défaut la première photo, puis l'image générée."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid = prop["id"]
    _upload(client, owner["headers"], pid, section_code="A_keybox")   # 1re photo
    cover = _upload(client, owner["headers"], pid).json()
    client.put(f"/api/properties/{pid}/cover", headers=owner["headers"],
               json={"media_id": cover["id"]})
    m = ConsoleMailer()
    _use_mailer(m)

    # Séjour.
    b = _make_booking(client, owner["headers"], pid, guest_email="g@ex.com")
    tok = _stay_token(pid, b["id"])
    r = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                    json={"kind": "stay", "booking_id": b["id"]})
    assert r.status_code == 200, r.text
    _to, email = m.sent[-1]
    assert f"/b/{tok}/media/{cover['id']}" in email.html

    # Vitrine.
    r2 = client.post(f"/api/properties/{pid}/send-guide", headers=owner["headers"],
                     json={"kind": "showcase", "recipient": "buyer@ex.com"})
    assert r2.status_code == 200, r2.text
    show = _showcase_token(owner["email"], pid)
    _to2, email2 = m.sent[-1]
    assert f"/v/{show}/media/{cover['id']}" in email2.html


def test_no_cover_keeps_first_photo_behavior(client):
    """Non-régression : sans couverture, l'og prend la première photo (comportement
    d'aujourd'hui à l'identique)."""
    owner = register(client)
    prop = _publish_prop(client, owner["headers"])
    pid, token = prop["id"], prop["guide_token"]
    assert client.get(f"/api/properties/{pid}", headers=owner["headers"]) \
        .json()["cover_media_id"] is None
    photo = _upload(client, owner["headers"], pid, section_code="A_keybox").json()
    page = client.get(f"/g/{token}").text
    assert f"/g/{token}/media/{photo['id']}" in page   # 1re photo pilote l'og
    assert f"/g/{token}/og-image.png" not in page


# ── OPS-3 : /health, sonde profonde et bon marché ────────────────────────────

def test_health_ok_reports_version_and_timestamp(client):
    """Base OK → 200 avec status ok + version déployée + horodatage UTC."""
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body.get("version")                 # SHA des assets (au moins 'dev')
    assert "T" in body.get("time", "")         # ISO 8601 (horodatage)


def test_health_503_when_database_unreachable(client, monkeypatch):
    """Base KO (connexion injectée en échec) → 503 avec la cause en clair (jamais le
    DSN), tout en portant version + horodatage."""
    from api import main as api_main

    def _boom():
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(api_main.enrich_db, "connect", _boom)
    r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "error"
    assert "database" in body["reason"]        # cause en clair
    assert "connection refused" not in body["reason"]  # jamais le détail brut/DSN
    assert body.get("version") and "T" in body.get("time", "")


def test_guest_guide_hides_tobacco_rubric_outside_licensed_countries(client):
    """V2-88 — un guide VOYAGEUR suisse dont la base porte déjà un « tabac » publié (avant
    V2-88) ne l'affiche plus, ni en HTML ni en /data ; un guide espagnol garde son estanco."""
    from api import repo
    from enrich import db as edb
    made = []
    try:
        for cc, city, name in (("CH", "Nendaz", "Aux Arcanes"), ("ES", "Orihuela Costa", "Estanco nº 3")):
            with edb.connect() as conn:
                prop = repo.create_guest_property(conn, name=f"G {city}", city=city,
                                                  country_code=cc, lat=46.18, lon=7.29)
                pid = str(prop["id"]); made.append(pid)
                conn.execute(
                    """INSERT INTO pois (property_id, category_code, name, geom, source,
                                         source_ref, status)
                       VALUES (%s,'tobacco',%s,ST_SetSRID(ST_MakePoint(7.30,46.21),4326),
                               'osm',%s,'approved')""", (pid, name, f"node/{uuid.uuid4().int % 10**9}"))
                edb.publish_property(conn, pid)
                conn.commit()
                token = conn.execute("SELECT guide_token FROM properties WHERE id=%s",
                                     (pid,)).fetchone()["guide_token"]
            html = client.get(f"/g/{token}").text
            data = client.get(f"/g/{token}/data").json()
            names = {p["name"] for p in data["pois"]}
            if cc == "CH":
                assert name not in html and name not in names
            else:
                assert name in html and name in names
    finally:
        with psycopg.connect(settings.db_dsn) as conn:
            conn.execute("DELETE FROM properties WHERE id = ANY(%s)", (made,))
            conn.commit()


# ── Provenance par champ (V2-91) ─────────────────────────────────────────────

_MIGRATION_042 = (Path(__file__).resolve().parents[2]
                  / "db" / "migrations" / "042_poi_provenance.sql")


def _poi_row(poi_id: str) -> dict:
    with _dbdict() as conn:
        return conn.execute(
            "SELECT status, human_fields, status_by, status_at, updated_at "
            "FROM pois WHERE id = %s", (poi_id,)).fetchone()


def _insert_raw_poi(pid: str, *, source="osm", status="suggested", **cols) -> str:
    """POI inséré à la main, provenance aux valeurs par défaut (= état d'avant 042)."""
    base = {"category_code": "restaurant", "name": "Bar Central"}
    base.update(cols)
    names = ", ".join(base)
    ph = ", ".join(f"%({k})s" for k in base)
    with _dbdict() as conn:
        poi_id = str(conn.execute(
            f"""INSERT INTO pois (property_id, geom, source, status, {names})
                VALUES (%(pid)s, ST_SetSRID(ST_MakePoint(-0.74, 37.9), 4326),
                        %(source)s, %(status)s, {ph}) RETURNING id""",
            {"pid": pid, "source": source, "status": status, **base},
        ).fetchone()["id"])
        conn.commit()
    return poi_id


def test_edit_poi_locks_only_really_changed_fields_and_accumulates(client):
    """V2-91 tests 1 & 2 : le formulaire renvoie TOUS les champs, un seul diffère →
    un seul champ dans `human_fields` ; une seconde édition cumule, sans doublon ;
    `status_by='owner'` et `status_at` posés."""
    owner = register(client)
    pid = make_property(client, owner["headers"])["id"]
    poi_id = _insert_raw_poi(pid, address="Calle Mayor 3", phone="+34 965 00 00 00",
                             website="https://bar.example", opening_hours="Mo-Su 08:00-23:00")
    current = next(p for p in client.get(f"/api/properties/{pid}/pois",
                                         headers=owner["headers"]).json()
                   if p["id"] == poi_id)
    assert current["human_fields"] == [] and current["status_by"] is None
    form = {k: current[k] for k in repo._POI_EDITABLE}
    form["phone"] = "+34 965 11 11 11"
    r = client.patch(f"/api/properties/{pid}/pois/{poi_id}",
                     headers=owner["headers"], json=form)
    assert r.status_code == 200, r.text
    row = _poi_row(poi_id)
    assert row["status"] == "edited" and row["human_fields"] == ["phone"]
    assert row["status_by"] == "owner" and row["status_at"] is not None

    # Seconde édition : phone renvoyé à l'identique + website changé → cumul, sans doublon.
    form["website"] = "https://bar-central.example"
    r = client.patch(f"/api/properties/{pid}/pois/{poi_id}",
                     headers=owner["headers"], json=form)
    assert r.status_code == 200, r.text
    assert sorted(_poi_row(poi_id)["human_fields"]) == ["phone", "website"]
    # Re-changer un champ déjà verrouillé ne le duplique pas.
    form["phone"] = "+34 965 22 22 22"
    client.patch(f"/api/properties/{pid}/pois/{poi_id}", headers=owner["headers"], json=form)
    assert sorted(_poi_row(poi_id)["human_fields"]) == ["phone", "website"]
    # Exposé dans la liste des fiches (§5 du brief).
    got = next(p for p in client.get(f"/api/properties/{pid}/pois",
                                     headers=owner["headers"]).json() if p["id"] == poi_id)
    assert sorted(got["human_fields"]) == ["phone", "website"] and got["status_by"] == "owner"


def test_create_manual_poi_locks_provided_fields_and_geom(client):
    """V2-91 test 3 : création manuelle → tous les champs FOURNIS + `geom`
    verrouillés (un champ laissé vide n'est pas « saisi ») ; status_by='owner'."""
    owner = register(client)
    pid = make_property(client, owner["headers"])["id"]
    r = client.post(f"/api/properties/{pid}/pois", headers=owner["headers"],
                    json={"category_code": "restaurant", "name": "El Meson",
                          "lat": 37.929, "lon": -0.747, "phone": "+34 966 00 00 00",
                          "owner_comment": "Notre cantine"})
    assert r.status_code == 201, r.text
    poi = r.json()
    assert sorted(poi["human_fields"]) == sorted(
        ["category_code", "name", "phone", "owner_comment", "geom"])
    assert poi["status_by"] == "owner"
    assert _poi_row(poi["id"])["status_at"] is not None


def test_status_by_tracks_owner_judge_and_reset_on_suggested(client):
    """V2-91 test 4 : Approuver/Rejeter → 'owner' ; juge → 'judge' ; retour à
    'suggested' → NULL. Statuer ne verrouille aucun champ."""
    from enrich import db as enrich_db  # noqa: PLC0415
    owner = register(client)
    pid = make_property(client, owner["headers"])["id"]
    a = _insert_raw_poi(pid, name="A")
    b = _insert_raw_poi(pid, name="B")
    h = owner["headers"]
    assert client.post(f"/api/properties/{pid}/pois/{a}/approve", headers=h).status_code == 200
    row = _poi_row(a)
    assert (row["status"], row["status_by"], row["human_fields"]) == ("approved", "owner", [])
    assert row["status_at"] is not None
    client.post(f"/api/properties/{pid}/pois/{a}/reject", headers=h)
    assert _poi_row(a)["status_by"] == "owner"
    back = client.post(f"/api/properties/{pid}/pois/{a}/status", headers=h,
                       json={"status": "suggested"})
    assert back.json()["status"] == "suggested"
    assert _poi_row(a)["status_by"] is None

    with _dbdict() as conn:
        assert enrich_db.apply_judge_verdict(conn, b, "rejected", {"verdict": "reject"}) == 1
        conn.commit()
    row = _poi_row(b)
    assert (row["status"], row["status_by"]) == ("rejected", "judge")
    assert row["status_at"] is not None and row["human_fields"] == []


def test_migration_042_backfills_provenance_and_is_replayable(client):
    """V2-91 test 6 (volet synthétique — le volet « état antérieur réel » est joué
    sur une copie de la base, cf. rapport) : chaque ligne du tableau de reprise, puis
    rejeu sans effet — y compris sur une provenance posée par le code après la 042."""
    owner = register(client)
    h = owner["headers"]
    pid = make_property(client, h)["id"]
    gpid = make_property(client, h, name="Guide voyageur")["id"]
    with _dbdict() as conn:
        conn.execute("UPDATE properties SET guest_guide = TRUE WHERE id = %s", (gpid,))
        conn.commit()
    full = {"address": "Calle 1", "phone": "+34 1", "website": None}
    owner_poi = _insert_raw_poi(pid, source="owner", status="approved", **full)
    edited = _insert_raw_poi(pid, status="edited", **full)
    appr_guest = _insert_raw_poi(gpid, status="approved")
    rej_guest = _insert_raw_poi(gpid, status="rejected")
    appr_other = _insert_raw_poi(pid, status="approved")
    rej_other = _insert_raw_poi(pid, status="rejected")
    sugg = _insert_raw_poi(pid)
    owner_sugg = _insert_raw_poi(pid, source="owner", status="suggested")
    # Une provenance POSÉE PAR LE CODE après la 042 : le rejeu ne doit pas l'écraser.
    by_code = _insert_raw_poi(pid, status="edited", phone="+34 9")
    with _dbdict() as conn:
        conn.execute("UPDATE pois SET human_fields = '{phone}', status_by = 'owner', "
                     "status_at = now() WHERE id = %s", (by_code,))
        conn.commit()
    before = {i: _poi_row(i) for i in (owner_poi, edited, appr_guest, appr_other, by_code)}
    sql = _MIGRATION_042.read_text()

    def snapshot():
        return {i: _poi_row(i) for i in (owner_poi, edited, appr_guest, rej_guest,
                                         appr_other, rej_other, sugg, owner_sugg, by_code)}

    with _dbdict() as conn:
        conn.execute(sql); conn.commit()
    s1 = snapshot()
    with _dbdict() as conn:
        conn.execute(sql); conn.commit()
    s2 = snapshot()

    assert sorted(s1[owner_poi]["human_fields"]) == sorted(
        ["category_code", "name", "address", "phone", "geom"])
    assert s1[owner_poi]["status_by"] == "owner"
    assert sorted(s1[edited]["human_fields"]) == sorted(
        ["category_code", "name", "address", "phone"])
    assert s1[edited]["status_by"] == "owner"
    for i in (appr_guest, rej_guest):
        assert (s1[i]["human_fields"], s1[i]["status_by"]) == ([], "judge")
    for i in (appr_other, rej_other):
        assert (s1[i]["human_fields"], s1[i]["status_by"]) == ([], "owner")
    assert (s1[sugg]["human_fields"], s1[sugg]["status_by"], s1[sugg]["status_at"]) \
        == ([], None, None)
    # Saisie propriétaire revenue à 'suggested' : champs humains, mais personne n'a statué.
    assert "geom" in s1[owner_sugg]["human_fields"] and s1[owner_sugg]["status_by"] is None
    # status_at = updated_at d'avant ; updated_at non réécrit par la reprise.
    for i in (owner_poi, edited, appr_guest, appr_other):
        assert s1[i]["status_at"] == before[i]["updated_at"]
        assert s1[i]["updated_at"] == before[i]["updated_at"]
    assert s1[by_code]["human_fields"] == ["phone"]
    assert s1[by_code]["status_at"] == before[by_code]["status_at"]
    assert s2 == s1


def test_poi_provenance_constraints(client):
    """Les CHECK de la 042 : `status_by` ∈ {owner, judge, NULL} ; `human_fields` ⊂
    LOCKABLE_FIELDS — et la liste SQL est EXACTEMENT celle de `enrich.locks`."""
    from enrich.locks import LOCKABLE_FIELDS  # noqa: PLC0415
    import re  # noqa: PLC0415
    sql = _MIGRATION_042.read_text()
    m = re.search(r"human_fields <@ ARRAY\[(.*?)\]::text\[\]", sql, re.S)
    assert m and tuple(re.findall(r"'(\w+)'", m.group(1))) == LOCKABLE_FIELDS
    schema = (Path(__file__).resolve().parents[2] / "db" / "schema.sql").read_text()
    m = re.search(r"human_fields <@ ARRAY\[(.*?)\]::text\[\]", schema, re.S)
    assert m and tuple(re.findall(r"'(\w+)'", m.group(1))) == LOCKABLE_FIELDS
    owner = register(client)
    poi_id = _insert_raw_poi(make_property(client, owner["headers"])["id"])
    with _dbdict() as conn:
        for bad in ("UPDATE pois SET status_by = 'robot' WHERE id = %s",
                    "UPDATE pois SET human_fields = '{status}' WHERE id = %s"):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(bad, (poi_id,))
            conn.rollback()


# ── Journal des modifications (V2-92) ────────────────────────────────────────

def _journal(pid: str) -> list[dict]:
    with _dbdict() as conn:
        return conn.execute("SELECT * FROM content_changes WHERE property_id = %s "
                            "ORDER BY id", (pid,)).fetchall()


def test_owner_paths_are_journaled_as_owner(client):
    """V2-92 test 1 : création manuelle (`create` + instantané), Approuver/Rejeter
    (`status`) et édition (`update` par champ + `status`) → auteur `owner`."""
    owner = register(client)
    h = owner["headers"]
    pid = make_property(client, h)["id"]
    created = client.post(f"/api/properties/{pid}/pois", headers=h,
                          json={"category_code": "restaurant", "name": "El Meson",
                                "lat": 37.929, "lon": -0.747}).json()
    sugg = _insert_raw_poi(pid, name="Suggéré")
    client.post(f"/api/properties/{pid}/pois/{sugg}/approve", headers=h)
    form = {"name": "El Mesón", "phone": "+34 966 00 00 00"}
    client.patch(f"/api/properties/{pid}/pois/{created['id']}", headers=h, json=form)

    rows = _journal(pid)
    assert {r["actor"] for r in rows} == {"owner"}
    create = next(r for r in rows if r["action"] == "create")
    assert str(create["entity_id"]) == created["id"]
    assert create["new_value"]["name"] == "El Meson"
    assert create["new_value"]["geom"] == {"lat": 37.929, "lon": -0.747}
    approve = next(r for r in rows if str(r["entity_id"]) == sugg)
    assert approve["action"] == "status" and approve["new_value"]["status"] == "approved"
    edits = {r["field"]: r for r in rows
             if str(r["entity_id"]) == created["id"] and r["action"] != "create"}
    assert set(edits) == {"name", "phone", "status"}
    assert (edits["name"]["old_value"], edits["name"]["new_value"]) == ("El Meson", "El Mesón")
    assert edits["status"]["new_value"]["status"] == "edited"


def test_owner_actor_never_leaks_to_next_request_on_same_connection(client):
    """V2-92 test 12 : deux « requêtes » successives sur la MÊME connexion — la
    première déclare `owner` (édition), la seconde n'en déclare aucun → `system`.
    La variable est de TRANSACTION : elle meurt au commit de la première."""
    owner = register(client)
    pid = make_property(client, owner["headers"])["id"]
    poi = _insert_raw_poi(pid, status="approved", phone="+34 1")
    from enrich import db as enrich_db  # noqa: PLC0415
    with enrich_db.connect() as conn:
        repo.edit_poi(conn, pid, poi, {"phone": "+34 2"})     # requête 1 (owner)
        conn.commit()
        conn.execute("UPDATE pois SET website = 'https://x.example' WHERE id = %s",
                     (poi,))                                   # requête 2 (rien déclaré)
        conn.commit()
        # Cas nu : `declare` sans restauration (pas de `acting`) — seule la portée
        # TRANSACTION protège la requête suivante.
        from enrich import journal  # noqa: PLC0415
        journal.declare(conn, "owner")
        conn.execute("UPDATE pois SET address = 'Calle 9' WHERE id = %s", (poi,))
        conn.commit()
        conn.execute("UPDATE pois SET locality = 'Torrevieja' WHERE id = %s", (poi,))
        conn.commit()
    rows = {r["field"]: r["actor"] for r in _journal(pid) if r["action"] == "update"}
    assert rows == {"phone": "owner", "website": "system",
                    "address": "owner", "locality": "system"}


def test_changes_endpoint_owner_only_filtered_paginated(client):
    """V2-92 § 6 : GET /changes — propriétaire seul (404 sinon), plus récentes
    d'abord, filtre par fiche, pagination par curseur `before_id`."""
    owner = register(client)
    h = owner["headers"]
    pid = make_property(client, h)["id"]
    a = _insert_raw_poi(pid, name="A")
    b = _insert_raw_poi(pid, name="B")
    for poi, verb in ((a, "approve"), (b, "approve"), (a, "reject")):
        assert client.post(f"/api/properties/{pid}/pois/{poi}/{verb}",
                           headers=h).status_code == 200
    r = client.get(f"/api/properties/{pid}/changes", headers=h)
    assert r.status_code == 200, r.text
    allrows = r.json()
    assert len(allrows) == 3
    assert [x["id"] for x in allrows] == sorted((x["id"] for x in allrows), reverse=True)
    only_a = client.get(f"/api/properties/{pid}/changes?poi_id={a}", headers=h).json()
    assert {x["entity_id"] for x in only_a} == {a} and len(only_a) == 2
    page1 = client.get(f"/api/properties/{pid}/changes?limit=2", headers=h).json()
    page2 = client.get(f"/api/properties/{pid}/changes?limit=2&before_id={page1[-1]['id']}",
                       headers=h).json()
    assert [x["id"] for x in page1 + page2] == [x["id"] for x in allrows]
    intruder = register(client)
    assert client.get(f"/api/properties/{pid}/changes",
                      headers=intruder["headers"]).status_code == 404
    assert client.get(f"/api/properties/{pid}/changes").status_code == 401
