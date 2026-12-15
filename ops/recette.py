#!/usr/bin/env python3
"""Recette en UNE commande — état du serveur après un déploiement (OPS-8).

POURQUOI. Après chaque déploiement, André lançait une dizaine de commandes une par une
pour que l'architecte puisse vérifier. Ce script les remplace : un rapport court, à
coller tel quel, terminé par un bloc « À REGARDER » qui ne liste QUE l'anormal.

RÈGLES
  · LECTURE SEULE : aucune écriture (fichier, base, service). La base est ouverte en
    transaction READ ONLY (`default_transaction_read_only=on`) avec un délai court.
  · Aucun appel payant, aucun appel réseau sortant (seul `/health` en local).
  · Aucun secret affiché : ni `.env`, ni configuration rclone, ni DSN.
  · Quelques secondes : chaque commande a un délai court ; une vérification qui casse
    s'affiche « indisponible » et rejoint « À REGARDER », sans arrêter les autres.

Lancement (sur le serveur) :

    sudo -u casaguide /opt/casaguide/ops/recette.sh

Appelé automatiquement à la fin de `deploy.sh` : un échec de la recette n'annule pas
le déploiement, il s'affiche.

AJOUTER UNE VÉRIFICATION (missions futures) : écrire une fonction décorée
`@check("Titre")` qui reçoit le contexte `ctx` et renvoie un `Section` (lignes à
afficher + anomalies). Elle s'ajoute au rapport dans l'ordre du fichier. Rien
d'autre à toucher. Voir les exemples ci-dessous et `docs/ops.md` § 8.

Code de sortie : 0 rien à signaler, 1 au moins une anomalie, 2 erreur de la recette.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import opsenv  # noqa: E402
import offsite_copy  # noqa: E402  (noms de fichiers de sauvegarde, état de copie)

STALE_BACKUP_H = 26          # sauvegarde / copie hors site plus vieille → à regarder
DISK_ALERT_PCT = 80
MEM_ALERT_PCT = 90
SLOW_STEP_S = 5.0
WATCHDOG_WINDOW_D = 7
STALE_REFRESH_H = 26         # dernier passage de la revérification plus vieux → à regarder
# V2-98 : le serveur est en UTC ; TOUTES les heures du rapport sont dites en heure de
# Madrid (celle d'André et des timers), et l'en-tête le précise.
REPORT_TZ = ZoneInfo("Europe/Madrid")


# ── Contexte (tout ce qui touche le système est injectable) ──────────────────

def _run(cmd: list[str], timeout: float = 5) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, type(exc).__name__


def _http_get(url: str, timeout: float = 3) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:   # noqa: S310 — local
            return r.status, r.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception as exc:  # noqa: BLE001
        return 0, type(exc).__name__


def _connect_ro(dsn: str):
    """Connexion PostgreSQL en LECTURE SEULE : toute écriture lèverait
    `ReadOnlySqlTransaction`. Délai de requête 5 s."""
    import psycopg
    from psycopg.rows import dict_row
    conn = psycopg.connect(
        dsn, row_factory=dict_row, connect_timeout=5,
        options="-c default_transaction_read_only=on -c statement_timeout=5000")
    conn.read_only = True
    return conn


@dataclass
class Context:
    app_dir: Path
    env: dict
    now: _dt.datetime
    run: Callable[[list[str]], tuple[int, str]] = _run
    http_get: Callable[[str], tuple[int, str]] = _http_get
    connect: Callable[[str], object] = _connect_ro
    proc_dir: Path = Path("/proc")
    disk_usage: Callable[[Path], object] = shutil.disk_usage
    _conn: object = None

    def get(self, key: str, default: str = "") -> str:
        return self.env.get(key) or default

    @property
    def db(self):
        if self._conn is None:
            self._conn = self.connect(self.get("CASAGUIDE_DB", "postgresql:///casaguide"))
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.rollback()
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass


@dataclass
class Section:
    lines: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)


CHECKS: list[tuple[str, Callable[[Context], Section]]] = []


def check(title: str):
    """Enregistre une vérification (dans l'ordre de déclaration du fichier)."""
    def deco(fn):
        CHECKS.append((title, fn))
        return fn
    return deco


# ── Utilitaires d'affichage ──────────────────────────────────────────────────

def human_age(delta: _dt.timedelta) -> str:
    s = max(0, int(delta.total_seconds()))
    if s < 3600:
        return f"{s // 60} min"
    if s < 48 * 3600:
        return f"{s // 3600} h {s % 3600 // 60:02d}"
    return f"{s // 86400} j {s % 86400 // 3600} h"


def human_size(n: float) -> str:
    for unit in ("o", "Ko", "Mo", "Go"):
        if n < 1024 or unit == "Go":
            return f"{n:.0f} {unit}" if unit == "o" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} Go"


def _fmt_dt(d: _dt.datetime | str) -> str:
    """Date-heure en heure de Madrid (V2-98). Une date naïve est lue en UTC (horloge du
    serveur) ; une chaîne ISO est acceptée."""
    if isinstance(d, str):
        d = _dt.datetime.fromisoformat(d)
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return d.astimezone(REPORT_TZ).strftime("%d/%m %H:%M")


def _deploy_at(raw: str) -> str:
    """Horodatage du dernier déploiement (`deploy.json`) en heure de Madrid (V2-99a).
    `deploy.sh` écrit désormais un ISO 8601 en UTC ; l'ancien format « JJ/MM/AAAA HH:MM »
    était l'horloge du serveur (UTC), lu comme tel. Illisible → rendu tel quel."""
    try:
        return _fmt_dt(raw)
    except ValueError:
        pass
    try:
        return _fmt_dt(_dt.datetime.strptime(raw, "%d/%m/%Y %H:%M"))
    except ValueError:
        return raw


# Une copie hors site est attendue juste après la sauvegarde locale (même service) :
# au-delà de ce retard, la dernière sauvegarde locale n'est pas à l'abri (V2-99a).
OFFSITE_LAG_H = 1


# ── Vérifications ────────────────────────────────────────────────────────────

