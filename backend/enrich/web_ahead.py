"""Collectes web ANTICIPÉES (V2-100) : lancer l'appel tôt, le consommer à sa place.

POURQUOI. Mesure de production du 3/12 (guide 9088c77b, Torre de la Horadada, secteur
neuf) : 464 s, dont 383 s (83 %) pour dix collectes web lancées l'une après l'autre. Leurs
appels ne dépendent que du libellé du lieu, du pays, de la date, de la langue (et de la
cible des adresses réputées, fixée par la densité) : tout est connu dès la phase
`sector`, avant la boucle de moisson.

RÈGLE.
  1. LANCER TÔT. Le fil principal prend, pour chaque collecte, la décision de mémoire
     qu'elle prend aujourd'hui (mêmes conditions d'entrée) ; pour chaque collecte qui DOIT
     appeler, l'appel `fetch_*` part ici (`launch`), au plus `web_parallel` à la fois,
     du plus long au plus court (`settings.web_ahead_order`).
  2. CONSOMMER EN PLACE. L'étape reste où elle est, garde sa propre décision de mémoire
     et, là où elle appelait `fetch_*`, appelle `take` : le résultat anticipé (attendu
     s'il n'est pas fini) si l'appel a été lancé AVEC LES MÊMES ARGUMENTS, sinon l'appel
     part comme avant, dans le fil principal. Une exception de l'appel anticipé est
     relevée À CET ENDROIT, dans le `try` de l'étape (même traitement, mêmes essais payés).
  3. LES FILS NE FONT QUE L'APPEL : aucune connexion, aucune écriture, ni `mem`, ni
     `summary`, ni `steptime`, ni cache partagé. Tout le reste (fusion, `mem.put`,
     `api_costs`, `job_step`, géocodage, matérialisation) reste dans le fil principal.
  4. UN APPEL PAYÉ N'EST JAMAIS PERDU DE VUE. `drain` attend les appels lancés et non
     consommés (job arrêté, décision devenue « mémoire » entre-temps) et les rend à
     l'appelant, qui enregistre leur coût sous leur opération (`steps.web_ahead.
     unconsumed`). Un appel encore EN FILE (pas parti, donc pas payé) est annulé.

PLAFOND 1. Aucun fil, aucun appel anticipé : `launch` ne fait rien et `take` appelle
dans le fil principal — strictement le chemin d'avant V2-100.

FILET « TROP DE REQUÊTES » (V2-101). Un appel anticipé qui échoue sur 429/529 après ses
propres essais (`parallel.with_rate_limit_retry`) est REFAIT UNE FOIS dans `take`, dans le
fil principal, donc seul — comme avant V2-100. Son résultat, ou son erreur, suit le chemin
normal de l'étape. L'essai refusé n'est pas facturé ; s'il porte des essais payés
(`attempts`), ils sont rendus par `redone` et comptés une fois, au solde. Toute autre
erreur garde son traitement d'avant (relevée dans l'étape, sans second appel).
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from . import parallel
from .settings import settings

log = logging.getLogger("casaguide.web_ahead")

_now = time.monotonic          # injectable par les tests


def cap() -> int:
    """Plafond des appels de collecte simultanés (`CASAGUIDE_WEB_PARALLEL`, ≥ 1)."""
    return max(1, int(settings.web_parallel))


def _rank(name: str) -> int:
    order = tuple(settings.web_ahead_order)
    return order.index(name) if name in order else len(order)


@dataclass
class _Call:
    """Ce que rend un fil : la valeur OU l'exception, et la durée de l'appel."""
    value: Any = None
    error: BaseException | None = None
    call_s: float = 0.0
    done_at: float | None = None       # V2-102a2 : instant (horloge `_now`) du rendu


def _run(fn: Callable[[], Any]) -> _Call:
    """Exécuté DANS le fil : l'appel seul, chronométré. Ne touche à rien d'autre."""
    t0 = _now()
    try:
        value = fn()
        t1 = _now()
        return _Call(value=value, call_s=t1 - t0, done_at=t1)
    except BaseException as exc:  # noqa: BLE001 — relevée à la consommation
        t1 = _now()
        return _Call(error=exc, call_s=t1 - t0, done_at=t1)


@dataclass
class _Ahead:
    name: str
    key: Any
    future: Future
    consumed: bool = False


@dataclass
class Unconsumed:
    """Appel anticipé jamais consommé : son résultat (valeur ou erreur), ou `cancelled`
    s'il n'était pas encore parti (rien de payé)."""
    name: str
    value: Any = None
    error: BaseException | None = None
    cancelled: bool = False
    call_s: float = 0.0


@dataclass
class Redone:
    """Collecte refaite sur place après un 429/529 de son appel anticipé (V2-101) :
    `attempts` = essais PAYÉS que portait l'erreur de l'appel refusé (souvent aucun)."""
    name: str
    status: int | None
    attempts: list[dict] = field(default_factory=list)
    ok: bool = False


@dataclass
class WebAhead:
    limit: int = field(default_factory=cap)
    launched: list[str] = field(default_factory=list)
    waited_s: float = 0.0
    call_s: dict[str, float] = field(default_factory=dict)
    redone: list[Redone] = field(default_factory=list)
    reordered: dict | None = None          # V2-101 : journal du réordre de la moisson
    _tasks: dict[str, _Ahead] = field(default_factory=dict)
    _pool: ThreadPoolExecutor | None = None

    @property
    def enabled(self) -> bool:
        return self.limit > 1

    def launch(self, jobs: list[tuple[str, Any, Callable[[], Any]]],
               first: tuple[str, ...] = ()) -> list[str]:
        """Met en file `jobs` = [(collecte, clé d'arguments, appel)], du plus long au plus
        court. Plafond 1 : ne fait rien (aucun fil). Rend les collectes lancées.
        V2-102a3 : `first` = collectes soumises en tête (dans cet ordre) ; les autres
        gardent l'ordre de `_rank`. `first` vide : ordre d'avant, à l'identique."""
        if not self.enabled or not jobs:
            return []
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=self.limit,
                                            thread_name_prefix="casaguide-web")

        def key(job) -> tuple[int, int]:
            name = job[0]
            if name in first:
                return (0, first.index(name))
            return (1, _rank(name))
        out = []
        for name, key_, fn in sorted(jobs, key=key):
            if name in self._tasks:
                continue                       # une collecte = un appel anticipé
            self._tasks[name] = _Ahead(name, key_, self._pool.submit(_run, fn))
            self.launched.append(name)
            out.append(name)
        return out

    def pending(self, name: str) -> bool:
        """Vrai si l'appel anticipé de `name` a été lancé et n'est pas encore consommé."""
        t = self._tasks.get(name)
        return t is not None and not t.consumed

    def finished(self, name: str) -> bool:
        """V2-102a : vrai si l'appel anticipé de `name` a été lancé et a déjà rendu
        (résultat ou erreur), consommé ou non."""
        t = self._tasks.get(name)
        return t is not None and t.future is not None and t.future.done()

    def done_at(self, name: str) -> float | None:
        """V2-102a2 (mesure) : instant (horloge monotone `_now`) où l'appel anticipé de
        `name` a rendu ; None s'il n'a pas été lancé, tourne encore ou a été annulé."""
        t = self._tasks.get(name)
        if t is None or t.future is None or not t.future.done() or t.future.cancelled():
            return None
        res = t.future.result()
        return res.done_at if isinstance(res, _Call) else None

    def take(self, name: str, key: Any, fn: Callable[[], Any]) -> Any:
        """Résultat de la collecte `name` : l'appel anticipé s'il a été lancé avec la
        MÊME clé d'arguments (attendu s'il tourne encore ; son exception relevée ici),
        sinon `fn()` dans le fil appelant, comme avant V2-100. `call_s` noté.
        V2-101 : un appel anticipé refusé pour 429/529 est refait ICI, une fois."""
        t = self._tasks.get(name)
        if t is not None and not t.consumed and t.key == key:
            t0 = _now()
            res: _Call = t.future.result()
            self.waited_s += _now() - t0
            t.consumed = True
            self.call_s[name] = self.call_s.get(name, 0.0) + res.call_s
            if res.error is not None:
                if isinstance(res.error, Exception) and parallel.is_rate_limited(res.error):
                    return self._redo(name, res.error, fn)
                raise res.error
            return res.value
        if t is not None and not t.consumed:
            log.warning("Collecte %s : arguments changés depuis le lancement — appel "
                        "refait sur place, l'appel anticipé reste à solder", name)
        t0 = _now()
        try:
            return fn()
        finally:
            self.call_s[name] = self.call_s.get(name, 0.0) + (_now() - t0)

    def _redo(self, name: str, error: Exception, fn: Callable[[], Any]) -> Any:
        """Filet V2-101 : l'appel anticipé a épuisé ses essais sur 429/529 → refait sur
        place, dans le fil principal (seul, comme avant V2-100), une fois."""
        r = Redone(name, parallel._status(error),
                   list(getattr(error, "attempts", None) or []))
        self.redone.append(r)
        log.warning("Collecte %s : appel anticipé refusé (%s trop de requêtes) — refait "
                    "sur place, seul", name, r.status)
        t0 = _now()
        try:
            value = fn()
        finally:
            self.call_s[name] = self.call_s.get(name, 0.0) + (_now() - t0)
        r.ok = True
        return value

    def drain(self) -> list[Unconsumed]:
        """Solde : annule ce qui n'est pas parti, ATTEND ce qui tourne ou a fini sans être
        consommé, et le rend (l'appelant enregistre le coût). Ferme le pool."""
        out: list[Unconsumed] = []
        for t in self._tasks.values():
            if t.consumed:
                continue
            t.consumed = True
            if t.future.cancel():
                out.append(Unconsumed(t.name, cancelled=True))
                continue
            res: _Call = t.future.result()
            out.append(Unconsumed(t.name, value=res.value, error=res.error,
                                  call_s=res.call_s))
        self.close()
        return out

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None

    def report(self, unconsumed: list[dict] | None = None,
               redone: list[dict] | None = None) -> dict:
        out = {"parallel": self.limit, "launched": list(self.launched),
               "waited_s": round(self.waited_s, 2), "unconsumed": list(unconsumed or []),
               "redone": list(redone if redone is not None
                              else ({"step": r.name, "status": r.status, "ok": r.ok}
                                    for r in self.redone))}
        if self.reordered is not None:
            out["reordered"] = self.reordered
        return out


def take(ahead: WebAhead | None, name: str, key: Any, fn: Callable[[], Any]) -> Any:
    """`ahead.take`, ou l'appel direct hors exécution (`ahead` absent : tests, scripts)."""
    if ahead is None:
        return fn()
    return ahead.take(name, key, fn)
