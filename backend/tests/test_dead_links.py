"""V2-118 — liens morts à la fabrication, et l'étiquette « mémoire + collecte partielle ».

Ce qui est prouvé (aucun réseau : client HTTP simulé, base réelle) :
  1. les NEUF liens morts et les CINQ indéterminés relevés en production le 14/12
     (passage c203868b), sur des réponses simulées conformes à ce qui a été RELEVÉ
     (404, nom de domaine inexistant, 403, 406, délai dépassé) : neuf morts, cinq
     indéterminés — et le banc (`qualify.probe_websites` + `probe_class`) rend le même
     verdict sur les mêmes entrées ;
  2. retrait en base : la fiche reste, le lien part, trace dans `completion_meta.
     _dead_link` (ancienne valeur, motif, date, deux réponses), ligne `content_changes`
     pour une fiche retenue, rétablissement (`restore`, `--dead-link`) ; une saisie
     humaine morte n'est ni essayée ni retirée ;
  3. réseau en panne (tout échoue, ou témoin muet) : rien n'est retiré ;
  4. second essai trop tôt (attente plafonnée) : le mort est conservé ;
  5. pipeline : guide voyageur ET logement, réglage à 1 — tout vivant → mêmes fiches
     qu'à 0 ; tout mort → liens retirés, fiches gardées, étape `dead_links` ; panne → rien ;
  6. durée ajoutée sur un guide simulé de 200 fiches, délais réalistes (imprimée, `-s`) ;
  7. étiquette mémoire (partie C) : Barbate (5,51 ct, passe en partie en mémoire) ne lève
     plus l'alerte ; une passe « mémoire » qui paie sans lieu demandé la lève toujours.
"""
from __future__ import annotations

import json
import random
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))

from api import qualify, qualify_checks as QC  # noqa: E402
from enrich import dead_links as DL  # noqa: E402
from enrich import journal, pipeline, sector  # noqa: E402
from enrich.settings import settings  # noqa: E402
from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_web_ahead import (FakeAI, _prop, _run, _snapshot, _wipe,  # noqa: E402
                                  world)  # noqa: F401 — fixture

WITNESS = "https://witness.test/"

# ── Ce qui a été RELEVÉ (rejeu du banc, passage c203868b, 14/12, deux essais à 20 s) ──
NXDOMAIN, TIMEOUT = "nxdomain", "timeout"
DEAD_SEEN = {
    "https://lavandalaundrylavanderiaautoservicio.negocio.site/": (404, 404),
    "https://www.grupocooperativocajamar.es/es/particulares/oficinas/calpe/": (404, 404),
    "http://clubdeteniscalpe.com": (NXDOMAIN, NXDOMAIN),
    "https://www.restaurantedostoros.es": (NXDOMAIN, NXDOMAIN),
    "https://farmacia-rafael-ales-contreras.business.site/": (404, 404),
    "http://laaceiteradetrafalgar.com/hotel": (NXDOMAIN, NXDOMAIN),
    "http://www.asadorelnene.com/": (NXDOMAIN, NXDOMAIN),
    "https://taxivejer.es/": (NXDOMAIN, NXDOMAIN),
    "https://www.rentbiketours.com": (NXDOMAIN, NXDOMAIN),
}
UNSURE_SEEN = {
    "https://www.bancsabadell.com": (403, 403),
    "https://www.bbva.es": (403, 403),
    "https://www.mercadillos.org/calpe": (403, 403),
    "https://restaurantelabruma.com": (406, 406),
    "https://www.marinasalud.es": (TIMEOUT, TIMEOUT),
}
SEEN = {**DEAD_SEEN, **UNSURE_SEEN}


def _nx_error(url: str) -> httpx.ConnectError:
    """Comme httpx en vrai : ConnectError ← socket.gaierror(EAI_NONAME)."""
    try:
        try:
            raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")
        except socket.gaierror as exc:
            raise httpx.ConnectError("[Errno 8] nodename nor servname provided") from exc
    except httpx.ConnectError as e:
        return e