@check("Version")
def check_version(ctx: Context) -> Section:
    s = Section()
    rc, out = ctx.run(["git", "-C", str(ctx.app_dir), "log", "-1", "--format=%h %s"])
    head = out.split(" ", 1)[0] if rc == 0 and out else ""
    s.lines.append(f"commit     {out}" if rc == 0 and out else "commit     indisponible")
    if not head:
        s.alerts.append("version : commit déployé illisible (git)")
    migrations = sorted((ctx.app_dir / "db" / "migrations").glob("*.sql"))
    last = migrations[-1].name if migrations else "—"
    line = f"migrations {len(migrations)} jouées (toutes rejouées à chaque déploiement ; dernière {last})"
    state = _read_json(ctx.app_dir / "backend" / "var" / "ops" / "deploy.json")
    if state.get("at"):
        line += f" — déploiement du {_deploy_at(state['at'])}"
        if state.get("migrations") not in (None, len(migrations)):
            s.alerts.append(f"migrations : {state['migrations']} rejouées au déploiement, "
                            f"{len(migrations)} dans le dépôt")
    s.lines.append(line)
    return s


@check("Services")
def check_services(ctx: Context) -> Section:
    s = Section()
    units = ["casaguide", "caddy", "postgresql",
             "casaguide-backup.timer", "casaguide-watchdog.timer"]
    states = []
    for u in units:
        _, out = ctx.run(["systemctl", "is-active", u])
        st = (out or "inconnu").splitlines()[0] if out else "inconnu"
        states.append(f"{u} {st}")
        if st != "active":
            s.alerts.append(f"service {u} : {st}")
    s.lines.append("   ".join(states[:3]))
    s.lines.append("   ".join(states[3:]))
    port = ctx.get("CASAGUIDE_PORT", "8000")
    code, body = ctx.http_get(f"http://127.0.0.1:{port}/health")
    ver = ""
    try:
        ver = json.loads(body).get("version") or ""
    except (ValueError, AttributeError):
        pass
    s.lines.append(f"/health    {code or 'injoignable'}" + (f" (version {ver})" if ver else ""))
    if code != 200:
        s.alerts.append(f"/health : {code or 'injoignable'}")
    rc, head = ctx.run(["git", "-C", str(ctx.app_dir), "rev-parse", "--short", "HEAD"])
    if ver and ver != "dev" and rc == 0 and head and not head.startswith(ver) \
            and not ver.startswith(head):
        s.alerts.append(f"/health sert la version {ver}, le dépôt est à {head} "
                        "(service non redémarré ?)")
    up = _read_text(ctx.proc_dir / "uptime")
    if up:
        secs = float(up.split()[0])
        s.lines.append(f"système    démarré il y a {human_age(_dt.timedelta(seconds=secs))}")
    return s


@check("Disque et mémoire")
def check_resources(ctx: Context) -> Section:
    s = Section()
    du = ctx.disk_usage(ctx.app_dir)
    pct = du.used / du.total * 100 if du.total else 0
    s.lines.append(f"disque     {pct:.0f} % utilisé ({human_size(du.free)} libres "
                   f"sur {human_size(du.total)})")
    if pct > DISK_ALERT_PCT:
        s.alerts.append(f"disque à {pct:.0f} % (> {DISK_ALERT_PCT} %)")
    mem = _meminfo(ctx.proc_dir / "meminfo")
    if mem:
        total, avail = mem
        used = (total - avail) / total * 100
        s.lines.append(f"mémoire    {used:.0f} % utilisée ({human_size(avail * 1024)} "
                       f"disponibles sur {human_size(total * 1024)})")
        if used > MEM_ALERT_PCT:
            s.alerts.append(f"mémoire à {used:.0f} % (> {MEM_ALERT_PCT} %)")
    else:
        s.lines.append("mémoire    indisponible (hors Linux)")
    return s


@check("Sauvegardes")
def check_backups(ctx: Context) -> Section:
    s = Section()
    bdir = ctx.get("CASAGUIDE_BACKUP_DIR", offsite_copy.DEFAULT_BACKUP_DIR)
    today = offsite_copy.latest_set(offsite_copy.local_backups(bdir))
    local_at: _dt.datetime | None = None
    if not today:
        s.lines.append(f"locale     AUCUNE dans {bdir}")
        s.alerts.append("aucune sauvegarde locale")
    else:
        p = Path(bdir) / today[0]
        st = p.stat()
        local_at = _dt.datetime.fromtimestamp(st.st_mtime).astimezone()
        age = ctx.now - local_at
        extra = ""
        if len(today) > 1:
            extra = f" + médias {human_size((Path(bdir) / today[1]).stat().st_size)}"
        s.lines.append(f"locale     {today[0]} — il y a {human_age(age)}, "
                       f"{human_size(st.st_size)}{extra}")
        if age > _dt.timedelta(hours=STALE_BACKUP_H):
            s.alerts.append(f"sauvegarde locale vieille de {human_age(age)} "
                            f"(> {STALE_BACKUP_H} h)")
    if not ctx.get("CASAGUIDE_OFFSITE_REMOTE"):
        s.lines.append("hors site  non configurée (CASAGUIDE_OFFSITE_REMOTE absent)")
        s.alerts.append("copie hors site non configurée")
        return s
    state = _read_json(Path(ctx.get("CASAGUIDE_OFFSITE_STATE", offsite_copy.DEFAULT_STATE)))
    ok = state.get("last_success") or {}
    if not ok.get("at"):
        s.lines.append("hors site  aucune copie réussie enregistrée")
        s.alerts.append("copie hors site absente")
    else:
        when = _dt.datetime.fromisoformat(ok["at"])
        age = ctx.now - when
        s.lines.append(f"hors site  {ok.get('file')} — il y a {human_age(age)}, "
                       f"{human_size(ok.get('size') or 0)}"
                       + (", MD5 vérifié" if ok.get("md5_checked") else ", taille vérifiée"))
        if age > _dt.timedelta(hours=STALE_BACKUP_H):
            s.alerts.append(f"copie hors site vieille de {human_age(age)} "
                            f"(> {STALE_BACKUP_H} h)")
        if when.tzinfo is None:
            when = when.replace(tzinfo=_dt.timezone.utc)
        # V2-99a : la dernière sauvegarde locale n'a pas (encore) sa copie hors site.
        if local_at is not None and local_at - when > _dt.timedelta(hours=OFFSITE_LAG_H):
            s.alerts.append(f"dernière sauvegarde locale ({_fmt_dt(local_at)}) plus "
                            f"récente que la dernière copie hors site "
                            f"({_fmt_dt(when)}) de {human_age(local_at - when)} "
                            f"(> {OFFSITE_LAG_H} h)")
    last = state.get("last_attempt") or {}
    if last and not last.get("ok"):
        s.lines.append(f"           dernier essai EN ÉCHEC ({_fmt_dt(last['at']) if last.get('at') else '?'}) : "
                       f"{last.get('error')}")
        s.alerts.append(f"dernière copie hors site en échec : {last.get('error')}")
    return s


