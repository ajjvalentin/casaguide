"""V2-116 — second recours de géocodage (CartoCiudad, Espagne) et loueurs gardés.

Réponses RÉELLES (relevées le 9/12 depuis le poste d'André) :
`fixtures/v2115_geocoders_20261209.json` (CartoCiudad sur les 12 adresses perdues) et
`fixtures/v2116_geocoders_20261209.json` (Algemesí, Ibiza, « Calle Alacant, Teulada »,
Nominatim pour les 8 loueurs passés par le découpage, formes des noms de commune).
Équivalence à l'octet, second recours coupé : `fixtures/v2116_equivalence_c47a0b7.json`
(banc `v2116_equivalence_cases.py` exécuté sur c47a0b7)."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from enrich import geocode, geocode_fallback as gf, pipeline
from enrich.settings import settings

FIX = Path(__file__).parent / "fixtures"
V115 = json.loads((FIX / "v2115_geocoders_20261209.json").read_text(encoding="utf-8"))
V116 = json.loads((FIX / "v2116_geocoders_20261209.json").read_text(encoding="utf-8"))
CASES115 = {c["address"]: c for c in V115["cases"]}
CASES116 = {c["address"]: c for c in V116["cartociudad_cases"]}
NOMI = {c["address"]: c for c in V116["nominatim_rentals"]}

RENTERS = [a for a, c in CASES115.items() if c["pass"] == "rental_web"]
CITY_OF = {
    "Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona": "Barcelona",
    "Carrer de Nàpols, 231, local 1, 08013 Barcelona": "Barcelona",
    "Calle Diputació, 316, 08009 Barcelona": "Barcelona",
    "Calle Benz 3, 03720 Benissa, Alicante": "Benissa",
    "Calle la Niña, Edificio Arenal, Local 10, 03710 Calp, Alicante": "Benissa",
    "Calle La Niña, 7, Local 36, 03710 Calpe (Alicante)": "Benissa",
    "Ctra. Nacional N-332, km 169, 03710 Calpe (Alicante)": "Benissa",
    "Carretera A-2233, km 10,3, 11159 Zahora, Barbate (Cádiz)": "Barbate",
}
RENTAL_RADIUS = 25000          # poi_categories.max_radius_m de « rental » (seed, V2-44)


def _prop(city: str, ref) -> dict:
    return {"id": None, "city": city, "official_commune": city, "country_code": "ES",
            "lat": ref[0], "lon": ref[1], "place_label": city}


def _recorded_cartociudad() -> dict:
    """{(chemin, clé): corps} : toutes les réponses CartoCiudad relevées."""
    out = {}
    for c in [*V115["cases"], *V116["cartociudad_cases"]]:
        for r in (c["services"].get("cartociudad") or {}).get("raw", []):
            path = r["url"].rsplit("/", 1)[-1]
            key = r["params"]["q"] if path == "candidates" else r["params"]["id"]
            out[(path, key)] = r["body"]
    return out


CC = _recorded_cartociudad()


class Recorder:
    """Transport simulé : CartoCiudad depuis les réponses RELEVÉES (requête inconnue →
    échec du test), Nominatim depuis les relevés des loueurs (sinon « rien »)."""

    def __init__(self, nominatim=None, cc_error: int | None = None, cc_timeout=False):
        self.calls: list[tuple] = []
        self.nominatim = nominatim or {}
        self.cc_error, self.cc_timeout = cc_error, cc_timeout

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = dict(parse_qsl(request.url.query.decode()))
        host = request.url.host
        if "cartociudad" in host:
            path = request.url.path.rsplit("/", 1)[-1]
            self.calls.append(("cartociudad", path, params.get("q") or params.get("id")))
            if self.cc_timeout:
                raise httpx.ReadTimeout("lent", request=request)
            if self.cc_error:
                return httpx.Response(self.cc_error, json={})
            key = params["q"] if path == "candidates" else params["id"]
            assert (path, key) in CC, f"réponse CartoCiudad non relevée : {path} {key}"
            return httpx.Response(200, json=CC[(path, key)])
        self.calls.append(("nominatim", tuple(sorted(params.items()))))
        for rec in self.nominatim:
            if {k: str(v) for k, v in rec["params"].items()} == params:
                return httpx.Response(200, json=rec["body"])
        return httpx.Response(200, json=[])

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def cc_calls(self) -> list:
        return [c for c in self.calls if c[0] == "cartociudad"]


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(gf, "_sleep", lambda s: None)
    monkeypatch.setattr(settings, "nominatim_min_interval_s", 0)


# ── Partie 0 : règle de commune, sur les réponses réelles ───────────────────

def _first(address: str, cases=CASES115) -> dict:
    raw = cases[address]["services"]["cartociudad"]["raw"]
    return gf.read_candidate(raw[0]["body"], gf.parse_address(address))


@pytest.mark.parametrize("address, guide, rule", [
    # Commune écrite = commune rendue.
    ("Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona", "Barcelona", "nom"),
    ("Calle Benz 3, 03720 Benissa, Alicante", "Benissa", "nom"),
    ("Calle la Niña, Edificio Arenal, Local 10, 03710 Calp, Alicante", "Benissa", "nom"),
    # « Calpe » (castillan) : le service ne connaît que « Calp » → code postal de l'adresse.
    ("Calle La Niña, 7, Local 36, 03710 Calpe (Alicante)", "Benissa", "code postal"),
    ("Ctra. Nacional N-332, km 169, 03710 Calpe (Alicante)", "Benissa", "code postal"),
    # Pedanía écrite (Zahora), municipalité rendue (Barbate) = commune officielle du guide.
    ("Carretera A-2233, km 10,3, 11159 Zahora, Barbate (Cádiz)", "Barbate", "nom"),
])
def test_commune_rule_on_real_answers(address, guide, rule):
    c = _first(address)
    parts = gf.parse_address(address)
    assert gf.commune_match(c, parts["city"], _prop(guide, (0, 0)),
                            parts["postcode"]) == rule


def test_calp_is_the_only_form_cartociudad_knows():
    # Relevé : la recherche « Calpe » rend la municipalité « Calp », jamais « Calpe » —
    # la variante n'est pas un nom du service, d'où la règle du code postal.
    probe = next(p for p in V116["commune_probes"] if p["q"] == "Calpe")
    munis = {it["muni"] for it in probe["body"] if it["type"] == "Municipio"}
    assert munis == {"Calp"}
    c = _first("Calle La Niña, 7, Local 36, 03710 Calpe (Alicante)")
    assert gf.commune_match(c, "Calpe", _prop("Benissa", (0, 0)), None) is None


@pytest.mark.parametrize("query, muni, written", [
    ("Jávea", "Xàbia/Jávea", "Jávea"),
    ("Xàbia", "Xàbia/Jávea", "Xàbia"),
    ("Alicante", "Alacant/Alicante", "Alicante"),
    ("Calle Mayor 5, Alicante", "Alacant/Alicante", "Alacant"),
])
def test_official_bilingual_names_match_either_form(query, muni, written):
    probe = next(p for p in V116["commune_probes"] if p["q"] == query)
    assert muni in {it["muni"] for it in probe["body"]}
    assert gf.commune_match({"muni": muni}, written, _prop("Benissa", (0, 0))) == "nom"
    # La commune officielle du guide, écrite par OSM « Xàbia / Jávea », vaut aussi.
    assert gf.commune_match({"muni": muni}, None,
                            _prop(muni.replace("/", " / "), (0, 0))) == "nom"


def test_teulada_moraira_and_lieux_dits():
    # « Teulada-Moraira » (nom d'usage) ↔ « Teulada » (nom officiel rendu, relevé).
    probe = next(p for p in V116["commune_probes"] if p["q"] == "Teulada-Moraira")
    assert {it["muni"] for it in probe["body"]} == {"Teulada"}
    assert gf.commune_match({"muni": "Teulada"}, "Teulada-Moraira",
                            _prop("Benissa", (0, 0))) == "nom"
    # Lieu-dit : la municipalité rendue est Benissa, le lieu-dit dans `poblacion`.
    probe = next(p for p in V116["commune_probes"] if p["q"] == "Baladrar, Benissa")
    it = next(i for i in probe["body"] if i["address"] == "AVINGUDA BALADRAR (Benissa)")
    assert it["muni"] == "Benissa" and "Baladrar-Punta Estrella" in it["poblacion"]
    cand = {"muni": it["muni"], "poblacion": it["poblacion"]}
    assert gf.commune_match(cand, "Baladrar-Punta Estrella", _prop("Calp", (0, 0))) == "nom"
    assert gf.commune_match(cand, "Baladrar", _prop("Calp", (0, 0))) == "nom"


def test_a_word_of_a_name_is_not_a_commune():
    # « Alacant » ne vaut pas « Sant Joan d'Alacant » (municipalité voisine), ni l'inverse.
    p = _prop("Benissa", (0, 0))
    assert gf.commune_match({"muni": "Sant Joan d'Alacant"}, "Alacant", p) is None
    assert gf.commune_match({"muni": "Alacant/Alicante"}, "Sant Joan d'Alacant", p) is None


def test_calle_alacant_teulada_refused_by_commune():
    # Relevé : « Calle Alacant, Teulada » → « CALLE TEULADA, Alacant/Alicante ».
    a = "Calle Alacant, 03725 Teulada"
    c = _first(a, CASES116)
    assert c["muni"] == "Alacant/Alicante"
    v = gf.judge(c, gf.parse_address(a), _prop("Benissa", (38.6666181, 0.079446)),
                 (38.6666181, 0.079446), 25000)
    assert v["commune"] is None and "commune" in v["refused"] and not v["ok"]


@pytest.mark.parametrize("address, muni, km", [
    ("Avenida País Valencià, 66, 03720 Benissa", "Algemesí", 73),
    ("Carrer Sant Josep, 6, 03720 Benissa", "Sant Josep de sa Talaia", 107),
])
def test_two_production_errors_refused_by_commune_and_distance(address, muni, km):
    c = _first(address, CASES116)
    assert c["muni"] == muni
    ref = tuple(CASES116[address]["ref"])
    for radius in (10000, 25000, 30000):       # tout rayon de passe
        v = gf.judge(c, gf.parse_address(address), _prop("Benissa", ref), ref, radius)
        assert v["commune"] is None and v["distance"] is False
        assert set(v["refused"]) == {"commune", "distance"}
    assert CASES116[address]["services"]["cartociudad"]["candidate"]["dist_ref_m"] // 1000 == km


# ── Partie A : le second recours ────────────────────────────────────────────

def _locate(rec: Recorder, address: str, city: str, ref, radius=25000, **kw):
    with rec.client() as cl:
        return gf.locate(address, pass_name="markets", prop=_prop(city, ref), origin=ref,
                         max_m=radius, client=cl, **kw)


def test_disabled_by_default_no_call(monkeypatch):
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset())
    rec = Recorder()
    a = "Calle El Chorrillo, 11150 Vejer de la Frontera"
    assert _locate(rec, a, "Barbate", tuple(CASES115[a]["ref"])) is None
    assert rec.calls == []


def test_street_is_approximate_number_is_precise_and_origin_kept(monkeypatch):
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset({"ES"}))
    a = "Calle El Chorrillo, 11150 Vejer de la Frontera"
    rec = Recorder()
    with gf.session() as s:
        got = _locate(rec, a, "Barbate", tuple(CASES115[a]["ref"]))
    assert [c[1] for c in rec.cc_calls()] == ["candidates", "find"]     # voie → find
    assert got["approx"] is True and got["accuracy"] == "street"
    o = got["origin"]
    assert o["service"] == "cartociudad" and o["precision"] == "rue" and o["approx"]
    assert o["attribution"] == "CC-BY 4.0 scne.es" and o["on"]
    assert s.stats["markets"].placed == 1 and s.stats["markets"].asked == 1
    b = "Calle Benz 3, 03720 Benissa, Alicante"
    got = _locate(Recorder(), b, "Benissa", tuple(CASES115[b]["ref"]))
    assert got["approx"] is False and got["accuracy"] == "rooftop"
    assert got["origin"]["precision"] == "numero"


def test_refused_by_commune_does_not_pay_find(monkeypatch):
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset({"ES"}))
    a = "Calle Alacant, 03725 Teulada"
    rec = Recorder()
    with gf.session() as s:
        assert _locate(rec, a, "Benissa", tuple(CASES116[a]["ref"])) is None
    assert [c[1] for c in rec.cc_calls()] == ["candidates"]
    assert s.stats["markets"].refused_commune == 1


def test_service_error_or_slow_logged_and_out_after_three(monkeypatch, caplog):
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset({"ES"}))
    a = "Calle Benz 3, 03720 Benissa, Alicante"
    ref = tuple(CASES115[a]["ref"])
    for rec in (Recorder(cc_error=503), Recorder(cc_timeout=True)):
        with gf.session() as s:
            for _ in range(5):
                assert _locate(rec, a, "Benissa", ref) is None
        assert len(rec.cc_calls()) == 3                 # hors jeu après trois
        st = s.stats["markets"]
        assert st.errors == 3 and st.out_of_play == 2 and s.out
    assert "hors jeu pour ce guide" in caplog.text


def test_budget_exhausted_no_request(monkeypatch):
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset({"ES"}))
    a = "Calle Benz 3, 03720 Benissa, Alicante"
    rec, trace = Recorder(), {}
    assert _locate(rec, a, "Benissa", tuple(CASES115[a]["ref"]), allowed=False,
                   trace=trace) is None
    assert rec.calls == [] and not trace


def test_current_path_places_so_cartociudad_not_called(monkeypatch):
    """L'actuel place l'adresse → le second recours n'est jamais interrogé (toutes passes)."""
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset({"ES"}))
    from tests import v2116_equivalence_cases as E
    calls: list = []

    def handler(request):
        calls.append(request.url.host)
        from urllib.parse import parse_qsl as q
        return httpx.Response(200, json=E.nominatim_answer(dict(q(request.url.query.decode()))))
    addr = "Calle Mayor 5, 03720 Benissa"
    with gf.session() as s, httpx.Client(transport=httpx.MockTransport(handler)) as cl:
        prop = dict(E.PROP)
        assert pipeline._resolve_market_position({"address": addr}, prop, cl)[0]
        centre = pipeline._commune_center(prop, cl)
        for kw in ({"allow_centre_fallback": False, "fallback_pass": "estancos"},
                   {"allow_centre_fallback": True, "fallback_pass": "local_commerces"}):
            assert pipeline._geocode_local_commerce({"place_address": addr}, prop, centre,
                                                    cl, E.ORIGIN, **kw)
        assert pipeline._position_activity({"place_name": "Sitio", "place_address": addr},
                                           [], prop, E.ORIGIN, cl)
        geo, why = pipeline._place_rental(addr, prop, E.ORIGIN, RENTAL_RADIUS, cl)
        assert why == "placed" and "origin" not in geo
    assert calls and all("cartociudad" not in h for h in calls)
    assert not s.stats


