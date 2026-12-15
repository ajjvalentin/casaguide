"""Liens morts (V2-118) — UN classement des sites web, partagé par le banc et la fabrication.

Le banc de qualification (V2-111/V2-117, `api.qualify` / `api.qualify_checks`) classait
déjà les sites relevés : VIVANT (2xx/3xx), MORT (404, 410, ou nom de domaine inexistant),
INDÉTERMINÉ pour tout le reste (refus d'automate 401/403/405/406/429, autres 4xx, 5xx,
délai dépassé, connexion refusée, panne DNS temporaire). Ce classement est DÉPLACÉ ici
sans changer ses résultats (`website_class`, `probe_class`, `probe_error`, `probe_once` ;
le banc les ré-exporte sous leurs anciens noms) : le banc et la fabrication jugent pareil.

À LA FABRICATION (réglage `CASAGUIDE_DEAD_LINKS`, défaut 0 = chemin d'avant à l'octet
près : aucun essai, aucune étape au journal) :

  1. `LinkCheck.submit` lance le PREMIER essai des sites d'un guide en arrière-plan (fils
     parallèles, délai court), pendant une attente qui existe déjà — à la fin de la
     moisson (pendant les passes web), puis un complément avant le juge (pendant le
     juge) ; aucun essai n'arrête le fil du pipeline.
  2. `LinkCheck.finish` (fin de fabrication) attend les premiers essais, puis fait le
     SECOND essai des seuls MORTS, au moins `retry_gap_s` après leur premier essai (déjà
     écoulé en pratique : le premier essai est parti des minutes plus tôt). Tout cela
     tient dans un BUDGET (`max_wait_s`, 4 s) : ce qui n'a pas répondu à temps, ou un mort
     dont le second essai viendrait trop tôt, est CONSERVÉ (`pending`, `too_soon`).
  3. Mort aux deux essais → le lien est retiré de la fiche ; la fiche reste. Un
     indéterminé ne change rien.

Garde-fous :
  · une SAISIE HUMAINE (`website` dans `human_fields`) n'est ni essayée ni retirée ; un
    lien RÉTABLI à la main (`completion_meta._dead_link_restored`) non plus ;
  · RÉSEAU EN PANNE : si plus de la moitié des sites n'ont reçu AUCUNE réponse HTTP au
    premier essai, ou si le site TÉMOIN ne répond pas (premier essai ou second), aucun
    lien n'est retiré pour ce guide, et le journal le dit ;
  · TRACE et RÉVERSIBILITÉ : l'ancienne valeur, le motif, la date et les deux réponses
    sont gardés dans `pois.completion_meta._dead_link` (TOUJOURS — c'est la seule place
    qui garde le motif et les réponses) ; une fiche RETENUE (guide voyageur, après le
    juge) a EN PLUS sa ligne `content_changes` (déclencheur, auteur `system`, lot et job
    de l'exécution). Rétablir : `restore` (ou `ops/revert_changes.py --dead-link
    POI_ID`), qui marque `_dead_link_restored` pour que la fabrication suivante épargne
    ce lien.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures

log = logging.getLogger("casaguide.dead_links")

# ── Classement (déplacé de api.qualify_checks / api.qualify, résultats inchangés) ──

ALIVE, DEAD, UNDETERMINED = "vivant", "mort", "indéterminé"
DEAD_STATUSES = frozenset({404, 410})


def website_class(status: int | None, error: str | None = None,
                  error_kind: str | None = None) -> str:
    """Classe d'UNE réponse (V2-117) : vivant (2xx/3xx) ; mort (404/410, ou nom de
    domaine inexistant — `error_kind == "dns_nxdomain"`, reconnu par `probe_error`) ;
    indéterminé pour tout le reste (refus d'automate 401/403/405/406/429, autres 4xx,
    5xx, délai dépassé, connexion refusée, panne DNS temporaire). PURE."""
    if error or status is None:
        return DEAD if error_kind == "dns_nxdomain" else UNDETERMINED
    if status < 400:
        return ALIVE
    if status in DEAD_STATUSES:
        return DEAD
    return UNDETERMINED


def probe_class(p: dict) -> str:
    """Classe d'un site relevé, sur ses DEUX essais : vivant si l'un des essais l'est ;
    mort si les deux le disent ; indéterminé sinon. Un relevé sans second essai (rapport
    d'avant V2-117) est classé sur son seul essai."""
    first = website_class(p.get("status"), p.get("error"), p.get("error_kind"))
    retry = p.get("retry")
    if not retry:
        return first
    second = website_class(retry.get("status"), retry.get("error"), retry.get("error_kind"))
    if ALIVE in (first, second):
        return ALIVE
    if first == second == DEAD:
        return DEAD
    return UNDETERMINED


_DNS_NXDOMAIN = frozenset(e for e in (getattr(socket, "EAI_NONAME", None),
                                       getattr(socket, "EAI_NODATA", None)) if e is not None)
_DNS_TEMPORARY = frozenset(e for e in (getattr(socket, "EAI_AGAIN", None),) if e is not None)
# Textes de `gai_strerror` pour « ce nom n'existe pas » (glibc, macOS) — repli quand la
# chaîne d'exceptions a perdu le `socket.gaierror` d'origine.
_NXDOMAIN_TEXTS = ("name or service not known", "nodename nor servname provided",
                   "no address associated with hostname")


def probe_error(exc: BaseException) -> tuple[str, str]:
    """(nom, nature) d'une panne de relevé (V2-117, partie 0). `httpx.ConnectError` ne dit
    pas, par son TYPE, si le nom de domaine n'existe plus ou si le serveur refuse : la
    cause est dans la chaîne (`__cause__` / `__context__`) — `socket.gaierror` errno
    EAI_NONAME/EAI_NODATA (« Name or service not known », « nodename nor servname
    provided », « No address associated with hostname ») = nom INEXISTANT ; EAI_AGAIN
    (« Temporary failure in name resolution ») = résolveur muet, temporaire ;
    `ConnectionRefusedError` = serveur qui refuse ; `TimeoutError`/`*Timeout` = délai.
    Nature ∈ dns_nxdomain, dns_temporary, dns_other, refused, timeout, other."""
    name = type(exc).__name__
    seen, e = set(), exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, socket.gaierror):
            if e.errno in _DNS_NXDOMAIN:
                return name, "dns_nxdomain"
            if e.errno in _DNS_TEMPORARY:
                return name, "dns_temporary"
            return name, "dns_other"
        if isinstance(e, ConnectionRefusedError):
            return name, "refused"
        if isinstance(e, TimeoutError) or type(e).__name__.endswith("Timeout"):
            return name, "timeout"
        e = e.__cause__ or e.__context__
    if any(t in str(exc).lower() for t in _NXDOMAIN_TEXTS):
        return name, "dns_nxdomain"
    return name, "other"


