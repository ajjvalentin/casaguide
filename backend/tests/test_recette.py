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
CREATE TABLE poi_reviews (id bigserial PRIMARY KEY, state text, poi_id uuid);
CREATE TABLE properties (id uuid PRIMARY KEY, country_code text, guest_guide boolean,
    city text, status text, guide_token text);
CREATE TABLE pois (id uuid PRIMARY KEY, property_id uuid, name text, category_code text,
    source text, phone text, human_fields text[] NOT NULL DEFAULT '{}',
    completion_meta jsonb, status text);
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


def _seed(dsn: str, *, judge_failed: int = 0, refresh_failed: int = 0,
          web_ahead: bool = False, web_ahead_extra: dict | None = None,
          preview: dict | None = None) -> None:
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
    if web_ahead:   # V2-100 : collectes anticipées
        steps["reputed_sorties"]["call_s"] = 58.4
        steps["activities"]["call_s"] = 40.2
        steps["web_ahead"] = {"parallel": 4, "launched": ["reputed_sorties", "activities"],
                              "waited_s": 31.6, "unconsumed": [], "duration_s": 0.3}
        steps["web_ahead"].update(web_ahead_extra or {})
    if preview is not None:    # V2-102a : livraison en deux temps
        steps["preview"] = preview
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
                for t in ("enrichment_jobs", "api_costs", "poi_reviews", "properties",
                          "pois")]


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

    # V2-104b : mémoire des pays de la recherche web, sondée la veille (36 / 213).
    wsc = tmp_path / "web_search_countries.json"
    probe_at = (NOW - dt.timedelta(days=1)).astimezone(dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    wsc.write_text(json.dumps({"v": 1, "countries": {
        **{f"A{i:02d}": {"status": "accepted", "at": probe_at, "source": "probe"}
           for i in range(36)},
        **{f"R{i:03d}": {"status": "refused", "at": probe_at, "source": "probe"}
           for i in range(213)}}}))
    env = {"CASAGUIDE_DB": db, "CASAGUIDE_BACKUP_DIR": str(bdir),
           "CASAGUIDE_WEB_SEARCH_COUNTRIES_FILE": str(wsc),
           "CASAGUIDE_OFFSITE_REMOTE": "fake:bucket",
           "CASAGUIDE_OFFSITE_STATE": str(state),
           "CASAGUIDE_WATCHDOG_HISTORY": str(tmp_path / "watchdog.jsonl"),
           "CASAGUIDE_REFRESH_STATE": str(tmp_path / "refresh.json")}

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


# ── V2-98 : heures de Madrid, dernier passage nocturne, contrôle « Contenu » ──

from zoneinfo import ZoneInfo  # noqa: E402

MADRID = ZoneInfo("Europe/Madrid")


def _madrid(d: dt.datetime) -> str:
    return d.astimezone(MADRID).strftime("%d/%m %H:%M")


def test_times_are_madrid_time_everywhere(world):
    """Le serveur est en UTC : chaque heure du rapport est dite en heure de Madrid, et
    l'en-tête le précise (une heure UTC n'apparaît nulle part)."""
    _seed(world.db)
    utc = dt.timezone.utc
    passage = (NOW - dt.timedelta(hours=3)).astimezone(utc).replace(microsecond=0)
    (world.tmp / "refresh.json").write_text(json.dumps(
        {"at": passage.isoformat(), "properties": 2, "failed": 0, "skipped": 0}))
    failed_at = (NOW - dt.timedelta(minutes=10)).astimezone(utc).replace(microsecond=0)
    world.state.write_text(json.dumps({
        "last_success": {"at": (NOW - dt.timedelta(minutes=50)).isoformat(),
                         "file": world.names[0], "size": 2048, "md5_checked": True},
        "last_attempt": {"at": failed_at.isoformat(), "ok": False, "error": "réseau"}}))
    text, _ = world.report()
    assert text.splitlines()[0] == (f"══ RECETTE Holaguia — "
                                    f"{NOW.astimezone(MADRID):%d/%m/%Y %H:%M} "
                                    "(heure de Madrid) ══")
    assert f"dernier passage {_madrid(passage)}" in text
    assert f"EN ÉCHEC ({_madrid(failed_at)})" in text
    with psycopg.connect(world.db) as c:
        last = c.execute("SELECT max(started_at) FROM enrichment_jobs "
                         "WHERE trigger = 'refresh'").fetchone()[0]
    assert f"derniers contrôles {_madrid(last)}" in text
    assert failed_at.isoformat() not in text


def test_refresh_passage_shown_even_without_property(world):
    """Un passage sans aucun logement à contrôler s'affiche (avant V2-98 : « aucun
    passage enregistré »). Trop vieux → à regarder."""
    at = (NOW - dt.timedelta(hours=5)).astimezone(dt.timezone.utc)
    (world.tmp / "refresh.json").write_text(json.dumps(
        {"at": at.isoformat(), "properties": 0, "failed": 0, "skipped": 0}))
    text, alerts = world.report()
    assert "dernier passage" in text and "0 logement(s) à contrôler" in text
    assert "aucun logement contrôlé enregistré" in text
    assert not any("revérification" in a for a in alerts)
    old = (NOW - dt.timedelta(hours=30)).astimezone(dt.timezone.utc)
    (world.tmp / "refresh.json").write_text(json.dumps(
        {"at": old.isoformat(), "properties": 0}))
    _, alerts = world.report()
    assert any("revérification : dernier passage il y a 30 h" in a for a in alerts)
    (world.tmp / "refresh.json").unlink()
    text, alerts = world.report()
    assert "dernier passage non enregistré" in text and alerts == []


def test_refresh_script_records_the_passage(tmp_path, monkeypatch):
    """`ops/refresh_pois.record_passage` écrit le passage (UTC, avec fuseau), même à
    zéro logement ; un dossier illisible ne fait pas échouer le passage."""
    import refresh_pois
    monkeypatch.setenv("CASAGUIDE_REFRESH_STATE", str(tmp_path / "x" / "refresh.json"))
    refresh_pois.record_passage(0, 0, 0)
    got = json.loads((tmp_path / "x" / "refresh.json").read_text())
    assert got["properties"] == 0 and got["at"].endswith("+00:00")
    monkeypatch.setenv("CASAGUIDE_REFRESH_STATE", "/nonexistent/dir/refresh.json")
    refresh_pois.record_passage(1, 0, 0)          # n'échoue pas


def _seed_content(dsn: str) -> None:
    owner_guide, guest_guide, draft = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn, autocommit=True) as c:
        for pid, guest, st in ((owner_guide, False, "published"),
                               (guest_guide, True, "published"),
                               (draft, False, "draft")):
            c.execute("INSERT INTO properties VALUES (%s, 'ES', %s, 'La Zenia', %s)",
                      (pid, guest, st))

        def poi(pid, name, cat, *, phone=None, human=(), meta=None, status="approved"):
            i = uuid.uuid4()
            c.execute("INSERT INTO pois VALUES (%s, %s, %s, %s, 'osm', %s, %s, %s, %s)",
                      (i, pid, name, cat, phone, list(human),
                       json.dumps(meta) if meta else None, status))
            return i
        poi(owner_guide, "Coffe del mar", "cafe", phone="+34966123456")
        poi(owner_guide, "Saisi à la main", "cafe", phone="+34966123456", human=["phone"])
        poi(owner_guide, "Farmacia Campoamor", "pharmacy", phone="+34 965 320 584")
        # V2-98b : vrais numéros refusés à tort par V2-98 — ni comptés, ni listés.
        poi(owner_guide, "Police Cantonale Vaudoise", "police", phone="+41 21 644 44 44")
        poi(owner_guide, "La Poste", "post_office", phone="0848 888 888")
        poi(owner_guide, "Museu de les Arts Escèniques", "sight",
            phone="+34932273900 x9648")
        poi(owner_guide, "Police (numéro douteux)", "police", phone="+34966123456")
        poi(owner_guide, "Museo del Mar y de la Sal", "sight",
            meta={"_name_local": "Музей моря и соли"})
        stall = poi(owner_guide, "Aceitunas, salazones y encurtidos Adelaida. puesto nº 12",
                    "market")
        poi(owner_guide, "Aguada Minimarket", "market")
        poi(owner_guide, "Plasa", "market")
        poi(guest_guide, "Aguada Minimarket", "market")             # masqué (voyageur)
        poi(draft, "Aguada Minimarket", "market")                   # guide non publié
        poi(owner_guide, "Minimarket rejeté", "market", status="rejected")
        c.execute("INSERT INTO poi_reviews (state, poi_id) VALUES ('pending', %s)", (stall,))


