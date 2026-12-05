"""V2-102b — l'écran de la livraison en deux temps : on sait ce qu'on ouvre.

Numérotation = § 3 du brief :
  1. page du guide à l'étape `preview` : bandeau, rubriques « en préparation » pour
     chaque entrée de `preview.categories` et `preview.facts`, texte construit depuis ces
     listes (liste différente du défaut comprise) ;
  2. guide complet, ancienne fiche sans étape, guide de logement, séjour, vitrine :
     HTML identique à l'octet près à celui de `7573127` (références
     `tests/fixtures/guide_golden/`, cf. `tests/guide_golden_cases.py`) ;
  3. bout en bout (base réelle) : `/g/<jeton>` à l'étape `preview` puis `complete` ;
  4. commande : `preview_auto_open` exposé, 0 par défaut ;
  5. dictionnaires : chaque clé nouvelle dans les 7 langues (page du guide) et dans les
     langues de la page d'attente (fr/en/es — sa couverture actuelle).
Le comportement du navigateur (interrogation, passage au guide complet, aperçu dépublié,
page d'attente) est vérifié par `frontend-tests/guide-preview.test.mjs` et
`frontend-tests/voyageur-merci.test.mjs` ; le service worker par
`frontend-tests/guide-sw-nostore.test.mjs`.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import guide_page, repo  # noqa: E402
from api.config import settings as api_settings  # noqa: E402
from api.main import app  # noqa: E402
from enrich import db as edb  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests import guide_golden_cases as golden  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]

# Le cas réel de l'essai `1bccfa4a` (València, 5/12) : `steps.preview`.
REAL_PENDING = ["babysitter", "bar", "cafe", "laundry", "market", "rental", "restaurant",
                "taxi", "tobacco"]
REAL_FACTS = ["food_delivery", "markets", "activities"]

_CATALOGUE = {
    "babysitter": ("E", {"fr": "Baby-sitting", "en": "Babysitting"}),
    "bar": ("F", {"fr": "Bar", "en": "Bar"}),
    "cafe": ("F", {"fr": "Café", "en": "Café"}),
    "laundry": ("C", {"fr": "Laverie", "en": "Laundry"}),
    "market": ("C", {"fr": "Marché local", "en": "Local market"}),
    "rental": ("E", {"fr": "Location (vélo, voiture…)", "en": "Rentals (bike, car…)"}),
    "restaurant": ("F", {"fr": "Restaurant", "en": "Restaurant"}),
    "taxi": ("E", {"fr": "Taxi / VTC", "en": "Taxi / ride-hailing"}),
    "tobacco": ("C", {"fr": "Tabac", "en": "Tobacconist"}),
    "food_delivery": ("E", {"fr": "Livraison de repas", "en": "Food delivery"}),
    "pharmacy": ("D", {"fr": "Pharmacie", "en": "Pharmacy"}),
    "beach": ("G", {"fr": "Plage", "en": "Beach"}),
    "parking": ("A", {"fr": "Parking", "en": "Parking"}),
    "train_station": ("H", {"fr": "Gare", "en": "Train station"}),
}


def _meta(code, fact=None):
    ch, name = _CATALOGUE[code]
    return {"code": code, "chapter": ch, "name_i18n": name, "map_color": "#123456",
            "icon": None, "fact": fact}


def _ctx(cats, facts):
    """Contexte d'aperçu tel que `routers.guide._preview_context` le construit."""
    pending = {c: _meta(c) for c in cats}
    for f in facts:
        code = guide_page.PREVIEW_FACT_CATEGORY.get(f)
        if code and code not in pending:
            pending[code] = _meta(code, fact=f)
    return {"pending": pending,
            "facts": [f for f in facts if f in guide_page.PREVIEW_FACT_BLOCKS],
            "poll_s": 5, "poll_max_s": 1800}


# Un aperçu de València : les catégories avancées (commerces, santé, plages, trajets).
_PREVIEW_POIS = [p for p in golden.GUEST_POIS if p["category_code"] in
                 ("supermarket", "pharmacy", "hospital", "beach", "sight", "airport",
                  "train_station")]
_PREVIEW_FACTS = {"emergency_numbers": golden.GUEST_FACTS["emergency_numbers"]}


def _render_preview(ctx, lang="fr", pois=None, facts=None):
    return guide_page.render_guide(golden._prop(guest_stage="preview"), [],
                                   _PREVIEW_POIS if pois is None else pois,
                                   _PREVIEW_FACTS if facts is None else facts, "tok",
                                   lang=lang, guest_guide=True, preview=ctx)


