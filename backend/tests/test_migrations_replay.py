"""Garde structurelle (V2-95b) : le REJEU des migrations ne doit jamais rétrécir une
contrainte à liste de valeurs.

`deploy.sh` rejoue `db/migrations/*.sql` EN ENTIER, dans l'ordre, à chaque déploiement.
Une migration ancienne qui recrée une contrainte (`DROP CONSTRAINT … ADD CONSTRAINT`)
avec une liste périmée fait échouer le déploiement dès qu'une ligne porte une valeur
ajoutée plus tard (cas réels : 042 sans 'system', 044 sans 'requalified').

Le test construit une base jetable (schema.sql + seed.sql, comme une base neuve), y pose
AU MOINS une ligne pour CHAQUE valeur admise par CHAQUE contrainte CHECK à liste de
valeurs des tables `pois`, `poi_reviews`, `properties` et `guest_guide_orders` (V2-96b) — listes LUES dans le catalogue, pas recopiées :
une valeur ajoutée demain est couverte d'office —, puis rejoue toutes les migrations comme
`deploy.sh` (psql, ON_ERROR_STOP). Il échoue si l'une d'elles casse.
"""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal
import shutil
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = sorted((ROOT / "db" / "migrations").glob("*.sql"))
TABLES = ("pois", "poi_reviews", "properties", "guest_guide_orders")

# Contraintes à liste attendues aujourd'hui (le test vérifie qu'il les reconnaît toutes :
# un format de catalogue non compris ne doit pas passer en silence).
EXPECTED = {
    "pois_source_state_check", "pois_status_by_check", "pois_human_fields_check",
    "poi_reviews_kind_check", "poi_reviews_reason_check", "poi_reviews_state_check",
    "poi_reviews_resolved_by_check", "poi_reviews_judge_verdict_check",
    # V2-96b (migration 048) : ancrage du guide voyageur, sur la fiche et la commande.
    "properties_anchor_kind_check", "guest_guide_orders_anchor_kind_check",
    # V2-102a (migration 054) : étape d'un guide voyageur.
    "properties_guest_stage_check",
}
# Contraintes CHECK de ces tables qui ne sont PAS des listes (bornes numériques).
NOT_LISTS = {"pois_weekday_check", "poi_reviews_judge_confidence_check"}

_ANY = re.compile(r"^CHECK \(\((\w+) = ANY \(ARRAY\[(.*)\]\)\)\)$")
_EQ = re.compile(r"^CHECK \(\((\w+) = '([^']*)'::text\)\)$")
_SUBSET = re.compile(r"^CHECK \(\((\w+) <@ ARRAY\[(.*)\]\)\)$")
_LIT = re.compile(r"'([^']*)'::text")


def parse_list_check(defn: str) -> tuple[str, str, list[str]] | None:
    """(colonne, mode, valeurs) d'une contrainte à liste ; mode « one » (col = valeur) ou
    « subset » (tableau ⊂ liste). None si ce n'est pas une liste de valeurs."""
    for rx, mode in ((_ANY, "one"), (_SUBSET, "subset")):
        m = rx.match(defn)
        if m:
            return m.group(1), mode, _LIT.findall(m.group(2))
    m = _EQ.match(defn)
    if m:
        return m.group(1), "one", [m.group(2)]
    return None


def test_parse_list_check():
    assert parse_list_check(
        "CHECK ((state = ANY (ARRAY['pending'::text, 'merged'::text])))") == (
        "state", "one", ["pending", "merged"])
    assert parse_list_check("CHECK ((kind = 'removal'::text))") == ("kind", "one", ["removal"])
    assert parse_list_check(
        "CHECK ((human_fields <@ ARRAY['name'::text, 'geom'::text]))") == (
        "human_fields", "subset", ["name", "geom"])
    assert parse_list_check("CHECK (((weekday >= 1) AND (weekday <= 7)))") is None


def _psql(dsn: str, path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-f", str(path)],
                          capture_output=True, text=True)


