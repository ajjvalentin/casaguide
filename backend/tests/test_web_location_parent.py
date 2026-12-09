"""V2-104b — pays refusé par la recherche web : le nommer en toutes lettres, et utiliser
le pays de rattachement d'un territoire.

Ce qui est prouvé ici (aucun appel réel au fournisseur) :
  1. pays ACCEPTÉ (ES, FR, GB) : corps de requête et prompt de CHAQUE collecte web
     identiques, à l'octet, à ceux du `claude_enrich.py` de HEAD (chargé tel quel
     depuis git) ;
  2. pays refusé sans rattachement (IE, GR, HR) : pas de `country`, prompt
     « (Irlande, IE) » pour chaque collecte web, rien d'autre ne change ; appels sans
     recherche (`describe_pois`, `fetch_area_facts`) identiques au HEAD ;
  3. territoire (RE, PR, GG) : `country` = FR, US, GB ; prompt au nom du territoire ;
     refus constaté en direct → pays de rattachement, puis sans pays si lui aussi est
     refusé (une fois) ;
  4. pays de rattachement inconnu ou refusé, réglage à 0 : requête de V2-104 ;
  5. pipeline réel : les fonctions reçoivent le code d'origine (mémoire de secteur sous
     IE / RE, règles par pays inchangées), `location_parent` sur l'étape ;
  6. « dernier job » : un job de traduction postérieur ne masque plus les collectes
     perdues (liste `ops/web_failures.py`) ;
  7. rejeu de Dublin : prompts exacts de `reputed_sorties` et `markets`, avant/après.
"""
from __future__ import annotations

import collections
import importlib.util
import json
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/
sys.path.insert(0, str(ROOT / "ops"))

from enrich import claude_enrich, web_location  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_pipeline import PROP_LAT, PROP_LON, _web_reply  # noqa: E402
from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_web_ahead import CATS, FakeAI, collect_of  # noqa: E402
from tests.test_web_location import Refusing, refusal  # noqa: E402

# Révision de référence : le commit qui précède V2-104b (V2-103, a26dfc2, ou V2-104).
BASE_REV = "a26dfc2"
TODAY = "2026-12-06"
CITY = "Grangegorman, Dublin"


