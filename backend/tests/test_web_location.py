"""V2-104 — pays refusé par la recherche web : relancer sans lui, s'en souvenir, le dire.

Ce qui est prouvé ici (aucun appel réel au fournisseur ; erreurs du SDK RÉELLES,
`anthropic.BadRequestError` construite comme le SDK la construit) :
  1. détection du refus isolée dans `web_location.refused_country` : le refus « Country
     code XX is not supported » seul ; autre 400, 429, réseau → None ;
  2. refus simulé : l'appel est refait UNE fois sans le pays (la commune reste) et
     réussit ; le refus (non facturé) n'entre pas dans le coût ; `location_dropped` ;
  3. deuxième appel, même pays : part directement sans le champ (aucun refus payé) ;
  4. pays accepté : corps envoyé identique à celui de fa5218f (à l'octet près) ;
  5. autre 400, 429, erreur réseau : comportement de fa5218f (aucune relance de plus,
     rien de mémorisé) ;
  6. le refus persiste même sans le pays : l'appel échoue comme avant, après UNE relance ;
  7. la mémoire : partagée par fichier, échéance, acceptation plus récente ;
  8. pipeline réel (base réelle, IA bouchonnée) : rejeu du cas de Dublin (IE), refus
     persistant (web_failures + e-mail + recette), guide sans échec (rien) ;
  9. sondage des pays sur faux fournisseur (accepté, refusé, 429) et lecture par 2.1 ;
 10. outil de rattrapage : liste et relance à blanc / `--run`.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/
sys.path.insert(0, str(ROOT / "ops"))

from enrich import claude_enrich, pipeline, web_location  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_ai_parallel import _rate_limit_error  # noqa: E402
from tests.test_pipeline import PROP_LAT, PROP_LON, _web_reply  # noqa: E402
from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_web_ahead import CATS, FakeAI, WebFake, collect_of  # noqa: E402

_REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def refusal(cc: str = "IE") -> anthropic.BadRequestError:
    """L'erreur exacte du 6/12, telle que le SDK la construit (`_make_status_error`)."""
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": f"tools.0.web_search_20250305: Country code {cc} is not supported."}}
    return anthropic.BadRequestError(
        f"Error code: 400 - {body}", response=httpx.Response(400, request=_REQ, json=body),
        body=body)


def other_400() -> anthropic.BadRequestError:
    body = {"type": "error", "error": {"type": "invalid_request_error",
                                       "message": "max_tokens: must be positive"}}
    return anthropic.BadRequestError(
        f"Error code: 400 - {body}", response=httpx.Response(400, request=_REQ, json=body),
        body=body)


def network_error() -> anthropic.APIConnectionError:
    return anthropic.APIConnectionError(request=_REQ)


class Client:
    """Faux client à surface SDK : enregistre chaque corps envoyé ; `script` = liste de
    réponses/exceptions (ou une fonction de l'outil reçu)."""

    def __init__(self, script):
        self.script = script
        self.sent: list[dict] = []
        self.messages = self

    def create(self, **kwargs):
        self.sent.append(json.loads(json.dumps(kwargs)))
        step = (self.script(kwargs["tools"][0]) if callable(self.script)
                else self.script[min(len(self.sent), len(self.script)) - 1])
        if isinstance(step, BaseException):
            raise step
        return step


OK = _web_reply(json.dumps({"platforms": []}), searches=1)


def _ask(client, cc="IE", city="Grangegorman, Dublin"):
    return claude_enrich._ask_web_search_json(client, "PROMPT", city=city,
                                              country_code=cc)


def _country(body: dict):
    return (body["tools"][0].get("user_location") or {}).get("country")


@pytest.fixture
def no_wait(monkeypatch):
    from enrich import parallel
    monkeypatch.setattr(parallel, "_sleep", lambda _s: None)


# ── 1. Détection ─────────────────────────────────────────────────────────────

def test_refusal_detection_is_isolated_and_strict():
    assert web_location.refused_country(refusal("IE")) == "IE"
    assert web_location.refused_country(refusal("ie")) == "IE"
    assert web_location.refused_country(other_400()) is None
    assert web_location.refused_country(_rate_limit_error("1")) is None
    assert web_location.refused_country(network_error()) is None
    assert web_location.refused_country(ValueError("Country code IE is not supported")) \
        is None                                    # pas une 400 du fournisseur
    # même texte mais pas une `invalid_request_error` → pas un refus de pays
    body = {"type": "error", "error": {"type": "api_error",
                                       "message": "Country code IE is not supported"}}
    odd = anthropic.BadRequestError("x", response=httpx.Response(400, request=_REQ),
                                    body=body)
    assert web_location.refused_country(odd) is None