def test_village_centre_fallback_is_a_position_found(monkeypatch):
    """Le repli au centre d'un village EST une position du chemin actuel : jamais
    remplacée par le second recours."""
    monkeypatch.setattr(settings, "geocode_fallback_countries", frozenset({"ES"}))
    rec = Recorder()
    prop = _prop("Benissa", (38.6666181, 0.079446))
    centre = (38.6700, 0.0800)                          # à moins de 3 km du logement
    with rec.client() as cl:
        got = pipeline._geocode_local_commerce(
            {"place_address": "Calle Benz 3, 03720 Benissa, Alicante"}, prop, centre, cl,
            (prop["lat"], prop["lon"]), fallback_pass="local_commerces")
    assert got == (centre[0], centre[1], "Benissa", True) and rec.cc_calls() == []


# ── Équivalence : réglage vide → résultats de c47a0b7 à l'octet ─────────────

@pytest.mark.parametrize("countries", [frozenset(), frozenset({"ES"})])
def test_equivalence_with_c47a0b7(monkeypatch, countries):
    """Réglage VIDE : positions, motifs et requêtes de chaque cas identiques à c47a0b7.
    Réglage « ES » : identiques AUSSI partout où l'actuel place (le second recours ne
    touche que les échecs) ; un échec ne peut que gagner une position CartoCiudad."""
    from tests import v2116_equivalence_cases as E
    monkeypatch.setattr(settings, "geocode_fallback_countries", countries)
    golden = json.loads((FIX / "v2116_equivalence_c47a0b7.json").read_text())["cases"]
    with gf.session():
        now = json.loads(json.dumps(E.run_cases(), default=str))
    assert len(now) == len(golden) == 55
    for g, n in zip(golden, now):
        placed_before = g["result"] and g["result"][0] is not None
        nominatim = [r for r in n["requests"] if "nominatim" in r["host"]]
        others = [r for r in n["requests"] if "nominatim" not in r["host"]]
        if not countries:
            assert n == g, (g["address"], g["kind"], g["kw"])
        elif placed_before:
            assert n == g and not others, (g["address"], g["kind"], g["kw"])
        else:
            assert nominatim == g["requests"], (g["address"], g["kind"])