def _banner(html):
    m = re.search(r'<span class="pb-text">(.*?)</span>', html)
    return m.group(1) if m else None


def _panel(html, key):
    start = html.index(f'id="tab-{key}"')
    rest = html[start:]
    cuts = [c for c in (rest.find('<section class="tab-panel', 1),
                        rest.find('<script id="guide-data"')) if c != -1]
    return rest[:min(cuts)]


def _pending_slots(html):
    return re.findall(r'class="cat cat-pending" data-cat="(\w+)"', html)


# ── 1. Étape `preview` ───────────────────────────────────────────────────────

def test_real_case_banner_and_slots():
    html = _render_preview(_ctx(REAL_PENDING, REAL_FACTS))
    text = _banner(html)
    assert text == ("Aperçu de votre guide. Encore en préparation : Activités du secteur, "
                    "Marché local, Tabac, Laverie, Taxi / VTC, Baby-sitting, Livraison de "
                    "repas, Location (vélo, voiture…), Restaurant, Bar, Café. Tout arrive "
                    "dans une minute ou deux.")
    # Bandeau HORS des onglets (avant la barre d'onglets) → visible sur chacun.
    assert html.index('id="preview-banner"') < html.index('class="guide-tabs"')
    # Chaque catégorie et chaque fait en attente a son emplacement, dans « Autour ».
    around = _panel(html, "around")
    expected = {"babysitter", "bar", "cafe", "laundry", "market", "rental", "restaurant",
                "taxi", "tobacco", "food_delivery", "activities"}
    assert set(_pending_slots(around)) == expected
    assert len(_pending_slots(html)) == len(expected)          # une seule fois chacun
    for code in expected:
        assert f'id="autour/{code}"' in around, code           # ancre de la rubrique
        assert f'svc-tile svc-pending" href="#autour/{code}"' in around, code
    # Chaque emplacement est dans le chapitre où le guide complet range la catégorie.
    for code, ch in (("restaurant", "F"), ("taxi", "E"), ("market", "C"),
                     ("food_delivery", "E"), ("activities", "ACT")):
        chap = around[around.rindex('<section class="chapter"',
                                    0, around.index(f'data-cat="{code}" data-pending')):]
        assert chap.startswith(f'<section class="chapter" data-chapter="{ch}">'), code
    assert "En préparation — arrive dans une minute ou deux." in around
    # Rien dans les autres onglets (aucune catégorie de santé ou de trajet en attente).
    assert not _pending_slots(_panel(html, "arrive"))
    assert not _pending_slots(_panel(html, "emergency"))


def test_real_case_banner_in_english():
    html = _render_preview(_ctx(REAL_PENDING, REAL_FACTS), lang="en")
    assert _banner(html) == (
        "Preview of your guide. Still being prepared: Activities in the area, Local "
        "market, Tobacconist, Laundry, Taxi / ride-hailing, Babysitting, Food delivery, "
        "Rentals (bike, car…), Restaurant, Bar, Café. Everything arrives in a minute or two.")


def test_text_and_slots_follow_a_different_list():
    """Le texte n'est jamais en dur : une autre liste (réglage changé) → un autre texte,
    d'autres emplacements, dans leurs onglets (santé → Urgences, trajet → Arriver)."""
    pois = [p for p in _PREVIEW_POIS
            if p["category_code"] not in ("pharmacy", "beach", "train_station")]
    html = _render_preview(_ctx(["pharmacy", "beach", "train_station"], []), pois=pois)
    assert _banner(html) == ("Aperçu de votre guide. Encore en préparation : Gare, "
                             "Plage, Pharmacie. Tout arrive dans une minute ou deux.")
    assert _pending_slots(_panel(html, "around")) == ["beach"]
    assert _pending_slots(_panel(html, "emergency")) == ["pharmacy"]
    assert _pending_slots(_panel(html, "arrive")) == ["train_station"]
    assert "restaurant" not in "".join(_pending_slots(html))


def test_pending_category_already_showing_fiches_gets_a_note_not_a_second_block():
    """Une catégorie qu'une étape à venir complète peut déjà montrer des fiches : la
    mention s'ajoute sous son titre, sans second bloc ni seconde ancre."""
    html = _render_preview(_ctx(["market"], []),
                           pois=_PREVIEW_POIS + [golden._poi("Mercado Central", "market",
                                                             "C", 9, weekday=2)])
    around = _panel(html, "around")
    assert around.count('id="autour/market"') == 1
    assert "market" not in _pending_slots(around)
    assert re.search(r'<div class="cat" data-cat="market" id="autour/market">'
                     r'<h4 class="cat-title">[^<]+ · 1</h4><p class="pending-note">', around)