def _again_error() -> httpx.ConnectError:
    try:
        try:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        except socket.gaierror as exc:
            raise httpx.ConnectError("Temporary failure") from exc
    except httpx.ConnectError as e:
        return e


class Resp:
    def __init__(self, status):
        self.status_code = status


class Client:
    """Client simulé, sûr entre fils : `table[url] = (1er, 2e, …)` — un code HTTP,
    `NXDOMAIN`, `TIMEOUT`, `AGAIN` ; au-delà, la dernière réponse. Défaut : 200. Note
    chaque URL demandée. `delay(url)` simule la latence."""

    def __init__(self, table=None, *, default=200, delay=None):
        self.table, self.default, self.delay = dict(table or {}), default, delay
        self.lock = threading.Lock()
        self.seen: list[str] = []
        self.inflight = self.max_inflight = 0

    def get(self, url, follow_redirects=False):
        assert follow_redirects is False
        with self.lock:
            n = self.seen.count(url)
            self.seen.append(url)
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.delay:
                time.sleep(self.delay(url))
            seq = self.table.get(url)
            r = seq[min(n, len(seq) - 1)] if seq else self.default
            if r == NXDOMAIN:
                raise _nx_error(url)
            if r == TIMEOUT:
                raise httpx.ReadTimeout("timed out")
            if r == "again":
                raise _again_error()
            return Resp(r)
        finally:
            with self.lock:
                self.inflight -= 1

    def close(self):
        pass


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _settle(chk):
    """Attend la fin des premiers essais (leur heure est notée à la fin de l'essai)."""
    for f in list(chk._first.values()):
        f.result()


def _check(client, *, clock=None, sleep=None, gap=20.0, max_wait=3.0, witness=WITNESS,
           parallel=8):
    return DL.LinkCheck(client=client, parallel=parallel, retry_gap_s=gap,
                        max_wait_s=max_wait, witness=witness, clock=clock or Clock(),
                        sleep=sleep or (lambda s: None))


# ── 1. Les quatorze sites relevés ────────────────────────────────────────────

def test_recorded_sites_nine_dead_five_undetermined_same_as_bench():
    clock = Clock()
    chk = _check(Client(SEEN), clock=clock)
    chk.submit(list(SEEN))
    _settle(chk)
    clock.t += 25                    # premier essai parti bien avant (pendant le juge)
    res = chk.finish()
    chk.close()
    assert res["network_down"] is None
    cls = {u: p["class"] for u, p in res["probes"].items()}
    assert sorted(u for u, c in cls.items() if c == DL.DEAD) == sorted(DEAD_SEEN)
    assert sorted(u for u, c in cls.items() if c == DL.UNDETERMINED) == sorted(UNSURE_SEEN)
    assert res["wait_s"] == 0
    # Le banc, sur les mêmes réponses : même verdict, adresse par adresse.
    bench = qualify.probe_websites(list(SEEN), client=Client(SEEN), sleep=lambda s: None)
    assert {p["url"]: QC.probe_class(p) for p in bench} == cls
    # Une seule règle : le banc ré-exporte celle de la fabrication.
    assert QC.website_class is DL.website_class and QC.probe_class is DL.probe_class
    assert qualify.probe_error is DL.probe_error
    from api import qualify_rules as R
    assert R.WEB_DEAD_STATUSES == DL.DEAD_STATUSES
    # Les natures d'erreur relevées.
    nx = res["probes"]["https://taxivejer.es/"]
    assert nx["error_kind"] == "dns_nxdomain" and nx["retry"]["error_kind"] == "dns_nxdomain"
    assert res["probes"]["https://www.marinasalud.es"]["error_kind"] == "timeout"


def test_dead_once_then_alive_is_alive_and_undetermined_is_never_retried():
    url_flaky = "https://flaky.test/"
    c = Client({url_flaky: (404, 200), "https://refus.test/": (403, 404)})
    clock = Clock()
    chk = _check(c, clock=clock)
    chk.submit([url_flaky, "https://refus.test/"])
    _settle(chk)
    clock.t += 30
    res = chk.finish()
    assert res["probes"][url_flaky]["class"] == DL.ALIVE
    assert res["probes"]["https://refus.test/"]["class"] == DL.UNDETERMINED
    assert c.seen.count("https://refus.test/") == 1     # un indéterminé : un seul essai


