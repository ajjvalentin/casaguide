"""V2-99c — Mémoire des coups de cœur traduits (chemin voyageur).

Constat (prod, 3/12, Dehesa de Campoamor) : après V2-99b, 44 des 50 segments par langue
qu'un second guide voyageur voisin envoie au traducteur sont les coups de cœur — la
phrase de réputation (`editorial_picks.reason`) que le système pose en `owner_comment`.
Ici : étanchéité (aucun texte humain n'entre ni ne reçoit rien), reprise entre guides
voisins, phrase réécrite, version, champ par champ, trace `pick_id`, panne, interrupteur,
copie.
"""
from __future__ import annotations

import uuid

import psycopg
import pytest
from psycopg.rows import dict_row

from enrich import pick_memory, pipeline, place_memory, translate
from enrich.place_memory import Identity, text_hash
from enrich.settings import settings
from tests.test_pipeline import PROP_LAT, PROP_LON, FakeAnthropic
from tests.test_place_memory import (  # noqa: F401 — fixtures partagées
    FakeTranslator, _property, http, owner)

HUMAN = "HUMAIN-CŒUR la patronne garde une table pour nos hôtes."
REASON_MANOLO = "Institution locale pour les arroces."
REASON_MAREJADA = "Poisson du jour face à la mer, réputé chez les locaux."
PICKS = [
    {"name": "Brown's Cocktail Bar", "category": "bar",
     "address": "Calle Brown 1, La Zenia", "reason": "Cocktails réputés, terrasse animée.",
     "phone": "+34 966 111 222", "website": "https://browns.example",
     "source_url": "https://guide.example/bares", "verified_on": "2026-09-13"},
    {"name": "Casa Manolo", "category": "restaurant",
     "address": "Avenida Manolo 2, La Zenia", "reason": REASON_MANOLO,
     "phone": "+34 966 333 444", "website": "https://casamanolo.example",
     "source_url": "https://guide.example/restos", "verified_on": "2026-09-13"},
    # Apparié par son nom à la fiche OSM node/333 (deuxième origine du coup de cœur).
    {"name": "La Marejada", "category": "restaurant",
     "address": "Calle del Mar 3, La Zenia", "reason": REASON_MAREJADA,
     "source_url": "https://guide.example/restos", "verified_on": "2026-09-13"},
]
REASONS = {p["reason"] for p in PICKS}


def _wipe():
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM editorial_pick_translations")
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


def _run(pid, http, picks=PICKS):
    return pipeline.run(pid, use_claude=True, trigger="guest", http_client=http,
                        only_categories={"restaurant", "bar", "hospital"},
                        anthropic_client=FakeAnthropic(reputed_places=picks))


def _pick_table() -> list[dict]:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM editorial_pick_translations ORDER BY pick_id, lang")]


def _picks() -> dict[str, dict]:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return {r["name"]: dict(r) for r in c.execute(
            "SELECT id, name, reason FROM editorial_picks WHERE country_code = 'ES'")}


def _pois(pid) -> dict[str, dict]:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return {r["name"]: dict(r) for r in c.execute(
            """SELECT p.id, p.name, p.source, p.source_ref, p.status, p.owner_comment,
                      p.description_md, p.completion_meta,
                      (SELECT t.owner_comment FROM poi_translations t
                        WHERE t.poi_id = p.id AND t.lang = 'en') AS tr_comment,
                      (SELECT t.description_md FROM poi_translations t
                        WHERE t.poi_id = p.id AND t.lang = 'en') AS tr_desc
                 FROM pois p WHERE p.property_id = %s""", (pid,))}


def _tsteps(pid) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return c.execute("SELECT steps FROM enrichment_jobs WHERE property_id = %s AND "
                         "trigger = 'translate' ORDER BY started_at DESC LIMIT 1",
                         (pid,)).fetchone()["steps"]["translate"]


def _sent_comments(tr: FakeTranslator) -> list[str]:
    return [t for t in tr.texts() if t in REASONS]


# ── 8. Les deux origines du coup de cœur portent le pick_id ──────────────────