def test_without_country_keeps_city_or_drops_location(monkeypatch):
    tool = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3,
            "user_location": {"type": "approximate", "country": "IE", "city": "Dublin"}}
    out = web_location.without_country(tool)
    assert out["user_location"] == {"type": "approximate", "city": "Dublin"}
    assert tool["user_location"]["country"] == "IE"        # l'original intact
    monkeypatch.setattr(settings, "web_search_keep_city_without_country", False)
    assert "user_location" not in web_location.without_country(tool)


# ── 2-6. Le chemin de l'appel ────────────────────────────────────────────────

def test_refused_country_is_retried_once_without_it_and_remembered():
    c = Client([refusal("IE"), OK])
    data, meta = _ask(c)
    assert data == {"platforms": []}
    assert [_country(b) for b in c.sent] == ["IE", None]     # une seule relance
    assert c.sent[1]["tools"][0]["user_location"] == {
        "type": "approximate", "city": "Grangegorman, Dublin"}
    assert c.sent[0]["messages"] == c.sent[1]["messages"]   # prompt inchangé
    assert meta["location_dropped"] == "IE"
    assert len(meta["attempts"]) == 1                        # le refus n'est pas facturé
    assert meta["cost_cts"] == meta["attempts"][0]["cost_cts"] > 0
    assert web_location.is_refused("IE")
    saved = json.loads(Path(settings.web_search_countries_file).read_text())
    assert saved["countries"]["IE"]["status"] == "refused"
    assert saved["countries"]["IE"]["source"] == "live"


def test_second_call_same_country_goes_without_it_directly():
    _ask(Client([refusal("IE"), OK]))
    c = Client([OK])
    _data, meta = _ask(c)
    assert len(c.sent) == 1 and _country(c.sent[0]) is None
    assert meta["location_dropped"] == "IE"
    # … même pour un autre processus : la mémoire du processus oubliée, le fichier lu
    web_location.reset_process_memory()
    c2 = Client([OK])
    _ask(c2)
    assert len(c2.sent) == 1 and _country(c2.sent[0]) is None


def test_accepted_country_sends_the_fa5218f_body_byte_for_byte():
    c = Client([OK])
    data, meta = claude_enrich._ask_web_search_json(
        c, "PROMPT", city="La Zenia, Orihuela", country_code="ES", max_searches=4)
    # Corps de fa5218f (claude_enrich.py, `_ask_web_search_json` / `_one_web_call`).
    expected = {
        "model": settings.anthropic_model, "max_tokens": settings.anthropic_max_tokens,
        "messages": [{"role": "user", "content": "PROMPT"}],
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4,
                   "user_location": {"type": "approximate", "country": "ES",
                                     "city": "La Zenia, Orihuela"}}]}
    assert json.dumps(c.sent[0]) == json.dumps(expected)
    assert "location_dropped" not in meta
    assert not Path(settings.web_search_countries_file).exists()   # rien d'écrit


@pytest.mark.parametrize("err", [other_400, network_error], ids=["autre-400", "réseau"])
def test_other_errors_keep_their_fa5218f_behaviour(err):
    c = Client([err()])
    with pytest.raises(type(err())):
        _ask(c)
    assert len(c.sent) == 1                                  # aucune relance de plus
    assert not web_location.is_refused("IE")


def test_rate_limit_keeps_its_fa5218f_behaviour(monkeypatch, no_wait):
    monkeypatch.setattr(settings, "ai_rate_limit_retries", 1)
    c = Client([_rate_limit_error("1"), OK])                  # 429 puis succès
    _data, meta = _ask(c)
    assert [_country(b) for b in c.sent] == ["IE", "IE"]     # pays gardé
    assert "location_dropped" not in meta
    c2 = Client([_rate_limit_error("1")] * 5)
    with pytest.raises(anthropic.RateLimitError):
        _ask(c2)
    assert len(c2.sent) == 2 and not web_location.is_refused("IE")