# ── 3. Réseau en panne ───────────────────────────────────────────────────────

def test_network_down_when_more_than_half_get_no_answer():
    table = {u: ("again",) for u in list(SEEN)[:8]}
    table.update({u: (404,) for u in list(SEEN)[8:]})
    clock = Clock()
    chk = _check(Client(table), clock=clock)
    chk.submit(list(SEEN))
    _settle(chk)
    clock.t += 30
    res = chk.finish()
    assert res["network_down"] and "le réseau" in res["network_down"]


def test_network_down_when_everything_fails_even_as_nxdomain():
    """Hors ligne, macOS répond « nom inexistant » à TOUT : ce n'est pas 14 morts."""
    table = {u: (NXDOMAIN,) for u in SEEN}
    table[WITNESS] = (NXDOMAIN,)
    clock = Clock()
    chk = _check(Client(table), clock=clock)
    chk.submit(list(SEEN))
    _settle(chk)
    clock.t += 30
    assert chk.finish()["network_down"]


@pytest.mark.parametrize("witness_seq", [(TIMEOUT, 200), (200, TIMEOUT), (503, 200)],
                         ids=["muet-1er", "muet-2e", "témoin-5xx"])
def test_network_down_when_witness_is_silent(witness_seq):
    table = {**SEEN, WITNESS: witness_seq}
    clock = Clock()
    chk = _check(Client(table), clock=clock)
    chk.submit(list(SEEN))
    _settle(chk)
    clock.t += 30
    res = chk.finish()
    assert res["network_down"] and "témoin" in res["network_down"]


# ── 4. Second essai trop tôt ─────────────────────────────────────────────────

def test_slow_site_beyond_the_budget_is_kept_and_wait_is_bounded():
    """Un site qui ne répond pas dans le budget (premier essai encore en cours) est
    conservé ; l'attente ajoutée ne dépasse pas le budget (horloge réelle)."""
    slow, dead = "https://lent.test/", "https://mort.test/"
    c = Client({dead: (404,)}, delay=lambda u: 3.0 if u == slow else 0.0)
    chk = DL.LinkCheck(client=c, parallel=4, retry_gap_s=0.0, max_wait_s=0.6,
                       witness=WITNESS)
    chk.submit([slow, dead])
    t0 = time.monotonic()
    res = chk.finish()
    blocked = time.monotonic() - t0
    chk.close()
    assert blocked < 0.9 and res["wait_s"] <= 0.7
    assert res["probes"][slow]["pending"] and res["probes"][slow]["class"] == DL.UNDETERMINED
    assert res["probes"][dead]["class"] == DL.DEAD and res["network_down"] is None


def test_second_try_too_soon_keeps_the_link_and_wait_is_capped():
    clock, slept = Clock(), []

    def sleep(s):
        slept.append(s)
        clock.t += s
    url = "https://late.test/"
    chk = _check(Client({url: (404,)}), clock=clock, sleep=sleep, gap=20, max_wait=3)
    chk.submit([url])
    _settle(chk)
    clock.t += 5                     # premier essai il y a 5 s : il en manque 15
    res = chk.finish()
    assert res["probes"][url]["class"] == DL.UNDETERMINED
    assert res["probes"][url]["too_soon"] is True and "retry" not in res["probes"][url]
    assert slept == [] and res["wait_s"] == 0
    # Il en manque 2 s : on attend 2 s, et le second essai a lieu.
    clock2, slept2 = Clock(), []

    def sleep2(s):
        slept2.append(s)
        clock2.t += s
    chk = _check(Client({url: (404,)}), clock=clock2, sleep=sleep2, gap=20, max_wait=5)
    chk.submit([url])
    _settle(chk)
    clock2.t += 18
    res = chk.finish()
    assert slept2 == [2.0] and res["probes"][url]["class"] == DL.DEAD


