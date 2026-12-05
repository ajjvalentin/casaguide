"""V2-102b — cas de NON-RÉGRESSION du rendu HTML d'un guide (référence figée).

Chaque cas rend une page par `guide_page.render_guide`, sans base ni réseau, à partir de
données fixes. Les sorties de référence (`tests/fixtures/guide_golden/<cas>.html`) ont
été produites avec le code de `7573127` (avant V2-102b) par
`python -m tests.guide_golden_cases --write`. `test_guide_preview_screen.py` exige que le
code courant rende ces mêmes pages À L'OCTET PRÈS : la mission n'ajoute rien à un guide
complet, ni à un guide de logement, de séjour ou de vitrine.

Ne régénérer les références qu'en connaissance de cause (changement VOULU du rendu d'un
guide complet), jamais pour faire passer ce test.
"""
from __future__ import annotations

import datetime as _dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

GOLDEN_DIR = Path(__file__).resolve().parent / "fixtures" / "guide_golden"
ASSET_VERSION = "golden1"   # `versioned()` lit CASAGUIDE_ASSET_VERSION : fixé pour le test


def _prop(**over):
    base = {
        "name": "Guide — València", "address_line1": "Carrer de Colón 1",
        "address_line2": None, "postal_code": "46004", "city": "València",
        "region": "Comunitat Valenciana", "country_code": "ES",
        "lat": 39.4699, "lon": -0.3763, "default_lang": "fr",
        "published_langs": ["en", "es"], "tourism_license": None,
        "anchor_kind": "address", "geocode_accuracy": "rooftop",
        "place_label": "València", "guest_stage": "complete",
        "contact": {"name": None, "phone": None, "whatsapp": None, "email": None,
                    "backup": None},
    }
    base.update(over)
    return base


def _poi(name, cat, ch, walk=5, **over):
    p = {"id": name, "name": name, "category_code": cat, "chapter": ch,
         "category_name": {"fr": cat}, "map_color": "#0E5A73",
         "lat": 39.47, "lon": -0.377, "walk_min": walk, "dist_walk_m": walk * 70,
         "drive_min": None, "owner_comment": None, "description_md": None,
         "opening_hours": None, "phone": None, "website": None, "cuisine": None,
         "subtype": None, "access": None, "weekday": None, "weekday_note": None,
         "locality": None, "name_local": None, "addr_local": None, "name_latin": None}
    p.update(over)
    return p


def _virtual(code, chapter, schema, name):
    return {"code": code, "chapter": chapter, "name_i18n": name, "field_schema": schema,
            "content": None, "body_md": None, "media": [], "virtual": True}


def _section(code, chapter, schema, content=None, body_md=None, name=None):
    return {"code": code, "chapter": chapter, "name_i18n": name or {"fr": code},
            "field_schema": schema, "content": content or {}, "body_md": body_md,
            "media": []}


GUEST_POIS = [
    _poi("Mercadona Colón", "supermarket", "C", 4),
    _poi("Mercado Central", "market", "C", 9, weekday=2),
    _poi("Estanco 12", "tobacco", "C", 3, subtype="estanco"),
    _poi("Lavandería Ruzafa", "laundry", "C", 8),
    _poi("Farmacia Colón", "pharmacy", "D", 2, phone="+34 963 51 23 45"),
    _poi("Hospital Clínico", "hospital", "D", 25, drive_min=9),
    _poi("Radio Taxi València", "taxi", "E", 6, phone="+34 963 70 33 33"),
    _poi("Valencia Bikes", "rental", "E", 7, website="https://valenciabikes.com"),
    _poi("Casa Montaña", "restaurant", "F", 12, cuisine="spanish",
         description_md="Une **taverne** de 1836.", owner_comment="Les anchois.",
         editorial=True),
    _poi("Bar Ricardo", "restaurant", "F", 5, cuisine="tapas"),
    _poi("Café de las Horas", "bar", "F", 6),
    _poi("Ubik Café", "cafe", "F", 11),
    _poi("Playa de la Malvarrosa", "beach", "G", 30, drive_min=14),
    _poi("Ciutat de les Arts", "sight", "G", 22),
    _poi("Estació del Nord", "train_station", "H", 10),
    _poi("Aeropuerto de Valencia", "airport", "H", 60, drive_min=15),
]

