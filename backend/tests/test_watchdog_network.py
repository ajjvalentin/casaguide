"""OPS-9 — le chien de garde ne relance pas l'application quand c'est le réseau qui
manque.

Constat des 9 et 10/12 : cinq relances de `casaguide` pour « injoignable
(ConnectError) » alors que l'application n'était jamais tombée — la machine avait
perdu son adresse DHCP après les mises à jour automatiques (retour à 07:16:57 le
10/12). La sonde publique seule ne distingue pas une panne de l'application d'une
coupure du réseau : on sonde désormais l'application EN LOCAL avant de relancer.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
import recette  # noqa: E402
import watchdog as wd  # noqa: E402

UTC = dt.timezone.utc
CONNECT = wd.Probe(False, "injoignable (ConnectError)")
OK = wd.Probe(True)


def _ts(day, h, m, s=0):
    return dt.datetime(2026, 12, day, h, m, s, tzinfo=UTC).timestamp()


def _fresh():
    return wd.load_state("/nulle/part/etat.json")      # état de départ réel


# ── La suite RÉELLE du 10/12, rejouée sur `decide` ───────────────────────────

def test_replay_of_10_12_never_restarts_and_records_one_episode():
    """Sonde publique en ConnectError pendant 30 passages (06:46:57 → 07:15:57),
    application et Caddy sains en local, retour du réseau à 07:16:57 (DHCP)."""
    state, restarts, opened, closed = _fresh(), [], [], []
    first = _ts(10, 6, 46, 57)
    for i in range(30):
        d = wd.decide(state, public=CONNECT, app=OK, caddy_ok=True,
                      now=first + 60 * i, threshold=3, cooldown_s=600)
        restarts += [d.restart] if d.restart else []
        opened += [i] if d.opened else []
        assert d.closed is None
        state = d.state
    assert restarts == []                        # zéro relance (il y en avait 3)
    assert opened == [2]                         # ouvert au 3e échec, une seule fois
    assert state["failures"] == 0                # aucune panne locale comptée
    assert state["unreachable"]["since"] == first
    assert state["unreachable"]["count"] == 30

    back = _ts(10, 7, 16, 57)
    d = wd.decide(state, public=OK, app=OK, caddy_ok=True, now=back,
                  threshold=3, cooldown_s=600)
    closed = d.closed
    assert d.restart is None
    assert closed["start"] == first and closed["end"] == back
    assert closed["duration_s"] == 30 * 60      # 06:46:57 → 07:16:57
    assert wd.fmt_duration(closed["duration_s"]) == "30 min"
    assert closed["detail"] == "injoignable (ConnectError)"
    assert d.state == {"failures": 0, "last_restart": None, "unreachable": None}


def test_replay_through_run_once_mails_and_records(tmp_path):
    """Même suite par l'orchestrateur : e-mail d'ouverture impossible (pas de
    réseau) → envoyé à la fermeture, puis celui de fermeture ; une ligne
    `unreachable` dans l'historique ; aucune relance."""
    hist = tmp_path / "watchdog-restarts.jsonl"
    sent, restarts, net = [], [], {"up": False}

    def mail(kind, ep, now):
        if not net["up"]:
            raise OSError("Network is unreachable")
        sent.append((kind, now))

    state, first = _fresh(), _ts(10, 6, 46, 57)
    for i in range(31):
        net["up"] = i == 30
        state = wd.run_once(
            state, probe_public=lambda: OK if net["up"] else CONNECT,
            probe_app=lambda: OK, probe_caddy=lambda: OK,
            restart=restarts.append, notify=lambda r, n: None,
            now=first + 60 * i, threshold=3, cooldown_s=600,
            notify_unreachable=mail,
            record_unreachable=lambda ep: wd.append_unreachable(str(hist), ep))
    assert restarts == []
    back = _ts(10, 7, 16, 57)
    assert sent == [("open", back), ("close", back)]
    rows = wd.read_history(hist.read_text())
    assert rows == [{"type": "unreachable", "at": back, "start": first, "end": back,
                     "duration_s": 1800.0, "detail": "injoignable (ConnectError)"}]
    assert state["unreachable"] is None