def test_content_check_counts_what_guests_would_see(world):
    """Contrôle « Contenu » : la passe d'affichage réelle est rejouée sur la base. Ce
    qu'elle masque (téléphone, nom local, marché d'un guide voyageur) compte « en
    base », jamais « affiché » ; un marché hors critères d'un guide de logement reste
    affiché tant que le propriétaire n'a pas de demande — sinon « en attente »."""
    _seed(world.db)
    _seed_content(world.db)
    text, alerts = world.report()
    assert "── Contenu" in text
    assert "téléphones invraisemblables affichés 0 (en base 1)" in text
    assert "ops/fix_implausible_phones.py --apply" in text
    # V2-98b : chaque numéro refusé est LISTÉ (nom, pays, numéro) — seulement lui.
    refused = [ln.strip() for ln in text.splitlines() if "téléphone refusé" in ln]
    assert refused == ["téléphone refusé : « Coffe del mar » (ES) +34966123456"]
    assert "noms locaux hors de propos affichés 0 (en base 1" in text
    assert "marchés hors critères affichés 1 — 1 en attente du propriétaire" in text
    assert alerts == ["contenu : 1 marché(s) hors critères affiché(s)"]


def test_content_check_zero_on_a_clean_base(world):
    _seed(world.db)
    text, alerts = world.report()
    for line in ("téléphones invraisemblables affichés 0 (en base 0)",
                 "noms locaux hors de propos affichés 0 (en base 0",
                 "marchés hors critères affichés 0"):
        assert line in text, line
    assert alerts == []


