"""V2-117 — calibrer le banc de qualification sur ce que trois passages ont montré.

Passages Espagne `ae0e522f` (8/12), `030d60ee` et `c203868b` (9/12) : verdict ROUGE les
trois fois, pour des raisons qui n'étaient pas des défauts. Ces tests rejouent les
VALEURS RELEVÉES (brief V2-117 § 1) — chaque constante dit si elle est RELEVÉE ou
RECONSTITUÉE :

  1. urgences : les deux listes relevées → vert/orange, jamais rouge ;
  2. sites web : les réponses relevées classées vivant / MORT / INDÉTERMINÉ, second essai
     espacé, pourcentages sur les seuls morts ; `ConnectError` distingué par sa cause ;
  3. distance : les cinq estancos de Calp (3,2 à 5,8 km) dans la borne de LEUR passe ;
  4. vrais défauts toujours vus : « +956437122 », nom en cyrillique ;
  5. aéroports (nouveau) : Barbate 8/12 (TNG, TTU) orange, Barbate 9/12 (SVQ, XRY) vert ;
  6. alerte « mémoire/coût » : orange, expliquée (partie 0) ;
  7. journal : une ligne une fois ; estimation : médiane ;
  8. `--recheck` : n'appelle ni le modèle ni le pipeline, n'écrit que le rapport et le
     verdict du passage rejoué (base réelle, monde de `test_qualify_run`).
"""
from __future__ import annotations

import collections
import hashlib
import logging
import socket
import sys
from pathlib import Path

import httpx
import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))

from api import qualify  # noqa: E402
from api import qualify_checks as QC  # noqa: E402
from api import qualify_rules as R  # noqa: E402
from enrich import pipeline, sector  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_qualify_checks import guide, poi  # noqa: E402

G, O, RED, NM = QC.GREEN, QC.ORANGE, QC.RED, QC.NM


# ── 1. Urgences ──────────────────────────────────────────────────────────────

# RELEVÉ (rapport du banc, brief § 1) : « 061, 062, 080, 091, 112, 915620420, 966730058
# au lieu de 061, 080, 091, 092, 112, 900333333 ».
EM_A = ["061", "062", "080", "091", "112", "915620420", "966730058"]
EM_B = ["061", "080", "091", "092", "112", "900333333"]


def _em(nums):
    return {"emergency_numbers": {"items": [{"label": "x", "number": n} for n in nums]}}


def test_emergency_relevees_green_never_red():
    res = QC.run_country_checks([guide(facts=_em(EM_B)), guide(facts=_em(EM_A)),
                                 guide(facts=_em(EM_B))])
    assert [r["status"] for r in res] == [G, G, G]
    assert res[1]["figures"]["communs aux guides"] == "061, 080, 091, 112"
    # Les différences vont à l'auditeur, sans peser.
    assert res[1]["defects"] == []
    assert "062, 915620420, 966730058" in res[1]["to_audit"][0]
    assert "092, 900333333" in res[0]["to_audit"][0]


def test_emergency_relevees_without_common_number_orange_never_red():
    a = [n for n in EM_A if n not in EM_B]          # 062, 915620420, 966730058
    b = [n for n in EM_B if n not in EM_A]          # 092, 900333333
    res = QC.run_country_checks([guide(facts=_em(a)), guide(facts=_em(b))])
    assert [r["status"] for r in res] == [O, O]
    assert RED not in [r["status"] for r in res]


# ── 2. Sites web ─────────────────────────────────────────────────────────────

# RELEVÉ : hôte et réponse (brief § 1). Le chemin de la page Cajamar n'est pas cité :
# RECONSTITUÉ. Les deux `ConnectError` et le `ConnectTimeout` relevés n'ont pas d'adresse
# dans le brief : hôtes RECONSTITUÉS (`.example`), la NATURE de l'erreur est relevée.
SITES = [
    ("https://lavandalaundrylavanderiaautoservicio.negocio.site/", 404, QC.DEAD),
    ("https://farmacia-rafael-ales-contreras.business.site/", 404, QC.DEAD),
    ("https://www.grupocooperativocajamar.es/es/page-reconstituee/", 404, QC.DEAD),
    ("https://restaurantelabruma.com/", 406, QC.UNDETERMINED),
    ("https://domaine-disparu.example/", "nxdomain", QC.DEAD),
    ("https://serveur-ferme.example/", "refused", QC.UNDETERMINED),
    ("https://serveur-lent.example/", "connect_timeout", QC.UNDETERMINED),
    ("https://vivant.example/", 200, QC.ALIVE),
]