def probe_once(client, url: str) -> dict:
    """UNE requête GET, sans suivre les redirections (une redirection est une réponse).
    Rend `{url, status, error, error_kind?}` ; ne lève jamais."""
    try:
        r = client.get(url, follow_redirects=False)
        return {"url": url, "status": r.status_code, "error": None}
    except Exception as exc:  # noqa: BLE001 — toute panne réseau est un relevé
        name, kind = probe_error(exc)
        return {"url": url, "status": None, "error": name, "error_kind": kind}


def is_web_url(url: str | None) -> bool:
    return bool(url) and url.strip().lower().startswith(("http://", "https://"))


def no_response(p: dict) -> bool:
    """Aucune réponse HTTP (délai, DNS — inexistant compris —, connexion refusée…)."""
    return p.get("status") is None


def _answer(p: dict | None) -> dict | None:
    if p is None:
        return None
    return {k: p.get(k) for k in ("status", "error", "error_kind") if p.get(k) is not None}


# ── Le contrôle d'un guide (réseau, en arrière-plan) ────────────────────────

def default_client(timeout_s: float, parallel: int, user_agent: str):
    import httpx  # noqa: PLC0415
    return httpx.Client(timeout=timeout_s, headers={"User-Agent": user_agent},
                        limits=httpx.Limits(max_connections=max(1, parallel),
                                            max_keepalive_connections=max(1, parallel)))