# ── V2-99a : heure du déploiement, retard de la copie hors site ───────────────

def test_deploy_time_is_madrid_time_both_formats():
    """`deploy.sh` écrit un ISO UTC ; l'ancien format (horloge serveur, UTC) est lu
    comme tel. Les deux sortent en heure de Madrid ; l'illisible reste tel quel."""
    utc = dt.datetime(2026, 12, 3, 12, 25, tzinfo=dt.timezone.utc)
    assert recette._deploy_at(utc.isoformat()) == "03/12 13:25"
    assert recette._deploy_at("03/12/2026 12:25") == "03/12 13:25"
    assert recette._deploy_at("n'importe quoi") == "n'importe quoi"


def test_deploy_sh_stamps_iso_utc():
    text = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    assert "date -u '+%Y-%m-%dT%H:%M:%S+00:00'" in text


def test_local_backup_newer_than_offsite_copy_is_flagged(world):
    """Sauvegarde locale fraîche (maintenant), dernière copie hors site il y a 3 h :
    la dernière sauvegarde n'est pas à l'abri → à regarder (> 1 h d'écart)."""
    _seed(world.db)
    world.state.write_text(json.dumps({
        "last_success": {"at": (NOW - dt.timedelta(hours=3)).isoformat(),
                         "file": "casaguide-ancien.dump", "size": 2048},
        "last_attempt": {"at": (NOW - dt.timedelta(hours=3)).isoformat(), "ok": True}}))
    _, alerts = world.report()
    lag = [a for a in alerts if "plus récente que la dernière copie hors site" in a]
    assert len(lag) == 1 and "(> 1 h)" in lag[0], alerts


def test_offsite_copy_within_the_hour_is_not_flagged(world):
    """Le monde sain : copie hors site 50 min avant la sauvegarde locale → rien."""
    _seed(world.db)
    _, alerts = world.report()
    assert not any("plus récente que la dernière copie hors site" in a for a in alerts)


# ── V2-99b : mémoire par lieu ────────────────────────────────────────────────

def test_place_memory_check_absent_table_is_not_an_alert(world):
    _seed(world.db)
    text, alerts = world.report()
    assert "── Mémoire par lieu" in text
    assert "table absente (migration 052 non appliquée)" in text
    assert not any("mémoire par lieu" in a.lower() for a in alerts)


def test_place_memory_check_counts_and_last_guest_guide(world):
    """Lieux par nature, « rien à dire », invalidés, traductions, âge du plus ancien,
    périmés par l'âge ou la version ; dernier guide voyageur : descriptions reprises /
    demandées, traductions de lieux reprises / envoyées. Aucune alerte."""
    _seed(world.db)
    guest = uuid.uuid4()
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("""CREATE TABLE place_memory (id uuid PRIMARY KEY, category_code text,
                         description_md text, prompt_v int, invalidated_at timestamptz,
                         described_at timestamptz)""")
        c.execute("CREATE TABLE place_memory_translations (place_id uuid, prompt_v int)")
        for cat, desc, days, v, inval in (
                ("restaurant", "A", 3, 1, False), ("restaurant", None, 30, 1, False),
                ("beach", "C", 40, 1, False), ("sight", "D", 100, 1, True),
                ("market", "E", 2, 0, False)):
            c.execute("INSERT INTO place_memory VALUES (%s, %s, %s, %s, %s, "
                      "now() - make_interval(days => %s))",
                      (uuid.uuid4(), cat, desc, v, NOW if inval else None, days))
        c.execute("INSERT INTO place_memory_translations VALUES (%s, 1), (%s, 1)",
                  (uuid.uuid4(), uuid.uuid4()))
        c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'guest', 'done', %s, NULL,"
                  " now() - interval '10 minutes', now() - interval '5 minutes')",
                  (uuid.uuid4(), guest, json.dumps({"describe_pois": {"place_memory": {
                      "asked": 4, "reused": 25, "reused_empty": 3, "written": 4}}})))
        c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'translate', 'done', %s,"
                  " NULL, now() - interval '4 minutes', now() - interval '3 minutes')",
                  (uuid.uuid4(), guest, json.dumps({"translate": {
                      "segments": {"sections": 40, "pois": 24},
                      "place_memory": {"reused": 150, "written": 24}}})))
    text, alerts = world.report()
    assert ("lieux en mémoire 5 (commerce 3, stable 2) — dont « rien à dire » 1, "
            "invalidés 1 ; traductions 2") in text
    # restaurant 30 j (> 21) périmé par l'âge ; marché v0 par la version.
    assert "plus ancien : 100 j ; périmés par l'âge 1, par la version 1" in text
    assert ("dernier guide voyageur : descriptions reprises 28 (dont « rien à dire » 3)"
            " / demandées 4, écrites 4") in text
    assert ("traductions de lieux reprises 150 / segments envoyés : lieux 24, "
            "sections 40 ; mémorisées 24") in text
    assert not any("mémoire" in a.lower() for a in alerts)