@pytest.fixture(scope="module")
def head_ce():
    """`enrich/claude_enrich.py` tel qu'il était à BASE_REV, chargé comme module du
    paquet `enrich` (mêmes `settings`, `parallel`, `web_location` qu'aujourd'hui)."""
    src = subprocess.run(["git", "-C", str(ROOT), "show",
                          f"{BASE_REV}:backend/enrich/claude_enrich.py"],
                         capture_output=True, text=True, check=True).stdout
    path = Path(__file__).resolve().parents[1] / "enrich" / "_head_claude_enrich.py"
    path.write_text(src, encoding="utf-8")
    try:
        spec = importlib.util.spec_from_file_location("enrich._head_claude_enrich", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        path.unlink()
    # V2-113 — la demande `estancos` a changé VOLONTAIREMENT (les N plus proches, plus « la
    # commune »). Ce que ces tests comparent au HEAD pour elle est donc la CONSTRUCTION de
    # la requête (pays, outil, texte qui situe le lieu), pas le texte de la demande : le
    # `fetch_estancos` de BASE_REV est rejoué tel quel (chaîne formatée avec le code pays,
    # SON `_ask_web_search_json`), sur le gabarit d'aujourd'hui sans commune.
    def head_fetch_estancos(city, country_code, client, today=None):
        today = today or mod._dt.date.today().isoformat()
        data, meta = mod._ask_web_search_json(
            client, claude_enrich._ESTANCO_PROMPT.format(
                city=city, country_code=country_code, today=today, commune_clause="",
                max_items=settings.estanco_max_items),
            city=city, country_code=country_code,
            max_searches=settings.estanco_max_searches,
            max_tokens=settings.estanco_max_tokens)
        clean, raw = mod._clean_web_places(data, "estancos", require_address=True,
                                           today=today)
        return {mod.ESTANCO_FACT_TYPE: {"estancos": clean, "raw": raw}}, meta
    mod.fetch_estancos = head_fetch_estancos

    # V2-114 — même traitement pour `local_commerces` : la demande a changé VOLONTAIREMENT
    # (les N plus proches PAR CATÉGORIE, plus « la commune de »). On compare la
    # construction de la requête de BASE_REV (chaîne formatée avec le code pays, SON
    # `_ask_web_search_json`), sur le gabarit d'aujourd'hui sans commune, au plafond
    # par défaut.
    def head_fetch_local_commerces(city, country_code, client, today=None, lang="fr"):
        today = today or mod._dt.date.today().isoformat()
        cats = "\n".join(f"- `{c}` : {mod._LOCAL_COMMERCE_LABELS[c]}"
                         for c in mod.LOCAL_COMMERCE_CATEGORIES + mod.VITAL_WEB_CATEGORIES)
        data, meta = mod._ask_web_search_json(
            client, claude_enrich._LOCAL_COMMERCE_PROMPT.format(
                city=city, country_code=country_code, today=today, cats=cats,
                commune_clause="", max_per_cat=settings.local_commerce_max_per_cat),
            city=city, country_code=country_code,
            max_searches=settings.local_commerce_max_searches,
            max_tokens=settings.local_commerce_max_tokens)
        return {mod.LOCAL_COMMERCE_FACT_TYPE: {"commerces": []}}, meta
    mod.fetch_local_commerces = head_fetch_local_commerces
    yield mod
    sys.modules.pop("enrich._head_claude_enrich", None)


# Réponse valide (listes vides) pour toutes les collectes.
EMPTY = json.dumps({k: [] for k in ("markets", "platforms", "services", "rentals",
                                    "places", "activities", "commerces", "estancos",
                                    "bars", "shops")})


class Rec:
    """Faux client : enregistre chaque corps (JSON) ; refuse les pays de `refuse`."""

    def __init__(self, refuse=(), reply=None):
        self.refuse = {c.upper() for c in refuse}
        self.sent: list[dict] = []
        self.messages = self
        self.reply = reply

    def create(self, **kw):
        self.sent.append(json.loads(json.dumps(kw)))
        tools = kw.get("tools")
        cc = ((tools or [{}])[0].get("user_location") or {}).get("country")
        if tools and cc and cc.upper() in self.refuse:
            raise refusal(cc.upper())
        return self.reply or _web_reply(EMPTY, searches=1)


POIS = [{"id": "p1", "name": "Café Bar", "address": "1 Main St", "missing": ["phone"]}]

# Les douze collectes AVEC recherche web, appelées comme le pipeline les appelle.
WEB_CALLS = {
    "food_delivery": lambda ce, cc, c: ce.fetch_food_delivery(CITY, cc, c, today=TODAY),
    "service_complete": lambda ce, cc, c: ce.complete_service_pois(
        "taxi", "Taxi", POIS, CITY, cc, c, today=TODAY),
    "babysitter": lambda ce, cc, c: ce.fetch_babysitters(CITY, cc, c, today=TODAY),
    "service_rules": lambda ce, cc, c: ce.qualify_services(
        "rental", "Location", [{"name": "Dublin Bikes"}], CITY, cc, c, today=TODAY),
    "rental_web": lambda ce, cc, c: ce.fetch_rentals(CITY, cc, c, today=TODAY),
    "reputed_sorties": lambda ce, cc, c: ce.fetch_reputed_places(
        CITY, cc, c, today=TODAY, lang="fr", target=12),
    "estancos": lambda ce, cc, c: ce.fetch_estancos(CITY, cc, c, today=TODAY),
    "shisha_bars": lambda ce, cc, c: ce.fetch_shisha_bars(CITY, cc, c, today=TODAY),
    "tobacco_shops": lambda ce, cc, c: ce.fetch_tobacco_shops(CITY, cc, c, today=TODAY),
    "markets": lambda ce, cc, c: ce.fetch_markets(CITY, cc, c, today=TODAY),
    "activities": lambda ce, cc, c: ce.fetch_activities(CITY, cc, c, today=TODAY,
                                                         lang="fr"),
    "local_commerces": lambda ce, cc, c: ce.fetch_local_commerces(CITY, cc, c,
                                                                   today=TODAY, lang="fr"),
}
# Appels SANS recherche web : jamais touchés.
PLAIN_CALLS = {
    "area_facts": lambda ce, cc, c: ce.fetch_area_facts(CITY, cc, c),
    "describe_pois": lambda ce, cc, c: ce.describe_pois(
        [{"source_ref": "osm:1", "name": "Café Bar", "category": "cafe"}], CITY, cc, c),
}


def _sent(ce, call, cc, refuse=()):
    c = Rec(refuse)
    try:
        call(ce, cc, c)
    except Exception:   # noqa: BLE001 — réponse « {} » invalide pour certaines : seul
        pass            # le corps envoyé nous intéresse
    return c.sent


def _prompt(body):
    return body["messages"][0]["content"]


def _country(body):
    return ((body.get("tools") or [{}])[0].get("user_location") or {}).get("country")


def _mark(cc, status):
    web_location.remember(cc, status, source="probe")


# ── 1. Pays accepté : à l'octet près ─────────────────────────────────────────

@pytest.mark.parametrize("cc", ["ES", "FR", "GB"])
@pytest.mark.parametrize("name", sorted(WEB_CALLS) + sorted(PLAIN_CALLS))
def test_accepted_country_body_and_prompt_identical_to_head(head_ce, cc, name):
    _mark(cc, "accepted")
    call = {**WEB_CALLS, **PLAIN_CALLS}[name]
    old, new = _sent(head_ce, call, cc), _sent(claude_enrich, call, cc)
    assert old and json.dumps(new) == json.dumps(old)
    if name in WEB_CALLS:
        assert _country(new[0]) == cc


# ── 2. Pays refusé sans rattachement : le nom en toutes lettres ──────────────

@pytest.mark.parametrize("cc,fr_name", [("IE", "Irlande"), ("GR", "Grèce"),
                                        ("HR", "Croatie")])
@pytest.mark.parametrize("name", sorted(WEB_CALLS))
def test_refused_country_is_named_and_dropped(head_ce, cc, fr_name, name):
    _mark(cc, "refused")
    old = _sent(head_ce, WEB_CALLS[name], cc)
    new = _sent(claude_enrich, WEB_CALLS[name], cc)
    assert len(old) == len(new) == 1
    assert _country(new[0]) is None
    assert new[0]["tools"] == old[0]["tools"]                   # requête de V2-104
    assert f"({fr_name}, {cc})" in _prompt(new[0])
    assert f"({cc})" not in _prompt(new[0])
    # seul le texte qui situe le pays change
    assert _prompt(new[0]) == _prompt(old[0]).replace(f"({cc})", f"({fr_name}, {cc})")
    assert {k: v for k, v in new[0].items() if k != "messages"} == \
        {k: v for k, v in old[0].items() if k != "messages"}


@pytest.mark.parametrize("name", sorted(PLAIN_CALLS))
def test_calls_without_web_search_are_unchanged_for_a_refused_country(head_ce, name):
    _mark("IE", "refused")
    old = _sent(head_ce, PLAIN_CALLS[name], "IE")
    new = _sent(claude_enrich, PLAIN_CALLS[name], "IE")
    assert json.dumps(new) == json.dumps(old) and "Irlande" not in _prompt(new[0])


def test_live_refusal_retry_carries_the_named_prompt():
    c = Rec(refuse=["IE"])
    claude_enrich.fetch_markets(CITY, "IE", c, today=TODAY)
    assert [_country(b) for b in c.sent] == ["IE", None]
    assert "Grangegorman, Dublin (IE)" in _prompt(c.sent[0])         # 1er : d'avant
    assert "Grangegorman, Dublin (Irlande, IE)" in _prompt(c.sent[1])


def test_unknown_country_name_keeps_the_old_prompt(monkeypatch, caplog):
    monkeypatch.setitem(web_location._FR_TERRITORIES, "IE", "")   # nom inconnu
    _mark("IE", "refused")
    c = Rec()
    with caplog.at_level("WARNING", logger="casaguide.web_location"):
        claude_enrich.fetch_markets(CITY, "IE", c, today=TODAY)
        claude_enrich.fetch_markets(CITY, "IE", Rec(), today=TODAY)
    assert "Grangegorman, Dublin (IE)" in _prompt(c.sent[0]) and _country(c.sent[0]) is None
    assert sum("aucun nom français" in r.message for r in caplog.records) == 1


def test_country_names_come_from_cldr():
    assert web_location.country_name_fr("ie") == "Irlande"
    assert web_location.country_name_fr("RE") == "La Réunion"
    assert web_location.place_text("RE") == "La Réunion, RE"
    assert web_location.country_name_fr("ZZ") is None          # CLDR : « région
    assert web_location.country_name_fr("QO") is None          # indéterminée » etc.
    assert web_location.country_name_fr("XK") == "Kosovo"
    assert web_location.country_name_fr("") is None


# ── 3. Territoire : pays de rattachement ─────────────────────────────────────

@pytest.mark.parametrize("cc,parent,fr_name", [("RE", "FR", "La Réunion"),
                                               ("PR", "US", "Porto Rico"),
                                               ("GG", "GB", "Guernesey")])
@pytest.mark.parametrize("name", sorted(WEB_CALLS))
def test_territory_uses_parent_country_and_names_the_territory(head_ce, cc, parent,
                                                               fr_name, name):
    _mark(cc, "refused")
    _mark(parent, "accepted")
    old = _sent(head_ce, WEB_CALLS[name], cc)                     # V2-104 : sans pays
    new = _sent(claude_enrich, WEB_CALLS[name], cc)
    assert len(new) == 1
    loc = new[0]["tools"][0]["user_location"]
    assert loc == {"type": "approximate", "country": parent, "city": CITY}
    assert f"({fr_name}, {cc})" in _prompt(new[0])
    assert _prompt(new[0]) == _prompt(old[0]).replace(f"({cc})", f"({fr_name}, {cc})")


def test_territory_meta_and_job_log_carry_the_parent():
    _mark("RE", "refused")
    _mark("FR", "accepted")
    jl = web_location.JobLog()
    with web_location.scope(jl, "markets"):
        _data, meta = claude_enrich.fetch_markets("Saint-Denis", "RE", Rec(), today=TODAY)
    assert meta["location_dropped"] == "RE" and meta["location_parent"] == "FR"
    assert jl.summary() == {"country": "RE", "calls_without_location": 1,
                            "retried_after_refusal": 0, "steps": ["markets"],
                            "parent": "FR"}


def test_territory_live_refusal_goes_to_parent_then_without():
    _mark("FR", "accepted")
    c = Rec(refuse=["RE"])
    _data, meta = claude_enrich.fetch_markets("Saint-Denis", "RE", c, today=TODAY)
    assert [_country(b) for b in c.sent] == ["RE", "FR"]
    assert "Saint-Denis (RE)" in _prompt(c.sent[0])
    assert "Saint-Denis (La Réunion, RE)" in _prompt(c.sent[1])
    assert meta["location_parent"] == "FR" and web_location.is_refused("RE")
    # le pays de rattachement refusé à son tour : sans pays, une fois, et mémorisé
    web_location.reset_process_memory()
    Path(settings.web_search_countries_file).unlink()
    _mark("FR", "accepted")
    c2 = Rec(refuse=["RE", "FR"])
    _data, meta2 = claude_enrich.fetch_markets("Saint-Denis", "RE", c2, today=TODAY)
    assert [_country(b) for b in c2.sent] == ["RE", "FR", None]
    assert "location_parent" not in meta2 and meta2["location_dropped"] == "RE"
    assert web_location.is_refused("FR") and not web_location.is_accepted("FR")
    # mémorisé : la suite part directement sans pays (FR n'est plus « accepté »)
    c3 = Rec(refuse=["RE", "FR"])
    claude_enrich.fetch_markets("Saint-Denis", "RE", c3, today=TODAY)
    assert [_country(b) for b in c3.sent] == [None]


def test_territory_parent_refused_from_memory_falls_back_once():
    _mark("RE", "refused")
    _mark("FR", "accepted")
    c = Rec(refuse=["FR"])          # la mémoire dit FR accepté, le fournisseur refuse
    _data, meta = claude_enrich.fetch_markets("Saint-Denis", "RE", c, today=TODAY)
    assert [_country(b) for b in c.sent] == ["FR", None]
    assert "Saint-Denis (La Réunion, RE)" in _prompt(c.sent[1])
    assert "location_parent" not in meta


# ── 4. V2-104 inchangé : rattachement inconnu/refusé, réglage à 0 ────────────

@pytest.mark.parametrize("parent_state", [None, "refused"], ids=["inconnu", "refusé"])
def test_territory_with_unknown_or_refused_parent_behaves_like_v2_104(head_ce,
                                                                     parent_state):
    _mark("RE", "refused")
    if parent_state:
        _mark("FR", parent_state)
    old = _sent(head_ce, WEB_CALLS["markets"], "RE")
    new = _sent(claude_enrich, WEB_CALLS["markets"], "RE")
    assert new[0]["tools"] == old[0]["tools"] and _country(new[0]) is None
    assert "(La Réunion, RE)" in _prompt(new[0])


def test_parent_setting_off_is_v2_104(head_ce, monkeypatch):
    monkeypatch.setattr(settings, "web_search_parent_country", False)
    _mark("RE", "refused")
    _mark("FR", "accepted")
    for name, call in WEB_CALLS.items():
        old, new = _sent(head_ce, call, "RE"), _sent(claude_enrich, call, "RE")
        assert new[0]["tools"] == old[0]["tools"], name           # requête de V2-104
        assert _country(new[0]) is None
    web_location.reset_process_memory()                     # refus constaté en direct
    Path(settings.web_search_countries_file).unlink()
    _mark("FR", "accepted")
    c = Rec(refuse=["RE"])
    claude_enrich.fetch_markets("Saint-Denis", "RE", c, today=TODAY)
    assert [_country(b) for b in c.sent] == ["RE", None]          # pas de FR


def test_parent_table_is_geography_and_excludes_unsure_lines():
    t = web_location.PARENT_COUNTRY
    assert (t["RE"], t["PR"], t["GG"], t["AW"], t["GL"], t["AX"], t["SJ"], t["CX"],
            t["TK"], t["MO"]) == ("FR", "US", "GB", "NL", "DK", "FI", "NO", "AU", "NZ",
                                  "CN")
    assert "IO" not in t                                     # écarté (Chagos)
    assert all(len(k) == 2 and k.isupper() for k in t)
    assert set(t.values()) <= {"FR", "US", "GB", "NL", "DK", "FI", "NO", "AU", "NZ", "CN"}


def test_memory_stats_for_the_recette():
    web_location.remember("FR", "accepted", source="probe")
    web_location.remember("IE", "refused", source="probe")
    web_location.remember("GR", "refused", source="live")
    st = web_location.memory_stats()
    assert (st["accepted"], st["refused"]) == (1, 2) and st["last_probe"] is not None
    assert web_location.memory_stats({"countries": {}})["last_probe"] is None


# ── 5. Pipeline réel : codes d'origine, location_parent ──────────────────────

class RefusingCC(Refusing):
    """Le fournisseur refuse `cc` dans `user_location.country` ; note chaque prompt de
    collecte web et chaque prompt sans recherche."""

    def __init__(self, cc, **kw):
        super().__init__(**kw)
        self.cc = cc
        self.prompts = collections.defaultdict(list)
        self.plain_prompts: list[str] = []
        self.countries = collections.defaultdict(list)

    def create(self, *, model, max_tokens, messages, tools=None, **kwargs):
        content = messages[0]["content"]
        if tools:
            name = collect_of(content) or "autre"
            cc = (tools[0].get("user_location") or {}).get("country")
            with self.lock:
                self.sent[name] += 1
                self.prompts[name].append(content)
                self.countries[name].append(cc)
            if cc == self.cc:
                with self.lock:
                    self.refused[name] += 1
                raise refusal(self.cc)
            return super(Refusing, self).create(model=model, max_tokens=max_tokens,
                                                messages=messages, tools=tools, **kwargs)
        with self.lock:
            self.plain_prompts.append(content)
        return super(Refusing, self).create(model=model, max_tokens=max_tokens,
                                            messages=messages, tools=tools, **kwargs)


def _wipe(cc):
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM place_memory_translations WHERE place_id IN "
                  "(SELECT id FROM place_memory WHERE country_code = %s)", (cc,))
        c.execute("DELETE FROM place_memory WHERE country_code = %s", (cc,))
        c.execute("DELETE FROM area_facts WHERE country_code = %s", (cc,))
        c.execute("DELETE FROM editorial_picks WHERE country_code = %s", (cc,))
        c.commit()