def test_refusal_persisting_without_country_fails_as_before_after_one_retry():
    c = Client(lambda _tool: refusal("IE"))
    with pytest.raises(anthropic.BadRequestError) as ei:
        _ask(c)
    assert [_country(b) for b in c.sent] == ["IE", None]
    assert ei.value.location_dropped == "IE"
    # un ClaudeJSONError (JSON invalide) garde ses essais payés ET le pays retiré
    c2 = Client([refusal("IE"), _web_reply("pas du json"), _web_reply("toujours pas")])
    web_location.reset_process_memory()
    Path(settings.web_search_countries_file).unlink()
    with pytest.raises(claude_enrich.ClaudeJSONError) as ej:
        _ask(c2)
    assert len(ej.value.attempts) == 2 and ej.value.location_dropped == "IE"
    assert [_country(b) for b in c2.sent] == ["IE", None, None]


# ── 7. Mémoire ───────────────────────────────────────────────────────────────

def test_memory_expires_and_newer_acceptance_wins(monkeypatch):
    now = dt.datetime.now(dt.timezone.utc)
    web_location.remember("IE", "refused", source="live", now=now - dt.timedelta(days=31))
    assert not web_location.is_refused("IE")                 # échéance 30 j
    monkeypatch.setattr(settings, "web_search_country_refusal_days", 60)
    assert web_location.is_refused("IE")
    web_location.remember("IE", "accepted", source="probe")
    assert not web_location.is_refused("IE")
    assert not web_location.is_refused(None) and not web_location.is_refused("")


def test_unwritable_memory_falls_back_to_process(monkeypatch, tmp_path):
    blocker = tmp_path / "fichier"
    blocker.write_text("x")
    monkeypatch.setattr(settings, "web_search_countries_file",
                        str(blocker / "sous" / "mem.json"))        # parent = un fichier
    _ask(Client([refusal("IE"), OK]))
    assert web_location.is_refused("IE")                     # mémoire du processus


def test_job_log_and_scope_are_thread_safe():
    log = web_location.JobLog()

    def work(name):
        with web_location.scope(log, name):
            web_location.note("IE", retried=name == "markets")
    ts = [threading.Thread(target=work, args=(n,)) for n in ("markets", "activities")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    web_location.note("IE", retried=False)                   # hors portée : ignoré
    assert log.summary() == {"country": "IE", "calls_without_location": 2,
                             "retried_after_refusal": 1,
                             "steps": ["activities", "markets"]}


def test_web_failures_reads_steps():
    steps = {"markets": {"ok": False, "error": "Error code: 400 - … Country code IE is "
                                               "not supported."},
             "service_rules_taxi": {"ok": False, "error": "boom"},
             "service_complete": {"ok": False, "errors": {"taxi": "x"}},
             "activities": {"ok": False, "backfill_error": "géocodage"},
             "area_facts": {"ok": False, "error": "x"},       # pas une collecte web
             "overpass": {"ok": False, "error": "x"},
             "food_delivery": {"ok": True}}
    assert web_location.web_failures(steps) == [
        {"step": "markets", "reason": "pays IE refusé par la recherche web"},
        {"step": "service_complete", "reason": "taxi: x"},
        {"step": "service_rules_taxi", "reason": "boom"}]
    assert web_location.web_failures({}) == []
    # bloc posé par la pipeline : lu tel quel ; absent (job d'avant) : recalculé
    assert web_location.job_failures({"web_failures": {"count": 0, "failures": []},
                                      "markets": {"ok": False, "error": "x"}}) == []
    assert web_location.job_failures(steps) == web_location.web_failures(steps)


# ── 8. Pipeline réel ─────────────────────────────────────────────────────────

class Refusing(WebFake):
    """IA bouchonnée de `test_web_ahead` + le fournisseur du 6/12 : tout appel avec
    recherche web qui porte `country=IE` est refusé (0,2 s, non facturé). `always` :
    refusé même sans pays (le refus « persiste »)."""

    def __init__(self, always=False, **kw):
        super().__init__(**kw)
        self.always = always
        self.refused = collections.Counter()
        self.sent = collections.Counter()

    def create(self, *, model, max_tokens, messages, tools=None, **kwargs):
        if tools:
            name = collect_of(messages[0]["content"]) or "autre"
            with self.lock:
                self.sent[name] += 1
            if self.always or (tools[0].get("user_location") or {}).get("country") == "IE":
                with self.lock:
                    self.refused[name] += 1
                raise refusal("IE")
        return super().create(model=model, max_tokens=max_tokens, messages=messages,
                              tools=tools, **kwargs)


def _wipe_ie():
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM place_memory_translations WHERE place_id IN "
                  "(SELECT id FROM place_memory WHERE country_code = 'IE')")
        c.execute("DELETE FROM place_memory WHERE country_code = 'IE'")
        c.execute("DELETE FROM area_facts WHERE country_code = 'IE'")
        c.execute("DELETE FROM editorial_picks WHERE country_code = 'IE'")
        c.commit()