# ── V2-99c : coups de cœur traduits ──────────────────────────────────────────

def test_place_memory_check_reports_pick_translations(world):
    """Nombre de traductions de coups de cœur en mémoire ; dernier guide voyageur :
    coups de cœur repris / envoyés. Table absente → dit, jamais une alerte."""
    _seed(world.db)
    guest = uuid.uuid4()
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("""CREATE TABLE place_memory (id uuid PRIMARY KEY, category_code text,
                         description_md text, prompt_v int, invalidated_at timestamptz,
                         described_at timestamptz)""")
        c.execute("CREATE TABLE place_memory_translations (place_id uuid, prompt_v int)")
    text, alerts = world.report()
    assert "coups de cœur traduits : table absente (migration 053 non appliquée)" in text
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("CREATE TABLE editorial_pick_translations (pick_id uuid, lang text, "
                  "prompt_v int)")
        p1, p2 = uuid.uuid4(), uuid.uuid4()
        c.execute("INSERT INTO editorial_pick_translations VALUES (%s, 'en', 1), "
                  "(%s, 'es', 1), (%s, 'en', 0)", (p1, p1, p2))
        c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'guest', 'done', %s, NULL,"
                  " now() - interval '10 minutes', now() - interval '5 minutes')",
                  (uuid.uuid4(), guest, json.dumps({"describe_pois": {}})))
        c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'translate', 'done', %s,"
                  " NULL, now() - interval '4 minutes', now() - interval '3 minutes')",
                  (uuid.uuid4(), guest, json.dumps({"translate": {
                      "segments": {"sections": 0, "pois": 36, "descriptions": 36,
                                   "comments": 0},
                      "place_memory": {"reused": 144, "written": 36},
                      "pick_memory": {"reused": 264, "written": 0}}})))
    text, alerts = world.report()
    assert "coups de cœur traduits en mémoire 3 (2 picks ; ancienne version 1)" in text
    assert "coups de cœur repris 264 / envoyés 0 ; mémorisés 0" in text
    assert not any("mémoire" in a.lower() or "cœur" in a.lower() for a in alerts)


def test_guest_generation_shows_web_collect_call_and_step_times(world):
    """V2-100 : la recette dit, par collecte, la durée de l'appel (dans son fil) et le
    temps passé par le fil principal dans l'étape — ce qui reste séquentiel."""
    _seed(world.db, web_ahead=True)
    text, alerts = world.report()
    assert "collectes web : 4 à la fois, 2 lancée(s) d'avance, attente 32 s" in text
    assert ("collecte (appel / étape) : reputed_sorties 58/61 s, activities 40/12 s"
            in text)
    assert alerts == []


def test_guest_generation_shows_reorder_and_redone(world):
    """V2-101 : la recette dit quelles catégories ont été moissonnées pendant l'attente
    des adresses réputées, et signale toute collecte refaite après un 429."""
    _seed(world.db, web_ahead=True, web_ahead_extra={
        "reordered": {"applied": True, "advanced": ["hospital", "rental"],
                      "retained": [{"category": "restaurant", "reason": "sorties"},
                                   {"category": "sight",
                                    "reason": "partage avec restaurant (osm:node/1)"}]},
        "redone": [{"step": "markets", "status": 429, "ok": True, "cost_cts": 0}]})
    text, alerts = world.report()
    assert ("moisson pendant l'attente des adresses réputées : hospital, rental ; "
            "retenues : restaurant, sight") in text
    assert "collectes refaites après « trop de requêtes » : markets (429, aboutie)" in text
    assert any("1 collecte(s) web refaite(s)" in a for a in alerts)


def test_guest_generation_reorder_not_applied_and_no_redo_is_quiet(world):
    _seed(world.db, web_ahead=True, web_ahead_extra={
        "reordered": {"applied": False, "reason": "fiches existantes"}, "redone": []})
    text, alerts = world.report()
    assert "moisson pendant" not in text and "refaites" not in text
    assert alerts == []


def test_guest_generation_without_web_ahead_is_unchanged(world):
    _seed(world.db)
    text, _alerts = world.report()
    assert "collectes web" not in text and "collecte (appel" not in text


