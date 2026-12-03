"""V2-98 — qualité du contenu : nom local, téléphones, marchés, noms peu parlants.

Données de test = étiquettes OSM RÉELLES relevées le 03/12/2026 sur l'instance à clé
(overpass.ch) — jamais de mémoire (leçon V2-79). Le cas d'origine est le guide voyageur
« La Zenia, Orihuela » du 2/12 : toutes les fiches en cause viennent d'OSM.
"""
from __future__ import annotations

import copy

import pytest

from api import guide_page
from api.routers.pois import with_display_names
from enrich import content_rules as cr
from enrich import locks, overpass, refresh

# ── Étiquettes OSM réelles (relevé du 03/12/2026) ────────────────────────────

MUSEO_DEL_MAR = {  # node/4303817890 — Torrevieja
    "name": "Museo del Mar y de la Sal", "name:ca": "Museu del Mar i de la Sal",
    "name:ru": "Музей моря и соли", "opening_hours": "Mo-Su 10:00-22:00",
    "tourism": "museum"}
SUMO_MUSEUM = {  # node/1420790652 — Tokyo
    "contact:phone": "+81 3-3622-0366", "name": "相撲博物館", "name:en": "Sumo Museum",
    "name:es": "Museo del Sumo", "name:fr": "Musée du Sumo", "name:ja": "相撲博物館",
    "name:ja-Latn": "Sumō hakubutsukan", "name:ru": "Сумо музей бесплатно",
    "opening_hours": "Mo-Fr 10:00-16:00", "tourism": "museum"}
BANGKOK_INFO = {  # node/2687337597 — Bangkok
    "name": "จุดบริการข้อมูลการท่องเที่ยวกรุงเทพมหานคร",
    "name:en": "Bangkok Tourism Information",
    "name:th": "จุดบริการข้อมูลการท่องเที่ยวกรุงเทพมหานคร",
    "opening_hours": "Mo-Su 09:00-17:00", "tourism": "information"}
KHAOSAN_HOSTEL = {  # node/3150130029 — Bangkok : `name:th` en LATIN
    "name": "Mind day Hostel Khaosan", "name:th": "Born Free Hostel",
    "phone": "+6621634970", "tourism": "hostel"}
COFFE_DEL_MAR = {  # node/5838430286 — téléphone vu en production le 2/12
    "addr:housenumber": "2-7", "addr:postcode": "03189",
    "addr:street": "Calle de las Orquídeas", "amenity": "cafe",
    "cuisine": "burger;donut;coffee_shop;ice_cream", "name": "Coffe del mar",
    "phone": "+34966123456"}
STALL = {  # relation/9743932 — bâtiment du marché couvert de Torrevieja nommé comme un étal
    "addr:street": "Jose Martinez Ruiz Azorín", "amenity": "marketplace",
    "building": "yes", "name": "Aceitunas, salazones y encurtidos Adelaida. puesto nº 12",
    "nohousenumber": "yes", "type": "multipolygon"}
MINIMARKET = {  # node/10923649779
    "addr:city": "Torrevieja", "addr:housenumber": "32", "addr:postcode": "03181",
    "addr:street": "Calle Pedro Lorca", "amenity": "marketplace",
    "name": "Aguada Minimarket"}
PLASA = {  # node/10848411493 — DANS le bâtiment ci-dessus : le marché lui-même
    "addr:city": "Torrevieja", "addr:postcode": "03181", "addr:street": "Calle Azorín",
    "amenity": "marketplace", "name": "Plasa", "nohousenumber": "yes"}
WEEKLY_MARKET = {"amenity": "marketplace", "name": "Mercadillo de Mil Palmeras"}  # node/13978454348
COVERED_MARKET = {  # way/21410214 — Alicante
    "amenity": "marketplace", "building": "yes", "name": "Mercat Central d'Alacant",
    "name:ca": "Mercat Central d'Alacant", "name:en": "Alicante Central Market",
    "name:es": "Mercado Central de Alicante",
    "opening_hours": "Mo-Fr 07:00-14:30; Sa 07:00-15:00", "phone": "+34 965 14 08 41"}