@check("Revérification nocturne")
def check_refresh(ctx: Context) -> Section:
    s = Section()
    row = ctx.db.execute(
        """WITH last AS (SELECT max(started_at) AS t FROM enrichment_jobs
                          WHERE trigger = 'refresh')
           SELECT (SELECT t FROM last) AS last_at,
                  count(DISTINCT j.property_id) AS properties,
                  coalesce(sum((j.steps->'refresh'->>'modified')::int), 0) AS modified,
                  count(*) FILTER (WHERE j.status = 'failed') AS failed
             FROM enrichment_jobs j, last
            WHERE j.trigger = 'refresh' AND j.started_at > last.t - interval '12 hours'"""
    ).fetchone()
    pending = ctx.db.execute(
        "SELECT count(*) AS n FROM poi_reviews WHERE state = 'pending'").fetchone()["n"]
    # V2-98 : le dernier PASSAGE (fichier écrit par ops/refresh_pois.py), même sans
    # logement à contrôler — les jobs seuls ne disaient rien d'une nuit « vide ».
    passage = _read_json(Path(ctx.get(
        "CASAGUIDE_REFRESH_STATE",
        str(ctx.app_dir / "backend" / "var" / "ops" / "refresh.json"))))
    if passage.get("at"):
        when = _dt.datetime.fromisoformat(passage["at"])
        age = ctx.now - when
        s.lines.append(f"dernier passage {_fmt_dt(when)} (il y a {human_age(age)}) — "
                       f"{passage.get('properties', 0)} logement(s) à contrôler"
                       + (f", {passage['failed']} en échec" if passage.get("failed") else "")
                       + (f", {passage['skipped']} non tenté(s)" if passage.get("skipped")
                          else ""))
        if age > _dt.timedelta(hours=STALE_REFRESH_H):
            s.alerts.append(f"revérification : dernier passage il y a {human_age(age)} "
                            f"(> {STALE_REFRESH_H} h)")
    else:
        s.lines.append("dernier passage non enregistré (le premier après V2-98 le "
                       "notera)")
    if not row or not row["last_at"]:
        s.lines.append(f"aucun logement contrôlé enregistré — demandes ouvertes {pending}")
        return s
    s.lines.append(f"derniers contrôles {_fmt_dt(row['last_at'])} — "
                   f"{row['properties']} logement(s), "
                   f"{row['modified']} modification(s), {pending} demande(s) ouverte(s)"
                   + (f", {row['failed']} en échec" if row["failed"] else ""))
    if row["failed"]:
        s.alerts.append(f"revérification : {row['failed']} logement(s) en échec "
                        "au dernier passage")
    return s


