"""V2-115 — `ops/geocode_compare.py` : ce qu'un autre géocodeur sauverait, en LECTURE SEULE.

Lecture des services sur des réponses RÉELLES relevées le 9/12 depuis le poste d'André
(`fixtures/v2115_geocoders_20261209.json`, produit par le script lui-même avec `--save`) :
CartoCiudad sur les 12 adresses refusées en production, GeoAdmin et Géoplateforme sur des
adresses réelles du dépôt. Photon était injoignable : aucune réponse, donc aucun test de sa
lecture. Classement gain / désaccord / perdu sur ces mêmes réponses ; passage complet sans
réseau (réponses rejouées) ; base en transaction lecture seule ; aucun appel au modèle."""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT / "backend"))

import geocode_compare as G  # noqa: E402
from enrich.settings import settings  # noqa: E402

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "v2115_geocoders_20261209.json")
                     .read_text(encoding="utf-8"))
CASES = {c["address"]: c for c in FIXTURE["cases"]}
ADDRESSES = ROOT / "ops" / "data" / "v2115_adresses_refusees.txt"


def _raw(address: str, service: str) -> list[dict]:
    return CASES[address]["services"][service]["raw"]


def _parts(address: str) -> dict:
    return G.parse_address(address, CASES[address].get("parts", {}).get("city"))


# ── Découpage d'adresse (pur) ────────────────────────────────────────────────

@pytest.mark.parametrize("address, expected", [
    ("Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona", "Carrer de Sardenya 209, Barcelona"),
    ("Calle la Niña, Edificio Arenal, Local 10, 03710 Calp, Alicante", "Calle la Niña, Calp"),
    ("Calle La Niña, 7, Local 36, 03710 Calpe (Alicante)", "Calle La Niña 7, Calpe"),
    ("Ctra. Nacional N-332, km 169, 03710 Calpe (Alicante)", "N-332 km 169, Calpe"),
    ("Carretera A-2233, km 10,3, 11159 Zahora, Barbate (Cádiz)", "A-2233 km 10, Zahora"),
    ("Plaça del Mercat de Pagès, Barcelona", "Plaça del Mercat de Pagès, Barcelona"),
    ("18Bis rue du huit mai, 33340 Bégadan", "18 rue du huit mai, Bégadan"),
    ("Pharmacie Puyjoursain, 1 route de Saint-Saturnin, 33340 Bégadan",
     "1 route de Saint-Saturnin, Bégadan"),
    ("Le Gurp, route de l'océan, 33590 Grayan-et-l'Hôpital",
     "route de l'océan, Grayan-et-l'Hôpital"),
])
def test_parse_address_cleans_what_cartociudad_refuses(address, expected):
    # Relevé 9/12 : l'adresse brute (CP, « bis », « local 2 ») ne rend RIEN chez CartoCiudad.
    assert G.query_text(G.parse_address(address)) == expected


def test_road_postcode_is_not_read_from_the_road_number():
    p = G.parse_address("Carretera A-2233, km 10,3, 11159 Zahora, Barbate (Cádiz)")
    assert (p["road"], p["km"], p["postcode"], p["city"]) == ("A-2233", 10, "11159", "Zahora")


# ── Lecture des réponses RÉELLES ─────────────────────────────────────────────

def test_fixture_is_real_and_dated():
    prov = FIXTURE["_provenance"]
    assert prov["relevé_le"] == "2026-12-09"
    assert "injoignable" in " ".join(prov["NON_RELEVÉ"])
    # Photon : aucune réponse relevée, seulement l'erreur.
    for c in FIXTURE["cases"]:
        ph = c["services"].get("photon")
        if ph:
            assert ph["candidate"]["status"] in ("erreur", "hors_jeu")
            assert all("body" not in r for r in ph["raw"])


def test_cartociudad_portal_number_is_numero():
    a = "Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona"
    c = G.CartoCiudad.read(_raw(a, "cartociudad")[0]["body"], _parts(a))
    assert c["precision"] == "numero" and c["label"] == "CALLE SARDENYA 209, Barcelona"
    assert c["lat"] == pytest.approx(41.39933, abs=1e-4)


