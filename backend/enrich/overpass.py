"""Recherche de POI via l'API Overpass (OpenStreetMap).

Étape 2 du pipeline (§5.1). Pour chaque catégorie du seed (poi_categories),
on cherche les POI dans le rayon `default_radius_m` autour du logement.

Trois garde-fous qualité, tirés du premier test réel (M-01) :
  * cohérence catégorie/tags : un POI dont les tags contredisent la catégorie
    demandée est rejeté (agence immobilière taggée marketplace, bureau, etc.) ;
  * aéroports : seuls les aérodromes publics/IATA sont gardés (pas les bases
    militaires ni les aéroclubs) ;
  * santé : dédoublonnage entre `doctor` et `veterinary`.

Performance : `fetch_grouped` regroupe les catégories par palier de rayon en
une seule requête Overpass par palier (union de sélecteurs, résultats
re-ventilés par catégorie via leurs tags), puis re-filtre chaque catégorie à
son rayon exact du seed. On passe ainsi d'environ 25 requêtes à ~5.

Collecte adaptée à la ruralité (V2-44) : `default_radius_m` est le rayon de
PRÉFÉRENCE. Une passe 1 interroge à ce rayon (comportement historique) ; si une
catégorie n'atteint pas MIN_RESULTS et qu'elle a un `max_radius_m` plus large, une
passe 2 CIBLÉE escalade jusqu'au rayon maximal et complète avec les plus proches
au-delà de la préférence. En zone dense, la préférence est déjà pleine → aucune
escalade (sortie identique). Les requêtes lourdes ne partent donc que là où la
donnée est rare : coût nul en dense (cas courant), borné en rural.

Deux catégories n'ont pas de tags OSM fiables et sont traitées par l'étape
Claude (recherche web) : food_delivery, babysitter.
"""
from __future__ import annotations

import contextlib
import contextvars
import email.utils
import json
import logging
import math
import re
import time
import unicodedata

from enrich import content_rules
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from .settings import settings

log = logging.getLogger("casaguide.overpass")

# Codes HTTP transitoires : on réessaie (miroir suivant puis backoff). Le 406 en
# fait partie : overpass-api.de le renvoie par intermittence sous charge (voir
# `_post_overpass`). Un 400 (requête invalide) n'y est PAS : insister est inutile.
# 401/403 et `429 quota_exceeded` (V2-93b) non plus : ce sont des refus du COMPTE.
_RETRYABLE_STATUS = frozenset({406, 408, 425, 429, 500, 502, 503, 504})

_sleep = time.sleep   # injectable (tests : aucun vrai sommeil)

# Compteur de requêtes envoyées par ce processus (outils ops/ : budget du quota) et
# date des données de la dernière réponse 200 (`osm3s.timestamp_osm_base`).
request_count = 0
last_osm_base: str | None = None


# ── Observation d'un passage de recette (V2-93c) ─────────────────────────────

@dataclass
class Probe:
    """Observation d'un passage de recette (`ops/overpass_compare.py`, V2-93c).

    Sous `observe(probe)`, `_post_overpass` rapporte CHAQUE réponse à `on_event` (dict :
    `query`, `url` masquée, `status` — 0 pour une erreur réseau —, `stage`, `data` = le
    document JSON d'un 200, `error` = corps/détail masqué sinon) et tient le plafond
    `budget` AVANT tout envoi : plafond atteint ⇒ `OverpassBudgetExhausted`, aucune
    requête de plus, `exhausted` passe à vrai (les fonctions « best-effort » avalent
    l'exception ; l'appelant lit ce drapeau). Hors `observe`, rien ne change."""
    on_event: "Callable[[dict], None] | None" = None
    budget: int | None = None
    sent: int = 0
    exhausted: bool = False
    events: list = field(default_factory=list, repr=False)


_probe: contextvars.ContextVar["Probe | None"] = contextvars.ContextVar(
    "overpass_probe", default=None)
_stage: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "overpass_stage", default=None)


@contextlib.contextmanager
def observe(probe: "Probe"):
    """Active `probe` pour les requêtes envoyées dans ce contexte (V2-93c)."""
    token = _probe.set(probe)
    try:
        yield probe
    finally:
        _probe.reset(token)


@contextlib.contextmanager
def _in_stage(name: str):
    """Étiquette des requêtes émises dans ce bloc (« départ », « escalade »)."""
    token = _stage.set(name)
    try:
        yield
    finally:
        _stage.reset(token)


def _notify(query: str, url: str, status: int, *, data=None, error: str | None = None):
    probe = _probe.get()
    if probe is not None and probe.on_event is not None:
        probe.on_event({"query": query, "url": mask_url(url), "status": status,
                        "stage": _stage.get(), "data": data, "error": error})


# ── Serveur interrogé, clé et masquage (V2-93b) ──────────────────────────────

@dataclass(frozen=True)
class Server:
    """Cible des requêtes : `url` principale, `api_key` (instance à clé, en-tête
    `X-API-Key`) et `mirrors` (serveurs publics seulement : vide dès qu'il y a une
    clé — aucun repli silencieux vers un serveur public)."""
    url: str
    api_key: str = ""
    mirrors: tuple = ()

    def __repr__(self) -> str:          # jamais la clé, jamais un segment secret
        return (f"Server(url={mask_url(self.url)!r}, keyed={bool(self.api_key)}, "
                f"mirrors={len(self.mirrors)})")

    @property
    def urls(self) -> tuple:
        return (self.url, *self.mirrors)


_server_override: contextvars.ContextVar[Server | None] = contextvars.ContextVar(
    "overpass_server", default=None)


def current_server() -> Server:
    """Serveur actif : la surcharge `use_server` (recette, `--check-auth`), sinon la
    configuration. Clé présente ⇒ `OVERPASS_URL` SEUL ; clé absente ⇒ URL + miroirs."""
    srv = _server_override.get()
    if srv is not None:
        return srv
    key = settings.overpass_api_key or ""
    return Server(settings.overpass_url, key,
                  () if key else tuple(settings.overpass_mirrors))


@contextlib.contextmanager
def use_server(url: str, api_key: str = "", mirrors: tuple = ()):
    """Interroge temporairement un AUTRE serveur (`ops/overpass_compare.py`). Avec une
    clé, les miroirs sont ignorés (même règle que la configuration)."""
    token = _server_override.set(
        Server(url, api_key or "", () if api_key else tuple(mirrors)))
    try:
        yield
    finally:
        _server_override.reset(token)


# Segment de chemin qui ressemble à une clé : `/v1/<clé>/interpreter` (le fournisseur
# accepte la clé dans le chemin ; on ne le fait pas, mais une URL mal recopiée dans
# `OVERPASS_URL` ne doit jamais fuiter dans un message).
_KEY_SEGMENT_RE = re.compile(r"(/v1/)[^/\s?#\"']+(/interpreter)")


def mask_url(url: str) -> str:
    """URL affichable : sans identifiants (`user:pass@`), sans requête (`?key=`), sans
    fragment, segment `/v1/<clé>/interpreter` remplacé par `/v1/***/interpreter`."""
    url = url or ""
    scheme, sep, rest = url.partition("://")
    if not sep:
        scheme, rest = "", url
    rest = rest.split("#", 1)[0].split("?", 1)[0]
    netloc, slash, path = rest.partition("/")
    netloc = netloc.rsplit("@", 1)[-1]
    out = f"{scheme}{sep}{netloc}{slash}{path}"
    return _KEY_SEGMENT_RE.sub(r"\1***\2", out)


def _secrets() -> list[str]:
    keys = {settings.overpass_api_key or ""}
    srv = _server_override.get()
    if srv is not None:
        keys.add(srv.api_key or "")
    return sorted((k for k in keys if len(k) >= 6), key=len, reverse=True)


def scrub(text: str) -> str:
    """Retire tout secret Overpass d'un texte destiné à un journal, une exception,
    `enrichment_jobs` ou une sortie de script : la clé elle-même, les URL configurées
    (remplacées par leur forme masquée) et tout segment `/v1/<…>/interpreter`."""
    text = "" if text is None else str(text)
    for url in {*current_server().urls, settings.overpass_url,
                *settings.overpass_mirrors}:
        if url and url != mask_url(url):
            text = text.replace(url, mask_url(url))
    for key in _secrets():
        text = text.replace(key, "***")
    return _KEY_SEGMENT_RE.sub(r"\1***\2", text)


class _ScrubFilter(logging.Filter):
    """Filtre posé sur les journaux de httpx/httpcore : en INFO, httpx écrit l'URL de
    chaque requête (« HTTP Request: POST https://… »). Sans ce filtre, une clé collée
    dans `OVERPASS_URL` sortirait dans la console des scripts ops/."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 — un journal mal formé reste un journal
            return True
        clean = scrub(msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).addFilter(_ScrubFilter())


def describe_mode(server: Server | None = None) -> str:
    """Ligne de démarrage : quel mode Overpass est actif (jamais la clé, URL masquée)."""
    srv = server or current_server()
    if srv.api_key:
        return f"Overpass : instance à clé ({mask_url(srv.url)})"
    return (f"Overpass : serveurs publics ({mask_url(srv.url)} + "
            f"{len(srv.mirrors)} miroir(s))")


def _host(url: str) -> str:
    return mask_url(url).split("//", 1)[-1].split("/", 1)[0]


class OverpassError(RuntimeError):
    """Refus HTTP d'un serveur Overpass. `str()` reste COURT (journal `steps` :
    « HTTP 406 de overpass-api.de ») ; le CORPS complet de la réponse (Overpass y
    explique parfois son refus) est journalisé à part par `_post_overpass`. URL et
    corps sont conservés MASQUÉS (V2-93b) : jamais la clé."""

    def __init__(self, url: str, status: int, body: str, message: str | None = None):
        self.url, self.status, self.body = mask_url(url), status, scrub(body)
        super().__init__(scrub(message) if message
                         else f"HTTP {status} de {_host(url)}")


class OverpassAccountError(OverpassError):
    """Refus lié au COMPTE de l'instance à clé (clé, formule, quota) : AUCUNE nouvelle
    tentative ; la revérification arrête son passage (les logements suivants
    échoueraient tous)."""

    def __init__(self, url: str, status: int, body: str, code: str | None, hint: str):
        self.code = code
        label = f"HTTP {status}" + (f" {code}" if code else "")
        super().__init__(url, status, body, f"{label} de {_host(url)} : {hint}")


class OverpassAuthError(OverpassAccountError):
    """401 / 403 : clé absente, inconnue, révoquée, formule sans Overpass, référent."""


class OverpassQuotaExceeded(OverpassAccountError):
    """429 `quota_exceeded` : quota mensuel du compte épuisé."""


class OverpassBudgetExhausted(OverpassError):
    """Plafond de requêtes d'un passage de recette atteint (`Probe.budget`, V2-93c) :
    la requête N'EST PAS envoyée."""

    def __init__(self, url: str, budget: int):
        super().__init__(url, 0, "", f"plafond de {budget} requête(s) atteint : "
                                     "requête non envoyée")


class OverpassNetworkError(OverpassError, httpx.TransportError):
    """Erreur réseau (connexion, délai) vers un serveur Overpass, message MASQUÉ.
    Reste un `httpx.HTTPError` pour les appelants qui l'attrapent sous ce nom."""

    def __init__(self, url: str, detail: str):
        OverpassError.__init__(self, url, 0, "",
                               f"erreur réseau vers {_host(url)} : {detail}")


def _service_error_code(resp: httpx.Response) -> str | None:
    """Code d'erreur du service à clé (`{"error": …, "message": …}`), ou None."""
    try:
        doc = json.loads(resp.text or "")
    except ValueError:
        return None
    code = doc.get("error") if isinstance(doc, dict) else None
    return code if isinstance(code, str) and len(code) <= 64 else None


def _account_error(url: str, resp: httpx.Response, body: str,
                   keyed: bool) -> OverpassAccountError | None:
    status = resp.status_code
    code = _service_error_code(resp)
    if status == 401:
        hint = ("clé refusée (absente, inconnue ou révoquée) : vérifier "
                "CASAGUIDE_OVERPASS_API_KEY" if keyed else "accès refusé par le serveur")
        return OverpassAuthError(url, status, body, code, hint)
    if status == 403:
        hint = {"plan_without_overpass": "la formule du compte n'inclut pas Overpass : "
                                         "vérifier l'abonnement",
                "forbidden_referer": "référent refusé : vérifier les restrictions de "
                                     "la clé"}.get(code or "")
        hint = hint or ("accès interdit : vérifier la clé et la formule" if keyed
                        else "accès interdit par le serveur")
        return OverpassAuthError(url, status, body, code, hint)
    if status == 429 and code == "quota_exceeded":
        return OverpassQuotaExceeded(
            url, status, body, code, "quota mensuel épuisé — aucune nouvelle tentative ; "
            "attendre le renouvellement ou changer de formule")
    return None


def _retry_after(resp: httpx.Response) -> float | None:
    """`Retry-After` en secondes (nombre ou date HTTP), ou None si absent/illisible."""
    raw = (resp.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    import datetime as _dtm   # noqa: PLC0415
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dtm.timezone.utc)
    return max(0.0, (when - _dtm.datetime.now(_dtm.timezone.utc)).total_seconds())


