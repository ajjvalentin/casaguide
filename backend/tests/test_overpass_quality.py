"""Tests unitaires des garde-fous qualité Overpass (M-01).

Sans base ni réseau réel : les filtres de cohérence sont des fonctions pures,
et le regroupement des requêtes est vérifié via un transport httpx simulé qui
compte les appels.
"""
from __future__ import annotations

import sys
import urllib.parse
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from enrich import overpass  # noqa: E402
from enrich.settings import settings  # noqa: E402

LAT, LON = 37.9280, -0.7482


# ── 1a. Filtre aéroports : publics/IATA seulement ────────────────────────────

def test_airport_keeps_public_excludes_military_and_aeroclub():
    # V2-44 : proxy « civil commercial » = présence d'un code IATA ; toute marque
    # militaire exclut d'emblée. Aéroport avec IATA -> gardé.
    assert overpass.category_matches("airport", {"aeroway": "aerodrome",
                                                 "iata": "ALC", "name": "Alicante"})
    # Aérodrome régional SANS IATA -> exclu (aéroclub, altiport : pas de trafic
    # commercial de vacances).
    assert not overpass.category_matches("airport", {"aeroway": "aerodrome",
                                                     "aerodrome:type": "regional"})
    # Base militaire (San Javier) -> exclue même AVEC un IATA d'usage mixte.
    assert not overpass.category_matches("airport", {"aeroway": "aerodrome",
                                                     "military": "airfield",
                                                     "iata": "XXX",
                                                     "name": "Base Aérea de San Javier"})
    # aerodrome:type=military -> exclu (Woensdrecht, Gilze-Rijen du benchmark)
    assert not overpass.category_matches("airport", {"aeroway": "aerodrome",
                                                     "aerodrome:type": "military",
                                                     "iata": "XXX",
                                                     "name": "Vliegbasis Woensdrecht"})
    # Aéroclub (Mar Menor) -> exclu (pas d'IATA)
    assert not overpass.category_matches("airport", {"aeroway": "aerodrome",
                                                     "aerodrome:type": "airfield",
                                                     "name": "Aeroclub Mar Menor"})


# ── 1b. Cohérence catégorie / tags ───────────────────────────────────────────

def test_supermarket_and_pharmacy_tags_widened_v2_74():
    """V2-74 : l'épicerie de village (shop=convenience/grocery/general/village_shop) est
    moissonnée comme « supermarket », et la pharmacie taguée healthcare=pharmacy comme
    « pharmacy » — OSM ne les tague jamais « supermarket »/« amenity=pharmacy » au village."""
    for v in ("supermarket", "convenience", "grocery", "general", "village_shop"):
        assert overpass.category_matches("supermarket", {"shop": v, "name": "Vival"})
    assert overpass.category_matches("pharmacy", {"healthcare": "pharmacy", "name": "Pharma"})
    assert overpass.category_matches("pharmacy", {"amenity": "pharmacy", "name": "Pharma"})
    # Les sélecteurs de requête en dérivent (source unique) → convenience/healthcare y figurent.
    assert ("shop", "convenience") in overpass.CATEGORY_TAGS["supermarket"]
    assert ("healthcare", "pharmacy") in overpass.CATEGORY_TAGS["pharmacy"]


def test_market_rejects_estate_agent_and_minimarket():
    # Vrai marché hebdomadaire -> gardé
    assert overpass.category_matches("market", {"amenity": "marketplace",
                                                "name": "Mercadillo"})
    # Agence immobilière taggée marketplace -> rejetée
    assert not overpass.category_matches("market", {"amenity": "marketplace",
                                                    "shop": "estate_agent"})
    # Minimarket (shop) taggé marketplace -> rejeté
    assert not overpass.category_matches("market", {"amenity": "marketplace",
                                                    "shop": "convenience"})
    # Bureau taggé marketplace -> rejeté
    assert not overpass.category_matches("market", {"amenity": "marketplace",
                                                    "office": "company"})


def test_veterinary_not_returned_as_doctor():
    # Un vétérinaire ne doit pas passer pour un médecin/dentiste
    assert not overpass.category_matches("doctor", {"amenity": "veterinary",
                                                    "name": "Clínica Veterinaria"})
    # …et reste valide dans sa propre catégorie
    assert overpass.category_matches("veterinary", {"amenity": "veterinary",
                                                    "name": "Clínica Veterinaria"})
    # Un vrai médecin reste accepté
    assert overpass.category_matches("doctor", {"amenity": "doctors",
                                                "name": "Centro de Salud"})


# ── 1c. Dédoublonnage santé doctor / veterinary ──────────────────────────────

def test_dedup_health_removes_shared_establishment():
    results = {
        "doctor": [
            {"source_ref": "node/1", "name": "Clínica Mar", "crow_m": 100},
            {"source_ref": "node/2", "name": "Dr. Pérez", "crow_m": 200},
        ],
        "veterinary": [
            {"source_ref": "node/1", "name": "Clínica Mar", "crow_m": 100},
        ],
    }
    overpass._dedup_health_categories(results)
    doctor_names = {p["name"] for p in results["doctor"]}
    assert doctor_names == {"Dr. Pérez"}          # l'établissement partagé retiré de doctor
    assert len(results["veterinary"]) == 1        # conservé côté vétérinaire


# ── 5. Regroupement des requêtes Overpass par palier de rayon ────────────────

def _grouping_handler(calls: list[str]):
    """Transport simulé : compte les requêtes et renvoie l'union par sélecteur."""
    market = {"type": "node", "id": 1, "lat": 37.9285, "lon": -0.7485,
              "tags": {"name": "Mercadona", "shop": "supermarket"}}
    market_office = {"type": "node", "id": 2, "lat": 37.9286, "lon": -0.7486,
                     "tags": {"name": "Bureau Immo", "shop": "supermarket",
                              "office": "estate_agent"}}  # incohérent -> exclu
    resto = {"type": "node", "id": 3, "lat": 37.9287, "lon": -0.7487,
             "tags": {"name": "La Marejada", "amenity": "restaurant"}}
    bar = {"type": "node", "id": 4, "lat": 37.9288, "lon": -0.7488,
           "tags": {"name": "Bar Central", "amenity": "bar"}}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        body = urllib.parse.unquote_plus(request.read().decode())
        els = []
        if '"shop"="supermarket"' in body:
            els += [market, market_office]
        if '"amenity"="restaurant"' in body:
            els += [resto]
        if '"amenity"="bar"' in body or '"amenity"="pub"' in body:
            els += [bar]
        return httpx.Response(200, json={"elements": els})
    return handler