def test_cartociudad_neighbour_portal_is_street_only():
    # « La Niña 7 » → le service rend le portail 6 : la rue, pas le numéro.
    a = "Calle La Niña, 7, Local 36, 03710 Calpe (Alicante)"
    c = G.CartoCiudad.read(_raw(a, "cartociudad")[0]["body"], _parts(a))
    assert c["precision"] == "rue" and "6" in c["label"]


def test_cartociudad_road_km_is_numero():
    a = "Ctra. Nacional N-332, km 169, 03710 Calpe (Alicante)"
    c = G.CartoCiudad.read(_raw(a, "cartociudad")[0]["body"], _parts(a))
    assert c["precision"] == "numero" and "km 169" in c["label"]


def test_cartociudad_street_needs_find_for_its_geometry():
    # `callejero` arrive à lat = lng = 0 : sans `find`, rien ; avec, un point SUR la voie.
    a = "Calle El Chorrillo, 11150 Vejer de la Frontera"
    raw = _raw(a, "cartociudad")
    assert raw[0]["body"][0]["lat"] == 0 and raw[1]["params"]["type"] == "callejero"
    assert G.CartoCiudad.read(raw[0]["body"], _parts(a))["found"] is False
    c = G.CartoCiudad.read(raw[0]["body"], _parts(a), find=lambda it: raw[1]["body"])
    assert c["precision"] == "rue" and c["muni"] == "Vejer de la Frontera"
    assert 36.24 < c["lat"] < 36.26 and -5.98 < c["lon"] < -5.96


def test_cartociudad_nothing():
    a = "Calle Alacant, 03725 Teulada-Moraira"
    assert _raw(a, "cartociudad")[0]["body"] == []
    assert G.CartoCiudad.read([], _parts(a))["found"] is False


def test_geoadmin_exact_and_fuzzy():
    a = "Route de la Télécabine 12, 1997 Haute-Nendaz"
    body = _raw(a, "geoadmin")[0]["body"]
    c = G.GeoAdmin.read(body, _parts(a))
    assert c["precision"] == "numero" and "Télécabine 12" in c["label"]
    # « Rue du Bourg 5 » → recherche FLOUE, « Rue du Parc 1 » : jamais précise.
    b = "Rue du Bourg 5, 1950 Sion"
    body = _raw(b, "geoadmin")[0]["body"]
    assert body.get("fuzzy") == "true"
    c = G.GeoAdmin.read(body, _parts(b))
    assert c["precision"] == "approx" and "Rue du Parc" in c["label"]


def test_geoplateforme_types():
    a = "Pharmacie Puyjoursain, 1 route de Saint-Saturnin, 33340 Bégadan"
    c = G.Geoplateforme.read(_raw(a, "geoplateforme")[0]["body"])
    assert c["precision"] == "numero" and c["muni"] == "Bégadan"
    b = "Le Gurp, route de l'océan, 33590 Grayan-et-l'Hôpital"
    c = G.Geoplateforme.read(_raw(b, "geoplateforme")[0]["body"])
    assert c["precision"] == "rue"
    assert G.geopf_precision({"type": "municipality"}) == "localite"


def test_recorded_candidates_match_a_fresh_read():
    """Chaque candidat consigné dans la fixture est celui que la lecture rend aujourd'hui."""
    readers = {"geoadmin": lambda raw, p: G.GeoAdmin.read(raw[0]["body"], p),
               "geoplateforme": lambda raw, p: G.Geoplateforme.read(raw[0]["body"]),
               "cartociudad": lambda raw, p: G.CartoCiudad.read(
                   raw[0]["body"], p, find=lambda it: raw[1]["body"])}
    n = 0
    for c in FIXTURE["cases"]:
        for name, s in c["services"].items():
            if name not in readers:
                continue
            got = readers[name](s["raw"], G.parse_address(c["address"], c["parts"]["city"]))
            rec = s["candidate"]
            assert (got["found"], got["precision"], got["label"]) == \
                (rec["found"], rec["precision"], rec["label"]), c["address"]
            n += 1
    assert n == 18