def _handler(hits):
    by_url = {u: what for u, what, _c in SITES}

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        hits.append(url)
        what = by_url[url]
        if what == "nxdomain":
            # La chaîne RÉELLE de httpx (vérifiée sur httpx 0.28.1, partie 0) :
            # httpx.ConnectError ← httpcore.ConnectError ← socket.gaierror(EAI_NONAME).
            try:
                raise socket.gaierror(socket.EAI_NONAME,
                                      "nodename nor servname provided, or not known")
            except socket.gaierror as exc:
                raise httpx.ConnectError(str(exc), request=request) from exc
        if what == "refused":
            try:
                raise ConnectionRefusedError(61, "Connection refused")
            except ConnectionRefusedError as exc:
                raise httpx.ConnectError(str(exc), request=request) from exc
        if what == "connect_timeout":
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(what)
    return handle


def test_sites_relevees_three_classes_second_try_spaced():
    hits: list[str] = []
    pauses: list[float] = []
    urls = [u for u, _w, _c in SITES]
    with httpx.Client(transport=httpx.MockTransport(_handler(hits))) as c:
        out = qualify.probe_websites(urls, client=c, pace_s=0.5, sleep=pauses.append)
    assert [QC.probe_class(p) for p in out] == [c for _u, _w, c in SITES]
    # Second essai pour les 7 non vivants, le premier après l'écart réglé.
    assert len(hits) == len(urls) + 7
    assert pauses[len(urls) - 1] == R.WEB_RETRY_GAP_S
    assert all(p.get("retry") for p in out[:7]) and not out[7].get("retry")
    nx = out[4]
    assert nx["error"] == "ConnectError" and nx["error_kind"] == "dns_nxdomain"
    assert out[5]["error"] == "ConnectError" and out[5]["error_kind"] == "refused"
    assert out[6]["error_kind"] == "timeout"


def test_sites_relevees_verdict_counts_only_the_dead():
    probes = [{"url": u, "status": None if isinstance(w, str) else w,
               "error": "ConnectError" if w in ("nxdomain", "refused") else
               ("ConnectTimeout" if w == "connect_timeout" else None),
               "error_kind": {"nxdomain": "dns_nxdomain", "refused": "refused",
                              "connect_timeout": "timeout"}.get(w) if isinstance(w, str)
               else None} for u, w, _c in SITES]
    for p in probes:
        p["retry"] = {k: p[k] for k in ("status", "error", "error_kind")}
    # Échantillon de 20 : les 8 cas relevés + 12 sites vivants.
    probes += [{"url": f"https://ok{i}.example", "status": 200, "error": None}
               for i in range(12)]
    r = QC.check_websites(guide(web_probes=probes))
    assert r["figures"]["morts"] == 4 and r["figures"]["indéterminés"] == 3
    assert r["figures"]["part des morts (%)"] == 20.0       # 4 / 20 : seuils inchangés
    assert r["status"] == RED                               # > 15 % (mission V2-111)
    assert any("restaurantelabruma.com" in x for x in r["to_audit"])
    assert not any("restaurantelabruma.com" in x for x in r["defects"])
    # Sans les trois morts relevés (404), les indéterminés seuls ne pèsent pas.
    only_unsure = [p for p in probes if QC.probe_class(p) != QC.DEAD]
    assert QC.check_websites(guide(web_probes=only_unsure))["status"] == G


def test_site_alive_on_second_try_is_alive_dead_needs_both():
    alive_late = {"url": "u", "status": 503, "error": None,
                  "retry": {"status": 200, "error": None}}
    dead_then_timeout = {"url": "u", "status": 404, "error": None,
                         "retry": {"status": None, "error": "ReadTimeout",
                                   "error_kind": "timeout"}}
    assert QC.probe_class(alive_late) == QC.ALIVE
    assert QC.probe_class(dead_then_timeout) == QC.UNDETERMINED
    for st in (401, 403, 405, 406, 429, 500, 502, 503):
        assert QC.website_class(st) == QC.UNDETERMINED, st
    for st in (404, 410):
        assert QC.website_class(st) == QC.DEAD
    assert QC.website_class(301) == QC.ALIVE