@check("Dernière génération de guide voyageur")
def check_guest_generation(ctx: Context) -> Section:
    s = Section()
    job = ctx.db.execute(
        """SELECT j.id, j.status, j.steps, j.started_at, j.finished_at, j.error,
                  j.property_id,
                  (SELECT round(coalesce(sum(c.cost_cts), 0)::numeric, 2)
                     FROM api_costs c WHERE c.job_id = j.id) AS cost_cts
             FROM enrichment_jobs j WHERE j.trigger = 'guest'
            ORDER BY j.started_at DESC NULLS LAST LIMIT 1""").fetchone()
    if not job:
        s.lines.append("aucune")
        return s
    # V2-111 : un guide de QUALIFICATION (hors vente) est dit comme tel.
    if _qualification_ids(ctx, [job["property_id"]]):
        s.lines.append("guide de QUALIFICATION d'un pays (hors vente, V2-111)")
    steps = job["steps"] or {}
    total = (steps.get("timing") or {}).get("total_s")
    if total is None and job["started_at"] and job["finished_at"]:
        total = (job["finished_at"] - job["started_at"]).total_seconds()
    when = _fmt_dt(job["started_at"]) if job["started_at"] else "?"
    s.lines.append(f"{when} — {job['status']}, "
                   + (f"{float(total) / 60:.1f} min" if total is not None else "durée ?")
                   + f", {float(job['cost_cts'] or 0):.2f} ct")
    slow = sorted(((k, float(v.get("duration_s") or 0)) for k, v in steps.items()
                   if isinstance(v, dict) and float(v.get("duration_s") or 0) > SLOW_STEP_S),
                  key=lambda t: -t[1])
    s.lines.append("étapes > 5 s : " + (", ".join(f"{k} {d:.0f} s" for k, d in slow)
                                         if slow else "aucune"))
    # V2-100 : collectes web anticipées — ce qui reste séquentiel se lit en comparant la
    # durée de l'APPEL (`call_s`, dans son fil) au temps passé par le fil principal dans
    # l'étape (`duration_s`, attente comprise).
    wa = steps.get("web_ahead") if isinstance(steps.get("web_ahead"), dict) else None
    if wa is not None:
        s.lines.append(f"collectes web : {wa.get('parallel', '?')} à la fois, "
                       f"{len(wa.get('launched') or [])} lancée(s) d'avance, attente "
                       f"{float(wa.get('waited_s') or 0):.0f} s"
                       + (f", {len(wa['unconsumed'])} jamais consommée(s)"
                          if wa.get("unconsumed") else ""))
        # V2-101 : moisson pendant l'attente des adresses réputées, et filet 429.
        ro = wa.get("reordered") if isinstance(wa.get("reordered"), dict) else None
        if ro is not None and ro.get("applied"):
            s.lines.append("moisson pendant l'attente des adresses réputées : "
                           + ", ".join(ro.get("advanced") or [])
                           + (f" ; retenues : " + ", ".join(
                               r.get("category", "?") for r in ro.get("retained") or [])
                              if ro.get("retained") else ""))
        redone = wa.get("redone") or []
        if redone:
            names = ", ".join(f"{r.get('step', '?')} ({r.get('status', '?')}"
                              + (", aboutie)" if r.get("ok") else ", en échec)")
                              for r in redone)
            s.lines.append(f"collectes refaites après « trop de requêtes » : {names}")
            s.alerts.append(f"{len(redone)} collecte(s) web refaite(s) après « trop de "
                            "requêtes » à la dernière génération : le plafond "
                            "CASAGUIDE_WEB_PARALLEL est peut-être trop haut pour le compte")
    # V2-102a : livraison en deux temps — aperçu puis guide complet.
    pv = steps.get("preview") if isinstance(steps.get("preview"), dict) else None
    if pv is not None:
        if pv.get("applied"):
            def _s(v):
                return f"{float(v):.0f} s" if v is not None else "?"
            s.lines.append(
                f"aperçu à {_s(pv.get('at_s'))} ({pv.get('approved', '?')} fiche(s), "
                f"{len(pv.get('pending') or [])} catégorie(s) en préparation), complet à "
                f"{_s(pv.get('complete_at_s'))} ({pv.get('complete_approved', '?')} "
                f"fiche(s))"
                + (f" ; traduction de l'aperçu : {pv['translate_deferred']}"
                   if pv.get("translate_deferred") else ""))
            # V2-102a2 : les instants de la passe de l'aperçu (journal d'avant : absents).
            if pv.get("started_s") is not None:
                parts = [f"{label} {_s(pv[k])}" for k, label in (
                    ("area_facts_s", "faits"), ("describe_s", "descriptions"),
                    ("judge_s", "juge"), ("translate_s", "traduction"))
                    if pv.get(k) is not None]
                s.lines.append(
                    f"passe de l'aperçu commencée à {_s(pv['started_s'])}"
                    + (f" ({', '.join(parts)})" if parts else "")
                    + " ; adresses réputées "
                    + (f"rendues à {_s(pv['reputed_done_s'])}"
                       if pv.get("reputed_done_s") is not None
                       else "encore en cours à la publication")
                    + (" ; après l'aperçu : " + ", ".join(pv["service_rules_after"])
                       if pv.get("service_rules_after") else ""))
            if pv.get("zone_hint_changed"):
                s.lines.append(f"signal du juge : « {pv.get('zone_hint')} » à l'aperçu, "
                               f"« {pv.get('zone_hint_complete')} » au guide complet")
            if pv.get("complete_at_s") is None and job["status"] == "done":
                s.alerts.append("aperçu publié mais instant du guide complet absent")
        else:
            s.lines.append(f"aperçu : non ({pv.get('reason') or '?'})")
    calls = sorted(((k, float(v["call_s"]), float(v.get("duration_s") or 0))
                    for k, v in steps.items() if isinstance(v, dict) and "call_s" in v),
                   key=lambda t: -t[1])
    if calls:
        s.lines.append("collecte (appel / étape) : "
                       + ", ".join(f"{k} {c:.0f}/{d:.0f} s" for k, c, d in calls))
    fresh = [f"{k} ({v.get('why') or '?'})" for k, v in sorted(steps.items())
             if isinstance(v, dict) and v.get("source") == "fresh"]
    s.lines.append("collecte fraîche : " + (", ".join(fresh) if fresh else "aucune"))
    # V2-118 : passes servies en partie par la mémoire, lieux inconnus payés.
    partial = [f"{k} ({v.get('asked', 0)} lieu(x), {float(v.get('cost_cts') or 0):.2f} ct)"
               for k, v in sorted(steps.items())
               if isinstance(v, dict) and v.get("source") == "memory_partial"]
    if partial:
        s.lines.append("mémoire + collecte partielle : " + ", ".join(partial))
    dl = steps.get("dead_links") if isinstance(steps.get("dead_links"), dict) else {}
    if dl:
        s.lines.append(f"liens morts : {dl.get('tested', 0)} essayé(s), "
                       f"{dl.get('dead_removed', 0)} retiré(s), "
                       f"{dl.get('undetermined', 0)} indéterminé(s)"
                       + (f" dont {dl['second_try_too_soon']} trop tôt pour juger"
                          if dl.get("second_try_too_soon") else "")
                       + (f" — rien retiré : {dl['network_down']}"
                          if dl.get("network_down") else ""))
    pr = steps.get("phone_repair") if isinstance(steps.get("phone_repair"), dict) else {}
    if pr and not pr.get("skipped"):                                   # V2-118b
        s.lines.append(f"téléphones sans indicatif : {pr.get('repaired', 0)} réécrit(s), "
                       f"{pr.get('ambigu', 0)} ambigu(s) laissé(s) intact(s)"
                       + (f" — échec : {pr['error']}" if pr.get("error") else ""))
    judge = steps.get("judge") if isinstance(steps.get("judge"), dict) else {}
    if judge:
        s.lines.append(f"juge : {judge.get('batches', 0)} lot(s), "
                       f"{judge.get('failed_batches', 0)} en échec, "
                       f"{judge.get('approved_by_default', 0)} approuvé(s) par défaut")
        if int(judge.get("failed_batches") or 0) > 0:
            s.alerts.append(f"juge : {judge['failed_batches']} lot(s) en échec à la "
                            "dernière génération")
    if job["status"] == "failed":
        s.alerts.append("dernière génération de guide voyageur en échec")
    return s


WEB_FAILURES_WINDOW_D = 7
# V2-104b : au-delà, la recette rappelle de relancer le sondage des pays.
WEB_SEARCH_PROBE_MAX_AGE_D = 30


def _web_location():
    """`enrich.web_location` (règle unique des collectes web en échec, V2-104)."""
    backend = str(_HERE.parent / "backend")
    if backend not in sys.path:
        sys.path.insert(0, backend)
    from enrich import web_location  # noqa: PLC0415
    return web_location


COUNTRY_REQUESTS_DAYS = 30
COUNTRY_REQUESTS_TOP = 5


