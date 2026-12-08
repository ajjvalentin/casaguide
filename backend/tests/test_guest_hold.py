"""V2-107 — Un guide incomplet n'est jamais livré comme complet : retenir, relancer, couper.

Pipeline RÉEL sur base réelle, IA bouchonnée (monde du rejeu de Dublin, `test_web_location`
— fournisseur qui refuse IE), traducteur bouchonné, mailer qui note tout. Ce qui est prouvé :
  1. Dublin rejoué par la COMMANDE (`fulfill_order_bg`) : neuf collectes perdues, relance
     immédiate réussie → guide complet, UN courriel au client, seules les collectes en
     panne repayées, aucune complétion 4c (et le témoin : le chemin non ciblé l'aurait
     payée) ; chronologie et coût simulés imprimés (`pytest -s`) ;
  2. relance immédiate en échec → `held` : jamais `complete`, aucun courriel « prêt »,
     aperçu servi (bandeau de la retenue), jamais source de copie, alerte exploitant,
     courriel d'information UNIQUE, série du coupe-circuit ;
  3. chien de garde : intervalles (10, 20, 40… min), arrêt après le 6e essai + alerte,
     livraison complète dès qu'une relance réussit (chemin réel) ;
  4. traduction incomplète après reprise : même traitement ;
  5. plancher vital manquant SANS panne : livré comme avant ;
  6. coupe-circuit : 2 retenues consécutives → `validating`, journalisé, e-mail ; un guide
     complet entre les deux remet à zéro ; réglage 0 → rien ;
  7. `CASAGUIDE_GUEST_HOLD_ON` vide : chemin d'avant (publication par le juge, alerte
     V2-104, livraison) ;
  8. guide sans panne : écritures, journal, coûts, courriels identiques retenue allumée
     ou éteinte ; `steps.hold` absent ;
  9. relance manuelle (`ops/web_failures.py --rerun --run`) : livre la commande retenue ;
     liste des commandes retenues.
"""
from __future__ import annotations

import collections
import datetime as dt
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/
sys.path.insert(0, str(ROOT / "ops"))

from api import guest_guides, guest_hold, repo  # noqa: E402
from api.config import settings as api_settings  # noqa: E402
from enrich import db as edb  # noqa: E402
from enrich import pipeline, translate, web_location  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_pipeline import PROP_LAT, PROP_LON  # noqa: E402
from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_web_ahead import CATS, COLLECTS, FakeAI, _strip  # noqa: E402
from tests.test_web_location import Refusing, owner  # noqa: E402,F401 — fixture

EMAIL_DOMAIN = "holdtest.local"
BASE = "https://holaguia.test"


class Box:
    """Mailer qui note chaque envoi : (destinataire, sujet, texte)."""

    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def send(self, to, email):
        self.sent.append((to, email.subject, email.text))

    def to(self, addr: str) -> list[tuple[str, str, str]]:
        return [m for m in self.sent if m[0] == addr]


class Tr:
    """Traducteur bouchonné : `fail_langs` lèvent (panne de traduction)."""
    fail_langs: set[str] = set()
    calls: collections.Counter = collections.Counter()

    def __init__(self, *_a, **_k):
        pass

    def translate(self, texts, *, target_lang, source_lang):
        Tr.calls[target_lang] += 1
        if target_lang in Tr.fail_langs:
            raise RuntimeError(f"traduction {target_lang} indisponible")
        return ({k: f"[{target_lang}] {v}" for k, v in texts.items()},
                {"units": len(texts), "cost_cts": 0.01 * len(texts), "calls": 1})


