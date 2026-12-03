"""V2-99b — Mémoire par lieu : descriptions et leurs traductions (chemin voyageur).

Constat (prod, 2/12) : à moins de 500 m, 90 à 97 % des lieux de deux guides voyageur
sont les mêmes, mais chaque guide réécrivait (et repayait, et retraduisait) la
description du même lieu. Ici : étanchéité (aucun texte humain n'entre ni ne ressort),
reprise entre guides voisins, « rien à dire », motifs de non-reprise, identité,
invalidation nocturne, purge, panne, interrupteur, version des prompts.
"""
from __future__ import annotations

import hashlib
import sys
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from enrich import claude_enrich, db, pipeline, place_memory, refresh, translate
from enrich.place_memory import Identity
from enrich.settings import settings
from tests.test_pipeline import PROP_LAT, PROP_LON, FakeAnthropic, _mock_handler

ROOT = Path(__file__).resolve().parents[2]
GUEST = {"guest_guide": True, "country_code": "ES"}
OWNER = {"guest_guide": False, "country_code": "ES"}
HUMAN_DESC = "HUMAIN-DESC Notre adresse préférée, tenue par Pepa depuis 1982."
HUMAN_COMMENT = "HUMAIN-COMMENT demandez la table du fond."
HUMAN_COMMENT_2 = "HUMAIN-COMMENT2 ouvert le dimanche matin."
HUMANS = ("HUMAIN-DESC", "HUMAIN-COMMENT")


# ── Fixtures ─────────────────────────────────────────────────────────────────

def _wipe():
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM place_memory_translations WHERE place_id IN "
                  "(SELECT id FROM place_memory WHERE country_code IN ('ES', 'FR'))")
        c.execute("DELETE FROM place_memory WHERE country_code IN ('ES', 'FR')")
        c.execute("DELETE FROM area_facts WHERE country_code = 'ES'")
        c.execute("DELETE FROM editorial_picks WHERE country_code = 'ES'")
        c.commit()


@pytest.fixture(autouse=True)
def clean():
    _wipe()
    yield
    _wipe()


@pytest.fixture()
def owner():
    oid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'PM')",
                  (oid, f"{oid}@test.local"))
        c.commit()
    yield oid
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()


@pytest.fixture()
def http():
    settings.politeness_delay_s = 0
    with httpx.Client(transport=httpx.MockTransport(_mock_handler)) as c:
        yield c


@pytest.fixture()
def conn():
    with db.connect() as c:
        yield c
        c.rollback()


def _property(owner_id, *, guest: bool, status: str = "draft",
              lat: float = PROP_LAT, lon: float = PROP_LON) -> str:
    pid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute(
            """INSERT INTO properties (id, owner_id, name, address_line1, city,
                   country_code, guest_guide, status, geom, geocode_source,
                   geocode_accuracy)
               VALUES (%s, %s, 'Mémoire', 'Calle Ejemplo 1', 'Orihuela Costa', 'ES', %s,
                       %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'manual', 'manual')""",
            (pid, owner_id, guest, status, lon, lat))
        c.commit()
    return pid


class CountingDescribe:
    """Enveloppe `claude_enrich.describe_pois` : compte les appels et les lieux demandés
    (le bouchon d'IA sous-jacent répond comme le vrai)."""

    def __init__(self, monkeypatch):
        self.calls: list[list[str]] = []
        real = claude_enrich.describe_pois

        def wrapped(pois, city, cc, client):
            self.calls.append(sorted(p["source_ref"] for p in pois))
            return real(pois, city, cc, client)
        monkeypatch.setattr(claude_enrich, "describe_pois", wrapped)


class FakeTranslator:
    """Traducteur factice : « [en] texte », et garde chaque lot envoyé."""

    def __init__(self):
        self.sent: list[tuple[str, dict]] = []

    def translate(self, texts, *, target_lang, source_lang):
        self.sent.append((target_lang, dict(texts)))
        return ({k: f"[{target_lang}] {v}" for k, v in texts.items()},
                {"units": 10, "cost_cts": 0.01, "calls": 1})

    def texts(self) -> list[str]:
        return [v for _l, t in self.sent for v in t.values()]


def _run_guest(pid, http, **kw):
    return pipeline.run(pid, use_claude=True, trigger="guest", http_client=http,
                        only_categories={"hospital", "supermarket", "restaurant"},
                        anthropic_client=FakeAnthropic(reputed_places=[]), **kw)