def test_open_mail_sent_as_soon_as_network_allows_never_twice():
    """L'e-mail d'ouverture part dès qu'un passage y arrive, et une seule fois."""
    sent, attempts = [], {"n": 0}

    def mail(kind, ep, now):
        attempts["n"] += 1
        if attempts["n"] < 3:                       # deux échecs, puis ça passe
            raise OSError("smtp")
        sent.append(kind)

    state = _fresh()
    for i in range(8):
        state = wd.run_once(state, probe_public=lambda: CONNECT,
                            probe_app=lambda: OK, probe_caddy=lambda: OK,
                            restart=lambda s: None, notify=lambda r, n: None,
                            now=1000 + 60 * i, threshold=3, cooldown_s=600,
                            notify_unreachable=mail)
    assert sent == ["open"] and state["unreachable"]["notified"] is True
    state = wd.run_once(state, probe_public=lambda: OK, probe_app=lambda: OK,
                        probe_caddy=lambda: OK, restart=lambda s: None,
                        notify=lambda r, n: None, now=2000, threshold=3,
                        cooldown_s=600, notify_unreachable=mail)
    assert sent == ["open", "close"]                # pas de second « open »


def test_mail_impossible_pass_finishes_and_episode_is_recorded(tmp_path):
    hist = tmp_path / "h.jsonl"

    def boom(*_a):
        raise RuntimeError("smtp down")

    state = _fresh()
    for i, public in enumerate([CONNECT] * 4 + [OK]):
        state = wd.run_once(state, probe_public=lambda p=public: p,
                            probe_app=lambda: OK, probe_caddy=lambda: OK,
                            restart=lambda s: None, notify=lambda r, n: None,
                            now=100.0 + 60 * i, threshold=3, cooldown_s=600,
                            notify_unreachable=boom,
                            record_unreachable=lambda ep: wd.append_unreachable(
                                str(hist), ep))
    rows = wd.read_history(hist.read_text())
    assert len(rows) == 1 and rows[0]["type"] == "unreachable"
    assert rows[0]["duration_s"] == 240.0
    assert state["unreachable"] is None


def test_isolated_misses_open_no_episode():
    """Deux ratés publics puis un succès : rien à consigner, aucun e-mail."""
    sent, recorded, state = [], [], _fresh()
    for i, public in enumerate([CONNECT, CONNECT, OK]):
        state = wd.run_once(state, probe_public=lambda p=public: p,
                            probe_app=lambda: OK, probe_caddy=lambda: OK,
                            restart=lambda s: None, notify=lambda r, n: None,
                            now=10.0 * i, threshold=3, cooldown_s=600,
                            notify_unreachable=lambda *a: sent.append(a),
                            record_unreachable=recorded.append)
    assert sent == [] and recorded == []


# ── Comportement inchangé quand la panne est LOCALE ──────────────────────────

def test_local_app_failing_three_times_restarts_casaguide():
    restarts, notes, state = [], [], _fresh()
    for i in range(3):
        state = wd.run_once(state, probe_public=lambda: CONNECT,
                            probe_app=lambda: wd.Probe(False, "injoignable (ConnectError)"),
                            probe_caddy=lambda: OK, restart=restarts.append,
                            notify=lambda r, n: notes.append(r),
                            now=1000 + 60 * i, threshold=3, cooldown_s=600)
    assert restarts == ["casaguide"]
    assert notes == ["3 échecs consécutifs /health (injoignable (ConnectError)) "
                     "→ casaguide redémarré"]
    assert state["last_restart"] == 1120


def test_local_app_failure_same_cooldown_as_before():
    restarts, state = [], _fresh()
    for i in range(12):                              # 12 min de panne locale
        state = wd.run_once(state, probe_public=lambda: CONNECT,
                            probe_app=lambda: wd.Probe(False, "503 database: X"),
                            probe_caddy=lambda: OK, restart=restarts.append,
                            notify=lambda r, n: None, now=60.0 * i,
                            threshold=3, cooldown_s=600)
    # 3e échec (t=120) ; le suivant attend 600 s ET 3 échecs : t=720 au plus tôt.
    assert restarts == ["casaguide"]
    state = wd.run_once(state, probe_public=lambda: CONNECT,
                        probe_app=lambda: wd.Probe(False, "503 database: X"),
                        probe_caddy=lambda: OK, restart=restarts.append,
                        notify=lambda r, n: None, now=720.0, threshold=3,
                        cooldown_s=600)
    assert restarts == ["casaguide", "casaguide"]


