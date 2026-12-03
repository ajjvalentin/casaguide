"""Recette en une commande (OPS-8) — sortie complète sur une base de TEST, bloc
« À REGARDER » juste dans les cas anormaux simulés, lecture seule prouvée.

Système (systemctl, /health, disque, /proc) injecté ; base = base jetable avec les
seules tables lues par la recette.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections import namedtuple
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
import recette  # noqa: E402

from tests.ops_fakes import make_backup  # noqa: E402

BASE = os.environ.get("CASAGUIDE_DB", "postgresql://localhost/casaguide")
ADMIN = make_conninfo(BASE, dbname="postgres")
NOW = dt.datetime.now().astimezone()
Usage = namedtuple("Usage", "total used free")

SCHEMA = """
CREATE TABLE enrichment_jobs (id uuid PRIMARY KEY, property_id uuid, trigger text,
    status text, steps jsonb NOT NULL DEFAULT '{}', error text,
    started_at timestamptz, finished_at timestamptz);
CREATE TABLE api_costs (id bigserial PRIMARY KEY, job_id uuid, cost_cts numeric);
CREATE TABLE poi_reviews (id bigserial PRIMARY KEY, state text);
"""


@pytest.fixture
def db():
    name = f"casaguide_recette_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    dsn = make_conninfo(BASE, dbname=name)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA)
    try:
        yield dsn
    finally:
        with psycopg.connect(ADMIN, autocommit=True) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _seed(dsn: str, *, judge_failed: int = 0, refresh_failed: int = 0) -> None:
    guest = uuid.uuid4()
    steps = {
        "timing": {"total_s": 412.5},
        "overpass": {"duration_s": 3.1},
        "harvest": {"duration_s": 95.0},
        "reputed_sorties": {"duration_s": 61.2, "source": "fresh", "why": "absent"},
        "area_facts": {"duration_s": 1.0, "source": "memory", "age_days": 3},
        "activities": {"duration_s": 12.4, "source": "fresh", "why": "stale"},
        "judge": {"duration_s": 40.0, "batches": 6, "failed_batches": judge_failed,
                  "approved_by_default": 8 * judge_failed},
    }
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'guest', 'done', %s, NULL,"
                  " now() - interval '2 hours', now() - interval '1 hour')",
                  (guest, uuid.uuid4(), json.dumps(steps)))
        c.execute("INSERT INTO api_costs (job_id, cost_cts) VALUES (%s, 41.255), (%s, 12)",
                  (guest, guest))
        for i in range(3):
            st = "failed" if i < refresh_failed else "done"
            c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'refresh', %s, %s,"
                      " NULL, now() - interval '5 hours', now() - interval '5 hours')",
                      (uuid.uuid4(), uuid.uuid4(), st,
                       json.dumps({"refresh": {"modified": i + 1}})))
        # Un vieux passage (une autre nuit) : hors du dernier lot.
        c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'refresh', 'failed', %s,"
                  " NULL, now() - interval '3 days', NULL)",
                  (uuid.uuid4(), uuid.uuid4(), json.dumps({"refresh": {"modified": 99}})))
        c.execute("INSERT INTO poi_reviews (state) VALUES ('pending'), ('pending'),"
                  " ('dismissed')")


def _snapshot(dsn: str) -> list:
    with psycopg.connect(dsn) as c:
        return [c.execute(f"SELECT md5(string_agg(t::text, '|' ORDER BY t::text)) "
                          f"FROM {t} t").fetchone()[0]
                for t in ("enrichment_jobs", "api_costs", "poi_reviews")]


@pytest.fixture
def world(tmp_path, db):
    """Serveur sain simulé : services actifs, /health 200 à la version du dépôt,
    sauvegardes fraîches, copie hors site fraîche, disque 40 %, mémoire 50 %."""
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "uptime").write_text("90061.2 1000.0\n")
    (proc / "meminfo").write_text("MemTotal: 4000000 kB\nMemFree: 100 kB\n"
                                  "MemAvailable: 2000000 kB\n")
    bdir = tmp_path / "backups"
    stamp = (NOW - dt.timedelta(hours=1)).strftime("%Y%m%d-%H%M%S")
    names = make_backup(bdir, stamp)
    state = tmp_path / "offsite.json"
    state.write_text(json.dumps({
        "last_success": {"at": (NOW - dt.timedelta(minutes=50)).isoformat(),
                         "file": names[0], "size": 2048, "md5_checked": True},
        "last_attempt": {"at": NOW.isoformat(), "ok": True}}))
    services = {u: "active" for u in ("casaguide", "caddy", "postgresql",
                                      "casaguide-backup.timer",
                                      "casaguide-watchdog.timer")}
    health = {"code": 200, "version": head}
    disk = {"pct": 40}

    def run(cmd):
        if cmd[:2] == ["systemctl", "is-active"]:
            st = services[cmd[2]]
            return (0 if st == "active" else 3), st
        return recette._run(cmd)

    def http_get(url):
        assert url.startswith("http://127.0.0.1:")
        return health["code"], json.dumps({"status": "ok", "version": health["version"]})

    def disk_usage(_p):
        return Usage(100 * 2**30, disk["pct"] * 2**30, (100 - disk["pct"]) * 2**30)

    env = {"CASAGUIDE_DB": db, "CASAGUIDE_BACKUP_DIR": str(bdir),
           "CASAGUIDE_OFFSITE_REMOTE": "fake:bucket",
           "CASAGUIDE_OFFSITE_STATE": str(state),
           "CASAGUIDE_WATCHDOG_HISTORY": str(tmp_path / "watchdog.jsonl")}

    class W:
        pass
    w = W()
    w.db, w.tmp, w.env, w.services, w.health, w.disk = db, tmp_path, env, services, \
        health, disk
    w.bdir, w.state, w.names = bdir, state, names

    def ctx():
        return recette.Context(app_dir=ROOT, env=dict(w.env), now=NOW, run=run,
                               http_get=http_get, proc_dir=proc, disk_usage=disk_usage)
    w.ctx = ctx

    def report():
        c = ctx()
        try:
            return recette.report(c)
        finally:
            c.close()
    w.report = report
    return w


def _block(text: str) -> str:
    return text.split("── À REGARDER", 1)[1]


def test_full_report_on_a_healthy_server(world):
    _seed(world.db)
    text, alerts = world.report()
    for needle in ("── Version", "commit", "migrations", "jouées",
                   "casaguide active", "caddy active", "postgresql active",
                   "/health    200", "démarré il y a 25 h 01",
                   "disque     40 % utilisé", "mémoire    50 % utilisée",
                   world.names[0], "MD5 vérifié",
                   "3 logement(s), 6 modification(s), 2 demande(s) ouverte(s)",
                   "6.9 min", "53.26 ct",
                   "étapes > 5 s : harvest 95 s, reputed_sorties 61 s, judge 40 s, "
                   "activities 12 s",
                   "collecte fraîche : activities (stale), reputed_sorties (absent)",
                   "juge : 6 lot(s), 0 en échec",
                   "historique absent"):
        assert needle in text, needle
    assert alerts == []
    assert "rien à signaler" in _block(text)
    n_mig = len(list((ROOT / "db" / "migrations").glob("*.sql")))
    assert f"migrations {n_mig} jouées" in text


def test_alert_block_lists_only_what_is_abnormal(world):
    _seed(world.db, judge_failed=2, refresh_failed=1)
    world.services["caddy"] = "inactive"
    world.health["code"] = 503
    world.disk["pct"] = 85
    old = NOW.timestamp() - 30 * 3600 - 60
    for n in world.names:
        os.utime(world.bdir / n, (old, old))
    world.env.pop("CASAGUIDE_OFFSITE_REMOTE")
    (world.tmp / "watchdog.jsonl").write_text(json.dumps(
        {"at": time.time() - 86400, "service": "casaguide", "reason": "3 échecs"}) + "\n")
    text, alerts = world.report()
    block = _block(text)
    for needle in ("service caddy : inactive", "/health : 503", "disque à 85 %",
                   "sauvegarde locale vieille de 30 h", "copie hors site non configurée",
                   "juge : 2 lot(s) en échec", "revérification : 1 logement(s) en échec",
                   "watchdog : 1 redémarrage(s) automatique(s)"):
        assert needle in block, needle
    assert "rien à signaler" not in block
    # Ce qui est normal ne s'y trouve pas.
    for normal in ("casaguide :", "postgresql", "mémoire"):
        assert normal not in block, normal
    assert len(alerts) == 8


def test_offsite_stale_or_failed_or_missing(world):
    _seed(world.db)
    world.state.write_text(json.dumps({
        "last_success": {"at": (NOW - dt.timedelta(hours=30)).isoformat(),
                         "file": "casaguide-x.dump", "size": 10},
        "last_attempt": {"at": NOW.isoformat(), "ok": False, "kind": "quota",
                         "error": "copie : quota de l'espace distant atteint"}}))
    _, alerts = world.report()
    assert any("copie hors site vieille de 30 h" in a for a in alerts)
    assert any("en échec : copie : quota" in a for a in alerts)
    world.state.unlink()
    _, alerts = world.report()
    assert "copie hors site absente" in alerts


def test_health_version_mismatch_is_flagged(world):
    _seed(world.db)
    world.health["version"] = "0000000"
    _, alerts = world.report()
    assert any("sert la version 0000000" in a for a in alerts)


def test_a_broken_check_does_not_stop_the_others(world):
    _seed(world.db)

    def boom(_ctx):
        raise RuntimeError("x")
    c = world.ctx()
    try:
        text, alerts = recette.report(c, checks=[("Cassée", boom)] + recette.CHECKS)
    finally:
        c.close()
    assert "indisponible (RuntimeError)" in text and "── Watchdog" in text
    assert alerts == ["cassée : vérification indisponible (RuntimeError)"]


def test_read_only_no_write_anywhere(world):
    """Aucune écriture : la base est en transaction READ ONLY (une écriture lève) ;
    tables et fichiers identiques avant/après."""
    _seed(world.db)
    before_db = _snapshot(world.db)
    files = {p: (p.stat().st_mtime_ns, p.stat().st_size)
             for p in world.tmp.rglob("*") if p.is_file()}
    world.report()
    assert _snapshot(world.db) == before_db
    assert {p: (p.stat().st_mtime_ns, p.stat().st_size)
            for p in world.tmp.rglob("*") if p.is_file()} == files
    c = world.ctx()
    try:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.db.execute("INSERT INTO poi_reviews (state) VALUES ('pending')")
    finally:
        c.close()


def test_report_never_shows_secrets(world, tmp_path):
    _seed(world.db)
    world.env["CASAGUIDE_SMTP_PASSWORD"] = "pw-SENTINEL-123"
    world.env["CASAGUIDE_OFFSITE_RCLONE_CONFIG"] = str(tmp_path / "rclone.conf")
    (tmp_path / "rclone.conf").write_text("key = SWIFT-SENTINEL\n")
    text, _ = world.report()
    assert "SENTINEL" not in text and world.db not in text


def test_recette_sh_runs_end_to_end(world):
    """Le lanceur réel, sur la base de test : rapport complet, rapide, code 0/1."""
    _seed(world.db)
    env = {**os.environ, **world.env, "CASAGUIDE_PYTHON": sys.executable}
    t0 = time.monotonic()
    r = subprocess.run(["bash", str(ROOT / "ops" / "recette.sh")], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode in (0, 1), r.stderr
    assert "══ RECETTE Holaguia" in r.stdout and "── À REGARDER" in r.stdout
    assert "Dernière génération de guide voyageur" in r.stdout
    assert time.monotonic() - t0 < 30
    assert os.access(ROOT / "ops" / "recette.sh", os.X_OK)
