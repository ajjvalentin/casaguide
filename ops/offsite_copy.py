#!/usr/bin/env python3
"""Copie HORS SITE des sauvegardes nocturnes (OPS-8).

POURQUOI. Incident du 03/12 (réseau public du VPS perdu ~1 h 30, redémarrage non
demandé, cause chez l'hébergeur) : `ops/casaguide-backup.sh` écrit dans
`/opt/casaguide/backups`, SUR LE DISQUE DU SERVEUR. Machine perdue = base ET
sauvegardes perdues ensemble. Ce script pousse chaque nuit les sauvegardes vers
l'espace Swiss Backup (OpenStack Swift) par `rclone`.

RÈGLES
  · `rclone copy`, JAMAIS `sync` : une copie ne supprime rien à distance — un dossier
    local vidé par erreur laisse la copie distante intacte.
  · VÉRIFICATION après copie : la sauvegarde du jour (dump + médias du même horodatage)
    existe à distance avec la même taille, et la même empreinte MD5 quand le stockage
    la fournit. Sinon : échec.
  · RÉTENTION distante propre (`CASAGUIDE_OFFSITE_KEEP_DAYS`, 60 j) : seulement APRÈS
    une copie vérifiée, jamais le dernier fichier de chaque sorte, jamais un fichier
    dont le nom ne porte pas d'horodatage de sauvegarde (fichier étranger).
  · SECRET : la configuration rclone (`/etc/casaguide/rclone.conf`) est DÉSIGNÉE par
    son chemin, jamais ouverte, jamais affichée. La sortie brute de rclone n'est
    JAMAIS recopiée dans le journal ni dans l'e-mail : seule une CLASSE d'erreur
    (réseau, quota, authentification…) et le code de sortie le sont.
  · ÉCHEC : code de sortie 1, journal en clair, e-mail au propriétaire (mailer
    existant, patron du watchdog). La sauvegarde locale reste valable.
  · TRACE : dernière copie réussie (date, nom, taille) dans un petit fichier d'état
    JSON (`CASAGUIDE_OFFSITE_STATE`), lu par `ops/recette.py`.

Branchement : second `ExecStart=` de `casaguide-backup.service` (oneshot) → ne tourne
que si la sauvegarde locale a réussi.

Usage (sur le serveur, en tant que `casaguide`) :

    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/offsite_copy.py            # copie
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/offsite_copy.py --dry-run  # à blanc
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/offsite_copy.py --list     # distant
    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/offsite_copy.py --fetch casaguide-AAAAMMJJ-HHMMSS.dump

Réglages (backend/.env, chargé via opsenv) : `CASAGUIDE_OFFSITE_REMOTE` (destination
rclone ; absent → copie sautée sans erreur), `CASAGUIDE_OFFSITE_RCLONE_CONFIG`
(`/etc/casaguide/rclone.conf`), `CASAGUIDE_OFFSITE_KEEP_DAYS` (60),
`CASAGUIDE_BACKUP_DIR` (`/opt/casaguide/backups`), `CASAGUIDE_OFFSITE_STATE`,
`CASAGUIDE_RCLONE_BIN` (`rclone`).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                      # ops/ (opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))   # backend/ (api.*, alerte)
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.offsite")

DEFAULT_CONFIG = "/etc/casaguide/rclone.conf"
DEFAULT_BACKUP_DIR = "/opt/casaguide/backups"
DEFAULT_STATE = "/opt/casaguide/backend/var/ops/offsite.json"

# Les deux sortes de fichiers produits par casaguide-backup.sh. Rien d'autre n'est
# copié, et rien d'autre n'est jamais supprimé à distance.
_NAME = re.compile(r"^(casaguide|media)-(\d{8}-\d{6})\.(dump|tar\.gz)$")
_INCLUDES = ("casaguide-*.dump", "media-*.tar.gz")


# ── Configuration ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Config:
    remote: str | None
    rclone_config: str = DEFAULT_CONFIG
    keep_days: int = 60
    backup_dir: str = DEFAULT_BACKUP_DIR
    state_file: str = DEFAULT_STATE
    rclone_bin: str = "rclone"

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Config":
        e = os.environ if env is None else env
        return cls(
            remote=(e.get("CASAGUIDE_OFFSITE_REMOTE") or "").strip() or None,
            rclone_config=e.get("CASAGUIDE_OFFSITE_RCLONE_CONFIG") or DEFAULT_CONFIG,
            keep_days=int(e.get("CASAGUIDE_OFFSITE_KEEP_DAYS") or 60),
            backup_dir=e.get("CASAGUIDE_BACKUP_DIR") or DEFAULT_BACKUP_DIR,
            state_file=e.get("CASAGUIDE_OFFSITE_STATE") or DEFAULT_STATE,
            rclone_bin=e.get("CASAGUIDE_RCLONE_BIN") or "rclone")


# ── Cœur PUR ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class FileInfo:
    name: str
    size: int
    md5: str | None = None


def parse_name(name: str) -> tuple[str, _dt.datetime] | None:
    """(`casaguide`|`media`, horodatage) d'un fichier de sauvegarde, None sinon."""
    m = _NAME.match(name)
    if not m:
        return None
    try:
        return m.group(1), _dt.datetime.strptime(m.group(2), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def latest_set(names: list[str]) -> list[str]:
    """La sauvegarde « du jour » : le dump le plus récent + l'archive médias du MÊME
    horodatage si elle existe. Vide s'il n'y a aucun dump."""
    dumps = sorted((p[1], n) for n in names
                   if (p := parse_name(n)) and p[0] == "casaguide")
    if not dumps:
        return []
    stamp = dumps[-1][1][len("casaguide-"):-len(".dump")]
    out = [dumps[-1][1]]
    media = f"media-{stamp}.tar.gz"
    if media in names:
        out.append(media)
    return out


def verify(expected: list[FileInfo], remote: dict[str, FileInfo]) -> list[str]:
    """Problèmes de vérification (vide = copie vérifiée). Taille toujours ; MD5 si les
    DEUX côtés en ont un (Swift en fournit, sauf objets segmentés > 5 Go)."""
    problems = []
    for f in expected:
        r = remote.get(f.name)
        if r is None:
            problems.append(f"{f.name} absent à distance")
        elif r.size != f.size:
            problems.append(f"{f.name} : taille distante {r.size} ≠ locale {f.size}")
        elif f.md5 and r.md5 and f.md5.lower() != r.md5.lower():
            problems.append(f"{f.name} : empreinte MD5 distante différente")
    return problems


def plan_retention(remote_names: list[str], now: _dt.datetime, keep_days: int,
                   protect: set[str] = frozenset()) -> list[str]:
    """Fichiers distants à supprimer. PUR. Plus vieux que `keep_days` → supprimé, SAUF :
    le plus récent de chaque sorte (jamais le dernier fichier présent), les fichiers
    `protect` (ceux qu'on vient de vérifier), et tout nom non reconnu (étranger)."""
    cutoff = now - _dt.timedelta(days=keep_days)
    by_kind: dict[str, list[tuple[_dt.datetime, str]]] = {}
    for n in remote_names:
        p = parse_name(n)
        if p:
            by_kind.setdefault(p[0], []).append((p[1], n))
    out = []
    for items in by_kind.values():
        items.sort()
        newest = items[-1][1]
        for stamp, n in items:
            if stamp < cutoff and n != newest and n not in protect:
                out.append(n)
    return sorted(out)


def classify(rc: int, stderr: str) -> tuple[str, str]:
    """(classe, message humain) d'un échec rclone, SANS recopier sa sortie (qui peut
    nommer le point d'accès, le compte…). Ordre : quota, authentification, réseau,
    configuration, autre."""
    s = (stderr or "").lower()
    if any(k in s for k in ("quota", "413", "request entity too large",
                            "insufficient storage", "507")):
        return "quota", f"quota de l'espace distant atteint (rclone code {rc})"
    if any(k in s for k in ("401", "403", "unauthorized", "forbidden",
                            "authentication", "auth failed")):
        return "auth", f"authentification refusée par le stockage (rclone code {rc})"
    if any(k in s for k in ("dial tcp", "no such host", "timeout", "timed out",
                            "connection refused", "connection reset",
                            "network is unreachable", "tls handshake", "eof")):
        return "network", f"stockage distant injoignable (réseau, rclone code {rc})"
    if any(k in s for k in ("didn't find section in config", "config file",
                            "failed to load config", "not found in config")):
        return "config", f"configuration rclone refusée (rclone code {rc})"
    return "rclone", f"rclone a échoué (code {rc})"


# ── Erreurs ──────────────────────────────────────────────────────────────────

class OffsiteError(Exception):
    """Échec avec une CLASSE (`kind`) et un message humain sans secret."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


# ── rclone (exécutable réel ou faux en test) ─────────────────────────────────

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


@dataclass
class Rclone:
    cfg: Config
    calls: list[list[str]] = field(default_factory=list)

    def available(self) -> bool:
        b = self.cfg.rclone_bin
        if os.sep in b:
            return os.path.isfile(b) and os.access(b, os.X_OK)
        return shutil.which(b) is not None

    def run(self, *args: str, timeout: int = 6 * 3600) -> subprocess.CompletedProcess:
        """Lance rclone avec la configuration DÉSIGNÉE (jamais lue ici). Sortie capturée,
        jamais journalisée telle quelle."""
        cmd = [self.cfg.rclone_bin, "--config", self.cfg.rclone_config, *args]
        self.calls.append(list(args))
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 124, "", "timeout")
        except OSError:
            return subprocess.CompletedProcess(cmd, 127, "", "exec failed")

    def path(self, name: str = "") -> str:
        r = self.cfg.remote or ""
        if not name:
            return r
        return f"{r}{name}" if r.endswith(":") else f"{r.rstrip('/')}/{name}"

    def check(self, proc: subprocess.CompletedProcess, what: str) -> None:
        if proc.returncode != 0:
            kind, msg = classify(proc.returncode, proc.stderr)
            raise OffsiteError(kind, f"{what} : {msg}")

    def listing(self) -> dict[str, FileInfo]:
        proc = self.run("lsjson", self.path(), "--files-only", "--hash",
                        timeout=600)
        self.check(proc, "lecture du distant")
        try:
            items = json.loads(proc.stdout or "[]")
        except ValueError as exc:
            raise OffsiteError("rclone", "lecture du distant : réponse illisible") \
                from exc
        out = {}
        for it in items:
            name = it.get("Name") or it.get("Path")
            if not name or it.get("IsDir"):
                continue
            hashes = it.get("Hashes") or {}
            out[name] = FileInfo(name, int(it.get("Size") or 0),
                                 hashes.get("md5") or hashes.get("MD5"))
        return out


# ── Fichiers locaux ──────────────────────────────────────────────────────────

def _md5(path: Path) -> str:
    h = hashlib.md5()  # noqa: S324 — empreinte d'intégrité (Swift), pas de sécurité
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def local_backups(backup_dir: str) -> list[str]:
    d = Path(backup_dir)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_file() and parse_name(p.name))


def local_info(backup_dir: str, name: str, *, with_md5: bool = True) -> FileInfo:
    p = Path(backup_dir) / name
    return FileInfo(name, p.stat().st_size, _md5(p) if with_md5 else None)


# ── État (lu par la recette) ─────────────────────────────────────────────────

def load_state(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: dict) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(p)
    except OSError as exc:
        log.warning("copie hors site : état non enregistré (%s)", type(exc).__name__)


def _iso(now: _dt.datetime) -> str:
    return now.astimezone(_dt.timezone.utc).isoformat(timespec="seconds")


# ── Orchestration ────────────────────────────────────────────────────────────

Notify = Callable[[str, _dt.datetime, str], None]


def _preflight(cfg: Config, rc: Rclone) -> list[str]:
    names = local_backups(cfg.backup_dir)
    if not latest_set(names):
        raise OffsiteError("local", f"aucune sauvegarde locale dans {cfg.backup_dir}")
    if not rc.available():
        raise OffsiteError("rclone_absent",
                           f"rclone introuvable ({cfg.rclone_bin}) — l'installer "
                           "sur le serveur")
    # Le fichier est DÉSIGNÉ, jamais ouvert : os.access ne lit pas son contenu.
    if not (os.path.isfile(cfg.rclone_config)
            and os.access(cfg.rclone_config, os.R_OK)):
        raise OffsiteError("config",
                           f"configuration rclone illisible ({cfg.rclone_config}) — "
                           "attendu : root:casaguide, mode 640")
    return names


def run(cfg: Config, *, notify: Notify, now: _dt.datetime | None = None,
        dry_run: bool = False, out: Callable[[str], None] = print) -> int:
    """Une passe complète. Renvoie le code de sortie (0 succès ou saut, 1 échec)."""
    now = now or _dt.datetime.now().astimezone()
    if not cfg.remote:
        log.info("copie hors site : non configurée (CASAGUIDE_OFFSITE_REMOTE absent) "
                 "— sautée")
        return 0
    rc = Rclone(cfg)
    state = load_state(cfg.state_file)
    # Le jeu du jour est connu AVANT les contrôles : l'alerte nomme toujours la
    # sauvegarde locale qui reste valable, même si rclone manque.
    today: list[str] = latest_set(local_backups(cfg.backup_dir))
    try:
        names = _preflight(cfg, rc)
        if dry_run:
            return _dry_run(cfg, rc, names, today, now, out)

        log.info("copie hors site : %s → %s (rclone copy, jamais sync)",
                 cfg.backup_dir, cfg.remote)
        args = ["copy", cfg.backup_dir, rc.path()]
        for inc in _INCLUDES:
            args += ["--include", inc]
        rc.check(rc.run(*args), "copie")

        expected = [local_info(cfg.backup_dir, n) for n in today]
        remote = rc.listing()
        problems = verify(expected, remote)
        if problems:
            raise OffsiteError("verify", "vérification après copie : "
                               + " ; ".join(problems))
        dump = expected[0]
        state["last_success"] = {
            "at": _iso(now), "file": dump.name, "size": dump.size,
            "files": [{"name": f.name, "size": f.size} for f in expected],
            "remote": cfg.remote, "md5_checked": bool(remote[dump.name].md5)}
        state["last_attempt"] = {"at": _iso(now), "ok": True}
        save_state(cfg.state_file, state)
        log.info("copie hors site : vérifiée — %s",
                 ", ".join(f"{f.name} ({f.size} o)" for f in expected))

        # Rétention distante : APRÈS la vérification seulement.
        doomed = plan_retention(list(remote), now.replace(tzinfo=None),
                                cfg.keep_days, protect=set(today))
        for n in doomed:
            rc.check(rc.run("deletefile", rc.path(n), timeout=600),
                     f"rétention distante ({n})")
        log.info("copie hors site : rétention %d j — %d fichier(s) distant(s) "
                 "supprimé(s)%s", cfg.keep_days, len(doomed),
                 (" : " + ", ".join(doomed)) if doomed else "")
        return 0
    except OffsiteError as err:
        log.error("copie hors site : ÉCHEC [%s] %s — la sauvegarde locale reste "
                  "valable", err.kind, err.message)
        if not dry_run:
            state["last_attempt"] = {"at": _iso(now), "ok": False,
                                     "kind": err.kind, "error": err.message}
            save_state(cfg.state_file, state)
            try:
                notify(err.message, now, today[0] if today else "")
            except Exception as exc:  # noqa: BLE001 — l'alerte ne masque pas l'échec
                log.warning("copie hors site : alerte e-mail non envoyée (%s)",
                            type(exc).__name__)
        return 1


def _dry_run(cfg: Config, rc: Rclone, names: list[str], today: list[str],
             now: _dt.datetime, out: Callable[[str], None]) -> int:
    remote = rc.listing()
    to_copy = []
    for n in names:
        info = local_info(cfg.backup_dir, n, with_md5=False)
        r = remote.get(n)
        if r is None or r.size != info.size:
            to_copy.append(f"{n} ({info.size} o)")
    after = sorted(set(remote) | set(names))
    doomed = plan_retention(after, now.replace(tzinfo=None), cfg.keep_days,
                            protect=set(today))
    out(f"[à blanc] destination : {cfg.remote}")
    out(f"[à blanc] serait copié ({len(to_copy)}) : "
        + (", ".join(to_copy) if to_copy else "rien (déjà à distance)"))
    out(f"[à blanc] serait supprimé à distance (> {cfg.keep_days} j, "
        f"{len(doomed)}) : " + (", ".join(doomed) if doomed else "rien"))
    out("[à blanc] aucune action effectuée")
    return 0


def list_remote(cfg: Config, out: Callable[[str], None] = print) -> int:
    """Liste les sauvegardes distantes (plus récentes en premier)."""
    if not cfg.remote:
        out("copie hors site non configurée (CASAGUIDE_OFFSITE_REMOTE absent)")
        return 1
    rc = Rclone(cfg)
    try:
        if not rc.available():
            raise OffsiteError("rclone_absent", f"rclone introuvable ({cfg.rclone_bin})")
        items = rc.listing()
    except OffsiteError as err:
        out(f"ÉCHEC [{err.kind}] {err.message}")
        return 1
    rows = sorted(((parse_name(n)[1], f) for n, f in items.items() if parse_name(n)),
                  key=lambda t: (t[0], t[1].name), reverse=True)
    out(f"Sauvegardes distantes ({cfg.remote}) : {len(rows)}")
    for stamp, f in rows:
        out(f"  {f.name:40s} {f.size / 1e6:10.1f} Mo   {stamp:%d/%m/%Y %H:%M}")
    return 0


def fetch(cfg: Config, name: str, dest: str | None = None,
          out: Callable[[str], None] = print) -> int:
    """Rapatrie UN fichier distant dans `dest` (défaut : dossier des sauvegardes),
    vérifie taille (+ MD5), et imprime son chemin local en DERNIÈRE ligne."""
    if not parse_name(name):
        out(f"nom refusé : {name!r} (attendu casaguide-AAAAMMJJ-HHMMSS.dump ou "
            "media-AAAAMMJJ-HHMMSS.tar.gz)")
        return 2
    if not cfg.remote:
        out("copie hors site non configurée (CASAGUIDE_OFFSITE_REMOTE absent)")
        return 1
    dest_dir = Path(dest or cfg.backup_dir)
    rc = Rclone(cfg)
    try:
        if not rc.available():
            raise OffsiteError("rclone_absent", f"rclone introuvable ({cfg.rclone_bin})")
        remote = rc.listing()
        if name not in remote:
            raise OffsiteError("missing", f"{name} absent à distance")
        target = dest_dir / name
        if target.exists():
            if local_info(str(dest_dir), name, with_md5=False).size == remote[name].size:
                out(f"{name} déjà présent localement (même taille) — pas de "
                    "téléchargement")
            else:
                raise OffsiteError("local", f"{target} existe avec une autre taille — "
                                   "refus d'écraser")
        else:
            dest_dir.mkdir(parents=True, exist_ok=True)
            rc.check(rc.run("copyto", rc.path(name), str(target)), "rapatriement")
        problems = verify([local_info(str(dest_dir), name)], remote)
        if problems:
            raise OffsiteError("verify", "vérification du rapatriement : "
                               + " ; ".join(problems))
    except OffsiteError as err:
        out(f"ÉCHEC [{err.kind}] {err.message}")
        return 1
    out(f"rapatrié et vérifié ({remote[name].size} o)")
    out(str(dest_dir / name))
    return 0


# ── Alerte réelle (mailer existant, patron watchdog) ─────────────────────────

def _default_notify(reason: str, now: _dt.datetime, local_file: str) -> None:
    from api import emails
    from api.config import settings
    from api.deps import build_mailer

    if not settings.ops_alert_email:
        log.warning("copie hors site : CASAGUIDE_OPS_EMAIL absent → alerte non "
                    "envoyée (journalisée seulement)")
        return
    when = now.astimezone(_dt.timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
    build_mailer().send(settings.ops_alert_email,
                        emails.offsite_backup_failed_email(reason, when, local_file))
    log.info("copie hors site : alerte envoyée à %s", settings.ops_alert_email)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Copie hors site des sauvegardes "
                                             "(rclone copy + vérification) — OPS-8.")
    ap.add_argument("--env-file", help="chemin d'un .env (défaut backend/.env)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true",
                   help="dit ce qui serait copié et supprimé, sans rien faire")
    g.add_argument("--list", action="store_true", help="liste les sauvegardes distantes")
    g.add_argument("--fetch", metavar="NOM", help="rapatrie un fichier distant")
    ap.add_argument("--dest", help="dossier de destination de --fetch")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    opsenv.load_env(args.env_file)
    cfg = Config.from_env()
    if args.list:
        return list_remote(cfg)
    if args.fetch:
        return fetch(cfg, args.fetch, args.dest)
    return run(cfg, notify=_default_notify, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