def _memory_snapshot():
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        m = [dict(r) for r in c.execute(
            "SELECT id, ref_source, ref, category_code, description_md, input_hash, "
            "prompt_v, invalidated_at, invalidated_why, described_at FROM place_memory "
            "ORDER BY id")]
        t = [dict(r) for r in c.execute(
            "SELECT * FROM place_memory_translations ORDER BY place_id, lang")]
    return m, t


def _human_strings_in_memory() -> int:
    with psycopg.connect(settings.db_dsn) as c:
        n = 0
        for h in HUMANS:
            n += c.execute("SELECT count(*) FROM place_memory WHERE description_md LIKE %s "
                           "OR name LIKE %s", (f"%{h}%", f"%{h}%")).fetchone()[0]
            n += c.execute("SELECT count(*) FROM place_memory_translations "
                           "WHERE description_md LIKE %s", (f"%{h}%",)).fetchone()[0]
        return n


def _p(ref, cat="restaurant", *, name=None, source="osm", lat=PROP_LAT, lon=PROP_LON,
       subtype=None, locality=None) -> dict:
    return {"source": source, "source_ref": ref, "category": cat,
            "name": name or f"Lieu {ref}", "lat": lat, "lon": lon,
            "subtype": subtype, "locality": locality}


class Ask:
    """`describe_pois` factice pour la fonction commune : réponses fixes, compte."""

    def __init__(self, answers: dict[str, str]):
        self.answers, self.calls = answers, []

    def __call__(self, pois):
        self.calls.append(sorted(p["source_ref"] for p in pois))
        return ({p["source_ref"]: self.answers[p["source_ref"]] for p in pois
                 if self.answers.get(p["source_ref"])},
                {"units": 1, "cost_cts": 1.0, "attempts": [{"units": 1, "cost_cts": 1.0}]})


# ── 14. Version de prompt ────────────────────────────────────────────────────

# Empreintes ÉPINGLÉES du texte des prompts. Si ce test casse : le texte a changé →
# relever DESCRIBE_PROMPT_V / TRANSLATE_PROMPT_V, PUIS mettre à jour l'empreinte ET la
# version attendue ici (une description écrite par l'ancien prompt ne sera plus reprise).
PINNED = {
    "describe": (1, "c569827cf254f0d0de0dca085c29e1e1d3bb63c9ac959377a5789e7b18a85786"),
    "translate": (1, "a36a177b06e128b84b6dc4d57d9eb8cef7b1247e05fd7d69578c234def7b0e1c"),
}


def test_prompt_text_cannot_change_without_a_version_bump():
    for key, text, version in (
            ("describe", claude_enrich._POI_PROMPT, claude_enrich.DESCRIBE_PROMPT_V),
            ("translate", translate._PROMPT, translate.TRANSLATE_PROMPT_V)):
        v, digest = PINNED[key]
        got = hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert (version, got) == (v, digest), (
            f"prompt {key} modifié : relever sa version (actuelle {version}) puis "
            f"épingler la nouvelle empreinte {got}")


# ── 1-2. Étanchéité : aucun texte humain n'entre, ni ne ressort ──────────────

def _owner_guide_with_human_texts(owner, http) -> str:
    pid = _property(owner, guest=False, status="published")
    pipeline.run(pid, use_claude=True, trigger="initial", http_client=http,
                 only_categories={"hospital", "supermarket", "restaurant"},
                 anthropic_client=FakeAnthropic())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("""UPDATE pois SET status = 'edited', description_md = %s,
                         owner_comment = %s, human_fields = ARRAY['description_md',
                         'owner_comment'] WHERE property_id = %s AND source_ref = 'node/333'""",
                  (HUMAN_DESC, HUMAN_COMMENT, pid))
        c.execute("""UPDATE pois SET status = 'approved', owner_comment = %s,
                         human_fields = ARRAY['owner_comment']
                     WHERE property_id = %s AND source_ref = 'node/222'""",
                  (HUMAN_COMMENT_2, pid))
        c.execute("UPDATE pois SET status = 'approved' WHERE property_id = %s "
                  "AND status = 'suggested'", (pid,))
        c.commit()
    return pid