def test_fact_already_present_has_no_placeholder():
    facts = {**_PREVIEW_FACTS, "food_delivery": golden.GUEST_FACTS["food_delivery"]}
    sections = [golden.FD_SECTION]
    html = guide_page.render_guide(golden._prop(guest_stage="preview"), sections,
                                   _PREVIEW_POIS, facts, "tok", guest_guide=True,
                                   preview=_ctx([], ["food_delivery"]))
    assert "food_delivery" not in _pending_slots(html)
    assert _banner(html) == ("Aperçu de votre guide. Le guide complet arrive dans une "
                             "minute ou deux.")


def test_category_without_place_in_a_guest_guide_is_not_announced():
    """Parking (onglet « logement », absent d'un guide voyageur) : le guide complet ne
    le montre pas, l'aperçu ne l'annonce pas — aucune structure inventée."""
    html = _render_preview(_ctx(["parking", "bar"], []))
    assert _pending_slots(html) == ["bar"]
    assert "Parking" not in _banner(html)


def test_banner_carries_states_and_rhythm():
    html = _render_preview(_ctx(REAL_PENDING, REAL_FACTS))
    tag = html[html.index('<div class="preview-banner"'):]
    tag = tag[:tag.index(">")]
    assert 'data-poll-s="5"' in tag and 'data-poll-max-s="1800"' in tag
    assert 'data-done="Votre guide est complet."' in tag
    assert "data-gone=\"Cet aperçu n&#x27;est plus disponible" in tag
    assert 'data-gone-link="Revenir à ma commande"' in tag
    assert 'data-reload="La préparation prend plus de temps' in tag


def test_pending_emergency_numbers_have_their_block():
    html = _render_preview(_ctx([], ["emergency_numbers"]), facts={})
    em = _panel(html, "emergency")
    assert 'class="facts cat-pending"' in em
    label = guide_page._t("fr", "numbers")
    assert f"Encore en préparation : {label}. Tout arrive" in _banner(html)


# ── 2. Non-régression : rien de tout cela hors de l'étape `preview` ──────────

@pytest.mark.parametrize("case", sorted(golden.cases()))
def test_render_identical_to_7573127(case, monkeypatch):
    monkeypatch.setenv("CASAGUIDE_ASSET_VERSION", golden.ASSET_VERSION)
    expected = (golden.GOLDEN_DIR / f"{case}.html").read_text(encoding="utf-8")
    assert golden.cases()[case]() == expected


def test_no_preview_markup_without_preview():
    for name, fn in golden.cases().items():
        html = fn()
        for marker in ("preview-banner", "cat-pending", "pending-note", "svc-pending"):
            assert marker not in html, (name, marker)


# ── 3. Bout en bout (base réelle) ────────────────────────────────────────────

@pytest.fixture()
def guest_prop():
    with edb.connect() as c:
        prop = repo.create_guest_property(c, name="Guide — València", city="València",
                                          country_code="ES", lat=39.4699, lon=-0.3763)
        job = edb.job_start(c, str(prop["id"]), "guest")
        edb.job_step(c, job, "preview", {"applied": True, "categories": ["supermarket"],
                                         "pending": REAL_PENDING,
                                         "pending_facts": REAL_FACTS})
        edb.publish_property(c, str(prop["id"]), "preview")
        c.commit()
    yield prop
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM enrichment_jobs WHERE property_id = %s", (prop["id"],))
        c.execute("DELETE FROM properties WHERE id = %s", (prop["id"],))
        c.commit()


def test_page_at_preview_then_complete(guest_prop, monkeypatch):
    tok, client = guest_prop["guide_token"], TestClient(app)
    r = client.get(f"/g/{tok}")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    text = _banner(r.text)
    for label in ("Restaurant", "Bar", "Café", "Marché local", "Activités du secteur",
                  "Livraison de repas", "Tabac", "Laverie", "Taxi / VTC", "Baby-sitting"):
        assert label in text, label
    assert set(_pending_slots(r.text)) >= {"restaurant", "bar", "cafe", "market",
                                           "activities", "food_delivery"}
    assert 'data-poll-s="5"' in r.text
    # `/data` porte toujours la même liste (contrat inchangé).
    data = client.get(f"/g/{tok}/data").json()
    assert data["preview"] == {"categories": REAL_PENDING, "facts": REAL_FACTS}

    with edb.connect() as c:
        edb.publish_property(c, str(guest_prop["id"]), "complete")
        c.commit()
    seen: list = []
    real = guide_page.render_guide

    def spy(*a, **kw):
        seen.append(kw)
        return real(*a, **kw)
    monkeypatch.setattr(guide_page, "render_guide", spy)
    r = client.get(f"/g/{tok}")
    assert r.status_code == 200 and "no-store" not in r.headers["cache-control"]
    assert "preview" not in seen[-1]            # appel identique à celui d'avant V2-102b
    for marker in ("preview-banner", "cat-pending", "pending-note", "svc-pending"):
        assert marker not in r.text