PHARMACY_PLAYA_FLAMENCA = {"amenity": "pharmacy", "healthcare": "pharmacy",
                           "name": "Playa Flamenca"}           # node/12155610728
PHARMACY_XENIA = {"amenity": "pharmacy", "healthcare": "pharmacy", "name": "Xenia"}  # node/11519060121
PHARMACY_GENERIC = {"amenity": "pharmacy", "name": "Pharmacy"}  # node/3094262237
TOBACCO_CAMPOAMOR = {"name": "Dehesa de Campoamor", "shop": "tobacco"}  # node/12146560697

# Numéros RÉELS relevés dans OSM le 03/12/2026.
REAL_PHONES = [
    ("+34 965 320 584", "ES"),        # Farmacia Campoamor
    ("+34 96 679 83 54", "ES"),       # Nautilus, Orihuela Costa
    ("+34 965328106", "ES"),          # Punta Prima Restaurante
    ("+34 966 70 73 43", "ES"),       # Restaurante Pantasana, Torrevieja
    ("+41 27 322 13 96", "CH"),       # Café des Châteaux, Sion
    ("+41 27 203 10 10", "CH"),       # Coucou Sushi, Sion
    ("+33 1 42 72 03 23", "FR"),      # Pharmacie Lafayette des Halles
    ("+33 1 42784556", "FR"),         # Pharmacie des Archives
    ("+81 3-3622-0366", "JP"),        # Musée du sumo
    ("0332409599", "JP"),             # Curry Shop C&C (format national)
    ("+6621634970", "TH"),            # Hostel Khaosan
    ("022191721;0860689384", "TH"),   # Ruyi Vegetarian (deux numéros)
    ("1642", "TH"),                   # MK Restaurants (numéro court)
]


def _el(tags, ref="node/1", lat=37.9, lon=-0.74):
    typ, _, oid = ref.partition("/")
    return {"type": typ, "id": int(oid), "lat": lat, "lon": lon, "tags": tags}


# ── 1. Nom local ─────────────────────────────────────────────────────────────

def test_spain_never_keeps_a_local_name():
    """Espagne : le `name:ru` du Museo del Mar y de la Sal n'est plus retenu."""
    p = overpass._element_to_poi(_el(MUSEO_DEL_MAR), 37.9, -0.74,
                                 overpass.country_language("ES"), "ES")
    assert "_name_local" not in (p.get("completion_meta") or {})
    assert overpass.local_meta_from("Museo del Mar", "Музей моря и соли", "ES") == {}
    assert not cr.local_name_allowed("Музей моря и соли", "ES")


def test_japan_keeps_japanese_only_never_russian():
    """Japon : le nom local est japonais ; un `name:ru` ne l'est jamais, même seul."""
    p = overpass._element_to_poi(_el(SUMO_MUSEUM), 35.7, 139.8,
                                 overpass.country_language("JP"), "JP")
    meta = p["completion_meta"]
    assert meta["_name_latin"] == "Sumo Museum" and meta["_name_local"] == "相撲博物館"
    latin_only = {"name": "Sumo Museum", "name:ru": "Сумо музей бесплатно",
                  "tourism": "museum"}
    p = overpass._element_to_poi(_el(latin_only), 35.7, 139.8, "ja", "JP")
    assert "_name_local" not in (p.get("completion_meta") or {})
    assert cr.local_name_allowed("相撲博物館", "JP")
    assert cr.local_name_allowed("ジャヌ メルカート", "JP")
    assert not cr.local_name_allowed("Сумо музей", "JP")
    assert overpass.local_meta_from("Sumo Museum", "Сумо музей", "JP") == {}
    assert overpass.local_meta_from("Sumo Museum", "相撲博物館", "JP")["_name_local"] == "相撲博物館"