def test_probe_error_reads_the_cause_not_the_type():
    def chained(inner):
        """httpx.ConnectError ← (httpcore) ← cause d'origine, comme le vrai httpx."""
        mid = RuntimeError("httpcore")
        mid.__cause__ = inner
        e = httpx.ConnectError(str(inner))
        e.__cause__ = mid
        return e
    assert qualify.probe_error(chained(socket.gaierror(socket.EAI_NONAME, "n")))[1] \
        == "dns_nxdomain"
    if hasattr(socket, "EAI_NODATA"):
        assert qualify.probe_error(chained(socket.gaierror(socket.EAI_NODATA, "n")))[1] \
            == "dns_nxdomain"
    assert qualify.probe_error(chained(socket.gaierror(socket.EAI_AGAIN, "t")))[1] \
        == "dns_temporary"
    assert qualify.probe_error(chained(ConnectionRefusedError(111, "r")))[1] == "refused"
    assert qualify.probe_error(httpx.ConnectTimeout("t"))[1] == "timeout"
    # Chaîne perdue : le texte de `gai_strerror` (Linux) suffit.
    assert qualify.probe_error(httpx.ConnectError(
        "[Errno -2] Name or service not known"))[1] == "dns_nxdomain"
    assert qualify.probe_error(httpx.ConnectError("boom"))[1] == "other"