@pytest.fixture()
def w(owner, http_client, monkeypatch, open_countries):  # noqa: F811
    """Monde de la mission : IE ouvert (coupe-circuit), pipeline câblé sur le monde
    bouchonné, traducteur bouchonné, adresse exploitant, délais de relance d'origine."""
    open_countries("IE")
    monkeypatch.setattr(api_settings, "ops_alert_email", "ops@holdtest.local")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(translate, "ClaudeTranslator", Tr)
    monkeypatch.setattr(settings, "guest_hold_on", ("web", "translate"))
    monkeypatch.setattr(settings, "guest_hold_retry_delay_s", 600)
    monkeypatch.setattr(settings, "guest_hold_retry_factor", 2.0)
    monkeypatch.setattr(settings, "guest_hold_retry_max", 6)
    monkeypatch.setattr(settings, "guest_hold_email", True)
    monkeypatch.setattr(settings, "guest_breaker_n", 2)
    monkeypatch.setattr(settings, "shisha_enabled", False)
    Tr.fail_langs, Tr.calls = set(), collections.Counter()
    ai = FakeAI()
    ai.messages = Refusing(always=True)
    real_run = pipeline.run
    runs: list[dict] = []

    def run(pid, **kw):
        if kw.get("only_categories") is None:
            kw["only_categories"] = CATS
        kw["http_client"], kw["anthropic_client"] = http_client, ai
        runs.append({"trigger": kw.get("trigger"), "t": time.monotonic(),
                     "service_complete_only": kw.get("service_complete_only"),
                     "publish_stage": kw.get("publish_stage", "complete")})
        return real_run(pid, **kw)
    monkeypatch.setattr(pipeline, "run", run)
    started = dt.datetime.now(dt.timezone.utc)
    _reset_ie()
    yield SimpleNamespace(ai=ai, box=Box(), runs=runs, real_run=real_run)
    with psycopg.connect(settings.db_dsn) as c:
        # Par les commandes (un test antidate `created_at`), puis par date.
        pids = [r[0] for r in c.execute(
            "SELECT property_id FROM guest_guide_orders WHERE email LIKE %s "
            "AND property_id IS NOT NULL", (f"%@{EMAIL_DOMAIN}",))]
        c.execute("DELETE FROM guest_guide_orders WHERE email LIKE %s",
                  (f"%@{EMAIL_DOMAIN}",))
        c.execute("DELETE FROM properties WHERE id = ANY(%s)", (pids,))
        c.execute("DELETE FROM properties WHERE guest_guide AND country_code = 'IE' "
                  "AND created_at >= %s", (started,))
        c.commit()
    _reset_ie()


def _reset_ie():
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM guest_country_events WHERE country_code = 'IE' "
                  "AND origin = 'coupe-circuit'")
        c.execute("UPDATE guest_countries SET held_streak = 0 WHERE country_code = 'IE'")
        c.commit()


def _order(cc: str = "IE", lang: str = "fr") -> dict:
    with edb.connect() as c:
        o = repo.create_guest_order(
            c, email=f"{uuid.uuid4().hex[:8]}@{EMAIL_DOMAIN}", lang=lang, ip=None,
            city="Grangegorman", country_code=cc, address_line1="Grangegorman Lower",
            lat=PROP_LAT, lon=PROP_LON, anchor_kind="placed")
        repo.mark_guest_order_paid(c, str(o["id"]))
        c.commit()
    return dict(o)


def _fulfill(w, order: dict) -> dict:
    guest_guides.fulfill_order_bg(str(order["id"]), w.box, BASE)
    return _get_order(order["id"])


def _get_order(oid) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return dict(repo.get_guest_order(c, str(oid)))


def _prop(pid) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return c.execute("SELECT id, status, guest_stage, guide_token, published_langs "
                         "FROM properties WHERE id = %s", (str(pid),)).fetchone()


def _jobs(pid) -> list[dict]:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return list(c.execute(
            "SELECT id::text AS id, trigger, status, steps FROM enrichment_jobs "
            "WHERE property_id = %s ORDER BY created_at", (str(pid),)))


def _costs(job_id) -> dict[str, float]:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return {r["operation"]: float(r["c"]) for r in c.execute(
            "SELECT operation, sum(cost_cts) AS c FROM api_costs WHERE job_id = %s "
            "GROUP BY operation", (job_id,))}


def _origin(pid) -> dict:
    return [j for j in _jobs(pid) if j["trigger"] == "guest"][-1]


def _flip_on_relaunch(monkeypatch, w, *, clear_langs: bool = False):
    """La relance immédiate trouve le fournisseur rétabli (Dublin : le refus de IE est
    contourné par l'appel sans pays) — et, au besoin, le traducteur aussi."""
    real = guest_hold.relaunch
    seen: dict = {}

    def relaunch(pid, **kw):
        w.ai.messages.always = False
        if clear_langs:
            Tr.fail_langs = set()
        seen["sent_before"] = collections.Counter(w.ai.messages.sent)
        seen["t0"] = time.monotonic()
        out = real(pid, **kw)
        seen["sent_after"] = collections.Counter(w.ai.messages.sent)
        return out
    monkeypatch.setattr(guest_hold, "relaunch", relaunch)
    return seen