def test_owner_guide_never_feeds_memory(owner, http, conn):
    """Test 1 (bloquant) : logement avec description retouchée (`human_fields`),
    `owner_comment` et fiche `edited` — après enrichissement, traduction et
    revérification, les deux tables de mémoire sont inchangées et aucune chaîne humaine
    n'y figure."""
    pid = _owner_guide_with_human_texts(owner, http)
    before = _memory_snapshot()
    pipeline.run(pid, use_claude=True, trigger="manual", http_client=http,
                 only_categories={"hospital", "supermarket", "restaurant"},
                 anthropic_client=FakeAnthropic())
    tr = FakeTranslator()
    translate.run(pid, target_langs=["en", "es"], translator=tr)
    assert any("HUMAIN-DESC" in t for t in tr.texts())      # le guide est bien traduit
    osm = lambda refs: {r: {"state": "closed", "phone": None, "website": None,   # noqa: E731
                            "opening_hours": None} for r in refs}
    rep = refresh.refresh_property(conn, pid, osm_fetch=osm,
                                   overture_fetch=lambda *_: None)
    assert rep.ok and rep.closed >= 1
    assert _memory_snapshot() == before
    assert _human_strings_in_memory() == 0


def test_guest_guide_next_door_never_receives_human_text(owner, http):
    """Test 2 (bloquant) : un guide voyageur généré à côté du logement, sur les MÊMES
    références OSM, ne porte aucun texte humain du logement — ni fiche, ni traduction —
    et la mémoire qu'il alimente non plus."""
    _owner_guide_with_human_texts(owner, http)
    gid = _property(owner, guest=True)
    _run_guest(gid, http)
    translate.run(gid, target_langs=["en", "es"], translator=FakeTranslator())
    with psycopg.connect(settings.db_dsn) as c:
        refs = {r[0] for r in c.execute(
            "SELECT source_ref FROM pois WHERE property_id = %s", (gid,))}
        assert "node/333" in refs and "node/222" in refs        # références communes
        for h in HUMANS:
            assert c.execute(
                "SELECT count(*) FROM pois WHERE property_id = %s AND "
                "(description_md LIKE %s OR owner_comment LIKE %s)",
                (gid, f"%{h}%", f"%{h}%")).fetchone()[0] == 0
            assert c.execute(
                "SELECT count(*) FROM poi_translations t JOIN pois p ON p.id = t.poi_id "
                "WHERE p.property_id = %s AND (t.description_md LIKE %s "
                "OR t.owner_comment LIKE %s)", (gid, f"%{h}%", f"%{h}%")).fetchone()[0] == 0
    assert _human_strings_in_memory() == 0
    m, _t = _memory_snapshot()
    assert any(r["ref"] == "node/333" and r["description_md"] for r in m)


def test_translation_of_a_retouched_description_never_enters_memory(owner):
    """Test 3 (bloquant) : une fiche dont la description diffère de la description
    mémorisée de son lieu : sa traduction n'entre jamais en mémoire (celle d'une fiche
    conforme, si)."""
    gid = _property(owner, guest=True, status="published")
    with db.connect() as c:
        same = place_memory.write_description(
            c, Identity("ES", "restaurant", "osm", "node/9001", "A", "a", PROP_LAT,
                        PROP_LON), "h", "Texte mémoire A.")
        other = place_memory.write_description(
            c, Identity("ES", "restaurant", "osm", "node/9002", "B", "b", PROP_LAT,
                        PROP_LON), "h", "Texte original B.")
        for ref, place, desc in (("node/9001", same, "Texte mémoire A."),
                                 ("node/9002", other, "Texte retouché B.")):
            c.execute(
                """INSERT INTO pois (property_id, category_code, name, geom, source,
                       source_ref, status, description_md, completion_meta)
                   VALUES (%s, 'restaurant', %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                           'osm', %s, 'approved', %s, %s)""",
                (gid, ref, PROP_LON, PROP_LAT, ref, desc,
                 psycopg.types.json.Jsonb({"_place_memory": {"id": place,
                                                             "how": "written"}})))
        c.commit()
    translate.run(gid, target_langs=["en"], translator=FakeTranslator())
    _m, t = _memory_snapshot()
    assert [(str(r["place_id"]), r["description_md"]) for r in t] == [
        (same, "[en] Texte mémoire A.")]
    assert not any("retouché" in r["description_md"] for r in t)