# ── Classement (sur les mêmes réponses) ──────────────────────────────────────

LOST = {"placed": False, "lat": None, "lon": None}


def _cand(address, service):
    return CASES[address]["services"][service]["candidate"]


def test_gain_lost_and_disagreement_on_real_answers():
    ref_bcn = tuple(CASES["Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona"]["ref"])
    # GAIN : perdue par Nominatim, portail 209 à 1,4 km du point.
    assert G.classify(LOST, _cand("Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona",
                                  "cartociudad"), ref_bcn) == "gain"
    # PERDU : CartoCiudad ne rend rien.
    ref_calp = tuple(CASES["Calle Alacant, 03725 Teulada-Moraira"]["ref"])
    assert G.classify(LOST, _cand("Calle Alacant, 03725 Teulada-Moraira", "cartociudad"),
                      ref_calp) == "perdu"
    # PERDU : GeoAdmin flou (autre rue) ne sauve rien.
    sion = CASES["Rue du Bourg 5, 1950 Sion"]
    assert G.classify(LOST, _cand("Rue du Bourg 5, 1950 Sion", "geoadmin"),
                      tuple(sion["ref"])) == "perdu"
    # ACCORD : Nendaz, Nominatim et GeoAdmin à 21 m.
    nendaz = CASES["Route de la Télécabine 12, 1997 Haute-Nendaz"]
    assert G.classify(nendaz["current"], _cand(nendaz["address"], "geoadmin"),
                      tuple(nendaz["ref"])) == "accord"
    # DÉSACCORD : Grayan, l'actuel au centre de la commune, la Géoplateforme sur la route
    # de l'Océan à 762 m — le cas à lire à l'œil.
    gurp = CASES["Le Gurp, route de l'océan, 33590 Grayan-et-l'Hôpital"]
    assert G.classify(gurp["current"], _cand(gurp["address"], "geoplateforme"),
                      tuple(gurp["ref"])) == "desaccord"


def test_gain_requires_precision_and_15_km():
    cand = dict(_cand("Calle Benz 3, 03720 Benissa, Alicante", "cartociudad"))
    near = (cand["lat"] + 0.05, cand["lon"])                # ~5,6 km
    far = (cand["lat"] + 0.2, cand["lon"])                  # ~22 km
    assert G.classify(LOST, cand, near) == "gain"
    assert G.classify(LOST, cand, far) == "perdu"
    assert G.classify(LOST, {**cand, "precision": "localite"}, near) == "perdu"
    assert G.classify(LOST, {**cand, "precision": "approx"}, near) == "perdu"


# ── Passage complet, sans réseau ─────────────────────────────────────────────

def _replay_transport(seen: list):
    """Rejoue les réponses RÉELLES consignées ; Nominatim rend [] (ce qu'il a rendu le 9/12
    pour ces 12 adresses) ; Photon tombe en délai dépassé (son état réel du 9/12)."""
    table = {}
    for c in FIXTURE["cases"]:
        for s in c["services"].values():
            for r in s["raw"]:
                if "body" in r:
                    key = (r["url"], tuple(sorted((k, str(v)) for k, v in r["params"].items())))
                    table[key] = r["body"]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "photon.komoot.io":
            raise httpx.ReadTimeout("délai dépassé", request=request)
        if "nominatim" in request.url.host:
            return httpx.Response(200, json=[])
        base = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        key = (base, tuple(sorted(request.url.params.multi_items())))
        assert key in table, f"requête non relevée : {key}"
        return httpx.Response(200, json=table[key])
    return httpx.MockTransport(handler)