@pytest.fixture()
def owner2():
    for cc in ("IE", "RE"):
        _wipe(cc)
    oid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'W')",
                  (oid, f"{oid}@test.local"))
        c.commit()
    yield oid
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()
    for cc in ("IE", "RE"):
        _wipe(cc)


def _guest(owner, cc, city):
    pid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute(
            """INSERT INTO properties (id, owner_id, name, address_line1, city,
                   country_code, guest_guide, geom, geocode_source, geocode_accuracy)
               VALUES (%s, %s, 'G', 'Rue X', %s, %s, TRUE,
                       ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'manual', 'manual')""",
            (pid, owner, city, cc, PROP_LON, PROP_LAT))
        c.commit()
    return pid


def _run(pid, ai, http_client):
    from enrich import pipeline
    return pipeline.run(pid, use_claude=True, trigger="guest", only_categories=CATS,
                        http_client=http_client, anthropic_client=ai)


def _job(job_id):
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        return c.execute("SELECT status, steps FROM enrichment_jobs WHERE id = %s",
                         (job_id,)).fetchone()


def _fact_ccs(pid):
    with psycopg.connect(settings.db_dsn) as c:
        return {r[0] for r in c.execute(
            "SELECT DISTINCT a.country_code FROM area_facts a "
            "WHERE a.id::text IN (SELECT (jsonb_each_text(area_fact_ids)).value "
            "FROM properties WHERE id = %s)", (pid,)).fetchall()}