def test_both_origins_carry_the_pick_id(owner, http):
    """Fiche `web:reputed:` créée (Casa Manolo, Brown's) ET fiche OSM appariée (La
    Marejada, node/333) : `completion_meta._editorial.pick_id` = l'id du pick, et le
    coup de cœur est le `reason` de CE pick."""
    gid = _property(owner, guest=True)
    _run(gid, http)
    picks, pois = _picks(), _pois(gid)
    for name in ("Casa Manolo", "Brown's Cocktail Bar", "La Marejada"):
        meta = pois[name]["completion_meta"]["_editorial"]
        assert meta["pick_id"] == str(picks[name]["id"]), name
        assert pois[name]["owner_comment"] == picks[name]["reason"]
    assert pois["Casa Manolo"]["source_ref"].startswith("web:reputed:")
    assert pois["La Marejada"]["source"] == "osm"
    assert pois["La Marejada"]["source_ref"] == "node/333"


def test_sector_picks_return_their_id(owner, http):
    gid = _property(owner, guest=True)
    _run(gid, http)
    from enrich import db
    with db.connect() as c:
        sector = c.execute("SELECT DISTINCT sector_fact_id FROM editorial_picks "
                           "WHERE country_code = 'ES'").fetchone()["sector_fact_id"]
        rows = db.sector_editorial_picks(c, str(sector), "restaurant", 90)
    assert rows and all(r["id"] for r in rows)


# ── 4. Deux guides voisins ───────────────────────────────────────────────────

def test_two_neighbour_guides_do_not_resend_comments(owner, http):
    """Le second guide n'envoie aucun coup de cœur déjà traduit ; ses traductions sont
    identiques à celles du premier ; le journal le dit."""
    a = _property(owner, guest=True)
    _run(a, http)
    tra = FakeTranslator()
    translate.run(a, target_langs=["en", "es"], translator=tra)
    assert sorted(_sent_comments(tra)) == sorted(list(REASONS) * 2)
    ta = _tsteps(a)
    assert ta["pick_memory"] == {"reused": 0, "written": 6}
    assert ta["segments"]["comments"] == 6
    assert ta["segments"]["pois"] == (ta["segments"]["descriptions"]
                                      + ta["segments"]["comments"])
    assert {(r["lang"], r["reason"]) for r in _pick_table()} == {
        (l, f"[{l}] {r}") for l in ("en", "es") for r in REASONS}

    b = _property(owner, guest=True, lat=PROP_LAT + 0.0015)
    _run(b, http)
    trb = FakeTranslator()
    translate.run(b, target_langs=["en", "es"], translator=trb)
    assert _sent_comments(trb) == []
    tb = _tsteps(b)
    assert tb["pick_memory"] == {"reused": 6, "written": 0}
    assert tb["segments"]["comments"] == 0
    pa, pb = _pois(a), _pois(b)
    for name in ("Casa Manolo", "Brown's Cocktail Bar", "La Marejada"):
        assert pb[name]["tr_comment"] == pa[name]["tr_comment"] == \
            "[en] " + pa[name]["owner_comment"]
    with psycopg.connect(settings.db_dsn) as c:
        es = c.execute("SELECT t.owner_comment FROM poi_translations t JOIN pois p ON "
                       "p.id = t.poi_id WHERE p.property_id = %s AND t.lang = 'es' AND "
                       "p.name = 'Casa Manolo'", (b,)).fetchone()[0]
    assert es == "[es] " + REASON_MANOLO


# ── 5. Phrase réécrite ───────────────────────────────────────────────────────

def test_rewritten_reason_is_translated_again_and_memory_updated(owner, http):
    a = _property(owner, guest=True)
    _run(a, http)
    translate.run(a, target_langs=["en"], translator=FakeTranslator())
    # La collecte éditoriale réécrit la phrase du pick (même ligne, même id).
    new = "Arroces au feu de bois, terrasse ombragée."
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("UPDATE editorial_picks SET reason = %s WHERE name = 'Casa Manolo'",
                  (new,))
        c.commit()
    b = _property(owner, guest=True, lat=PROP_LAT + 0.0015)
    _run(b, http)
    assert _pois(b)["Casa Manolo"]["owner_comment"] == new
    trb = FakeTranslator()
    translate.run(b, target_langs=["en"], translator=trb)
    assert new in trb.texts() and REASON_MANOLO not in trb.texts()
    assert _tsteps(b)["pick_memory"] == {"reused": 2, "written": 1}
    row = next(r for r in _pick_table()
               if str(r["pick_id"]) == str(_picks()["Casa Manolo"]["id"]))
    assert row["reason"] == "[en] " + new and row["source_hash"] == text_hash(new)
    assert _pois(b)["Casa Manolo"]["tr_comment"] == "[en] " + new