@check("Pays du guide voyageur")
def check_guest_countries(ctx: Context) -> Section:
    """V2-106 : le registre des pays — ouverts (vendus), en validation, et les pays les
    plus demandés sur 30 jours (« Mon pays n'est pas dans la liste », cinq premiers).
    À REGARDER si aucun pays n'est ouvert (l'offre ne se vend plus nulle part)."""
    s = Section()
    if not ctx.db.execute("SELECT to_regclass('guest_countries') IS NOT NULL AS ok"
                          ).fetchone()["ok"]:
        s.lines.append("table absente (migration 055 non appliquée)")
        return s
    rows = ctx.db.execute(
        "SELECT country_code, status, updated_at FROM guest_countries "
        "WHERE status IN ('open', 'validating') ORDER BY country_code").fetchall()
    opened = [r["country_code"] for r in rows if r["status"] == "open"]
    validating = [r["country_code"] for r in rows if r["status"] == "validating"]
    s.lines.append(f"ouverts        {', '.join(opened) if opened else 'AUCUN'}")
    s.lines.append(f"en validation  {', '.join(validating) if validating else '—'}")
    reqs = ctx.db.execute(
        """SELECT country_code, count(*) AS n FROM guest_country_requests
            WHERE created_at > now() - make_interval(days => %s)
            GROUP BY country_code ORDER BY n DESC, country_code LIMIT %s""",
        (COUNTRY_REQUESTS_DAYS, COUNTRY_REQUESTS_TOP)).fetchall()
    s.lines.append(f"demandes {COUNTRY_REQUESTS_DAYS} j    "
                   + (", ".join(f"{r['country_code']} {r['n']}" for r in reqs)
                      if reqs else "aucune"))
    if not opened:
        s.alerts.append("pays du guide voyageur : AUCUN pays ouvert — l'offre ne se vend "
                        "plus nulle part (ops/guest_countries.py)")
    # V2-107 : pays fermés par le COUPE-CIRCUIT (dernier événement du pays, pays encore
    # en validation) — ils ne se rouvrent jamais seuls.
    has_events = ctx.db.execute(
        "SELECT to_regclass('guest_country_events') IS NOT NULL AS ok").fetchone()["ok"]
    cut = [] if not has_events else ctx.db.execute(
        """SELECT DISTINCT ON (e.country_code) e.country_code, e.at, e.reason, e.origin
             FROM guest_country_events e
             JOIN guest_countries c ON c.country_code = e.country_code
            WHERE c.status = 'validating'
            ORDER BY e.country_code, e.at DESC""").fetchall()
    for r in cut:
        if r["origin"] != "coupe-circuit":
            continue
        line = (f"{r['country_code']} fermé par le coupe-circuit le {_fmt_dt(r['at'])} — "
                f"{r['reason'] or '?'}")
        s.lines.append(line)
        s.alerts.append("coupe-circuit : " + line + " (réouverture : "
                        f"ops/guest_countries.py --open {r['country_code']} --run)")
    return s


@check("Commandes retenues (guide voyageur)")
def check_held_orders(ctx: Context) -> Section:
    """V2-107 : commandes dont le guide est RETENU (incomplet après la relance immédiate
    — non livré comme complet). Jeton court, pays, âge, essais faits, prochaine relance
    automatique ; chacune rejoint « À REGARDER »."""
    s = Section()
    has_col = ctx.db.execute(
        """SELECT EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_name = 'guest_guide_orders'
                             AND column_name = 'hold_next_at') AS ok""").fetchone()["ok"]
    if not has_col:
        s.lines.append("colonnes absentes (migration 056 non appliquée)")
        return s
    rows = ctx.db.execute(
        """SELECT o.country_code, o.city, o.held_at, o.hold_attempts, o.hold_next_at,
                  o.hold_reason, p.guide_token
             FROM guest_guide_orders o LEFT JOIN properties p ON p.id = o.property_id
            WHERE o.status = 'held' ORDER BY o.held_at NULLS LAST""").fetchall()
    if not rows:
        s.lines.append("aucune")
        return s
    now = ctx.now
    for r in rows:
        age = human_age(now - r["held_at"]) if r["held_at"] else "?"
        nxt = (_fmt_dt(r["hold_next_at"]) if r["hold_next_at"]
               else "aucune — main à l'exploitant")
        line = (f"{(r['guide_token'] or '?')[:8]} — {r['city'] or '?'}, "
                f"{r['country_code'] or '?'} — retenue depuis {age}, "
                f"{r['hold_attempts']} relance(s), prochaine : {nxt}")
        s.lines.append(line)
        if r["hold_reason"]:
            s.lines.append(f"    {r['hold_reason']}")
        s.alerts.append("commande retenue : " + line)
    s.lines.append("relance à la main : ops/web_failures.py --rerun <jeton> (à blanc, "
                   "puis --run)")
    return s


@check("Collectes web en échec (7 jours)")
def check_web_failures(ctx: Context) -> Section:
    """V2-104 : guides voyageur dont la dernière GÉNÉRATION des 7 derniers jours a perdu
    au moins une collecte web (Dublin, 6/12 : neuf collectes perdues, guide livré sans un
    mot). Lu dans `steps` (règle `web_location.web_failures`, valable aussi pour les jobs
    d'avant V2-104) ; chaque guide rejoint « À REGARDER ». V2-104b : les jobs de
    traduction, copie, revérification et rattrapage (`NON_GENERATION_TRIGGERS`) sont
    ignorés — la traduction, postérieure, rendait la section aveugle ; dernière ligne :
    la mémoire des pays de la recherche web (acceptés, refusés, dernier sondage)."""
    s = Section()
    wl = _web_location()
    rows = ctx.db.execute(
        """SELECT DISTINCT ON (j.property_id) j.property_id, j.status, j.steps,
                  j.started_at, p.guide_token, p.city, p.country_code
             FROM enrichment_jobs j JOIN properties p ON p.id = j.property_id
            WHERE p.guest_guide
              AND j.trigger <> ALL(%s)
              AND j.started_at > now() - make_interval(days => %s)
            ORDER BY j.property_id, j.started_at DESC""",
        (list(wl.NON_GENERATION_TRIGGERS), WEB_FAILURES_WINDOW_D)).fetchall()
    bad = []
    for r in rows:
        fails = wl.job_failures(r["steps"])
        if fails:
            bad.append((r, fails))
    if not bad:
        s.lines.append(f"aucune sur {len(rows)} guide(s) voyageur")
        _web_search_countries_line(ctx, s, wl)
        return s
    bad.sort(key=lambda t: t[0]["started_at"], reverse=True)
    # V2-111 : un guide de qualification est dit comme tel ; ses pannes sont dans le
    # rapport de qualification, pas dans « À REGARDER » (aucun client ne l'a reçu).
    qual = _qualification_ids(ctx, [r["property_id"] for r, _f in bad])
    for r, fails in bad:
        reasons = sorted({f.get("reason") or "?" for f in fails})
        is_q = str(r["property_id"]) in qual
        line = (("[qualification] " if is_q else "")
                + f"{(r['guide_token'] or '?')[:8]} — {r['city'] or '?'}, "
                f"{r['country_code'] or '?'} — {len(fails)} collecte(s) perdue(s) "
                f"({_fmt_dt(r['started_at'])}, job {r['status']}) : "
                + " ; ".join(reasons))
        s.lines.append(line)
        if not is_q:
            s.alerts.append("collectes web perdues : " + line)
    s.lines.append("relance : ops/web_failures.py --rerun <jeton> (à blanc, puis --run)")
    _web_search_countries_line(ctx, s, wl)
    return s