def test_pipeline_ie_names_ireland_in_every_web_prompt_keys_unchanged(owner2,
                                                                     http_client):
    ai = FakeAI()
    ai.messages = RefusingCC("IE")
    pid = _guest(owner2, "IE", "Grangegorman")
    res = _run(pid, ai, http_client)
    job = _job(res["job_id"])
    assert job["status"] == "done"
    web = [n for n in ai.messages.prompts if n != "autre"]
    assert web
    for n in web:
        # tout appel parti sans pays nomme l'Irlande ; le seul refusé porte l'ancien
        for p, cc in zip(ai.messages.prompts[n], ai.messages.countries[n]):
            if cc is None:
                assert "(Irlande, IE)" in p, n
            else:
                assert cc == "IE" and "(IE)" in p and "Irlande" not in p
    assert not any("Irlande" in p for p in ai.messages.plain_prompts)   # sans recherche
    assert _fact_ccs(pid) == {"IE"}                         # clés de mémoire : IE
    assert "location_parent" not in json.dumps(job["steps"])


def test_pipeline_territory_uses_parent_keys_stay_on_the_territory(owner2, http_client):
    web_location.remember("FR", "accepted", source="probe")
    ai = FakeAI()
    ai.messages = RefusingCC("RE")
    pid = _guest(owner2, "RE", "Saint-Denis")
    res = _run(pid, ai, http_client)
    job = _job(res["job_id"])
    steps = job["steps"]
    assert job["status"] == "done"
    web = sorted(n for n in steps if web_location.is_web_step(n)
                 and isinstance(steps[n], dict) and "location_dropped" in steps[n])
    assert web and all(steps[n]["ok"] and steps[n]["location_dropped"] == "RE"
                       and steps[n]["location_parent"] == "FR" for n in web)
    assert steps["web_location"]["parent"] == "FR"
    assert (steps["web_failures"]["count"]) == 0
    for n, ccs in ai.messages.countries.items():
        assert set(ccs) <= {"RE", "FR"} and None not in ccs, n
    assert all("(La Réunion, RE)" in p
               for n in ai.messages.prompts for p, cc in
               zip(ai.messages.prompts[n], ai.messages.countries[n]) if cc == "FR")
    assert _fact_ccs(pid) == {"RE"}                         # jamais sous FR