def test_guide_with_old_reason_gets_nothing_after_rewrite(owner, http):
    """Un guide dont la fiche porte l'ANCIEN `reason` (pick réécrit depuis) : rien n'est
    repris (l'empreinte du pick a changé), et sa traduction n'entre pas."""
    a = _property(owner, guest=True)
    _run(a, http)
    translate.run(a, target_langs=["en"], translator=FakeTranslator())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("UPDATE editorial_picks SET reason = 'Nouvelle phrase.' "
                  "WHERE name = 'Casa Manolo'")
        c.execute("UPDATE poi_translations SET is_stale = TRUE WHERE poi_id IN "
                  "(SELECT id FROM pois WHERE property_id = %s)", (a,))
        c.commit()
    before = _pick_table()
    tr = FakeTranslator()
    translate.run(a, target_langs=["en"], translator=tr)
    assert REASON_MANOLO in tr.texts()
    assert _tsteps(a)["pick_memory"] == {"reused": 2, "written": 0}
    manolo = str(_picks()["Casa Manolo"]["id"])
    assert [r for r in _pick_table() if str(r["pick_id"]) == manolo] == \
        [r for r in before if str(r["pick_id"]) == manolo]


# ── 6. Version de prompt ─────────────────────────────────────────────────────

def test_other_prompt_version_is_translated_again(owner, http):
    a = _property(owner, guest=True)
    _run(a, http)
    translate.run(a, target_langs=["en"], translator=FakeTranslator())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("UPDATE editorial_pick_translations SET prompt_v = prompt_v - 1")
        c.commit()
    b = _property(owner, guest=True, lat=PROP_LAT + 0.0015)
    _run(b, http)
    trb = FakeTranslator()
    translate.run(b, target_langs=["en"], translator=trb)
    assert sorted(_sent_comments(trb)) == sorted(REASONS)
    assert all(r["prompt_v"] == translate.TRANSLATE_PROMPT_V for r in _pick_table())


# ── 1-3. Étanchéité ──────────────────────────────────────────────────────────

def test_owner_guide_with_pick_id_never_feeds_nor_reads(owner, http):
    """Test 1 (bloquant) : guide de logement, `owner_comment` saisi par le propriétaire —
    y compris sur une fiche qui porte un `pick_id` (même celui d'un pick dont la
    traduction est en mémoire) : la table est inchangée, la chaîne n'y figure pas, et la
    fiche est traduite par le traducteur."""
    g = _property(owner, guest=True)
    _run(g, http)
    translate.run(g, target_langs=["en"], translator=FakeTranslator())
    manolo = _picks()["Casa Manolo"]
    pid = _property(owner, guest=False, status="published")
    with psycopg.connect(settings.db_dsn) as c:
        for name, comment in (("Pepa", HUMAN), ("Copie", REASON_MANOLO)):
            c.execute(
                """INSERT INTO pois (property_id, category_code, name, geom, source,
                       source_ref, status, owner_comment, human_fields, completion_meta)
                   VALUES (%s, 'restaurant', %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                           'owner', %s, 'approved', %s, ARRAY['owner_comment'], %s)""",
                (pid, name, PROP_LON, PROP_LAT, f"owner:{name}", comment,
                 psycopg.types.json.Jsonb({"_editorial": {
                     "pick_id": str(manolo["id"]), "origin": "sector_memory"}})))
        c.commit()
    before = _pick_table()
    tr = FakeTranslator()
    translate.run(pid, target_langs=["en"], translator=tr)
    assert HUMAN in tr.texts() and REASON_MANOLO in tr.texts()   # rien de repris
    assert _pick_table() == before
    assert not any("HUMAIN" in r["reason"] for r in _pick_table())
    assert "pick_memory" not in _tsteps(pid)