def test_guest_generation_shows_preview_then_complete(world):
    """V2-102a : « aperçu à X s, complet à Y s », et le nombre de fiches de chacun."""
    _seed(world.db, preview={"applied": True, "at_s": 96.4, "approved": 58,
                             "pending": ["restaurant", "bar", "cafe", "market"],
                             "complete_at_s": 181.2, "complete_approved": 121})
    text, alerts = world.report()
    assert ("aperçu à 96 s (58 fiche(s), 4 catégorie(s) en préparation), complet à "
            "181 s (121 fiche(s))") in text
    assert not any("aperçu" in a for a in alerts)


def test_guest_generation_preview_not_applied_and_deferred_translation(world):
    _seed(world.db, preview={"applied": False,
                             "reason": "réordre de la moisson non appliqué (fiches "
                                       "existantes)"})
    text, _alerts = world.report()
    assert "aperçu : non (réordre de la moisson non appliqué (fiches existantes))" in text
    _seed(world.db, preview={"applied": True, "at_s": 80, "approved": 40, "pending": [],
                             "translate_deferred": "appel réputé déjà fini — reportée "
                                                   "à la fin"})
    text, alerts = world.report()
    assert "traduction de l'aperçu : appel réputé déjà fini" in text
    assert any("instant du guide complet absent" in a for a in alerts)


def test_guest_generation_preview_instants_and_zone_gap(world):
    """V2-102a2 : instants de la passe de l'aperçu, catégories passées après, et une
    ligne (sans alerte) quand le signal du juge a changé entre l'aperçu et la fin."""
    _seed(world.db, preview={"applied": True, "at_s": 78.2, "approved": 90,
                             "pending": ["laundry", "rental"], "started_s": 31.4,
                             "area_facts_s": 0.2, "describe_s": 20.6, "judge_s": 14.1,
                             "translate_s": 8.9, "reputed_done_s": None,
                             "service_rules_after": ["laundry", "rental", "taxi"],
                             "zone_hint": "semi-rurale (commerces du quotidien à ~7 min)",
                             "zone_hint_complete": "urbaine ou périurbaine (commerces "
                                                   "du quotidien à ~4 min)",
                             "zone_hint_changed": True,
                             "complete_at_s": 190.0, "complete_approved": 139})
    text, alerts = world.report()
    assert ("passe de l'aperçu commencée à 31 s (faits 0 s, descriptions 21 s, juge "
            "14 s, traduction 9 s) ; adresses réputées encore en cours à la publication"
            " ; après l'aperçu : laundry, rental, taxi") in text
    assert ("signal du juge : « semi-rurale (commerces du quotidien à ~7 min) » à "
            "l'aperçu, « urbaine ou périurbaine (commerces du quotidien à ~4 min) » au "
            "guide complet") in text
    assert not any("aperçu" in a or "signal" in a for a in alerts)
    _seed(world.db, preview={"applied": True, "at_s": 80, "approved": 40, "pending": [],
                             "started_s": 50, "reputed_done_s": 75.6,
                             "zone_hint": "x", "zone_hint_complete": "x",
                             "zone_hint_changed": False, "complete_at_s": 120,
                             "complete_approved": 50})
    text, _alerts = world.report()
    assert "passe de l'aperçu commencée à 50 s ; adresses réputées rendues à 76 s" in text
    assert "signal du juge" not in text


def test_guest_generation_without_preview_is_unchanged(world):
    _seed(world.db)
    text, _alerts = world.report()
    # V2-102a3 : la ligne « commit » porte le titre du dernier commit du dépôt, qui peut
    # contenir le mot « aperçu » — elle n'est pas une ligne de la génération voyageur.
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("commit ")]
    assert any("commit " in ln for ln in text.splitlines())      # la ligne existe bien
    assert not any("aperçu" in ln for ln in lines)


# ── V2-104 : collectes web en échec ──────────────────────────────────────────

def _seed_web_failures(dsn: str, steps: dict, *, cc="IE", token="7fc8b72b00aa",
                       age="2 hours") -> None:
    pid = uuid.uuid4()
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO properties VALUES (%s, %s, TRUE, 'Grangegorman', "
                  "'published', %s)", (pid, cc, token))
        c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, 'guest', 'done', %s, NULL,"
                  f" now() - interval '{age}', now() - interval '{age}')",
                  (uuid.uuid4(), pid, json.dumps(steps)))