def _web_search_countries_line(ctx: Context, s: Section, wl) -> None:
    """V2-104b : UNE ligne — pays acceptés / refusés connus de la mémoire partagée
    (`CASAGUIDE_WEB_SEARCH_COUNTRIES_FILE`), date du dernier sondage ; rappel (« À
    REGARDER ») si aucun sondage ou s'il a plus de `WEB_SEARCH_PROBE_MAX_AGE_D` jours."""
    path = Path(ctx.get("CASAGUIDE_WEB_SEARCH_COUNTRIES_FILE",
                        str(ctx.app_dir / "backend" / "var" / "web_search_countries.json")))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data.get("countries"), dict):
            raise ValueError("countries absent")
    except FileNotFoundError:
        data = {"countries": {}}
    except (OSError, ValueError) as exc:
        s.lines.append(f"pays de la recherche web : mémoire illisible ({exc})")
        s.alerts.append(f"mémoire des pays de la recherche web illisible : {path}")
        return
    st = wl.memory_stats(data)
    cmd = "ops/probe_web_search_countries.py --run"
    if st["last_probe"] is None:
        s.lines.append(f"pays de la recherche web : {st['accepted']} accepté(s), "
                       f"{st['refused']} refusé(s) — aucun sondage ({cmd})")
        s.alerts.append(f"pays de la recherche web jamais sondés : {cmd}")
        return
    age_d = (ctx.now - st["last_probe"]).total_seconds() / 86400
    line = (f"pays de la recherche web : {st['accepted']} accepté(s), "
            f"{st['refused']} refusé(s) — dernier sondage {_fmt_dt(st['last_probe'])}"
            f" ({age_d:.0f} j)")
    if age_d > WEB_SEARCH_PROBE_MAX_AGE_D:
        line += f" — plus de {WEB_SEARCH_PROBE_MAX_AGE_D} j : relancer {cmd}"
        s.alerts.append(f"sondage des pays de la recherche web vieux de {age_d:.0f} j : "
                        f"relancer {cmd}")
    s.lines.append(line)


def _qualification_ids(ctx: Context, property_ids) -> set[str]:
    """V2-111 : parmi `property_ids`, les guides de QUALIFICATION d'un pays (colonne
    `properties.qualification_id`, migration 057 ; absente → aucun)."""
    ids = [str(i) for i in property_ids if i]
    if not ids or not ctx.db.execute(
            """SELECT EXISTS (SELECT 1 FROM information_schema.columns
                               WHERE table_name = 'properties'
                                 AND column_name = 'qualification_id') AS ok"""
    ).fetchone()["ok"]:
        return set()
    return {str(r["id"]) for r in ctx.db.execute(
        "SELECT id FROM properties WHERE id = ANY(%s::uuid[]) "
        "AND qualification_id IS NOT NULL", (ids,))}


@check("Qualification des pays")
def check_qualifications(ctx: Context) -> Section:
    """V2-111 : dernier passage TERMINÉ du banc de qualification, par pays (date, verdict
    des contrôles automatiques, coût). À REGARDER si un pays OUVERT a un dernier verdict
    rouge. Un passage inachevé est signalé (sans alerte). Lecture seule."""
    s = Section()
    if not ctx.db.execute("SELECT to_regclass('guest_qualifications') IS NOT NULL AS ok"
                          ).fetchone()["ok"]:
        s.lines.append("table absente (migration 057 non appliquée)")
        return s
    rows = ctx.db.execute(
        """SELECT DISTINCT ON (country_code) country_code, finished_at, verdict,
                  cost_cts, state
             FROM guest_qualifications WHERE state IN ('done', 'stopped')
            ORDER BY country_code, finished_at DESC NULLS LAST""").fetchall()
    opened: set[str] = set()
    if ctx.db.execute("SELECT to_regclass('guest_countries') IS NOT NULL AS ok"
                      ).fetchone()["ok"]:
        opened = {r["country_code"] for r in ctx.db.execute(
            "SELECT country_code FROM guest_countries WHERE status = 'open'")}
    if not rows:
        s.lines.append("aucun passage terminé")
    for r in rows:
        when = _fmt_dt(r["finished_at"]) if r["finished_at"] else "?"
        verdict = (r["verdict"] or "?").replace("_", " ")
        line = (f"{r['country_code']} — {when} — verdict {verdict.upper()}, "
                f"{float(r['cost_cts'] or 0):.2f} ct"
                + (" (arrêté par le plafond)" if r["state"] == "stopped" else "")
                + (" — pays OUVERT" if r["country_code"] in opened else ""))
        s.lines.append(line)
        if r["verdict"] == "rouge" and r["country_code"] in opened:
            s.alerts.append(f"qualification : {r['country_code']} est OUVERT et son dernier "
                            "passage est ROUGE (rapport : backend/var/qualification/)")
    running = ctx.db.execute(
        """SELECT country_code, started_at FROM guest_qualifications
            WHERE state = 'running' ORDER BY started_at""").fetchall()
    for r in running:
        s.lines.append(f"{r['country_code']} — passage en cours ou interrompu depuis "
                       f"{_fmt_dt(r['started_at'])} (reprise : ops/qualify_country.py "
                       f"{r['country_code']} --run)")
    return s