def test_retouched_comment_neither_enters_nor_receives(owner, http):
    """Test 2 (bloquant) : guide voyageur dont une fiche a un `owner_comment` différent
    du `reason` de son pick : sa traduction n'entre pas, aucune traduction mémorisée ne
    lui est posée (même si celle du pick existe)."""
    a = _property(owner, guest=True)
    _run(a, http)
    translate.run(a, target_langs=["en"], translator=FakeTranslator())
    b = _property(owner, guest=True, lat=PROP_LAT + 0.0015)
    _run(b, http)
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("UPDATE pois SET owner_comment = %s, status = 'edited', "
                  "human_fields = ARRAY['owner_comment'] WHERE property_id = %s AND "
                  "name = 'Casa Manolo'", (HUMAN, b))
        c.commit()
    before = _pick_table()
    trb = FakeTranslator()
    translate.run(b, target_langs=["en"], translator=trb)
    assert HUMAN in trb.texts()
    pb = _pois(b)
    assert pb["Casa Manolo"]["tr_comment"] == "[en] " + HUMAN       # pas le pick
    assert _pick_table() == before
    assert not any("HUMAIN" in r["reason"] for r in _pick_table())
    assert _tsteps(b)["pick_memory"] == {"reused": 2, "written": 0}


def test_owner_path_same_segments_and_writes_empty_or_full(owner, http):
    """Test 3 (bloquant) : chemin propriétaire — mémoire vide puis pleine : mêmes
    segments envoyés, mêmes traductions écrites, table intouchée."""
    def owner_run() -> tuple[list[str], list[tuple]]:
        pid = _property(owner, guest=False, status="published")
        with psycopg.connect(settings.db_dsn) as c:
            for name, comment in (("Casa Manolo", REASON_MANOLO), ("Pepa", HUMAN)):
                c.execute(
                    """INSERT INTO pois (property_id, category_code, name, geom, source,
                           source_ref, status, owner_comment, completion_meta)
                       VALUES (%s, 'restaurant', %s,
                               ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'web', %s,
                               'approved', %s, %s)""",
                    (pid, name, PROP_LON, PROP_LAT, f"web:reputed:{uuid.uuid4()}",
                     comment, psycopg.types.json.Jsonb({"_editorial": {
                         "pick_id": str(manolo_id)}})))
            c.commit()
        tr = FakeTranslator()
        translate.run(pid, target_langs=["en", "es"], translator=tr)
        with psycopg.connect(settings.db_dsn) as c:
            rows = sorted(c.execute(
                "SELECT p.name, t.lang, t.owner_comment FROM poi_translations t JOIN pois "
                "p ON p.id = t.poi_id WHERE p.property_id = %s", (pid,)).fetchall())
        return sorted(tr.texts()), rows

    g = _property(owner, guest=True)
    _run(g, http)                       # picks en base, mémoire encore vide
    manolo_id = _picks()["Casa Manolo"]["id"]
    empty = owner_run()
    assert _pick_table() == []
    translate.run(g, target_langs=["en", "es"], translator=FakeTranslator())
    full_before = _pick_table()
    assert full_before
    full = owner_run()
    assert full == empty
    assert _pick_table() == full_before


# ── 7. Champ par champ ───────────────────────────────────────────────────────

