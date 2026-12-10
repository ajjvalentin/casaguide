#!/usr/bin/env python3
"""Watchdog local d'Holaguia — supervision & auto-guérison (OPS-3).

Incident du 01/09 : holaguia.com injoignable ~36 min pour le propriétaire, et à
chaud personne ne savait si le serveur était tombé ou si c'était la box. La leçon,
indépendante de la cause : **voir de l'extérieur**, et **guérir seul** quand c'est
bien le serveur.

Ce script, déclenché chaque minute par un timer systemd (patron
`casaguide-send-guides`), sonde `/health` PAR CADDY (`https://holaguia.com/health`,
le chemin réel du client) avec un délai court. Après `THRESHOLD` (3) échecs
CONSÉCUTIFS → `systemctl restart casaguide` (et si Caddy lui-même ne répond pas
localement → `restart caddy`), journal en clair, **email au propriétaire** (mailer
Infomaniak existant), puis **cooldown** de 10 min pour ne jamais boucler. Le
compteur d'échecs revient à zéro au premier succès.

Le cœur (`decide`) est PUR (aucune E/S) ; l'orchestration (`run_once`) reçoit sonde
et actions par INJECTION → entièrement testable sans réseau ni systemd. Le compteur
d'échecs consécutifs survit d'une minute à l'autre dans un petit fichier d'état
(`/run/…`, tmpfs — remis à zéro au reboot, ce qui est correct).

OPS-9 (10/12) : la sonde publique seule ne distingue pas une panne de l'application
d'une coupure du réseau — cinq relances inutiles les 9 et 10/12 (DHCP perdu après les
mises à jour automatiques ; l'application n'était jamais tombée). Quand la sonde
publique échoue, le watchdog sonde désormais l'application EN LOCAL
(`http://127.0.0.1:8000/health`, sans Caddy ni réseau) puis Caddy en local : seule une
panne LOCALE déclenche une relance ; si tout répond en local, c'est un épisode
« injoignable de l'extérieur » — aucune relance, un e-mail à l'ouverture (quand le
réseau le permet, sinon à la fermeture) et un à la fermeture avec la durée, une ligne
`type: unreachable` dans l'historique.

Lancement (timer systemd chaque minute, ou à la main sur le serveur en root) :

    /opt/casaguide/.venv/bin/python /opt/casaguide/ops/watchdog.py

Charge `backend/.env` lui-même (hors EnvironmentFile systemd, OPS-1).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))          # ops/ (opsenv)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))  # api.*
import opsenv  # noqa: E402

log = logging.getLogger("casaguide.watchdog")

# ── Réglages (surchageables par l'environnement) ─────────────────────────────
THRESHOLD = int(os.getenv("CASAGUIDE_WATCHDOG_THRESHOLD", "3"))   # échecs avant action
COOLDOWN_S = int(os.getenv("CASAGUIDE_WATCHDOG_COOLDOWN_S", "600"))  # 10 min anti-boucle
PROBE_TIMEOUT_S = float(os.getenv("CASAGUIDE_WATCHDOG_TIMEOUT_S", "8"))
HEALTH_URL = os.getenv("CASAGUIDE_WATCHDOG_URL", "https://holaguia.com/health")
# OPS-9 : sonde de l'application DE L'INTÉRIEUR — uvicorn écoute sur 127.0.0.1:8000
# (ops/casaguide.service), joignable par le watchdog (root, même machine) sans Caddy ni
# réseau public. Aucun port ouvert, aucun fichier de service modifié.
APP_LOCAL_URL = os.getenv("CASAGUIDE_WATCHDOG_APP_URL", "http://127.0.0.1:8000/health")
CADDY_LOCAL_URL = os.getenv("CASAGUIDE_WATCHDOG_CADDY_URL", "http://127.0.0.1:80/")
STATE_FILE = os.getenv("CASAGUIDE_WATCHDOG_STATE", "/run/casaguide-watchdog.json")
# OPS-8 : historique PERSISTANT des redémarrages automatiques (l'état ci-dessus vit en
# tmpfs et disparaît au reboot — celui du 03/12 l'aurait effacé). Une ligne JSON par
# événement, lue par ops/recette.py. OPS-9 : chaque ligne porte un `type` —
# `restart` (relance) ou `unreachable` (épisode « injoignable de l'extérieur », écrit à
# sa fermeture : début, fin, durée). Une ligne SANS type (avant OPS-9) est un `restart`.
HISTORY_FILE = os.getenv("CASAGUIDE_WATCHDOG_HISTORY",
                         "/var/lib/casaguide/watchdog-restarts.jsonl")


# ── Cœur PUR ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Probe:
    """Résultat d'une sonde : `ok` + `detail` humain en cas d'échec (« 503 base »,
    « injoignable (timeout) »…) pour le journal et l'email."""
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class Decision:
    """Verdict PUR d'un tick : quoi redémarrer (`None`/`"casaguide"`/`"caddy"`),
    l'état à persister, le message humain (vide si aucune relance), et les
    transitions d'épisode « injoignable de l'extérieur » (OPS-9) : `opened` vrai au
    tick qui OUVRE l'épisode ; `closed` = l'épisode qui vient de se FERMER
    (`start`, `end`, `duration_s`, `detail`, `notified`) ou `None`."""
    restart: str | None
    state: dict
    reason: str
    opened: bool = False
    closed: dict | None = None