def test_tobacco_not_announced_where_the_rubric_does_not_exist(guest_prop):
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("UPDATE properties SET country_code = 'CH' WHERE id = %s",
                  (guest_prop["id"],))
        c.commit()
    r = TestClient(app).get(f"/g/{guest_prop['guide_token']}")
    assert "tobacco" not in _pending_slots(r.text) and "Tabac" not in _banner(r.text)


def test_preview_poll_settings_reach_the_page(guest_prop, monkeypatch):
    monkeypatch.setattr(api_settings, "guest_preview_poll_s", 9)
    monkeypatch.setattr(api_settings, "guest_preview_poll_max_s", 120)
    html = TestClient(app).get(f"/g/{guest_prop['guide_token']}").text
    assert 'data-poll-s="9"' in html and 'data-poll-max-s="120"' in html


def test_unpublished_preview_data_is_404(guest_prop):
    """Ce que la page voit quand l'aperçu est dépublié pendant qu'on le regarde."""
    with edb.connect() as c:
        edb.unpublish_guest_preview(c, str(guest_prop["id"]))
        c.commit()
    client = TestClient(app)
    assert client.get(f"/g/{guest_prop['guide_token']}/data").status_code == 404


# ── 4. Commande ──────────────────────────────────────────────────────────────

@pytest.fixture()
def order_token():
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM guest_guide_orders WHERE email LIKE '%@v2102b.test'")
        tok = c.execute(
            "INSERT INTO guest_guide_orders (token, email, lang, city, country_code, lat,"
            " lon, status, paid_at) VALUES (md5(random()::text), 'o@v2102b.test', 'fr',"
            " 'València', 'ES', 39.47, -0.37, 'generating', now()) RETURNING token"
        ).fetchone()[0]
        c.commit()
    yield tok
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM guest_guide_orders WHERE email LIKE '%@v2102b.test'")
        c.commit()


def test_order_exposes_auto_open_setting(order_token, monkeypatch):
    client = TestClient(app)
    assert client.get(f"/api/guest-guides/orders/{order_token}").json()[
        "preview_auto_open"] is False
    monkeypatch.setattr(api_settings, "guest_preview_auto_open", True)
    assert client.get(f"/api/guest-guides/orders/{order_token}").json()[
        "preview_auto_open"] is True


# ── 5. Dictionnaires ─────────────────────────────────────────────────────────

_NEW_UI7 = ("preview_banner", "preview_banner_nolist", "preview_pending", "preview_done",
            "preview_reload", "preview_gone", "preview_gone_link")


def test_new_guide_keys_in_the_7_languages():
    for key in _NEW_UI7:
        assert set(guide_page._UI7[key]) == set(guide_page.GUIDE_LANGS), key
        assert all(v.strip() for v in guide_page._UI7[key].values()), key
    for lang in guide_page.GUIDE_LANGS:
        assert "{list}" in guide_page._UI7["preview_banner"][lang], lang


def test_new_waiting_page_keys_in_its_languages():
    """La page d'attente couvre fr/en/es (sa couverture d'avant V2-102b, signalée au
    rapport) : chaque clé nouvelle existe dans chacune."""
    src = (REPO_ROOT / "frontend/js/views/voyageur.js").read_text(encoding="utf-8")
    blocks = re.split(r"\n  (fr|en|es): \{\n", src.split("let LANG")[0])
    langs = dict(zip(blocks[1::2], blocks[2::2]))
    assert set(langs) == {"fr", "en", "es"}
    for lang, body in langs.items():
        for key in ("merci_preview_ready", "merci_preview_text", "merci_preview_open",
                    "merci_open"):
            assert re.search(rf"\b{key}: \"[^\"]+\"", body), (lang, key)
    # Le message lent n'est pas touché par cette mission.
    assert "La préparation peut prendre 20 à 30 minutes selon la région." in src


def test_no_preview_string_hardcoded_in_guide_app():
    """Les textes de l'aperçu viennent du SSR (data-*) : aucun dans app.js."""
    src = (REPO_ROOT / "frontend/guide/app.js").read_text(encoding="utf-8")
    for lang in ("fr", "en"):
        for key in ("preview_done", "preview_gone", "preview_reload", "preview_gone_link"):
            assert guide_page._UI7[key][lang] not in src, key