def _web_ops(costs: dict) -> set[str]:
    return {op for op in costs if web_location.is_web_step(op)}


# ── 1. Dublin rejoué : relance immédiate réussie ─────────────────────────────

def test_dublin_replay_immediate_relaunch_completes_one_email_failed_only(
        w, monkeypatch, capsys):
    seen = _flip_on_relaunch(monkeypatch, w)
    t0 = time.monotonic()
    order = _order()
    done = _fulfill(w, order)
    total_s = time.monotonic() - t0

    assert done["status"] == "done" and done["guide_token"]
    pid = str(done["property_id"])
    assert _prop(pid)["guest_stage"] == "complete"
    # UN courriel au client (« prêt »), aucun courriel d'information, aucune alerte.
    client = w.box.to(order["email"])
    assert len(client) == 1 and client[0][1] == "Votre Guide Voyageur est prêt"
    assert w.box.to("ops@holdtest.local") == []

    origin = _origin(pid)
    hold = origin["steps"]["hold"]
    failed = {p["step"] for p in hold["pannes"]}
    assert len(failed) >= 6 and all(p["kind"] == "web" for p in hold["pannes"])
    assert {p["step"] for p in hold["pannes"]} == {
        f["step"] for f in web_location.job_failures(origin["steps"])}
    imm = hold["immediate"]
    assert (imm["done"], imm["result"], imm["remaining"]) == (True, "complete", [])
    assert hold["state"] == "complete" and imm["service_complete_only"] == []
    retry = [j for j in _jobs(pid) if j["trigger"] == guest_hold.RETRY_TRIGGER]
    assert len(retry) == 1 and retry[0]["id"] == imm["job_id"]
    assert retry[0]["steps"]["web_failures"]["count"] == 0
    # Seules les collectes en panne sont refaites (les autres : mémoire de secteur) …
    called = {n for n, k in (seen["sent_after"] - seen["sent_before"]).items()
              if n in COLLECTS}
    assert called and called <= failed
    # … et seules elles sont repayées ; aucune complétion 4c.
    rcost = _costs(imm["job_id"])
    assert "service_complete" not in rcost
    assert _web_ops(rcost) <= failed
    assert retry[0]["steps"]["service_complete"]["skipped"]
    assert imm["cost_cts"] == pytest.approx(sum(rcost.values()) + 0, abs=0.5)
    # Le pipeline n'a jamais publié lui-même (l'orchestrateur décide).
    assert [r["publish_stage"] for r in w.runs] == [None, None]
    # Rapport (lu par `pytest -s`) : chronologie et coût simulés.
    first_cost = sum(_costs(origin["id"]).values())
    with capsys.disabled():
        print(f"\n[Dublin simulé, V2-107] génération : {len(failed)} collecte(s) en "
              f"panne ({', '.join(sorted(failed))}) — {first_cost:.2f} ct ; relance "
              f"immédiate ciblée : {len(called)} collecte(s) rappelée(s) "
              f"({', '.join(sorted(called))}), {imm['cost_cts']:.2f} ct "
              f"(dont complétion 4c : 0), {imm['duration_s']:.1f} s ; guide complet, "
              f"commande livrée, 1 courriel client ; durée totale simulée {total_s:.1f} s")

    # Témoin : le chemin NON ciblé (4c normale) aurait payé la complétion des fiches
    # retenues — c'est ce que coûtait `regenerate_guest_guide` (Dublin : ~280 ct).
    ctl = pipeline.run(pid, use_claude=True, trigger="guest_retry", publish_stage=None)
    assert "service_complete" in _costs(ctl["job_id"])


# ── 2. Relance immédiate en échec : la commande est retenue ──────────────────