def test_full_run_on_the_12_addresses_without_network(tmp_path, monkeypatch):
    import anthropic
    from enrich import pipeline

    def no_model(*a, **k):
        raise AssertionError("aucun appel au modèle")
    monkeypatch.setattr(anthropic.Anthropic, "__init__", no_model)
    monkeypatch.setattr(pipeline, "_web_call", no_model)
    seen: list = []
    out: list[str] = []
    saved = tmp_path / "raw.json"
    with httpx.Client(transport=_replay_transport(seen)) as client:
        rc = G.main(["--addresses", str(ADDRESSES), "--save", str(saved)],
                    client=client, sleep=lambda s: None, out=out.append)
    assert rc == 0
    assert set(seen) <= {"nominatim.openstreetmap.org", "www.cartociudad.es",
                         "photon.komoot.io"}
    text = "\n".join(out)
    assert "ES · rental_web      · cartociudad   :   8 adr., actuel   0, GAIN   8" in text
    assert "ES · markets         · cartociudad   :   4 adr., actuel   0, GAIN   2" in text
    assert "placées par PERSONNE   2" in text
    # Photon : 3 erreurs, puis hors jeu — le passage continue, rien n'est compté « perdu ».
    assert text.count("photon      : erreur") == 3 and "photon      : hors_jeu" in text
    assert "ES · rental_web      · photon        :   8 adr., actuel   0, GAIN   0, " \
           "DÉSACCORD   0, perdues   0, erreurs   8" in text
    doc = json.loads(saved.read_text(encoding="utf-8"))
    assert len(doc["cases"]) == 12 and doc["_provenance"]["user_agent"] == settings.user_agent


def test_user_agent_is_the_repos(monkeypatch):
    agents = []

    def handler(request):
        agents.append(request.headers["user-agent"])
        return httpx.Response(200, json=[])
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        svc = G.CartoCiudad(client, sleep=lambda s: None)
        G.ask_service(svc, G.parse_address("Calle Benz 3, 03720 Benissa"), (38.7, 0.07))
    assert agents == [settings.user_agent]


def test_throttle_spacing():
    clock = {"t": 0.0}
    slept = []

    def sleep(s):
        slept.append(round(s, 3))
        clock["t"] += s
    th = G.Throttle(3.0, sleep=sleep, now=lambda: clock["t"])
    th.wait(); th.wait()
    clock["t"] += 1.0
    th.wait()
    assert slept == [3.0, 2.0]
    assert G.GeoAdmin.interval_s == 3.0 and G.CartoCiudad.interval_s == 1.0


def test_service_error_does_not_stop_and_benches_after_three():
    def handler(request):
        return httpx.Response(503, text="indisponible")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        svc = G.Geoplateforme(client, sleep=lambda s: None)
        parts = G.parse_address("1 route de Saint-Saturnin, 33340 Bégadan")
        got = [G.ask_service(svc, parts, (45.35, -0.89))[0]["status"] for _ in range(4)]
    assert got == ["erreur", "erreur", "erreur", "hors_jeu"]


def test_current_path_replay_is_the_pipeline_function(monkeypatch):
    """Le chemin actuel est celui du pipeline, appelé tel quel : un estanco passe par
    `_geocode_local_commerce` SANS repli au centre ; un commerce de village AVEC."""
    from enrich import pipeline
    calls = []

    def fake(commerce, prop, centre, client, origin=None, allow_centre_fallback=True,
             max_home_m=None, why=None, fallback_pass=None, fb=None):
        # V2-116 : le rejeu nomme la passe pour le second recours (coupé par défaut).
        assert fallback_pass == pass_ and fb == {}
        calls.append((allow_centre_fallback, max_home_m, commerce["place_address"]))
        why.append("unplaced")
        return None
    monkeypatch.setattr(pipeline, "_geocode_local_commerce", fake)
    monkeypatch.setattr(pipeline, "_commune_center", lambda prop, client: (None, None))
    for pass_ in ("estancos", "local_commerces", "tobacco_shops"):
        case = G.Case("ES", pass_, "Calle Mayor 1, Benissa", "Benissa", (38.7, 0.05))
        r = G.replay_current(case, None, {})
        assert r["placed"] is False and r["motif"] == "aucune position acceptable"
    assert calls == [(False, None, "Calle Mayor 1, Benissa"),
                     (True, None, "Calle Mayor 1, Benissa"),
                     (False, settings.tobacco_shop_radius_m, "Calle Mayor 1, Benissa")]


def test_trace_restores_geocode():
    from enrich import geocode
    real = geocode.geocode
    with G.trace_geocode([]):
        assert geocode.geocode is not real
    assert geocode.geocode is real