GUEST_FACTS = {
    "emergency_numbers": {"items": [{"label": "Urgences (UE)", "number": "112"}]},
    "food_delivery": {"platforms": [{"name": "Glovo", "url": "https://glovoapp.com/es"},
                                    {"name": "Just Eat", "url": "https://just-eat.es"}],
                      "note": "Bonne couverture."},
    "activities": {"activities": [
        {"activity": "Vélo dans le Turia", "where": "Jardin du Turia", "season": "toute l'année",
         "source_url": "https://www.visitvalencia.com/turia", "lat": 39.47, "lon": -0.37},
        {"activity": "Albufera en barque", "where": "El Palmar",
         "source_url": "https://www.visitvalencia.com/albufera"}]},
}

FD_SECTION = _virtual("E_food_delivery", "E", {"fields": [], "area_facts": ["food_delivery"],
                                               "poi_categories": ["food_delivery"]},
                      {"fr": "Livraison de repas", "en": "Food delivery",
                       "es": "Comida a domicilio"})

OWNER_SECTIONS = [
    _section("A_checkin", "A", {"fields": [{"key": "checkin_from", "type": "time",
                                            "label": {"fr": "Arrivée à partir de"}}]},
             content={"checkin_from": "16:00"}),
    _section("B_house_rules", "B", {"fields": [{"key": "smoking", "type": "bool",
                                                "label": {"fr": "Fumeurs"}}]},
             content={"smoking": False}, body_md="Merci de **respecter** le voisinage."),
    _section("E_babysitter", "E", {"fields": [], "poi_categories": ["babysitter"]}),
]


def _render(prop, sections, pois, facts, **kw):
    from api import guide_page
    kw.setdefault("base_url", "https://holaguia.example")
    return guide_page.render_guide(prop, sections, pois, facts, "abc123", **kw)


def cases() -> dict:
    """{nom: callable() → HTML}. Rendus FIXES (aucune horloge, aucun hasard)."""
    guest = dict(guest_guide=True, lang_names={"fr": "Français", "en": "English",
                                                "es": "Español"})
    return {
        "guest_complete_fr": lambda: _render(_prop(), [FD_SECTION], GUEST_POIS, GUEST_FACTS,
                                             **guest),
        "guest_complete_en": lambda: _render(_prop(), [FD_SECTION], GUEST_POIS, GUEST_FACTS,
                                             lang="en", **guest),
        "guest_legacy_no_stage": lambda: _render(_prop(guest_stage=None), [FD_SECTION],
                                                 GUEST_POIS, GUEST_FACTS, **guest),
        "owner_house": lambda: _render(_prop(name="Casa Bonita", guest_stage=None,
                                             anchor_kind=None, place_label=None),
                                       OWNER_SECTIONS, GUEST_POIS, GUEST_FACTS,
                                       watermark=True),
        "owner_stay": lambda: _render(
            _prop(name="Casa Bonita", guest_stage=None, anchor_kind=None, place_label=None),
            OWNER_SECTIONS, GUEST_POIS, GUEST_FACTS, variant="stay",
            stay={"guest_name": "Ana López", "starts_on": _dt.date(2026, 8, 1),
                  "ends_on": _dt.date(2026, 8, 8)},
            api_base="/b/stay123", canonical_path="/b/stay123", manifest=False),
        "showcase": lambda: _render(
            _prop(name="Casa Bonita", guest_stage=None, anchor_kind=None, place_label=None),
            OWNER_SECTIONS, GUEST_POIS, GUEST_FACTS, variant="showcase",
            api_base="/v/show123", canonical_path="/v/show123", manifest=False),
    }


def render_all() -> dict[str, str]:
    os.environ["CASAGUIDE_ASSET_VERSION"] = ASSET_VERSION
    return {name: fn() for name, fn in cases().items()}


if __name__ == "__main__":
    if "--write" not in sys.argv:
        sys.exit("usage : python -m tests.guide_golden_cases --write")
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    for name, html in render_all().items():
        (GOLDEN_DIR / f"{name}.html").write_text(html, encoding="utf-8")
        print(f"{name}: {len(html)} octets")