# ── Partie B : les loueurs ──────────────────────────────────────────────────

def _rental(address: str, countries=frozenset({"ES"})):
    rec = Recorder(nominatim=NOMI[address]["nominatim"])
    ref = tuple(CASES115[address]["ref"])
    prop = _prop(CITY_OF[address], ref)
    settings.geocode_fallback_countries = countries
    with gf.session() as s, rec.client() as cl:
        geo, why = pipeline._place_rental(address, prop, ref, RENTAL_RADIUS, cl)
    return geo, why, rec, s


@pytest.fixture
def _restore_countries():
    before = settings.geocode_fallback_countries
    yield
    settings.geocode_fallback_countries = before


def test_eight_renters_of_v2115_are_placed(_restore_countries):
    assert len(RENTERS) == 8
    by = {}
    for a in RENTERS:
        geo, why, rec, s = _rental(a)
        assert why == "placed" and geo is not None, a
        by[a] = ("cartociudad" if geo.get("origin") else "nominatim", rec)
    # Relevé : le découpage suffit à Nominatim pour deux loueurs (Nàpols au numéro,
    # Sardenya à la rue) — CartoCiudad n'est alors PAS interrogé ; les six autres viennent
    # du second recours.
    nom = sorted(a for a, (src, _) in by.items() if src == "nominatim")
    assert nom == ["Carrer de Nàpols, 231, local 1, 08013 Barcelona",
                   "Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona"]
    for a in nom:
        assert by[a][1].cc_calls() == []