def test_immediate_relaunch_fails_order_held_preview_kept(w):
    order = _order()
    held = _fulfill(w, order)
    assert held["status"] == "held"
    pid = str(held["property_id"])
    prop = _prop(pid)
    assert (prop["status"], prop["guest_stage"]) == ("published", "preview")
    assert held["held_at"] is not None and held["hold_attempts"] == 0
    wait = (held["hold_next_at"] - held["held_at"]).total_seconds()
    assert 590 <= wait <= 610
    assert held["delivered_at"] is None and "pays IE refusé" in held["hold_reason"]
    # Courriels : UN d'information au client (jamais « prêt »), UNE alerte exploitant.
    client = w.box.to(order["email"])
    assert [m[1] for m in client] == ["Votre Guide Voyageur — nous le finalisons"]
    assert f"/g/{prop['guide_token']}" in client[0][2]
    ops = w.box.to("ops@holdtest.local")
    assert len(ops) == 1 and "RETENU" in ops[0][1] and "web_failures.py --rerun" in ops[0][2]
    # Journal : pannes, relance faite (résultat, coût, durée), état final.
    hold = _origin(pid)["steps"]["hold"]
    assert hold["state"] == "held" and hold["immediate"]["result"] == "held"
    assert hold["immediate"]["remaining"] and "duration_s" in hold["immediate"]
    assert repo.guest_guide_held(psycopg.connect(settings.db_dsn, row_factory=dict_row),
                                 pid)
    # Jamais source de copie pour un voisin.
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        assert repo.find_recent_guest_guide_near(
            c, PROP_LAT, PROP_LON, 500, 30, country_code="IE") is None
    # Coupe-circuit : série du pays à 1 (N = 2, pas encore coupé).
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        assert c.execute("SELECT status, held_streak FROM guest_countries "
                         "WHERE country_code = 'IE'").fetchone() == {
            "status": "open", "held_streak": 1}
    # Écran : aperçu servi avec le bandeau de la retenue (sans « minute ou deux »),
    # suivi de commande sans roue, reprise client refusée sans effet.
    from api.main import app
    client_http = TestClient(app)
    page = client_http.get(f"/g/{prop['guide_token']}")
    assert page.status_code == 200
    assert "La préparation prend plus de temps que prévu" in page.text
    assert "minute ou deux" not in page.text.split('id="preview-banner"', 1)[1][:600]
    assert 'data-poll-max-s="0"' in page.text
    assert page.headers["cache-control"].startswith("no-store")
    data = client_http.get(f"/g/{prop['guide_token']}/data").json()
    assert data["property"]["guest_stage"] == "preview"
    assert data["preview"] == {"categories": [], "facts": [], "held": True}
    o = client_http.get(f"/api/guest-guides/orders/{order['token']}").json()
    assert o["status"] == "held" and o["guide_url"] is None
    assert o["preview_url"].endswith(f"/g/{prop['guide_token']}")
    r = client_http.post(f"/api/guest-guides/orders/{order['token']}/retry", json={})
    assert r.status_code == 200 and _get_order(order["id"])["status"] == "held"
    # Le guide en anglais : bandeau dans la langue du guide.
    en = client_http.get(f"/g/{prop['guide_token']}?lang=en")
    assert "Preparation is taking longer than expected" in en.text


# ── 3. Chien de garde ────────────────────────────────────────────────────────

def _due(oid):
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("UPDATE guest_guide_orders SET hold_next_at = now() - interval '1 s' "
                  "WHERE id = %s", (str(oid),))
        c.commit()


def _recover(w) -> int:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return guest_hold.recover_held_orders(c, mailer=w.box, base_url=BASE,
                                              spawn=lambda fn: fn())


def test_watchdog_intervals_stop_after_last_attempt(w, monkeypatch):
    order = _order()
    held = _fulfill(w, order)
    assert held["status"] == "held"
    n_mails = len(w.box.sent)
    calls = []
    monkeypatch.setattr(guest_hold, "relaunch_held",
                        lambda pid, **kw: calls.append(kw) or {
                            "state": "held", "pannes": [], "remaining": [
                                {"kind": "web", "step": "markets", "reason": "x"}]})
    assert _recover(w) == 0                       # pas encore dû (10 min)
    expected = [1200, 2400, 4800, 9600, 19200]    # après les essais 1…5
    for k in range(1, 7):
        _due(order["id"])
        assert _recover(w) == 1
        o = _get_order(order["id"])
        assert o["hold_attempts"] == k and o["status"] == "held"
        if k < 6:
            left = (o["hold_next_at"] - dt.datetime.now(dt.timezone.utc)).total_seconds()
            assert expected[k - 1] - 30 <= left <= expected[k - 1] + 5
            assert o["hold_exhausted_at"] is None
    assert o["hold_next_at"] is None and o["hold_exhausted_at"] is not None
    assert len(calls) == 6 and all(c["origin"] == "chien de garde" for c in calls)
    # Après le dernier essai : plus aucune relance, UNE alerte exploitant, rien au client.
    assert _recover(w) == 0
    new = w.box.sent[n_mails:]
    assert len(new) == 1 and new[0][0] == "ops@holdtest.local"
    assert "épuisées" in new[0][1]