# ── Base : transaction en LECTURE SEULE ──────────────────────────────────────

@pytest.fixture
def facts():
    ids = [str(uuid.uuid4()) for _ in range(3)]
    rows = [
        (ids[0], "estancos", {"estancos": [{"name": "Estanco 3",
                                             "place_address": "Calle Benz 3, 03720 Benissa"},
                                            {"name": "Sans adresse"}]}, None),
        (ids[1], "activities", {"activities": [{"place_name": "Playa de la Fossa",
                                                 "place_city": "Calp"}]}, None),
        (ids[2], "markets", {"markets": [{"name": "Ancien", "address": "Calle X, Calp"}]},
         "now()"),
    ]
    with psycopg.connect(settings.db_dsn) as conn:
        for fid, ft, content, sup in rows:
            conn.execute(
                "INSERT INTO area_facts (id, country_code, admin_area, fact_type, content, "
                "geom, superseded_at) VALUES (%s, 'ZZ', 'Benissa', %s, %s, "
                "ST_SetSRID(ST_MakePoint(0.0794, 38.6666), 4326), " + (sup or "NULL") + ")",
                (fid, ft, json.dumps(content)))
        conn.commit()
    yield ids
    with psycopg.connect(settings.db_dsn) as conn:
        conn.execute("DELETE FROM area_facts WHERE id = ANY(%s)", (ids,))
        conn.commit()


def test_load_cases_read_only(facts):
    conn = G.open_readonly(settings.db_dsn)
    try:
        assert conn.read_only is True
        cases = G.load_cases(conn, "ZZ", list(G.PASSES), None)
        got = sorted((c.pass_, c.address) for c in cases)
        # Fait remplacé (`superseded_at`) ignoré ; élément sans adresse ignoré.
        assert got == [("activities", "Playa de la Fossa, Calp"),
                       ("estancos", "Calle Benz 3, 03720 Benissa")]
        assert all(c.ref == pytest.approx((38.6666, 0.0794)) for c in cases)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM area_facts WHERE id = %s", (facts[0],))
    finally:
        conn.rollback()
        conn.close()
    assert len(G.load_cases(G.open_readonly(settings.db_dsn), "ZZ", ["estancos"], 1)) == 1


def test_script_never_imports_a_model_client():
    src = (ROOT / "ops" / "geocode_compare.py").read_text(encoding="utf-8")
    for word in ("anthropic", "claude_enrich", "_web_call", "messages.create"):
        assert word not in src


def test_with_fallback_replays_the_new_path_without_network(monkeypatch):
    """V2-116 — `--with-fallback` rejoue le chemin NOUVEAU (second recours ouvert pour ES,
    quel que soit le réglage) sur les mêmes réponses relevées ; CartoCiudad sort des
    candidats comparés. Sans l'option, le second recours reste coupé dans le rejeu."""
    import anthropic
    from enrich import geocode_fallback, pipeline

    def no_model(*a, **k):
        raise AssertionError("aucun appel au modèle")
    monkeypatch.setattr(anthropic.Anthropic, "__init__", no_model)
    monkeypatch.setattr(pipeline, "_web_call", no_model)
    monkeypatch.setattr(geocode_fallback, "_sleep", lambda s: None)
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset({"ES"}))
    for flag, expect in ((["--with-fallback"], True), ([], False)):
        out: list[str] = []
        with httpx.Client(transport=_replay_transport([])) as client:
            G.main(["--addresses", str(ADDRESSES), "--services", "cartociudad", *flag],
                   client=client, sleep=lambda s: None, out=out.append)
        text = "\n".join(out)
        if expect:
            assert "chemin NOUVEAU (second recours ouvert)" in text
            assert "· cartociudad   :" not in text
            assert ("ES · rental_web      · tous services   :   8 adr., actuel   8, "
                    "placées par PERSONNE   0 (dont 8 par le second recours)") in text
            assert "(dont 2 par le second recours)" in text          # marchés
            assert "commune par code postal" in text                  # « Calpe » → Calp
        else:
            assert "second recours" not in text
            assert "ES · rental_web      · cartociudad   :   8 adr., actuel   0, GAIN   8" \
                in text
