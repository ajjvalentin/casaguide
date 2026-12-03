"""Copie HORS SITE des sauvegardes (OPS-8) — avec un FAUX rclone, aucun réseau.

Couvre : cœur pur (jeu du jour, vérification, rétention, classement des erreurs),
succès bout en bout, remote absent (saut propre), rclone absent, configuration
illisible, vérification en échec, quota, e-mail d'alerte, aucun secret dans les
journaux ni l'e-mail, `copy` jamais `sync`, rétention (vieux seulement, jamais le
dernier, jamais avant une copie vérifiée), passage à blanc, rapatriement, unité systemd.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
import offsite_copy as oc  # noqa: E402

from tests.ops_fakes import make_backup, write_fake_rclone  # noqa: E402

NOW = dt.datetime(2026, 12, 4, 3, 35).astimezone()
TODAY = "20261204-033000"
SECRET = "sk-SWIFT-SENTINEL-9f8e7d"


def _stamp(days_ago: float) -> str:
    return (NOW.replace(tzinfo=None) - dt.timedelta(days=days_ago)).strftime("%Y%m%d-%H%M%S")


@pytest.fixture
def env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    rclone = write_fake_rclone(bindir)
    remote_root = tmp_path / "remote"
    (remote_root / "bucket").mkdir(parents=True)
    conf = tmp_path / "rclone.conf"
    conf.write_text(f"[fake]\ntype = swift\nkey = {SECRET}\n", encoding="utf-8")
    log = tmp_path / "rclone_calls.jsonl"
    monkeypatch.setenv("FAKE_RCLONE_ROOT", str(remote_root))
    monkeypatch.setenv("FAKE_RCLONE_LOG", str(log))
    monkeypatch.setenv("FAKE_SECRET", SECRET)
    monkeypatch.delenv("FAKE_RCLONE_MODE", raising=False)
    cfg = oc.Config(remote="fake:bucket", rclone_config=str(conf), keep_days=60,
                    backup_dir=str(tmp_path / "backups"),
                    state_file=str(tmp_path / "state" / "offsite.json"),
                    rclone_bin=str(rclone))
    class E:  # noqa: D401 — petit conteneur
        pass
    e = E()
    e.cfg, e.remote, e.log, e.tmp = cfg, remote_root / "bucket", log, tmp_path
    e.notified = []
    e.notify = lambda reason, now, local: e.notified.append((reason, local))
    e.calls = lambda: [json.loads(l) for l in log.read_text().splitlines()] \
        if log.exists() else []
    return e


def _remote_names(e) -> set[str]:
    return {p.name for p in e.remote.iterdir()}


# ── Cœur pur ─────────────────────────────────────────────────────────────────

def test_latest_set_is_newest_dump_plus_its_media():
    names = ["casaguide-20261201-033000.dump", "media-20261201-033000.tar.gz",
             "casaguide-20261204-033000.dump", "media-20261204-033000.tar.gz",
             "notes.txt"]
    assert oc.latest_set(names) == ["casaguide-20261204-033000.dump",
                                    "media-20261204-033000.tar.gz"]
    assert oc.latest_set(["media-20261204-033000.tar.gz"]) == []   # pas de dump


def test_verify_size_and_md5():
    exp = [oc.FileInfo("a", 10, "abc")]
    assert oc.verify(exp, {"a": oc.FileInfo("a", 10, "ABC")}) == []
    assert oc.verify(exp, {"a": oc.FileInfo("a", 10, None)}) == []  # pas d'empreinte
    assert "absent" in oc.verify(exp, {})[0]
    assert "taille" in oc.verify(exp, {"a": oc.FileInfo("a", 9, "abc")})[0]
    assert "MD5" in oc.verify(exp, {"a": oc.FileInfo("a", 10, "zzz")})[0]


def test_plan_retention_old_only_never_last_never_foreign():
    now = NOW.replace(tzinfo=None)
    names = [f"casaguide-{_stamp(90)}.dump", f"media-{_stamp(90)}.tar.gz",
             f"casaguide-{_stamp(61)}.dump", f"casaguide-{_stamp(10)}.dump",
             f"media-{_stamp(10)}.tar.gz", "README-ne-pas-toucher.txt",
             "casaguide-ancien-format.dump"]
    doomed = oc.plan_retention(names, now, 60)
    assert doomed == sorted([f"casaguide-{_stamp(90)}.dump",
                             f"media-{_stamp(90)}.tar.gz",
                             f"casaguide-{_stamp(61)}.dump"])
    # Tout est vieux : le plus récent de chaque sorte survit toujours.
    old = [f"casaguide-{_stamp(200)}.dump", f"casaguide-{_stamp(100)}.dump",
           f"media-{_stamp(100)}.tar.gz"]
    assert oc.plan_retention(old, now, 60) == [f"casaguide-{_stamp(200)}.dump"]
    # Un fichier protégé (celui qu'on vient de vérifier) n'est jamais supprimé.
    assert oc.plan_retention(old, now, 60, protect={old[0]}) == []


def test_classify_never_echoes_rclone_output():
    for stderr, kind in (("HTTP 413 Quota exceeded", "quota"),
                         ("dial tcp: no such host", "network"),
                         ("401 Unauthorized", "auth"),
                         ("didn't find section in config file", "config"),
                         (f"boom key={SECRET}", "rclone")):
        k, msg = oc.classify(3, stderr)
        assert k == kind and SECRET not in msg and "code 3" in msg


# ── Bout en bout avec le faux rclone ─────────────────────────────────────────

def test_success_copies_verifies_and_records_state(env, caplog):
    make_backup(Path(env.cfg.backup_dir), _stamp(1))
    today = make_backup(Path(env.cfg.backup_dir), TODAY)
    caplog.set_level(logging.INFO, logger="casaguide.offsite")
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 0
    assert set(today) <= _remote_names(env)
    state = json.loads(Path(env.cfg.state_file).read_text())
    ok = state["last_success"]
    assert ok["file"] == today[0] and ok["md5_checked"] is True
    assert ok["size"] == (Path(env.cfg.backup_dir) / today[0]).stat().st_size
    assert state["last_attempt"]["ok"] is True
    cmds = [c[0] for c in env.calls()]
    assert "copy" in cmds and "sync" not in cmds
    assert env.notified == []
    assert "vérifiée" in caplog.text and SECRET not in caplog.text


def test_remote_absent_is_a_clean_skip(env, caplog):
    make_backup(Path(env.cfg.backup_dir), TODAY)
    caplog.set_level(logging.INFO, logger="casaguide.offsite")
    cfg = oc.Config(**{**env.cfg.__dict__, "remote": None})
    assert oc.run(cfg, notify=env.notify, now=NOW) == 0
    assert "non configurée" in caplog.text
    assert env.calls() == [] and env.notified == []
    assert not Path(cfg.state_file).exists()


def test_rclone_absent_fails_and_alerts(env):
    make_backup(Path(env.cfg.backup_dir), TODAY)
    cfg = oc.Config(**{**env.cfg.__dict__,
                       "rclone_bin": str(env.tmp / "nulle-part" / "rclone")})
    assert oc.run(cfg, notify=env.notify, now=NOW) == 1
    assert len(env.notified) == 1 and "rclone introuvable" in env.notified[0][0]
    assert env.notified[0][1] == f"casaguide-{TODAY}.dump"   # la locale reste valable
    state = json.loads(Path(cfg.state_file).read_text())
    assert state["last_attempt"]["kind"] == "rclone_absent"
    assert "last_success" not in state


def test_unreadable_config_fails_without_opening_it(env):
    make_backup(Path(env.cfg.backup_dir), TODAY)
    cfg = oc.Config(**{**env.cfg.__dict__, "rclone_config": str(env.tmp / "absent.conf")})
    assert oc.run(cfg, notify=env.notify, now=NOW) == 1
    assert "configuration rclone illisible" in env.notified[0][0]
    assert env.calls() == []                      # rclone jamais lancé


def test_verification_failure_is_an_error_and_deletes_nothing(env, monkeypatch):
    old = f"casaguide-{_stamp(90)}.dump"
    (env.remote / old).write_bytes(b"x")              # vieux fichier distant
    make_backup(Path(env.cfg.backup_dir), TODAY)
    monkeypatch.setenv("FAKE_RCLONE_MODE", "corrupt")
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 1
    assert "vérification après copie" in env.notified[0][0]
    assert old in _remote_names(env)                  # jamais de rétention sans vérif
    assert "deletefile" not in [c[0] for c in env.calls()]
    assert "last_success" not in json.loads(Path(env.cfg.state_file).read_text())


@pytest.mark.parametrize("mode,word", [("quota", "quota"), ("network", "injoignable"),
                                       ("auth", "authentification")])
def test_remote_errors_are_classified(env, monkeypatch, mode, word):
    make_backup(Path(env.cfg.backup_dir), TODAY)
    monkeypatch.setenv("FAKE_RCLONE_MODE", mode)
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 1
    assert word in env.notified[0][0]


def test_no_secret_in_logs_nor_email(env, monkeypatch, caplog):
    """La sortie brute de rclone (qui peut nommer un compte, un point d'accès…) ne
    ressort jamais : ni journal, ni état, ni e-mail rendu."""
    from api import emails
    make_backup(Path(env.cfg.backup_dir), TODAY)
    monkeypatch.setenv("FAKE_RCLONE_MODE", "secret")
    sent = []

    def notify(reason, now, local):
        sent.append(emails.offsite_backup_failed_email(reason, "04/12/2026 02:35 UTC",
                                                       local))
    caplog.set_level(logging.DEBUG)
    assert oc.run(env.cfg, notify=notify, now=NOW) == 1
    mail = sent[0]
    assert "copie hors site" in mail.subject
    for blob in (caplog.text, mail.subject, mail.text, mail.html,
                 Path(env.cfg.state_file).read_text()):
        assert SECRET not in blob
        assert "key=" not in blob
    assert f"casaguide-{TODAY}.dump" in mail.text     # la locale est nommée


def test_default_notify_uses_existing_mailer(env, monkeypatch):
    """Patron watchdog : CASAGUIDE_OPS_EMAIL + build_mailer ; absent → journal seul."""
    from api import deps
    from api.config import settings
    sent = []

    class M:
        def send(self, to, email, *, bcc=None):
            sent.append((to, email))
    monkeypatch.setattr(deps, "build_mailer", lambda: M())
    monkeypatch.setattr(settings, "ops_alert_email", "ops@example.test")
    oc._default_notify("quota atteint", NOW, f"casaguide-{TODAY}.dump")
    assert sent and sent[0][0] == "ops@example.test"
    assert "quota atteint" in sent[0][1].text
    monkeypatch.setattr(settings, "ops_alert_email", None)
    sent.clear()
    oc._default_notify("x", NOW, "")
    assert sent == []


def test_alert_failure_does_not_mask_the_error(env):
    def boom(*_a):
        raise RuntimeError("smtp down")
    cfg = oc.Config(**{**env.cfg.__dict__, "rclone_bin": "/nulle/part/rclone"})
    make_backup(Path(cfg.backup_dir), TODAY)
    assert oc.run(cfg, notify=boom, now=NOW) == 1


# ── copy, jamais sync ────────────────────────────────────────────────────────

def test_emptied_local_folder_deletes_nothing_remotely(env):
    bdir = Path(env.cfg.backup_dir)
    first = make_backup(bdir, _stamp(2))
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 0
    # Le dossier local est vidé par erreur, puis une nouvelle sauvegarde arrive.
    for n in first:
        (bdir / n).unlink()
    today = make_backup(bdir, TODAY)
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 0
    assert set(first) | set(today) <= _remote_names(env)
    # Dossier local ENTIÈREMENT vide : échec propre, distant intact.
    for n in today:
        (bdir / n).unlink()
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 1
    assert set(first) | set(today) <= _remote_names(env)
    assert all(c[0] != "sync" for c in env.calls())


# ── Rétention distante ───────────────────────────────────────────────────────

def test_retention_removes_only_old_files_after_verified_copy(env):
    old = [f"casaguide-{_stamp(90)}.dump", f"media-{_stamp(90)}.tar.gz"]
    recent = [f"casaguide-{_stamp(30)}.dump", f"media-{_stamp(30)}.tar.gz"]
    for n in old + recent:
        (env.remote / n).write_bytes(b"ancien")
    (env.remote / "a-moi.txt").write_bytes(b"etranger")
    today = make_backup(Path(env.cfg.backup_dir), TODAY)
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 0
    names = _remote_names(env)
    assert not (set(old) & names)
    assert set(recent) | set(today) | {"a-moi.txt"} <= names
    calls = [c[0] for c in env.calls()]
    assert calls.index("deletefile") > calls.index("lsjson") > calls.index("copy")


def test_retention_never_removes_the_last_file(env):
    """Rétention à 0 jour : tout est « vieux », le dernier de chaque sorte reste."""
    today = make_backup(Path(env.cfg.backup_dir), TODAY)
    older = f"casaguide-{_stamp(5)}.dump"
    (env.remote / older).write_bytes(b"x")
    cfg = oc.Config(**{**env.cfg.__dict__, "keep_days": 0})
    assert oc.run(cfg, notify=env.notify, now=NOW) == 0
    names = _remote_names(env)
    assert set(today) <= names and older not in names


# ── Passage à blanc, liste, rapatriement ─────────────────────────────────────

def test_dry_run_changes_nothing(env):
    old = f"casaguide-{_stamp(90)}.dump"
    (env.remote / old).write_bytes(b"x")
    make_backup(Path(env.cfg.backup_dir), TODAY)
    out = []
    assert oc.run(env.cfg, notify=env.notify, now=NOW, dry_run=True,
                  out=out.append) == 0
    text = "\n".join(out)
    assert f"casaguide-{TODAY}.dump" in text and old in text
    assert "aucune action" in text
    assert _remote_names(env) == {old}
    assert {c[0] for c in env.calls()} == {"lsjson"}
    assert not Path(env.cfg.state_file).exists()


def test_list_and_fetch(env, tmp_path):
    today = make_backup(Path(env.cfg.backup_dir), TODAY)
    assert oc.run(env.cfg, notify=env.notify, now=NOW) == 0
    out = []
    assert oc.list_remote(env.cfg, out=out.append) == 0
    assert any(today[0] in l for l in out)
    dest = tmp_path / "rapatrie"
    out = []
    assert oc.fetch(env.cfg, today[0], str(dest), out=out.append) == 0
    assert out[-1] == str(dest / today[0])
    assert (dest / today[0]).read_bytes() == \
        (Path(env.cfg.backup_dir) / today[0]).read_bytes()
    assert oc.fetch(env.cfg, "../../etc/passwd", str(dest), out=out.append) == 2
    assert oc.fetch(env.cfg, f"casaguide-{_stamp(400)}.dump", str(dest),
                    out=out.append) == 1


# ── Branchement systemd ──────────────────────────────────────────────────────

def test_backup_unit_runs_offsite_copy_after_local_backup():
    unit = (ROOT / "ops" / "casaguide-backup.service").read_text(encoding="utf-8")
    execs = [l for l in unit.splitlines() if l.startswith("ExecStart=")]
    assert execs[0].endswith("ops/casaguide-backup.sh")
    assert execs[1].endswith("ops/offsite_copy.py")
    assert "Type=oneshot" in unit and "User=casaguide" in unit
    assert os.access(ROOT / "ops" / "offsite_copy.py", os.X_OK)
    src = (ROOT / "ops" / "offsite_copy.py").read_text(encoding="utf-8")
    assert '"sync"' not in src and "'sync'" not in src