def _seed_fiche(gid, pick, place, *, desc, comment) -> str:
    with psycopg.connect(settings.db_dsn) as c:
        meta = {"_editorial": {"pick_id": str(pick["id"]), "origin": "sector_memory"}}
        if place:
            meta["_place_memory"] = {"id": place, "how": "written"}
        return str(c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, source, source_ref,
                   status, description_md, owner_comment, completion_meta)
               VALUES (%s, 'restaurant', %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326),
                       'osm', %s, 'approved', %s, %s, %s) RETURNING id""",
            (gid, pick["name"], PROP_LON, PROP_LAT, f"node/{uuid.uuid4().int % 10**9}",
             desc, comment, psycopg.types.json.Jsonb(meta))).fetchone()[0])


class FailingLang(FakeTranslator):
    def __init__(self, fail: str):
        super().__init__()
        self.fail = fail

    def translate(self, texts, *, target_lang, source_lang):
        if target_lang == self.fail:
            raise RuntimeError("langue en panne (test)")
        return super().translate(texts, target_lang=target_lang, source_lang=source_lang)


def test_each_field_follows_its_own_memory(owner, http):
    """Une fiche avec description ET coup de cœur : (a) les deux repris → rien envoyé ;
    (b) description reprise, coup de cœur nouveau → seul le coup de cœur part ; (c) coup
    de cœur repris, description nouvelle → seule la description part. Une langue en
    échec n'écrit rien (ni texte repris, ni mémoire)."""
    g0 = _property(owner, guest=True)
    _run(g0, http)                           # picks en base (secteur)
    picks = _picks()
    manolo, marejada = picks["Casa Manolo"], picks["La Marejada"]
    from enrich import db
    with db.connect() as c:
        place = place_memory.write_description(
            c, Identity("ES", "restaurant", "osm", "node/777001", "X", "x", PROP_LAT,
                        PROP_LON), "h", "Description mémorisée.")
        for lang in ("en", "es"):
            c.execute("INSERT INTO place_memory_translations (place_id, lang, "
                      "description_md, source_hash, prompt_v) VALUES (%s, %s, %s, %s, %s)",
                      (place, lang, f"[{lang}] Description mémorisée.",
                       text_hash("Description mémorisée."), translate.TRANSLATE_PROMPT_V))
            c.execute("INSERT INTO editorial_pick_translations (pick_id, lang, reason, "
                      "source_hash, prompt_v) VALUES (%s, %s, %s, %s, %s)",
                      (manolo["id"], lang, f"[{lang}] {REASON_MANOLO}",
                       text_hash(REASON_MANOLO), translate.TRANSLATE_PROMPT_V))
        c.commit()
    gid = _property(owner, guest=True, status="published", lat=PROP_LAT + 0.003)
    both = _seed_fiche(gid, manolo, place, desc="Description mémorisée.",
                       comment=REASON_MANOLO)
    desc_only = _seed_fiche(gid, marejada, place, desc="Description mémorisée.",
                            comment=REASON_MAREJADA)
    comment_only = _seed_fiche(gid, manolo, None, desc="Description nouvelle.",
                               comment=REASON_MANOLO)
    tr = FailingLang("es")
    out = translate.run(gid, target_langs=["en", "es"], translator=tr)
    assert out["langs"]["es"].startswith("failed")
    en = {k: v for l, t in tr.sent if l == "en" for k, v in t.items()}
    assert sorted(en.values()) == ["Description nouvelle.", REASON_MAREJADA]
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        got = {str(r["poi_id"]): (r["lang"], r["description_md"], r["owner_comment"])
               for r in c.execute("SELECT * FROM poi_translations WHERE poi_id = ANY(%s)",
                                  ([both, desc_only, comment_only],))}
        es_pick = c.execute("SELECT count(*) AS n FROM editorial_pick_translations "
                            "WHERE pick_id = %s AND lang = 'es'",
                            (marejada["id"],)).fetchone()["n"]
    assert got[both] == ("en", "[en] Description mémorisée.", "[en] " + REASON_MANOLO)
    assert got[desc_only] == ("en", "[en] Description mémorisée.",
                              "[en] " + REASON_MAREJADA)
    assert got[comment_only] == ("en", "[en] Description nouvelle.",
                                 "[en] " + REASON_MANOLO)
    assert all(v[0] == "en" for v in got.values())       # « es » n'a rien écrit
    assert es_pick == 0
    t = _tsteps(gid)
    assert t["segments"]["descriptions"] == 2 and t["segments"]["comments"] == 2  # en + es
    assert t["pick_memory"]["written"] == 1              # Marejada en « en » seulement


# ── 9-11. Panne, interrupteur, copie ─────────────────────────────────────────