def test_owner_path_same_calls_and_writes_with_or_without_memory(owner, http,
                                                                  monkeypatch):
    """Test 4 (bloquant) : chemin propriétaire — mémoire vide puis mémoire pleine (un
    guide voyageur l'a remplie sur les mêmes lieux) : mêmes appels de description, mêmes
    textes, mêmes segments traduits, aucune trace mémoire, tables intouchées."""
    counter = CountingDescribe(monkeypatch)

    def owner_run():
        pid = _property(owner, guest=False)
        counter.calls.clear()
        pipeline.run(pid, use_claude=True, trigger="initial", http_client=http,
                     only_categories={"hospital", "supermarket", "restaurant"},
                     anthropic_client=FakeAnthropic())
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("UPDATE pois SET status = 'approved' WHERE property_id = %s", (pid,))
            c.commit()
        tr = FakeTranslator()
        translate.run(pid, target_langs=["en"], translator=tr)
        with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
            pois = sorted((r["source_ref"], r["description_md"],
                           "_place_memory" in (r["completion_meta"] or {}))
                          for r in c.execute("SELECT source_ref, description_md, "
                                             "completion_meta FROM pois "
                                             "WHERE property_id = %s", (pid,)))
            steps = c.execute("SELECT steps FROM enrichment_jobs WHERE property_id = %s "
                              "AND trigger = 'initial'", (pid,)).fetchone()["steps"]
        return list(counter.calls), pois, sorted(tr.texts()), steps

    empty_calls, empty_pois, empty_tr, empty_steps = owner_run()
    assert _memory_snapshot() == ([], [])
    gid = _property(owner, guest=True)
    _run_guest(gid, http)                          # remplit la mémoire (node/333)
    translate.run(gid, target_langs=["en"], translator=FakeTranslator())
    full = _memory_snapshot()
    assert full[0] and full[1]
    full_calls, full_pois, full_tr, full_steps = owner_run()
    assert full_calls == empty_calls == [["node/333"]]
    assert full_pois == empty_pois
    assert not any(flag for _r, _d, flag in full_pois)
    assert full_tr == empty_tr
    assert "place_memory" not in full_steps["describe_pois"]
    assert _memory_snapshot() == full


# ── 5-6. Deux guides voisins ─────────────────────────────────────────────────

def test_two_neighbour_guest_guides_reuse_descriptions_and_translations(
        owner, http, monkeypatch):
    """Test 5 : le second guide ne demande que le lieu nouveau, ne traduit que la
    description nouvelle, et porte les mêmes textes que le premier pour le lieu commun.
    Bonus test 6 : le lieu sans description (« rien à dire ») n'est pas redemandé."""
    from tests import test_pipeline as tp
    counter = CountingDescribe(monkeypatch)
    a = _property(owner, guest=True)
    ra = _run_guest(a, http)
    assert counter.calls == [["node/333"]]
    tra = FakeTranslator()
    translate.run(a, target_langs=["en", "es"], translator=tra)

    # Guide B, à côté : un restaurant de plus à la source (nouveau lieu).
    monkeypatch.setitem(tp.OVERPASS_BY_CATEGORY, "restaurant",
                        tp.OVERPASS_BY_CATEGORY["restaurant"] + [
                            {"type": "node", "id": 334, "lat": 37.9292, "lon": -0.7472,
                             "tags": {"name": "Casa Nueva", "amenity": "restaurant"}}])
    counter.calls.clear()
    b = _property(owner, guest=True, lat=PROP_LAT + 0.0015)
    rb = _run_guest(b, http)
    assert counter.calls == [["node/334"]]               # seul le lieu nouveau
    trb = FakeTranslator()
    translate.run(b, target_langs=["en", "es"], translator=trb)
    assert not any("La Marejada" in t or "arroces" in t for t in trb.texts())

    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        def texts(pid):
            return {r["source_ref"]: (r["description_md"], r["tr"]) for r in c.execute(
                """SELECT p.source_ref, p.description_md,
                          (SELECT t.description_md FROM poi_translations t
                            WHERE t.poi_id = p.id AND t.lang = 'en') AS tr
                     FROM pois p WHERE p.property_id = %s AND p.category_code = 'restaurant'""",
                (pid,))}
        ta, tb = texts(a), texts(b)
        assert ta["node/333"] == tb["node/333"]
        assert tb["node/333"][1] == "[en] " + ta["node/333"][0]
        steps_b = c.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                            (rb["job_id"],)).fetchone()["steps"]
        tsteps_b = c.execute(
            "SELECT steps FROM enrichment_jobs WHERE property_id = %s AND "
            "trigger = 'translate'", (b,)).fetchone()["steps"]
        steps_a = c.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                            (ra["job_id"],)).fetchone()["steps"]
    pm_a, pm_b = steps_a["describe_pois"]["place_memory"], \
        steps_b["describe_pois"]["place_memory"]
    assert (pm_a["asked"], pm_a["reused"], pm_a["written"]) == (1, 0, 1)
    assert pm_a["why_fresh"]["absent"] == 1
    assert (pm_b["asked"], pm_b["reused"], pm_b["written"]) == (1, 1, 1)
    tpm = tsteps_b["translate"]["place_memory"]
    assert tpm["reused"] == 2                       # node/333 en en + es
    # V2-99c : `pois` détaillé en descriptions / coups de cœur.
    assert set(tsteps_b["translate"]["segments"]) == {"sections", "pois", "descriptions",
                                                      "comments"}

    # Test 6 : node/334 n'a rien reçu (« rien à dire ») — un troisième guide ne repose
    # pas la question, ni pour l'un ni pour l'autre.
    counter.calls.clear()
    c3 = _property(owner, guest=True, lat=PROP_LAT - 0.0015)
    r3 = _run_guest(c3, http)
    assert counter.calls == []
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        pm3 = c.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                        (r3["job_id"],)).fetchone()["steps"]["describe_pois"]["place_memory"]
        row = c.execute("SELECT description_md FROM place_memory WHERE ref = 'node/334'"
                        ).fetchone()
    assert row["description_md"] is None
    assert (pm3["asked"], pm3["reused"], pm3["reused_empty"]) == (0, 1, 1)