def decide(state: dict, *, public: Probe, app: Probe, caddy_ok: bool, now: float,
           threshold: int = THRESHOLD, cooldown_s: int = COOLDOWN_S) -> Decision:
    """Décision PURE d'un tick à partir de l'état précédent et des sondes.

    OPS-9 — la sonde publique seule ne distingue pas une panne de l'application d'une
    coupure du réseau (10/12 : cinq relances inutiles). On décide donc sur les sondes
    LOCALES quand la publique échoue :

    * sonde publique OK → tout va bien ; compteurs à zéro ; un épisode
      « injoignable » ouvert est FERMÉ (début, fin = maintenant, durée).
    * application locale en échec → panne LOCALE : compteur +1 ; au seuil, hors
      délai entre deux relances, relance de **casaguide** (comme avant OPS-9).
    * application saine, Caddy local muet → panne LOCALE : même compteur, relance de
      **caddy**.
    * application et Caddy sains en local → **aucune relance** : c'est le réseau.
      Compteur de panne locale à zéro ; un épisode « injoignable de l'extérieur »
      démarre (début = premier tick en échec) et s'OUVRE au `threshold`-ième tick
      consécutif (un raté isolé n'ouvre rien).

    Application ET Caddy en échec → casaguide d'abord (l'application est la cause la
    plus fréquente) ; Caddy sera relancé au tick suivant le délai s'il reste muet."""
    last_restart = state.get("last_restart")
    ext = state.get("unreachable") or None

    if public.ok:
        closed = None
        if ext and ext.get("open"):
            start = float(ext["since"])
            closed = {"start": start, "end": now, "duration_s": now - start,
                      "detail": ext.get("detail", ""),
                      "notified": bool(ext.get("notified"))}
        return Decision(None, {"failures": 0, "last_restart": last_restart,
                               "unreachable": None}, "", closed=closed)

    if app.ok and caddy_ok:
        # Tout répond en local : le réseau manque. Jamais de relance.
        ext = dict(ext) if ext else {"since": now, "count": 0, "open": False,
                                     "notified": False, "detail": public.detail}
        ext["count"] = int(ext.get("count", 0)) + 1
        opened = False
        if not ext.get("open") and ext["count"] >= threshold:
            ext["open"], opened = True, True
        return Decision(None, {"failures": 0, "last_restart": last_restart,
                               "unreachable": ext}, "", opened=opened)

    # Panne LOCALE. Un épisode déjà ouvert reste ouvert (le public échoue toujours) ;
    # une série « injoignable » pas encore ouverte s'efface (la cause est locale).
    if ext and not ext.get("open"):
        ext = None
    failures = int(state.get("failures", 0)) + 1
    pending = {"failures": failures, "last_restart": last_restart, "unreachable": ext}
    if failures < threshold:
        return Decision(None, pending, "")               # pas encore le seuil
    if last_restart is not None and now - last_restart < cooldown_s:
        return Decision(None, pending, "")               # cooldown : ne jamais boucler

    if not app.ok:
        service, cause = "casaguide", (app.detail or "échec /health local")
    else:
        service, cause = "caddy", "Caddy ne répond pas localement"
    reason = (f"{failures} échecs consécutifs /health ({cause}) "
              f"→ {service} redémarré")
    return Decision(service, {"failures": 0, "last_restart": now, "unreachable": ext},
                    reason)