def test_watchdog_relaunch_succeeds_delivers_complete(w):
    order = _order()
    held = _fulfill(w, order)
    pid = str(held["property_id"])
    assert held["status"] == "held"
    w.ai.messages.always = False                  # le fournisseur est rétabli
    _due(order["id"])
    assert _recover(w) == 1
    o = _get_order(order["id"])
    assert o["status"] == "done" and o["hold_next_at"] is None
    assert o["guide_token"] == _prop(pid)["guide_token"]
    assert _prop(pid)["guest_stage"] == "complete"
    client = [m[1] for m in w.box.to(order["email"])]
    assert client == ["Votre Guide Voyageur — nous le finalisons",
                      "Votre Guide Voyageur est prêt"]
    hold = _origin(pid)["steps"]["hold"]
    assert hold["state"] == "complete"
    assert [a["result"] for a in hold["attempts"]] == ["complete"]
    assert "service_complete" not in _costs(hold["attempts"][0]["job_id"])
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        assert not repo.guest_guide_held(c, pid)


# ── 4. Traduction incomplète après reprise ───────────────────────────────────

def test_translation_missing_after_retry_held_then_relaunch_completes(w, monkeypatch):
    w.ai.messages.always = False                  # aucune panne web
    Tr.fail_langs = {"es"}
    order = _order()
    held = _fulfill(w, order)
    assert held["status"] == "held"
    pid = str(held["property_id"])
    hold = _origin(pid)["steps"]["hold"]
    assert [p["kind"] for p in hold["pannes"]] == ["translate"]
    assert "es" in hold["pannes"][0]["langs"]
    assert hold["immediate"]["job_id"] is None    # traduction seule : aucun pipeline
    assert _prop(pid)["guest_stage"] == "preview"
    assert "Votre Guide Voyageur est prêt" not in [m[1] for m in w.box.sent]
    # Le traducteur revient : la relance différée livre.
    Tr.fail_langs = set()
    _due(order["id"])
    assert _recover(w) == 1
    assert _get_order(order["id"])["status"] == "done"
    assert "es" in _prop(pid)["published_langs"]


def test_translation_panne_cleared_by_immediate_relaunch(w, monkeypatch):
    w.ai.messages.always = False
    Tr.fail_langs = {"es"}
    _flip_on_relaunch(monkeypatch, w, clear_langs=True)
    order = _order()
    done = _fulfill(w, order)
    assert done["status"] == "done"
    assert [m[1] for m in w.box.to(order["email"])] == ["Votre Guide Voyageur est prêt"]


# ── 5. Plancher vital manquant SANS panne : livré comme avant ────────────────

def test_vital_floor_missing_without_panne_is_not_a_hold():
    with edb.connect() as c:
        prop = repo.create_guest_property(c, name="Guide — Village", city="Village",
                                          country_code="ES", lat=40.0, lon=-3.0)
        c.commit()
    pid = str(prop["id"])
    try:
        out = guest_hold.settle(pid, {"job_id": None, "web_failures": [],
                                      "vital_missing": ["pharmacy", "police"]}, [], None)
        assert out["state"] == "complete" and out["pannes"] == []
        assert _prop(pid)["guest_stage"] == "complete"
        q = guest_guides._build_quality({"vital_missing": ["pharmacy"]}, [], None)
        assert "équipements vitaux introuvables" in q["notes"]
    finally:
        with psycopg.connect(settings.db_dsn) as c:
            c.execute("DELETE FROM properties WHERE id = %s", (pid,))
            c.commit()


# ── 6. Coupe-circuit ─────────────────────────────────────────────────────────

def _ie() -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        row = c.execute("SELECT status, held_streak FROM guest_countries "
                        "WHERE country_code = 'IE'").fetchone()
        ev = c.execute("SELECT old_status, new_status, origin, reason FROM "
                       "guest_country_events WHERE country_code = 'IE' "
                       "AND origin = 'coupe-circuit'").fetchall()
    return {**row, "events": ev}