def test_common_function_asks_only_new_places(conn):
    """Test 5 (fonction commune) : lieux OSM, lieu web à 30 m, lieu nouveau."""
    a = [_p("node/1"), _p("node/2", "beach"),
         _p("web:reputed:bar-pepe", name="Bar Pepe", source="web")]
    ask_a = Ask({"node/1": "Tapas.", "node/2": "Crique.", "web:reputed:bar-pepe": "Bar."})
    place_memory.describe(conn, GUEST, a, ask_a)
    b = [_p("node/1"), _p("node/2", "beach"),
         _p("web:reputed:bar-pepe", name="Bar Pepe", source="web",
            lat=PROP_LAT + 0.00027), _p("node/3")]
    ask_b = Ask({"node/3": "Nouveau."})
    n, meta, st = place_memory.describe(conn, GUEST, b, ask_b)
    assert ask_b.calls == [["node/3"]]
    assert [p.get("description_md") for p in b] == ["Tapas.", "Crique.", "Bar.",
                                                     "Nouveau."]
    assert (st["asked"], st["reused"], st["written"]) == (1, 3, 1)
    assert b[0]["completion_meta"]["_place_memory"]["how"] == "reused"
    assert b[3]["completion_meta"]["_place_memory"]["how"] == "written"


def test_nothing_to_say_is_remembered(conn):
    """Test 6 : clé absente → « rien à dire » mémorisé → pas de nouvelle question."""
    place_memory.describe(conn, GUEST, [_p("node/9")], Ask({}))
    ask = Ask({"node/9": "Ne doit pas être demandé."})
    p = _p("node/9")
    _n, _m, st = place_memory.describe(conn, GUEST, [p], ask)
    assert ask.calls == [] and st["reused_empty"] == 1 and "description_md" not in p


def test_filler_is_remembered_as_nothing_to_say(conn):
    """Une description de remplissage écartée par `describe_pois` = « rien à dire »."""
    class Msg:
        def create(self, **_kw):
            from types import SimpleNamespace as NS
            return NS(content=[NS(type="text", text='{"node/8": "Site à visiter."}')],
                      usage=NS(input_tokens=1, output_tokens=1), stop_reason="end_turn")
    client = type("C", (), {"messages": Msg()})()
    place_memory.describe(conn, GUEST, [_p("node/8")],
                          lambda lst: claude_enrich.describe_pois(lst, "X", "ES", client))
    row = conn.execute("SELECT description_md FROM place_memory WHERE ref = 'node/8'"
                       ).fetchone()
    assert row is not None and row["description_md"] is None


# ── 7. Motifs de non-reprise ─────────────────────────────────────────────────