def test_thailand_keeps_thai_script_only():
    p = overpass._element_to_poi(_el(BANGKOK_INFO), 13.7, 100.5, "th", "TH")
    assert p["completion_meta"]["_name_local"] == BANGKOK_INFO["name"]
    # `name:th` écrit en latin : ce n'est pas un nom en écriture thaïe.
    p = overpass._element_to_poi(_el(KHAOSAN_HOSTEL), 13.7, 100.5, "th", "TH")
    assert "_name_local" not in (p.get("completion_meta") or {})


def _gp(name, cat, *, name_local=None, phone=None, human=(), source="osm",
        locality=None, places=None, category_name=None):
    return {"id": name, "name": name, "category_code": cat, "chapter": "C",
            "category_name": category_name or {"fr": cat}, "map_color": "#0E5A73",
            "lat": 37.9, "lon": -0.74, "walk_min": 5, "dist_walk_m": 350,
            "drive_min": None, "owner_comment": None, "description_md": None,
            "opening_hours": None, "phone": phone, "website": None, "cuisine": None,
            "subtype": None, "access": None, "weekday": None, "weekday_note": None,
            "locality": locality, "name_local": name_local, "addr_local": None,
            "name_latin": None, "source": source, "human_fields": list(human),
            "source_places": list(places or [])}


def _prop(**over):
    base = {"name": "La Zenia", "city": "La Zenia (Orihuela Costa)", "country_code": "ES",
            "lat": 37.92, "lon": -0.72, "default_lang": "fr", "published_langs": [],
            "contact": {}, "address_line1": None, "address_line2": None,
            "postal_code": None, "region": None, "tourism_license": None}
    base.update(over)
    return base


def test_stored_russian_name_in_spain_is_not_displayed():
    """Fiche DÉJÀ en base (et mémoire de secteur) : nom russe en Espagne → plus affiché,
    sans migration ; au Japon, le nom japonais l'est toujours."""
    pois = [_gp("Museo del Mar y de la Sal", "sight", name_local="Музей моря и соли")]
    shown = guide_page.prepare_display_pois(copy.deepcopy(pois), _prop(), "fr")
    html = guide_page.render_guide(_prop(), [], shown, {}, "tok")
    assert "Museo del Mar y de la Sal" in html and "Музей" not in html
    jp = [_gp("Sensō-ji", "sight", name_local="浅草寺")]
    shown = guide_page.prepare_display_pois(jp, _prop(city="Tokyo", country_code="JP"), "fr")
    html = guide_page.render_guide(_prop(city="Tokyo", country_code="JP"), [], shown, {}, "t")
    assert 'data-copy="浅草寺"' in html


# ── 2. Téléphones ────────────────────────────────────────────────────────────

def test_fake_phone_refused():
    assert not cr.plausible_phone("+34966123456", "ES")
    assert not cr.plausible_phone("+34 965 654 321", "ES")      # suite décroissante
    assert not cr.plausible_phone("+34 966 00 00 00", "ES")     # six fois le même chiffre
    assert not cr.plausible_phone("+34 96 612", "ES")           # longueur impossible
    assert not cr.plausible_phone("+41 27 322 13", "CH")
    assert cr.plausible_phone("010", "ES")                      # numéro court : gardé
    assert cr.plausible_phone("", "ES") and cr.plausible_phone(None, "ES")


@pytest.mark.parametrize("number,cc", REAL_PHONES)
def test_real_phones_accepted(number, cc):
    assert cr.plausible_phone(number, cc), number
    assert cr.plausible_phone(number, None), number      # pays inconnu : même verdict


def test_harvest_drops_fake_phone_but_keeps_source_tag():
    p = overpass._element_to_poi(_el(COFFE_DEL_MAR, "node/5838430286"), 37.9, -0.74,
                                 None, "ES")
    assert p["phone"] is None and p["source_values"]["phone"] is None
    assert p["_tags"]["phone"] == "+34966123456"          # la source reste intacte
    assert p["completion_meta"]["_phone_rejected"] == "+34966123456"