def test_breaker_two_consecutive_holds_close_the_country(w):
    box = Box()
    assert guest_hold.breaker_on_hold("IE", "aaaaaaaa1111", mailer=box) is False
    assert _ie()["held_streak"] == 1 and _ie()["status"] == "open"
    assert guest_hold.breaker_on_hold("IE", "bbbbbbbb2222", mailer=box) is True
    st = _ie()
    assert (st["status"], st["held_streak"]) == ("validating", 0)
    assert len(st["events"]) == 1 and st["events"][0]["origin"] == "coupe-circuit"
    assert st["events"][0]["old_status"] == "open"
    assert "coupe-circuit : 2 guide(s)" in st["events"][0]["reason"]
    assert len(box.sent) == 1 and "coupe-circuit" in box.sent[0][1]
    assert "guest_countries.py --open IE" in box.sent[0][2]
    # Fermé : une nouvelle retenue n'y change rien (le pays ne se rouvre pas seul).
    assert guest_hold.breaker_on_hold("IE", "cccccccc", mailer=box) is False
    assert _ie()["status"] == "validating"


def test_breaker_complete_guide_resets_the_streak(w):
    box = Box()
    guest_hold.breaker_on_hold("IE", "aaaaaaaa", mailer=box)
    guest_hold.breaker_on_complete("IE")
    assert _ie()["held_streak"] == 0
    assert guest_hold.breaker_on_hold("IE", "bbbbbbbb", mailer=box) is False
    assert _ie()["status"] == "open" and box.sent == []


def test_breaker_off_with_zero(w, monkeypatch):
    monkeypatch.setattr(settings, "guest_breaker_n", 0)
    box = Box()
    for _ in range(3):
        assert guest_hold.breaker_on_hold("IE", "aaaaaaaa", mailer=box) is False
    assert _ie() == {"status": "open", "held_streak": 0, "events": []}


def test_breaker_by_orders_two_held_guides_in_a_row(w):
    """Bout en bout : deux commandes IE retenues après la relance immédiate → IE en
    validation ; les commandes payées restent honorées (retenues, relancées)."""
    for _ in range(2):
        o = _fulfill(w, _order())
        assert o["status"] == "held"
        with psycopg.connect(settings.db_dsn) as c:   # le 2e guide n'est jamais copié
            c.execute("UPDATE properties SET created_at = now() - interval '40 days' "
                      "WHERE id = %s", (str(o["property_id"]),))
            c.commit()
    assert _ie()["status"] == "validating"
    assert len([m for m in w.box.sent if "coupe-circuit" in m[1]]) == 1


# ── 7. Réglage vide : chemin d'avant ─────────────────────────────────────────

def test_hold_off_is_the_previous_path(w, monkeypatch):
    monkeypatch.setattr(settings, "guest_hold_on", ())
    order = _order()
    done = _fulfill(w, order)
    assert done["status"] == "done"
    pid = str(done["property_id"])
    assert _prop(pid)["guest_stage"] == "complete"
    assert [r["publish_stage"] for r in w.runs] == ["complete"]   # le juge publie
    assert "hold" not in _origin(pid)["steps"]
    assert [m[1] for m in w.box.to(order["email"])] == ["Votre Guide Voyageur est prêt"]
    ops = w.box.to("ops@holdtest.local")
    assert len(ops) == 1 and "collecte(s) web perdue(s)" in ops[0][1]      # V2-104
    assert _ie()["held_streak"] == 0


# ── 8. Guide sans panne : équivalence ────────────────────────────────────────

def _no_ids(v):
    if isinstance(v, dict):
        return {k: _no_ids(x) for k, x in v.items() if k != "job_id"}
    if isinstance(v, list):
        return [_no_ids(x) for x in v]
    return v


def _written(pid: str, job_id: str) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        pois = sorted((r["category_code"], r["name"], r["status"], r["source"],
                       r["description_md"] or "")
                      for r in c.execute("SELECT category_code, name, status, source, "
                                         "description_md FROM pois WHERE property_id = %s",
                                         (pid,)))
        prop = c.execute("SELECT status, guest_stage, published_langs FROM properties "
                         "WHERE id = %s", (pid,)).fetchone()
        jobs = [r["trigger"] for r in c.execute(
            "SELECT trigger FROM enrichment_jobs WHERE property_id = %s "
            "ORDER BY created_at", (pid,))]
    steps = dict(_jobs(pid)[0]["steps"])
    steps.pop("timing", None)
    steps = _no_ids(steps)
    return {"pois": pois, "prop": dict(prop), "jobs": jobs,
            "steps": _strip(steps), "costs": _costs(job_id)}