@pytest.fixture
def scratch_db():
    if not shutil.which("psql"):
        pytest.skip("psql absent : le rejeu se fait comme deploy.sh, par psql")
    base = os.environ.get("CASAGUIDE_DB", "postgresql://localhost/casaguide")
    name = f"casaguide_replay_{uuid.uuid4().hex[:10]}"
    admin = make_conninfo(base, dbname="postgres")
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    dsn = make_conninfo(base, dbname=name)
    try:
        yield dsn
    finally:
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _list_checks(conn) -> dict[str, tuple[str, str, str, list[str]]]:
    rows = conn.execute(
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
        "FROM pg_constraint WHERE contype = 'c' AND conrelid = ANY(%s::regclass[])",
        (list(TABLES),)).fetchall()
    out = {}
    for table, name, defn in rows:
        parsed = parse_list_check(defn)
        if parsed is None:
            assert name in NOT_LISTS, f"contrainte non reconnue : {name} {defn}"
            continue
        out[name] = (table, *parsed)
    return out


def _populate(conn, checks) -> int:
    """Une ligne par valeur admise, pour chaque contrainte à liste. Renvoie le nombre
    de lignes posées."""
    owner = conn.execute(
        "INSERT INTO owners (email, full_name) VALUES (%s, 'Rejeu') RETURNING id",
        (f"replay-{uuid.uuid4().hex[:8]}@example.invalid",)).fetchone()[0]
    prop = conn.execute(
        "INSERT INTO properties (owner_id, name, address_line1, city, country_code) "
        "VALUES (%s, 'Rejeu', 'Rue 1', 'Sion', 'CH') RETURNING id", (owner,)).fetchone()[0]

    def new_poi(**cols) -> str:
        names = ["property_id", "category_code", "name", "geom", "source", *cols]
        vals = [prop, "restaurant", "Fiche rejeu", None, "osm", *cols.values()]
        ph = ["%s", "%s", "%s", "ST_SetSRID(ST_MakePoint(7.36, 46.23), 4326)", "%s"] + \
             ["%s"] * len(cols)
        del vals[3]
        return conn.execute(
            f"INSERT INTO pois ({', '.join(names)}) VALUES ({', '.join(ph)}) RETURNING id",
            vals).fetchone()[0]

    n = 0
    for table, col, mode, values in checks.values():
        for v in values:
            if table == "pois":
                new_poi(**{col: [v] if mode == "subset" else v})
            elif table == "properties":
                conn.execute(
                    f"INSERT INTO properties (owner_id, name, address_line1, city, "
                    f"country_code, {col}) VALUES (%s, 'Rejeu', 'Rue 1', 'Sion', 'CH', %s)",
                    (owner, v))
            elif table == "guest_guide_orders":
                conn.execute(
                    f"INSERT INTO guest_guide_orders (email, city, country_code, {col}) "
                    f"VALUES ('rejeu@example.invalid', 'Sion', 'CH', %s)", (v,))
            else:
                cols = {"reason": "missing", col: v}
                if col == "state" and v != "pending":
                    cols.setdefault("resolved_by", "system")
                names = ["property_id", "poi_id", *cols]
                conn.execute(
                    f"INSERT INTO poi_reviews ({', '.join(names)}) "
                    f"VALUES ({', '.join(['%s'] * len(names))})",
                    [prop, new_poi(), *cols.values()])
            n += 1
        if mode == "subset":       # et une fiche qui les porte TOUTES à la fois
            new_poi(**{col: values})
            n += 1
    return n


def test_replay_keeps_every_allowed_value(scratch_db):
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql"):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"

    with psycopg.connect(scratch_db) as conn:
        checks = _list_checks(conn)
        assert EXPECTED <= set(checks), f"contraintes non vues : {EXPECTED - set(checks)}"
        n = _populate(conn, checks)
        conn.commit()
    assert n >= sum(len(v[3]) for v in checks.values())

    for f in MIGRATIONS:
        r = _psql(scratch_db, f)
        assert r.returncode == 0, (
            f"le rejeu de {f.name} échoue sur une base qui porte toutes les valeurs "
            f"admises — une contrainte y est recréée avec une liste périmée :\n"
            f"{r.stderr[-800:]}")

    # Après le rejeu, les contraintes admettent toujours chaque valeur (aucun
    # rétrécissement, même sans ligne pour le révéler).
    with psycopg.connect(scratch_db) as conn:
        after = _list_checks(conn)
    for name, (_t, _c, _m, values) in checks.items():
        assert name in after, f"{name} a disparu au rejeu"
        assert set(values) <= set(after[name][3]), f"{name} rétrécie au rejeu"