# ── 6. « Dernier job » : la génération, jamais la traduction ─────────────────

def test_translation_job_after_generation_does_not_hide_failures(owner2, capsys):
    import web_failures as wf
    from enrich import db
    pid = _guest(owner2, "IE", "Grangegorman")
    with psycopg.connect(settings.db_dsn) as c:
        token = c.execute("SELECT guide_token FROM properties WHERE id = %s",
                          (pid,)).fetchone()[0]
        c.execute("""INSERT INTO enrichment_jobs (property_id, trigger, status, steps,
                                                  started_at)
                     VALUES (%s, 'guest', 'done', %s, now() - interval '10 minutes')""",
                  (pid, json.dumps({"markets": {"ok": False, "error":
                                    "Country code IE is not supported."}})))
        for trig in ("translate", "clone", "refresh", "backfill"):
            c.execute("""INSERT INTO enrichment_jobs (property_id, trigger, status, steps,
                                                      started_at)
                         VALUES (%s, %s, 'done', '{}', now())""", (pid, trig))
        c.commit()
    with db.connect() as conn:
        got = {g["property_id"]: g for g in wf.list_failed(conn, days=7)}
    assert pid in got and [f["step"] for f in got[pid]["failures"]] == ["markets"]
    assert wf.main(["--rerun", token[:8]], regenerate=lambda *a, **k: {}) == 0
    out = capsys.readouterr().out
    assert "Collectes perdues à la dernière génération : markets" in out
    assert "n'a perdu aucune" not in out
    # une génération plus récente, réussie, efface bien l'échec
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("""INSERT INTO enrichment_jobs (property_id, trigger, status, steps,
                                                  started_at)
                     VALUES (%s, 'guest', 'done', %s, now() + interval '1 minute')""",
                  (pid, json.dumps({"web_failures": {"count": 0, "failures": []}})))
        c.commit()
    with db.connect() as conn:
        assert pid not in {g["property_id"] for g in wf.list_failed(conn, days=7)}