def test_fetch_grouped_single_request_per_radius_bucket():
    settings.politeness_delay_s = 0
    calls: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(_grouping_handler(calls)))
    # Trois catégories de même palier de rayon (3000 -> palier 5000)
    cats = [{"code": "supermarket", "default_radius_m": 3000},
            {"code": "restaurant", "default_radius_m": 3000},
            {"code": "bar", "default_radius_m": 3000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()

    # Une seule requête Overpass pour les trois catégories : les catégories du test ne
    # fournissent PAS de `max_radius_m` → max = préférence, aucune escalade (V2-44).
    assert len(calls) == 1
    assert failures == {}
    assert stats["generic_dropped"] == 0
    # Re-ventilation correcte par tags, POI incohérent (office) exclu
    assert {p["name"] for p in results["supermarket"]} == {"Mercadona"}
    assert {p["name"] for p in results["restaurant"]} == {"La Marejada"}
    assert {p["name"] for p in results["bar"]} == {"Bar Central"}


def test_fetch_grouped_reduces_request_count_on_full_catalogue():
    """Sur les 26 catégories interrogeables, le regroupement par palier tient
    la promesse « moins de 10 requêtes »."""
    settings.politeness_delay_s = 0
    calls: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(_grouping_handler(calls)))
    cats = [{"code": c, "default_radius_m": r} for c, r in {
        "parking": 1000, "supermarket": 3000, "market": 8000, "bakery": 2000,
        "atm": 2000, "post_office": 5000, "mall": 15000, "laundry": 5000,
        "hospital": 25000, "pharmacy": 3000, "doctor": 5000, "police": 10000,
        "veterinary": 10000, "taxi": 10000, "rental": 10000, "restaurant": 3000,
        "bar": 3000, "cafe": 2000, "beach": 10000, "sight": 20000,
        "family_activity": 15000, "sport": 10000, "bus_stop": 1000,
        "bus_station": 20000, "train_station": 15000, "airport": 100000,
    }.items()]
    overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert len(calls) < 10          # objectif M-01 (constaté : 5 paliers)


# ── M-21 : gare routière (bus_station) ───────────────────────────────────────

def test_bus_station_selector_and_bucket():
    """bus_station est interrogeable (amenity=bus_station) et son rayon 20 km
    tombe dans un palier NORMAL (25 km < 50 km), pas dans le palier lointain
    aéroport → timeout standard, aucune requête Overpass supplémentaire."""
    # Sélecteur OSM dérivé de CATEGORY_TAGS
    assert overpass.CATEGORY_TAGS["bus_station"] == [("amenity", "bus_station")]
    assert overpass.category_matches("bus_station",
                                     {"amenity": "bus_station", "name": "Estación de autobuses"})
    assert not overpass.category_matches("bus_station", {"highway": "bus_stop"})
    # Palier de rayon : 20 km → palier 25 km (< overpass_far_bucket_m = 50 km)
    bucket = overpass._bucket_radius(20000)
    assert bucket == 25000
    assert bucket < settings.overpass_far_bucket_m
    # Donc timeout standard, pas le timeout « far » de l'aéroport
    assert overpass._bucket_timeout(bucket) == settings.overpass_timeout_s


# ── M-16 : récolte et normalisation du tag OSM « cuisine » ───────────────────

def test_norm_cuisine_first_term_lowercased():
    assert overpass._norm_cuisine("italian") == "italian"
    assert overpass._norm_cuisine("Italian") == "italian"
    # Multi-valué -> premier terme seulement
    assert overpass._norm_cuisine("italian;pizza") == "italian"
    assert overpass._norm_cuisine("  Seafood ; Spanish ") == "seafood"
    # Vide / absent -> None
    assert overpass._norm_cuisine(None) is None
    assert overpass._norm_cuisine("") is None
    assert overpass._norm_cuisine("  ;  ") is None


def test_element_to_poi_carries_cuisine():
    el = {"type": "node", "id": 42, "lat": LAT, "lon": LON,
          "tags": {"name": "Trattoria", "amenity": "restaurant",
                   "cuisine": "Italian;pizza"}}
    poi = overpass._element_to_poi(el, LAT, LON)
    assert poi["cuisine"] == "italian"      # normalisé
    # Un POI sans tag cuisine porte cuisine=None (jamais de KeyError)
    el2 = {"type": "node", "id": 43, "lat": LAT, "lon": LON,
           "tags": {"name": "Bar Central", "amenity": "bar"}}
    assert overpass._element_to_poi(el2, LAT, LON)["cuisine"] is None


# ── V2-71 / V2-71b : sous-type sport/loisir + repli factuel ───────────────────

def test_norm_subtype_sport_then_leisure_then_name():
    # discipline OSM `sport` prioritaire
    assert overpass._norm_subtype({"sport": "soccer", "leisure": "pitch"}) == "soccer"
    # sinon type `leisure` connu ; `park` générique ignoré
    assert overpass._norm_subtype({"leisure": "swimming_pool"}) == "swimming_pool"
    assert overpass._norm_subtype({"leisure": "park"}) is None
    # V2-71b : sous-type générique/absent + nom qui nomme le sport → le nom l'emporte
    assert overpass._norm_subtype({"leisure": "pitch", "name": "Skate Parc"}) == "skateboard"
    assert overpass._norm_subtype({"name": "Stade Rigobert Nouguérède"}) == "stadium"
    assert overpass._norm_subtype({"leisure": "sports_centre",
                                   "name": "Piscine Municipale"}) == "swimming_pool"
    # un sport SPÉCIFIQUE n'est jamais écrasé par le nom
    assert overpass._norm_subtype({"sport": "tennis", "name": "Stade des Sports"}) == "tennis"


def test_access_from_public_private():
    assert overpass._access_from({"access": "yes"}) == "public"
    assert overpass._access_from({"access": "permissive"}) == "public"
    assert overpass._access_from({"access": "private"}) == "private"
    assert overpass._access_from({"access": "customers"}) == "private"
    assert overpass._access_from({}) is None


def test_element_to_poi_carries_subtype_and_access():
    el = {"type": "node", "id": 44, "lat": LAT, "lon": LON,
          "tags": {"name": "Skate Parc", "leisure": "pitch", "access": "yes"}}
    poi = overpass._element_to_poi(el, LAT, LON)
    assert poi["subtype"] == "skateboard"                       # nom plus parlant
    assert poi["completion_meta"]["_access"] == "public"        # accès tagué


# ── V2-66 : nom LOCAL (écriture d'origine) pour montrer au chauffeur ──────────

def test_country_language_maps_non_latin_only():
    assert overpass.country_language("JP") == "ja"
    assert overpass.country_language("jp") == "ja"      # casse indifférente
    assert overpass.country_language("RU") == "ru"
    # Pays latin ou inconnu → None (rien ne sera capté, aucune régression).
    assert overpass.country_language("ES") is None
    assert overpass.country_language("FR") is None
    assert overpass.country_language(None) is None


def test_is_non_latin_detects_scripts():
    assert overpass._is_non_latin("浅草寺") is True          # CJK
    assert overpass._is_non_latin("Москва") is True          # cyrillique
    assert overpass._is_non_latin("Sensō-ji") is False       # latin étendu (macron)
    assert overpass._is_non_latin("Mercadona") is False
    assert overpass._is_non_latin("123 - Café") is False     # chiffres/ponctuation


def test_element_to_poi_captures_local_name_when_display_is_latin():
    """Tokyo : `name` latin (Sensō-ji), `name:ja` natif → nom local capté en
    completion_meta, SANS toucher au champ `name`. Adresse locale (`addr:full`) aussi."""
    el = {"type": "node", "id": 1, "lat": LAT, "lon": LON,
          "tags": {"name": "Sensō-ji", "name:ja": "浅草寺",
                   "name:en": "Senso-ji Temple", "tourism": "attraction",
                   "addr:full": "東京都台東区浅草2-3-1"}}
    poi = overpass._element_to_poi(el, LAT, LON, "ja")
    assert poi["name"] == "Sensō-ji"                          # champ name INCHANGÉ
    meta = poi["completion_meta"]
    assert meta["_name_local"] == "浅草寺" and meta["_name_script"] == "cjk"
    assert meta["_addr_local"] == "東京都台東区浅草2-3-1"


def test_element_to_poi_no_local_when_name_already_native():
    """`name` déjà en écriture d'origine (pas de variante latine à contraster) → aucun
    nom local (le nom affiché est déjà montrable au chauffeur)."""
    el = {"type": "node", "id": 2, "lat": LAT, "lon": LON,
          "tags": {"name": "浅草寺", "tourism": "attraction"}}
    assert "completion_meta" not in overpass._element_to_poi(el, LAT, LON, "ja")


def test_element_to_poi_latin_first_when_name_is_non_latin():
    """V2-68 pièce 5 : nom principal NON latin (« みんなのぱんや ») + nom latin dispo
    (`name:en`/`int_name`) → `_name_latin` (mis en tête au rendu) + `_name_local` (original
    en 2e ligne). Sans nom latin, rien (l'original reste seul en tête)."""
    el = {"type": "node", "id": 1, "lat": LAT, "lon": LON,
          "tags": {"name": "みんなのぱんや", "name:en": "Minna no Panya",
                   "shop": "bakery"}}
    meta = overpass._element_to_poi(el, LAT, LON, "ja")["completion_meta"]
    assert meta["_name_latin"] == "Minna no Panya"
    assert meta["_name_local"] == "みんなのぱんや"
    # int_name prioritaire sur name:en.
    el2 = {"type": "node", "id": 2, "lat": LAT, "lon": LON,
           "tags": {"name": "東京タワー", "int_name": "Tokyo Tower",
                    "name:en": "TOKYO TOWER (en)", "tourism": "attraction"}}
    assert overpass._element_to_poi(el2, LAT, LON, "ja")["completion_meta"]["_name_latin"] \
        == "Tokyo Tower"
    # Non latin SANS aucun nom latin → aucun fragment (reste seul en tête).
    el3 = {"type": "node", "id": 3, "lat": LAT, "lon": LON,
           "tags": {"name": "みんなのぱんや", "shop": "bakery"}}
    assert "completion_meta" not in overpass._element_to_poi(el3, LAT, LON, "ja")


def test_element_to_poi_no_local_in_latin_country():
    """Pays latin (country_lang None) : aucune capture, même avec un name:es présent →
    zéro ligne supplémentaire (La Zenia/Ardon inchangés)."""
    el = {"type": "node", "id": 3, "lat": LAT, "lon": LON,
          "tags": {"name": "Mercadona", "name:es": "Mercadona", "shop": "supermarket"}}
    assert "completion_meta" not in overpass._element_to_poi(el, LAT, LON, None)


def test_element_to_poi_prefers_country_language_among_scripts():
    """Plusieurs variantes non latines : la langue DU PAYS gagne (ja pour le Japon,
    jamais ko/zh d'un POI japonais)."""
    el = {"type": "node", "id": 4, "lat": LAT, "lon": LON,
          "tags": {"name": "Tokyo Tower", "name:ja": "東京タワー",
                   "name:ko": "도쿄 타워", "name:zh": "東京鐵塔", "tourism": "attraction"}}
    assert overpass._element_to_poi(el, LAT, LON, "ja")["completion_meta"]["_name_local"] \
        == "東京タワー"


# ── V2-44 : rayons adaptatifs (ruralité) ─────────────────────────────────────

def _sm(name: str, dlat: float) -> dict:
    """Supermarché à `dlat` degrés de latitude au nord du logement (id stable)."""
    return {"type": "node", "id": 900000 + int(dlat * 1e5), "lat": LAT + dlat,
            "lon": LON, "tags": {"name": name, "shop": "supermarket"}}


def _one_selector_handler(elements: list[dict], selector: str, calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        body = urllib.parse.unquote_plus(request.read().decode())
        return httpx.Response(200, json={"elements": elements if selector in body else []})
    return handler


def test_adaptive_radius_fills_min_results_in_rural_zone():
    """Rien dans le rayon de PRÉFÉRENCE (3 km), 5 lieux dans le rayon MAX (25 km) →
    MIN_RESULTS (3) retenus, les plus proches, avec leurs VRAIES distances."""
    settings.politeness_delay_s = 0
    els = [_sm("S8", 0.0719), _sm("S10", 0.0898), _sm("S12", 0.1078),
           _sm("S15", 0.1347), _sm("S20", 0.1797)]     # ~8,10,12,15,20 km (tous > 3 km)
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, '"shop"="supermarket"', calls)))
    cats = [{"code": "supermarket", "default_radius_m": 3000, "max_radius_m": 25000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    got = results["supermarket"]
    assert [p["name"] for p in got] == ["S8", "S10", "S12"]   # les 3 plus proches
    assert all(p["crow_m"] > 3000 for p in got)               # aucun dans la préférence
    assert got[0]["crow_m"] < got[1]["crow_m"] < got[2]["crow_m"]
    assert len(calls) == 2 and failures == {}    # préférence (vide) PUIS escalade


def test_adaptive_radius_byte_identical_in_dense_zone():
    """5 lieux DANS le rayon de préférence : la préférence est pleine → ZÉRO escalade,
    sortie inchangée par rapport à l'historique (une seule requête)."""
    settings.politeness_delay_s = 0
    els = [_sm("D05", 0.0045), _sm("D10", 0.0090), _sm("D15", 0.0135),
           _sm("D20", 0.0180), _sm("D25", 0.0225)]      # ~0,5 à 2,5 km (tous < 3 km)
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, '"shop"="supermarket"', calls)))
    cats = [{"code": "supermarket", "default_radius_m": 3000, "max_radius_m": 25000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert [p["name"] for p in results["supermarket"]] == \
        ["D05", "D10", "D15", "D20", "D25"]
    assert len(calls) == 1                        # préférence pleine → pas de 2e passe


def test_dense_first_flag_and_no_saturating_first_pass():
    """V2-68 pièce 3 : beaucoup de POI au 1er palier (petit rayon) ⇒ `stats['dense']`
    True, et le 1er palier ne part JAMAIS au rayon max du seed (anti-saturation Tokyo).
    La zone dense est remplie sans escalade."""
    settings.politeness_delay_s = 0
    els = [_sm(f"S{i}", 0.002 + 0.0004 * i) for i in range(60)]   # 60 POINTS tous < 5 km
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, '"shop"="supermarket"', calls)))
    # Rayon de préférence RURAL (25 km) : sans dense-first, le 1er palier scannerait 25 km.
    cats = [{"code": "supermarket", "default_radius_m": 25000, "max_radius_m": 25000}]
    _results, _failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert stats["dense"] is True               # densité déduite du 1er palier
    assert len(calls) == 1                       # rempli au 1er palier → aucune escalade