def test_049_clone_column_is_replayable(scratch_db):
    """V2-96e (migration 049) : `properties.cloned_from` existe sur une base neuve
    (schema.sql), survit au rejeu complet, et 049 se rejoue une seconde fois sans
    erreur sur une base qui porte une copie. Aucune clé étrangère (une copie orpheline
    ne doit jamais redevenir candidate du cache)."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql", *MIGRATIONS):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        owner = conn.execute(
            "INSERT INTO owners (email, full_name) VALUES ('c@example.invalid', 'R') "
            "RETURNING id").fetchone()[0]
        conn.execute(
            "INSERT INTO properties (owner_id, name, address_line1, city, country_code, "
            "guest_guide, cloned_from) VALUES (%s, 'C', 'Rue 1', 'Sion', 'CH', TRUE, %s)",
            (owner, str(uuid.uuid4())))
        conn.commit()
    mig = ROOT / "db" / "migrations" / "049_guest_guide_clone.sql"
    r = _psql(scratch_db, mig)
    assert r.returncode == 0, r.stderr[-800:]
    with psycopg.connect(scratch_db) as conn:
        assert conn.execute("SELECT count(*) FROM properties WHERE cloned_from IS NOT NULL"
                            ).fetchone()[0] == 1
        fks = conn.execute(
            "SELECT count(*) FROM pg_constraint WHERE contype = 'f' "
            "AND conrelid = 'properties'::regclass "
            "AND pg_get_constraintdef(oid) LIKE '%%(cloned_from)%%'").fetchone()[0]
        assert fks == 0


def test_050_marks_online_services_unlocated_and_is_idempotent(scratch_db):
    """V2-96f (migration 050) : baby-sitting et commerce « approché » posé SUR le point du
    logement → `has_location = FALSE`, ré-ancrés sur le point de LEUR logement, distances
    effacées ; une position fixée par le propriétaire est intouchée ; un vrai lieu aussi ;
    second passage sans aucun changement."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql", *MIGRATIONS):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        owner = conn.execute(
            "INSERT INTO owners (email, full_name) VALUES ('m@example.invalid', 'R') "
            "RETURNING id").fetchone()[0]
        prop = conn.execute(
            "INSERT INTO properties (owner_id, name, address_line1, city, country_code, geom) "
            "VALUES (%s, 'P', 'Rue 1', 'Sion', 'CH', ST_SetSRID(ST_MakePoint(7.36, 46.23), "
            "4326)) RETURNING id", (owner,)).fetchone()[0]

        def poi(name, cat, lon, lat, ref, *, human=(), meta=None):
            return conn.execute(
                "INSERT INTO pois (property_id, category_code, name, geom, source, source_ref, "
                "status, walk_min, human_fields, completion_meta, has_location) "
                "VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'claude', %s, "
                "'approved', 0, %s, %s, TRUE) RETURNING id",
                (prop, cat, name, lon, lat, ref, list(human),
                 json.dumps(meta) if meta else None)).fetchone()[0]
        sitter = poi("Sitly", "babysitter", 7.40, 46.25, "claude:babysitter:sitly")
        human = poi("Nounou", "babysitter", 7.38, 46.24, "claude:babysitter:nounou",
                    human=("geom",))
        approx = poi("Pharmacie", "pharmacy", 7.36, 46.23, "claude:local:pharmacy:p",
                     meta={"_local": {"approx": True}})
        real = poi("Boulangerie", "bakery", 7.37, 46.235, "claude:local:bakery:b",
                   meta={"_local": {"approx": True}})
        conn.commit()
    mig = ROOT / "db" / "migrations" / "050_poi_has_location.sql"

    def state():
        with psycopg.connect(scratch_db) as conn:
            return {r[0]: r[1:] for r in conn.execute(
                "SELECT id, has_location, round(ST_X(geom)::numeric, 4), "
                "round(ST_Y(geom)::numeric, 4), walk_min FROM pois")}
    for _ in range(2):
        r = _psql(scratch_db, mig)
        assert r.returncode == 0, r.stderr[-800:]
    s = state()
    assert s[sitter] == (False, Decimal("7.3600"), Decimal("46.2300"), None)
    assert s[approx] == (False, Decimal("7.3600"), Decimal("46.2300"), None)
    assert s[human][0] is True and s[human][3] == 0
    assert s[real][0] is True and s[real][3] == 0
    r = _psql(scratch_db, mig)
    assert r.returncode == 0 and state() == s