# ── 2. Base : retrait, trace, épargne, rétablissement ───────────────────────

@pytest.fixture()
def guide_rows():
    oid, pid = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'D')",
                  (oid, f"{oid}@test.local"))
        c.execute("""INSERT INTO properties (id, owner_id, name, address_line1, city,
                         country_code) VALUES (%s, %s, 'DL', 'C/ 1', 'Barbate', 'ES')""",
                  (pid, oid))
        ids = {}
        for i, url in enumerate(list(SEEN) + ["https://vivant.test/"]):
            ids[url] = c.execute(
                """INSERT INTO pois (property_id, category_code, name, geom, website,
                                     source, source_ref, status)
                   VALUES (%s, 'restaurant', %s, ST_SetSRID(ST_MakePoint(-5.9, 36.19), 4326),
                           %s, 'osm', %s, %s) RETURNING id""",
                (pid, f"Lieu {i}", url, f"node/{9000 + i}",
                 "approved" if i % 2 else "suggested")).fetchone()[0]
        # Une saisie humaine MORTE : jamais essayée, jamais retirée.
        ids["human"] = c.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, website, source,
                                 source_ref, status, human_fields)
               VALUES (%s, 'restaurant', 'Saisi', ST_SetSRID(ST_MakePoint(-5.9, 36.19), 4326),
                       'https://saisi-mort.test/', 'osm', 'node/9999', 'edited',
                       ARRAY['website'])
               RETURNING id""", (pid,)).fetchone()[0]
        c.commit()
    yield pid, ids
    with psycopg.connect(settings.db_dsn) as c:
        c.execute("DELETE FROM properties WHERE id = %s", (pid,))
        c.execute("DELETE FROM owners WHERE id = %s", (oid,))
        c.commit()


def _poi(pid, poi_id):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return c.execute("SELECT * FROM pois WHERE id = %s", (str(poi_id),)).fetchone()


def test_removal_keeps_the_fiche_traces_and_spares_human_input(guide_rows):
    pid, ids = guide_rows
    client = Client({**SEEN, "https://saisi-mort.test/": (404,)})
    clock = Clock()
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        journal.declare(c, "system", batch_id=str(uuid.uuid4()))
        test, human, restored = DL.candidates(c, pid)
        assert [str(h["id"]) for h in human] == [str(ids["human"])] and restored == []
        chk = _check(client, clock=clock)
        chk.submit(DL.urls_of(test))
        _settle(chk)
        clock.t += 30
        res = chk.finish()
        removed = DL.remove_dead(c, test, res["probes"], job_id=None)
        c.commit()
    assert "https://saisi-mort.test/" not in client.seen          # jamais essayée
    assert sorted(r["url"] for r in removed) == sorted(DEAD_SEEN)
    for url in DEAD_SEEN:
        p = _poi(pid, ids[url])
        assert p is not None and p["website"] is None              # la fiche reste
        tr = p["completion_meta"]["_dead_link"]
        assert tr["url"] == url and "deux essais" in tr["reason"] and tr["removed_at"]
        assert tr["first"] and tr["retry"]                         # les deux réponses
    assert _poi(pid, ids["https://taxivejer.es/"])["completion_meta"]["_dead_link"][
        "first"]["error_kind"] == "dns_nxdomain"
    for url in UNSURE_SEEN:
        assert _poi(pid, ids[url])["website"] == url               # indéterminé : rien
    assert _poi(pid, ids["https://vivant.test/"])["website"] == "https://vivant.test/"
    assert _poi(pid, ids["human"])["website"] == "https://saisi-mort.test/"
    # Journal : une ligne `content_changes` pour chaque fiche RETENUE, aucune sinon.
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        ch = c.execute("SELECT entity_id, old_value, new_value, actor FROM content_changes "
                       "WHERE property_id = %s AND field = 'website'", (pid,)).fetchall()
        retained = {str(ids[u]) for u in DEAD_SEEN
                    if _poi(pid, ids[u])["status"] == "approved"}
    assert {str(r["entity_id"]) for r in ch} == retained and retained
    assert all(r["actor"] == "system" and r["new_value"] is None for r in ch)


def test_dead_link_can_be_restored_both_ways(guide_rows):
    pid, ids = guide_rows
    url_s = "https://lavandalaundrylavanderiaautoservicio.negocio.site/"   # index 0 : suggested
    url_a = "https://www.grupocooperativocajamar.es/es/particulares/oficinas/calpe/"  # approved
    clock = Clock()
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        test, _h, _r = DL.candidates(c, pid)
        chk = _check(Client(SEEN), clock=clock)
        chk.submit(DL.urls_of(test))
        _settle(chk)
        clock.t += 30
        DL.remove_dead(c, test, chk.finish()["probes"])
        c.commit()
    # Fiche retenue : retour arrière du journal (auteur support).
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        cid = c.execute("SELECT id FROM content_changes WHERE entity_id = %s AND "
                        "field = 'website'", (str(ids[url_a]),)).fetchone()["id"]
        assert journal.revert_change(c, cid, actor="support").outcome == "reverted"
        c.commit()
    assert _poi(pid, ids[url_a])["website"] == url_a
    # Fiche « suggested » (non journalisée) : `--dead-link`.
    import revert_changes
    assert revert_changes.main(["--dead-link", str(ids[url_s]), "--dry-run"]) == 0
    assert _poi(pid, ids[url_s])["website"] is None                 # à blanc : rien
    assert revert_changes.main(["--dead-link", str(ids[url_s])]) == 0
    p = _poi(pid, ids[url_s])
    assert p["website"] == url_s and "_dead_link" not in p["completion_meta"]
    assert p["completion_meta"]["_dead_link_restored"]["url"] == url_s
    # La fabrication suivante l'épargne.
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        test, _h, restored = DL.candidates(c, pid)
        assert [str(r["id"]) for r in restored] == [str(ids[url_s])]
        # Rien à rétablir deux fois ; une saisie humaine entre-temps l'emporte.
        assert DL.restore(c, ids[url_s])["outcome"] == "nothing"
        c.rollback()


def test_removal_never_touches_a_field_locked_in_between(guide_rows):
    """La garde `human_fields` est redite dans le SQL : une saisie arrivée entre la
    lecture et l'écriture gagne."""
    pid, ids = guide_rows
    url = "https://taxivejer.es/"
    clock = Clock()
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        test, _h, _r = DL.candidates(c, pid)
        c.execute("UPDATE pois SET human_fields = ARRAY['website'] WHERE id = %s",
                  (ids[url],))
        chk = _check(Client(SEEN), clock=clock)
        chk.submit(DL.urls_of(test))
        _settle(chk)
        clock.t += 30
        removed = DL.remove_dead(c, test, chk.finish()["probes"])
        c.commit()
    assert url not in {r["url"] for r in removed}
    assert _poi(pid, ids[url])["website"] == url