@pytest.mark.parametrize("cat, days, reused", [
    ("restaurant", 20, True), ("restaurant", 22, False),      # commerce : 21 j
    ("market", 22, False), ("beach", 22, True),               # stable : 90 j
    ("sight", 89, True), ("sport", 91, False),
    ("unknown_category", 22, False),                          # absente des listes → 21 j
])
def test_age_by_nature(conn, cat, days, reused):
    place_memory.describe(conn, GUEST, [_p("node/50", cat)], Ask({"node/50": "Texte."}))
    conn.execute("UPDATE place_memory SET described_at = now() - make_interval(days => %s)",
                 (days,))
    ask = Ask({"node/50": "Neuf."})
    _n, _m, st = place_memory.describe(conn, GUEST, [_p("node/50", cat)], ask)
    assert (ask.calls == []) is reused
    if not reused:
        assert st["why_fresh"]["age"] == 1


def test_age_limits_come_from_settings(conn, monkeypatch):
    monkeypatch.setattr(settings, "place_memory_commerce_days", 5)
    place_memory.describe(conn, GUEST, [_p("node/51")], Ask({"node/51": "T."}))
    conn.execute("UPDATE place_memory SET described_at = now() - interval '6 days'")
    ask = Ask({})
    place_memory.describe(conn, GUEST, [_p("node/51")], ask)
    assert ask.calls == [["node/51"]]


@pytest.mark.parametrize("why", ["version", "input", "invalidated", "refresh"])
def test_each_reason_to_ask_again(conn, why):
    place_memory.describe(conn, GUEST, [_p("node/60")], Ask({"node/60": "Ancien."}))
    p = _p("node/60")
    refresh_sector = False
    if why == "version":
        conn.execute("UPDATE place_memory SET prompt_v = 0")
    elif why == "input":
        p = _p("node/60", subtype="padel")
    elif why == "invalidated":
        assert place_memory.invalidate_ref(conn, "osm", "node/60", "closed") == 1
    else:
        refresh_sector = True
    ask = Ask({"node/60": "Nouveau."})
    _n, _m, st = place_memory.describe(conn, GUEST, [p], ask, refresh=refresh_sector)
    assert ask.calls == [["node/60"]] and p["description_md"] == "Nouveau."
    assert st["why_fresh"][why] == 1
    row = conn.execute("SELECT description_md, invalidated_at, prompt_v FROM place_memory "
                       "WHERE ref = 'node/60'").fetchone()
    assert row["description_md"] == "Nouveau." and row["invalidated_at"] is None
    assert row["prompt_v"] == claude_enrich.DESCRIBE_PROMPT_V


# ── 8. Identité ──────────────────────────────────────────────────────────────

def test_identity_same_osm_ref_two_categories_two_rows(conn):
    place_memory.describe(conn, GUEST, [_p("node/70", "sight"),
                                        _p("node/70", "family_activity")],
                          Ask({"node/70": "Château."}))
    assert conn.execute("SELECT count(*) AS n FROM place_memory WHERE ref = 'node/70'"
                        ).fetchone()["n"] == 2


@pytest.mark.parametrize("dlat, places", [(0.00135, 2), (0.00045, 1)])   # ~150 m, ~50 m
def test_identity_web_homonyms_by_radius(conn, dlat, places):
    w1 = _p("web:reputed:casa-x", name="Casa X", source="web")
    place_memory.describe(conn, GUEST, [w1], Ask({"web:reputed:casa-x": "Un."}))
    w2 = _p("web:reputed:casa-x", name="Casa X", source="web", lat=PROP_LAT + dlat)
    ask = Ask({"web:reputed:casa-x": "Deux."})
    place_memory.describe(conn, GUEST, [w2], ask)
    n = conn.execute("SELECT count(*) AS n FROM place_memory WHERE ref IS NULL "
                     "AND name_norm = 'casa x'").fetchone()["n"]
    assert n == places
    # Même lieu → repris sans question ; homonyme au-delà du rayon → demandé.
    assert ask.calls == ([] if places == 1 else [["web:reputed:casa-x"]])
    # Le nom compte par sa forme NORMALISÉE pour l'identité (casse, accents).
    w3 = _p("web:reputed:casa-x", name="CASA  X", source="web", lat=PROP_LAT + 0.0001)
    place_memory.describe(conn, GUEST, [w3], Ask({"web:reputed:casa-x": "Trois."}))
    assert conn.execute("SELECT count(*) AS n FROM place_memory WHERE ref IS NULL "
                        "AND name_norm = 'casa x'").fetchone()["n"] == places


def test_out_of_memory_scope(conn):
    """`claude:*`, sans position, aéroport : hors mémoire (demandés, jamais écrits)."""
    pois = [_p("claude:market:x", "market", source="claude"),
            {**_p("node/80"), "has_location": False}, _p("node/81", "airport")]
    ask = Ask({})
    _n, _m, st = place_memory.describe(conn, GUEST, pois, ask)
    assert len(ask.calls[0]) == 3 and st["outside"] == 3 and st["written"] == 0
    assert conn.execute("SELECT count(*) AS n FROM place_memory").fetchone()["n"] == 0


