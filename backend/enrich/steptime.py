"""Durée réelle de chaque étape d'un job (V2-97, section 9).

POURQUOI. `api_costs.created_at` porte l'heure de DÉBUT de transaction : les durées par
étape n'étaient pas mesurables. Deux guides de La Zenia ont pris 12 et 13 minutes sans
qu'on puisse dire où. V2-97b (mise en parallèle des recherches) se dimensionnera sur ces
mesures — on MESURE seulement, aucune optimisation ici.

COMMENT. Une horloge MONOTONE par exécution (`JobClock`, portée par un ContextVar : aucune
signature à changer). `phase(nom)` est un bloc imbriquable ; le temps est EXCLUSIF — une
phase imbriquée (les trajets OSRM dans une passe web, une passe web dans la boucle de
moisson) est retirée de sa parente, si bien que la somme des étapes ne compte jamais deux
fois la même seconde. À la fin, `JobClock.report()` donne `{étape: secondes}` + le total
et la part NON ATTRIBUÉE (chargement, commits, ce qui tourne hors de toute phase).

Hors exécution (aucune horloge posée), `phase` ne fait rien : les fonctions restent
appelables seules (tests, scripts ops).
"""
from __future__ import annotations

import contextlib
import contextvars
import time

_now = time.monotonic          # injectable par les tests


class JobClock:
    def __init__(self) -> None:
        self.t0 = _now()
        self.totals: dict[str, float] = {}
        self._stack: list[list] = []    # [nom, début, temps des enfants]

    @contextlib.contextmanager
    def phase(self, name: str):
        self.begin(name)
        try:
            yield
        finally:
            self.end(name)

    def begin(self, name: str) -> None:
        self._stack.append([name, _now(), 0.0])

    def end(self, name: str) -> None:
        """Clôt la phase `name` (et toute phase restée ouverte en dessous d'elle — un
        bloc interrompu par une exception ne fausse jamais la pile). Sans effet si
        `name` n'est pas ouverte."""
        if not any(f[0] == name for f in self._stack):
            return
        while self._stack:
            frame = self._stack.pop()
            elapsed = _now() - frame[1]
            self.totals[frame[0]] = (self.totals.get(frame[0], 0.0)
                                     + max(0.0, elapsed - frame[2]))
            if self._stack:
                self._stack[-1][2] += elapsed
            if frame[0] == name:
                break

    def add(self, name: str, seconds: float) -> None:
        """Durée mesurée ailleurs (traduction, hors du `run`)."""
        self.totals[name] = self.totals.get(name, 0.0) + max(0.0, seconds)

    def report(self) -> dict:
        total = _now() - self.t0
        attributed = sum(self.totals.values())
        return {"steps": {k: round(v, 2) for k, v in self.totals.items()},
                "total_s": round(total, 2), "attributed_s": round(attributed, 2),
                "unattributed_s": round(max(0.0, total - attributed), 2)}


_CLOCK: contextvars.ContextVar[JobClock | None] = contextvars.ContextVar(
    "casaguide_job_clock", default=None)


def begin(name: str) -> None:
    """Ouvre une phase sans bloc `with` (longs blocs du pipeline) ; à fermer par `end`."""
    c = _CLOCK.get()
    if c is not None:
        c.begin(name)


def end(name: str) -> None:
    c = _CLOCK.get()
    if c is not None:
        c.end(name)


def current() -> JobClock | None:
    return _CLOCK.get()


@contextlib.contextmanager
def clock():
    """Pose une horloge pour la durée d'une exécution ; la renvoie."""
    c = JobClock()
    token = _CLOCK.set(c)
    try:
        yield c
    finally:
        _CLOCK.reset(token)


@contextlib.contextmanager
def phase(name: str):
    """Mesure une étape dans l'horloge courante ; sans horloge, ne fait rien."""
    c = _CLOCK.get()
    if c is None:
        yield
        return
    with c.phase(name):
        yield