def test_renters_without_fallback_only_the_split_ones(_restore_countries):
    placed = [a for a in RENTERS if _rental(a, frozenset())[1] == "placed"]
    assert len(placed) == 2


def test_sardenya_split_then_fallback_when_nominatim_finds_nothing(_restore_countries):
    """Adresse brute « …, 209 bis, local 2, 08013 Barcelona » : découpée pour Nominatim
    (« Carrer de Sardenya », 08013, Barcelona) puis, si Nominatim ne rend rien, second
    recours sur « Carrer de Sardenya 209, Barcelona » → portail 209. NB relevé du 9/12 :
    Nominatim place en réalité cette adresse à la rue (test précédent) ; ici on le simule
    muet pour exercer la chaîne entière."""
    a = "Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona"
    settings.geocode_fallback_countries = frozenset({"ES"})
    rec = Recorder()                                   # Nominatim muet
    ref = tuple(CASES115[a]["ref"])
    with gf.session(), rec.client() as cl:
        geo, why = pipeline._place_rental(a, _prop("Barcelona", ref), ref, RENTAL_RADIUS,
                                          cl)
    nomi = [c for c in rec.calls if c[0] == "nominatim"]
    assert ("street", "Carrer de Sardenya") in nomi[0][1]
    assert ("postalcode", "08013") in nomi[0][1]
    assert rec.cc_calls() == [("cartociudad", "candidates",
                               "Carrer de Sardenya 209, Barcelona")]
    assert why == "placed" and geo["origin"]["precision"] == "numero"
    assert abs(geo["lat"] - 41.39933) < 1e-4