def test_clean_guide_equivalent_with_hold_on_and_off(w, monkeypatch, tmp_path):
    """Le journal ENTIER est comparé, compteurs de refus compris. Les collectes partent
    une par une (plafond 1) : avec 4 à la fois, toutes celles déjà parties avant que le
    premier refus de IE soit mémorisé sont refusées puis refaites, et
    `web_location.retried_after_refusal` variait de 1 à 3 d'un passage à l'autre (échec
    3 fois sur 8, constat du 7/12) — un écart d'ordonnancement, pas de la retenue. En
    séquentiel : un seul refus, à chaque passage."""
    from tests.test_web_location import _wipe_ie
    monkeypatch.setattr(settings, "web_parallel", 1)
    w.ai.messages.always = False
    snaps, mails = [], []
    for kinds in (("web", "translate"), ()):
        _wipe_ie()
        monkeypatch.setattr(settings, "guest_hold_on", kinds)
        # Mémoire des pays refusés remise à zéro : les deux passes envoient exactement
        # les mêmes appels (même refus, même repli sans pays).
        monkeypatch.setattr(settings, "web_search_countries_file",
                            str(tmp_path / f"wsc-{len(snaps)}.json"))
        web_location.reset_process_memory()
        w.box.sent.clear()
        order = _order()
        done = _fulfill(w, order)
        assert done["status"] == "done"
        pid = str(done["property_id"])
        snaps.append(_written(pid, _origin(pid)["id"]))
        mails.append([(m[0] == order["email"], m[1]) for m in w.box.sent])
        with psycopg.connect(settings.db_dsn) as c:      # pas de copie à la 2e passe
            c.execute("DELETE FROM properties WHERE id = %s", (pid,))
            c.commit()
    assert snaps[0] == snaps[1]
    assert mails[0] == mails[1] == [(True, "Votre Guide Voyageur est prêt")]
    assert "hold" not in snaps[0]["steps"]


# ── 9. Relance manuelle et liste ─────────────────────────────────────────────

def test_manual_rerun_delivers_held_order_and_lists_it(w, monkeypatch, capsys):
    import web_failures as wf
    order = _order()
    held = _fulfill(w, order)
    pid = str(held["property_id"])
    token = _prop(pid)["guide_token"]
    assert wf.main([]) == 0
    out = capsys.readouterr().out
    assert "commande(s) RETENUE(S)" in out and token[:8] in out
    w.ai.messages.always = False
    real = guest_hold.manual_relaunch
    monkeypatch.setattr(guest_hold, "manual_relaunch",
                        lambda p, **kw: real(p, mailer=w.box, base_url=BASE, **kw))
    assert wf.main(["--rerun", token[:8], "--run"]) == 0
    assert "commande livrée" in capsys.readouterr().out
    o = _get_order(order["id"])
    assert o["status"] == "done" and _prop(pid)["guest_stage"] == "complete"
    assert [m[1] for m in w.box.to(order["email"])][-1] == "Votre Guide Voyageur est prêt"
    hold = _origin(pid)["steps"]["hold"]
    assert hold["attempts"][-1]["origin"] == "exploitant"
    assert "service_complete" not in _costs(hold["attempts"][-1]["job_id"])


def test_service_complete_targets_only_failed_categories():
    """Relance ciblée : la complétion 4c n'est refaite QUE pour les catégories en panne
    (journal `service_complete.errors`) ; sans panne 4c, ensemble vide = 4c sautée —
    jamais la complétion des fiches déjà retenues (Dublin : ~280 ct)."""
    steps = {"service_complete": {"ok": False, "errors": {"taxi": "boom",
                                                          "laundry": "boom"}}}
    web = [{"step": "service_complete", "reason": "boom"},
           {"step": "service_rules_rental", "reason": "IE refusé"}]
    assert guest_hold._service_complete_only(steps, web) == {"taxi", "laundry"}
    assert guest_hold._service_complete_only(
        steps, [{"step": "markets", "reason": "x"}]) == frozenset()
    assert guest_hold._service_complete_only({}, []) == frozenset()
