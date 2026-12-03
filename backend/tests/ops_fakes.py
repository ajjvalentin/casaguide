"""Faux exécutables pour les tests d'exploitation (OPS-8) — aucun réseau.

`write_fake_rclone(dir)` écrit un exécutable `rclone` qui émule les sous-commandes
utilisées par `ops/offsite_copy.py` (`copy`, `lsjson`, `deletefile`, `copyto`) sur un
dossier local (`FAKE_RCLONE_ROOT`) : le remote `fake:bucket` = `$FAKE_RCLONE_ROOT/bucket`.
Chaque appel est journalisé (une ligne JSON) dans `FAKE_RCLONE_LOG`.

Modes (`FAKE_RCLONE_MODE`) : `ok` (défaut), `quota`, `network`, `auth` (la commande
`copy` échoue avec le message type), `corrupt` (`copy` tronque les fichiers),
`nohash` (`lsjson` sans empreinte), `secret` (échoue en imprimant `FAKE_SECRET` sur
stderr — la sortie brute ne doit JAMAIS ressortir). `sync` n'est jamais émulé
fidèlement : appelé, il SUPPRIME le distant absent du local (pour qu'un usage par
erreur se voie) et le journal le trace.
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

FAKE_RCLONE = r'''#!__PY__
import fnmatch, hashlib, json, os, shutil, sys
from pathlib import Path

args = sys.argv[1:]
if args[:1] == ["--config"]:
    args = args[2:]
log = os.environ.get("FAKE_RCLONE_LOG")
if log:
    with open(log, "a") as fh:
        fh.write(json.dumps(args) + "\n")
mode = os.environ.get("FAKE_RCLONE_MODE", "ok")
root = Path(os.environ["FAKE_RCLONE_ROOT"])

def rpath(spec):
    name, _, rest = spec.partition(":")
    return root / rest

def fail(msg, rc=1):
    sys.stderr.write(msg + "\n")
    sys.exit(rc)

cmd, rest = args[0], args[1:]
if cmd in ("copy", "sync"):
    if mode == "quota":
        fail("ERROR : Failed to copy: HTTP Error: 413: Quota exceeded for account")
    if mode == "network":
        fail("ERROR : dial tcp: lookup swift.example: no such host")
    if mode == "auth":
        fail("ERROR : Auth Error: 401 Unauthorized")
    if mode == "secret":
        fail("ERROR : weird failure with key=" + os.environ.get("FAKE_SECRET", ""))
    src, dst = Path(rest[0]), rpath(rest[1])
    inc = [rest[i + 1] for i, a in enumerate(rest) if a == "--include"]
    dst.mkdir(parents=True, exist_ok=True)
    names = [p.name for p in src.iterdir() if p.is_file()
             and (not inc or any(fnmatch.fnmatch(p.name, g) for g in inc))]
    for n in names:
        target = dst / n
        if target.exists() and target.stat().st_size == (src / n).stat().st_size:
            continue
        shutil.copyfile(src / n, target)
        if mode == "corrupt":
            with open(target, "r+b") as fh:
                fh.truncate(max(0, target.stat().st_size - 1))
    if cmd == "sync":
        for p in dst.iterdir():
            if p.name not in names:
                p.unlink()
    sys.exit(0)
if cmd == "lsjson":
    d = rpath(rest[0])
    out = []
    if d.is_dir():
        for p in sorted(d.iterdir()):
            it = {"Path": p.name, "Name": p.name, "Size": p.stat().st_size,
                  "IsDir": False}
            if mode != "nohash":
                it["Hashes"] = {"md5": hashlib.md5(p.read_bytes()).hexdigest()}
            out.append(it)
    print(json.dumps(out))
    sys.exit(0)
if cmd == "deletefile":
    p = rpath(rest[0])
    if not p.exists():
        fail("ERROR : object not found")
    p.unlink()
    sys.exit(0)
if cmd == "copyto":
    shutil.copyfile(rpath(rest[0]), rest[1])
    sys.exit(0)
fail("fake rclone: commande inconnue " + cmd, 2)
'''


def write_fake_rclone(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "rclone"
    path.write_text(FAKE_RCLONE.replace("__PY__", sys.executable), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def make_backup(backup_dir: Path, stamp: str, *, size: int = 2048,
                media: bool = True) -> list[str]:
    """Crée une paire de sauvegardes (dump + médias) au nom de casaguide-backup.sh."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    names = [f"casaguide-{stamp}.dump"] + ([f"media-{stamp}.tar.gz"] if media else [])
    for i, n in enumerate(names):
        (backup_dir / n).write_bytes(os.urandom(size + i))
    return names
