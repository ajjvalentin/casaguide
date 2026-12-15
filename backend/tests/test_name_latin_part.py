"""V2-119 — nom à deux écritures : n'afficher que la partie lisible.

Constat (banc ES, Calp, 15/12) : « Lavanda прачечная самообслуживания », seul orange des
quatorze contrôles. Règle d'AFFICHAGE (`content_rules.latin_part`, appliquée par
`name_order` via `poi_name_order`), interrupteur `CASAGUIDE_NAME_LATIN_PART` (0 par
défaut). Le champ `name` n'est jamais modifié.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

from api import guide_page, qualify_checks as QC
from enrich import content_rules as cr

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))
import mixed_script_names as msn  # noqa: E402

CALP = "Lavanda прачечная самообслуживания"


@pytest.fixture()
def switch_on(monkeypatch):
    monkeypatch.setenv(cr.NAME_LATIN_PART_ENV, "1")


@pytest.fixture()
def switch_off(monkeypatch):
    monkeypatch.delenv(cr.NAME_LATIN_PART_ENV, raising=False)


def _poi(name, cat="laundry", *, human=False, name_latin=None, pid="p1"):
    return {"id": pid, "name": name, "category_code": cat, "source": "osm",
            "category_name": {"fr": "Laveries"}, "name_local": None, "addr_local": None,
            "phone": None, "name_latin": name_latin,
            "human_fields": ["name"] if human else [], "locality": None,
            "source_places": []}


def _head(p, cc):
    return cr.poi_name_order(p, cc)[0]


# ── Table de la mission (section 6) ──────────────────────────────────────────

@pytest.mark.parametrize("name,cc,kw,expected", [
    (CALP, "ES", {}, "Lavanda"),
    ("Музей моря и соли", "ES", {}, "Музей моря и соли"),
    (CALP, "ES", {"human": True}, CALP),
    (CALP, "ES", {"name_latin": "Lavanda Laundry"}, "Lavanda Laundry"),
    ("Lavanda Πλυντήριο", "GR", {}, "Lavanda Πλυντήριο"),
    ("Lavanda - прачечная", "ES", {}, "Lavanda"),
    ("Lavanda (прачечная)", "ES", {}, "Lavanda"),
    ("Кафе Café Niño", "ES", {}, "Café Niño"),
    ("Bar 24 часа", "ES", {}, "Bar 24"),
    ("La кафе", "ES", {}, "La кафе"),
    ("Lavandaпрачечная", "ES", {}, "Lavandaпрачечная"),
    (CALP, None, {}, CALP),
])
def test_rule_table(switch_on, name, cc, kw, expected):
    assert _head(_poi(name, **kw), cc) == expected


def test_removed_part_is_shown_nowhere(switch_on):
    # Sans passe d'affichage (pas de `no_local_row`), la ligne « nom local » du cas (b)
    # V2-66b ne réapparaît pas : rien en second.
    assert cr.poi_name_order(_poi(CALP), "ES") == ("Lavanda", None)


def test_latin_part_pure():
    assert cr.latin_part(CALP) == "Lavanda"
    assert cr.latin_part("Farmacia Central") is None          # une seule écriture
    assert cr.latin_part("Музей моря и соли") is None
    assert cr.latin_part("Café (de кафе)") == "Café de"       # parenthèse orpheline
    assert cr.latin_part("кафе | Lavanda ·") == "Lavanda"
    assert cr.latin_part("[кафе] Lavanda") == "Lavanda"       # crochets vidés
    assert cr.latin_part("Bar  24   часа") == "Bar 24"
    assert cr.NAME_LATIN_PART_MIN_LETTERS == 3


def test_unknown_or_malformed_country_never_applies(switch_on):
    for cc in (None, "", "E", "E1", "ESP"):
        assert _head(_poi(CALP), cc) == CALP


def test_switch_off_changes_nothing(switch_off):
    assert _head(_poi(CALP), "ES") == CALP
    assert _head(_poi("Laundry прачечная"), "ES") == "Laundry прачечная"


def test_switch_only_on_exact_one(monkeypatch):
    for v in ("0", "", "true", "yes", "2"):
        monkeypatch.setenv(cr.NAME_LATIN_PART_ENV, v)
        assert _head(_poi(CALP), "ES") == CALP


# ── Passe d'affichage et banc ────────────────────────────────────────────────

def test_clear_kind_on_new_head(switch_on):
    shown = cr.prepare_guide_pois([_poi("Laundry прачечная")], country_code="ES",
                                  label_for=lambda p: "Laverie", prop={"city": "Calp"})
    p = shown[0]
    assert p["name_pair"] == ("Laundry", None)
    assert p["clear_kind"] == "generic"
    assert p["display_name"] == "Laverie"
    assert p["name"] == "Laundry прачечная"


def _bench_guide(pois, prop):
    """Noms affichés comme les relève `qualify.snapshot` (passe d'affichage du guide,
    puis `_poi_display_name` / tête du bloc de trajet)."""
    lang = prop["default_lang"]
    shown = guide_page.prepare_display_pois(copy.deepcopy(pois), prop, lang)
    return {"pois": [{"name": p["name"],
                      "name_shown": (guide_page._name_pair(p)[0]
                                     if p["category_code"] in guide_page._TRANSPORT_CATEGORIES
                                     else guide_page._poi_display_name(p, lang))}
                     for p in shown]}


_CALP_PROP = {"country_code": "ES", "city": "Calp", "default_lang": "fr",
              "guest_guide": True}


def test_bench_names_green_with_switch_on(switch_on):
    pois = [_poi(CALP), _poi("Farmacia Central", "pharmacy", pid="p2")]
    guide = _bench_guide(pois, _CALP_PROP)
    assert QC.check_names(guide)["status"] == QC.GREEN
    calp = next(p for p in guide["pois"] if p["name"] == CALP)
    assert calp["name_shown"] == "Lavanda"
    assert pois[0]["name"] == CALP                     # la fiche garde son nom


def test_bench_names_orange_with_switch_off(switch_off):
    guide = _bench_guide([_poi(CALP), _poi("Farmacia Central", "pharmacy", pid="p2")],
                         _CALP_PROP)
    res = QC.check_names(guide)
    assert res["status"] != QC.GREEN and res["defects"] == [CALP]


# ── Script de décompte (règles pures) ────────────────────────────────────────

def test_count_script_classify():
    c = msn.classify
    assert c(CALP, "ES", human=False, latin_candidates=()) == (msn.APPLIED, "Lavanda")
    assert c(CALP, "ES", human=True, latin_candidates=()) == (msn.HUMAN, None)
    assert c(CALP, "ES", human=False, latin_candidates=(None, "Lavanda Laundry")) == \
        (msn.LATIN_CANDIDATE, None)
    assert c("La кафе", "ES", human=False, latin_candidates=()) == (msn.TOO_SHORT, None)
    assert c("Lavanda Πλυντήριο", "GR", human=False, latin_candidates=()) == \
        (msn.NOT_LATIN_COUNTRY, None)
    assert c(CALP, None, human=False, latin_candidates=()) == (msn.UNKNOWN_COUNTRY, None)
    assert c("Музей моря и соли", "ES", human=False, latin_candidates=()) == \
        (msn.ENTIRELY_NON_LATIN, None)
    assert c("Музей", "GR", human=False, latin_candidates=()) == (None, None)
    assert c("Farmacia", "ES", human=False, latin_candidates=()) == (None, None)


def test_count_script_independent_of_switch(switch_off):
    assert msn.classify(CALP, "ES", human=False, latin_candidates=()) == \
        (msn.APPLIED, "Lavanda")


def test_count_script_agrees_with_display(switch_on):
    for name in (CALP, "La кафе", "Кафе Café Niño", "Lavandaпрачечная"):
        reason, shown = msn.classify(name, "ES", human=False, latin_candidates=())
        assert _head(_poi(name), "ES") == (shown if reason == msn.APPLIED else name)


def test_count_script_name_tags():
    tags = {"name": "x", "name:ru": "прачечная", "int_name": "Lavanda", "shop": "laundry"}
    assert msn.name_tags(tags) == {"int_name": "Lavanda", "name:ru": "прачечная"}
    assert msn.name_tags(None) == {}


def test_count_script_report():
    rows = [{"kind": "voyageur", "token": "abcd1234", "country": "ES",
             "category": "laundry", "source": "osm", "name": CALP, "shown": "Lavanda",
             "reason": msn.APPLIED, "tags": {}},
            {"kind": "logement", "token": "ffff0000", "country": "ES", "category": "cafe",
             "source": "osm", "name": "La кафе", "shown": None, "reason": msn.TOO_SHORT,
             "tags": {}}]
    out = msn.report({"rows": rows})
    assert "Fiches publiées concernées : 1" in out
    assert f"{CALP} → Lavanda" in out
    assert "[reste trop court]" in out


def test_ordinal_indicators_are_latin(switch_on):
    # Constat base de dév. (15/12) : « nº » comptait comme lettre non latine.
    name = "Aceitunas, salazones y encurtidos Adelaida. puesto nº 12"
    assert cr.latin_part(name) is None
    assert _head(_poi(name, "market"), "ES") == name
    assert cr.latin_part("Bar nº 3 кафе") == "Bar nº 3"
    assert msn.classify(name, "ES", human=False, latin_candidates=()) == (None, None)