def test_rental_guard_precision_and_radius(monkeypatch, _restore_countries):
    """Même garde que les autres passes : une position « city »/« mismatch » ou hors du
    rayon de la rubrique n'est plus posée (avant V2-116 : tout résultat était posé)."""
    settings.geocode_fallback_countries = frozenset()
    from tests import v2116_equivalence_cases as E

    def handler(request):
        return httpx.Response(200, json=E.nominatim_answer(
            dict(parse_qsl(request.url.query.decode()))))
    with httpx.Client(transport=httpx.MockTransport(handler)) as cl:
        prop = dict(E.PROP)
        for addr, why in (("Calle Ciudad 2, 03720 Benissa", "imprecise"),
                          ("Calle Otra 7, 03720 Benissa", "imprecise"),
                          ("Calle Lejos 9, 03720 Benissa", "far"),
                          ("Calle Nada 1, 03720 Benissa", "unplaced")):
            assert pipeline._place_rental(addr, prop, E.ORIGIN, RENTAL_RADIUS, cl) == \
                (None, why), addr
        geo, why = pipeline._place_rental("Calle Medio 4, 03720 Benissa", prop, E.ORIGIN,
                                          RENTAL_RADIUS, cl)
        assert why == "placed"
        assert pipeline._place_rental("Calle Medio 4, 03720 Benissa", prop, E.ORIGIN,
                                      5000, cl) == (None, "far")