class LinkCheck:
    """Essais des sites d'UN guide. `submit` ne bloque jamais ; `finish` attend, fait les
    seconds essais des morts et rend le verdict de chaque adresse.

    `client` : un client HTTP partageable entre fils (`httpx.Client`), injectable — les
    tests n'utilisent aucun réseau. `clock`/`sleep` injectables."""

    def __init__(self, *, client, parallel: int = 16, retry_gap_s: float = 20.0,
                 max_wait_s: float = 4.0, witness: str | None = None,
                 fail_ratio: float = 0.5, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, owns_client: bool = False):
        self.client = client
        self.parallel = max(1, int(parallel))
        self.retry_gap_s = float(retry_gap_s)
        self.max_wait_s = float(max_wait_s)
        self.witness = (witness or "").strip() or None
        self.fail_ratio = float(fail_ratio)
        self.clock, self.sleep = clock, sleep
        self._owns = owns_client
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(parallel)),
                                        thread_name_prefix="dead-links")
        self._lock = threading.Lock()
        self._first: dict[str, Future] = {}
        self._done_at: dict[str, float] = {}
        self._witness_first: Future | None = None
        self.started_at = clock()
        if self.witness:
            self._witness_first = self._pool.submit(self._probe, self.witness, False)

    def _probe(self, url: str, record: bool = True) -> dict:
        p = probe_once(self.client, url)
        if record:
            with self._lock:
                self._done_at[url] = self.clock()
        return p

    def submit(self, urls: Iterable[str]) -> int:
        """Lance le premier essai des adresses pas encore essayées. Rend le nombre lancé."""
        n = 0
        for u in urls:
            if not is_web_url(u) or u in self._first:
                continue
            self._first[u] = self._pool.submit(self._probe, u)
            n += 1
        return n

    @property
    def submitted(self) -> int:
        return len(self._first)

    def finish(self) -> dict:
        """Attend les premiers essais, fait les seconds essais des MORTS et juge — le tout
        en `max_wait_s` AU PLUS (budget de l'attente ajoutée au guide). Ce qui n'a pas
        répondu dans le budget est CONSERVÉ : premier essai en cours → indéterminé ; second
        essai trop tôt ou en cours → indéterminé ; témoin en cours → réseau douteux.

        Rend `{"probes": {url: {status…, retry?, class, too_soon?, pending?}},
        "network_down": motif|None, "wait_s": temps bloqué ici, "witness": [réponses]}`."""
        t0 = self.clock()
        deadline = t0 + self.max_wait_s

        def left() -> float:
            return max(0.0, deadline - self.clock())

        firsts = dict(self._first)
        if self._witness_first is not None:
            firsts[None] = self._witness_first
        # Les premiers essais encore en cours n'ont droit qu'à la MOITIÉ du budget : un site
        # lent ne doit pas priver les morts de leur second essai.
        wait_futures(list(firsts.values()), timeout=left() / 2)
        probes: dict[str, dict] = {}
        for u, f in firsts.items():
            if u is None:
                continue
            probes[u] = f.result() if f.done() else {"url": u, "status": None,
                                                     "error": "pending",
                                                     "error_kind": "pending",
                                                     "pending": True}
        witness = []
        if self._witness_first is not None:
            witness.append(self._witness_first.result() if self._witness_first.done()
                           else {"status": None, "error": "pending",
                                 "error_kind": "pending"})
        dead = [u for u, p in probes.items()
                if website_class(p["status"], p["error"], p.get("error_kind")) == DEAD]
        retry_now, too_soon = [], []
        if dead:
            now = self.clock()
            need = {u: self.retry_gap_s - (now - self._done_at.get(u, now)) for u in dead}
            # Garder une marge pour l'essai lui-même : on n'attend que si l'écart manquant
            # laisse au moins la moitié du budget restant.
            room = left() / 2
            wait = max(0.0, max((n for n in need.values() if n <= room), default=0.0))
            for u in dead:
                (retry_now if need[u] <= wait else too_soon).append(u)
            if wait > 0 and retry_now:
                self.sleep(wait)
        futs = {u: self._pool.submit(self._probe, u, False) for u in retry_now}
        w2 = (self._pool.submit(self._probe, self.witness, False)
              if self.witness and retry_now else None)
        wait_futures(list(futs.values()) + ([w2] if w2 else []), timeout=left())
        for u, f in futs.items():
            if f.done():
                r = f.result()
                r.pop("url", None)
            else:
                r = {"status": None, "error": "pending", "error_kind": "pending"}
                probes[u]["pending"] = True
            probes[u]["retry"] = r
        if w2 is not None:
            witness.append(w2.result() if w2.done()
                           else {"status": None, "error": "pending", "error_kind": "pending"})
        for u in too_soon:
            probes[u]["too_soon"] = True
        for p in probes.values():
            # Un mort sans second essai à temps n'est PAS mort : conservé (indéterminé).
            p["class"] = UNDETERMINED if p.get("too_soon") else probe_class(p)
        reason = None
        answered = [p for p in probes.values()
                    if not (p.get("pending") and "retry" not in p)]
        n = len(answered)
        silent = sum(1 for p in answered if no_response(p))
        if n and silent > self.fail_ratio * n:
            reason = (f"{silent} site(s) sur {n} sans aucune réponse au premier essai "
                      f"(plus de {self.fail_ratio:.0%}) : le réseau, pas les sites")
        else:
            bad = next((w for w in witness if website_class(
                w["status"], w["error"], w.get("error_kind")) != ALIVE), None)
            if bad is not None:
                reason = (f"site témoin {self.witness} sans réponse valable "
                          f"({bad.get('status') or bad.get('error')}) : le réseau, "
                          "pas les sites")
        wait_s = round(self.clock() - t0, 3)
        return {"probes": probes, "network_down": reason, "wait_s": wait_s,
                "witness": [_answer(w) for w in witness]}

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        if self._owns:
            try:
                self.client.close()
            except Exception:  # noqa: BLE001
                pass