def test_memory_failure_translates_everything_and_job_succeeds(owner, http, monkeypatch):
    a = _property(owner, guest=True)
    _run(a, http)
    translate.run(a, target_langs=["en"], translator=FakeTranslator())
    b = _property(owner, guest=True, lat=PROP_LAT + 0.0015)
    _run(b, http)
    real = pick_memory._row

    def boom(*_a, **_k):
        raise RuntimeError("mémoire en panne (test)")
    monkeypatch.setattr(pick_memory, "_row", boom)
    tr = FakeTranslator()
    out = translate.run(b, target_langs=["en"], translator=tr)
    assert out["langs"]["en"] and sorted(_sent_comments(tr)) == sorted(REASONS)
    t = _tsteps(b)
    assert t["pick_memory"]["error"].startswith("lecture") and t["pick_memory"]["reused"] == 0
    assert _pois(b)["Casa Manolo"]["tr_comment"] == "[en] " + REASON_MANOLO
    with psycopg.connect(settings.db_dsn) as c:
        assert c.execute("SELECT status FROM enrichment_jobs WHERE property_id = %s AND "
                         "trigger = 'translate'", (b,)).fetchone()[0] == "done"

    # Panne à l'ÉCRITURE : la langue est livrée, l'erreur est notée.
    monkeypatch.setattr(pick_memory, "_row", real)
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM editorial_pick_translations")
        c.commit()
    c2 = _property(owner, guest=True, lat=PROP_LAT - 0.0015)
    _run(c2, http)

    class BrokenConn:
        def __init__(self, conn):
            self._c = conn

        def __getattr__(self, k):
            return getattr(self._c, k)

        def execute(self, q, *a, **k):
            if "INSERT INTO editorial_pick_translations" in q:
                raise RuntimeError("écriture impossible (test)")
            return self._c.execute(q, *a, **k)
    orig = pick_memory.remember_translations
    monkeypatch.setattr(pick_memory, "remember_translations",
                        lambda conn, *a, **k: orig(BrokenConn(conn), *a, **k))
    out = translate.run(c2, target_langs=["en"], translator=FakeTranslator())
    assert isinstance(out["langs"]["en"], int) and out["langs"]["en"] > 0
    assert _tsteps(c2)["pick_memory"]["error"].startswith("écriture")
    assert _pick_table() == []
    assert _pois(c2)["Casa Manolo"]["tr_comment"] == "[en] " + REASON_MANOLO


def test_switch_off_no_read_no_write(owner, http, monkeypatch):
    a = _property(owner, guest=True)
    _run(a, http)
    translate.run(a, target_langs=["en"], translator=FakeTranslator())
    before = _pick_table()
    assert before
    monkeypatch.setattr(settings, "place_memory_enabled", False)
    b = _property(owner, guest=True, lat=PROP_LAT + 0.0015)
    _run(b, http)            # mêmes picks : la mémoire serait valable
    assert pick_memory.translation_context(None, {"guest_guide": True}, b, ["en"]) is None
    tr = FakeTranslator()
    translate.run(b, target_langs=["en"], translator=tr)
    assert sorted(_sent_comments(tr)) == sorted(REASONS)      # rien de repris
    assert _pick_table() == before                             # rien d'écrit
    assert "pick_memory" not in _tsteps(b)


def test_clone_neither_reads_nor_feeds(owner, http):
    """Une copie de guide (V2-96e) recopie la trace `pick_id` (completion_meta) en SQL
    pur, sans lire ni alimenter la mémoire."""
    from api import repo
    gid = _property(owner, guest=True)
    _run(gid, http)
    translate.run(gid, target_langs=["en"], translator=FakeTranslator())
    before = _pick_table()
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        src = c.execute("SELECT * FROM properties WHERE id = %s", (gid,)).fetchone()
        prop, _trace = repo.clone_guest_guide(
            c, src, name="Copie", city="Orihuela Costa", country_code="ES",
            lat=PROP_LAT + 0.0005, lon=PROP_LON)
        c.commit()
    assert _pick_table() == before
    copy = _pois(str(prop["id"]))
    assert copy["Casa Manolo"]["completion_meta"]["_editorial"]["pick_id"] == \
        str(_picks()["Casa Manolo"]["id"])
    assert copy["Casa Manolo"]["tr_comment"] == "[en] " + REASON_MANOLO
