"""V2-111 — banc de qualification : CONTRÔLES AUTOMATIQUES (fonctions pures).

Chaque contrôle a son cas vert, orange et rouge sur des guides FABRIQUÉS ; le village est
jugé avec tolérance ; les listes de défauts sont bornées ; une donnée absente donne « non
mesurable », jamais vert. Le contrôle des sites web relève de vraies réponses d'un vrai
client httpx sur un faux serveur (200, 404, délai dépassé) — aucun réseau réel.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/

from api import qualify  # noqa: E402
from api import qualify_checks as QC  # noqa: E402
from api import qualify_rules as R  # noqa: E402

G, O, RED, NM = QC.GREEN, QC.ORANGE, QC.RED, QC.NM
LANGS = ["en", "es", "de", "nl", "it", "sq"]


def poi(cat, name=None, *, dist=500.0, phone=None, website=None, editorial=False,
        comment=None, desc=None, tr=None):
    name = name or f"{cat}-x"
    return {"id": name, "category": cat, "name": name, "name_shown": name,
            "dist_m": dist, "phone": phone, "website": website, "editorial": editorial,
            "owner_comment": comment, "description_md_src": desc,
            "owner_comment_src": comment,
            "translated": tr if tr is not None else
            {"description_md": LANGS if desc else [], "owner_comment": LANGS if comment
             else []}}


def guide(profile="city", **over) -> dict:
    """Un guide COMPLET (tout vert) ; `over` remplace des clés."""
    g = {
        "profile": profile, "label": "Ici", "country": "ES",
        "job": {"web_failures_remaining": [], "web_failures_recovered": [],
                "judge_failed_batches": 0, "place_ok": True, "place_commune": "Ici"},
        "held": False, "missing_langs": [], "expected_langs": LANGS,
        "duration_s": 600.0, "cost_cts": 300.0,
        "pois": [poi("pharmacy", phone="+34 965 11 22 33"),
                 poi("supermarket", phone="965 44 55 66"),
                 poi("restaurant", "Casa Pepe", editorial=True, comment="Le meilleur riz",
                     desc="Riz du jour"),
                 poi("airport", dist=60_000), poi("market", "Mercadillo")],
        "facts": {"emergency_numbers": {"items": [{"label": "UE", "number": "112"},
                                                  {"label": "GC", "number": "062"}]},
                  "activities": {"activities": [{"activity": "Surf"}]}},
        "category_bounds_m": {"pharmacy": 3000, "supermarket": 3000, "restaurant": 3000,
                              "market": 25000},
        "web_probes": [{"url": f"https://s{i}.example", "status": 200, "error": None}
                       for i in range(20)],
        "websites_total": 20,
    }
    g.update(over)
    return g


def status(fn, g, *a):
    return fn(g, *a)["status"]


def test_complete_guide_all_green():
    g = guide()
    res = QC.run_site_checks(g) + QC.run_country_checks([g, guide(), guide()])[:1]
    assert {r["key"]: r["status"] for r in res} == {r["key"]: G for r in res}, res
    assert QC.verdict([r["status"] for r in res], 3) == "vert"


# ── Technique ────────────────────────────────────────────────────────────────

def test_technical_red_on_each_kind_of_breakdown():
    for over in ({"held": True}, {"missing_langs": ["de"]},
                 {"job": {**guide()["job"], "judge_failed_batches": 1}},
                 {"job": {**guide()["job"], "web_failures_remaining":
                          [{"step": "markets", "reason": "x"}]}},
                 {"generation_error": "RuntimeError: boum"}):
        assert status(QC.check_technical, guide(**over)) == RED, over


def test_technical_orange_when_repaired_by_relaunch_and_nm_without_journal():
    g = guide(job={**guide()["job"], "web_failures_recovered":
                   [{"step": "markets", "reason": "429"}]})
    assert status(QC.check_technical, g) == O
    assert status(QC.check_technical, guide(job=None)) == NM


def test_cost_time_never_red():
    assert status(QC.check_cost_time, guide()) == G
    assert status(QC.check_cost_time, guide(duration_s=R.GUIDE_MAX_DURATION_S + 1,
                                            cost_cts=R.GUIDE_MAX_COST_CTS * 10)) == O
    assert status(QC.check_cost_time, guide(cost_cts=None)) == NM


# ── Complétude ───────────────────────────────────────────────────────────────

def _without(g, cat):
    g = copy.deepcopy(g)
    g["pois"] = [p for p in g["pois"] if p["category"] != cat]
    return g


@pytest.mark.parametrize("cat", ["pharmacy", "supermarket", "restaurant", "airport"])
def test_essentials_red_in_city_and_resort(cat):
    for profile in ("city", "resort"):
        r = QC.check_essentials(_without(guide(profile), cat))
        assert r["status"] == RED and r["defects"]


def test_access_by_train_station_is_enough():
    g = _without(guide(), "airport")
    g["pois"].append(poi("train_station"))
    assert status(QC.check_essentials, g) == G


def test_essentials_village_tolerance():
    v = guide("village")
    assert status(QC.check_essentials, _without(v, "restaurant")) == O
    assert status(QC.check_essentials, _without(v, "pharmacy")) == RED
    assert status(QC.check_essentials, guide("village", facts={})) == RED  # urgences


def test_essentials_missing_emergency_red_and_unreadable_nm():
    assert status(QC.check_essentials, guide(facts={})) == RED
    assert status(QC.check_essentials, guide(facts=None)) == NM
    assert status(QC.check_essentials, guide(pois=None)) == NM


@pytest.mark.parametrize("fn,breaker", [
    (QC.check_reputed, lambda g: [p.update(editorial=False) for p in g["pois"]]),
    (QC.check_markets, lambda g: g.update(pois=[p for p in g["pois"]
                                                if p["category"] != "market"])),
    (QC.check_activities, lambda g: g["facts"].update(activities={"activities": []})),
])
def test_zero_rubric_red_in_city_orange_in_village(fn, breaker):
    for profile, expected in (("city", RED), ("resort", RED), ("village", O)):
        g = copy.deepcopy(guide(profile))
        assert status(fn, g) == G
        breaker(g)
        assert status(fn, g) == expected, (fn.__name__, profile)


def test_reputed_needs_a_shown_coup_de_coeur():
    g = guide()
    for p in g["pois"]:
        p["owner_comment"] = "  "
    assert status(QC.check_reputed, g) == RED


# ── Cohérence ────────────────────────────────────────────────────────────────

def _many(n_ok, n_bad, **kw):
    ok = [poi("pharmacy", f"ok{i}", dist=100, **kw) for i in range(n_ok)]
    bad = [poi("pharmacy", f"far{i}", dist=100_000) for i in range(n_bad)]
    return ok + bad


def test_distance_green_orange_red():
    assert status(QC.check_distance, guide(pois=_many(100, 0))) == G
    assert status(QC.check_distance, guide(pois=_many(97, 3))) == O       # 3 %
    r = QC.check_distance(guide(pois=_many(90, 10)))                     # 10 %
    assert r["status"] == RED and r["figures"]["hors borne"] == 10


def test_distance_bounds_by_category_airport_apart():
    b = {"pharmacy": 3000}
    assert QC.distance_bound_m("pharmacy", b) == int(3000 * R.DIST_TOLERANCE)
    assert QC.distance_bound_m("airport", b) == R.DIST_AIRPORT_MAX_M
    assert QC.distance_bound_m("unknown", b) == R.DIST_FALLBACK_MAX_M
    g = guide(pois=[poi("airport", dist=150_000)] + _many(10, 0))
    assert status(QC.check_distance, g) == G
    # Une fiche sans emplacement (service en ligne) n'est pas jugée.
    g = guide(pois=[poi("babysitter", dist=None)] + _many(10, 0))
    assert QC.check_distance(g)["figures"]["fiches localisées"] == 10


def test_phones():
    assert QC.phone_matches_country("+34 965 11 22 33", "ES") is True
    assert QC.phone_matches_country("0034 965 11 22 33", "ES") is True
    assert QC.phone_matches_country("965 11 22 33", "ES") is True       # national
    assert QC.phone_matches_country("+33 1 23 45 67 89", "ES") is False
    assert QC.phone_matches_country("+41 21 644 44 44", "CH") is True
    assert QC.phone_matches_country("+34 1", "ZZ") is None
    ok = [poi("pharmacy", f"p{i}", phone="+34 965 000 00" + str(i % 10)) for i in range(97)]
    bad = [poi("pharmacy", f"f{i}", phone="+33 1 00 00 00 0" + str(i)) for i in range(10)]
    assert status(QC.check_phones, guide(pois=ok)) == G
    assert status(QC.check_phones, guide(pois=ok + bad[:3])) == O
    assert status(QC.check_phones, guide(pois=ok + bad)) == RED
    assert status(QC.check_phones, guide(pois=ok, country="ZZ")) == NM
    assert status(QC.check_phones, guide(pois=[poi("pharmacy")])) == NM


def _probes(n_ok, n_bad, n_refused=0):
    return ([{"url": f"https://ok{i}", "status": 200, "error": None} for i in range(n_ok)]
            + [{"url": f"https://ko{i}", "status": 404, "error": None}
               for i in range(n_bad)]
            + [{"url": f"https://bot{i}", "status": 403, "error": None}
               for i in range(n_refused)])


def test_websites_thresholds():
    assert status(QC.check_websites, guide(web_probes=_probes(20, 0))) == G
    assert status(QC.check_websites, guide(web_probes=_probes(19, 1))) == O    # 5 %
    assert status(QC.check_websites, guide(web_probes=_probes(17, 3))) == O    # 15 %
    assert status(QC.check_websites, guide(web_probes=_probes(16, 4))) == RED  # 20 %
    # Un refus d'automate (403) : le serveur répond.
    assert status(QC.check_websites, guide(web_probes=_probes(10, 0, 10))) == G
    assert status(QC.check_websites, guide(web_probes=None)) == NM
    assert status(QC.check_websites, guide(web_probes=[])) == NM


def test_probe_websites_on_a_fake_server_200_404_timeout():
    """Vrai client httpx, faux serveur : 200, 404, délai dépassé (l'exception RÉELLE de
    httpx), redirection non suivie (une requête par site). Rythme respecté. V2-117 : un
    site non vivant est relevé une SECONDE fois, après l'écart `WEB_RETRY_GAP_S` ; le 404
    (deux fois) est MORT, le délai dépassé INDÉTERMINÉ (listé à part, ne pèse pas)."""
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        host = request.url.host
        if host == "lent.example":
            raise httpx.ReadTimeout("délai", request=request)
        if host == "absent.example":
            return httpx.Response(404)
        if host == "redir.example":
            return httpx.Response(301, headers={"Location": "https://ailleurs.example/"})
        return httpx.Response(200, text="ok")
    pauses: list[float] = []
    urls = ["https://ok.example/", "https://absent.example/x", "https://lent.example/",
            "https://redir.example/"]
    with httpx.Client(transport=httpx.MockTransport(handler), timeout=0.1) as c:
        out = qualify.probe_websites(urls, client=c, pace_s=0.5, retry_gap_s=20.0,
                                     sleep=pauses.append)
    assert [(p["status"], p["error"]) for p in out] == [
        (200, None), (404, None), (None, "ReadTimeout"), (301, None)]
    assert [bool(p.get("retry")) for p in out] == [False, True, True, False]
    # une requête par site, puis une seule de plus pour chaque site non vivant
    assert hits == urls + ["https://absent.example/x", "https://lent.example/"]
    assert pauses == [0.5, 0.5, 0.5, 20.0, 0.5]
    r = QC.check_websites(guide(web_probes=out))
    assert r["figures"]["morts"] == 1 and r["figures"]["indéterminés"] == 1
    # 1 mort sur 4 (25 % > 15 %) : rouge ; le délai dépassé est seulement listé.
    assert r["status"] == RED and r["defects_total"] == 1
    assert any("lent.example" in x for x in r["to_audit"])


def test_sample_websites_bounded_and_deterministic():
    urls = [f"https://site{i}.example" for i in range(100)]
    s = qualify.sample_websites(urls)
    assert len(s) == R.WEB_SAMPLE_MAX and s == qualify.sample_websites(list(reversed(urls)))
    assert qualify.websites_of([{"website": "https://a"}, {"website": "https://a"},
                                {"website": "ftp://b"}, {"website": None}]) == ["https://a"]


# ── Lisibilité, langues ──────────────────────────────────────────────────────

def test_names():
    latin = [poi("restaurant", f"Casa {i}") for i in range(99)]
    greek = poi("airport", "Διεθνής Αερολιμένας")
    assert status(QC.check_names, guide(pois=latin)) == G
    assert status(QC.check_names, guide(pois=latin + [greek])) == O       # 1 %
    many = latin[:40] + [poi("x", f"Αερο{i}") for i in range(3)]
    r = QC.check_names(guide(pois=many))
    assert r["status"] == RED and r["figures"]["illisibles"] == 3


def test_place():
    assert status(QC.check_place, guide()) == G
    assert status(QC.check_place, guide(job={**guide()["job"], "place_ok": False})) == O
    assert status(QC.check_place, guide(job={**guide()["job"], "place_ok": None})) == NM


def test_languages():
    assert status(QC.check_languages, guide()) == G
    g = guide()
    g["pois"][2]["translated"] = {"description_md": LANGS, "owner_comment": LANGS[:-1]}
    r = QC.check_languages(g)
    assert r["status"] == RED and "sq" in r["defects"][0]
    assert status(QC.check_languages, guide(expected_langs=None)) == NM


# ── Urgences ─────────────────────────────────────────────────────────────────

def _em(*numbers):
    return {"emergency_numbers": {"items": [{"number": n} for n in numbers]}}


def test_emergency_common_number_is_enough_differences_go_to_the_auditor():
    """V2-117 : la règle V2-111 « identiques entre guides » était fausse (numéros locaux)."""
    gs = [guide(facts=_em("112", "062")), guide(facts=_em("062", " 112")),
          guide(facts=_em("112", "062"))]
    assert [r["status"] for r in QC.run_country_checks(gs)] == [G, G, G]
    gs[2] = guide(facts=_em("112", "091"))
    res = QC.run_country_checks(gs)
    assert [r["status"] for r in res] == [G, G, G]           # 112 en commun
    assert res[2]["defects"] == []
    assert "091" in res[2]["to_audit"][0] and "062" in res[0]["to_audit"][0]
    # Aucun numéro commun : orange (jamais rouge).
    res = QC.run_country_checks([guide(facts=_em("112")), guide(facts=_em("911"))])
    assert [r["status"] for r in res] == [O, O]


def test_emergency_absent_implausible_and_never_compared_to_a_table():
    assert QC.run_country_checks([guide(facts={})])[0]["status"] == RED
    # Un numéro invraisemblable à côté d'un vraisemblable : à l'auditeur, sans peser.
    r = QC.run_country_checks([guide(facts=_em("112", "9"))])[0]
    assert r["status"] == G and "invraisemblable : 9" in r["to_audit"][0]
    # Aucun numéro vraisemblable : rouge (comme aucun numéro).
    assert QC.run_country_checks([guide(facts=_em("11a2"))])[0]["status"] == RED
    assert QC.run_country_checks([guide(facts=None)])[0]["status"] == NM
    # Un guide sans numéro, deux avec : rouge pour lui seul.
    res = QC.run_country_checks([guide(facts=_em("112")), guide(facts={}),
                                 guide(facts=_em("112"))])
    assert [r["status"] for r in res] == [G, RED, G]
    # Un numéro inconnu de toute table mais plausible et cohérent : VERT — l'exactitude
    # est l'affaire de la partie B, et le contrôle le dit.
    r = QC.run_country_checks([guide(facts=_em("1234"))])[0]
    assert r["status"] == G and "partie B" in r["note"]
    assert not hasattr(QC, "EMERGENCY_TABLE") and not hasattr(R, "EMERGENCY_TABLE")


# ── Bornes, verdict ──────────────────────────────────────────────────────────

def test_defect_lists_are_bounded_total_kept():
    r = QC.check_distance(guide(pois=_many(0, 37)))
    assert len(r["defects"]) == R.MAX_DEFECTS_LISTED and r["defects_total"] == 37


def test_not_measurable_is_never_green():
    for fn in QC.SITE_CHECKS:
        empty = {"profile": "city", "country": "ES"}
        assert fn(empty)["status"] in (NM, RED), fn.__name__


def test_verdict():
    assert QC.verdict([G, G], 3) == "vert"
    assert QC.verdict([G, O], 3) == "orange"
    assert QC.verdict([G, NM], 3) == "orange"
    assert QC.verdict([O, RED], 3) == "rouge"
    assert QC.verdict([G], 2) == "non_concluant"
