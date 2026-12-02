"""Appels IA INDÉPENDANTS en parallèle, à plafond réglable (V2-97b).

POURQUOI. Mesure de production du 2/12 (La Zenia, premier guide avec la mémoire de
secteur) : juge (142 s) et traduction (192 s) font 75 % des 447 s — deux suites d'appels
INDÉPENDANTS lancés l'un après l'autre.

RÈGLE (invariant d'écriture). Les fils ne font QUE l'appel IA (réseau + calcul pur). Toute
écriture en base (verdicts, traductions, `api_costs`, journal `content_changes`) reste dans
le fil APPELANT, sur SA connexion, une fois les résultats rassemblés. Aucune connexion psycopg
n'est jamais partagée entre fils.

DÉTERMINISME. `run_all` rend les résultats dans l'ORDRE DES TÂCHES, quel que soit l'ordre
d'arrivée des réponses : l'appelant les consomme comme en séquentiel.

PLAFOND 1. Exécution séquentielle dans le fil appelant, sans pool : strictement le chemin
d'avant V2-97b (même ordre d'appels, mêmes exceptions capturées).
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

from .settings import settings

log = logging.getLogger("casaguide.parallel")

_sleep = time.sleep            # injectable par les tests


@dataclass(frozen=True)
class Outcome:
    """Résultat d'une tâche : sa valeur, ou l'exception qu'elle a levée."""
    value: Any = None
    error: Exception | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def cap() -> int:
    """Plafond de parallélisme des appels IA (`CASAGUIDE_AI_PARALLEL`, ≥ 1)."""
    return max(1, int(settings.ai_parallel))


def _capture(task: Callable[[], Any]) -> Outcome:
    try:
        return Outcome(value=task())
    except Exception as exc:  # noqa: BLE001 — l'échec d'une tâche n'emporte pas les autres
        return Outcome(error=exc)


def run_all(tasks: list[Callable[[], Any]], limit: int | None = None) -> list[Outcome]:
    """Exécute `tasks` (au plus `limit` à la fois, défaut `cap()`) et rend un `Outcome`
    par tâche, DANS L'ORDRE DES TÂCHES. Une tâche qui lève n'interrompt ni n'annule les
    autres. Plafond 1 (ou une seule tâche) : boucle séquentielle dans le fil appelant."""
    n = max(1, int(limit if limit is not None else cap()))
    if n == 1 or len(tasks) <= 1:
        return [_capture(t) for t in tasks]
    with ThreadPoolExecutor(max_workers=min(n, len(tasks)),
                            thread_name_prefix="casaguide-ai") as ex:
        futures = [ex.submit(_capture, t) for t in tasks]
        return [f.result() for f in futures]


# ── « Trop de requêtes » : attente puis nouvel essai BORNÉ ────────────────────
#
# Le SDK Anthropic réessaie déjà, de lui-même, DEUX fois les 408/409/429/5xx (backoff
# exponentiel ~0,5 → 8 s, en-tête `retry-after` respecté). Avec plusieurs appels simultanés,
# une rafale de 429 peut épuiser ces deux essais : cette couche ajoute une attente plus
# longue (Retry-After, sinon backoff exponentiel plafonné) et `ai_rate_limit_retries`
# nouveaux essais. Seuls 429 (trop de requêtes) et 529 (surcharge) sont concernés — toute
# autre erreur remonte telle quelle. Un 429 n'est pas facturé : aucune ligne `api_costs`.

_RATE_LIMIT_STATUS = frozenset({429, 529})


def _status(exc: Exception) -> int | None:
    code = getattr(exc, "status_code", None)
    if code is None:
        code = getattr(getattr(exc, "response", None), "status_code", None)
    return code if isinstance(code, int) else None


def _retry_after_s(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        return max(0.0, float(headers.get("retry-after")))
    except (TypeError, ValueError):
        return None


def is_rate_limited(exc: Exception) -> bool:
    return _status(exc) in _RATE_LIMIT_STATUS


def with_rate_limit_retry(fn: Callable[[], Any], *, label: str = "Claude") -> Any:
    """`fn()` ; sur 429/529, attend puis réessaie, au plus `ai_rate_limit_retries` fois.
    Au-delà, l'exception remonte (l'appelant applique son comportement d'échec)."""
    retries = max(0, int(settings.ai_rate_limit_retries))
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as exc:
            if not is_rate_limited(exc) or attempt >= retries:
                raise
            delay = _retry_after_s(exc)
            if delay is None:
                delay = settings.ai_rate_limit_backoff_s * 2 ** attempt
            delay = min(delay, settings.ai_rate_limit_max_wait_s)
            log.warning("%s : %s trop de requêtes — attente %.1f s puis essai %d/%d",
                        label, _status(exc), delay, attempt + 2, retries + 1)
            _sleep(delay)
    raise AssertionError("inatteignable")