def run_once(state: dict, *, probe_public: Callable[[], Probe],
             probe_app: Callable[[], Probe], probe_caddy: Callable[[], Probe],
             restart: Callable[[str], None],
             notify: Callable[[str, float], None], now: float,
             threshold: int = THRESHOLD, cooldown_s: int = COOLDOWN_S,
             record: Callable[[str, str, float], None] | None = None,
             notify_unreachable: Callable[[str, dict, float], None] | None = None,
             record_unreachable: Callable[[dict], None] | None = None) -> dict:
    """Un tick complet, sondes et actions INJECTÉES (testable sans réseau ni systemd).
    Renvoie le nouvel état à persister. Ne sonde en local (application, puis Caddy si
    l'application répond) que si le public échoue (économie). Sur décision de
    redémarrage : journal humain → restart → historique → email.

    Épisode « injoignable de l'extérieur » (OPS-9) : e-mail d'ouverture tenté au tick
    d'ouverture PUIS à chaque tick tant qu'il n'est pas parti (le réseau manque,
    justement) ; s'il n'est jamais parti, envoyé à la fermeture, suivi de l'e-mail de
    fermeture (avec la durée). L'épisode est consigné dans l'historique à sa fermeture.
    Un échec d'email ou d'historique ne bloque JAMAIS le passage (best-effort)."""
    public = probe_public()
    app = caddy = Probe(True)
    if not public.ok:
        app = probe_app()
        if app.ok:                       # application muette → inutile de sonder Caddy
            caddy = probe_caddy()
    caddy_ok = caddy.ok
    decision = decide(state, public=public, app=app, caddy_ok=caddy_ok, now=now,
                      threshold=threshold, cooldown_s=cooldown_s)
    new_state = decision.state
    if decision.restart:
        log.warning("watchdog : %s", decision.reason)
        restart(decision.restart)
        if record is not None:
            try:
                record(decision.restart, decision.reason, now)
            except Exception as exc:  # noqa: BLE001 — l'historique ne bloque rien
                log.warning("watchdog : historique non écrit (%s)", exc)
        try:
            notify(decision.reason, now)
        except Exception as exc:  # noqa: BLE001 — l'alerte ne doit jamais bloquer la guérison
            log.warning("watchdog : alerte email non envoyée (%s)", exc)
    elif not public.ok and app.ok and caddy_ok:
        ext = new_state.get("unreachable") or {}
        log.warning("watchdog : /health public en échec (%s), application et Caddy "
                    "sains en local → injoignable de l'extérieur, aucune relance (%s)",
                    public.detail,
                    "épisode ouvert" if ext.get("open")
                    else f"{ext.get('count', 0)}/{threshold}")
    elif not public.ok:
        log.info("watchdog : /health en échec (public : %s ; local : %s) — %d/%d",
                 public.detail, app.detail or "application ok, Caddy muet",
                 int(new_state.get("failures", 0)), threshold)

    ext = new_state.get("unreachable")
    if decision.opened:
        log.warning("watchdog : épisode « injoignable de l'extérieur » ouvert "
                    "(depuis %s)", _fmt_utc(float(ext["since"])))
    if ext and ext.get("open") and not ext.get("notified") \
            and notify_unreachable is not None:
        if _try_notify(notify_unreachable, "open", ext, now):
            new_state = {**new_state, "unreachable": {**ext, "notified": True}}

    if decision.closed is not None:
        ep = decision.closed
        log.warning("watchdog : épisode « injoignable de l'extérieur » fermé — "
                    "%s → %s (%s)", _fmt_utc(ep["start"]), _fmt_utc(ep["end"]),
                    fmt_duration(ep["duration_s"]))
        if record_unreachable is not None:
            try:
                record_unreachable(ep)
            except Exception as exc:  # noqa: BLE001 — l'historique ne bloque rien
                log.warning("watchdog : historique non écrit (%s)", exc)
        if notify_unreachable is not None:
            if not ep.get("notified"):           # l'ouverture n'était jamais partie
                _try_notify(notify_unreachable, "open", ep, now)
            _try_notify(notify_unreachable, "close", ep, now)
    return new_state