def test_local_caddy_failing_restarts_caddy():
    restarts, state = [], _fresh()
    for i in range(3):
        state = wd.run_once(state, probe_public=lambda: CONNECT,
                            probe_app=lambda: OK,
                            probe_caddy=lambda: wd.Probe(False, "ConnectError"),
                            restart=restarts.append, notify=lambda r, n: None,
                            now=60.0 * i, threshold=3, cooldown_s=600)
    assert restarts == ["caddy"]


def test_caddy_not_probed_when_app_is_down():
    calls = []
    wd.run_once(_fresh(), probe_public=lambda: CONNECT,
                probe_app=lambda: wd.Probe(False, "x"),
                probe_caddy=lambda: calls.append(1) or OK,
                restart=lambda s: None, notify=lambda r, n: None, now=1.0)
    assert calls == []


def test_healthy_tick_probes_nothing_locally():
    calls = []
    wd.run_once(_fresh(), probe_public=lambda: OK,
                probe_app=lambda: calls.append("app") or OK,
                probe_caddy=lambda: calls.append("caddy") or OK,
                restart=lambda s: None, notify=lambda r, n: None, now=1.0)
    assert calls == []


def test_network_outage_does_not_prime_the_restart_counter():
    """Après 20 min de coupure (application saine), UN échec local ne relance pas :
    le compteur de panne locale part de zéro."""
    restarts, state = [], _fresh()
    for i in range(20):
        state = wd.run_once(state, probe_public=lambda: CONNECT, probe_app=lambda: OK,
                            probe_caddy=lambda: OK, restart=restarts.append,
                            notify=lambda r, n: None, now=60.0 * i)
    state = wd.run_once(state, probe_public=lambda: CONNECT,
                        probe_app=lambda: wd.Probe(False, "x"), probe_caddy=lambda: OK,
                        restart=restarts.append, notify=lambda r, n: None, now=1200.0)
    assert restarts == [] and state["failures"] == 1
    assert state["unreachable"]["open"] is True      # l'épisode ouvert continue


def test_old_state_file_without_episode_key_is_read():
    d = wd.decide({"failures": 2, "last_restart": None}, public=CONNECT, app=OK,
                  caddy_ok=True, now=5.0, threshold=3, cooldown_s=600)
    assert d.restart is None and d.state["unreachable"]["count"] == 1


# ── Sonde locale : adresse réglable, sans toucher aux services ───────────────

def test_local_probe_targets_uvicorn_as_declared_by_the_service():
    unit = (ROOT / "ops" / "casaguide.service").read_text(encoding="utf-8")
    assert "--host 127.0.0.1 --port 8000" in unit
    assert wd.APP_LOCAL_URL == "http://127.0.0.1:8000/health"


def test_local_probe_url_is_configurable(monkeypatch):
    import importlib
    monkeypatch.setenv("CASAGUIDE_WATCHDOG_APP_URL", "http://127.0.0.1:9999/health")
    try:
        assert importlib.reload(wd).APP_LOCAL_URL == "http://127.0.0.1:9999/health"
    finally:
        monkeypatch.delenv("CASAGUIDE_WATCHDOG_APP_URL")
        importlib.reload(wd)


def test_default_unreachable_mails_use_existing_mailer(monkeypatch):
    from api import deps
    from api.config import settings
    sent = []

    class M:
        def send(self, to, email, *, bcc=None):
            sent.append((to, email))
    monkeypatch.setattr(deps, "build_mailer", lambda: M())
    monkeypatch.setattr(settings, "ops_alert_email", "ops@example.test")
    first, back = _ts(10, 6, 46, 57), _ts(10, 7, 16, 57)
    wd._default_notify_unreachable(
        "open", {"since": first, "detail": "injoignable (ConnectError)"}, first)
    wd._default_notify_unreachable(
        "close", {"start": first, "end": back, "duration_s": 1800.0}, back)
    (_, o), (_, c) = sent
    assert "injoignable de l'extérieur" in o.subject
    assert "10/12/2026 06:46:57 UTC" in o.text and "ConnectError" in o.text
    assert "30 min" in c.subject and "07:16:57" in c.text
    assert "Holaguia" in o.text and "HolaGuia" not in o.text + c.text