def test_nearby_neighborhoods_named_and_sorted():
    """V2-68 pièce 2 : quartiers nommés autour d'un point, triés par distance, dédupliqués,
    plafonnés. Un nœud sans nom est ignoré."""
    settings.politeness_delay_s = 0
    els = [
        {"type": "node", "id": 1, "lat": LAT + 0.02, "lon": LON,
         "tags": {"place": "suburb", "name": "Shibuya"}},
        {"type": "node", "id": 2, "lat": LAT + 0.005, "lon": LON,
         "tags": {"place": "quarter", "name": "Ginza"}},          # plus proche
        {"type": "node", "id": 3, "lat": LAT + 0.05, "lon": LON,
         "tags": {"place": "neighbourhood"}},                     # sans nom → ignoré
        {"type": "node", "id": 4, "lat": LAT + 0.006, "lon": LON,
         "tags": {"place": "suburb", "name": "Ginza"}},           # doublon de nom
    ]
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, '"place"', calls)))
    hoods = overpass.nearby_neighborhoods(LAT, LON, client=client)
    client.close()
    assert [h["name"] for h in hoods] == ["Ginza", "Shibuya"]     # proche d'abord, dédup
    assert all("crow_m" not in h for h in hoods)                  # sortie propre


def test_fetch_natural_places_named_by_tag():
    """V2-73d : lieux naturels/de plein air NOMMÉS par TAG OSM (natural=beach…), pour le
    repli de placement des activités. Un élément (way avec `center`) et un nœud sont rendus ;
    un élément sans nom est ignoré ; réseau en échec → liste vide (best-effort)."""
    settings.politeness_delay_s = 0
    els = [
        {"type": "way", "id": 1, "center": {"lat": 45.36, "lon": -1.15},
         "tags": {"natural": "beach", "name": "Plage du Gurp"}},
        {"type": "node", "id": 2, "lat": 45.31, "lon": -0.90,
         "tags": {"leisure": "nature_reserve", "name": "Réserve de x"}},
        {"type": "node", "id": 3, "lat": 45.32, "lon": -0.91,
         "tags": {"natural": "peak"}},                            # sans nom → ignoré
    ]
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, "natural", calls)))
    places = overpass.fetch_natural_places(45.30, -0.86, client=client)
    client.close()
    assert {"name": "Plage du Gurp", "lat": 45.36, "lon": -1.15} in places
    assert [p["name"] for p in places] == ["Plage du Gurp", "Réserve de x"]

    # Réseau en échec → liste vide, jamais d'exception (best-effort). Backoff neutralisé.
    orig_bo, orig_at = settings.overpass_backoff_s, settings.overpass_max_attempts
    settings.overpass_backoff_s, settings.overpass_max_attempts = 0, 1
    try:
        def boom(_req):
            raise httpx.ConnectError("réseau coupé")
        c2 = httpx.Client(transport=httpx.MockTransport(boom))
        assert overpass.fetch_natural_places(45.30, -0.86, client=c2) == []
        c2.close()
    finally:
        settings.overpass_backoff_s, settings.overpass_max_attempts = orig_bo, orig_at