def _try_notify(fn: Callable[[str, dict, float], None], kind: str, episode: dict,
                now: float) -> bool:
    try:
        fn(kind, episode, now)
        return True
    except Exception as exc:  # noqa: BLE001 — un e-mail ne fait jamais échouer le passage
        log.warning("watchdog : e-mail d'épisode injoignable (%s) non envoyé (%s)",
                    kind, type(exc).__name__)
        return False


def fmt_duration(seconds: float) -> str:
    """Durée lisible : « 45 s », « 30 min », « 2 h 05 »."""
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    m = s // 60
    if m < 60:
        return f"{m} min"
    return f"{m // 60} h {m % 60:02d}"


def _fmt_utc(ts: float) -> str:
    return (_dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
            .strftime("%d/%m/%Y %H:%M:%S UTC"))


# ── Persistance de l'état (compteur inter-minutes) ───────────────────────────

def load_state(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"failures": 0, "last_restart": None, "unreachable": None}


def save_state(path: str, state: dict) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state), encoding="utf-8")
    except OSError as exc:
        log.warning("watchdog : état non persisté (%s) — compteur repartira de zéro", exc)


def _append_line(path: str, row: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    try:
        os.chmod(p, 0o644)
    except OSError:
        pass


def append_history(path: str, service: str, reason: str, now: float) -> None:
    """Ajoute une relance à l'historique persistant (OPS-8, typée OPS-9). Lisible par
    `casaguide` (0644) : la recette, lancée sans droits root, le lit."""
    _append_line(path, {"type": "restart", "at": now, "service": service,
                        "reason": reason})


def append_unreachable(path: str, episode: dict) -> None:
    """Consigne un épisode « injoignable de l'extérieur » FERMÉ (OPS-9) : début, fin,
    durée (secondes), détail de la sonde publique. `at` = la fin (tri commun)."""
    _append_line(path, {"type": "unreachable", "at": episode["end"],
                        "start": episode["start"], "end": episode["end"],
                        "duration_s": round(float(episode["duration_s"]), 1),
                        "detail": episode.get("detail", "")})


def read_history(text: str) -> list[dict]:
    """Lit l'historique : une ligne JSON par événement ; ligne illisible ignorée ;
    ligne SANS `type` (d'avant OPS-9) = `restart`."""
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            row.setdefault("type", "restart")
            rows.append(row)
    return rows


# ── Sondes réelles (httpx) ───────────────────────────────────────────────────

def _probe_url_ok_any_response(url: str, timeout: float):
    """Sonde Caddy LOCAL : Caddy est vivant s'il renvoie une réponse HTTP quelconque
    (même 502 : uvicorn tombé mais Caddy debout). Seule une erreur de connexion/timeout
    signifie « Caddy ne répond pas localement »."""
    import httpx
    try:
        httpx.get(url, timeout=timeout, follow_redirects=False)
        return Probe(True)
    except Exception as exc:  # noqa: BLE001
        return Probe(False, f"{type(exc).__name__}")


def _probe_health(url: str, timeout: float) -> Probe:
    """Sonde `/health` : publique par Caddy (chemin réel du client) ou LOCALE directe
    sur uvicorn (OPS-9, `APP_LOCAL_URL`). OK = HTTP 200.
    503 → cause lue dans le JSON (« database: … ») ; autre code / erreur réseau →
    détail court."""
    import httpx
    try:
        resp = httpx.get(url, timeout=timeout, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001 — injoignable
        return Probe(False, f"injoignable ({type(exc).__name__})")
    if resp.status_code == 200:
        return Probe(True)
    detail = f"HTTP {resp.status_code}"
    try:
        reason = resp.json().get("reason")
        if reason:
            detail = f"{resp.status_code} {reason}"
    except ValueError:
        pass
    return Probe(False, detail)


# ── Actions réelles (systemd + email) ────────────────────────────────────────

def _restart_service(service: str) -> None:
    subprocess.run(["systemctl", "restart", service], check=True, timeout=60)


def _default_notify(reason: str, now: float) -> None:
    """Alerte email réelle (mailer Infomaniak existant), construite PARESSEUSEMENT :
    l'import d'`api` et du mailer n'a lieu QU'au moment d'un vrai redémarrage (rare) —
    un tick sain (chaque minute) ne charge jamais la pile api. Absent d'OPS_EMAIL →
    alerte seulement journalisée (l'auto-guérison n'en dépend pas)."""
    from api import emails
    from api.config import settings
    from api.deps import build_mailer

    if not settings.ops_alert_email:
        log.warning("watchdog : CASAGUIDE_OPS_EMAIL absent → alerte non envoyée "
                    "(journalisée seulement) : %s", reason)
        return
    when = (_dt.datetime.fromtimestamp(now, _dt.timezone.utc)
            .strftime("%d/%m/%Y %H:%M UTC"))
    build_mailer().send(settings.ops_alert_email,
                        emails.watchdog_restart_email(reason, when))
    log.info("watchdog : alerte de redémarrage envoyée à %s",
             settings.ops_alert_email)


def _default_notify_unreachable(kind: str, episode: dict, now: float) -> None:
    """E-mail d'épisode « injoignable de l'extérieur » (OPS-9) : `kind` = `open` ou
    `close`. Même construction paresseuse que `_default_notify`. Pendant l'épisode le
    réseau manque : l'envoi échoue le plus souvent et LÈVE — `run_once` le retente au
    tick suivant, ou l'envoie à la fermeture."""
    from api import emails
    from api.config import settings
    from api.deps import build_mailer

    if not settings.ops_alert_email:
        log.warning("watchdog : CASAGUIDE_OPS_EMAIL absent → e-mail d'épisode "
                    "injoignable (%s) non envoyé (journalisé seulement)", kind)
        return
    since = _fmt_utc(float(episode["start"] if "start" in episode
                           else episode["since"]))
    if kind == "open":
        mail = emails.watchdog_unreachable_open_email(
            since_utc=since, detail=episode.get("detail", ""))
    else:
        mail = emails.watchdog_unreachable_close_email(
            since_utc=since, until_utc=_fmt_utc(float(episode["end"])),
            duration=fmt_duration(float(episode["duration_s"])))
    build_mailer().send(settings.ops_alert_email, mail)
    log.info("watchdog : e-mail d'épisode injoignable (%s) envoyé à %s", kind,
             settings.ops_alert_email)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Watchdog local Holaguia : sonde /health (public + local), "
                    "redémarre le service gelé, ne relance rien quand c'est le "
                    "réseau qui manque, alerte André (OPS-3, OPS-9).")
    parser.add_argument("--env-file", help="chemin d'un .env à charger (défaut : "
                                           "backend/.env).")
    parser.add_argument("--url", default=HEALTH_URL, help="URL /health à sonder.")
    parser.add_argument("--state", default=STATE_FILE, help="fichier d'état.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    opsenv.load_env(args.env_file)

    state = load_state(args.state)
    new_state = run_once(
        state,
        probe_public=lambda: _probe_health(args.url, PROBE_TIMEOUT_S),
        probe_app=lambda: _probe_health(APP_LOCAL_URL, PROBE_TIMEOUT_S),
        probe_caddy=lambda: _probe_url_ok_any_response(CADDY_LOCAL_URL, PROBE_TIMEOUT_S),
        restart=_restart_service,
        notify=_default_notify,
        now=time.time(),
        record=lambda svc, reason, now: append_history(HISTORY_FILE, svc, reason, now),
        notify_unreachable=_default_notify_unreachable,
        record_unreachable=lambda ep: append_unreachable(HISTORY_FILE, ep))
    save_state(args.state, new_state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