# ── Fiche, journal, mention de la source ────────────────────────────────────

def test_rental_step_and_poi_carry_origin(monkeypatch, _restore_countries):
    """Passe des loueurs (`_discover_web_rentals`, mémoire de secteur et journal simulés) :
    la fiche porte `completion_meta._geocode`, l'étape compte les positions du second
    recours et nomme son rayon."""
    from types import SimpleNamespace
    from enrich import db
    a = "Calle Benz 3, 03720 Benissa, Alicante"
    far = "Calle Inexistente 1, 03720 Benissa"
    settings.geocode_fallback_countries = frozenset({"ES"})
    renters = [{"name": "Bicis Benz", "address": a, "source_url": "https://example.org",
                "verified_on": "2026-12-09"},
               {"name": "Nadie", "address": far}]
    mem = SimpleNamespace(
        decide=lambda *x, **k: SimpleNamespace(use=True, content={"renters": renters},
                                               age_days=1,
                                               step_note=lambda spent: {"source": "memory"}),
        note=lambda ft: {})
    monkeypatch.setattr(pipeline, "_mem", lambda *x, **k: mem)
    monkeypatch.setattr(pipeline, "_distances", lambda *x, **k: None)
    steps = {}
    monkeypatch.setattr(db, "job_step", lambda conn, job, name, d: steps.update({name: d}))
    CC[("candidates", "Calle Inexistente 1, Benissa")] = []
    rec = Recorder()
    ref = tuple(CASES115[a]["ref"])
    try:
        with gf.session(), rec.client() as cl:
            kept = pipeline._discover_web_rentals(
                SimpleNamespace(commit=lambda: None), {**_prop("Benissa", ref), "id": "x"},
                ref, object(), "job", cl, {"cost_cts": 0.0}, radius_m=RENTAL_RADIUS)
    finally:
        CC.pop(("candidates", "Calle Inexistente 1, Benissa"))
    assert len(kept) == 1
    meta = kept[0]["completion_meta"]
    assert meta["_web"]["source_url"] == "https://example.org"
    assert meta["_geocode"]["service"] == "cartociudad"
    assert meta["_geocode"]["precision"] == "numero"
    step = steps["rental_web"]
    assert step["radius_m"] == RENTAL_RADIUS and step["skipped_geocode"] == 1
    assert step["skipped_by_reason"] == {"unplaced": 1}
    assert step["geocode_fallback"] == {"asked": 2, "placed": 1, "not_found": 1}