@pytest.fixture()
def owner():
    _wipe_ie()
    oid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'W')",
                  (oid, f"{oid}@test.local"))
        c.commit()
    yield oid
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()
    _wipe_ie()


def _guest(owner: str, cc: str = "IE") -> str:
    pid = str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute(
            """INSERT INTO properties (id, owner_id, name, address_line1, city,
                   country_code, guest_guide, geom, geocode_source, geocode_accuracy)
               VALUES (%s, %s, 'G', 'Grangegorman Lower', 'Grangegorman', %s, TRUE,
                       ST_SetSRID(ST_MakePoint(%s, %s), 4326), 'manual', 'manual')""",
            (pid, owner, cc, PROP_LON, PROP_LAT))
        c.commit()
    return pid


def _steps(job_id: str) -> dict:
    with psycopg.connect(settings.db_dsn, row_factory=psycopg.rows.dict_row) as c:
        return c.execute("SELECT status, steps FROM enrichment_jobs WHERE id = %s",
                         (job_id,)).fetchone()


def _run(pid, ai, http_client):
    return pipeline.run(pid, use_claude=True, trigger="guest", only_categories=CATS,
                        http_client=http_client, anthropic_client=ai)


@pytest.mark.parametrize("parallel_cap", [1, 4])
def test_dublin_replay_ie_refused_then_retried(owner, http_client, monkeypatch,
                                               parallel_cap, capsys):
    """Rejeu du 6/12 : guide voyageur en Irlande, fournisseur qui refuse IE."""
    monkeypatch.setattr(settings, "web_parallel", parallel_cap)
    ai = FakeAI()
    ai.messages = Refusing()
    res = _run(_guest(owner), ai, http_client)
    job = _steps(res["job_id"])
    steps = job["steps"]
    web = sorted(n for n in steps if web_location.is_web_step(n)
                 and isinstance(steps[n], dict) and "location_dropped" in steps[n])
    refused, sent = sum(ai.messages.refused.values()), sum(ai.messages.sent.values())
    # Rapport du rejeu (lu par `pytest -s`).
    with capsys.disabled():
        print(f"\n[rejeu IE, plafond {parallel_cap}] appels web envoyés {sent}, refusés "
              f"{refused} puis refaits sans pays {refused}, partis directement sans pays "
              f"{sent - 2 * refused} ; collectes : "
              + ", ".join(f"{n}={'ok' if steps[n].get('ok') else 'échec'}" for n in web))
    assert job["status"] == "done"
    assert refused >= 1
    assert all(v == 1 for v in ai.messages.refused.values())  # une relance PAR collecte au plus
    if parallel_cap == 1:
        assert refused == 1                                   # séquentiel : un seul refus
    assert all(steps[n]["ok"] for n in web) and all(
        steps[n]["location_dropped"] == "IE" for n in web)
    assert (steps["web_failures"]["count"], steps["web_failures"]["failures"]) == (0, [])
    assert res["web_failures"] == []
    loc = steps["web_location"]
    assert loc["country"] == "IE" and loc["retried_after_refusal"] == refused
    assert loc["calls_without_location"] == sent - refused
    assert sorted(loc["steps"]) == web
    # V2-97 : toute étape est un objet qui porte sa durée — les blocs V2-104 aussi
    assert "duration_s" in loc and "duration_s" in steps["web_failures"]