def test_web_failures_listed_under_a_regarder(world):
    """Le guide de Dublin (journal d'AVANT V2-104 : pas de `web_failures`, la règle lit
    les étapes) et un guide au journal V2-104 rejoignent « À REGARDER »."""
    _seed(world.db)
    refused = "Error code: 400 - … Country code IE is not supported."
    _seed_web_failures(world.db, {"reputed_sorties": {"ok": False, "error": refused},
                                  "markets": {"ok": False, "error": refused},
                                  "area_facts": {"ok": True}})
    _seed_web_failures(world.db, {"web_failures": {"count": 1, "failures": [
        {"step": "markets", "reason": "boom"}]}},
                       cc="ES", token="abcdef0123456")
    _seed_web_failures(world.db, {"markets": {"ok": False, "error": "x"}},
                       cc="FR", token="0ld0ld0ld0ld", age="9 days")   # hors fenêtre
    text, alerts = world.report()
    block = _block(text)
    assert ("7fc8b72b — Grangegorman, IE — 2 collecte(s) perdue(s)" in block
            and "pays IE refusé par la recherche web" in block)
    assert "abcdef01 — Grangegorman, ES — 1 collecte(s) perdue(s)" in block
    assert "0ld0ld0l" not in text
    assert sum("collectes web perdues" in a for a in alerts) == 2


def test_web_failures_quiet_when_all_went_well(world):
    _seed(world.db)
    _seed_web_failures(world.db, {"web_failures": {"count": 0, "failures": []},
                                  "markets": {"ok": True}})
    text, alerts = world.report()
    assert "── Collectes web en échec (7 jours)\n  aucune sur 1 guide(s) voyageur" in text
    assert alerts == []


# ── V2-104b : dernière GÉNÉRATION ; ligne de la mémoire des pays ─────────────

def test_web_failures_seen_through_a_later_translation_job(world):
    """Constat du 6/12 : la traduction crée un job PLUS RÉCENT sans étape de collecte ;
    la section ne doit pas s'y arrêter (guide de Dublin, neuf collectes perdues)."""
    _seed(world.db)
    refused = "Error code: 400 - … Country code IE is not supported."
    _seed_web_failures(world.db, {"markets": {"ok": False, "error": refused}})
    with psycopg.connect(world.db, autocommit=True) as c:
        pid = c.execute("SELECT id FROM properties WHERE guide_token = '7fc8b72b00aa'"
                        ).fetchone()[0]
        for trig in ("translate", "clone", "refresh", "backfill"):
            c.execute("INSERT INTO enrichment_jobs VALUES (%s, %s, %s, 'done', '{}', "
                      "NULL, now() - interval '1 hour', now())", (uuid.uuid4(), pid, trig))
    text, alerts = world.report()
    assert "7fc8b72b — Grangegorman, IE — 1 collecte(s) perdue(s)" in _block(text)
    assert sum("collectes web perdues" in a for a in alerts) == 1


def test_web_search_countries_line(world):
    _seed(world.db)
    text, alerts = world.report()
    assert ("pays de la recherche web : 36 accepté(s), 213 refusé(s) — dernier sondage "
            in text) and "(1 j)" in text
    assert not any("sondage" in a or "sondés" in a for a in alerts)
    # sondage de plus de 30 jours : rappel
    path = Path(world.env["CASAGUIDE_WEB_SEARCH_COUNTRIES_FILE"])
    old = (NOW - dt.timedelta(days=45)).astimezone(dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps({"v": 1, "countries": {
        "FR": {"status": "accepted", "at": old, "source": "probe"},
        "IE": {"status": "refused", "at": old, "source": "probe"}}}))
    text, alerts = world.report()
    assert "1 accepté(s), 1 refusé(s)" in text and "(45 j) — plus de 30 j" in text
    assert any("sondage des pays de la recherche web vieux de 45 j" in a for a in alerts)
    # jamais sondé
    path.unlink()
    text, alerts = world.report()
    assert "0 accepté(s), 0 refusé(s) — aucun sondage" in text
    assert any("jamais sondés" in a for a in alerts)


# ── V2-106 : pays du guide voyageur ──────────────────────────────────────────

