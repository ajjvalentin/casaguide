"""Restauration depuis la copie HORS SITE (OPS-8) — rapatriement puis restauration
dans une base TEMPORAIRE, sans toucher à aucune base existante.

Le vrai `ops/casaguide-restore.sh` est lancé en mode local
(`CASAGUIDE_RESTORE_LOCAL=1` : mêmes étapes, sous l'utilisateur courant, sans root ni
runuser) avec le faux rclone. La « production » est une base jetable désignée par
`CASAGUIDE_PROD_DB_NAME` : la vraie base de développement n'est jamais une cible.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from tests.ops_fakes import write_fake_rclone

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "casaguide-restore.sh"
BASE = os.environ.get("CASAGUIDE_DB", "postgresql://localhost/casaguide")
ADMIN = make_conninfo(BASE, dbname="postgres")
TABLES = ("section_templates", "poi_categories", "plans", "properties", "owners")

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("psql", "pg_dump", "pg_restore")),
    reason="outils PostgreSQL absents")


def _pg_path() -> str:
    """PATH dont les outils client (pg_dump/pg_restore) sont de la version MAJEURE du
    serveur : pg_dump refuse un serveur plus récent que lui (poste de dév à plusieurs
    PostgreSQL Homebrew). Introuvable → test sauté plutôt que faux rouge."""
    with psycopg.connect(ADMIN) as c:
        major = c.info.server_version // 10000
    for d in (f"/opt/homebrew/opt/postgresql@{major}/bin",
              f"/usr/local/opt/postgresql@{major}/bin", f"/usr/lib/postgresql/{major}/bin"):
        if Path(d, "pg_dump").exists():
            return f"{d}:{os.environ.get('PATH', '')}"
    out = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True).stdout
    if f" {major}." not in out:
        pytest.skip(f"pg_dump de version {major} introuvable")
    return os.environ.get("PATH", "")


def _databases() -> set[str]:
    with psycopg.connect(ADMIN, autocommit=True) as c:
        return {r[0] for r in c.execute("SELECT datname FROM pg_database")}


def _drop(name: str) -> None:
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def world(tmp_path):
    """Base source jetable (les 5 tables que la restauration recompte) → dump posé
    dans le faux distant. Nettoie toute base créée par le test."""
    path = _pg_path()             # avant toute création : un saut ne laisse rien
    src = f"casaguide_ops8_src_{uuid.uuid4().hex[:8]}"
    created = [src]
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{src}"')
    with psycopg.connect(make_conninfo(BASE, dbname=src), autocommit=True) as c:
        for i, t in enumerate(TABLES, start=1):
            c.execute(f"CREATE TABLE {t} (id int)")
            c.execute(f"INSERT INTO {t} SELECT generate_series(1, {i})")
    remote = tmp_path / "remote" / "bucket"
    remote.mkdir(parents=True)
    dump_name = "casaguide-20261203-033000.dump"
    subprocess.run(["pg_dump", make_conninfo(BASE, dbname=src), "-Fc", "-f",
                    str(remote / dump_name)], check=True, env={**os.environ, "PATH": path})
    rclone = write_fake_rclone(tmp_path / "bin")
    conf = tmp_path / "rclone.conf"
    conf.write_text("[fake]\ntype = swift\n", encoding="utf-8")
    env = {**os.environ, "PATH": path,
           "CASAGUIDE_RESTORE_LOCAL": "1", "CASAGUIDE_PYTHON": sys.executable,
           "CASAGUIDE_OFFSITE_REMOTE": "fake:bucket",
           "CASAGUIDE_OFFSITE_RCLONE_CONFIG": str(conf),
           "CASAGUIDE_RCLONE_BIN": str(rclone),
           "CASAGUIDE_BACKUP_DIR": str(tmp_path / "backups"),
           "FAKE_RCLONE_ROOT": str(tmp_path / "remote"),
           "CASAGUIDE_PROD_DB_NAME": src}       # la « production » est jetable

    class W:
        pass
    w = W()
    w.src, w.dump, w.env, w.tmp, w.created = src, dump_name, env, tmp_path, created
    w.run = lambda *a, stdin="": subprocess.run(
        ["bash", str(SCRIPT), *a], env=env, input=stdin, capture_output=True,
        text=True, timeout=120)
    yield w
    for name in created:
        _drop(name)


def _counts(db: str) -> dict[str, int]:
    with psycopg.connect(make_conninfo(BASE, dbname=db)) as c:
        return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


def test_remote_list(world):
    r = world.run("--remote-list")
    assert r.returncode == 0, r.stderr
    assert world.dump in r.stdout


def test_fetch_then_restore_into_a_temporary_database(world):
    before = _databases()
    src_counts = _counts(world.src)
    target = f"casaguide_restore_t{uuid.uuid4().hex[:8]}"
    world.created.append(target)
    r = world.run("--remote-fetch", world.dump, target, "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "rapatrié et vérifié" in r.stdout
    assert (world.tmp / "backups" / world.dump).is_file()      # rapatrié en local
    assert "properties=4" in r.stdout and "owners=5" in r.stdout
    assert _counts(target) == src_counts
    after = _databases()
    assert after - before == {target}                          # une base NEUVE
    assert before <= after                                     # aucune disparue
    assert _counts(world.src) == src_counts                    # source intacte


def test_existing_database_is_never_touched_without_replace(world):
    victim = f"casaguide_existing_{uuid.uuid4().hex[:8]}"
    world.created.append(victim)
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{victim}"')
    with psycopg.connect(make_conninfo(BASE, dbname=victim), autocommit=True) as c:
        c.execute("CREATE TABLE marqueur (v text)")
        c.execute("INSERT INTO marqueur VALUES ('intact')")
    r = world.run("--remote-fetch", world.dump, victim, "--yes")
    assert r.returncode == 1 and "existe déjà" in r.stderr
    with psycopg.connect(make_conninfo(BASE, dbname=victim)) as c:
        assert c.execute("SELECT v FROM marqueur").fetchone()[0] == "intact"


def test_production_needs_replace_and_typed_oui(world):
    src_counts = _counts(world.src)
    r = world.run("--remote-fetch", world.dump, world.src, "--yes")
    assert r.returncode == 1 and "PRODUCTION" in r.stderr
    # --replace mais pas « OUI » au clavier (et --yes ne suffit pas) → annulé.
    r = world.run("--remote-fetch", world.dump, world.src, "--replace", "--yes",
                  stdin="oui\n")
    assert r.returncode == 1 and "Annulé" in r.stdout
    assert _counts(world.src) == src_counts


def test_no_restore_without_explicit_confirmation(world):
    target = f"casaguide_restore_t{uuid.uuid4().hex[:8]}"
    world.created.append(target)
    before = _databases()
    r = world.run("--remote-fetch", world.dump, target, stdin="\n")
    assert r.returncode == 1 and "Annulé" in r.stdout
    assert _databases() == before


def test_bad_names_are_refused(world):
    assert world.run("--remote-fetch", "../etc/passwd").returncode == 2
    assert world.run(str(world.tmp / "x.dump"), "Robert'); DROP").returncode == 2