def test_refusal_persisting_is_listed_alerted_and_shown(owner, http_client, monkeypatch,
                                                        tmp_path):
    """Le refus persiste même sans pays : chaque collecte échoue comme avant, le job
    reste `done`, `web_failures` les liste, l'e-mail part (UN), la recette l'affiche."""
    from api import guest_guides
    from api.config import settings as api_settings
    ai = FakeAI()
    ai.messages = Refusing(always=True)
    pid = _guest(owner)
    res = _run(pid, ai, http_client)
    job = _steps(res["job_id"])
    assert job["status"] == "done"
    fails = job["steps"]["web_failures"]["failures"]
    assert fails and res["web_failures"] == fails
    assert job["steps"]["web_failures"]["count"] == len(fails)
    assert {f["reason"] for f in fails} == {"pays IE refusé par la recherche web"}
    assert {"reputed_sorties", "markets", "activities", "food_delivery",
            "babysitter", "rental_web"} <= {f["step"] for f in fails}
    # chaque collecte : exactement deux envois (avec puis sans pays)
    assert set(ai.messages.sent.values()) <= {1, 2}
    # e-mail à l'exploitant : un seul, avec chaque collecte
    sent = []
    mailer = SimpleNamespace(send=lambda to, email: sent.append((to, email)))
    monkeypatch.setattr(api_settings, "ops_alert_email", "ops@test.local")
    assert guest_guides.alert_web_failures(pid, res, mailer=mailer) is True
    assert len(sent) == 1 and sent[0][0] == "ops@test.local"
    for f in fails:
        assert f["step"] in sent[0][1].text
    assert "IE" in sent[0][1].subject and "web_failures.py --rerun" in sent[0][1].text
    # recette (base réelle, lecture seule) : le guide est « À REGARDER »
    import recette
    ctx = recette.Context(app_dir=ROOT, env={"CASAGUIDE_DB": settings.db_dsn},
                          now=dt.datetime.now().astimezone())
    try:
        sec = recette.check_web_failures(ctx)
    finally:
        ctx.close()
    with psycopg.connect(settings.db_dsn) as c:
        token = c.execute("SELECT guide_token FROM properties WHERE id = %s",
                          (pid,)).fetchone()[0]
    assert any(token[:8] in a and f"{len(fails)} collecte(s) perdue(s)" in a
               and "IE" in a for a in sec.alerts)
    # outil de rattrapage : le guide est listé
    import web_failures as wf
    from enrich import db
    with db.connect() as conn:
        assert pid in {g["property_id"] for g in wf.list_failed(conn, days=7)}


def test_guide_without_failure_no_email_nothing_listed(owner, http_client, monkeypatch):
    from api import guest_guides
    from api.config import settings as api_settings
    pid = _guest(owner, "ES")
    res = _run(pid, FakeAI(), http_client)
    steps = _steps(res["job_id"])["steps"]
    assert (steps["web_failures"]["count"], steps["web_failures"]["failures"]) == (0, [])
    assert "web_location" not in steps
    assert not any("location_dropped" in v for v in steps.values() if isinstance(v, dict))
    sent = []
    monkeypatch.setattr(api_settings, "ops_alert_email", "ops@test.local")
    assert guest_guides.alert_web_failures(
        pid, res, mailer=SimpleNamespace(send=lambda *a: sent.append(a))) is False
    assert sent == []
    import web_failures as wf
    from enrich import db
    with db.connect() as conn:
        assert pid not in {g["property_id"] for g in wf.list_failed(conn)}


def test_generate_guest_guide_alerts_once_per_guide(monkeypatch):
    """Le tunnel (`generate_guest_guide`) appelle l'alerte après la génération, avec le
    mailer de l'application, sans rien changer au reste. V2-107 : c'est le chemin
    SANS retenue (`CASAGUIDE_GUEST_HOLD_ON` vide) — avec la retenue, l'alerte est celle
    du guide retenu (`tests/test_guest_hold.py`)."""
    from api import guest_guides
    monkeypatch.setattr(settings, "guest_hold_on", ())
    calls = []
    monkeypatch.setattr(guest_guides.repo, "find_recent_guest_guide_near",
                        lambda *a, **k: None)
    monkeypatch.setattr(guest_guides.pipeline, "run_with_retries",
                        lambda pid, **k: {"job_id": None, "web_failures": [
                            {"step": "markets", "reason": "x"}]})
    monkeypatch.setattr(guest_guides, "alert_web_failures",
                        lambda pid, summary, mailer=None: calls.append((pid, mailer)))
    monkeypatch.setattr(guest_guides, "_vital_missing", lambda pid: [])
    mailer = object()
    res = guest_guides.generate_guest_guide(
        city="Grangegorman", country_code="IE", lat=53.355, lon=-6.279,
        enforce_limits=False, do_translate=False, ops_mailer=mailer)
    assert len(calls) == 1 and calls[0][1] is mailer
    assert res["summary"]["web_failures"]
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM properties WHERE id = %s", (calls[0][0],))
        c.commit()