def test_real_refused_connection_on_loopback_is_undetermined():
    """Vrai client httpx, vraie pile réseau, boucle locale seulement : un port fermé."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with httpx.Client(timeout=2.0) as c:
        out = qualify.probe_websites([f"http://127.0.0.1:{port}/"], client=c,
                                     sleep=lambda _s: None)
    assert out[0]["error"] == "ConnectError" and out[0]["error_kind"] == "refused"
    assert QC.probe_class(out[0]) == QC.UNDETERMINED


# ── 3. Distance : la borne de la PASSE ───────────────────────────────────────

# RELEVÉ : « cinq estancos entre 3,2 et 5,8 km signalés borne 3 km » (Calp). Les trois
# distances intermédiaires sont RECONSTITUÉES (seules les bornes 3,2 et 5,8 sont citées).
CALP_ESTANCOS_KM = [3.2, 3.9, 4.4, 5.1, 5.8]
BOUNDS = {"pharmacy": 3000, "supermarket": 3000, "restaurant": 3000, "market": 25000,
          "tobacco": 2500, "rental": 25000}


def _estanco(i, km):
    p = poi("tobacco", f"Estanco {i}", dist=km * 1000)
    p["source_ref"] = f"claude:estancos:estanco-{i}"
    p["home_m"] = km * 1000
    return p


def test_calp_estancos_within_the_bound_of_their_pass():
    ok = [poi("pharmacy", f"p{i}") for i in range(40)]
    est = [_estanco(i, km) for i, km in enumerate(CALP_ESTANCOS_KM)]
    r = QC.check_distance(guide(pois=ok + est, category_bounds_m=BOUNDS))
    assert r["status"] == G and r["defects"] == []
    # Témoin : jugés sur le rayon de la RUBRIQUE (ancien banc), les cinq sortaient.
    for p in est:
        p.pop("source_ref")
    r = QC.check_distance(guide(pois=ok + est, category_bounds_m=BOUNDS))
    assert r["figures"]["hors borne"] == 5 and "borne rubrique 3 km" in r["defects"][0]


def test_web_pass_bound_read_where_the_pipeline_reads_it(monkeypatch):
    # L'objet COURANT de `enrich.settings` (un autre test recharge le module).
    from enrich import settings as settings_mod
    cur = settings_mod.settings
    assert QC.web_pass_bound_m("claude:estancos:x") == ("estancos",
                                                        cur.web_place_max_home_m)
    monkeypatch.setattr(cur, "web_place_max_home_m", 5000)
    est = [_estanco(i, km) for i, km in enumerate(CALP_ESTANCOS_KM)]
    r = QC.check_distance(guide(pois=est, category_bounds_m=BOUNDS))
    assert r["figures"]["hors borne"] == 2 and "borne passe estancos 5 km" in r["defects"][0]
    assert QC.web_pass_bound_m("claude:tobacco_shops:x")[1] == cur.tobacco_shop_radius_m
    assert QC.web_pass_bound_m("web:rental:x", {"rental": 25000}) == ("loueurs", 25000.0)
    assert QC.web_pass_bound_m("claude:market:x:3")[1] == pipeline.claude_enrich \
        .MARKET_MAX_DIST_M
    assert QC.web_pass_bound_m("web:reputed:x")[1] == pipeline._EDITORIAL_MAX_DIST_M
    assert QC.web_pass_bound_m("node/123") is None and QC.web_pass_bound_m(None) is None


# ── 4. Les vrais défauts restent vus ─────────────────────────────────────────

def test_barbate_phone_and_calp_cyrillic_name_still_flagged():
    ok = [poi("pharmacy", f"p{i}", phone="+34 956 43 71 2" + str(i % 10)) for i in range(30)]
    bad = poi("pharmacy", "Barbate", phone="+956437122")            # RELEVÉ
    r = QC.check_phones(guide(pois=ok + [bad]))
    assert r["status"] in (O, RED) and any("+956437122" in d for d in r["defects"])
    latin = [poi("restaurant", f"Casa {i}") for i in range(30)]
    cyr = poi("laundry", "Lavanda прачечная самообслуживания")       # RELEVÉ
    r = QC.check_names(guide(pois=latin + [cyr]))
    assert r["status"] in (O, RED) and r["defects"] == ["Lavanda прачечная самообслуживания"]


# ── 5. Aéroports ─────────────────────────────────────────────────────────────

def _ap(iata, cc, role, minutes, name=None):
    p = poi("airport", name or iata, dist=60_000)
    p.update({"airport_iata": iata, "airport_country": cc, "airport_role": role,
              "drive_min": minutes})
    return p


def _with(aps, **over):
    g = guide(**over)
    g["pois"] = [p for p in g["pois"] if p["category"] != "airport"] + aps
    return g


def test_barbate_8_12_tng_principal_ttu_second_is_orange():
    # RELEVÉ (8/12, ae0e522f ; CLAUDE.md V2-112) : TNG principal 49 min, TTU second 55 min.
    g = _with([_ap("TNG", "MA", "principal", 49.0, "Tanger Ibn Battuta"),
               _ap("TTU", "MA", "second", 55.0, "Sania Ramel")])
    r = QC.check_airports(g)
    assert r["status"] == O
    assert "autre pays (MA)" in r["defects"][0] and "TNG" in r["defects"][0]
    assert "TNG Tanger Ibn Battuta · MA · principal · 49 min" in r["figures"]["aéroports"]


def test_barbate_9_12_svq_xry_is_green():
    # RELEVÉ : SVQ et XRY (9/12). Rôles et temps RECONSTITUÉS : SVQ principal 125 min
    # (relevé de Zahora, V2-112b) — un principal n'a pas de borne de temps quand la fenêtre
    # est vide ; XRY régional 58 min (≤ 60 : le pipeline l'a retenu comme régional).
    g = _with([_ap("SVQ", "ES", "principal", 125.0), _ap("XRY", "ES", "regional", 58.0)],
              job={**guide()["job"], "airports_unreachable": [
                  {"iata": "TNG", "name": "Tangier", "snap_m": 41004},
                  {"iata": "TTU", "name": "Sania Ramel", "snap_m": 52259}]})
    r = QC.check_airports(g)
    assert r["status"] == G and r["defects"] == []
    # Les écartés sont rappelés à l'auditeur.
    assert any("injoignable par la route : TNG" in x and "41004 m" in x
               for x in r["to_audit"])


def test_airports_red_none_orange_beyond_pipeline_window_unknown_country_not_foreign():
    assert QC.check_airports(_with([]))["status"] == RED
    # Jerez à 67 min (relevé V2-112b) en régional : au-delà des 60 min du pipeline.
    r = QC.check_airports(_with([_ap("GIB", "GI", "principal", 97.0)]))
    assert r["status"] == O                       # principal à Gibraltar (GI ≠ ES)
    r = QC.check_airports(_with([_ap("SVQ", "ES", "principal", 125.0),
                                 _ap("XRY", "ES", "regional", 67.0)]))
    assert r["status"] == O and "régional ≤ 60 min" in r["defects"][0]
    # Second : la plus large de la fenêtre (90) et du ratio (1,3 × principal).
    assert QC.airport_time_bound("second", 100.0) == pytest.approx(130.0)
    assert QC.airport_time_bound("second", 30.0) == settings.airport_major_window_min
    assert QC.airport_time_bound("principal", 100.0) is None
    assert QC.airport_time_bound("fallback", None) is None
    r = QC.check_airports(_with([_ap("ALC", "ES", "principal", 50.0),
                                 _ap("MUR", "ES", "second", 66.0)]))
    assert r["status"] == G
    # Pays inconnu : à l'auditeur, jamais « étranger ».
    r = QC.check_airports(_with([_ap("ZZZ", None, "principal", 50.0)]))
    assert r["status"] == G and "pays inconnu" in r["to_audit"][0]
    assert QC.check_airports(guide(pois=None))["status"] == NM
    assert QC.check_airports in QC.SITE_CHECKS


# ── 6. Alerte « mémoire/coût » (partie 0) ────────────────────────────────────

def test_memory_cost_alert_is_how_the_pipeline_labels_a_partial_collection():
    """Constat de la partie 0 (V2-117) : une passe de règles de service dont la mémoire est
    fraîche mais qui demande les lieux INCONNUS du secteur écrivait `dec.step_note(coût)`
    — `source: memory`, coût omis — et la garde V2-78c criait « mémoire » + facturé.
    V2-118 (partie C) : l'étape dit « mémoire + collecte partielle » (`partial_note`), et
    la garde ne s'alarme plus d'une passe qui a demandé des lieux, ancien journal compris."""
    dec = sector.MemoryDecision(use=True, reason="fresh", age_days=3, content={})
    assert dec.step_note(5.51) == {"source": "memory", "age_days": 3}   # inchangé
    note = dec.partial_note(5.51, 2)
    assert note["source"] == "memory_partial" and note["cost_cts"] == 5.51
    for st in (note, {"source": "memory", "age_days": 3}):           # nouveau, ancien
        steps = {"service_rules_rental": {"ok": True, **st, "asked": 2, "from_memory": 9}}
        assert sector.memory_contradictions(steps, {"service_rules": 5.51}) == []


def test_memory_cost_alert_orange_with_explanation():
    steps = {"service_rules_rental": {"ok": True, "source": "memory", "age_days": 3,
                                      "asked": 2, "from_memory": 9},
             "memory_coherence": {"ok": False, "contradictions": [
                 {"pass": "service_rules", "cost_cts": 5.51}]}}      # RELEVÉ (Barbate)
    job = qualify.job_view(steps)
    assert job["memory_partial_passes"] == ["service_rules"]
    r = QC.check_technical(guide(job={**guide()["job"], **job}))
    assert r["status"] == O
    assert "service_rules (5.51 ct)" in r["defects"][0]
    assert "lieux INCONNUS du secteur" in r["defects"][0]
    # Sans collecte partielle au journal : toujours orange, « à examiner ».
    steps["service_rules_rental"]["asked"] = 0
    r = QC.check_technical(guide(job={**guide()["job"], **qualify.job_view(steps)}))
    assert r["status"] == O and "à examiner" in r["defects"][0]
    # Une vraie panne reste rouge, l'alerte s'y ajoute.
    r = QC.check_technical(guide(job={**guide()["job"], **qualify.job_view(steps),
                                      "judge_failed_batches": 1}))
    assert r["status"] == RED


# ── 7. Journal, estimation ───────────────────────────────────────────────────

def test_progress_line_printed_once(capsys):
    import qualify_country
    lg = logging.getLogger("casaguide.pipeline")
    buf: list[str] = []

    class H(logging.Handler):
        def emit(self, record):
            buf.append(record.getMessage())
    h = H(level=logging.INFO)
    # Gestionnaire posé sur le logger du pipeline lui-même (le filtre de logger agit
    # avant tout gestionnaire) ; état du logger forcé puis rétabli — indépendant de
    # la configuration laissée par d'autres tests.
    lg.addHandler(h)
    old = (lg.level, lg.disabled, logging.root.manager.disable)
    # Un test du CLI (`main`) a pu poser le filtre dans ce processus : on part sans.
    prior = [f for f in lg.filters if isinstance(f, qualify_country.ProgressEchoFilter)]
    for f in prior:
        lg.removeFilter(f)
    lg.setLevel(logging.INFO)
    lg.disabled = False
    logging.disable(logging.NOTSET)
    try:
        pipeline._progress("  ✓ ligne témoin")          # avant : imprimée ET journalisée
        assert buf == ["  ✓ ligne témoin"]
        f = qualify_country.install_log_dedup()
        assert qualify_country.install_log_dedup() is f   # posé une seule fois
        buf.clear()
        capsys.readouterr()
        pipeline._progress("  ✓ ligne témoin")
        pipeline.log.warning("avertissement du pipeline")
        assert capsys.readouterr().out.count("ligne témoin") == 1
        assert buf == ["avertissement du pipeline"]       # l'écho seul est retiré
    finally:
        lg.removeHandler(h)
        lg.setLevel(old[0])
        lg.disabled = old[1]
        logging.disable(old[2])
        for flt in list(lg.filters):
            if isinstance(flt, qualify_country.ProgressEchoFilter):
                lg.removeFilter(flt)
        for f in prior:
            lg.addFilter(f)


class _Conn:
    def __init__(self, by_country):
        self.by_country, self.asked = by_country, []

    def execute(self, sql, params):
        self.asked.append(params[0])
        rows = self.by_country.get(params[0], [])
        return type("C", (), {"fetchall": lambda _s: rows})()


def test_estimate_is_the_median_of_the_country_and_says_memory_matters():
    rows = [{"cost": c, "seconds": 600} for c in (972.0, 114.0, 120.0, 130.0, 98.0)]
    conn = _Conn({"ES": rows, None: [{"cost": 5000.0, "seconds": 9000}]})
    est = qualify.estimate_per_guide(conn, "es")
    assert est["cost_cts"] == 120.0 and conn.asked == ["ES"]
    assert "médiane des 5 derniers guides voyageur générés, en ES" in est["basis"]
    assert "déjà en mémoire" in est["memory_note"]
    # Aucun guide du pays : tous pays, et il le dit.
    conn = _Conn({None: [{"cost": 300.0, "seconds": 600}, {"cost": 100.0, "seconds": 60}]})
    est = qualify.estimate_per_guide(conn, "PT")
    assert est["cost_cts"] == 200.0 and "aucun guide du pays" in est["basis"]
    est = qualify.estimate_per_guide(_Conn({}), "PT")
    assert est["cost_cts"] == R.ESTIMATE_FALLBACK_COST_CTS


# ── 8. --recheck (base réelle) ───────────────────────────────────────────────

from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_qualify_run import _run, world  # noqa: E402,F401 — fixture

_TABLES = ("properties", "pois", "api_costs", "enrichment_jobs", "poi_translations",
           "area_facts", "guest_qualification_sites", "guest_countries",
           "guest_country_events", "guest_guide_orders")


def _fingerprint() -> dict:
    out = {}
    with psycopg.connect(settings.db_dsn) as c:
        for t in _TABLES:
            rows = c.execute(f"SELECT md5(string_agg(x::text, '|' ORDER BY x::text)) "
                             f"FROM {t} x").fetchone()[0]
            out[t] = rows
        out["guest_qualifications"] = c.execute(
            "SELECT md5(string_agg((id, country_code, state, sites_source, max_cost_cts, "
            "cost_cts, data_versions, prompt_versions, selection, started_at, finished_at, "
            "error)::text, '|' ORDER BY id)) FROM guest_qualifications").fetchone()[0]
    return out


def test_recheck_calls_neither_model_nor_pipeline_and_writes_only_report_and_verdict(
        world, monkeypatch):
    rep = _run(world)
    qid = rep["qualification_id"]
    first = Path(rep["report_path"])
    first_text = first.read_text(encoding="utf-8")
    ai_before = collections.Counter(world.ai.messages.creates)
    runs_before = list(world.runs)
    calls = collections.Counter()

    def forbidden(name):
        def f(*_a, **_k):
            calls[name] += 1
            raise AssertionError(f"{name} appelé pendant un rejeu")
        return f
    from api import guest_guides
    monkeypatch.setattr(guest_guides, "generate_guest_guide", forbidden("generate"))
    monkeypatch.setattr(pipeline, "run", forbidden("pipeline.run"))
    monkeypatch.setattr(qualify, "generate_site", forbidden("generate_site"))
    # Les guides du monde simulé n'affichent aucun site : on en pose deux (avant
    # l'empreinte), pour que le rejeu relève vraiment des sites.
    with psycopg.connect(settings.db_dsn) as c:
        n = c.execute(
            """UPDATE pois SET website = 'https://mort-' || left(id::text, 8) || '.example/'
                WHERE id IN (SELECT id FROM pois WHERE property_id = %s
                               AND status IN ('approved', 'edited') LIMIT 2)""",
            (rep["sites"][0]["property_id"],)).rowcount
        c.commit()
    assert n == 2
    before = _fingerprint()
    files_before = sorted(world.report_dir.iterdir())
    hits: list[str] = []

    def handler(request):
        hits.append(str(request.url))
        return httpx.Response(404)               # tous morts : le verdict change
    with httpx.Client(transport=httpx.MockTransport(handler)) as wc:
        re = qualify.recheck("ES", qid[:8], web_client=wc, report_dir=world.report_dir,
                             sleep=lambda _s: None)
    # Ni modèle, ni pipeline, ni génération.
    assert calls == collections.Counter()
    assert collections.Counter(world.ai.messages.creates) == ai_before
    assert world.runs == runs_before
    # Rien d'autre n'a bougé en base que rapport/verdict du passage rejoué.
    assert _fingerprint() == before
    with psycopg.connect(settings.db_dsn) as c:
        row = c.execute("SELECT verdict, report, report_path FROM guest_qualifications "
                        "WHERE id = %s", (qid,)).fetchone()
    assert row[0] == re["verdict"] and row[2] == re["report_path"]
    assert row[1]["recheck"]["previous_verdict"] == rep["verdict"]
    assert row[1]["recheck"]["previous_report_path"] == str(first)
    # L'ancien rapport est conservé, intact ; le nouveau a un nom distinct.
    assert first.read_text(encoding="utf-8") == first_text
    new = Path(re["report_path"])
    assert new != first and new.name.startswith("ES-") and f"reverif-{qid[:8]}" in new.name
    assert sorted(world.report_dir.iterdir()) == sorted(files_before + [new])
    md = new.read_text(encoding="utf-8")
    assert "Contrôles REJOUÉS" in md and "À vérifier par l'auditeur" in md
    keys = {r["key"] for r in re["sites"][0]["results"]}
    assert {"airports", "emergency", "websites"} <= keys
    # Sites relevés de nouveau : chaque site (404) relevé deux fois PAR guide qui
    # l'affiche (premier essai + second essai espacé).
    assert hits and all(n % 2 == 0 for n in collections.Counter(hits).values())
    assert any(u.startswith("https://mort-") for u in hits)
    # Deux rejeux de suite : deux fichiers, jamais d'écrasement.
    with httpx.Client(transport=httpx.MockTransport(handler)) as wc:
        re2 = qualify.recheck("ES", qid, web_client=wc, report_dir=world.report_dir,
                              sleep=lambda _s: None)
    assert Path(re2["report_path"]) not in (first, new) and new.exists()


def test_recheck_refuses_unknown_or_short_reference(world):
    with pytest.raises(qualify.QualifyError):
        qualify.recheck("ES", "abc", report_dir=world.report_dir)
    with pytest.raises(qualify.QualifyError):
        qualify.recheck("ES", "00000000", report_dir=world.report_dir)


def test_cli_recheck(world, monkeypatch, capsys):
    import qualify_country
    rep = _run(world)
    monkeypatch.setattr(qualify, "REPORT_DIR", world.report_dir)
    monkeypatch.setattr(qualify, "_default_web_client", lambda: httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))))
    assert qualify_country.main(["ES", "--recheck", rep["qualification_id"][:8]]) == 0
    out = capsys.readouterr().out
    assert "Contrôles REJOUÉS" in out and "rapport d'origine conservé" in out
    assert qualify_country.main(["ES", "--recheck", "x", "--run"]) == 2
    logging.getLogger("casaguide.pipeline").filters.clear()