def test_guide_footer_credits_source_only_when_used():
    from api import guide_page
    assert guide_page._geocode_credit([{"name": "x"}], {}) == ""
    pois = [{"geocode_attribution": "CC-BY 4.0 scne.es"}, {"geocode_attribution": None}]
    assert guide_page._geocode_credit(pois, {}) == " · CC-BY 4.0 scne.es"
    acts = {"activities": {"activities": [{"activity": "Kayak", "lat": 1.0, "lon": 2.0,
                                           "geocode": {"attribution": "CC-BY 4.0 scne.es"}}]}}
    assert guide_page._geocode_credit([], acts) == " · CC-BY 4.0 scne.es"
    # Activité dont la position a été retirée (anti-empilement) : plus de mention.
    acts["activities"]["activities"][0]["lat"] = None
    assert guide_page._geocode_credit([], acts) == ""


def test_step_note_empty_when_nothing_asked():
    with gf.session():
        assert gf.step_note("markets") == {}
        assert gf.progress_text("markets") == ""


def test_guide_reads_street_as_approx_and_credit_only_where_used():
    """En base : une fiche placée « rue » par le second recours est lue approximative
    (cercle) et porte la mention ; une fiche ordinaire n'a AUCUNE clé de plus (`/data`
    d'un guide sans telle fiche identique)."""
    import uuid
    import psycopg
    from psycopg.types.json import Jsonb
    from api import repo
    from enrich import db
    pid, oid = str(uuid.uuid4()), str(uuid.uuid4())
    origin = gf.origin_meta({"precision": "rue", "label": "CALLE X"}, "nom", "2026-12-09")
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'R')",
                  (oid, f"{oid}@test.local"))
        c.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                         country_code, status, geom)
                     VALUES (%s, %s, 'B', 'Calle 1', 'Benissa', 'ES', 'published',
                             ST_SetSRID(ST_MakePoint(0.0794, 38.6666), 4326))""",
                  (pid, oid))
        for name, meta in (("Ordinaire", {"_estanco": {"approx": False}}),
                           ("Par CartoCiudad", {"_estanco": {"approx": True},
                                                "_geocode": origin})):
            c.execute("""INSERT INTO pois (property_id, geom, status, source, source_ref,
                             category_code, name, completion_meta)
                         VALUES (%s, ST_SetSRID(ST_MakePoint(0.08, 38.67), 4326),
                                 'approved', 'claude', %s, 'tobacco', %s, %s)""",
                      (pid, f"claude:estancos:{uuid.uuid4().hex[:6]}", name, Jsonb(meta)))
        c.commit()
    try:
        with db.connect() as conn:
            rows = {r["name"]: r for r in repo.guide_pois(conn, pid)}
        assert "geocode_attribution" not in rows["Ordinaire"]
        assert rows["Ordinaire"]["local_approx"] is None
        assert rows["Par CartoCiudad"]["geocode_attribution"] == "CC-BY 4.0 scne.es"
        assert rows["Par CartoCiudad"]["local_approx"] == "true"
    finally:
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("DELETE FROM owners WHERE id = %s", (oid,))
            c.commit()