# ── Historique typé et recette ───────────────────────────────────────────────

# Le fichier RÉEL de production au 10/12 (§ 1 de la mission) : cinq lignes, sans type.
_REAL = [(9, 6, 49, 0), (9, 6, 59, 4), (10, 6, 48, 50), (10, 6, 58, 59), (10, 7, 9, 9)]
_REASON = ("3 échecs consécutifs /health (injoignable (ConnectError)) "
           "→ casaguide redémarré")


def _write_real(path: Path):
    path.write_text("".join(json.dumps({"at": _ts(*t), "service": "casaguide",
                                        "reason": _REASON}, ensure_ascii=False) + "\n"
                            for t in _REAL), encoding="utf-8")


def _watchdog_section(path: Path, now: dt.datetime):
    ctx = recette.Context(app_dir=ROOT, env={"CASAGUIDE_WATCHDOG_HISTORY": str(path)},
                          now=now)
    return recette.check_watchdog(ctx)


def test_untyped_history_lines_read_as_restarts(tmp_path):
    p = tmp_path / "h.jsonl"
    _write_real(p)
    rows = wd.read_history(p.read_text())
    assert [r["type"] for r in rows] == ["restart"] * 5


def test_recette_on_the_real_five_line_file(tmp_path):
    p = tmp_path / "watchdog-restarts.jsonl"
    _write_real(p)
    s = _watchdog_section(p, dt.datetime(2026, 12, 10, 9, 0, tzinfo=UTC))
    # 07:09:09 UTC = 08:09 à Madrid (heure du rapport).
    assert s.lines == [
        "relances : dernier redémarrage automatique : 10/12 08:09 (casaguide) — "
        "5 sur 7 jours",
        "injoignable de l'extérieur : aucun épisode enregistré"]
    assert s.alerts == ["watchdog : 5 redémarrage(s) automatique(s) en 7 jours, "
                        "dernier le 10/12 08:09"]


def test_recette_separates_restarts_from_unreachable_episodes(tmp_path):
    p = tmp_path / "watchdog-restarts.jsonl"
    _write_real(p)
    wd.append_unreachable(str(p), {"start": _ts(11, 6, 46, 57), "end": _ts(11, 7, 16, 57),
                                   "duration_s": 1800.0,
                                   "detail": "injoignable (ConnectError)"})
    s = _watchdog_section(p, dt.datetime(2026, 12, 11, 9, 0, tzinfo=UTC))
    assert s.lines[0].endswith("5 sur 7 jours")       # l'épisode n'est PAS une relance
    assert s.lines[1] == ("injoignable de l'extérieur (application saine en local) : "
                          "dernier épisode 11/12 07:46 → 11/12 08:16 (30 min) — 1 sur "
                          "7 jours, 30 min au total")
    assert s.alerts == [
        "watchdog : 5 redémarrage(s) automatique(s) en 7 jours, dernier le 10/12 08:09",
        "réseau : 1 épisode(s) injoignable(s) de l'extérieur en 7 jours (sans relance, "
        "application saine), dernier le 11/12 08:16, durée 30 min"]


def test_recette_old_events_outside_window_are_not_flagged(tmp_path):
    p = tmp_path / "watchdog-restarts.jsonl"
    _write_real(p)
    wd.append_unreachable(str(p), {"start": _ts(10, 6, 46, 57), "end": _ts(10, 7, 16, 57),
                                   "duration_s": 1800.0, "detail": ""})
    s = _watchdog_section(p, dt.datetime(2026, 12, 20, 9, 0, tzinfo=UTC))
    assert s.alerts == []
    assert "0 sur 7 jours" in s.lines[0] and "0 sur 7 jours" in s.lines[1]