def _countries_tables(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("""CREATE TABLE guest_countries (country_code char(2) PRIMARY KEY,
                         status text, note text, updated_at timestamptz DEFAULT now())""")
        c.execute("""CREATE TABLE guest_country_requests (id bigserial PRIMARY KEY,
                         country_code char(2), place text, email text, lang text, ip text,
                         created_at timestamptz DEFAULT now())""")


def test_guest_countries_check_open_validating_and_top_requests(world):
    """Ouverts, en validation (jamais les fermés), demandes des 30 derniers jours par
    pays — les cinq premiers, une demande plus vieille ignorée. Aucune alerte."""
    _seed(world.db)
    _countries_tables(world.db)
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("INSERT INTO guest_countries (country_code, status) VALUES "
                  "('ES','open'), ('CH','open'), ('IE','validating'), ('GR','closed')")
        for cc, n in (("IE", 4), ("GR", 3), ("FR", 2), ("IT", 2), ("PT", 1), ("DE", 1)):
            for i in range(n):
                c.execute("INSERT INTO guest_country_requests (country_code, email) "
                          "VALUES (%s, %s)", (cc, f"{cc}{i}@x.test"))
        c.execute("INSERT INTO guest_country_requests (country_code, email, created_at) "
                  "VALUES ('JP', 'old@x.test', now() - interval '40 days')")
    text, alerts = world.report()
    assert "── Pays du guide voyageur" in text
    assert "ouverts        CH, ES" in text
    assert "en validation  IE" in text
    assert "demandes 30 j    IE 4, GR 3, FR 2, IT 2, DE 1" in text
    assert "JP" not in text.split("── Pays du guide voyageur", 1)[1].split("──", 1)[0]
    assert not any("pays du guide voyageur" in a for a in alerts)


def test_guest_countries_check_alerts_when_nothing_is_open(world):
    _seed(world.db)
    _countries_tables(world.db)
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("INSERT INTO guest_countries (country_code, status) VALUES "
                  "('ES','closed'), ('IE','validating')")
    text, alerts = world.report()
    assert "ouverts        AUCUN" in text
    assert "demandes 30 j    aucune" in text
    assert any("AUCUN pays ouvert" in a for a in alerts)
    assert "AUCUN pays ouvert" in _block(text)


def test_guest_countries_check_absent_table_is_said(world):
    _seed(world.db)
    text, alerts = world.report()
    assert "table absente (migration 055 non appliquée)" in text


# ── V2-107 : commandes retenues, coupe-circuit ───────────────────────────────

def _held_tables(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("""CREATE TABLE guest_guide_orders (id uuid PRIMARY KEY, status text,
                         property_id uuid, country_code text, city text,
                         held_at timestamptz, hold_attempts int DEFAULT 0,
                         hold_next_at timestamptz, hold_reason text)""")


def test_held_orders_listed_under_a_regarder(world):
    """Chaque commande retenue : jeton court, pays, âge, essais, prochaine relance (ou
    « main à l'exploitant » après le dernier essai) — dans « À REGARDER ». Une
    commande livrée n'y est pas."""
    _seed(world.db)
    _held_tables(world.db)
    p1, p2 = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("INSERT INTO properties VALUES (%s, 'IE', TRUE, 'Grangegorman', "
                  "'published', '7fc8b72b00aa')", (p1,))
        c.execute("INSERT INTO properties VALUES (%s, 'ES', TRUE, 'Valencia', "
                  "'published', 'abcdef012345')", (p2,))
        c.execute("INSERT INTO guest_guide_orders VALUES (%s, 'held', %s, 'IE', "
                  "'Grangegorman', now() - interval '3 hours', 2, "
                  "'2026-12-06 20:40+00', 'markets : refus')", (uuid.uuid4(), p1))
        c.execute("INSERT INTO guest_guide_orders VALUES (%s, 'held', %s, 'ES', "
                  "'Valencia', now() - interval '2 days', 6, NULL, NULL)",
                  (uuid.uuid4(), p2))
        c.execute("INSERT INTO guest_guide_orders VALUES (%s, 'done', %s, 'IE', "
                  "'Grangegorman', NULL, 1, NULL, NULL)", (uuid.uuid4(), p1))
    text, alerts = world.report()
    sec = text.split("── Commandes retenues (guide voyageur)", 1)[1].split("\n──", 1)[0]
    assert "7fc8b72b — Grangegorman, IE — retenue depuis" in sec
    assert "2 relance(s), prochaine :" in sec and "markets : refus" in sec
    assert "abcdef01 — Valencia, ES" in sec and "6 relance(s)" in sec
    assert "aucune — main à l'exploitant" in sec
    assert "web_failures.py --rerun" in sec
    held = [a for a in alerts if a.startswith("commande retenue")]
    assert len(held) == 2
    assert "commande retenue : 7fc8b72b" in _block(text)


def test_held_orders_none_and_missing_migration(world):
    _seed(world.db)
    text, alerts = world.report()
    assert "colonnes absentes (migration 056 non appliquée)" in text
    _held_tables(world.db)
    text, alerts = world.report()
    sec = text.split("── Commandes retenues (guide voyageur)", 1)[1].split("\n──", 1)[0]
    assert "aucune" in sec
    assert not any(a.startswith("commande retenue") for a in alerts)


def test_breaker_closed_country_listed_and_alerted(world):
    """Pays passé en validation par le coupe-circuit (dernier événement) : listé et
    rejoint « À REGARDER » avec la commande de réouverture. Un pays mis en validation À
    LA MAIN, ou rouvert depuis, n'y est pas."""
    _seed(world.db)
    _countries_tables(world.db)
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("""CREATE TABLE guest_country_events (id bigserial PRIMARY KEY,
                         country_code char(2), old_status text, new_status text,
                         origin text, reason text, at timestamptz DEFAULT now())""")
        c.execute("INSERT INTO guest_countries (country_code, status) VALUES "
                  "('IE','validating'), ('ES','open'), ('PT','validating')")
        c.execute("INSERT INTO guest_country_events (country_code, old_status, new_status,"
                  " origin, reason, at) VALUES "
                  "('IE','open','validating','coupe-circuit','coupe-circuit : 2 guide(s)',"
                  " now() - interval '1 hour'),"
                  "('ES','open','validating','coupe-circuit','x', now() - interval '2 days'),"
                  "('ES','validating','open','ops','rouvert', now() - interval '1 day'),"
                  "('PT','open','validating','ops','à la main', now())")
    text, alerts = world.report()
    cut = [a for a in alerts if a.startswith("coupe-circuit")]
    assert len(cut) == 1 and cut[0].startswith("coupe-circuit : IE fermé par le "
                                               "coupe-circuit")
    assert "ops/guest_countries.py --open IE --run" in cut[0]
    assert "IE fermé par le coupe-circuit" in text
    assert "ES fermé" not in text and "PT fermé" not in text


# ── V2-111 : qualification des pays ──────────────────────────────────────────

def _qualif_tables(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("""CREATE TABLE guest_qualifications (id uuid PRIMARY KEY,
                         country_code text, started_at timestamptz DEFAULT now(),
                         finished_at timestamptz, state text, verdict text,
                         cost_cts numeric)""")


def test_qualifications_last_run_per_country_red_open_is_alerted(world):
    """Dernier passage TERMINÉ par pays (date, verdict, coût) ; À REGARDER seulement si
    un pays OUVERT a un dernier verdict rouge. Un rouge plus ancien suivi d'un vert ne
    compte pas ; un pays fermé rouge n'alerte pas ; un passage en cours est signalé."""
    _seed(world.db)
    _countries_tables(world.db)
    _qualif_tables(world.db)
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("INSERT INTO guest_countries (country_code, status) VALUES "
                  "('ES','open'), ('CH','open'), ('IE','closed')")
        for cc, ago, state, verdict, cost in (
                ("ES", "3 days", "done", "vert", 900), ("ES", "1 day", "done", "rouge", 950),
                ("CH", "5 days", "done", "rouge", 800), ("CH", "2 days", "done", "orange", 700),
                ("IE", "1 day", "done", "rouge", 1000),
                ("FR", "1 day", "stopped", "non_concluant", 1500)):
            c.execute("INSERT INTO guest_qualifications (id, country_code, finished_at, "
                      f"state, verdict, cost_cts) VALUES (%s, %s, now() - interval '{ago}',"
                      " %s, %s, %s)", (uuid.uuid4(), cc, state, verdict, cost))
        c.execute("INSERT INTO guest_qualifications (id, country_code, state) VALUES "
                  "(%s, 'IT', 'running')", (uuid.uuid4(),))
    text, alerts = world.report()
    sec = text.split("── Qualification des pays", 1)[1].split("\n──", 1)[0]
    assert "ES — " in sec and "verdict ROUGE, 950.00 ct — pays OUVERT" in sec
    assert "CH — " in sec and "verdict ORANGE, 700.00 ct — pays OUVERT" in sec
    assert "verdict ROUGE, 1000.00 ct" in sec and "IE — " in sec
    assert "verdict NON CONCLUANT, 1500.00 ct (arrêté par le plafond)" in sec
    assert "IT — passage en cours ou interrompu" in sec
    q = [a for a in alerts if a.startswith("qualification")]
    assert len(q) == 1 and "ES est OUVERT" in q[0]
    assert "qualification : ES" in _block(text)


def test_qualifications_none_and_missing_migration(world):
    _seed(world.db)
    text, _a = world.report()
    assert "table absente (migration 057 non appliquée)" in text
    _qualif_tables(world.db)
    text, alerts = world.report()
    assert "aucun passage terminé" in text
    assert not any(a.startswith("qualification") for a in alerts)


def test_web_failures_of_a_qualification_guide_labelled_not_alerted(world):
    """Une collecte perdue sur un guide de QUALIFICATION (hors vente) : listée avec
    l'étiquette [qualification], hors « À REGARDER » — aucun client ne l'a reçu."""
    _seed(world.db)
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("ALTER TABLE properties ADD COLUMN qualification_id uuid")
    _seed_web_failures(world.db, {"markets": {"ok": False, "error": "x"}},
                       cc="CH", token="9a9a9a9a9a9a")
    with psycopg.connect(world.db, autocommit=True) as c:
        c.execute("UPDATE properties SET qualification_id = %s WHERE guide_token = "
                  "'9a9a9a9a9a9a'", (uuid.uuid4(),))
    _seed_web_failures(world.db, {"markets": {"ok": False, "error": "y"}},
                       cc="ES", token="5b5b5b5b5b5b")
    text, alerts = world.report()
    assert "[qualification] 9a9a9a9a — Grangegorman, CH" in text
    assert "9a9a9a9a" not in _block(text)
    assert "5b5b5b5b — Grangegorman, ES" in _block(text)
    assert sum("collectes web perdues" in a for a in alerts) == 1