# ── 5. Pipeline ──────────────────────────────────────────────────────────────

@pytest.fixture()
def on(monkeypatch):
    """Réglage à 1, attente nulle, client injecté via `dead_links.make_client`."""
    box = {"client": Client()}
    monkeypatch.setattr(settings, "dead_links_enabled", True)
    monkeypatch.setattr(settings, "dead_links_retry_gap_s", 0.0)
    monkeypatch.setattr(settings, "dead_links_witness", WITNESS)
    monkeypatch.setattr(settings, "web_parallel", 1)
    monkeypatch.setattr(DL, "make_client", lambda *_a, **_k: box["client"])
    return box


def _sites(pid):
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        return {str(r["id"]): (r["website"], r["completion_meta"]) for r in c.execute(
            "SELECT id, website, completion_meta FROM pois WHERE property_id = %s",
            (pid,))}


@pytest.mark.parametrize("guest", [True, False], ids=["voyageur", "logement"])
def test_pipeline_all_alive_changes_nothing_but_the_step(world, http_client, on,
                                                        monkeypatch, guest):
    snaps = {}
    for flag in (False, True):
        _wipe()
        monkeypatch.setattr(settings, "dead_links_enabled", flag)
        pid = _prop(world, guest)
        res = _run(pid, FakeAI(), http_client, guest=guest)
        snaps[flag] = _snapshot(pid, res["job_id"])
    step = snaps[True]["steps"].pop("dead_links")
    for k in ("pois", "facts", "picks", "costs", "steps"):
        assert snaps[False][k] == snaps[True][k], k
    assert step["ok"] and step["tested"] > 0 and step["dead_removed"] == 0
    assert step["network_down"] is None
    assert any(p[7] for p in snaps[True]["pois"])                 # des sites existent