def test_human_phone_never_filtered():
    assert cr.shown_phone("+34966123456", ["phone"], "ES") == "+34966123456"
    pois = [_gp("Coffe del mar", "cafe", phone="+34966123456", human=["phone"]),
            _gp("Coffe del mar bis", "cafe", phone="+34966123456")]
    shown = guide_page.prepare_display_pois(pois, _prop(), "fr")
    assert [p["phone"] for p in shown] == ["+34966123456", None]


def test_refresh_never_reintroduces_fake_phone():
    """Revérification : la source qui dit « +34966123456 » est une source MUETTE pour
    le téléphone ; le relevé d'un élément réel ne le propose même pas."""
    poi = {"phone": None, "website": None, "opening_hours": None, "human_fields": []}
    assert locks.plan_refresh(poi, {"phone": "+34966123456"}, "ES") == []
    ok = locks.plan_refresh(poi, {"phone": "+34 965 320 584"}, "ES")
    assert [c.field for c in ok] == ["phone"]
    assert overpass._source_entry(_el(COFFE_DEL_MAR))["phone"] is None


# ── 3. Marchés ───────────────────────────────────────────────────────────────

def test_market_intruders_are_out_of_criteria_with_named_rule():
    assert not overpass.category_matches("market", STALL, "ES")
    assert overpass.category_mismatch("market", STALL, "ES") == "market_name_stall"
    assert not overpass.category_matches("market", MINIMARKET, "ES")
    assert overpass.category_mismatch("market", MINIMARKET, "ES") == "market_name_shop"
    # Requalification : nos règles se durcissent, OSM n'a pas changé → hors critères.
    assert refresh.classify_category("market", STALL, STALL, "ES") == "criteria"
    assert refresh.classify_category("market", None, MINIMARKET, "ES") == "criteria"


@pytest.mark.parametrize("tags", [PLASA, WEEKLY_MARKET, COVERED_MARKET])
def test_real_markets_stay_markets(tags):
    assert overpass.category_matches("market", tags, "ES"), tags["name"]
    assert overpass.category_mismatch("market", tags, "ES") is None


def test_market_name_rule_only_applies_to_marketplace():
    assert cr.market_name_rule({"shop": "supermarket", "name": "Supermercado Dia"}) is None
    assert cr.market_name_rule({"amenity": "marketplace", "name": "Stand up Market"}) is None
    assert cr.market_name_rule({"amenity": "marketplace", "name": "Parada 7"}) \
        == "market_name_stall"


def test_harvest_logs_named_rule(caplog):
    parsed = [overpass._element_to_poi(_el(t, r), 37.9, -0.74, None, "ES")
              for t, r in ((STALL, "relation/9743932"), (MINIMARKET, "node/10923649779"),
                           (PLASA, "node/10848411493"))]
    with caplog.at_level("INFO", logger=overpass.log.name):
        overpass._log_named_rejections("market", parsed, "ES")
    text = caplog.text
    assert "relation/9743932" in text and "market_name_stall" in text
    assert "node/10923649779" in text and "market_name_shop" in text
    assert "Plasa" not in text


def test_guest_guide_hides_market_intruders_owner_guide_keeps_them():
    """Guide VOYAGEUR (pas de propriétaire) : l'intrus n'est plus affiché. Guide de
    logement : il reste, la demande « criteria » passe par le propriétaire."""
    pois = lambda: [_gp(STALL["name"], "market"), _gp("Aguada Minimarket", "market"),  # noqa: E731
                    _gp("Plasa", "market"),
                    _gp("Aguada Minimarket", "market", human=["category_code"])]
    guest = guide_page.prepare_display_pois(pois(), _prop(guest_guide=True), "fr")
    assert [p["name"] for p in guest] == ["Plasa", "Aguada Minimarket"]
    owner = guide_page.prepare_display_pois(pois(), _prop(guest_guide=False), "fr")
    assert len(owner) == 4


# ── 4. Noms peu parlants (affichage seulement) ───────────────────────────────

PHARMA_I18N = {"en": "Pharmacy", "es": "Farmacia", "fr": "Pharmacie"}
TOBACCO_I18N = {"en": "Tobacconist", "es": "Estanco", "fr": "Tabac"}