# ── Base : lecture des sites d'un guide, retrait tracé, rétablissement ───────

CANDIDATES_SQL = """
    SELECT id, website, human_fields, status, completion_meta
      FROM pois
     WHERE property_id = %s AND status <> 'rejected'
       AND website IS NOT NULL AND website ~* '^\\s*https?://'
     ORDER BY id
"""


def _rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    rows = cur.fetchall()
    if rows and not isinstance(rows[0], dict):
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in rows]
    return rows


def _restored_url(meta) -> str | None:
    if isinstance(meta, str):
        meta = json.loads(meta)
    return ((meta or {}).get("_dead_link_restored") or {}).get("url")


def split_candidates(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """(à essayer, épargnés saisie humaine, épargnés rétablis à la main). PURE."""
    test, human, restored = [], [], []
    for r in rows:
        if "website" in (r.get("human_fields") or ()):
            human.append(r)
        elif _restored_url(r.get("completion_meta")) == (r.get("website") or "").strip():
            restored.append(r)
        else:
            test.append(r)
    return test, human, restored


def candidates(conn, property_id: str) -> tuple[list[dict], list[dict], list[dict]]:
    return split_candidates(_rows(conn, CANDIDATES_SQL, (str(property_id),)))


def urls_of(rows: list[dict]) -> list[str]:
    return sorted({r["website"].strip() for r in rows if is_web_url(r.get("website"))})


REMOVE_SQL = """
    UPDATE pois
       SET website = NULL,
           completion_meta = COALESCE(completion_meta, '{}'::jsonb)
                             || jsonb_build_object('_dead_link', %s::jsonb)
     WHERE id = %s AND website = %s AND NOT ('website' = ANY (human_fields))
     RETURNING id
"""

REASON = "mort aux deux essais (404/410 ou nom de domaine inexistant)"


def trace(url: str, probe: dict, *, job_id: str | None, when: str) -> dict:
    """Ce que garde `completion_meta._dead_link` : ancienne valeur, motif, date, les deux
    réponses, le job."""
    return {"url": url, "reason": REASON, "removed_at": when,
            "first": _answer(probe), "retry": _answer(probe.get("retry")),
            **({"job_id": str(job_id)} if job_id else {})}


def remove_dead(conn, rows: list[dict], probes: dict[str, dict], *,
                job_id: str | None = None,
                now: Callable[[], _dt.datetime] = lambda: _dt.datetime.now(_dt.timezone.utc)
                ) -> list[dict]:
    """Retire le site des fiches `rows` dont l'adresse est MORTE (deux essais). La garde
    `human_fields` est REDITE dans le SQL (une saisie arrivée entre-temps gagne). Rend
    `[{poi_id, url}]` des retraits faits. N'ouvre ni ne valide de transaction."""
    when = now().isoformat(timespec="seconds")
    out = []
    for r in rows:
        url = (r.get("website") or "").strip()
        p = probes.get(url)
        if not p or p.get("class") != DEAD:
            continue
        got = conn.execute(REMOVE_SQL, (json.dumps(trace(url, p, job_id=job_id, when=when)),
                                        r["id"], r["website"])).fetchone()
        if got:
            out.append({"poi_id": str(r["id"]), "url": url})
    return out


def restore(conn, poi_id: str) -> dict:
    """Rétablit le lien retiré d'une fiche (`completion_meta._dead_link`) : seulement si le
    champ est toujours vide et non saisi par un humain. Marque `_dead_link_restored` (la
    fabrication suivante épargne ce lien) et retire `_dead_link`. Rend `{"outcome":
    restored|nothing|conflict, "url"?, "reason"?}`. N'ouvre ni ne valide de transaction."""
    rows = _rows(conn, "SELECT id, website, human_fields, completion_meta FROM pois "
                       "WHERE id = %s FOR UPDATE", (str(poi_id),))
    if not rows:
        return {"outcome": "nothing", "reason": "fiche introuvable"}
    r = rows[0]
    meta = r["completion_meta"] or {}
    if isinstance(meta, str):
        meta = json.loads(meta)
    dl = meta.get("_dead_link")
    if not dl or not dl.get("url"):
        return {"outcome": "nothing", "reason": "aucun lien retiré sur cette fiche"}
    if "website" in (r.get("human_fields") or ()):
        return {"outcome": "conflict", "reason": "site saisi par un humain depuis",
                "url": dl["url"]}
    if (r.get("website") or "").strip():
        return {"outcome": "conflict", "reason": "un autre site est en place",
                "url": dl["url"]}
    restored = {"url": dl["url"], "removed_at": dl.get("removed_at"),
                "restored_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                    timespec="seconds")}
    conn.execute("UPDATE pois SET website = %s, completion_meta = (completion_meta - "
                 "'_dead_link') || jsonb_build_object('_dead_link_restored', %s::jsonb) "
                 "WHERE id = %s", (dl["url"], json.dumps(restored), str(poi_id)))
    return {"outcome": "restored", "url": dl["url"]}


def unhurried_budget(n_urls: int, *, parallel: int, timeout_s: float,
                     retry_gap_s: float) -> float:
    """Budget de `finish` qui laisse TOUT juger (V2-118b, décompte à blanc lancé sans
    avance) : premiers essais au pire en `F = ⌈(n+1)/parallèle⌉ × délai` (témoin compris),
    écart `G` avant le second essai, seconds essais au pire en `F`. `finish` ne donne aux
    premiers essais que la moitié du budget et n'attend l'écart que s'il tient dans la
    moitié du reste : il faut donc `B ≥ 2F`, `B ≥ F + 2G` et `B ≥ 2F + G` ; une marge d'un
    délai en plus. `finish` n'attend que ce qui manque : un budget large ne rallonge pas
    un décompte où tout répond vite. PURE."""
    t = max(0.0, float(timeout_s))
    f = -(-(max(0, int(n_urls)) + 1) // max(1, int(parallel))) * t
    g = max(0.0, float(retry_gap_s))
    return round(max(2 * f, f + 2 * g, 2 * f + g) + t, 3)


def tally(probes: dict[str, dict]) -> dict:
    """Décompte d'un passage (adresses distinctes). PURE."""
    cls = [p.get("class") for p in probes.values()]
    return {"tested": len(probes), "alive": cls.count(ALIVE),
            "undetermined": cls.count(UNDETERMINED), "dead": cls.count(DEAD),
            "too_soon": sum(1 for p in probes.values() if p.get("too_soon"))}


def describe(p: dict) -> str:
    """« 404 puis 404 », « ConnectError (nom de domaine inexistant) puis … »."""
    def one(x):
        if x.get("error"):
            return x["error"] + (" (nom de domaine inexistant)"
                                 if x.get("error_kind") == "dns_nxdomain" else "")
        return str(x.get("status"))
    r = p.get("retry")
    return one(p) + (f" puis {one(r)}" if r else "")



def from_settings(cfg, *, client=None, clock: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> LinkCheck:
    """Un contrôle réglé par `settings` (`CASAGUIDE_DEAD_LINKS_*`). Sans `client`, un
    client httpx propre au contrôle est créé (et fermé par `close`)."""
    owns = client is None
    if owns:
        client = make_client(cfg.dead_links_timeout_s, cfg.dead_links_parallel,
                             cfg.user_agent)
    return LinkCheck(client=client, parallel=cfg.dead_links_parallel,
                     retry_gap_s=cfg.dead_links_retry_gap_s,
                     max_wait_s=cfg.dead_links_max_wait_s,
                     witness=cfg.dead_links_witness, clock=clock, sleep=sleep,
                     owns_client=owns)


# Fabrique du client (remplaçable en test : aucun réseau).
make_client = default_client

MAX_LISTED = 50     # retraits détaillés au journal de l'étape (le total est toujours dit)


def step_report(res: dict, removed: list[dict], *, fiches_tested: int, spared_human: int,
                spared_restored: int, duration_s: float) -> dict:
    """Journal de l'étape `dead_links`. PURE."""
    t = tally(res["probes"])
    by_url = res["probes"]
    return {"ok": True, "tested": t["tested"], "fiches_tested": fiches_tested,
            "alive": t["alive"], "undetermined": t["undetermined"],
            "dead": t["dead"], "dead_removed": len(removed),
            "second_try_too_soon": t["too_soon"],
            "spared_human": spared_human, "spared_restored": spared_restored,
            "network_down": res["network_down"],
            "removed": [{**r, "answers": describe(by_url[r["url"]])}
                        for r in removed[:MAX_LISTED]],
            "wait_s": res["wait_s"], "duration_s": round(duration_s, 2)}