@check("Mémoire par lieu")
def check_place_memory(ctx: Context) -> Section:
    """V2-99b — ce que la mémoire par lieu contient, et ce qu'elle a apporté au dernier
    guide voyageur généré. Informatif : aucune alerte."""
    s = Section()
    if not ctx.db.execute("SELECT to_regclass('place_memory') IS NOT NULL AS ok"
                          ).fetchone()["ok"]:
        s.lines.append("table absente (migration 052 non appliquée)")
        return s
    backend = str(ctx.app_dir / "backend")
    if backend not in sys.path:
        sys.path.insert(0, backend)
    from enrich import place_memory   # noqa: PLC0415
    st = place_memory.stats(ctx.db)
    oldest = st.get("oldest_days")
    s.lines.append(f"lieux en mémoire {st['places']} (commerce {st['commerce']}, "
                   f"stable {st['stable']}) — dont « rien à dire » {st['empty']}, "
                   f"invalidés {st['invalidated']} ; traductions {st['translations']}")
    s.lines.append("plus ancien : " + (f"{float(oldest):.0f} j" if oldest is not None
                                       else "—")
                   + f" ; périmés par l'âge {st['stale_age']}, par la version "
                     f"{st['stale_version']}")
    # V2-99c : traductions de coups de cœur (picks éditoriaux) en mémoire.
    has_picks = ctx.db.execute(
        "SELECT to_regclass('editorial_pick_translations') IS NOT NULL AS ok"
    ).fetchone()["ok"]
    if has_picks:
        from enrich import pick_memory   # noqa: PLC0415
        kst = pick_memory.stats(ctx.db)
        s.lines.append(f"coups de cœur traduits en mémoire {kst['translations']} "
                       f"({kst['picks']} picks ; ancienne version "
                       f"{kst['translations_old_version']})")
    else:
        s.lines.append("coups de cœur traduits : table absente (migration 053 non "
                       "appliquée)")
    job = ctx.db.execute(
        """SELECT property_id, steps FROM enrichment_jobs WHERE trigger = 'guest'
            ORDER BY started_at DESC NULLS LAST LIMIT 1""").fetchone()
    if not job:
        s.lines.append("dernier guide voyageur : aucun")
        return s
    pm = ((job["steps"] or {}).get("describe_pois") or {}).get("place_memory")
    if pm:
        reused = int(pm.get("reused", 0)) + int(pm.get("reused_empty", 0))
        s.lines.append(f"dernier guide voyageur : descriptions reprises {reused} "
                       f"(dont « rien à dire » {pm.get('reused_empty', 0)}) / demandées "
                       f"{pm.get('asked', 0)}, écrites {pm.get('written', 0)}")
    else:
        s.lines.append("dernier guide voyageur : descriptions — pas de trace mémoire "
                       "(généré avant V2-99b ou interrupteur à 0)")
    tr = ctx.db.execute(
        """SELECT steps FROM enrichment_jobs WHERE trigger = 'translate'
              AND property_id = %s ORDER BY started_at DESC NULLS LAST LIMIT 1""",
        (job["property_id"],)).fetchone()
    t = ((tr or {}).get("steps") or {}).get("translate") or {}
    if t.get("segments") is not None:
        tpm = t.get("place_memory") or {}
        s.lines.append(f"  traductions de lieux reprises {tpm.get('reused', 0)} / "
                       f"segments envoyés : lieux {t['segments'].get('pois', 0)}, "
                       f"sections {t['segments'].get('sections', 0)} ; mémorisées "
                       f"{tpm.get('written', 0)}")
        kpm = t.get("pick_memory")
        if kpm is not None and "comments" in t["segments"]:
            s.lines.append(f"  coups de cœur repris {kpm.get('reused', 0)} / envoyés "
                           f"{t['segments'].get('comments', 0)} ; mémorisés "
                           f"{kpm.get('written', 0)}"
                           + (f" ; erreur {kpm['error']}" if kpm.get("error") else ""))
        else:
            s.lines.append("  coups de cœur : pas de trace mémoire (traduit avant "
                           "V2-99c ou interrupteur à 0)")
    else:
        s.lines.append("  traductions : pas de trace mémoire")
    return s


# V2-98 — fiches que les guides publiés MONTRERAIENT avec un défaut de contenu. La
# recette rejoue la passe d'affichage réelle (`content_rules.prepare_guide_pois`) sur la
# base : un défaut qui survit à cette passe est un défaut que le voyageur voit.
CONTENT_SQL = """
    SELECT pr.id AS property_id, pr.country_code, pr.guest_guide, pr.city,
           p.name, p.category_code, p.source, p.phone, p.human_fields,
           p.completion_meta->>'_name_local' AS name_local,
           p.completion_meta->>'_name_latin' AS name_latin,
           EXISTS (SELECT 1 FROM poi_reviews r WHERE r.poi_id = p.id
                    AND r.state = 'pending') AS review_pending
      FROM pois p JOIN properties pr ON pr.id = p.property_id
     WHERE pr.status = 'published' AND p.status IN ('approved', 'edited')"""


def content_counts(rows: list[dict]) -> dict:
    """Compte, par défaut, les fiches EN BASE et celles qui restent AFFICHÉES après la
    passe d'affichage. PURE (hors import du module de règles)."""
    from enrich import content_rules as cr   # noqa: PLC0415
    by_prop: dict = {}
    for r in rows:
        by_prop.setdefault(r["property_id"], []).append(dict(r))
    c = {"phone_base": 0, "phone_shown": 0, "local_base": 0, "local_shown": 0,
         "market_base": 0, "market_shown": 0, "market_pending": 0,
         "phone_refused": []}

    def market_bad(p, human) -> bool:
        return (p["category_code"] == "market" and p.get("source") == "osm"
                and "category_code" not in human
                and bool(cr.market_name_rule({"amenity": "marketplace",
                                              "name": p.get("name")})))
    for pois in by_prop.values():
        cc, guest = pois[0]["country_code"], bool(pois[0]["guest_guide"])
        human = {id(p): tuple(p.get("human_fields") or ()) for p in pois}
        for p in pois:
            h = human[id(p)]
            refused = (p["phone"] is not None and "phone" not in h
                       and not cr.plausible_phone(p["phone"], cc, p["category_code"]))
            c["phone_base"] += refused
            if refused:   # V2-98b : chaque refus se VOIT (un refus à tort aussi)
                c["phone_refused"].append((p["name"], cc, p["phone"]))
            c["local_base"] += bool(p["name_local"]) and not cr.local_name_allowed(
                p["name_local"], cc)
            c["market_base"] += market_bad(p, h)
        shown = cr.prepare_guide_pois(pois, country_code=cc, guest_guide=guest)
        for p in shown:
            h = human[id(p)]
            c["phone_shown"] += (p["phone"] is not None and "phone" not in h
                                 and not cr.plausible_phone(p["phone"], cc,
                                                            p["category_code"]))
            c["local_shown"] += bool(p["name_local"]) and not cr.local_name_allowed(
                p["name_local"], cc)
            if market_bad(p, h):
                if p.get("review_pending"):
                    c["market_pending"] += 1   # demande au propriétaire en cours
                else:
                    c["market_shown"] += 1
    return c