def test_052_place_memory_replays_three_times_without_change(scratch_db):
    """V2-99b (migration 052) : tables de la mémoire par lieu présentes sur une base neuve
    (schema.sql), rejeu complet sans erreur, puis 052 rejouée TROIS fois sur une base qui
    porte des lignes : contenu, index et contraintes identiques."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql", *MIGRATIONS):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        pid = conn.execute(
            """INSERT INTO place_memory (country_code, category_code, ref_source, ref, name,
                   name_norm, geom, description_md, input_hash, prompt_v)
               VALUES ('ES', 'restaurant', 'osm', 'node/1', 'A', 'a',
                       ST_SetSRID(ST_MakePoint(-0.7, 37.9), 4326), 'Texte.', 'h', 1)
               RETURNING id""").fetchone()[0]
        conn.execute(
            """INSERT INTO place_memory (country_code, category_code, name, name_norm, geom,
                   description_md, input_hash, prompt_v, invalidated_at, invalidated_why)
               VALUES ('ES', 'restaurant', 'Bar B', 'bar b',
                       ST_SetSRID(ST_MakePoint(-0.7, 37.9), 4326), NULL, 'h', 1, now(),
                       'purge')""")
        conn.execute("""INSERT INTO place_memory_translations
                            (place_id, lang, description_md, source_hash, prompt_v)
                        VALUES (%s, 'en', 'Text.', 'h', 1)""", (pid,))
        conn.commit()
    mig = ROOT / "db" / "migrations" / "052_place_memory.sql"

    def snapshot():
        with psycopg.connect(scratch_db) as conn:
            return (
                conn.execute("SELECT id, ref, description_md, invalidated_why, updated_at "
                             "FROM place_memory ORDER BY id").fetchall(),
                conn.execute("SELECT * FROM place_memory_translations").fetchall(),
                conn.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename "
                             "IN ('place_memory', 'place_memory_translations') OR "
                             "indexname = 'idx_pois_place_memory' ORDER BY 1").fetchall(),
                conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conrelid = 'place_memory'::regclass ORDER BY 1"
                             ).fetchall())

    first = snapshot()
    assert len(first[0]) == 2 and len(first[1]) == 1
    assert {n for n, _ in first[2]} >= {"ux_place_memory_ref", "idx_place_memory_geog",
                                        "idx_place_memory_name", "idx_pois_place_memory"}
    for _ in range(3):
        r = _psql(scratch_db, mig)
        assert r.returncode == 0, r.stderr[-800:]
        assert snapshot() == first


def test_053_pick_translations_replays_three_times_without_change(scratch_db):
    """V2-99c (migration 053) : table présente sur une base neuve (schema.sql), rejeu
    complet sans erreur, puis 053 rejouée TROIS fois sur une base qui porte des lignes :
    contenu, index et contraintes identiques. Suppression d'un pick → ses traductions
    suivent (cascade)."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql", *MIGRATIONS):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        pick = conn.execute(
            """INSERT INTO editorial_picks (country_code, city, city_norm, name, name_norm,
                   category, reason, geom)
               VALUES ('ES', 'Orihuela', 'orihuela', 'Casa Manolo', 'casa manolo',
                       'restaurant', 'Arroces.', ST_SetSRID(ST_MakePoint(-0.7, 37.9), 4326))
               RETURNING id""").fetchone()[0]
        conn.execute("""INSERT INTO editorial_pick_translations
                            (pick_id, lang, reason, source_hash, prompt_v)
                        VALUES (%s, 'en', 'Rice.', 'h', 1), (%s, 'es', 'Arroces.', 'h', 1)""",
                     (pick, pick))
        conn.commit()
    mig = ROOT / "db" / "migrations" / "053_editorial_pick_translations.sql"

    def snapshot():
        with psycopg.connect(scratch_db) as conn:
            return (
                conn.execute("SELECT * FROM editorial_pick_translations ORDER BY lang"
                             ).fetchall(),
                conn.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename "
                             "= 'editorial_pick_translations' OR indexname = "
                             "'idx_pois_editorial_pick' ORDER BY 1").fetchall(),
                conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conrelid = 'editorial_pick_translations'::regclass "
                             "ORDER BY 1").fetchall())

    first = snapshot()
    assert len(first[0]) == 2
    assert {n for n, _ in first[1]} >= {"editorial_pick_translations_pkey",
                                        "idx_pois_editorial_pick"}
    assert any("ON DELETE CASCADE" in d for _n, d in first[2])
    for _ in range(3):
        r = _psql(scratch_db, mig)
        assert r.returncode == 0, r.stderr[-800:]
        assert snapshot() == first
    with psycopg.connect(scratch_db) as conn:
        conn.execute("DELETE FROM editorial_picks WHERE id = %s", (pick,))
        assert conn.execute("SELECT count(*) FROM editorial_pick_translations"
                            ).fetchone()[0] == 0