@dataclass(frozen=True)
class RetryPolicy:
    """Nombre de passes et attente entre passes. Linéaire (`backoff × n° de passe`,
    moisson interactive historique) ou doublée à chaque échec (revérification).
    `Retry-After` fourni par le serveur est prioritaire, plafonné par
    `overpass_retry_after_max_s`."""
    attempts: int
    backoff_s: float
    exponential: bool = False

    def wait(self, attempt: int, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return min(retry_after, settings.overpass_retry_after_max_s)
        factor = 2 ** (attempt - 1) if self.exponential else attempt
        return self.backoff_s * factor


def interactive_policy() -> RetryPolicy:
    """Moisson interactive (un propriétaire attend) : réglages courts."""
    return RetryPolicy(max(1, settings.overpass_max_attempts), settings.overpass_backoff_s)


def refresh_policy() -> RetryPolicy:
    """Revérification de nuit : 4 passes, 30 → 60 → 120 s (V2-93b)."""
    return RetryPolicy(max(1, settings.refresh_overpass_attempts),
                       settings.refresh_overpass_backoff_s, exponential=True)


def _short(msg: str, limit: int = 160) -> str:
    """Troncature LISIBLE pour `enrichment_jobs.steps` : coupe à la limite mais sur
    une frontière de mot (jamais « For more informatio ») et suffixe « … »."""
    msg = " ".join((msg or "").split())  # normalise espaces/retours à la ligne
    if len(msg) <= limit:
        return msg
    cut = msg[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
    return (cut or msg[:limit]) + "…"

# Catégorie CasaGuide -> tags OSM positifs (clé, valeur). Source de vérité unique :
# les sélecteurs de requête en sont dérivés, et le contrôle de cohérence s'appuie
# dessus pour re-ventiler les résultats d'une requête groupée.
CATEGORY_TAGS: dict[str, list[tuple[str, str]]] = {
    "hospital":        [("amenity", "hospital")],
    # V2-74 : la pharmacie de village est parfois taguée `healthcare=pharmacy` (sans amenity).
    "pharmacy":        [("amenity", "pharmacy"), ("healthcare", "pharmacy")],
    "doctor":          [("amenity", "doctors"), ("amenity", "dentist")],
    "police":          [("amenity", "police")],
    "veterinary":      [("amenity", "veterinary")],
    # V2-74 : l'épicerie de village n'est JAMAIS taguée « supermarket » — on élargit aux
    # commerces d'alimentation générale (convenience/grocery/general/village_shop).
    "supermarket":     [("shop", "supermarket"), ("shop", "convenience"),
                        ("shop", "grocery"), ("shop", "general"), ("shop", "village_shop")],
    "market":          [("amenity", "marketplace")],
    "bakery":          [("shop", "bakery")],
    # V2-47 : toute agence BANCAIRE a un distributeur. En centre-ville, OSM ne tague
    # souvent que les ATM crypto (« Bitcoin ATM », « BitBase ») → on élargit à
    # `amenity=bank` (l'agence entre comme « distributeur » sous son nom), et les ATM
    # crypto sont DÉPRIORISÉS (pas exclus) derrière les banques au tri.
    "atm":             [("amenity", "atm"), ("amenity", "bank")],
    "post_office":     [("amenity", "post_office")],
    # V2-77 : tabac / estanco. `shop=tobacco` est le tag de l'établissement dédié —
    # c'est lui qui porte l'estanco espagnol, la tabaccheria italienne, le bureau de
    # tabac français. Les formes COMPOSÉES (kiosque/supérette qui VEND du tabac) sont
    # dans `CATEGORY_TAG_COMBOS` ci-dessous : une paire simple ne peut pas les dire.
    "tobacco":         [("shop", "tobacco")],
    # V2-89 : boutique SPÉCIALISÉE (destination) — cave à cigares, tabac de référence,
    # fournitures chicha, cigarette électronique. Le partage avec le DÉPANNAGE `tobacco`
    # se fait par pays et par nom dans `category_matches`.
    "tobacco_shop":    [("shop", "tobacco"), ("shop", "e-cigarette")],
    "mall":            [("shop", "mall")],
    "laundry":         [("shop", "laundry"), ("shop", "dry_cleaning")],
    "restaurant":      [("amenity", "restaurant")],
    "bar":             [("amenity", "bar"), ("amenity", "pub")],
    # V2-77c : le bar à CHICHA a sa rubrique. `amenity=hookah_lounge` est le tag dédié ;
    # les formes « bar QUI FAIT chicha » passent par la règle PUR vs MIXTE ci-dessous
    # (`_shisha_is_exclusive`), pas par un tag — c'est une nuance, pas une étiquette.
    "shisha":          [("amenity", "hookah_lounge")],
    "cafe":            [("amenity", "cafe")],
    "beach":           [("natural", "beach")],
    "sight":           [("tourism", "attraction"), ("tourism", "museum")],
    "family_activity": [("leisure", "water_park"), ("tourism", "theme_park"),
                        ("leisure", "playground")],
    "sport":           [("leisure", "sports_centre"), ("leisure", "golf_course")],
    "taxi":            [("amenity", "taxi")],
    "bus_stop":        [("highway", "bus_stop")],
    "bus_station":     [("amenity", "bus_station")],
    "train_station":   [("railway", "station")],
    "airport":         [("aeroway", "aerodrome")],
    "parking":         [("amenity", "parking")],
    "rental":          [("amenity", "bicycle_rental"), ("amenity", "car_rental")],
    "fuel":            [("amenity", "fuel")],               # M-30 : station-service
    "charging_station": [("amenity", "charging_station")],  # M-30 : borne de recharge
}

# Tags COMPOSÉS (V2-77) — une réalité qui ne se dit qu'en CONJONCTION de tags. Un
# kiosque ou une supérette qui vend du tabac (`shop=kiosk` + `tobacco=yes`) n'est pas un
# estanco, mais c'est là qu'on en trouve là où `shop=tobacco` manque. Une paire simple
# (`CATEGORY_TAGS`) ne peut pas l'exprimer : le tag `tobacco=yes` SEUL attraperait aussi
# les stations-service. D'où cette table à part, honorée par les sélecteurs Overpass ET
# par `category_matches`. Chaque entrée est une CONJONCTION (tous les tags requis).
CATEGORY_TAG_COMBOS: dict[str, list[list[tuple[str, str]]]] = {
    # V2-77c : un bar à chicha se tague le plus souvent `amenity=bar` + `cuisine=shisha`.
    # Ces conjonctions sont EXACTEMENT ce que `_shisha_is_exclusive` reconnaît comme PUR :
    # la requête et la règle de tri disent la même chose, donc aucun lieu ne se perd entre
    # les deux rubriques.
    "shisha": [
        [("amenity", "bar"), ("cuisine", "shisha")],
        [("amenity", "pub"), ("cuisine", "shisha")],
        [("amenity", "cafe"), ("cuisine", "shisha")],
        [("amenity", "bar"), ("smoking", "shisha")],
    ],
    "tobacco": [
        [("shop", "kiosk"), ("tobacco", "yes")],
        [("shop", "convenience"), ("tobacco", "yes")],
    ],
}

# Sélecteurs Overpass dérivés des tags positifs (ex. '"amenity"="hospital"') PUIS des
# conjonctions (ex. '"shop"="kiosk"]["tobacco"="yes"' → `nwr["shop"="kiosk"]["tobacco"="yes"]`).
CATEGORY_SELECTORS: dict[str, list[str]] = {
    code: [f'"{k}"="{v}"' for k, v in tags] for code, tags in CATEGORY_TAGS.items()
}
for _code, _combos in CATEGORY_TAG_COMBOS.items():
    CATEGORY_SELECTORS.setdefault(_code, []).extend(
        "][".join(f'"{k}"="{v}"' for k, v in combo) for combo in _combos)

# Catégories sans tags OSM exploitables, traitées AILLEURS. La liste est désormais
# VIDE (V2-07) : `food_delivery` (volet 1) est résolue par zone (Claude + recherche
# web → area_facts) et `babysitter` (volet 2) est CRÉÉE par Claude + recherche web
# (`claude_enrich.fetch_babysitters`, POI source='claude'). Aucune des deux n'a de
# tag dans CATEGORY_TAGS → l'Overpass les saute de toute façon par la 2ᵉ condition
# (`code not in CATEGORY_TAGS`). On garde le nom (référencé par le pipeline) comme
# ensemble vide plutôt que de disperser des `if` : le contrat reste lisible.
CLAUDE_ONLY_CATEGORIES: set[str] = set()

# Paliers de rayon (m) : chaque catégorie est requêtée au plus petit palier
# >= à son rayon du seed, puis re-filtrée à son rayon exact. Regrouper par palier
# réduit fortement le nombre de requêtes Overpass.
_RADIUS_BUCKETS = (2000, 5000, 10000, 25000, 100000)

# Rayons ADAPTÉS À LA DENSITÉ (V2-68 pièce 3). Les rayons du seed sont calibrés pour le
# RURAL (hôpital 25 km, sight 20 km…) ; le 1er palier GROUPE leurs sélecteurs en UNE
# requête — sur une mégapole, ce scan à 25 km sature Overpass (406/timeout) → paliers en
# échec → catégories vitales vides (constat Tokyo). On COMMENCE PETIT (`_DENSE_START_M`,
# là où les POI abondent) et on n'escalade au rayon max du seed QUE les catégories encore
# déficientes — escalade CIBLÉE, pauvre en sélecteurs, qui ne sature pas (et retrouve un
# aéroport lointain). La densité (`_DENSE_THRESHOLD` POI au 1er palier) ne sert qu'au
# plancher vital à la publication (p4).
_DENSE_START_M = 5000      # rayon du 1er palier (plafonné à la préférence du seed)
_DENSE_THRESHOLD = 50      # nb de POI au 1er palier au-delà duquel la zone est « dense »

# Tags qui disqualifient un POI quelle que soit la catégorie demandée.
_DISQUALIFYING_TAGS: list[tuple[str, str]] = [
    ("shop", "estate_agent"),   # agence immobilière (constatée taggée marketplace)
]

# V2-47 — PROTECTION CIVILE mal classée en « police » (benchmark Murcie : « Protección
# Civil », base DIEM). Discriminateur : tags de protection civile / secours NON policiers,
# ou nom explicite. Une VRAIE police est `amenity=police` sans ces marqueurs.
_CIVIL_PROTECTION_RE = re.compile(
    r"protecc?i[oó]n\s+civil|protection\s+civile|civil\s+protection|"
    r"\bdiem\b|\bdya\b|cruz\s+roja|croix[- ]rouge|red\s+cross|bomber",
    re.IGNORECASE)

# V2-47 — COURSIERS / MESSAGERIES mal classés en « poste ». On EXCLUT le coursier
# (Ecomensajeros) mais on GARDE bureaux de poste ET points relais (post_partner).
_COURIER_RE = re.compile(r"mensajer|coursier|courier|\bglovo\b|\bstuart\b", re.IGNORECASE)

# V2-77 — VAPOTEUSE / CBD mal classés en « tabac ». Constat de recette (Costa Adeje) :
# `shop=tobacco` y porte « Vape shop » et des caves à cigares. Or ce que le voyageur
# cherche sous cette rubrique, c'est le réseau LICENCIÉ (estanco/tabaccheria) — celui qui
# vend aussi timbres, tickets de transport et recharges. Une boutique de vape n'en rend
# aucun de ces services ; le tag OSM propre existe d'ailleurs (`shop=e-cigarette`), c'est
# un mésotaguage. Discriminateur étroit : tag dédié, ou nom explicite. Un estanco qui
# vend AUSSI du vapotage garde son nom d'estanco et n'est jamais écarté.
_VAPE_RE = re.compile(r"\bvap(e|eo|ing|otage)|e-?cig|\bcbd\b|\bshisha\b", re.IGNORECASE)
# …mais le nom du RÉSEAU licencié prime toujours : « Estanco y Vapeo Pérez » EST un
# estanco (il vend timbres et tickets) — il ne doit jamais tomber sous la règle ci-dessus.
# Cave à cigares / boutique à touristes : elle a sa place dans la rubrique (on y achète
# du tabac) mais EN COMPLÉMENT — jamais à la place de l'estanco qu'on cherchait.
_CIGAR_RE = re.compile(r"\bcava\b|cigar|habano|\bpuros?\b|humidor|casa del", re.IGNORECASE)
_TOBACCONIST_RE = re.compile(
    r"estanco|expendedur|tabaqu|tabacos?\b|tabac\b|tabaccher|tabacar|trafik",
    re.IGNORECASE)

# Catégories capées aux N plus proches EN TEMPS DE TRAJET (V2-44), après calcul des
# distances (dans le pipeline). Un aéroport de vacances utile est l'un des rares
# hubs les plus proches — pas les 8 aérodromes du rayon (benchmark : 7 aéroports,
# dont Ostende à 132 min). NULL/absent = pas de cap dédié (plafond général de 8).
# V2-96 : l'aéroport n'y est PLUS — sa sélection suit la règle « vols réguliers »
# (`enrich/airports.select_airports`), pas la proximité.
NEAREST_BY_TRAVEL: dict[str, int] = {
    # V2-89 : dépannage et boutique spécialisée — 4 au plus.
    "tobacco": 4, "tobacco_shop": 4}

# V2-88/89 — pays à RÉSEAU LICENCIÉ du tabac (estanco ES, tabaccheria IT, bureau de tabac
# FR, tabacaria PT, Trafik AT). SOURCE UNIQUE (réexportée par `claude_enrich`) : la rubrique
# « Tabac » (dépannage) n'existe que là ; ailleurs, la puce « vend du tabac » la remplace.
TOBACCO_LICENSED_COUNTRIES = frozenset({"ES", "IT", "FR", "PT", "AT"})
# V2-89 — ce qui fait une boutique SPÉCIALISÉE dans un pays à monopole (où un `shop=tobacco`
# ordinaire est le dépannage, l'estanco) : cigares, chicha (tabac, charbon).
_SPECIALIST_RE = re.compile(
    r"cigar|habano|\bpuros?\b|humidor|\bcava\b|casa del|chicha|shisha|narguil|narghil|"
    r"cachimba|hookah|pipe", re.IGNORECASE)
# V2-89 — enseignes qui VENDENT DU TABAC à coup sûr, PAR PAYS sans réseau licencié : la
# puce « vend du tabac » n'est posée que sur elles (ou sur `tobacco=yes` d'OSM). Jamais
# deviné : Migros (CH) n'en vend pas — absente de la table. Exclut les déclinaisons sans
# rayon tabac (Coop City, Coop Bau+Hobby, Coop Vitality = pharmacie, restaurants).
TOBACCO_SELLING_BRANDS: dict[str, re.Pattern] = {
    "CH": re.compile(r"^(coop(\s+pronto)?|denner|volg|k\s?kiosk|avec\.?|migrolino)\b"
                     r"(?!.*\b(city|bau|hobby|vitality|restaurant|mineral)\b)", re.IGNORECASE),
}


def tobacco_country_has_rubric(country_code: str | None) -> bool:
    """La rubrique « Tabac » (DÉPANNAGE dédié) existe-t-elle dans ce pays (V2-88/89) ? Oui
    seulement là où un RÉSEAU LICENCIÉ existe. Ailleurs, la puce « vend du tabac » la
    remplace. Point de décision UNIQUE (moisson, assemblage, rendu). PURE."""
    return (country_code or "").upper() in TOBACCO_LICENSED_COUNTRIES


def sells_tobacco(poi: dict, country_code: str | None) -> bool:
    """Le commerce vend-il du tabac, À COUP SÛR (V2-89) ? Oui si OSM le dit (`tobacco=yes`,
    capté à la moisson) ou si l'enseigne figure dans la table du pays. Jamais deviné. PURE."""
    if poi.get("sells_tobacco_tag") or (poi.get("completion_meta") or {}).get("_sells_tobacco"):
        return True
    rx = TOBACCO_SELLING_BRANDS.get((country_code or "").upper())
    return bool(rx and rx.search((poi.get("name") or "").strip()))


_CBD_RE = re.compile(r"\bcbd\b|cannabis|\bhemp\b|\bchanvre\b", re.IGNORECASE)


# ── V2-44 volet 3 : minimum de résultats ET plafond de pertinence PAR catégorie ──
#
# Le volet 1 escaladait le rayon jusqu'à MIN_RESULTS=3, UNIFORME. Or trois
# commissariats à 30-32 min (benchmark Op de Boerderie) valent moins que le seul
# poste à 4 km : le quota uniforme fabrique des résultats lointains et trompeurs dans
# les catégories naturellement clairsemées. On règle DEUX curseurs par catégorie :
#   - `min_results`         : combien de lieux viser avant d'arrêter l'escalade ;
#   - `hard_cap_drive_min`  : temps de route au-delà duquel un résultat AMENÉ PAR
#     L'ESCALADE (hors rayon de préférence) n'est PAS retenu pour combler le quota —
#     mieux vaut une catégorie honnête, voire vide (signalée, volet 1), que remplie
#     de lieux inutiles. Un lieu DANS le rayon de préférence est toujours gardé.
#
# Le cap ne s'applique qu'à l'escalade (« pour satisfaire le quota ») : il exige le
# `drive_min` (OSRM), donc il est posé dans le PIPELINE après le calcul des distances
# (`apply_drive_cap`), tandis que `min_results` gouverne l'escalade dans `fetch_grouped`.
#
# Plafonds par chapitre (justif. scribe) : 20 min pour le quotidien (C, D hors
# hôpital, F=restauration, E listé, arrêt de bus) ; 45 min pour hôpital/aéroport/gare
# (hubs d'arrivée, trajet accepté) ; aucun pour G (excursions légitimes). Une
# catégorie ABSENTE de la table retombe sur le comportement du volet 1
# (`settings.min_results_per_category`, aucun cap) — voir `target_for`.
@dataclass(frozen=True)
class CategoryTarget:
    min_results: int
    hard_cap_drive_min: int | None = None


CATEGORY_TARGETS: dict[str, CategoryTarget] = {
    # Minimum 1 — « le plus proche suffit »
    "police":          CategoryTarget(1, 20),
    "hospital":        CategoryTarget(1, 45),
    "post_office":     CategoryTarget(1, 20),
    "train_station":   CategoryTarget(1, 45),
    # V2-96 : aucun plafond de trajet — la règle `airports.select_airports` décide
    # (principal jusqu'à 250 km, régional ≤ 60 min, repli 400 km).
    "airport":         CategoryTarget(1, None),
    "veterinary":      CategoryTarget(1, 20),
    # Minimum 2
    "pharmacy":        CategoryTarget(2, 20),
    "doctor":          CategoryTarget(2, 20),
    "atm":             CategoryTarget(2, 20),
    "bakery":          CategoryTarget(2, 20),
    "market":          CategoryTarget(2, 20),
    "mall":            CategoryTarget(2, 20),
    "laundry":         CategoryTarget(2, 20),
    "taxi":            CategoryTarget(2, 20),
    "bus_stop":        CategoryTarget(2, 20),
    # Minimum 3
    "supermarket":     CategoryTarget(3, 20),
    "beach":           CategoryTarget(3, None),   # G : excursions, pas de plafond
    "sight":           CategoryTarget(3, None),
    "family_activity": CategoryTarget(3, None),
    "sport":           CategoryTarget(3, None),
    "bar":             CategoryTarget(3, 20),
    "cafe":            CategoryTarget(3, 20),
    "shisha":          CategoryTarget(3, 20),   # V2-77c : 3-4 suffisent
    "rental":          CategoryTarget(3, 20),
    # Minimum 5
    "restaurant":      CategoryTarget(5, 20),
}


def target_for(code: str) -> CategoryTarget:
    """Cible (min_results + plafond) d'une catégorie. REPLI (catégorie absente de la
    table, ex. bus_station/parking/fuel, ou catégorie ajoutée plus tard) : comportement
    volet 1 — `settings.min_results_per_category` et AUCUN plafond, pour ne rien casser."""
    t = CATEGORY_TARGETS.get(code)
    if t is not None:
        return t
    return CategoryTarget(settings.min_results_per_category, None)


def apply_drive_cap(pois: list[dict], preferred_m: int,
                    hard_cap_drive_min: int | None) -> tuple[list[dict], int]:
    """Retire les POI amenés PAR L'ESCALADE (crow au-delà du rayon de préférence) dont
    le temps de route dépasse le plafond de pertinence (V2-44 volet 3). Renvoie
    `(gardés, n_retirés)`. Les POI DANS le rayon de préférence sont toujours gardés (ils
    sont réellement proches) ; sans plafond (None) ou sans `drive_min`/`crow_m` connu →
    inchangé. En zone dense (tout dans la préférence), ne retire jamais rien.

    V2-112b : un lieu INJOIGNABLE en voiture (point rabattu au-delà du seuil OSRM,
    `distance.compute_distances` pose `_unreachable["drive"]`) a un temps de route
    infini : il est traité comme HORS PLAFOND — retiré s'il est hors du rayon de
    préférence dans une catégorie plafonnée ; gardé SANS temps sinon."""
    if not hard_cap_drive_min:
        return pois, 0
    kept: list[dict] = []
    dropped = 0
    for p in pois:
        crow = p.get("crow_m")
        drive = p.get("drive_min")
        beyond_preferred = crow is not None and crow > preferred_m
        unreachable = "drive" in (p.get("_unreachable") or {})
        if beyond_preferred and (unreachable or (drive is not None
                                                 and drive > hard_cap_drive_min)):
            dropped += 1
        else:
            kept.append(p)
    return kept, dropped


# Noms GÉNÉRIQUES de type (V2-44, structuré par langue V2-47) : un élément dont le nom
# N'EST QU'un mot de type (« Speeltuin », « Aire de jeux », « Zona Infantil ») n'a pas de
# nom propre → aucune valeur dans le guide. Structuré PAR LANGUE pour les extensions
# futures (V2-47 : espagnol enrichi). Comparé NORMALISÉ (casse/accents/ponctuation) sur le
# nom ENTIER : « Trampoline Park Zeeland » (nom propre) n'y figure pas et est CONSERVÉ.
_GENERIC_NAMES_BY_LANG: dict[str, set[str]] = {
    "en": {"playground", "play area", "play ground", "sports field", "sports ground",
           "laundrette", "launderette"},
    "nl": {"speeltuin", "speeltuintje", "speelweide", "speelplaats", "speelplek",
           "trampoline", "ballenbad", "glijbaan", "zandbak", "wasserette", "wasserij",
           "was"},
    "fr": {"aire de jeux", "aire de jeu", "jeux pour enfants", "terrain de jeux",
           "laverie"},
    # Espagnol ENRICHI (V2-47, benchmark Murcie : « Zona Infantil », « Columpios, tobogán »
    # non filtrés — le volet 1 était calibré sur le néerlandais). Formes normalisées :
    # « Columpios, tobogán » → « columpios tobogan ».
    "es": {"parque infantil", "zona de juegos", "area de juegos", "columpios",
           "zona infantil", "columpios tobogan", "tobogan", "juegos infantiles",
           "area infantil", "zona de juegos infantiles", "lavanderia"},
    "de": {"spielplatz", "spielwiese", "bolzplatz", "trampolin"},
    "it": {"parco giochi", "area giochi"},
}
_GENERIC_NAMES: frozenset[str] = frozenset(
    n for names in _GENERIC_NAMES_BY_LANG.values() for n in names)


def _norm_name(name: str | None) -> str:
    """Nom normalisé : sans accents, minuscule, ponctuation → espace, espaces compactés
    (mêmes règles que dedup._norm). Base commune des filtres génériques et des dédups."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9\s]", " ", s.lower())
    return " ".join(s.split())


# Compat : ancien nom interne conservé (référencé par des tests).
_norm_generic = _norm_name


def is_generic_name(name: str | None) -> bool:
    """Vrai si le nom n'est QU'UN nom générique de type (V2-44). Comparaison sur le
    nom ENTIER normalisé → un nom propre qui CONTIENT un mot générique (« Trampoline
    Park Zeeland ») n'est jamais rejeté."""
    return _norm_name(name) in _GENERIC_NAMES


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    """Distance à vol d'oiseau en mètres (utile pour trier et pour le fallback)."""
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(math.sqrt(a)))


# ── Contrôle de cohérence catégorie / tags (M-01) ────────────────────────────

def _is_military(tags: dict) -> bool:
    """Signe MILITAIRE sur un aérodrome (V2-44) : `military=*`,
    `aerodrome:type=military`, `landuse=military`."""
    return bool(tags.get("military")
                or tags.get("aerodrome:type") == "military"
                or tags.get("landuse") == "military")


def _is_public_airport(tags: dict) -> bool:
    """Vrai pour un aéroport UTILE au voyageur (V2-96) : non militaire (V2-44) ET dont
    le code IATA désigne, selon OurAirports, un aéroport à VOLS RÉGULIERS
    (`airports.has_scheduled_service`). Un altiport, un aéroclub, un terrain à code
    IATA sans ligne régulière (Sion, Megève, Aoste au 30/11/2026) est écarté.
    Historique : V2-44 se contentait de la présence d'un code IATA — « proche » n'est
    pas « utile » (guide d'Ardon : Sion, Megève, Aoste ; pas Genève)."""
    if _is_military(tags):
        return False
    from . import airports   # noqa: PLC0415 — airports importe overpass
    return airports.has_scheduled_service(tags.get("iata"))


def _is_disqualified(category: str, tags: dict) -> bool:
    """Tags qui rendent un POI incohérent avec la catégorie demandée."""
    # Bureaux / administratif : jamais un POI pertinent pour un voyageur.
    if "office" in tags:
        return True
    for k, v in _DISQUALIFYING_TAGS:
        if tags.get(k) == v:
            return True
    # Un vétérinaire n'est ni un médecin ni un dentiste (et inversement).
    if category != "veterinary" and tags.get("amenity") == "veterinary":
        return True
    # V2-77 : une boutique de vape/CBD n'est pas un bureau de tabac au sens du service
    # rendu (timbres, tickets, recharges) — cf. `_VAPE_RE`.
    if category == "tobacco":
        name = tags.get("name") or ""
        # V2-87 : le nom ne dit pas tout — « Sweet spot » (Conthey) n'annonçait le CBD que
        # dans `description` et dans son site (sweetspot-vape.com).
        said = " ".join(tags.get(k) or "" for k in ("name", "description", "website",
                                                     "contact:website"))
        if not _TOBACCONIST_RE.search(name) and (
                tags.get("shop") == "e-cigarette" or _VAPE_RE.search(said)):
            return True
    # V2-77c : un bar PUREMENT chicha appartient à sa propre rubrique, pas à « bar » —
    # sinon il occupe les places des bars classiques (constat Adeje : 3 sur 6). Un bar
    # MIXTE (cocktails + chicha) reste ici, avec sa puce : c'est bien un bar.
    if category == "bar" and _shisha_is_exclusive(tags):
        return True
    # V2-96 : rubrique chicha SUSPENDUE (`CASAGUIDE_SHISHA_ENABLED=0`). Le nom seul ne
    # faisait pas sortir de « bar » (V2-77c) pour qu'un « Shisha Lounge » sans tag ne
    # disparaisse pas du guide ; la rubrique étant suspendue, ce lieu ne doit plus y
    # retomber. Un bar MIXTE par ses tags (`cuisine=cocktail;shisha`) reste un bar.
    if category == "bar" and _shisha_suspended() and _is_shisha(tags) \
            and not _shisha_mixed_by_tags(tags):
        return True
    # Un vrai marché hebdomadaire n'a pas de tag `shop` (minimarket, commerce…).
    if category == "market" and "shop" in tags:
        return True
    # V2-98 : étal ou supérette étiquetés `amenity=marketplace` — seul le NOM les trahit
    # (constat La Zenia 2/12). Liste unique : `content_rules.MARKET_NAME_WORDS`.
    if category == "market" and content_rules.market_name_rule(tags):
        return True
    # Gare de TOURISME / PATRIMOINE (tram-musée, ligne préservée) : pas une gare de
    # transport réelle (V2-44 — cas « Middelplaat Haven (RTM) » du benchmark, tram
    # historique taggé railway=station).
    if category == "train_station" and (
            tags.get("usage") == "tourism"
            or tags.get("railway:historic")
            or tags.get("railway:preserved") == "yes"
            or tags.get("tourism") in {"attraction", "museum"}):
        return True
    # V2-47 — PROTECTION CIVILE / secours non policier classé « police » : les tags
    # `government=civil_protection`, `office=emergency`, un `emergency=*` non policier,
    # ou un nom explicite (Protección Civil, DIEM, Cruz Roja…) disqualifient.
    if category == "police":
        if (tags.get("government") in {"civil_protection", "emergency"}
                or tags.get("office") == "emergency"
                or (tags.get("emergency") and tags.get("emergency") != "police")
                or _CIVIL_PROTECTION_RE.search(tags.get("name") or "")
                or _CIVIL_PROTECTION_RE.search(tags.get("operator") or "")):
            return True
    # V2-47 — COURSIER / MESSAGERIE classé « poste » : exclu, SAUF un point relais
    # (`post_office=post_partner`) qu'on garde. Discriminateur : tag `office=courier`
    # (déjà couvert par l'exclusion `office` globale ci-dessus) ou nom de messagerie.
    if category == "post_office" and tags.get("post_office") != "post_partner":
        if (tags.get("post_office") == "courier"
                or tags.get("courier")
                or _COURIER_RE.search(tags.get("name") or "")):
            return True
    return False


# V2-87 — ce qu'une catégorie recouvre DÉPEND DU PAYS. En Suisse, le tabac s'achète au
# KIOSQUE (k kiosk, Naville, « Kiosque » de village) : OSM les tague `shop=kiosk`, sans
# `tobacco=yes` (relevé Nendaz, 06/10 : « k kiosk », « Kiosque », « Aux Arcanes »… tous
# sans l'étiquette). Le sélecteur mondial (kiosque + tabac=oui) les écartait tous, et le
# guide proposait des « tabacs » à 26-43 min. Ailleurs (Espagne…), un kiosque à journaux ne
# vend PAS de tabac : la règle reste par pays, dans une table — jamais globale.
# V2-88 : l'entrée CH (kiosque = tabac) est RETIRÉE — en Suisse la rubrique tabac n'existe
# plus du tout (`claude_enrich.tobacco_rubric_applies`), le kiosque n'a plus à y entrer. Le
# MÉCANISME reste : une règle de catégorie propre à un pays s'ajoute ici, jamais en global.
COUNTRY_EXTRA_TAGS: dict[str, dict[str, list[tuple[str, str]]]] = {}


def _extra_tags(category: str, country_code: str | None) -> list[tuple[str, str]]:
    return COUNTRY_EXTRA_TAGS.get((country_code or "").upper(), {}).get(category, [])


def _selectors_for(code: str, country_code: str | None = None) -> list[str]:
    """Sélecteurs Overpass d'une catégorie, plus ceux propres au pays (V2-87)."""
    sels = list(CATEGORY_SELECTORS[code])
    for k, v in _extra_tags(code, country_code):
        sel = f'"{k}"="{v}"'
        if sel not in sels:
            sels.append(sel)
    return sels


# V2-87 — un lieu que OSM dit FERMÉ ne s'affiche pas. OSM n'est pas toujours tenu à jour
# (Sweet spot, Conthey : aucune étiquette de fermeture, site éteint) mais quand l'étiquette
# EXISTE, l'ignorer est une faute : `opening_hours=closed|off`, `disused=yes`,
# `abandoned=yes`, `shop=vacant`, ou une date de fin (`end_date`, `closed:date`,
# `disused:date`) passée.
_CLOSED_FLAGS = ("disused", "abandoned", "closed")
_END_DATE_KEYS = ("end_date", "closed:date", "disused:date", "opening_date:end")


def is_closed(tags: dict, today: "datetime.date | None" = None) -> bool:
    """Vrai si les étiquettes OSM disent le lieu FERMÉ. PURE."""
    import datetime as _dtm   # noqa: PLC0415
    if (tags.get("opening_hours") or "").strip().lower() in ("closed", "off"):
        return True
    if any((tags.get(k) or "").strip().lower() == "yes" for k in _CLOSED_FLAGS):
        return True
    if tags.get("shop") == "vacant":
        return True
    today = today or _dtm.date.today()
    for k in _END_DATE_KEYS:
        v = (tags.get(k) or "").strip()
        m = re.match(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$", v)
        if m:
            end = _dtm.date(int(m.group(1)), int(m.group(2) or 12), int(m.group(3) or 28))
            if end <= today:
                return True
    return False


def category_matches(category: str, tags: dict, country_code: str | None = None) -> bool:
    """Vrai si les tags OSM correspondent réellement à la catégorie demandée.

    1. au moins un tag positif de la catégorie (y compris ceux PROPRES AU PAYS, V2-87) ;
    2. aucun tag disqualifiant ;
    3. cas particulier des aéroports (publics/IATA uniquement)."""
    positives = list(CATEGORY_TAGS.get(category, [])) + _extra_tags(category, country_code)
    # V2-77 : un tag positif simple OU une conjonction complète (kiosque + tabac=oui).
    combos = CATEGORY_TAG_COMBOS.get(category, [])
    if not (any(tags.get(k) == v for k, v in positives)
            or any(all(tags.get(k) == v for k, v in combo) for combo in combos)):
        return False
    if _is_disqualified(category, tags):
        return False
    if category == "airport" and not _is_public_airport(tags):
        return False
    # V2-89 — DÉPANNAGE / SPÉCIALISÉ : un même `shop=tobacco` relève de l'un ou de l'autre.
    licensed = (country_code or "").upper() in TOBACCO_LICENSED_COUNTRIES
    name = tags.get("name") or ""
    said = " ".join(tags.get(k) or "" for k in ("name", "description", "website",
                                                 "contact:website"))
    if category == "tobacco" and _SPECIALIST_RE.search(name) \
            and not _TOBACCONIST_RE.search(name):
        return False          # la cave à cigares n'est pas un dépannage → `tobacco_shop`
    if category == "tobacco_shop":
        if _CBD_RE.search(said):
            return False      # CBD/chanvre : ni dépannage ni boutique de tabac
        if licensed and tags.get("shop") == "tobacco" and not _SPECIALIST_RE.search(name):
            return False      # pays à monopole : l'estanco ordinaire reste le dépannage
    return True


def category_mismatch(category: str, tags: dict, country_code: str | None = None) -> str | None:
    """Règle qui écarte l'élément de la catégorie (V2-94b, pour le propriétaire), ou None
    s'il y correspond : `no_category_tag` (aucune étiquette positive), `disqualified`
    (étiquette disqualifiante), `airport_not_public` (aérodrome militaire),
    `airport_no_scheduled` (V2-96 : aéroport sans vols réguliers selon OurAirports),
    `specific_rule` (règle propre à la catégorie : tabac, CBD…)."""
    if category_matches(category, tags, country_code):
        return None
    positives = list(CATEGORY_TAGS.get(category, [])) + _extra_tags(category, country_code)
    combos = CATEGORY_TAG_COMBOS.get(category, [])
    if not (any(tags.get(k) == v for k, v in positives)
            or any(all(tags.get(k) == v for k, v in combo) for combo in combos)):
        return "no_category_tag"
    # V2-98 : règle NOMMÉE (« market_name_stall », « market_name_shop ») — elle remonte
    # telle quelle dans la demande `criteria` au propriétaire.
    named = content_rules.market_name_rule(tags) if category == "market" else None
    if named:
        return named
    if _is_disqualified(category, tags):
        return "disqualified"
    if category == "airport" and not _is_public_airport(tags):
        # V2-96 : militaire = « pas ouvert au public » ; sinon, pas de vols réguliers.
        return "airport_not_public" if _is_military(tags) else "airport_no_scheduled"
    return "specific_rule"


def _dedup_health_categories(results: dict[str, list[dict]]) -> None:
    """Un même établissement ne doit pas figurer à la fois en doctor et
    veterinary : on le retire de `doctor` (priorité au vétérinaire, plus
    spécifique). Comparaison par source_ref ET par nom."""
    docs, vets = results.get("doctor"), results.get("veterinary")
    if not docs or not vets:
        return
    vet_keys = {p["source_ref"] for p in vets} | {p["name"].lower() for p in vets}
    results["doctor"] = [
        p for p in docs
        if p["source_ref"] not in vet_keys and p["name"].lower() not in vet_keys
    ]


# ── V2-47 : réductions PAR catégorie (source & granularité OSM) ───────────────
#
# Correctifs que ni rayon ni plafond ne traitent : dédup des systèmes en RÉSEAU (une
# station de vélos en libre-service comptée N fois), dédup node/way (même lieu en deux
# éléments à noms imbriqués), dépriorisation des ATM crypto derrière les banques. Ces
# passes opèrent sur les POI encore porteurs de leurs `_tags`, AVANT `_finalize`.

_CRYPTO_ATM_RE = re.compile(r"bitcoin|crypto|shitcoin|bitbase|coinstar", re.IGNORECASE)
# Catégories où la dédup par OPÉRATEUR/réseau est SÛRE : un système de vélos en
# libre-service (MUyBICI ×8) doit se réduire à sa station la plus proche. On l'exclut
# des commerces (les succursales d'une CHAÎNE — Mercadona, Lidl — sont des lieux
# distincts utiles, jamais à fusionner).
_NETWORK_DEDUP_CATEGORIES = frozenset({"rental"})
_NETWORK_DEDUP_MIN = 3            # à partir de 3 occurrences d'un même réseau
_NODE_WAY_DIST_M = 50.0          # deux éléments du même lieu (node + way)


def _is_crypto_atm(tags: dict) -> bool:
    """Vrai pour un distributeur de CRYPTOMONNAIE (V2-47) : tag `currency:XBT=yes`
    (ou autre crypto) ou nom/opérateur évocateur (« Bitcoin ATM », « BitBase »)."""
    for k, v in tags.items():
        if k.startswith("currency:") and k not in ("currency:EUR",) and v == "yes":
            return True
    return bool(_CRYPTO_ATM_RE.search(tags.get("name") or "")
                or _CRYPTO_ATM_RE.search(tags.get("operator") or ""))


# Mots GÉNÉRIQUES d'un système en réseau (V2-50) : ignorés comme clé de groupement (ils
# ne distinguent pas un système d'un autre — « estación », « servicio », « alquiler »…).
_NETWORK_STOP = frozenset({
    "estacion", "estacions", "station", "stations", "servicio", "servei", "public",
    "publico", "publica", "parada", "point", "punto", "sistema", "system", "ute",
    "bici", "bicis", "bike", "bikes", "bicicleta", "bicicletas", "rental", "alquiler",
    "lloguer", "location", "rent", "coche", "coches", "cars", "electrico", "electrica",
    "municipal", "aparcamiento", "sarl",
})


def _distinctive_tokens(p: dict) -> set[str]:
    """Tokens DISTINCTIFS (≥ 4 lettres, non génériques, non numériques) du nom/opérateur —
    servent à rapprocher un même système écrit différemment (V2-50 : « MUyBICI: * » et
    « UTE MuyBici servicio público… » partagent « muybici »)."""
    toks: set[str] = set()
    t = p.get("_tags", {})
    for src in (t.get("network"), t.get("operator"), p.get("name")):
        for tok in _norm_name(src).split():
            if len(tok) >= 4 and not tok.isdigit() and tok not in _NETWORK_STOP:
                toks.add(tok)
    return toks


def _group_keys(p: dict) -> set[str]:
    """Clés candidates de groupement RÉSEAU d'un POI (V2-50, généralisé) : préfixe avant
    « : » (V2-47), opérateur/réseau entier, ET tokens distinctifs (tête de nom comprise,
    « BiciCampus * »). Un POI peut porter plusieurs clés ; le regroupement est glouton."""
    keys = set(_distinctive_tokens(p))
    t = p.get("_tags", {})
    op = (t.get("network") or t.get("operator") or "").strip()
    if op:
        keys.add(_norm_name(op).replace(" ", ""))
    name = p.get("name") or ""
    if ":" in name:
        pre = _norm_name(name.split(":", 1)[0]).replace(" ", "")
        if len(pre) >= 3:
            keys.add(pre)
    return keys


def _group_label(members: list[dict]) -> str:
    """Libellé propre d'un groupe réseau (V2-50) : dérivé du membre au nom le plus COURT
    (souvent le nom de système le plus net) — opérateur, sinon préfixe avant « : », sinon
    premier token du nom."""
    src = min(members, key=lambda p: len(p.get("name") or "~" * 99))
    t = src.get("_tags", {})
    op = (t.get("network") or t.get("operator") or "").strip()
    if op:
        return op
    name = (src.get("name") or "").strip()
    if ":" in name:
        return name.split(":", 1)[0].strip()
    return name.split()[0] if name.split() else name


def _dedup_by_operator(pois: list[dict]) -> tuple[list[dict], int]:
    """Réduit les systèmes en réseau (V2-47, GÉNÉRALISÉ V2-50) : ≥ `_NETWORK_DEDUP_MIN`
    POI partageant une clé de groupement (préfixe « : », opérateur, OU token distinctif de
    tête) → on ne garde que le PLUS PROCHE, renommé « X (station la plus proche) ».
    Regroupement GLOUTON (le plus grand groupe d'abord ; chaque POI assigné une fois) →
    « BiciCampus * » et « MUyBICI: * »/« UTE MuyBici… » sont enfin réduits. Ordre stable."""
    key_members: dict[str, list[int]] = {}
    for i, p in enumerate(pois):
        for k in _group_keys(p):
            key_members.setdefault(k, []).append(i)
    # Clés candidates à réduire, les plus grosses d'abord (assignation gloutonne).
    candidates = sorted((k for k, m in key_members.items() if len(m) >= _NETWORK_DEDUP_MIN),
                        key=lambda k: -len(key_members[k]))
    assigned: dict[int, str] = {}
    for k in candidates:
        members = [i for i in key_members[k] if i not in assigned]
        if len(members) >= _NETWORK_DEDUP_MIN:
            for i in members:
                assigned[i] = k
    if not assigned:
        return pois, 0
    groups: dict[str, list[int]] = {}
    for i, k in assigned.items():
        groups.setdefault(k, []).append(i)
    survivor: dict[str, int] = {
        k: min(idxs, key=lambda i: pois[i]["crow_m"]) for k, idxs in groups.items()}
    labels = {k: _group_label([pois[i] for i in idxs]) for k, idxs in groups.items()}
    out: list[dict] = []
    dropped = 0
    for i, p in enumerate(pois):
        k = assigned.get(i)
        if k is None:
            out.append(p)
        elif survivor[k] == i:
            # V2-51b : le suffixe « (station la plus proche) » SORT du nom (donnée) — on
            # stocke le nom NU + un marqueur `_nearest_of_network` en completion_meta ; le
            # guide rend le suffixe LOCALISÉ à l'affichage (plus de français figé en base).
            keep = dict(p)
            keep["name"] = labels[k]
            keep["completion_meta"] = dict(keep.get("completion_meta") or {},
                                           _nearest_of_network=True)
            out.append(keep)
        else:
            dropped += 1
    return out, dropped


def _nonempty(v) -> bool:
    return bool(v.strip()) if isinstance(v, str) else v is not None


def _completeness(p: dict) -> tuple[int, int]:
    """Score de complétude d'un POI (V2-47, dédup node/way) : nb de champs renseignés
    puis longueur du nom — le SURVIVANT est le plus complet (« Tintorería Greco » >
    « Greco »)."""
    fields = sum(1 for f in ("phone", "website", "opening_hours", "cuisine", "address")
                 if _nonempty(p.get(f)))
    return fields, len(p.get("name") or "")


def _name_nested(a: str, b: str) -> bool:
    """Vrai si le nom normalisé le plus court est un SOUS-ENSEMBLE de tokens de l'autre
    (« greco » ⊂ « tintoreria greco »). Jamais un simple chevauchement partiel."""
    ta, tb = set(_norm_name(a).split()), set(_norm_name(b).split())
    if not ta or not tb:
        return False
    return ta <= tb or tb <= ta


def _dedup_node_way(pois: list[dict]) -> tuple[list[dict], int]:
    """Dédup node/way (V2-47) : deux POI à < 50 m dont l'un des noms est imbriqué dans
    l'autre → garder le plus COMPLET. Renvoie (liste, n_retirés). Ordre stable (le
    survivant garde la place du premier rencontré)."""
    keep: list[dict] = []
    dropped = 0
    for p in pois:
        dup_idx = None
        for i, s in enumerate(keep):
            if (haversine_m(p["lat"], p["lon"], s["lat"], s["lon"]) <= _NODE_WAY_DIST_M
                    and _name_nested(p.get("name") or "", s.get("name") or "")):
                dup_idx = i
                break
        if dup_idx is None:
            keep.append(p)
        else:
            dropped += 1
            if _completeness(p) > _completeness(keep[dup_idx]):
                keep[dup_idx] = p     # remplace en place par le plus complet
    return keep, dropped


def _reduce_category(code: str, pois: list[dict]) -> tuple[list[dict], int]:
    """Applique les réductions V2-47 propres à une catégorie (avant `_finalize`).
    Renvoie (liste réduite, n_retirés). Ordre : réseau (rental) → node/way → priorité
    crypto (atm). Les POI conservent leurs `_tags` (l'appelant finalise ensuite)."""
    dropped = 0
    if code in _NETWORK_DEDUP_CATEGORIES:
        pois, n = _dedup_by_operator(pois)
        dropped += n
    pois, n = _dedup_node_way(pois)
    dropped += n
    if code == "atm":
        for p in pois:               # crypto DÉPRIORISÉ (pas exclu) derrière les banques
            if _is_crypto_atm(p.get("_tags", {})):
                p["_priority"] = 1
    return pois, dropped


# ── Requête et parsing ───────────────────────────────────────────────────────

def _bucket_timeout(bucket_m: int) -> int:
    """Timeout Overpass adapté au rayon (M-18) : le palier aéroport (≥ 50 km,
    typiquement 100 km) est bien plus lourd → timeout dédié plus long."""
    return (settings.overpass_timeout_far_s
            if bucket_m >= settings.overpass_far_bucket_m
            else settings.overpass_timeout_s)


def _build_query(selectors: list[str], lat: float, lon: float, radius_m: int,
                 timeout_s: int | None = None) -> str:
    clauses = "".join(
        f'nwr[{sel}](around:{radius_m},{lat},{lon});' for sel in selectors
    )
    return (
        f"[out:json][timeout:{timeout_s or settings.overpass_timeout_s}];"
        f"({clauses});out center tags;"
    )


def _post_overpass(client: httpx.Client, query: str,
                   timeout_s: int | None = None, *, raw: bool = False,
                   accept: "Callable[[dict], str | None] | None" = None,
                   policy: RetryPolicy | None = None,
                   sleep: "Callable[[float], None] | None" = None):
    """POST vers Overpass avec bascule sur les miroirs ET backoff sur 406/429.

    **Correctif OPS-4 (12/08).** Reproduit : la MÊME requête (celle que ce code
    construit) reçoit par intermittence un **406 Not Acceptable** d'overpass-api.de
    — corps = page Apache générique (`Server: Apache`, `text/html`), pas un message
    Overpass. A/B décisif : `Accept: application/json` → ~8/15 en 406 ;
    `Accept: */*` → **0/15**. Cause : la négociation de contenu Apache
    (mod_negotiation) de l'endpoint interpreter n'offre aucune variante
    `application/json` → 406. Le format de sortie est décidé par `[out:json]` DANS
    la requête, jamais par l'en-tête HTTP `Accept` → on envoie `*/*`.

    En plus : on essaie l'URL principale puis chaque miroir ; sur un statut
    **transitoire** (`_RETRYABLE_STATUS`, dont 406/429/503/504) on journalise le
    CORPS COMPLET (il explique parfois le refus), on passe au miroir suivant, puis on
    RÉESSAIE la liste avec un backoff croissant. Un 4xx non transitoire (400 :
    requête invalide) lève tout de suite. `timeout_s` (M-18) surcharge le timeout HTTP
    (palier aéroport). L'exception levée reste COURTE pour `steps` (corps déjà logué).

    **V2-93b.** Serveur : `current_server()` — avec une clé, `OVERPASS_URL` SEUL, clé
    dans l'en-tête `X-API-Key` (jamais dans l'URL). `Retry-After` (429/503) attendu
    avant la passe suivante, plafonné. 401/403 → `OverpassAuthError`, `429
    quota_exceeded` → `OverpassQuotaExceeded` : AUCUNE nouvelle tentative. `policy`
    (défaut `interactive_policy()`) règle passes et attentes ; `sleep` est injectable.
    Tout ce qui sort (journal, exception) est MASQUÉ (`scrub`)."""
    global request_count, last_osm_base
    srv = current_server()
    pol = policy or interactive_policy()
    sleep = sleep or _sleep
    headers = {"User-Agent": settings.user_agent, "Accept": "*/*"}
    if srv.api_key:
        headers["X-API-Key"] = srv.api_key
    post_kwargs: dict = {}
    if timeout_s is not None:
        post_kwargs["timeout"] = timeout_s + 5  # marge au-dessus du [timeout:] serveur
    last_error: Exception | None = None
    probe = _probe.get()
    for attempt in range(1, pol.attempts + 1):
        retry_after: float | None = None
        for url in srv.urls:
            shown = mask_url(url)
            if probe is not None and probe.budget is not None \
                    and probe.sent >= probe.budget:
                probe.exhausted = True       # V2-93c : plafond tenu AVANT l'envoi
                raise OverpassBudgetExhausted(url, probe.budget)
            try:
                request_count += 1
                if probe is not None:
                    probe.sent += 1
                resp = client.post(url, data={"data": query}, headers=headers, **post_kwargs)
            except httpx.HTTPError as exc:
                detail = scrub(f"{type(exc).__name__}: {exc}")
                last_error = OverpassNetworkError(url, detail)
                _notify(query, url, 0, error=detail)
                log.warning("Overpass %s : erreur réseau (essai %d) : %s",
                            shown, attempt, detail)
                continue  # miroir suivant
            if resp.status_code == 200:
                data = resp.json()
                last_osm_base = ((data.get("osm3s") or {}).get("timestamp_osm_base")
                                 if isinstance(data, dict) else None)
                _notify(query, url, 200, data=data)
                # `accept` (V2-93) : refus d'une réponse 200 inutilisable (miroir aux
                # données périmées, erreur d'exécution) → traité comme transitoire :
                # miroir suivant, puis nouvelle passe.
                refusal = accept(data) if accept else None
                if refusal:
                    last_error = OverpassError(url, 200, refusal)
                    log.warning("Overpass %s : réponse refusée (essai %d) : %s",
                                shown, attempt, scrub(refusal))
                    continue
                # `raw` (V2-93) : le document entier (métadonnées `osm3s`, `remark`).
                return data if raw else data.get("elements", [])
            body = scrub((resp.text or "").strip())
            _notify(query, url, resp.status_code, error=body[:500])
            # Journal COMPLET côté logs (le corps explique le refus) ; tronqué
            # PROPREMENT côté `steps` par l'appelant via `str(OverpassError)`.
            log.warning("Overpass %s : HTTP %d (essai %d) — corps :\n%s",
                        shown, resp.status_code, attempt, body[:2000])
            account = _account_error(url, resp, body, bool(srv.api_key))
            if account is not None:
                raise account   # clé, formule, quota : réessayer ne changerait rien
            last_error = OverpassError(url, resp.status_code, body)
            if resp.status_code not in _RETRYABLE_STATUS:
                raise last_error  # 400… : insister sur les miroirs ne sert à rien
            if resp.status_code in (429, 503):
                ra = _retry_after(resp)
                if ra is not None:
                    retry_after = ra if retry_after is None else max(retry_after, ra)
        if attempt < pol.attempts:
            wait = pol.wait(attempt, retry_after)
            if wait > 0:
                log.info("Overpass : nouvelle tentative dans %.0f s (essai %d/%d)",
                         wait, attempt + 1, pol.attempts)
            sleep(wait)
    raise last_error or RuntimeError("Aucun serveur Overpass joignable")


# ── Revérification par identifiant (V2-93) ───────────────────────────────────

_REF_RE = re.compile(r"^(node|way|relation)/(\d+)$")


def _build_ids_query(refs: list[str], timeout_s: int) -> str:
    """Requête par identifiants : `node(id:1,2);way(id:3);…;out center tags;`."""
    by_type: dict[str, list[str]] = {}
    for r in refs:
        m = _REF_RE.match(r)
        if m:
            by_type.setdefault(m.group(1), []).append(m.group(2))
    clauses = "".join(f"{t}(id:{','.join(ids)});" for t, ids in by_type.items())
    return f"[out:json][timeout:{timeout_s}];({clauses});out center tags;"


def _source_entry(el: dict) -> dict:
    """État et champs reportables d'un élément, normalisés EXACTEMENT comme à la
    moisson (`_element_to_poi`). Un élément sans nom ou sans position reste un
    élément existant : on le normalise avec des valeurs de remplissage."""
    tags = el.get("tags") or {}
    probe = dict(el)
    if not tags.get("name"):
        probe["tags"] = {**tags, "name": "_"}
    if probe.get("lat") is None and not (probe.get("center") or {}).get("lat"):
        probe["lat"], probe["lon"] = 0.0, 0.0
    p = _element_to_poi(probe, 0.0, 0.0) or {}
    return {"state": "closed" if is_closed(tags) else "ok",
            "phone": p.get("phone"), "website": p.get("website"),
            "opening_hours": p.get("opening_hours")}


def _refresh_refusal(data: dict, now: "datetime.datetime | None" = None) -> str | None:
    """Motif de refus d'une réponse 200 pour la revérification, ou None si utilisable.

    - erreur d'exécution (`remark`) : le résultat est PARTIEL ;
    - données du miroir plus vieilles que `refresh_max_source_lag_hours` (ou date
      illisible) : un miroir périmé fait passer un lieu récent pour disparu et un lieu
      supprimé pour présent (constaté le 22/11/2026 : une réponse sans un nœud créé le
      30/06 mais avec un nœud supprimé le 04/08)."""
    import datetime as _dtm   # noqa: PLC0415
    remark = (data.get("remark") or "").strip()
    if remark and ("error" in remark.lower() or "timed out" in remark.lower()):
        return f"résultat partiel ({_short(remark, 80)})"
    stamp = (data.get("osm3s") or {}).get("timestamp_osm_base") or ""
    try:
        base = _dtm.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return "date des données du miroir illisible"
    now = now or _dtm.datetime.now(_dtm.timezone.utc)
    lag_h = (now - base).total_seconds() / 3600
    if lag_h > settings.refresh_max_source_lag_hours:
        return f"données du miroir périmées ({stamp}, {lag_h:.0f} h de retard)"
    return None


def fetch_elements_by_refs(refs: list[str], *, client: httpx.Client | None = None,
                           batch_size: int | None = None,
                           policy: RetryPolicy | None = None,
                           sleep: "Callable[[float], None] | None" = None
                           ) -> dict[str, dict]:
    """Éléments OSM BRUTS (étiquettes `tags`, position `lat`/`lon` ou `center`) par
    identifiant, par paquets de `batch_size`. Un identifiant ABSENT du résultat n'existe
    plus. Mêmes garanties que `fetch_by_refs` (réponse douteuse refusée, LÈVE si un
    paquet échoue partout). Sert la revérification et la recette (V2-93c)."""
    valid = [r for r in dict.fromkeys(refs) if _REF_RE.match(r or "")]
    sleep = sleep or _sleep
    size = max(1, batch_size or settings.refresh_batch_size)
    own = client is None
    client = client or httpx.Client(timeout=settings.overpass_timeout_s + 10)
    out: dict[str, dict] = {}
    try:
        for i in range(0, len(valid), size):
            chunk = valid[i:i + size]
            if i:
                sleep(settings.politeness_delay_s)   # politesse entre paquets
            timeout_s = settings.refresh_overpass_timeout_s
            data = _post_overpass(client, _build_ids_query(chunk, timeout_s),
                                  timeout_s=timeout_s, raw=True,
                                  accept=_refresh_refusal, policy=policy, sleep=sleep)
            wanted = set(chunk)
            for el in data.get("elements", []):
                ref = f'{el.get("type")}/{el.get("id")}'
                if ref in wanted:
                    out[ref] = el
    finally:
        if own:
            client.close()
    return out


def fetch_by_refs(refs: list[str], *, client: httpx.Client | None = None,
                  batch_size: int | None = None, policy: RetryPolicy | None = None,
                  sleep: "Callable[[float], None] | None" = None,
                  with_tags: bool = False) -> dict[str, dict]:
    """Interroge Overpass PAR IDENTIFIANT (`node/123`, `way/45`, `relation/6`), par
    paquets de `batch_size` (défaut `settings.refresh_batch_size`). Renvoie, par
    `source_ref` demandé : `{state, phone, website, opening_hours}` avec `state` =
    `ok` | `closed` (`is_closed`) | `missing` (l'élément n'existe plus).

    Réutilise `_post_overpass` (miroirs, backoff). Une réponse 200 inutilisable
    (`_refresh_refusal` : résultat partiel, miroir périmé) est refusée et le miroir
    suivant interrogé. LÈVE si un paquet échoue partout : jamais de « disparu » sur une
    réponse douteuse. Un `source_ref` de forme inconnue est ignoré (absent du
    résultat). `policy` / `sleep` : transmis à `_post_overpass` (la revérification
    passe `refresh_policy()`, V2-93b).

    `with_tags` (V2-94) : chaque entrée porte aussi `tags` (étiquettes brutes de
    l'élément, `None` s'il a disparu) — sert la détection de la requalification."""
    valid = [r for r in dict.fromkeys(refs) if _REF_RE.match(r or "")]
    elements = fetch_elements_by_refs(valid, client=client, batch_size=batch_size,
                                      policy=policy, sleep=sleep)
    out: dict[str, dict] = {}
    for ref in valid:
        el = elements.get(ref)
        entry = (_source_entry(el) if el is not None
                 else {"state": "missing", "phone": None, "website": None,
                       "opening_hours": None})
        if with_tags:
            entry["tags"] = (el.get("tags") or {}) if el is not None else None
        out[ref] = entry
    return out


def fetch_around(selectors: list[str], lat: float, lon: float, radius_m: int, *,
                 client: httpx.Client | None = None, policy: RetryPolicy | None = None,
                 sleep: "Callable[[float], None] | None" = None) -> list[dict]:
    """Éléments BRUTS (`type`, `id`, `tags`, position) portant l'un des `selectors`
    dans un rayon autour d'un point — recherche d'un remplaçant (V2-94). Même requête
    que la moisson (`_build_query`), mêmes garanties que la revérification : une
    réponse douteuse (miroir périmé, résultat partiel) est refusée — sans quoi un
    miroir en retard rendrait l'élément d'origine comme son propre « remplaçant »."""
    if not selectors:
        return []
    own = client is None
    client = client or httpx.Client(timeout=settings.overpass_timeout_s + 10)
    timeout_s = settings.refresh_overpass_timeout_s
    try:
        data = _post_overpass(client, _build_query(selectors, lat, lon, radius_m, timeout_s),
                              timeout_s=timeout_s, raw=True, accept=_refresh_refusal,
                              policy=policy, sleep=sleep)
    finally:
        if own:
            client.close()
    return list(data.get("elements") or [])


# Nom local pour montrer au chauffeur (V2-66) : langue « du pays » (tag `name:<lang>`)
# des principaux pays à écriture NON latine. Sert à retrouver le nom en écriture
# d'origine quand le nom affiché (OSM `name`) est en latin. Les pays latins n'y
# figurent pas : leur nom local == nom affiché → rien ne s'affiche (aucune régression).
_COUNTRY_LANG = {
    "JP": "ja", "CN": "zh", "TW": "zh", "HK": "zh", "MO": "zh", "KR": "ko",
    "TH": "th", "LA": "lo", "KH": "km", "MM": "my", "LK": "si", "BD": "bn",
    "NP": "ne", "IN": "hi", "PK": "ur", "IR": "fa", "AF": "fa",
    "RU": "ru", "UA": "uk", "BY": "be", "BG": "bg", "MK": "mk", "RS": "sr",
    "GR": "el", "GE": "ka", "AM": "hy", "IL": "he",
    "SA": "ar", "AE": "ar", "EG": "ar", "QA": "ar", "KW": "ar", "BH": "ar",
    "OM": "ar", "JO": "ar", "LB": "ar", "IQ": "ar", "SY": "ar", "MA": "ar",
    "TN": "ar", "DZ": "ar", "LY": "ar", "YE": "ar",
    "KZ": "kk", "KG": "ky", "TJ": "tg", "MN": "mn",
}


def country_language(country_code: str | None) -> str | None:
    """Code de langue « du pays » (tag OSM `name:<lang>`) pour retrouver le nom local
    en écriture non latine (V2-66). None pour un pays à écriture latine (ou inconnu) :
    rien n'est capté, aucune régression."""
    return _COUNTRY_LANG.get((country_code or "").strip().upper())


def _is_non_latin(s: str) -> bool:
    """Vrai si `s` porte au moins une lettre hors écriture LATINE (CJK, cyrillique,
    arabe, thaï…). Sert à ne montrer le nom local que là où il apporte quelque chose :
    une écriture non latine que le voyageur ne peut ni lire ni retaper (V2-66)."""
    for ch in s:
        if ch.isalpha():
            try:
                if "LATIN" not in unicodedata.name(ch):
                    return True
            except ValueError:
                return True   # caractère sans nom Unicode → non latin
    return False


def _script_of(s: str) -> str | None:
    """Étiquette courte de l'écriture d'une chaîne non latine (« cjk », « cyrillic »,
    « arabic »…), déduite du premier caractère non latin. Métadonnée indicative."""
    for ch in s:
        if ch.isalpha():
            try:
                nm = unicodedata.name(ch)
            except ValueError:
                continue
            if "LATIN" in nm:
                continue
            head = nm.split()[0]
            return "cjk" if head == "CJK" else head.lower()
    return None


def _lang_script_ok(value: str, country_lang: str | None) -> bool:
    """V2-98 : `value` est écrit dans l'écriture de la langue du pays (`ja` → kanji/kana,
    jamais du cyrillique). Faux dans un pays d'écriture latine (`country_lang` None)."""
    allowed = content_rules._LANG_SCRIPTS.get(country_lang or "")
    found = content_rules.scripts_of(value)
    return bool(allowed) and bool(found) and found <= allowed


def _pick_non_latin(tags: dict, disp: str, country_lang: str | None) -> str | None:
    """Meilleure variante de nom en écriture NON latine qui DIFFÈRE du nom affiché
    (V2-66). Priorité à la langue du pays (`name:ja`…), puis toute autre `name:*` —
    V2-98 : TOUJOURS dans l'écriture de la langue du pays (au Japon, jamais un
    `name:ru`), et jamais rien dans un pays d'écriture latine (`country_lang` None :
    l'Espagne retenait « Музей моря и соли »)."""
    if not country_lang:
        return None
    keys: list[str] = [f"name:{country_lang}"]
    keys += sorted(k for k in tags if k.startswith("name:") and k not in keys)
    for k in keys:
        v = (tags.get(k) or "").strip()
        if v and v != disp and _is_non_latin(v) and _lang_script_ok(v, country_lang):
            return v
    return None


def _pick_latin(tags: dict, disp: str) -> str | None:
    """Meilleur nom LATIN, lisible par le voyageur (V2-68 pièce 5), quand le nom
    affiché est en écriture non latine. Priorité : `int_name`, `name:en`, puis les
    romanisations explicites (`name:<x>-Latn`), puis toute autre `name:*` latine.
    None si aucun nom latin n'existe (le local restera seul en tête)."""
    ordered: list[str] = ["int_name", "name:en"]
    latn = sorted(k for k in tags if k.startswith("name:") and k.endswith("-Latn"))
    other = sorted(k for k in tags
                   if k.startswith("name:") and k not in latn and k != "name:en")
    for k in ordered + latn + other:
        v = (tags.get(k) or "").strip()
        if v and v != disp and not _is_non_latin(v):
            return v
    return None


def local_meta_from(display: str, local: str | None,
                    country_code: str | None = None) -> dict:
    """Fragment `completion_meta` {`_name_local`, `_name_script`} pour un nom LOCAL fourni
    HORS OSM (pick éditorial issu de la recherche web, V2-66b cas (a)). On ne retient que
    ce qui apporte quelque chose : un nom local en écriture NON latine, différent du nom
    affiché. Sinon `{}` (aucune régression en pays latin). Miroir de `_local_name_meta`.

    V2-98 : seulement dans un pays d'écriture non latine, et dans SON écriture
    (`content_rules.local_name_allowed`) — pays inconnu ⇒ rien."""
    loc = (local or "").strip()
    if not loc or loc == (display or "").strip() or not _is_non_latin(loc):
        return {}
    if not content_rules.local_name_allowed(loc, country_code):
        return {}
    meta = {"_name_local": loc}
    script = _script_of(loc)
    if script:
        meta["_name_script"] = script
    return meta


def _local_name_meta(tags: dict, disp: str, country_lang: str | None) -> dict:
    """Noms/adresse en écriture d'origine, pour le voyageur (V2-66 + V2-68 pièce 5).

    Renvoie un fragment de `completion_meta` — vide dans un pays latin (aucune
    régression). Deux cas, selon l'écriture du nom AFFICHÉ (OSM `name`) :

    · nom affiché LATIN (« Sensō-ji ») → `_name_local` = variante non latine (« 浅草寺 »)
      montrée EN SECOND, copiable (V2-66) ;
    · nom affiché NON LATIN (« みんなのぱんや ») → `_name_latin` = nom latin lisible mis
      EN TÊTE (V2-68 p5) et `_name_local` = l'original, montré en second (copiable /
      prononçable V2-67). Sans nom latin disponible, l'original reste seul en tête
      (aucun fragment). Le champ `name` n'est JAMAIS touché."""
    meta: dict = {}
    if _is_non_latin(disp):
        latin = _pick_latin(tags, disp)
        if latin:                       # nom latin lisible → il passe en tête
            meta["_name_latin"] = latin
            # V2-98 : l'original n'est retenu comme nom LOCAL que dans l'écriture du pays.
            if _lang_script_ok(disp, country_lang):
                meta["_name_local"] = disp
                meta["_name_script"] = _script_of(disp) or ""
    else:
        local = _pick_non_latin(tags, disp, country_lang)
        if local:
            meta["_name_local"] = local
            meta["_name_script"] = _script_of(local) or ""
    # Adresse locale (le chauffeur la lit vraiment) : `addr:full` en écriture d'origine.
    addr_full = (tags.get("addr:full") or "").strip()
    if addr_full and _is_non_latin(addr_full):
        meta["_addr_local"] = addr_full
    return {k: v for k, v in meta.items() if v}   # jamais un `_name_script` vide


def _element_to_poi(el: dict, lat0: float, lon0: float,
                    country_lang: str | None = None,
                    country_code: str | None = None) -> dict | None:
    """Transforme un élément Overpass en POI. Conserve les tags (`_tags`) pour la
    re-ventilation par catégorie ; ils sont retirés par `_finalize`.

    `country_lang` (V2-66) : langue du pays → capture le nom/adresse LOCAUX (écriture
    d'origine) dans `completion_meta`, sans toucher au champ `name`."""
    tags = el.get("tags", {})
    name = tags.get("name")
    if not name:
        return None  # un POI sans nom n'a pas d'intérêt dans le guide
    lat = el.get("lat") or el.get("center", {}).get("lat")
    lon = el.get("lon") or el.get("center", {}).get("lon")
    if lat is None or lon is None:
        return None
    addr = ", ".join(filter(None, [
        " ".join(filter(None, [tags.get("addr:housenumber"), tags.get("addr:street")])),
        tags.get("addr:city"),
    ])) or None
    poi = {
        "name": name,
        "lat": float(lat),
        "lon": float(lon),
        "address": addr,
        # Localité RÉELLE du POI (V2-37) : passée telle quelle au prompt de description
        # (ne JAMAIS supposer la commune du logement). En mémoire seulement, non stockée.
        "locality": (tags.get("addr:city") or "").strip() or None,
        "phone": tags.get("phone") or tags.get("contact:phone"),
        "website": tags.get("website") or tags.get("contact:website"),
        "opening_hours": tags.get("opening_hours"),
        "cuisine": _norm_cuisine(tags.get("cuisine")),  # M-16 : type de cuisine
        "subtype": _norm_subtype(tags),                 # V2-71 : sport/type de lieu de loisir
        "source": "osm",
        "source_ref": f'{el.get("type", "node")}/{el.get("id")}',
        "crow_m": haversine_m(lat0, lon0, float(lat), float(lon)),
        "_tags": tags,
    }
    # V2-93 : ce que OSM dit LUI-MÊME des trois champs reportables, avant tout
    # comblement (Overture, mémoire éditoriale, fusion de doublons) — en mémoire, jamais
    # stocké ; `locks.source_values_of` le lit à l'upsert d'une fiche retenue.
    # V2-98b : le téléphone n'est PAS jugé ici — la catégorie (urgence/santé jamais
    # filtrée) n'est connue qu'après la ventilation. `db.upsert_pois` (écriture) et
    # `locks.plan_refresh` (revérification) appliquent `content_rules.plausible_phone`.
    poi["source_values"] = {f: poi[f] for f in ("phone", "website", "opening_hours")}
    # Nom/adresse locaux (V2-66) + accès (V2-71b) : stockés en completion_meta.
    meta = dict(_local_name_meta(tags, name, country_lang))
    acc = _access_from(tags)
    if acc:
        meta["_access"] = acc
    # V2-89 : OSM dit explicitement que le commerce VEND DU TABAC (`tobacco=yes|retail`) —
    # source SÛRE de la puce « vend du tabac » (pays sans rubrique tabac dédiée).
    if (tags.get("tobacco") or "").strip().lower() in ("yes", "retail", "only"):
        meta["_sells_tobacco"] = True
    if meta:
        poi["completion_meta"] = meta
    return poi


def _norm_cuisine(raw: str | None) -> str | None:
    """Normalise le tag OSM `cuisine` (M-16 + validation de forme V2-35).

    Le tag OSM est multi-valué par `;` (`italian;pizza`) — on ne garde que le PREMIER
    terme, en minuscules. **Validation de forme (V2-35)** : un tag de cuisine fait 1 à
    3 mots, jamais une phrase — un mappeur OSM écrit parfois de la prose (« Modern,
    international cuisine and mixology », séparée par des virgules, pas par `;`). Au-delà
    de 3 mots → tag IGNORÉ (renvoie None) et NON tronqué : couper « Modern, … » à
    « modern » inventerait un tag que le lieu ne revendique pas. Renvoie None si vide."""
    if not raw:
        return None
    first = raw.split(";")[0].strip().lower()   # séparateur OSM standard : `;`
    if not first or len(first.split()) > 3:
        return None
    return first


# Types de lieu de LOISIR (tag OSM `leisure`) retenus comme sous-type quand aucun
# tag `sport` n'est présent (V2-71). Exclut le générique `park` (pas un sous-type utile).
_SUBTYPE_LEISURE = frozenset({
    "sports_centre", "pitch", "swimming_pool", "stadium", "fitness_centre",
    "fitness_station", "water_park", "track", "golf_course", "playground",
    "horse_riding", "climbing", "beach_resort", "ice_rink", "marina",
})


# Sous-type déductible du NOM (V2-71b) quand le tag est générique/absent : « Skate Parc »
# → skateboard, « Stade … » → stadium. Mots-clés multilingues, matés en sous-chaîne.
_NAME_SPORT_HINTS = (
    ("skate", "skateboard"), ("tennis", "tennis"), ("padel", "padel"), ("pádel", "padel"),
    ("piscin", "swimming_pool"), ("pool", "swimming_pool"), ("aquati", "swimming_pool"),
    ("stade", "stadium"), ("stadium", "stadium"), ("estadio", "stadium"),
    ("golf", "golf"), ("boulodrome", "boules"), ("petanque", "boules"), ("pétanque", "boules"),
    ("bowl", "bowling"), ("patinoire", "ice_rink"),
)
# Sous-types trop GÉNÉRIQUES : le nom, s'il nomme le sport, est plus parlant (V2-71b).
_GENERIC_SUBTYPES = frozenset({None, "sports_centre", "pitch", "multi", "track"})

_ACCESS_PUBLIC = frozenset({"yes", "permissive", "public", "designated"})
_ACCESS_PRIVATE = frozenset({"private", "no", "members", "customers", "permit"})


# V2-77 — la CHICHA se dit de plusieurs façons dans OSM et aucune n'est un « sport » :
# `cuisine=shisha` (le plus courant), `smoking=shisha`, `amenity=hookah_lounge`, et le
# tag dédié `shisha=yes`. Elle n'a pas de catégorie propre (trop de niche pour encombrer
# le sommaire) : elle devient une PUCE sur le bar/café, motif `subtype` (V2-71) — pas
# `cuisine`, qui répond à « qu'est-ce qu'on y mange » et n'est rendue que pour les
# restaurants. Le nom est le dernier recours (« Shisha Lounge », « Chicha Bar »).
_SHISHA_VALUES = frozenset({"shisha", "hookah", "narghile", "nargile"})
_SHISHA_NAME_RE = re.compile(r"\b(shisha|chicha|hookah|narguil|narghil)", re.IGNORECASE)


def _shisha_is_exclusive(tags: dict) -> bool:
    """La chicha est-elle CE QU'EST le lieu, ou l'une de ses offres ? (V2-77c)

    PUR (→ catégorie `shisha`) : le tag dédié `amenity=hookah_lounge`, ou une `cuisine`/
    `smoking` qui ne dit QUE la chicha, ou un nom qui l'annonce sans autre promesse.
    MIXTE (→ reste un `bar`, avec sa puce) : `cuisine=cocktail;shisha` — un cocktail bar
    qui propose aussi la chicha n'est pas un bar à chicha, et le voyageur qui cherche l'un
    ne cherche pas l'autre. PUR."""
    if tags.get("amenity") == "hookah_lounge":
        return True
    for key in ("cuisine", "smoking"):
        vals = {v.strip().lower() for v in (tags.get(key) or "").split(";") if v.strip()}
        if vals and vals <= _SHISHA_VALUES:
            return True                        # la chicha, et RIEN d'autre
        if vals & _SHISHA_VALUES:
            return False                       # annoncée parmi d'autres → mixte
    # Le NOM ne fait PAS sortir de « bar » : aucune requête Overpass ne sait retrouver un
    # lieu par son nom, si bien qu'un « Shisha Lounge » sans tag disparaîtrait du guide
    # (rejeté de `bar`, jamais moissonné en `shisha`). Il reste donc un bar — avec sa puce.
    return False


def _shisha_suspended() -> bool:
    """Vrai tant que la rubrique chicha est suspendue (V2-96, réglage à 0)."""
    return not settings.shisha_enabled


def _shisha_mixed_by_tags(tags: dict) -> bool:
    """Bar qui PROPOSE la chicha parmi d'autres offres, d'après ses tags
    (`cuisine=cocktail;shisha`, `shisha=yes` sans autre indice). PUR."""
    for key in ("cuisine", "smoking"):
        vals = {v.strip().lower() for v in (tags.get(key) or "").split(";") if v.strip()}
        if vals & _SHISHA_VALUES and vals - _SHISHA_VALUES:
            return True
    return tags.get("shisha") == "yes" and not _SHISHA_NAME_RE.search(tags.get("name") or "")


def _is_shisha(tags: dict) -> bool:
    """Vrai si les tags OSM disent la chicha (V2-77). PUR."""
    if tags.get("amenity") == "hookah_lounge" or tags.get("shisha") == "yes":
        return True
    for key in ("cuisine", "smoking"):
        vals = {v.strip().lower() for v in (tags.get(key) or "").split(";")}
        if vals & _SHISHA_VALUES:
            return True
    return bool(_SHISHA_NAME_RE.search(tags.get("name") or ""))


def _norm_subtype(tags: dict) -> str | None:
    """Sous-type d'un lieu de SPORT/LOISIR (V2-71) : discipline OSM `sport` (soccer,
    tennis, swimming, padel…) en priorité, sinon type de lieu `leisure` connu
    (sports_centre, pitch, swimming_pool, stadium…). Multi-valué `;` → premier terme,
    minuscules ; forme bornée (≤ 3 mots) comme la cuisine. None si rien d'utile.

    V2-71b : si le sous-type est générique/absent mais que le NOM nomme le sport
    (« Skate Parc », « Stade … »), la puce la plus PRÉCISE l'emporte.

    V2-77 : la CHICHA prime — c'est la caractéristique qu'on cherche sur un bar, et
    aucun sous-type sportif ne la concurrence sur ce type de lieu."""
    if _is_shisha(tags):
        return "shisha"
    # V2-77b : sous-type du TABAC. Aucun tag OSM ne distingue le bureau de tabac LICENCIÉ
    # (estanco : timbres, tickets, recharges) d'une cave à cigares touristique — seul le
    # NOM parle, et encore : « Radikas » ne dit rien. On n'étiquette donc QUE ce qui est
    # lisible, et la passe web V2-77b confirme/promeut ensuite les vrais estancos.
    if tags.get("shop") == "e-cigarette":
        return "vape"                       # V2-89 : boutique spécialisée, rangée en dernier
    if tags.get("shop") == "tobacco":
        name = tags.get("name") or ""
        if _TOBACCONIST_RE.search(name):
            return "estanco"
        if _CIGAR_RE.search(name):
            return "cigar"
        return None
    sp = (tags.get("sport") or "").split(";")[0].strip().lower()
    base = sp if (sp and len(sp.split()) <= 3) else None
    if base is None:
        lz = (tags.get("leisure") or "").strip().lower()
        if lz in _SUBTYPE_LEISURE:
            base = lz
    if base in _GENERIC_SUBTYPES:
        low = (tags.get("name") or "").lower()
        for kw, canon in _NAME_SPORT_HINTS:
            if kw in low:
                return canon
    return base


def _access_from(tags: dict) -> str | None:
    """Accès d'un lieu (V2-71b) déduit du tag OSM `access` : « public » (accès libre) /
    « private » (réservé) / None. Sert au repli factuel des équipements sportifs — jamais
    une invention, seulement ce que la donnée porte."""
    a = (tags.get("access") or "").strip().lower()
    if a in _ACCESS_PUBLIC:
        return "public"
    if a in _ACCESS_PRIVATE:
        return "private"
    return None


def _sort_key(p: dict) -> tuple[int, int]:
    """Tri par (PRIORITÉ, distance) — `_priority` (défaut 0) déprioriser sans exclure
    (V2-47 : ATM crypto derrière les banques). 0 = normal, 1 = relégué."""
    return (p.get("_priority", 0), p["crow_m"])


def _dedup_sort(pois: list[dict]) -> list[dict]:
    """Dédoublonne (même nom à < 100 m) et trie par (priorité, distance). Ne plafonne
    PAS et ne retire PAS les tags — base commune de `_finalize` et `_select_adaptive`."""
    seen: dict[str, dict] = {}
    for p in sorted(pois, key=_sort_key):
        key = p["name"].lower()
        if key not in seen or p["crow_m"] < seen[key]["crow_m"] - 100:
            seen.setdefault(key, p)
    return sorted(seen.values(), key=_sort_key)


def _strip_tags(pois: list[dict]) -> list[dict]:
    """Retire les champs internes (`_tags`, `_priority`…) — copies propres prêtes pour
    l'upsert. Tout ce qui commence par « _ » est interne (jamais stocké)."""
    return [{k: v for k, v in p.items() if not k.startswith("_")} for p in pois]


def _finalize(pois: list[dict], limit: int) -> list[dict]:
    """Dédoublonne, trie par distance, plafonne, retire les tags internes."""
    return _strip_tags(_dedup_sort(pois)[:limit])


def _select_adaptive(matched: list[dict], preferred_m: int,
                     min_results: int, limit: int) -> list[dict]:
    """Sélection ADAPTÉE à la ruralité (V2-44). `matched` = POI déjà bornés au rayon
    MAXIMAL. On garde tout ce qui est dans le rayon de PRÉFÉRENCE ; si c'est moins que
    `min_results`, on complète avec les plus proches au-delà jusqu'à `min_results`.
    Plafond `limit` inchangé. En zone dense (préférence pleine), renvoie exactement le
    rayon de préférence → sortie identique à l'historique."""
    clean = _dedup_sort(matched)                       # trié par distance, dédoublonné
    within = [p for p in clean if p["crow_m"] <= preferred_m]
    chosen = within if len(within) >= min_results else clean[:min_results]
    return _strip_tags(chosen[:limit])


def _bucket_radius(radius_m: int) -> int:
    """Plus petit palier standard >= au rayon demandé (jamais inférieur, pour ne
    manquer aucun POI ; le re-filtrage au rayon exact se fait ensuite)."""
    for b in _RADIUS_BUCKETS:
        if radius_m <= b:
            return b
    return radius_m


# ── API publique ─────────────────────────────────────────────────────────────

def fetch_category(category: str, lat: float, lon: float, radius_m: int,
                   client: httpx.Client | None = None,
                   country_lang: str | None = None) -> list[dict]:
    """POI d'une catégorie, filtrés/cohérents, triés par distance, plafonnés.

    Conservé pour compat/tests ; le pipeline utilise `fetch_grouped`."""
    if category not in CATEGORY_TAGS:
        return []
    own_client = client is None
    client = client or httpx.Client(timeout=settings.overpass_timeout_s + 5)
    try:
        query = _build_query(CATEGORY_SELECTORS[category], lat, lon, radius_m)
        elements = _post_overpass(client, query)
        parsed = (_element_to_poi(el, lat, lon, country_lang) for el in elements)
        matched = [p for p in parsed
                   if p and not is_generic_name(p["name"])  # V2-44 : noms génériques
                   and not is_closed(p["_tags"])            # V2-87 : fermé selon OSM
                   and category_matches(category, p["_tags"])]
        reduced, _ = _reduce_category(category, matched)     # V2-47 : réductions
        return _finalize(reduced, settings.max_pois_per_category)
    finally:
        if own_client:
            client.close()
        time.sleep(settings.politeness_delay_s)  # politesse envers les serveurs publics


def _run_buckets(client: httpx.Client, codes: list[str],
                 query_radius: dict[str, int], lat: float, lon: float,
                 country_lang: str | None = None,
                 country_code: str | None = None,
                 ) -> tuple[dict[str, list[dict]], dict[str, str], int]:
    """Interroge Overpass pour `codes`, groupés par palier de rayon selon
    `query_radius[code]` (une requête par palier, union de sélecteurs). Renvoie
    (`{code: [POI matched, crow ≤ query_radius[code]]}`, `{code: msg}` des paliers en
    échec, n_generic) — n_generic = nb d'éléments REJETÉS à la moisson pour nom
    générique (V2-44). Les POI ne sont NI dédoublonnés NI plafonnés (l'appelant finalise)."""
    buckets: dict[int, list[str]] = {}
    for code in codes:
        buckets.setdefault(_bucket_radius(query_radius[code]), []).append(code)

    matched: dict[str, list[dict]] = {code: [] for code in codes}
    failures: dict[str, str] = {}
    generic_dropped = 0
    for bucket, bcodes in buckets.items():
        selectors: list[str] = []
        for code in bcodes:
            for sel in _selectors_for(code, country_code):
                if sel not in selectors:
                    selectors.append(sel)
        # M-18 : un palier lointain (≥ 50 km, aéroport) reçoit un timeout dédié plus long.
        timeout_s = _bucket_timeout(bucket)
        query = _build_query(selectors, lat, lon, bucket, timeout_s=timeout_s)
        try:
            elements = _post_overpass(client, query, timeout_s=timeout_s)
        except Exception as exc:  # tout le palier échoue -> catégories tracées
            # `str(OverpassError)` est déjà court ; le corps complet a été logué par
            # `_post_overpass`. Troncature PROPRE (jamais un mot coupé à cru) pour `steps`.
            msg = _short(f"{type(exc).__name__}: {exc}")
            log.warning("Palier %s m (%s) en échec : %s", bucket, ",".join(bcodes), msg)
            for code in bcodes:
                failures[code] = msg
            continue
        finally:
            time.sleep(settings.politeness_delay_s)  # politesse entre requêtes

        parsed: list[dict] = []
        for el in elements:
            p = _element_to_poi(el, lat, lon, country_lang, country_code)
            if p is None:
                continue
            if is_generic_name(p["name"]):   # V2-44 : nom générique de type -> rejeté
                generic_dropped += 1
                continue
            if is_closed(p["_tags"]):         # V2-87 : OSM le dit fermé -> rejeté
                continue
            parsed.append(p)
        for code in bcodes:
            matched[code] = [
                p for p in parsed
                if category_matches(code, p["_tags"], country_code)
                and p["crow_m"] <= query_radius[code]  # re-filtrage au rayon exact
            ]
            if code == "market":
                _log_named_rejections(code, parsed, country_code)
    return matched, failures, generic_dropped


def _log_named_rejections(code: str, parsed: list[dict], country_code: str | None) -> None:
    """Journal de moisson (V2-98) : chaque fiche écartée par une règle NOMMÉE le dit
    (« market_name_stall », « market_name_shop »), avec sa référence OSM."""
    for p in parsed:
        rule = category_mismatch(code, p["_tags"], country_code)
        if rule and rule.startswith("market_name_"):
            log.info("Moisson « %s » : %s « %s » écarté — hors critères (%s)",
                     code, p.get("source_ref"), p.get("name"), rule)


def nearby_neighborhoods(lat: float, lon: float,
                         client: httpx.Client | None = None,
                         radius_m: int = 8000, limit: int = 6) -> list[dict]:
    """Quartiers NOMMÉS autour d'un point (V2-68 pièce 2) : nœuds OSM `place` =
    suburb/city_district/neighbourhood/quarter, dans `radius_m`, triés par distance,
    plafonnés à `limit`. Sert le CHOIX DE QUARTIERS quand le lieu est une grande ville
    (« Shibuya, Ginza, Asakusa… » plutôt qu'un centroïde de préfecture muet). Une petite
    commune sans quartier → liste vide (le tunnel retombe sur l'ajustement du point).
    Renvoie `[{name, lat, lon}]`. Best-effort : réutilise `_post_overpass` (miroirs +
    backoff) ; jamais bloquant."""
    query = (f"[out:json][timeout:{settings.overpass_timeout_s}];"
             f'(node["place"~"^(suburb|city_district|neighbourhood|quarter)$"]'
             f"(around:{radius_m},{lat},{lon}););out center 80;")
    own_client = client is None
    client = client or httpx.Client(timeout=settings.overpass_timeout_s + 5)
    try:
        els = _post_overpass(client, query)
    finally:
        if own_client:
            client.close()
    out: list[dict] = []
    for el in els:
        name = (el.get("tags", {}).get("name") or "").strip()
        plat = el.get("lat") or el.get("center", {}).get("lat")
        plon = el.get("lon") or el.get("center", {}).get("lon")
        if not name or plat is None or plon is None:
            continue
        out.append({"name": name, "lat": float(plat), "lon": float(plon),
                    "crow_m": haversine_m(lat, lon, float(plat), float(plon))})
    out.sort(key=lambda p: p["crow_m"])
    # Dédoublonne par nom (une mégapole répète parfois un quartier en plusieurs nœuds).
    seen: set[str] = set()
    uniq: list[dict] = []
    for p in out:
        key = p["name"].lower()
        if key not in seen:
            seen.add(key)
            uniq.append({"name": p["name"], "lat": p["lat"], "lon": p["lon"]})
    return uniq[:limit]


# Lieux NATURELS / de plein air NOMMÉS (V2-73d) : c'est par leurs TAGS qu'OSM connaît la
# « Plage du Gurp » (natural=beach) qu'aucune recherche TEXTUELLE Nominatim n'indexe. Repli
# de placement des activités quand ni l'adresse postale ni le nom ne se géocodent.
_NATURAL_PLACE_SELECTORS = [
    'natural~"^(beach|water|bay|cape|cliff|peak|wood|wetland|spring|hot_spring|dune)$"',
    'place~"^(locality|island|islet)$"',
    'leisure~"^(nature_reserve|park|beach_resort|marina)$"',
    'waterway~"^(waterfall)$"',
    'tourism~"^(viewpoint|attraction|theme_park)$"',
]


_SORTIES_AMENITY = {"restaurant": "restaurant", "bar": "bar", "pub": "bar", "cafe": "cafe"}


def fetch_named_sorties(lat: float, lon: float, client: httpx.Client | None = None,
                        radius_m: int = 15000, limit: int = 2000) -> list[dict]:
    """TOUS les restaurants/bars/cafés NOMMÉS d'un secteur (V2-79b), SANS plafond — le
    vivier d'appariement par NOM des picks éditoriaux. La moisson d'une catégorie ne garde
    que les 8 plus proches : un restaurant réputé à 3 km (Bon Amb, Jávea) n'y figure
    jamais, et le pick retombait sur un géocodage d'adresse que Nominatim ne connaît pas
    (3 à 5 km d'erreur mesurés). UNE requête par COLLECTE de secteur (pas par guide).
    Best-effort : liste vide en cas d'échec."""
    query = (f"[out:json][timeout:{settings.overpass_timeout_s}];"
             f'nwr["amenity"~"^(restaurant|bar|pub|cafe)$"]["name"]'
             f"(around:{radius_m},{lat},{lon});out center {limit};")
    own_client = client is None
    client = client or httpx.Client(timeout=settings.overpass_timeout_s + 5)
    try:
        els = _post_overpass(client, query)
    except Exception:  # noqa: BLE001 — best-effort : jamais bloquant
        return []
    finally:
        if own_client:
            client.close()
    out: list[dict] = []
    for el in els:
        tags = el.get("tags", {})
        name = (tags.get("name") or "").strip()
        plat = el.get("lat") or el.get("center", {}).get("lat")
        plon = el.get("lon") or el.get("center", {}).get("lon")
        if not name or plat is None or plon is None:
            continue
        out.append({"name": name, "lat": float(plat), "lon": float(plon),
                    "category": _SORTIES_AMENITY.get(tags.get("amenity"), "restaurant"),
                    "phone": tags.get("phone") or tags.get("contact:phone"),
                    "website": tags.get("website") or tags.get("contact:website"),
                    "locality": tags.get("addr:city")})
    return out


def fetch_natural_places(lat: float, lon: float, client: httpx.Client | None = None,
                         radius_m: int = 25000, limit: int = 250) -> list[dict]:
    """Lieux NATURELS / de plein air NOMMÉS autour d'un point (V2-73d), par leurs TAGS OSM
    (natural / place / leisure / waterway / tourism). Sert de REPLI au placement d'une
    activité : la « Plage du Gurp » est un `natural=beach` qu'aucune recherche textuelle ne
    résout, mais qu'OSM connaît. Renvoie `[{name, lat, lon}]` (l'appariement par nom se fait
    chez l'appelant, où vit le matcher trigramme). Best-effort : réutilise `_post_overpass`
    (miroirs + backoff) ; liste VIDE en cas d'échec (jamais bloquant)."""
    sel = "".join(f"nwr[{s}](around:{radius_m},{lat},{lon});"
                  for s in _NATURAL_PLACE_SELECTORS)
    query = (f"[out:json][timeout:{settings.overpass_timeout_s}];"
             f"({sel});out center {limit};")
    own_client = client is None
    client = client or httpx.Client(timeout=settings.overpass_timeout_s + 5)
    try:
        els = _post_overpass(client, query)
    except Exception:  # noqa: BLE001 — best-effort (réseau/Overpass) : jamais bloquant
        return []
    finally:
        if own_client:
            client.close()
    out: list[dict] = []
    for el in els:
        name = (el.get("tags", {}).get("name") or "").strip()
        plat = el.get("lat") or el.get("center", {}).get("lat")
        plon = el.get("lon") or el.get("center", {}).get("lon")
        if not name or plat is None or plon is None:
            continue
        out.append({"name": name, "lat": float(plat), "lon": float(plon)})
    return out


def fetch_grouped(categories: list[dict], lat: float, lon: float,
                  client: httpx.Client | None = None,
                  country_lang: str | None = None,
                  country_code: str | None = None,
                  ) -> tuple[dict[str, list[dict]], dict[str, str], dict]:
    """Récupère les POI de plusieurs catégories, ADAPTÉ à la ruralité (V2-44).

    Deux passes AU PLUS, groupées par palier de rayon (une requête Overpass par palier) :
      1. au rayon de PRÉFÉRENCE (`default_radius_m`) — comportement historique ; en
         zone dense la préférence est déjà pleine et c'est terminé.
      2. ESCALADE au rayon MAXIMAL (`max_radius_m`), UNIQUEMENT pour les catégories qui
         n'ont pas atteint MIN_RESULTS et dont max > préférence — regroupées (~1 requête
         de plus). Les requêtes LOURDES (grand rayon) ne partent donc que là où la donnée
         est rare : coût nul en zone dense (cas courant), borné en rural.

    `categories` : dicts {code, default_radius_m, max_radius_m?}. Retourne
    (`{code: [pois]}`, `{code: message}` des paliers en échec, `stats`) où
    stats = {"generic_dropped": n, "empty": [codes sans résultat, hors échec]}. Les
    catégories Claude-only et inconnues sont ignorées.
    """
    pref_of: dict[str, int] = {}
    max_of: dict[str, int] = {}
    for cat in categories:
        code = cat["code"]
        if code in CLAUDE_ONLY_CATEGORIES or code not in CATEGORY_TAGS:
            continue
        pref_of[code] = cat["default_radius_m"]
        max_of[code] = cat.get("max_radius_m") or cat["default_radius_m"]
    codes = list(pref_of)

    results: dict[str, list[dict]] = {}
    network_dropped = 0
    own_client = client is None
    client = client or httpx.Client(timeout=settings.overpass_timeout_s + 5)
    try:
        # ── Passe 1 : rayon de DÉPART, PLAFONNÉ (dense-first, V2-68 p3) ──────
        # On commence petit (`min(pref, _DENSE_START_M)`) : en zone dense la préférence
        # est déjà pleine sans saturer Overpass ; en rural on escaladera.
        # On plafonne le 1er palier à `_DENSE_START_M`, SAUF les catégories « lointaines »
        # par nature (aéroport, ≥ `overpass_far_bucket_m`) : leur sélecteur est RARE (aucune
        # saturation même à 100 km) et elles ont déjà leur palier + timeout dédiés (M-18) —
        # les rétrécir imposerait une escalade inutile pour un lieu jamais proche.
        start_of = {c: (pref_of[c] if pref_of[c] >= settings.overpass_far_bucket_m
                        else min(pref_of[c], _DENSE_START_M)) for c in codes}
        with _in_stage("départ"):
            m1, failures, generic = _run_buckets(client, codes, start_of, lat, lon,
                                                 country_lang, country_code)
        # `dropped_of` par catégorie (V2-68) : l'escalade REMPLACE le résultat d'une
        # catégorie → son compte de réductions doit remplacer, jamais s'additionner
        # (sinon double comptage des mêmes fiches re-moissonnées).
        dropped_of: dict[str, int] = {}
        for code in codes:
            reduced, n = _reduce_category(code, m1.get(code, []))   # V2-47
            dropped_of[code] = n
            results[code] = _finalize(reduced, settings.max_pois_per_category)

        # ── Densité déduite du 1er palier (V2-68 p3) ────────────────────────
        # Beaucoup de POI proches ⇒ zone urbaine. Ne sert PLUS à plafonner l'escalade
        # (une catégorie déficiente s'escalade à son rayon max du seed — l'escalade est
        # CIBLÉE et donc pauvre en sélecteurs, jamais le scan-mégapole du 1er palier
        # groupé qui saturait Overpass ; un aéroport à 60 km reste trouvable). La densité
        # ne pilote QUE le plancher vital à la publication (p4, via les stats).
        # Densité sur les comptes BRUTS du 1er palier (avant plafond par catégorie) : une
        # seule catégorie foisonnante (200 restos à 5 km) suffit à trahir l'urbain.
        dense = sum(len(m1.get(c, [])) for c in codes) >= _DENSE_THRESHOLD

        # ── Passe 2 : ESCALADE ciblée, MIN_RESULTS par catégorie (V2-44 v3) ─
        deficient = [c for c in codes
                     if c not in failures
                     and max_of[c] > start_of[c]
                     and len(results[c]) < target_for(c).min_results]
        if deficient:
            esc_of = {c: max_of[c] for c in deficient}
            with _in_stage("escalade"):
                m2, f2, _g2 = _run_buckets(client, deficient, esc_of, lat, lon,
                                           country_lang, country_code)
            # `_g2` (génériques du 2e palier) NON additionné : ce sont en quasi-totalité
            # les mêmes éléments re-moissonnés qu'en passe 1 (déjà comptés) — l'ajouter
            # double-compterait. Le stat reste la mesure de la passe comprehensive (1).
            for code in deficient:
                if code in f2:
                    continue  # escalade en échec : on garde le résultat de la passe 1
                reduced, n = _reduce_category(code, m2.get(code, []))   # V2-47
                dropped_of[code] = n                                    # REMPLACE (pas +=)
                # « préféré » = rayon de PRÉFÉRENCE du seed (pas le petit rayon de départ) :
                # on garde tout ce qui est dans la préférence, on complète au-delà jusqu'à
                # MIN_RESULTS (V2-44). Le seuil de DÉPART (`start_of`) ne servait qu'au 1er
                # palier ; l'escalade raisonne sur l'intention du seed.
                results[code] = _select_adaptive(
                    reduced, pref_of[code],
                    target_for(code).min_results, settings.max_pois_per_category)

        _dedup_health_categories(results)
        network_dropped = sum(dropped_of.values())
        empty = [c for c in codes if not results.get(c) and c not in failures]
        return results, failures, {"generic_dropped": generic,
                                   "network_dropped": network_dropped,
                                   "empty": empty, "dense": dense}
    finally:
        if own_client:
            client.close()