@check("Contenu")
def check_content(ctx: Context) -> Section:
    s = Section()
    backend = str(ctx.app_dir / "backend")
    if backend not in sys.path:
        sys.path.insert(0, backend)
    c = content_counts(ctx.db.execute(CONTENT_SQL).fetchall())
    s.lines.append(f"téléphones invraisemblables affichés {c['phone_shown']} "
                   f"(en base {c['phone_base']})")
    s.lines.append(f"noms locaux hors de propos affichés {c['local_shown']} "
                   f"(en base {c['local_base']}, masqués à l'affichage)")
    s.lines.append(f"marchés hors critères affichés {c['market_shown']}"
                   + (f" — {c['market_pending']} en attente du propriétaire"
                      if c["market_pending"] else ""))
    # V2-98b : la liste des numéros refusés (nom, pays, numéro) à chaque recette — un
    # vrai numéro refusé à tort (constat 3/12 : la Police cantonale vaudoise) se voit.
    for name, cc, phone in sorted(c["phone_refused"], key=lambda t: (t[1] or "", t[0] or "")):
        s.lines.append(f"  téléphone refusé : « {name} » ({cc or '?'}) {phone}")
    if c["phone_base"]:
        s.lines.append("  → rattrapage : ops/fix_implausible_phones.py --apply")
    for key, label in (("phone_shown", "téléphone(s) invraisemblable(s)"),
                       ("local_shown", "nom(s) local(aux) hors de propos"),
                       ("market_shown", "marché(s) hors critères")):
        if c[key]:
            s.alerts.append(f"contenu : {c[key]} {label} affiché(s)")
    return s


@check("Watchdog")
def check_watchdog(ctx: Context) -> Section:
    """Relances automatiques ET épisodes « injoignable de l'extérieur » (OPS-9), comptés
    et signalés SÉPARÉMENT : une relance dit « l'application est tombée », un épisode
    injoignable dit « le réseau du serveur a manqué, l'application répondait ». Une
    ligne d'historique sans `type` (d'avant OPS-9) est une relance."""
    s = Section()
    path = Path(ctx.get("CASAGUIDE_WATCHDOG_HISTORY",
                        "/var/lib/casaguide/watchdog-restarts.jsonl"))
    if not path.exists():
        s.lines.append("historique absent (aucun redémarrage automatique enregistré "
                       "depuis OPS-8)")
        return s
    events = []
    for line in (_read_text(path) or "").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            e.setdefault("type", "restart")
            events.append(e)
    if not events:
        s.lines.append("aucun redémarrage automatique enregistré")
        return s
    cutoff = ctx.now.timestamp() - WATCHDOG_WINDOW_D * 86400

    def _when(e):
        return _dt.datetime.fromtimestamp(float(e.get("at") or 0)).astimezone()

    restarts = [e for e in events if e["type"] == "restart"]
    if restarts:
        recent = [e for e in restarts if float(e.get("at") or 0) >= cutoff]
        last = restarts[-1]
        s.lines.append(f"relances : dernier redémarrage automatique : "
                       f"{_fmt_dt(_when(last))} ({last.get('service')}) — "
                       f"{len(recent)} sur {WATCHDOG_WINDOW_D} jours")
        if recent:
            s.alerts.append(f"watchdog : {len(recent)} redémarrage(s) automatique(s) en "
                            f"{WATCHDOG_WINDOW_D} jours, dernier le "
                            f"{_fmt_dt(_when(recent[-1]))}")
    else:
        s.lines.append("relances : aucun redémarrage automatique enregistré")

    eps = [e for e in events if e["type"] == "unreachable"]
    if eps:
        recent = [e for e in eps if float(e.get("at") or 0) >= cutoff]
        last = eps[-1]
        start = _dt.datetime.fromtimestamp(float(last.get("start") or 0)).astimezone()
        dur = _fmt_duration(float(last.get("duration_s") or 0))
        total = _fmt_duration(sum(float(e.get("duration_s") or 0) for e in recent))
        s.lines.append(f"injoignable de l'extérieur (application saine en local) : "
                       f"dernier épisode {_fmt_dt(start)} → {_fmt_dt(_when(last))} "
                       f"({dur}) — {len(recent)} sur {WATCHDOG_WINDOW_D} jours, "
                       f"{total} au total")
        if recent:
            r = recent[-1]
            s.alerts.append(f"réseau : {len(recent)} épisode(s) injoignable(s) de "
                            f"l'extérieur en {WATCHDOG_WINDOW_D} jours (sans relance, "
                            f"application saine), dernier le {_fmt_dt(_when(r))}, "
                            f"durée {_fmt_duration(float(r.get('duration_s') or 0))}")
    else:
        s.lines.append("injoignable de l'extérieur : aucun épisode enregistré")
    return s


def _fmt_duration(seconds: float) -> str:
    """« 45 s », « 30 min », « 2 h 05 » (même forme que ops/watchdog.fmt_duration)."""
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec} s"
    m = sec // 60
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d}"


# ── Lecture de fichiers (jamais d'écriture) ──────────────────────────────────

def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(_read_text(path) or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _meminfo(path: Path) -> tuple[int, int] | None:
    txt = _read_text(path)
    if not txt:
        return None
    vals = {}
    for line in txt.splitlines():
        k, _, v = line.partition(":")
        if v.strip():
            vals[k] = int(v.split()[0])
    if "MemTotal" in vals and "MemAvailable" in vals:
        return vals["MemTotal"], vals["MemAvailable"]
    return None


# ── Rapport ──────────────────────────────────────────────────────────────────

def report(ctx: Context, checks=None) -> tuple[str, list[str]]:
    out = [f"══ RECETTE Holaguia — {ctx.now.astimezone(REPORT_TZ):%d/%m/%Y %H:%M} "
           "(heure de Madrid) ══"]
    alerts: list[str] = []
    for title, fn in (checks or CHECKS):
        try:
            sec = fn(ctx)
        except Exception as exc:  # noqa: BLE001 — une vérification ne casse pas les autres
            sec = Section([f"indisponible ({type(exc).__name__})"],
                          [f"{title.lower()} : vérification indisponible "
                           f"({type(exc).__name__})"])
            if ctx._conn is not None:
                try:
                    ctx._conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
        out.append(f"── {title}")
        out.extend(f"  {line}" for line in sec.lines)
        alerts.extend(sec.alerts)
    out.append("── À REGARDER")
    out.extend(f"  ⚠ {a}" for a in alerts) if alerts else out.append("  rien à signaler")
    return "\n".join(out), alerts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Recette en lecture seule (OPS-8).")
    ap.add_argument("--env-file", help="chemin d'un .env (défaut backend/.env)")
    args = ap.parse_args(argv)
    opsenv.load_env(args.env_file)
    ctx = Context(app_dir=Path(os.environ.get("CASAGUIDE_APP_DIR") or _HERE.parent),
                  env=dict(os.environ), now=_dt.datetime.now().astimezone())
    try:
        text, alerts = report(ctx)
    except Exception as exc:  # noqa: BLE001
        print(f"recette : erreur ({type(exc).__name__})", file=sys.stderr)
        return 2
    finally:
        ctx.close()
    print(text)
    return 1 if alerts else 0


if __name__ == "__main__":
    raise SystemExit(main())