def test_alert_without_ops_address_is_only_logged(monkeypatch):
    from api import guest_guides
    from api.config import settings as api_settings
    monkeypatch.setattr(api_settings, "ops_alert_email", None)
    boom = SimpleNamespace(send=lambda *a: (_ for _ in ()).throw(AssertionError("envoi")))
    assert guest_guides.alert_web_failures(
        str(uuid.uuid4()), {"web_failures": [{"step": "x", "reason": "y"}]},
        mailer=boom) is False


# ── 9. Sondage des pays ──────────────────────────────────────────────────────

class ProbeProvider:
    """Faux fournisseur : FR accepté, IE refusé, JP en 429 persistant ; contrôle
    « commune seule » accepté."""

    def __init__(self):
        self.messages = self
        self.calls: list[dict] = []

    def create(self, **kw):
        self.calls.append(kw)
        assert kw["max_tokens"] == 5 and kw["tools"][0]["max_uses"] == 1
        assert kw["tools"][0]["type"] == claude_enrich.WEB_SEARCH_TOOL_TYPE
        assert kw["model"] == settings.anthropic_model
        cc = kw["tools"][0]["user_location"].get("country")
        if cc == "IE":
            raise refusal("IE")
        if cc == "JP":
            raise _rate_limit_error("1")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="OK")],
                               usage=SimpleNamespace(input_tokens=900, output_tokens=2,
                                                     server_tool_use=None))


def test_probe_dry_run_calls_nothing_and_writes_nothing(tmp_path, capsys):
    import probe_web_search_countries as probe
    fake = ProbeProvider()
    rc = probe.main(["--only", "FR,IE,JP", "--state", str(tmp_path / "st.json")],
                    client=fake, sleep=lambda s: None)
    out = capsys.readouterr().out
    assert rc == 0 and fake.calls == [] and "À BLANC" in out
    assert "4 appel(s)" in out and "coût maximal estimé" in out
    assert not (tmp_path / "st.json").exists()
    assert not Path(settings.web_search_countries_file).exists()
    assert len(probe.ISO_ALPHA2) == 249 == len(set(probe.ISO_ALPHA2))


def test_probe_classifies_and_feeds_the_pipeline_memory(tmp_path, capsys):
    import probe_web_search_countries as probe
    fake = ProbeProvider()
    state = tmp_path / "st.json"
    waits = []
    rc = probe.main(["--run", "--only", "FR,IE,JP", "--state", str(state),
                     "--interval", "0.5"], client=fake, sleep=waits.append)
    out = capsys.readouterr().out
    assert rc == 0
    st = json.loads(state.read_text())
    assert {k: v["status"] for k, v in st["countries"].items()} == {
        "FR": "accepted", "IE": "refused", "JP": "error"}       # 429 jamais « refusé »
    assert st["control"]["status"] == "accepted"
    assert "Refusés  : 1 — IE" in out and "Acceptés : 1" in out and "Coût réel" in out
    assert st["cost_cts"] > 0 and 0.5 in waits
    # JP : 429 → attente → UN nouvel essai
    assert sum(1 for c in fake.calls
               if c["tools"][0]["user_location"].get("country") == "JP") == 2
    # Lu par § 2.1 : IE part directement sans pays, dès le premier appel.
    assert web_location.is_refused("IE") and not web_location.is_refused("FR")
    assert not web_location.is_refused("JP")
    c = Client([OK])
    _ask(c)
    assert len(c.sent) == 1 and _country(c.sent[0]) is None
    # Reprise : seul JP (en erreur) est re-sondé, le contrôle n'est pas refait.
    fake2 = ProbeProvider()
    probe.main(["--run", "--only", "FR,IE,JP", "--state", str(state)],
               client=fake2, sleep=lambda s: None)
    assert [c["tools"][0]["user_location"].get("country") for c in fake2.calls] == [
        "JP", "JP"]