@pytest.mark.parametrize("guest", [True, False], ids=["voyageur", "logement"])
def test_pipeline_removes_dead_links_keeps_fiches(world, http_client, on, guest):
    on["client"] = Client(default=404)
    on["client"].table[WITNESS] = (200,)
    pid = _prop(world, guest)
    res = _run(pid, FakeAI(), http_client, guest=guest)
    sites = _sites(pid)
    assert sites and all(w is None for w, _m in sites.values())
    traced = [m["_dead_link"] for _w, m in sites.values() if m and "_dead_link" in m]
    assert traced and all(t["first"]["status"] == 404 and t["retry"]["status"] == 404
                          and t["job_id"] == res["job_id"] for t in traced)
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        st = c.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                       (res["job_id"],)).fetchone()["steps"]["dead_links"]
        n_journal = c.execute("SELECT count(*) n FROM content_changes WHERE "
                              "property_id = %s AND field = 'website' AND new_value = 'null'::jsonb",
                              (pid,)).fetchone()["n"]
        status = c.execute("SELECT status FROM properties WHERE id = %s",
                           (pid,)).fetchone()["status"]
    assert st["dead_removed"] == len(traced) and st["dead"] == st["tested"]
    assert len(st["removed"]) == len(traced)
    # Guide voyageur : fiches retenues par le juge AVANT le retrait → journalisées ;
    # logement : fiches « suggested » → trace dans completion_meta seulement.
    assert ((n_journal == len(traced)) if guest else n_journal == 0), (n_journal, traced)
    if guest:
        assert status == "published"


def test_pipeline_network_down_removes_nothing(world, http_client, on):
    on["client"] = Client(default=404)
    on["client"].table[WITNESS] = (TIMEOUT,)
    pid = _prop(world, True)
    res = _run(pid, FakeAI(), http_client, guest=True)
    sites = _sites(pid)
    assert any(w for w, _m in sites.values())
    assert not any(m and "_dead_link" in m for _w, m in sites.values())
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        st = c.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                       (res["job_id"],)).fetchone()["steps"]["dead_links"]
    assert st["dead_removed"] == 0 and "témoin" in st["network_down"]