def _names_guide(lang):
    pois = [
        _gp("Playa Flamenca", "pharmacy", category_name=PHARMA_I18N),
        _gp("Pharmacy", "pharmacy", category_name=PHARMA_I18N),
        _gp("Dehesa de Campoamor", "tobacco", category_name=TOBACCO_I18N),
        _gp("Xenia", "pharmacy", category_name=PHARMA_I18N),
        _gp("Farmacia Campoamor", "pharmacy", category_name=PHARMA_I18N),
        # Une autre fiche du guide déclare ces toponymes (addr:city, cf. laverie Tip Top).
        _gp("Tip Top", "laundry", places=["Dehesa de Campoamor"]),
        _gp("Bar Flamenca", "bar", places=["Playa Flamenca"]),
    ]
    raw = [p["name"] for p in pois]
    shown = guide_page.prepare_display_pois(pois, _prop(), lang)
    assert [p["name"] for p in shown] == raw          # le champ `name` n'est jamais modifié
    return {p["name"]: guide_page._poi_display_name(p, lang) for p in shown}, shown


def test_unclear_names_in_french():
    names, shown = _names_guide("fr")
    assert names["Playa Flamenca"] == "Pharmacie Playa Flamenca"
    assert names["Pharmacy"] == "Pharmacie"
    assert names["Dehesa de Campoamor"] == "Tabac Dehesa de Campoamor"
    assert names["Xenia"] == "Xenia"                       # on ne devine rien
    assert names["Farmacia Campoamor"] == "Farmacia Campoamor"
    by = {p["name"]: p for p in shown}
    assert by["Pharmacy"]["display_name"] == "Pharmacie"   # /data
    html = guide_page.render_guide(_prop(), [], shown, {}, "tok")
    assert "<h4>Pharmacie Playa Flamenca" in html and "<h4>Tabac Dehesa de Campoamor" in html
    data = html.split('<script id="guide-data"', 1)[1]
    assert "Pharmacie Playa Flamenca" in data             # carte (popups)


def test_unclear_names_in_spanish():
    names, _ = _names_guide("es")
    assert names["Playa Flamenca"] == "Farmacia Playa Flamenca"
    assert names["Pharmacy"] == "Farmacia"
    assert names["Dehesa de Campoamor"] == "Estanco Dehesa de Campoamor"
    assert names["Xenia"] == "Xenia"
    assert names["Farmacia Campoamor"] == "Farmacia Campoamor"


def test_unknown_place_is_left_alone():
    """« Playa Flamenca » sans fiche ni logement qui le nomme : tel quel (aucun
    réseau, on ne devine rien — décision du 03/12)."""
    pois = [_gp("Playa Flamenca", "pharmacy", category_name=PHARMA_I18N)]
    shown = guide_page.prepare_display_pois(pois, _prop(), "fr")
    assert guide_page._poi_display_name(shown[0], "fr") == "Playa Flamenca"
    # Le logement lui-même nomme la localité → reconnue.
    shown = guide_page.prepare_display_pois(
        [_gp("Playa Flamenca", "pharmacy", category_name=PHARMA_I18N)],
        _prop(city="Playa Flamenca (Orihuela Costa)"), "fr")
    assert guide_page._poi_display_name(shown[0], "fr") == "Pharmacie Playa Flamenca"


def test_back_office_reads_display_name_and_keeps_name():
    rows = [{"name": "Pharmacy", "category_code": "pharmacy",
             "category_name": PHARMA_I18N, "source_places": []},
            {"name": "Dehesa de Campoamor", "category_code": "tobacco",
             "category_name": TOBACCO_I18N, "source_places": []},
            {"name": "Tip Top", "category_code": "laundry", "category_name": {},
             "source_places": ["Dehesa de Campoamor"]}]
    out = with_display_names(rows, {"city": "La Zenia (Orihuela Costa)"})
    assert [r["display_name"] for r in out] == ["Pharmacie", "Tabac Dehesa de Campoamor",
                                                "Tip Top"]
    assert out[0]["name"] == "Pharmacy" and "source_places" not in out[0]