# ── 9. Invalidation nocturne ─────────────────────────────────────────────────

def _seed(conn, ref, cat="restaurant", desc="Texte."):
    return place_memory.write_description(
        conn, Identity("ES", cat, "osm", ref, ref, ref, PROP_LAT, PROP_LON), "h", desc)


def test_nightly_refresh_invalidates_closed_and_missing(owner, conn):
    pid = _property(owner, guest=False, status="published")
    refs = {"closed": "node/91", "missing": "node/92", "ok": "node/93"}
    for state, ref in refs.items():
        _seed(conn, ref)
        _seed(conn, ref, "sight")                       # toutes catégories
        conn.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source,
                   source_ref, status, phone)
               VALUES (%s, 'restaurant', %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                       'osm', %s, 'approved', NULL)""",
            (pid, state, PROP_LON, PROP_LAT, ref))
    conn.commit()

    def osm(asked):
        out = {}
        for r in asked:
            if r == refs["closed"]:
                out[r] = {"state": "closed", "phone": None, "website": None,
                          "opening_hours": None}
            elif r == refs["ok"]:
                out[r] = {"state": "ok", "phone": None, "website": None,
                          "opening_hours": None, "tags": {"amenity": "restaurant",
                                                          "name": "ok"}}
            else:
                out[r] = {"state": "missing", "phone": None, "website": None,
                          "opening_hours": None}
        return out

    before = _memory_snapshot()
    dry = refresh.refresh_property(conn, pid, osm_fetch=osm,
                                   overture_fetch=lambda *_: None, dry_run=True)
    assert dry.place_memory_invalidated == 4
    assert _memory_snapshot() == before                # rien en --dry-run
    real = refresh.refresh_property(conn, pid, osm_fetch=osm,
                                    overture_fetch=lambda *_: None)
    assert real.place_memory_invalidated == 4
    assert real.steps()["place_memory_invalidated"] == 4
    rows = {(r["ref"], r["category_code"]): r["invalidated_why"] for r in conn.execute(
        "SELECT ref, category_code, invalidated_why FROM place_memory")}
    assert rows == {("node/91", "restaurant"): "closed", ("node/91", "sight"): "closed",
                    ("node/92", "restaurant"): "missing", ("node/92", "sight"): "missing",
                    ("node/93", "restaurant"): None, ("node/93", "sight"): None}


def test_invalidation_requalified_and_dry_run(conn):
    _seed(conn, "node/95")
    entries = [{"checked": True, "state_seen": "requalified",
                "poi": {"source": "osm", "source_ref": "node/95"}},
               {"checked": True, "state_seen": "criteria",
                "poi": {"source": "osm", "source_ref": "node/95"}},
               {"checked": False, "poi": {"source": "osm", "source_ref": "node/95"}}]
    assert refresh._invalidate_memory(conn, entries, dry_run=True) == 1
    assert conn.execute("SELECT invalidated_at FROM place_memory").fetchone()[
        "invalidated_at"] is None
    assert refresh._invalidate_memory(conn, entries, dry_run=False) == 1
    assert conn.execute("SELECT invalidated_why FROM place_memory").fetchone()[
        "invalidated_why"] == "requalified"


# ── 10. Purge ────────────────────────────────────────────────────────────────

def _purge_main(argv):
    sys.path.insert(0, str(ROOT / "ops"))
    import purge_place_memory   # noqa: PLC0415
    return purge_place_memory.main([*argv, "--dsn", settings.db_dsn])


def test_purge_dry_run_then_apply_never_touches_guides(owner, conn, caplog):
    gid = _property(owner, guest=True, status="published")
    place = _seed(conn, "node/97", desc="Erreur propagée.")
    conn.execute(
        """INSERT INTO pois (property_id, category_code, name, geom, source, source_ref,
               status, description_md, completion_meta)
           VALUES (%s, 'restaurant', 'X', ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'osm',
                   'node/97', 'approved', 'Erreur propagée.', %s)""",
        (gid, PROP_LON, PROP_LAT,
         psycopg.types.json.Jsonb({"_place_memory": {"id": place, "how": "reused"}})))
    conn.commit()
    pois_before = conn.execute("SELECT * FROM pois WHERE property_id = %s", (gid,)
                               ).fetchall()
    before = _memory_snapshot()
    caplog.set_level("INFO")
    assert _purge_main(["--ref", "osm", "node/97"]) == 0
    assert _memory_snapshot() == before
    assert "Erreur propagée" in caplog.text and gid in caplog.text
    assert _purge_main(["--ref", "osm", "node/97", "--apply"]) == 0
    conn.rollback()
    row = conn.execute("SELECT invalidated_why FROM place_memory WHERE id = %s",
                       (place,)).fetchone()
    assert row["invalidated_why"] == "purge"
    assert conn.execute("SELECT count(*) AS n FROM place_memory").fetchone()["n"] == 1
    assert conn.execute("SELECT * FROM pois WHERE property_id = %s", (gid,)
                        ).fetchall() == pois_before


def test_purge_by_name_and_position(conn):
    place_memory.describe(conn, GUEST, [_p("web:reputed:bar-y", name="Bar Y",
                                           source="web")], Ask({"web:reputed:bar-y": "B."}))
    conn.commit()
    assert _purge_main(["--name", "bar  y", "--lat", str(PROP_LAT + 0.0003),
                        "--lon", str(PROP_LON), "--apply"]) == 0
    conn.rollback()
    assert conn.execute("SELECT invalidated_why FROM place_memory").fetchone()[
        "invalidated_why"] == "purge"


# ── 11-12. Panne, interrupteur ───────────────────────────────────────────────

def test_memory_failure_asks_everything_and_job_succeeds(owner, http, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("mémoire en panne (test)")
    monkeypatch.setattr(place_memory, "find", boom)
    counter = CountingDescribe(monkeypatch)
    gid = _property(owner, guest=True)
    r = _run_guest(gid, http)
    assert counter.calls == [["node/333"]]
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        job = c.execute("SELECT status, steps FROM enrichment_jobs WHERE id = %s",
                        (r["job_id"],)).fetchone()
        desc = c.execute("SELECT description_md FROM pois WHERE property_id = %s AND "
                         "source_ref = 'node/333'", (gid,)).fetchone()["description_md"]
    assert job["status"] == "done" and desc
    assert job["steps"]["describe_pois"]["place_memory"]["error"].startswith("lecture")
    assert _memory_snapshot() == ([], [])
    # Traduction : mémoire illisible → tout est traduit, guide livré.
    monkeypatch.setattr(place_memory, "_row", boom)
    tr = FakeTranslator()
    out = translate.run(gid, target_langs=["en"], translator=tr)
    assert out["langs"]["en"] and any("arroces" in t for t in tr.texts())


def test_switch_off_no_read_no_write(conn, monkeypatch, owner, http):
    monkeypatch.setattr(settings, "place_memory_enabled", False)
    _seed(conn, "node/1")
    conn.commit()
    before = _memory_snapshot()
    ask = Ask({"node/1": "Frais."})
    p = _p("node/1")
    _n, _m, st = place_memory.describe(conn, GUEST, [p], ask)
    assert st is None and ask.calls == [["node/1"]] and p["description_md"] == "Frais."
    assert place_memory.translation_context(conn, GUEST, str(uuid.uuid4()), ["en"]) is None
    assert place_memory.invalidate_ref(conn, "osm", "node/1", "closed") == 0
    conn.commit()
    gid = _property(owner, guest=True)
    r = _run_guest(gid, http)
    assert _memory_snapshot() == before
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        steps = c.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                          (r["job_id"],)).fetchone()["steps"]
        meta = c.execute("SELECT completion_meta FROM pois WHERE property_id = %s AND "
                         "source_ref = 'node/333'", (gid,)).fetchone()["completion_meta"]
    assert "place_memory" not in steps["describe_pois"]
    assert "_place_memory" not in (meta or {})


def test_clone_neither_reads_nor_feeds_memory(owner, http):
    """Une copie de guide (V2-96e) : SQL pur, la mémoire est intouchée."""
    from api import repo
    gid = _property(owner, guest=True)
    _run_guest(gid, http)
    before = _memory_snapshot()
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        src = c.execute("SELECT * FROM properties WHERE id = %s", (gid,)).fetchone()
        repo.clone_guest_guide(c, src, name="Copie", city="Orihuela Costa",
                               country_code="ES", lat=PROP_LAT + 0.0005, lon=PROP_LON)
        c.commit()
    assert _memory_snapshot() == before