def test_pipeline_check_failure_never_breaks_the_guide(world, http_client, on, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("panne du contrôle")
    monkeypatch.setattr(DL.LinkCheck, "finish", boom)
    pid = _prop(world, True)
    res = _run(pid, FakeAI(), http_client, guest=True)
    with psycopg.connect(settings.db_dsn, row_factory=dict_row) as c:
        job = c.execute("SELECT status, steps FROM enrichment_jobs WHERE id = %s",
                        (res["job_id"],)).fetchone()
        st = c.execute("SELECT status FROM properties WHERE id = %s", (pid,)).fetchone()
    assert job["status"] == "done" and st["status"] == "published"
    assert job["steps"]["dead_links"]["ok"] is False
    assert job["steps"]["judge"]["approved"] > 0


# ── Décompte à blanc (ops/dead_links.py) ─────────────────────────────────────

def test_ops_dry_run_writes_nothing(guide_rows, capsys):
    pid, ids = guide_rows
    import dead_links as ops_dl
    with psycopg.connect(settings.db_dsn) as c:
        token = c.execute("UPDATE properties SET status = 'published' WHERE id = %s "
                          "RETURNING guide_token", (pid,)).fetchone()[0]
        c.commit()
    before = _sites(pid)

    def factory():
        return _check(Client({**SEEN, "https://saisi-mort.test/": (404,)}), gap=0.0)
    assert ops_dl.main(["--token", token], check_factory=factory) == 0
    out = capsys.readouterr().out
    assert _sites(pid) == before                                   # rien n'est écrit
    for url in DEAD_SEEN:
        assert f"serait retiré : {url}" in out
    assert "https://saisi-mort.test/" not in out.split("serait retiré")[-1] or \
        "saisi-mort" not in out
    assert "9 lien(s) seraient retirés sur 1 guide(s)" in out


# ── 6. Durée ajoutée : 200 fiches, délais réalistes ─────────────────────────

def _realistic(url: str) -> float:
    rnd = random.Random(url)
    if "dead-nx" in url:
        return rnd.uniform(0.02, 0.15)            # réponse DNS négative : rapide
    if "slow" in url:
        return 5.0                                # délai dépassé (simulé au plafond)
    return rnd.uniform(0.15, 1.8)                 # page d'accueil : 150 ms à 1,8 s


def test_added_time_on_a_200_fiche_guide_is_small(capsys):
    """200 fiches avec site (pire cas), 16 essais à la fois. Le premier tour part à la
    fin de la moisson ; le juge et les passes durent bien plus que lui. Mesuré : le
    temps BLOQUÉ en fin de fabrication (`finish`), délais réels (time.sleep)."""
    urls = [f"https://site-{i}.test/" for i in range(170)]
    urls += [f"https://dead-nx-{i}.test/" for i in range(12)]
    urls += [f"https://dead-404-{i}.test/" for i in range(10)]
    urls += [f"https://slow-{i}.test/" for i in range(8)]
    table = {u: (NXDOMAIN,) for u in urls if "dead-nx" in u}
    table.update({u: (404,) for u in urls if "dead-404" in u})
    table.update({u: (TIMEOUT,) for u in urls if "slow" in u})
    out = {}
    for label, overlap_s in (("lancé à la fin de la moisson (attente existante ~25 s)", 25.0),
                             ("pire cas : tout lancé au dernier moment", 0.0)):
        client = Client(table, delay=_realistic)
        chk = DL.LinkCheck(client=client, parallel=16, retry_gap_s=20.0, max_wait_s=4.0,
                           witness=WITNESS)
        t0 = time.monotonic()
        chk.submit(urls)
        first_round = None
        if overlap_s:
            # Le premier tour se termine pendant l'attente existante (passes web, juge) ;
            # on attend sa fin réelle, puis on fait comme si 25 s s'étaient écoulées
            # depuis (horloge décalée) plutôt que de dormir.
            _settle(chk)
            first_round = time.monotonic() - t0
            shift = time.monotonic()
            chk.clock = lambda: time.monotonic() - shift + 1e6
            chk._done_at = {u: 1e6 - overlap_s for u in chk._done_at}
        t1 = time.monotonic()
        res = chk.finish()
        blocked = time.monotonic() - t1
        chk.close()
        t = DL.tally(res["probes"])
        out[label] = (blocked, first_round, t)
        assert t["tested"] == 200 and res["network_down"] is None
        assert client.max_inflight <= 16
        assert blocked < 5.0, (label, blocked)
    assert out["lancé à la fin de la moisson (attente existante ~25 s)"][2]["dead"] == 22
    with capsys.disabled():
        for label, (wait, first, t) in out.items():
            print(f"\n[V2-118 durée] {label} : attente ajoutée {wait:.2f} s"
                  + (f" (premier tour en arrière-plan : {first:.1f} s)" if first else "")
                  + f" — {t['tested']} sites, {t['dead']} morts retirables, "
                    f"{t['undetermined']} indéterminés (dont {t['too_soon']} morts "
                    "conservés faute de second essai à temps)")


# ── 7. Étiquette « mémoire + collecte partielle » (partie C) ────────────────

def test_barbate_partial_memory_no_longer_alarms():
    """RELEVÉ (Barbate, 14/12) : `service_rules` 5,51 ct, passe en partie en mémoire."""
    old_journal = {"service_rules_rental": {"ok": True, "source": "memory", "age_days": 3,
                                            "asked": 2, "from_memory": 9}}
    assert sector.memory_contradictions(old_journal, {"service_rules": 5.51}) == []
    dec = sector.MemoryDecision(use=True, reason="memory", age_days=3, content={})
    note = dec.partial_note(5.51, 2)
    assert note == {"source": "memory_partial",
                    "source_label": "mémoire + collecte partielle", "age_days": 3,
                    "asked": 2, "cost_cts": 5.51}
    new_journal = {"service_rules_rental": {"ok": True, **note, "from_memory": 9}}
    assert sector.memory_contradictions(new_journal, {"service_rules": 5.51}) == []


def test_memory_pass_that_pays_without_reason_still_alarms():
    for st in ({"source": "memory", "age_days": 3, "asked": 0},
               {"source": "memory", "age_days": 3},
               {"source": "memory_partial", "asked": 0, "cost_cts": 1.0}):
        assert sector.memory_contradictions({"service_rules_taxi": dict(st)},
                                            {"service_rules": 5.51}) == [
            {"pass": "service_rules", "cost_cts": 5.51}]
    assert sector.memory_contradictions({"reputed_sorties": {"source": "memory"}},
                                        {"reputed_sorties": 47.74}) == [
        {"pass": "reputed_sorties", "cost_cts": 47.74}]


def test_service_rules_step_says_partial_memory(monkeypatch):
    """Le pipeline écrit l'étiquette : 2e guide du secteur, un lieu connu, un nouveau."""
    from enrich import claude_enrich as ce, db as edb
    from tests.test_pipeline import FakeMessages  # noqa: F401 — même monde

    def fake_qualify(code, label, pois, city, cc, client, today=None):
        return ({ce._norm_service_name(p["name"]): {"phone": "+34 956 43 71 22",
                                                    "source_url": "https://e.test"}
                 for p in pois}, {"cost_cts": 5.51, "attempts": []})
    monkeypatch.setattr(ce, "qualify_services", fake_qualify)
    oid, pid = str(uuid.uuid4()), str(uuid.uuid4())
    with edb.connect() as c:
        c.execute("INSERT INTO owners (id, email, full_name) VALUES (%s, %s, 'B')",
                  (oid, f"{oid}@test.local"))
        c.execute("INSERT INTO properties (id, owner_id, name, address_line1, city, "
                  "country_code) VALUES (%s, %s, 'B', 'C/ 1', 'Barbate', 'ES')", (pid, oid))
        c.execute("DELETE FROM area_facts WHERE country_code='ES'")
        jid = str(uuid.uuid4())
        c.execute("INSERT INTO enrichment_jobs (id, property_id, trigger, status) "
                  "VALUES (%s,%s,'manual','running')", (jid, pid))
        c.commit()
        prop = {"id": pid, "city": "Barbate", "country_code": "ES",
                "lat": 36.19, "lon": -5.92}
        summary = {"cost_cts": 0.0, "service_dropped": 0, "service_qualified": 0}
        try:
            pipeline._apply_service_rules_step(c, "taxi", [{"name": "Taxi Barbate"}], prop,
                                               object(), jid, summary, "2026-12-14")
            c.commit()
            pipeline._apply_service_rules_step(
                c, "taxi", [{"name": "Taxi Barbate"}, {"name": "Misajora"}], prop,
                object(), jid, summary, "2026-12-14")
            c.commit()
            steps = c.execute("SELECT steps FROM enrichment_jobs WHERE id=%s",
                              (jid,)).fetchone()["steps"]
        finally:
            c.execute("DELETE FROM area_facts WHERE country_code='ES'")
            c.execute("DELETE FROM properties WHERE id = %s", (pid,))
            c.execute("DELETE FROM owners WHERE id = %s", (oid,))
            c.commit()
    st = steps["service_rules_taxi"]
    assert st["source"] == "memory_partial" and st["asked"] == 1
    assert st["cost_cts"] == 5.51 and st["from_memory"] == 1
    assert st["source_label"] == "mémoire + collecte partielle"
    assert sector.memory_contradictions(steps, {"service_rules": 11.02}) == []
