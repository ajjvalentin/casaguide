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
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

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


def _run(fn: Callable[[], Any]) -> _Call:
    """Exécuté DANS le fil : l'appel seul, chronométré. Ne touche à rien d'autre."""
    t0 = _now()
    try:
        return _Call(value=fn(), call_s=_now() - t0)
    except BaseException as exc:  # noqa: BLE001 — relevée à la consommation
        return _Call(error=exc, call_s=_now() - t0)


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
class WebAhead:
    limit: int = field(default_factory=cap)
    launched: list[str] = field(default_factory=list)
    waited_s: float = 0.0
    call_s: dict[str, float] = field(default_factory=dict)
    _tasks: dict[str, _Ahead] = field(default_factory=dict)
    _pool: ThreadPoolExecutor | None = None

    @property
    def enabled(self) -> bool:
        return self.limit > 1

    def launch(self, jobs: list[tuple[str, Any, Callable[[], Any]]]) -> list[str]:
        """Met en file `jobs` = [(collecte, clé d'arguments, appel)], du plus long au plus
        court. Plafond 1 : ne fait rien (aucun fil). Rend les collectes lancées."""
        if not self.enabled or not jobs:
            return []
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=self.limit,
                                            thread_name_prefix="casaguide-web")
        out = []
        for name, key, fn in sorted(jobs, key=lambda j: _rank(j[0])):
            if name in self._tasks:
                continue                       # une collecte = un appel anticipé
            self._tasks[name] = _Ahead(name, key, self._pool.submit(_run, fn))
            self.launched.append(name)
            out.append(name)
        return out

    def take(self, name: str, key: Any, fn: Callable[[], Any]) -> Any:
        """Résultat de la collecte `name` : l'appel anticipé s'il a été lancé avec la
        MÊME clé d'arguments (attendu s'il tourne encore ; son exception relevée ici),
        sinon `fn()` dans le fil appelant, comme avant V2-100. `call_s` noté."""
        t = self._tasks.get(name)
        if t is not None and not t.consumed and t.key == key:
            t0 = _now()
            res: _Call = t.future.result()
            self.waited_s += _now() - t0
            t.consumed = True
            self.call_s[name] = self.call_s.get(name, 0.0) + res.call_s
            if res.error is not None:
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

    def report(self, unconsumed: list[dict] | None = None) -> dict:
        return {"parallel": self.limit, "launched": list(self.launched),
                "waited_s": round(self.waited_s, 2), "unconsumed": list(unconsumed or [])}


def take(ahead: WebAhead | None, name: str, key: Any, fn: Callable[[], Any]) -> Any:
    """`ahead.take`, ou l'appel direct hors exécution (`ahead` absent : tests, scripts)."""
    if ahead is None:
        return fn()
    return ahead.take(name, key, fn)