def test_054_guest_stage_replays_three_times_without_change(scratch_db):
    """V2-102a (migration 054) : colonne présente sur une base neuve (schema.sql), rejeu
    complet sans erreur ; un guide voyageur PUBLIÉ antérieur devient `complete`, un guide
    de logement, un brouillon voyageur et un aperçu en cours restent tels quels ; 054
    rejouée TROIS fois → mêmes valeurs, même contrainte."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql"):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        owner = conn.execute("INSERT INTO owners (email, full_name) VALUES "
                             "('g@test.local', 'G') RETURNING id").fetchone()[0]

        def prop(guest, status):
            return conn.execute(
                "INSERT INTO properties (owner_id, name, address_line1, city, "
                "country_code, guest_guide, status) VALUES (%s, 'P', 'Calle 1', "
                "'Orihuela', 'ES', %s, %s) RETURNING id", (owner, guest, status)
            ).fetchone()[0]
        published_guest = prop(True, "published")
        draft_guest = prop(True, "draft")
        owner_guide = prop(False, "published")
        conn.commit()
    for f in MIGRATIONS:
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        in_flight = conn.execute(
            "INSERT INTO properties (owner_id, name, address_line1, city, country_code,"
            " guest_guide, status, guest_stage) VALUES (%s, 'P', 'Calle 1', 'Orihuela', "
            "'ES', TRUE, 'published', 'preview') RETURNING id", (owner,)).fetchone()[0]
        conn.commit()
    mig = ROOT / "db" / "migrations" / "054_guest_stage.sql"

    def snapshot():
        with psycopg.connect(scratch_db) as conn:
            return (
                {str(r[0]): r[1] for r in conn.execute(
                    "SELECT id, guest_stage FROM properties")},
                conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                             " WHERE conname = 'properties_guest_stage_check'").fetchall())

    first = snapshot()
    assert first[0] == {str(published_guest): "complete", str(draft_guest): None,
                        str(owner_guide): None, str(in_flight): "preview"}
    assert len(first[1]) == 1
    for _ in range(3):
        r = _psql(scratch_db, mig)
        assert r.returncode == 0, r.stderr[-800:]
        assert snapshot() == first
    with psycopg.connect(scratch_db) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE properties SET guest_stage = 'partial' WHERE id = %s",
                     (in_flight,))


def test_055_guest_countries_opens_es_ch_once_and_never_overwrites(scratch_db):
    """V2-106 (migration 055) : registre des pays. Rejeu complet → ES et CH `open`, une
    ligne de journal `migration` chacun. Un état changé à la main entre deux rejeux
    (ES fermé avec une note, CH SUPPRIMÉ) n'est jamais écrasé ni ressuscité ; 055
    rejouée deux fois de plus → rien ne bouge (lignes, journal, index)."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql"):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    for f in MIGRATIONS:
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"

    def snapshot():
        with psycopg.connect(scratch_db) as conn:
            return (
                conn.execute("SELECT country_code, status, note FROM guest_countries "
                             "ORDER BY 1").fetchall(),
                conn.execute("SELECT country_code, old_status, new_status, origin "
                             "FROM guest_country_events ORDER BY id").fetchall(),
                conn.execute("SELECT indexname FROM pg_indexes WHERE tablename LIKE "
                             "'guest_countr%' ORDER BY 1").fetchall())

    first = snapshot()
    assert [(r[0], r[1]) for r in first[0]] == [("CH", "open"), ("ES", "open")]
    assert first[1] == [("ES", None, "open", "migration"), ("CH", None, "open", "migration")]
    # Rejoué une seconde fois tel quel : identique.
    r = _psql(scratch_db, ROOT / "db" / "migrations" / "055_guest_countries.sql")
    assert r.returncode == 0, r.stderr[-800:]
    assert snapshot() == first

    # Changements à la main entre deux déploiements.
    with psycopg.connect(scratch_db) as conn:
        conn.execute("UPDATE guest_countries SET status = 'closed', note = 'à la main' "
                     "WHERE country_code = 'ES'")
        conn.execute("DELETE FROM guest_countries WHERE country_code = 'CH'")
        conn.commit()
    changed = snapshot()
    for _ in range(2):
        r = _psql(scratch_db, ROOT / "db" / "migrations" / "055_guest_countries.sql")
        assert r.returncode == 0, r.stderr[-800:]
        assert snapshot() == changed
    assert changed[0] == [("ES", "closed", "à la main")]