# ── 10. Outil de rattrapage ──────────────────────────────────────────────────

def test_rerun_tool_is_dry_by_default_and_reruns_on_the_same_fiche(owner, monkeypatch,
                                                                    capsys):
    import web_failures as wf
    pid = _guest(owner)
    with psycopg.connect(settings.db_dsn) as c:
        token = c.execute("SELECT guide_token FROM properties WHERE id = %s",
                          (pid,)).fetchone()[0]
        c.execute("""INSERT INTO enrichment_jobs (property_id, trigger, status, steps,
                                                  started_at)
                     VALUES (%s, 'guest', 'done', %s, now())""",
                  (pid, json.dumps({"markets": {"ok": False, "error":
                                    "Country code IE is not supported."}})))
        c.commit()
    called = []

    def regen(property_id, **kw):
        called.append(property_id)
        return {"job_id": "j", "cost_cts": 1.0, "web_failures": []}
    assert wf.main(["--rerun", token[:8]], regenerate=regen) == 0
    assert called == [] and "À BLANC" in capsys.readouterr().out
    assert wf.main(["--rerun", token[:8], "--run"], regenerate=regen) == 0
    assert called == [pid]
    assert wf.main(["--rerun", "abc"], regenerate=regen) == 2     # jeton trop court
    assert wf.main([], regenerate=regen) == 0
    assert token[:8] in capsys.readouterr().out


@pytest.mark.parametrize("always", [False, True], ids=["refus-puis-relance", "refus-persistant"])
def test_dublin_replay_service_rules_rental_taxi_laundry(owner, http_client, always,
                                                         capsys):
    """Les trois dernières collectes perdues à Dublin : règles de service `rental`,
    `taxi`, `laundry` (`_apply_service_rules_step`, appel direct — le monde bouchonné ne
    moissonne ni taxi ni laverie). Ensemble avec le rejeu ci-dessus : les neuf."""
    from enrich import db as edb
    pid = _guest(owner)
    ai = FakeAI()
    ai.messages = Refusing(always=always)
    prop = {"id": pid, "city": "Grangegorman", "country_code": "IE", "lat": PROP_LAT,
            "lon": PROP_LON, "_web_loc": web_location.JobLog()}
    summary = {"cost_cts": 0.0, "service_dropped": 0, "service_qualified": 0}
    with edb.connect() as c:
        jid = str(uuid.uuid4())
        c.execute("INSERT INTO enrichment_jobs (id, property_id, trigger, status) "
                  "VALUES (%s,%s,'guest','running')", (jid, pid))
        c.commit()
        for code, name in (("rental", "Dublin Bikes"), ("taxi", "Lynk Taxis"),
                           ("laundry", "Laundrette Phibsborough")):
            pipeline._apply_service_rules_step(c, code, [{"name": name}], prop, ai, jid,
                                               summary, "2026-12-06")
            c.commit()
        pipeline._record_web_health(c, prop, jid, summary)
        steps = c.execute("SELECT steps FROM enrichment_jobs WHERE id=%s",
                          (jid,)).fetchone()["steps"]
    names = [f"service_rules_{k}" for k in ("rental", "taxi", "laundry")]
    with capsys.disabled():
        print(f"\n[rejeu IE, règles de service, {'persistant' if always else 'relance'}] "
              f"envoyés {sum(ai.messages.sent.values())}, refusés "
              f"{sum(ai.messages.refused.values())} ; "
              + ", ".join(f"{n}={'ok' if steps[n]['ok'] else 'échec'}" for n in names))
    if always:
        assert [f["step"] for f in steps["web_failures"]["failures"]] == sorted(names)
        # 1re : avec puis sans pays ; les deux suivantes : directement sans pays
        assert sum(ai.messages.sent.values()) == 4
    else:
        assert all(steps[n]["ok"] and steps[n]["location_dropped"] == "IE" for n in names)
        assert (steps["web_failures"]["count"], steps["web_failures"]["failures"]) == (0, [])
        assert sum(ai.messages.refused.values()) == 1        # le 1er seulement
        assert sum(ai.messages.sent.values()) == 4
        assert steps["web_location"]["retried_after_refusal"] == 1