def test_no_max_radius_means_no_escalation():
    """`max_radius_m` NULL (= default, ex. parking/aéroport) → jamais de 2e passe même
    sous le minimum."""
    settings.politeness_delay_s = 0
    els = [_sm("Loin", 0.05)]                      # 1 seul lieu, > préférence
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, '"shop"="supermarket"', calls)))
    # max_radius_m absent → pas d'escalade ; le lieu hors préférence n'est pas retenu.
    cats = [{"code": "supermarket", "default_radius_m": 3000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert results["supermarket"] == [] and len(calls) == 1


# ── V2-44 : filtre des noms génériques ───────────────────────────────────────

def test_is_generic_name_multilingual_and_keeps_proper_names():
    for n in ["Speeltuin", "SPEELWEIDE", "Speeltuintje", "Trampoline", "Ballenbad",
              "Aire de jeux", "aire de jeu", "Parque infantil", "Área de juegos",
              "Spielplatz", "Playground", "Parco giochi",
              # laveries génériques (V2-44 volet 2)
              "Wasserette", "Was", "Laundrette", "Laverie", "Lavandería"]:
        assert overpass.is_generic_name(n), n
    # Un nom PROPRE qui contient un mot générique est CONSERVÉ.
    for n in ["Trampoline Park Zeeland", "Speeltuin De Boomhut",
              "Parque Warner Madrid", "Café De Speeltuin"]:
        assert not overpass.is_generic_name(n), n
    assert not overpass.is_generic_name(None)
    assert not overpass.is_generic_name("")


def test_fetch_grouped_drops_generic_named_and_counts():
    settings.politeness_delay_s = 0
    els = [
        {"type": "node", "id": 1, "lat": LAT + 0.001, "lon": LON,
         "tags": {"name": "Speeltuin", "leisure": "playground"}},          # générique
        {"type": "node", "id": 2, "lat": LAT + 0.0011, "lon": LON,
         "tags": {"name": "Trampoline Park Zeeland", "leisure": "playground"}},  # propre
    ]
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, '"leisure"="playground"', calls)))
    cats = [{"code": "family_activity", "default_radius_m": 15000,
             "max_radius_m": 15000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert [p["name"] for p in results["family_activity"]] == ["Trampoline Park Zeeland"]
    assert stats["generic_dropped"] == 1


# ── V2-44 : pertinence gare (tram-musée exclu) ───────────────────────────────

def test_train_station_excludes_heritage_tram_museum():
    # Vraie gare -> gardée
    assert overpass.category_matches("train_station",
                                     {"railway": "station", "name": "Goes"})
    # Tram-musée / ligne préservée -> exclu (cas « Middelplaat Haven (RTM) » du benchmark)
    assert not overpass.category_matches("train_station",
                                         {"railway": "station", "usage": "tourism",
                                          "name": "Middelplaat Haven (RTM)"})
    assert not overpass.category_matches("train_station",
                                         {"railway": "station", "tourism": "attraction",
                                          "name": "Museumtram"})
    assert not overpass.category_matches("train_station",
                                         {"railway": "station",
                                          "railway:preserved": "yes",
                                          "name": "Stoomtrein"})


# ── V2-44 : catégories sans résultat signalées ───────────────────────────────

def test_fetch_grouped_reports_empty_categories():
    settings.politeness_delay_s = 0

    def handler(request: httpx.Request) -> httpx.Response:
        body = urllib.parse.unquote_plus(request.read().decode())
        els = ([{"type": "node", "id": 1, "lat": LAT + 0.001, "lon": LON,
                 "tags": {"name": "Jumbo", "shop": "supermarket"}}]
               if '"shop"="supermarket"' in body else [])
        return httpx.Response(200, json={"elements": els})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cats = [{"code": "supermarket", "default_radius_m": 3000, "max_radius_m": 3000},
            {"code": "laundry", "default_radius_m": 5000, "max_radius_m": 5000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert results["supermarket"] and not results["laundry"]
    assert stats["empty"] == ["laundry"] and failures == {}


# ── V2-44 volet 3 : minimums par catégorie + plafond de pertinence ───────────

def test_target_for_known_values_and_fallback():
    assert overpass.target_for("police") == overpass.CategoryTarget(1, 20)
    assert overpass.target_for("restaurant") == overpass.CategoryTarget(5, 20)
    assert overpass.target_for("hospital") == overpass.CategoryTarget(1, 45)
    assert overpass.target_for("beach").hard_cap_drive_min is None      # G : pas de plafond
    # Catégorie ABSENTE de la table → repli comportement volet 1 (min global, aucun cap).
    fb = overpass.target_for("bus_station")
    assert fb == overpass.CategoryTarget(settings.min_results_per_category, None)
    assert overpass.target_for("categorie_inexistante") == \
        overpass.CategoryTarget(settings.min_results_per_category, None)


def test_apply_drive_cap_drops_far_escalation_keeps_near():
    pref = 10000
    within = {"name": "Proche", "crow_m": 4000, "drive_min": 6}     # dans la préférence
    far_ok = {"name": "Escalade OK", "crow_m": 15000, "drive_min": 18}  # au-delà, sous le cap
    far_no = {"name": "Escalade loin", "crow_m": 22000, "drive_min": 31}  # au-delà, hors cap
    kept, dropped = overpass.apply_drive_cap([within, far_ok, far_no], pref, 20)
    assert [p["name"] for p in kept] == ["Proche", "Escalade OK"]
    assert dropped == 1


def test_apply_drive_cap_keeps_within_preferred_even_if_slow():
    # Un lieu DANS le rayon de préférence est toujours gardé (réellement proche),
    # même si sa route dépasse le plafond — le plafond ne vise QUE l'escalade.
    pref = 10000
    slow_near = {"name": "Proche lent", "crow_m": 8000, "drive_min": 25}
    kept, dropped = overpass.apply_drive_cap([slow_near], pref, 20)
    assert kept == [slow_near] and dropped == 0


def test_apply_drive_cap_no_cap_or_unknown_drive_unchanged():
    pois = [{"name": "X", "crow_m": 30000, "drive_min": 40}]
    assert overpass.apply_drive_cap(pois, 10000, None) == (pois, 0)     # pas de plafond
    nodrive = [{"name": "Y", "crow_m": 30000}]                          # drive inconnu
    assert overpass.apply_drive_cap(nodrive, 10000, 20) == (nodrive, 0)


def test_fetch_grouped_min_one_stops_escalation_when_one_found():
    """police a min_results=1 : un seul résultat DANS la préférence suffit → aucune
    escalade (une seule requête), le quota uniforme (3) ne fabrique plus de lointains."""
    settings.politeness_delay_s = 0
    near = {"type": "node", "id": 1, "lat": LAT + 0.01, "lon": LON,     # ~1,1 km
            "tags": {"name": "Politie Zierikzee", "amenity": "police"}}
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler([near], '"amenity"="police"', calls)))
    cats = [{"code": "police", "default_radius_m": 10000, "max_radius_m": 25000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert [p["name"] for p in results["police"]] == ["Politie Zierikzee"]
    assert len(calls) == 1          # min_results=1 atteint → pas de 2e passe


def test_fetch_grouped_fallback_category_still_escalates_to_three():
    """Une catégorie absente de la table (repli min 3) garde le comportement volet 1 :
    sous 3, elle escalade."""
    settings.politeness_delay_s = 0
    el = {"type": "node", "id": 1, "lat": LAT + 0.20, "lon": LON,       # ~22 km (hors pref)
          "tags": {"name": "Busstation", "amenity": "bus_station"}}
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler([el], '"amenity"="bus_station"', calls)))
    cats = [{"code": "bus_station", "default_radius_m": 20000, "max_radius_m": 40000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert len(calls) == 2          # 1 < 3 (repli) → escalade
    assert overpass.target_for("bus_station").min_results == 3


# ── V2-47 : cantonner OSM (source & granularité) ─────────────────────────────

def _poi(name, lat=LAT, lon=LON, tags=None, **fields):
    """POI interne (avec _tags) pour les tests de réduction."""
    t = {"name": name, **(tags or {})}
    return {"name": name, "lat": lat, "lon": lon, "_tags": t,
            "crow_m": overpass.haversine_m(LAT, LON, lat, lon), **fields}


def test_atm_extended_to_banks_and_crypto_deprioritised():
    # Une agence bancaire est acceptée comme distributeur (V2-47).
    assert overpass.category_matches("atm", {"amenity": "bank", "name": "Banco Santander"})
    assert overpass.category_matches("atm", {"amenity": "atm", "name": "ATM"})
    # ATM crypto détecté (nom ou tag currency:XBT), banque non.
    assert overpass._is_crypto_atm({"name": "Bitcoin ATM - Shitcoins.club"})
    assert overpass._is_crypto_atm({"name": "BitBase"})
    assert overpass._is_crypto_atm({"name": "ATM", "currency:XBT": "yes"})
    assert not overpass._is_crypto_atm({"name": "Banco Santander"})
    # Dépriorisation : la banque plus LOIN passe AVANT le crypto plus proche au tri.
    crypto = _poi("BitBase", lat=LAT + 0.001)            # ~110 m
    bank = _poi("Banco Sabadell", lat=LAT + 0.004,       # ~445 m
                tags={"amenity": "bank"})
    reduced, _ = overpass._reduce_category("atm", [crypto, bank])
    ordered = overpass._finalize(reduced, 8)
    assert [p["name"] for p in ordered] == ["Banco Sabadell", "BitBase"]


def test_operator_dedup_collapses_bike_share_network():
    # 8 stations MUyBICI (même operator) → une seule, la plus proche, renommée.
    stations = [_poi(f"MUyBICI: Estación {i}", lat=LAT + 0.001 * i,
                     tags={"amenity": "bicycle_rental", "operator": "MUyBICI"})
                for i in range(1, 9)]
    reduced, dropped = overpass._reduce_category("rental", stations)
    names = [p["name"] for p in reduced]
    assert dropped == 7 and len(names) == 1
    # V2-51b : nom NU + marqueur (le suffixe est localisé À L'AFFICHAGE, pas figé en base).
    assert names[0] == "MUyBICI"
    assert reduced[0]["completion_meta"]["_nearest_of_network"] is True
    # Sous le seuil (2 stations) → intactes.
    two = stations[:2]
    kept, d2 = overpass._reduce_category("rental", two)
    assert d2 == 0 and len(kept) == 2


def test_operator_dedup_never_collapses_shop_chains():
    # Une CHAÎNE de supermarchés (même operator) reste DISTINCTE (lieux utiles) :
    # la dédup réseau ne s'applique pas aux commerces.
    branches = [_poi(f"Mercadona {i}", lat=LAT + 0.001 * i,
                     tags={"shop": "supermarket", "operator": "Mercadona"})
                for i in range(1, 5)]
    reduced, dropped = overpass._reduce_category("supermarket", branches)
    assert dropped == 0 and len(reduced) == 4


def test_node_way_dedup_keeps_most_complete():
    # « Greco » (node) et « Tintorería Greco » (way) à < 50 m → une fiche, la + complète.
    node = _poi("Greco", lat=LAT)
    way = _poi("Tintorería Greco", lat=LAT + 0.0002,      # ~22 m
               tags={"shop": "dry_cleaning"}, phone="+34 968 000 000")
    reduced, dropped = overpass._reduce_category("laundry", [node, way])
    assert dropped == 1 and len(reduced) == 1
    assert reduced[0]["name"] == "Tintorería Greco"       # la plus complète survit
    # Deux lieux distincts (noms non imbriqués) ne fusionnent pas.
    a = _poi("Lavandería Sol", lat=LAT)
    b = _poi("Lavandería Luna", lat=LAT + 0.0002)
    kept, d = overpass._reduce_category("laundry", [a, b])
    assert d == 0 and len(kept) == 2


def test_spanish_generic_names_filtered_by_language():
    for n in ["Zona Infantil", "Columpios, tobogán", "Columpios", "Parque infantil",
              "Zona de juegos", "Tobogán"]:
        assert overpass.is_generic_name(n), n
    # Structure par langue exposée + nom propre conservé.
    assert "zona infantil" in overpass._GENERIC_NAMES_BY_LANG["es"]
    assert not overpass.is_generic_name("Parque Warner Madrid")
    assert not overpass.is_generic_name("Columpios del Rey")   # nom propre


def test_police_excludes_civil_protection():
    assert overpass.category_matches("police", {"amenity": "police", "name": "Comisaría"})
    # Protección Civil / DIEM / Cruz Roja mal classés police → exclus.
    assert not overpass.category_matches(
        "police", {"amenity": "police", "name": "Protección Civil - Base de la Fica"})
    assert not overpass.category_matches(
        "police", {"amenity": "police", "name": "DIEM I", "emergency": "yes"})
    assert not overpass.category_matches(
        "police", {"amenity": "police", "government": "civil_protection", "name": "PC"})


def test_post_office_excludes_couriers_keeps_relay_points():
    assert overpass.category_matches("post_office",
                                     {"amenity": "post_office", "name": "Correos"})
    # Coursier / messagerie → exclu.
    assert not overpass.category_matches(
        "post_office", {"amenity": "post_office", "name": "Ecomensajeros"})
    # Point relais (post_partner) → GARDÉ même si le nom évoque une enseigne.
    assert overpass.category_matches(
        "post_office", {"amenity": "post_office", "post_office": "post_partner",
                        "name": "Punto GLS"})


def test_fetch_grouped_reports_network_dropped():
    settings.politeness_delay_s = 0
    els = [{"type": "node", "id": i, "lat": LAT + 0.001 * i, "lon": LON,
            "tags": {"name": f"MUyBICI: {i}", "amenity": "bicycle_rental",
                     "operator": "MUyBICI"}} for i in range(1, 5)]
    calls: list = []
    client = httpx.Client(transport=httpx.MockTransport(
        _one_selector_handler(els, '"amenity"="bicycle_rental"', calls)))
    cats = [{"code": "rental", "default_radius_m": 10000, "max_radius_m": 10000}]
    results, failures, stats = overpass.fetch_grouped(cats, LAT, LON, client=client)
    client.close()
    assert stats["network_dropped"] == 3
    assert [p["name"] for p in results["rental"]] == ["MUyBICI"]   # nom nu (V2-51b)


# ── V2-50 : dédup opérateur GÉNÉRALISÉE (tokens de tête + inter-chaînes) ──────

def test_operator_dedup_groups_common_head_token():
    # « BiciCampus * » ×3 sans « : » ni operator → groupés par le token de tête (V2-47
    # les laissait passer). Le plus proche survit.
    stations = [_poi("BiciCampus Reina Sofía", lat=LAT + 0.001,
                     tags={"amenity": "bicycle_rental"}),
                _poi("BiciCampus Facultad", lat=LAT + 0.002,
                     tags={"amenity": "bicycle_rental"}),
                _poi("BiciCampus Aulario", lat=LAT + 0.003,
                     tags={"amenity": "bicycle_rental"})]
    reduced, dropped = overpass._reduce_category("rental", stations)
    assert dropped == 2 and len(reduced) == 1
    assert reduced[0]["name"] == "BiciCampus"   # nom nu + marqueur (V2-51b)
    assert reduced[0]["completion_meta"]["_nearest_of_network"] is True


def test_operator_dedup_reconciles_cross_chain_same_system():
    # « MUyBICI: * » et « UTE MuyBici servicio público… » = le MÊME système écrit
    # différemment → réconciliés par le token distinctif « muybici » (survivaient en
    # double au run V2-47). Le libellé vient du nom le plus court (le plus net).
    mixed = [_poi("MUyBICI: Estación 5", lat=LAT + 0.002,
                  tags={"amenity": "bicycle_rental"}),
             _poi("MUyBICI: Estación 9", lat=LAT + 0.003,
                  tags={"amenity": "bicycle_rental"}),
             _poi("UTE MuyBici servicio público de bicicleta", lat=LAT + 0.001,
                  tags={"amenity": "bicycle_rental"})]
    reduced, dropped = overpass._reduce_category("rental", mixed)
    assert dropped == 2 and len(reduced) == 1
    assert reduced[0]["name"] == "MUyBICI"   # nom nu (V2-51b)


def test_operator_dedup_spares_distinct_agencies_sharing_generic_words():
    # 3 agences DISTINCTES ne partageant que des mots génériques (« alquiler », « coches »)
    # ne sont PAS fusionnées (tokens génériques ignorés).
    ag = [_poi("Alquiler de Coches Sol", lat=LAT + 0.001, tags={"amenity": "car_rental"}),
          _poi("Alquiler de Coches Luna", lat=LAT + 0.002, tags={"amenity": "car_rental"}),
          _poi("Alquiler de Coches Mar", lat=LAT + 0.003, tags={"amenity": "car_rental"})]
    reduced, dropped = overpass._reduce_category("rental", ag)
    assert dropped == 0 and len(reduced) == 3


# ── V2-77 : tabac / estanco et chicha ────────────────────────────────────────

def test_tobacco_tags_simple_and_compound():
    """La catégorie `tobacco` retient l'établissement dédié (`shop=tobacco` — l'estanco
    espagnol, la tabaccheria italienne) ET les formes COMPOSÉES (kiosque/supérette qui
    VEND du tabac). Une paire simple ne peut pas dire une conjonction : c'est le rôle de
    `CATEGORY_TAG_COMBOS`. Un `tobacco=yes` SEUL (station-service) ne suffit JAMAIS."""
    m = overpass.category_matches
    assert m("tobacco", {"shop": "tobacco", "name": "Estanco nº 12"})
    assert m("tobacco", {"shop": "kiosk", "tobacco": "yes", "name": "Kiosco"})
    assert m("tobacco", {"shop": "convenience", "tobacco": "yes", "name": "Vival"})
    assert not m("tobacco", {"shop": "kiosk", "name": "Kiosco"})          # conjonction incomplète
    assert not m("tobacco", {"amenity": "fuel", "tobacco": "yes", "name": "Repsol"})
    assert not m("tobacco", {"shop": "bakery", "name": "Panadería"})


def test_tobacco_compound_selector_is_valid_overpass():
    """Le sélecteur composé doit produire une requête Overpass SYNTAXIQUEMENT juste :
    `nwr["shop"="kiosk"]["tobacco"="yes"](around:…)`. Un guillemet manquant passerait
    les tests unitaires et casserait la moisson réelle."""
    sels = overpass.CATEGORY_SELECTORS["tobacco"]
    assert '"shop"="tobacco"' in sels
    q = overpass._build_query(sels, 28.09, -16.74, 2000)
    assert 'nwr["shop"="kiosk"]["tobacco"="yes"](around:2000,28.09,-16.74);' in q
    assert 'nwr["shop"="convenience"]["tobacco"="yes"](around:2000,28.09,-16.74);' in q
    assert "[out:json]" in q and q.count("(") >= 1


def test_shisha_detected_from_tags_then_name():
    """V2-77 : la chicha se dit de plusieurs façons dans OSM et aucune n'est un sport.
    Elle devient le sous-type canonique `shisha` (puce du guide). Le NOM est le dernier
    recours ; un bar ordinaire ne doit JAMAIS être étiqueté."""
    f = overpass._norm_subtype
    assert f({"amenity": "bar", "cuisine": "shisha"}) == "shisha"
    assert f({"amenity": "bar", "cuisine": "lebanese;shisha"}) == "shisha"
    assert f({"amenity": "bar", "smoking": "shisha"}) == "shisha"
    assert f({"amenity": "hookah_lounge"}) == "shisha"
    assert f({"amenity": "bar", "shisha": "yes"}) == "shisha"
    assert f({"amenity": "bar", "name": "Shisha Lounge Adeje"}) == "shisha"
    assert f({"amenity": "bar", "name": "Chicha Bar"}) == "shisha"
    assert f({"amenity": "bar", "name": "Bar Pepe"}) is None
    assert f({"amenity": "bar", "cuisine": "tapas"}) is None
    # Non-régression V2-71 : un équipement sportif garde sa discipline.
    assert f({"leisure": "pitch", "sport": "padel"}) == "padel"


def test_vape_and_cbd_shops_are_not_tobacconists_but_the_network_prevails():
    """V2-77, constat de recette réelle (Costa Adeje) : OSM porte « Vape shop » en
    `shop=tobacco`. Or ce qu'on promet sous cette rubrique, c'est le réseau LICENCIÉ —
    celui qui vend AUSSI timbres, tickets de transport et recharges. Une boutique de vape
    n'en rend aucun. Filtre ÉTROIT (tag dédié `shop=e-cigarette` ou nom explicite), et le
    nom du réseau PRIME toujours : « Estanco y Vapeo » reste un estanco."""
    m = overpass.category_matches
    assert not m("tobacco", {"shop": "tobacco", "name": "Vape shop"})
    assert not m("tobacco", {"shop": "e-cigarette", "name": "CBD Store"})
    assert not m("tobacco", {"shop": "tobacco", "name": "Shisha Bazaar"})
    # Le réseau licencié, sous tous ses noms, survit — y compris mêlé au vapotage.
    for name in ("Estanco nº 12", "Estanco y Vapeo Pérez", "Tabaccheria Vape Milano",
                 "Expendeduría nº 3", "Tabacos Arturo", "Trafik Wien"):
        assert m("tobacco", {"shop": "tobacco", "name": name}), name
    # Un nom neutre reste retenu (on ne présume pas contre la donnée).
    assert m("tobacco", {"shop": "tobacco", "name": "Radikas"})


def test_pure_shisha_leaves_the_bar_category_mixed_stays_with_its_chip(monkeypatch):
    """V2-77c — trois shisha bars occupaient trois des SIX places de « bar » à Adeje : ni
    le même usage, ni le même public. Un lieu PUREMENT chicha part donc dans sa rubrique ;
    un bar MIXTE (cocktails + chicha) reste un bar, avec sa puce — seul cas où elle sert.
    GARDE-FOU : on ne sort de « bar » QUE ce que la requête `shisha` sait retrouver, sinon
    le lieu serait rejeté d'un côté sans jamais être moissonné de l'autre (il disparaîtrait)."""
    # V2-96 : comportement de la rubrique ACTIVE (réglage à 1).
    monkeypatch.setattr(settings, "shisha_enabled", True)
    m, st = overpass.category_matches, overpass._norm_subtype
    for tags in ({"amenity": "hookah_lounge", "name": "Ayune"},
                 {"amenity": "bar", "cuisine": "shisha", "name": "Hayal"},
                 {"amenity": "bar", "smoking": "shisha", "name": "Kalani"}):
        assert m("shisha", tags) and not m("bar", tags), tags["name"]
    # Mixte : reste un bar, et c'est la puce qui le dit.
    mixte = {"amenity": "bar", "cuisine": "cocktail;shisha", "name": "Mixte"}
    assert m("bar", mixte) and not m("shisha", mixte) and st(mixte) == "shisha"
    # Nom seul : AUCUNE requête ne sait le retrouver → il reste un bar (jamais perdu).
    nomseul = {"amenity": "bar", "name": "Shisha Lounge Adeje"}
    assert m("bar", nomseul) and st(nomseul) == "shisha"
    # Non-régression : un bar ordinaire n'est ni l'un ni l'autre.
    pepe = {"amenity": "bar", "name": "Bar Pepe"}
    assert m("bar", pepe) and not m("shisha", pepe) and st(pepe) is None


def test_shisha_category_query_is_valid_overpass():
    """Les conjonctions de la rubrique chicha doivent produire une requête juste."""
    q = overpass._build_query(overpass.CATEGORY_SELECTORS["shisha"], 28.09, -16.74, 3000)
    assert 'nwr["amenity"="hookah_lounge"](around:3000,28.09,-16.74);' in q
    assert 'nwr["amenity"="bar"]["cuisine"="shisha"](around:3000,28.09,-16.74);' in q