# ── 7. Rejeu de Dublin : prompts exacts avant / après ────────────────────────

def test_dublin_replay_prompts_before_after(head_ce, capsys):
    """Prompts de `reputed_sorties` et `markets` pour « Grangegorman, Dublin » (IE
    refusé, mémorisé) : HEAD puis V2-104b. Écrits dans `DUBLIN_PROMPTS_DIR` si posé."""
    import os
    _mark("IE", "refused")
    out = {}
    for name in ("reputed_sorties", "markets"):
        old = _prompt(_sent(head_ce, WEB_CALLS[name], "IE")[0])
        new = _prompt(_sent(claude_enrich, WEB_CALLS[name], "IE")[0])
        assert new == old.replace("(IE)", "(Irlande, IE)") and new != old
        out[name] = (old, new)
        dest = os.environ.get("DUBLIN_PROMPTS_DIR")
        if dest:
            Path(dest, f"{name}.avant.txt").write_text(old, encoding="utf-8")
            Path(dest, f"{name}.apres.txt").write_text(new, encoding="utf-8")
    with capsys.disabled():
        for name, (old, new) in out.items():
            ol = [ln for ln in old.splitlines() if "(IE)" in ln]
            nl = [ln for ln in new.splitlines() if "(Irlande, IE)" in ln]
            print(f"\n[Dublin, {name}] avant : {ol} → après : {nl}")
