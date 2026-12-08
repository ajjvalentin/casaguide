"""Pays refusé par la recherche web : relancer sans lui, s'en souvenir, le dire (V2-104).

CONSTAT (production, 6/12, guide 7fc8b72b, Grangegorman, Dublin). Premier guide voyageur
en Irlande : les NEUF appels avec recherche web refusés en 0,2 s par le fournisseur —
`400 invalid_request_error — tools.0.web_search_20250305: Country code IE is not
supported.` Neuf collectes perdues, et le guide livré comme un guide normal.

RÈGLE.
  1. RELANCER. Un appel refusé pour ce motif (et lui seul : `refused_country`) est refait
     UNE fois, à l'identique, sans `user_location.country` (`without_country`). Le prompt
     nomme déjà le lieu et le pays : il ne change pas.
  2. SE SOUVENIR. Le refus est écrit dans `settings.web_search_countries_file` (un JSON
     partagé par tous les processus du serveur) pour `web_search_country_refusal_days`
     jours. Les appels suivants — du même guide comme des guides suivants — partent
     directement sans le champ ; à l'échéance, un appel retente avec (un refus ne coûte
     rien, il est relancé et re-mémorisé). Le sondage `ops/probe_web_search_countries.py`
     écrit dans le même fichier. Aucune liste de pays en dur : le fournisseur n'en publie
     pas, et la sienne peut changer.
  3. LE DIRE. Chaque collecte partie sans pays le note (`location_dropped`, via le
     collecteur du job `JobLog`) ; `web_failures(steps)` liste les collectes web en échec
     d'un job (pur : lu par le pipeline, la recette et l'outil de rattrapage).

Pays accepté : la requête est celle d'avant V2-104, à l'octet près (aucune clé ajoutée).

V2-104b (6/12, sondage complet : 36 pays acceptés sur 249).
  4. NOMMER. Les prompts des collectes situent le lieu par « {city} ({code}) ». Quand un
     appel part sans `user_location.country` — ou avec le pays de rattachement —, le
     prompt dit « {city} ({nom du pays}, {code}) » (`place_text`, noms CLDR en français
     par Babel, la source de `api.guide_page._country_name`). Seul le TEXTE change :
     les fonctions `fetch_*` reçoivent toujours le code d'origine (clés de mémoire,
     règles par pays inchangées).
  5. RATTACHER. Un territoire refusé (RE, PR, GG…) dont le pays de rattachement
     (`PARENT_COUNTRY`, géographie en dur) est connu comme ACCEPTÉ part avec ce pays
     dans `user_location.country` au lieu de rien (`parent_for`).
     `CASAGUIDE_WEB_SEARCH_PARENT_COUNTRY=0` : comportement de V2-104.

Les fils de collecte anticipée (V2-100) n'écrivent rien en base ; ils peuvent écrire ICI
(fichier + mémoire du processus, sous verrou) : un refus doit profiter aux appels
suivants sans attendre la fin du job.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import datetime as _dt
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

from .settings import settings

log = logging.getLogger("casaguide.web_location")

# ── 1. Détection du refus ────────────────────────────────────────────────────

_REFUSAL_RE = re.compile(r"Country code\s+([A-Za-z]{2})\s+is not supported", re.I)


def _status(exc: BaseException) -> int | None:
    code = getattr(exc, "status_code", None)
    if code is None:
        code = getattr(getattr(exc, "response", None), "status_code", None)
    return code if isinstance(code, int) else None


def _error_body(exc: BaseException) -> dict:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error")
        return inner if isinstance(inner, dict) else body
    return {}


def refused_country(exc: BaseException) -> str | None:
    """Code pays (majuscules) si `exc` est le refus « Country code XX is not supported »
    du fournisseur — erreur 400 de type `invalid_request_error` —, None sinon. Toute autre
    erreur (autre 400, 429, 5xx, réseau, JSON) rend None : elle garde son traitement."""
    if _status(exc) != 400:
        return None
    body = _error_body(exc)
    etype = body.get("type")
    message = body.get("message") if isinstance(body.get("message"), str) else ""
    text = f"{message}\n{exc}"
    if etype is not None and etype != "invalid_request_error":
        return None
    if etype is None and "invalid_request_error" not in text:
        return None
    m = _REFUSAL_RE.search(text)
    return m.group(1).upper() if m else None


# ── 2. L'outil sans le pays ─────────────────────────────────────────────────

def has_country(tool: dict) -> bool:
    return bool((tool.get("user_location") or {}).get("country"))


def without_country(tool: dict) -> dict:
    """Copie de l'outil sans `user_location.country`. Les autres champs restent s'ils
    sont acceptés seuls (`web_search_keep_city_without_country`) ; sinon, ou s'il ne reste
    que `type`, `user_location` disparaît."""
    out = copy.deepcopy(tool)
    loc = dict(out.get("user_location") or {})
    loc.pop("country", None)
    if not settings.web_search_keep_city_without_country:
        loc = {}
    if set(loc) - {"type"}:
        out["user_location"] = loc
    else:
        out.pop("user_location", None)
    return out


# ── 3. Mémoire des refus (fichier partagé + mémoire du processus) ───────────

_lock = threading.RLock()
_cache: dict[str, Any] = {"path": None, "mtime": None, "data": None}
_process: dict[str, dict] = {}        # repli si le fichier est illisible/inécrivable


def _path() -> Path:
    return Path(settings.web_search_countries_file)


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(d: _dt.datetime) -> str:
    return d.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None) -> _dt.datetime | None:
    try:
        return _dt.datetime.strptime(s or "", "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=_dt.timezone.utc)
    except ValueError:
        return None


def load() -> dict:
    """Contenu du fichier `{"v": 1, "countries": {CC: {status, at, source}}}` (relu si
    modifié par un autre processus). Fichier absent ou illisible : vide."""
    p = _path()
    with _lock:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return {"v": 1, "countries": {}}
        if _cache["path"] == str(p) and _cache["mtime"] == mtime and _cache["data"]:
            return _cache["data"]
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data.get("countries"), dict):
                raise ValueError("countries absent")
        except (OSError, ValueError) as exc:
            log.warning("Mémoire des pays de la recherche web illisible (%s) : %s", p, exc)
            return {"v": 1, "countries": {}}
        _cache.update(path=str(p), mtime=mtime, data=data)
        return data


def _write(update: dict[str, dict]) -> None:
    """Fusionne `update` dans le fichier (lecture-écriture sous verrou de processus et,
    si possible, verrou de fichier ; écriture atomique). Échec : mémoire du processus
    seule, avec un avertissement — jamais une exception."""
    p = _path()
    with _lock:
        _process.update(update)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(str(p) + ".lock", "a+") as lk:
                with contextlib.suppress(Exception):
                    import fcntl  # noqa: PLC0415 — POSIX seulement
                    fcntl.flock(lk, fcntl.LOCK_EX)
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if not isinstance(data.get("countries"), dict):
                        raise ValueError
                except (OSError, ValueError):
                    data = {"v": 1, "countries": {}}
                data["countries"].update(update)
                tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
                os.replace(tmp, p)
            _cache.update(path=None, mtime=None, data=None)
        except OSError as exc:
            log.warning("Mémoire des pays de la recherche web non écrite (%s) : %s — "
                        "gardée pour ce processus seulement", p, exc)


def _entry(cc: str) -> dict | None:
    cc = (cc or "").upper()
    with _lock:
        file_e = load()["countries"].get(cc)
        proc_e = _process.get(cc)
    cands = [e for e in (file_e, proc_e) if isinstance(e, dict) and _parse(e.get("at"))]
    return max(cands, key=lambda e: _parse(e["at"])) if cands else None


def is_refused(country_code: str | None, now: _dt.datetime | None = None) -> bool:
    """Vrai si un refus de ce pays a été constaté il y a moins de
    `web_search_country_refusal_days` jours (et pas d'acceptation plus récente)."""
    if not country_code:
        return False
    e = _entry(country_code)
    if not e or e.get("status") != "refused":
        return False
    age = (now or _now()) - _parse(e["at"])
    return age < _dt.timedelta(days=max(0, settings.web_search_country_refusal_days))


def remember(country_code: str, status: str, *, source: str,
             now: _dt.datetime | None = None) -> None:
    """Écrit `status` ('refused' | 'accepted') pour ce pays, daté. Une acceptation plus
    récente efface l'effet d'un refus."""
    cc = (country_code or "").upper()
    if not cc:
        return
    _write({cc: {"status": status, "at": _iso(now or _now()), "source": source}})


def remember_refusal(country_code: str, *, source: str = "live") -> None:
    remember(country_code, "refused", source=source)
    log.warning("Recherche web : pays %s refusé par le fournisseur — mémorisé %d j, "
                "les appels suivants partent sans le pays", country_code.upper(),
                settings.web_search_country_refusal_days)


def reset_process_memory() -> None:
    """Tests : oublie la mémoire du processus et le cache de lecture."""
    with _lock:
        _process.clear()
        _cache.update(path=None, mtime=None, data=None)
        _unnamed_logged.clear()


def is_accepted(country_code: str | None) -> bool:
    """Vrai si la mémoire connaît ce pays comme ACCEPTÉ (sondage ou `remember`) et
    qu'aucun refus plus récent ne l'a remplacé. Pas d'échéance : un refus constaté plus
    tard écrit une entrée plus récente, qui gagne."""
    if not country_code:
        return False
    e = _entry(country_code)
    return bool(e) and e.get("status") == "accepted"


def memory_stats(data: dict | None = None) -> dict:
    """Pour la recette : `{accepted, refused, last_probe}` — nombre de pays connus
    acceptés / refusés dans la mémoire (toutes sources) et date (datetime UTC) de la
    dernière entrée écrite par le sondage (`source == "probe"`), None si jamais sondé.
    `data` : contenu du fichier déjà lu (sinon `load()`). Pur hors `load()`."""
    countries = (data if data is not None else load()).get("countries") or {}
    acc = sum(1 for e in countries.values()
              if isinstance(e, dict) and e.get("status") == "accepted")
    ref = sum(1 for e in countries.values()
              if isinstance(e, dict) and e.get("status") == "refused")
    probes = [_parse(e.get("at")) for e in countries.values()
              if isinstance(e, dict) and e.get("source") == "probe"]
    probes = [d for d in probes if d]
    return {"accepted": acc, "refused": ref, "last_probe": max(probes) if probes else None}


# ── 3 bis. Le pays nommé et le pays de rattachement (V2-104b) ───────────────

# Territoire → pays de rattachement. GÉOGRAPHIE, pas la liste du fournisseur : elle ne
# sert que si le pays de rattachement est connu ACCEPTÉ par la mémoire (`parent_for`).
# Écarté (souveraineté incertaine) : IO (Territoire britannique de l'océan Indien —
# accord de rétrocession des Chagos à Maurice signé en mai 2025, ratification non
# vérifiée). Nuances gardées : CK, NU (États associés, Royaume de Nouvelle-Zélande),
# MO (R.A.S. de Chine), GG, JE, IM (dépendances de la Couronne, hors Royaume-Uni).
PARENT_COUNTRY: dict[str, str] = {
    **dict.fromkeys(("GP", "MQ", "GF", "RE", "YT", "PM", "BL", "MF", "WF", "PF", "NC",
                     "TF"), "FR"),
    **dict.fromkeys(("PR", "GU", "VI", "AS", "MP", "UM"), "US"),
    **dict.fromkeys(("GG", "JE", "IM", "GI", "BM", "KY", "VG", "TC", "AI", "MS", "FK",
                     "SH", "PN", "GS"), "GB"),
    **dict.fromkeys(("AW", "CW", "SX", "BQ"), "NL"),
    **dict.fromkeys(("FO", "GL"), "DK"),
    "AX": "FI",
    **dict.fromkeys(("SJ", "BV"), "NO"),
    **dict.fromkeys(("CX", "CC", "NF", "HM"), "AU"),
    **dict.fromkeys(("CK", "NU", "TK"), "NZ"),
    "MO": "CN",
}


def parent_for(country_code: str | None) -> str | None:
    """Pays à mettre dans `user_location.country` à la place d'un territoire refusé :
    son pays de rattachement s'il est connu ACCEPTÉ (et pas refusé depuis), réglage
    `web_search_parent_country` allumé. None sinon (→ sans pays, comme V2-104)."""
    if not settings.web_search_parent_country:
        return None
    parent = PARENT_COUNTRY.get((country_code or "").upper())
    if parent and is_accepted(parent) and not is_refused(parent):
        return parent
    return None


def with_country(tool: dict, country: str) -> dict:
    """Copie de l'outil avec `user_location.country = country` (le reste intact)."""
    out = copy.deepcopy(tool)
    loc = dict(out.get("user_location") or {"type": "approximate"})
    loc["country"] = country
    out["user_location"] = loc
    return out


try:  # Babel/CLDR : la source de `api.guide_page._country_name` (« Irlande » du guide)
    from babel import Locale as _BabelLocale
    _FR_TERRITORIES = _BabelLocale.parse("fr").territories
except Exception:  # noqa: BLE001 — Babel est une dépendance déclarée (requirements.txt)
    _FR_TERRITORIES = {}

_unnamed_logged: set[str] = set()


def _private_use(cc: str) -> bool:
    """Codes à usage privé d'ISO 3166-1 (AA, QM-QZ, XA-XZ, ZZ — CLDR nomme ZZ « région
    indéterminée ») : jamais un pays. XK (Kosovo, code d'usage) reste nommé."""
    return (cc in ("AA", "ZZ") or (cc[0] == "Q" and cc[1] >= "M")
            or (cc[0] == "X" and cc != "XK"))


def country_name_fr(country_code: str | None) -> str | None:
    """Nom français du pays (CLDR via Babel : « Irlande », « La Réunion »), None si
    inconnu."""
    cc = (country_code or "").upper()
    if len(cc) != 2 or not cc.isalpha() or _private_use(cc):
        return None
    name = _FR_TERRITORIES.get(cc)
    return name if isinstance(name, str) and name else None


def place_text(country_code: str) -> str:
    """Ce qui remplace `{country_code}` dans le prompt d'une collecte partie sans le
    pays (ou avec le pays de rattachement) : « Irlande, IE ». Code sans nom connu : le
    code tel quel (prompt d'avant), journalisé une fois par code."""
    name = country_name_fr(country_code)
    if name:
        return f"{name}, {(country_code or '').upper()}"
    cc = (country_code or "").upper()
    if cc not in _unnamed_logged:
        _unnamed_logged.add(cc)
        log.warning("Recherche web : aucun nom français connu pour le pays %r — le "
                    "prompt garde le code seul", country_code)
    return country_code


# ── 4. Journal : quelle collecte est partie sans pays ───────────────────────

class JobLog:
    """Collecteur d'un job (sûr entre fils) : pour chaque collecte, le pays retiré, le
    nombre d'appels partis sans lui et le nombre de relances après refus."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.by_step: dict[str, dict] = {}
        # V2-112 : collectes dont la réponse est restée TRONQUÉE au plafond (objets
        # entiers gardés) — {étape: objets gardés}, posé dans l'étape en fin de job.
        self.truncated: dict[str, int] = {}

    def add_truncated(self, step: str, kept: int) -> None:
        with self._lock:
            self.truncated[step] = self.truncated.get(step, 0) + kept

    def add(self, step: str, country: str, *, retried: bool,
            parent: str | None = None) -> None:
        with self._lock:
            e = self.by_step.setdefault(step, {"country": country.upper(), "calls": 0,
                                               "retried": 0})
            e["calls"] += 1
            e["retried"] += int(retried)
            if parent:                                   # V2-104b : pays de rattachement
                e["parent"] = parent.upper()

    def summary(self) -> dict | None:
        with self._lock:
            if not self.by_step:
                return None
            countries = sorted({e["country"] for e in self.by_step.values()})
            out = {"country": countries[0] if len(countries) == 1 else countries,
                   "calls_without_location": sum(e["calls"] for e in self.by_step.values()),
                   "retried_after_refusal": sum(e["retried"]
                                                for e in self.by_step.values()),
                   "steps": sorted(self.by_step)}
            parents = sorted({e["parent"] for e in self.by_step.values() if e.get("parent")})
            if parents:                                  # V2-104b, absent sinon
                out["parent"] = parents[0] if len(parents) == 1 else parents
            return out


_scope: contextvars.ContextVar[tuple[JobLog, str] | None] = contextvars.ContextVar(
    "casaguide_web_location_scope", default=None)


@contextlib.contextmanager
def scope(job_log: JobLog | None, step: str):
    """Rattache les appels faits dans ce bloc (dans CE fil) à l'étape `step` du job."""
    if job_log is None:
        yield
        return
    token = _scope.set((job_log, step))
    try:
        yield
    finally:
        _scope.reset(token)


def note(country: str, *, retried: bool, parent: str | None = None) -> None:
    cur = _scope.get()
    if cur is not None:
        cur[0].add(cur[1], country, retried=retried, parent=parent)


def note_truncated(kept: int) -> None:
    """V2-112 : la réponse de la collecte en cours est restée tronquée au plafond ; `kept`
    objets entiers gardés. Hors d'une collecte de job (tests, scripts) : rien."""
    cur = _scope.get()
    if cur is not None:
        cur[0].add_truncated(cur[1], kept)


# ── 5. Collectes web en échec d'un job (pur) ────────────────────────────────

# Étapes qui sont des collectes AVEC recherche web (`_ask_web_search_json`). `area_facts`
# (sans recherche web) n'en est pas.
WEB_STEPS = ("reputed_sorties", "markets", "activities", "food_delivery", "rental_web",
             "babysitter", "estancos", "shisha_bars", "tobacco_shops", "local_commerces",
             "service_complete")
WEB_STEP_PREFIXES = ("service_rules_",)


# Jobs qui ne sont PAS des générations : ils ne portent aucune étape de collecte. Même
# liste que les enrichissements hors quota (`api.repo.count_jobs_current_month`). La
# liste des collectes perdues et la recette examinent le dernier job de GÉNÉRATION
# (V2-104b : la traduction crée un job plus récent, sans collecte, qui les aveuglait).
NON_GENERATION_TRIGGERS = ("translate", "refresh", "clone", "backfill")


def is_web_step(name: str) -> bool:
    return name in WEB_STEPS or name.startswith(WEB_STEP_PREFIXES)


def _reason(step: dict) -> str:
    if step.get("error"):
        return str(step["error"])
    errs = step.get("errors")
    if isinstance(errs, dict) and errs:
        return " ; ".join(f"{k}: {v}" for k, v in sorted(errs.items()))
    return "?"


def short_reason(reason: str, n: int = 90) -> str:
    """Motif court lisible : le refus de pays se résume, le reste est tronqué."""
    m = _REFUSAL_RE.search(reason or "")
    if m:
        return f"pays {m.group(1).upper()} refusé par la recherche web"
    r = " ".join((reason or "?").split())
    return r if len(r) <= n else r[:n - 1] + "…"


def job_failures(steps: dict | None) -> list[dict]:
    """Collectes web en échec d'un job : le bloc `steps.web_failures` posé par la
    pipeline (V2-104) s'il existe, sinon recalculé depuis les étapes (jobs d'avant)."""
    block = (steps or {}).get("web_failures")
    if isinstance(block, dict) and isinstance(block.get("failures"), list):
        return block["failures"]
    return web_failures(steps)


def web_failures(steps: dict | None) -> list[dict]:
    """Collectes web en échec d'un job, d'après son `steps` : `[{step, reason}]`, triées.
    Une étape en échec est `ok: false` AVEC une erreur (`error` ou `errors`) — le
    rattrapage de positions des activités (`backfill_error`, sans appel web) n'en est pas."""
    out = []
    for name, st in sorted((steps or {}).items()):
        if not is_web_step(name) or not isinstance(st, dict) or st.get("ok") is not False:
            continue
        if not (st.get("error") or st.get("errors")):
            continue
        out.append({"step": name, "reason": short_reason(_reason(st))})
    return out