def test_056_guest_order_hold_replays_without_touching_held_orders(scratch_db):
    """V2-107 (migration 056) : état `held` d'une commande (colonne `status` SANS
    contrainte de liste — rien à élargir) et colonnes de la retenue ; série du
    coupe-circuit sur `guest_countries`. Base portant une commande dans CHAQUE état
    (dont `held`, relances en cours) et une série non nulle : le rejeu COMPLET des
    migrations passe, puis 056 rejouée deux fois de plus ne change rien."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql"):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        for st in ("pending", "paid", "generating", "done", "failed", "held"):
            conn.execute(
                "INSERT INTO guest_guide_orders (email, city, country_code, status, "
                " held_at, hold_attempts, hold_next_at, hold_reason) "
                "VALUES ('rejeu@example.invalid', 'Sion', 'CH', %s, "
                " CASE WHEN %s = 'held' THEN now() END, CASE WHEN %s = 'held' THEN 3 "
                " ELSE 0 END, CASE WHEN %s = 'held' THEN now() + interval '1 hour' END, "
                " CASE WHEN %s = 'held' THEN 'markets : x' END)", (st, st, st, st, st))
        conn.execute("INSERT INTO guest_countries (country_code, status, held_streak) "
                     "VALUES ('IE', 'open', 1)")
        conn.commit()

    def snapshot():
        with psycopg.connect(scratch_db) as conn:
            return (conn.execute(
                "SELECT status, held_at, hold_attempts, hold_next_at, hold_reason, "
                "hold_email_at, hold_exhausted_at FROM guest_guide_orders "
                "ORDER BY status").fetchall(),
                conn.execute("SELECT country_code, status, held_streak FROM "
                             "guest_countries ORDER BY 1").fetchall(),
                conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = "
                             "'guest_guide_orders' ORDER BY 1").fetchall())

    for f in MIGRATIONS:
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    first = snapshot()
    assert [r[0] for r in first[0]] == ["done", "failed", "generating", "held",
                                        "paid", "pending"]
    held = [r for r in first[0] if r[0] == "held"][0]
    assert held[2] == 3 and held[4] == "markets : x" and held[3] is not None
    assert ("IE", "open", 1) in first[1]
    assert ("idx_guest_orders_held",) in first[2]
    for _ in range(2):
        r = _psql(scratch_db, ROOT / "db" / "migrations" / "056_guest_order_hold.sql")
        assert r.returncode == 0, r.stderr[-800:]
        assert snapshot() == first


def test_057_guest_qualifications_replays_without_effect(scratch_db):
    """V2-111 (migration 057) : passages du banc de qualification, lieux d'essai, et
    `properties.qualification_id` (sans clé étrangère, comme `cloned_from`). Base portant
    un passage dans CHAQUE état, un lieu dans chaque état et une fiche marquée : le rejeu
    COMPLET des migrations passe, puis 057 rejouée deux fois de plus ne change rien."""
    for f in (ROOT / "db" / "schema.sql", ROOT / "db" / "seed.sql"):
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    with psycopg.connect(scratch_db) as conn:
        qids = []
        for st, verdict in (("running", None), ("done", "vert"), ("stopped", "non_concluant"),
                            ("failed", None), ("done", "rouge"), ("done", "orange")):
            qids.append(conn.execute(
                "INSERT INTO guest_qualifications (country_code, state, verdict, "
                " sites_source, max_cost_cts) VALUES ('ES', %s, %s, 'data', 1500) "
                "RETURNING id", (st, verdict)).fetchone()[0])
        for i, (st, prof) in enumerate((("pending", "city"), ("generating", "resort"),
                                        ("done", "village"), ("failed", "city"))):
            conn.execute(
                "INSERT INTO guest_qualification_sites (qualification_id, ord, profile, "
                " label, lat, lon, state) VALUES (%s, %s, %s, 'L', 1, 1, %s)",
                (qids[0], i + 1, prof, st))
        owner = conn.execute("SELECT id FROM owners LIMIT 1").fetchone()
        if owner is None:
            owner = conn.execute("INSERT INTO owners (email, full_name) VALUES "
                                 "('rejeu57@example.invalid', 'R') RETURNING id").fetchone()
        conn.execute("INSERT INTO properties (owner_id, name, address_line1, city, country_code, "
                     "qualification_id) VALUES (%s, 'Q', 'Rue 1', 'Sion', 'CH', %s)",
                     (owner[0], qids[1]))
        conn.commit()

    def snapshot():
        with psycopg.connect(scratch_db) as conn:
            return (conn.execute("SELECT id, state, verdict FROM guest_qualifications "
                                 "ORDER BY id").fetchall(),
                    conn.execute("SELECT qualification_id, ord, state FROM "
                                 "guest_qualification_sites ORDER BY ord").fetchall(),
                    conn.execute("SELECT qualification_id FROM properties WHERE "
                                 "qualification_id IS NOT NULL").fetchall(),
                    conn.execute("SELECT indexname FROM pg_indexes WHERE tablename IN "
                                 "('guest_qualifications', 'guest_qualification_sites', "
                                 "'properties') ORDER BY 1").fetchall(),
                    conn.execute("SELECT conname FROM pg_constraint WHERE conrelid IN "
                                 "('guest_qualifications'::regclass, "
                                 "'guest_qualification_sites'::regclass) ORDER BY 1"
                                 ).fetchall())

    for f in MIGRATIONS:
        r = _psql(scratch_db, f)
        assert r.returncode == 0, f"{f.name} : {r.stderr[-800:]}"
    first = snapshot()
    assert len(first[0]) == 6 and len(first[1]) == 4 and len(first[2]) == 1
    assert ("idx_properties_qualification",) in first[3]
    for _ in range(2):
        r = _psql(scratch_db, ROOT / "db" / "migrations" / "057_guest_qualifications.sql")
        assert r.returncode == 0, r.stderr[-800:]
        assert snapshot() == first
