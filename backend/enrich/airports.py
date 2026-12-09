"""Aéroports UTILES au voyageur (V2-96).

Constat (guide voyageur d'Ardon, 30/11) : la rubrique proposait Sion, l'altiport de
Megève et Aoste — mais pas Genève, par où arrive tout voyageur. L'ancienne règle
retenait tout aérodrome civil à code IATA puis gardait les trois plus proches : elle
confondait « proche » et « utile ».

Règle actée : **un aéroport est utile s'il a des vols réguliers**. La source de ce
fait est OurAirports (`scheduled_service`), lue dans le fichier réduit VERSIONNÉ
`ops/data/airports.csv` (rafraîchi par `ops/airports_refresh.py`) — jamais par le
réseau pendant une génération. Le même fichier porte la fréquentation annuelle
(`pax`, `pax_year`, Wikidata CC0, V2-96c), vide quand elle est inconnue.

`select_airports` est la règle, PURE :
  1. principal et second (V2-96c) — parmi les `large_airport` à vols réguliers du
     rayon `airport_major_radius_km` (vol d'oiseau), la FENÊTRE est l'ensemble de ceux
     à ≤ `airport_major_window_min` minutes de route :
       - fenêtre non vide : ordonnée par fréquentation décroissante (`pax`, inconnue
         après les connues), puis par temps de route ; le premier est principal, le
         suivant second. Un aéroport seul dans sa fenêtre peut encore avoir un second
         hors fenêtre par la règle du ratio (ci-dessous) ;
       - fenêtre vide : le plus proche en temps de route est principal ; un autre est
         second si son temps de route ≤ `airport_second_ratio` × principal (V2-96).
     Sans grand aéroport dans le rayon : le `medium_airport` à vols réguliers le plus
     proche est principal. Un seul second.
     Pourquoi : « le plus proche » n'est pas « le principal » (La Zenia : Murcie, 44
     min, < 1 M passagers ; Alicante, 50 min, ~20 M), et un ratio est un mauvais
     critère quand le premier est tout près (Tokyo : Haneda 21 min, Narita 60).
  2. (second : voir 1.)
  3. régional : le `medium`/`small` à vols réguliers le plus proche, s'il est à
     ≤ `airport_regional_max_min` minutes de route et pas déjà retenu ;
  4. repli : rien de retenu ⇒ l'aéroport à vols réguliers le plus proche dans
     `airport_fallback_radius_km` ;
  5. trois au plus. Chaque choix porte son motif.

Les aéroports retenus restent des fiches OSM (`source_ref`) pour que la
revérification nocturne les suive : l'objet OSM est retrouvé par son code IATA, par
UNE requête Overpass ciblée (un petit cercle autour de chaque candidat). Un candidat
introuvable dans OSM est ABANDONNÉ (jamais de position inventée, jamais de fiche hors
source) et la règle se rejoue sans lui ; le journal le dit.
"""
from __future__ import annotations

import csv
import functools
import logging
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from .settings import settings

log = logging.getLogger("casaguide.airports")

DEFAULT_CSV = Path(__file__).resolve().parents[2] / "ops" / "data" / "airports.csv"

LARGE, MEDIUM, SMALL = "large_airport", "medium_airport", "small_airport"
REASONS = ("principal", "second", "regional", "fallback")
MAX_AIRPORTS = 3
MAX_LARGE_CANDIDATES = 10     # grands aéroports soumis au calcul de route, au plus

# Estimation de repli quand le temps de route manque (même modèle que distance.py :
# 40 km/h sur 1,3 × la distance à vol d'oiseau). Ne sert qu'à ORDONNER.
_DETOUR, _KMH = 1.3, 40.0


@dataclass(frozen=True)
class Airport:
    iata: str
    type: str
    scheduled: bool
    name: str
    lat: float
    lon: float
    country: str = ""
    municipality: str = ""
    ident: str = ""
    military: bool = False        # posé d'après les étiquettes OSM (exclusion V2-44)
    pax: int | None = None        # passagers annuels (Wikidata), None si inconnu
    pax_year: int | None = None   # année de la mesure
    osm: dict | None = field(default=None, compare=False, hash=False)
    # Point d'ACCÈS routier : l'aérogare OSM (`aeroway=terminal`) la plus proche du
    # centre de l'aérodrome, sinon None (on route alors vers le point de la source).
    # Le centre d'un aérodrome tombe sur les pistes : OSRM s'y accroche à une voie de
    # service (Alicante depuis La Zenia : 74 min vers le centre, 53 vers l'aérogare).
    access: tuple | None = field(default=None, compare=False, hash=False)
    # Gare ferroviaire À l'aéroport (V2-96b) : la plus proche d'une aérogare (ou du point
    # de l'aérodrome s'il n'a pas d'aérogare dans OSM), à ≤ RAIL_STATION_MAX_M. Un FAIT
    # relevé dans OSM, jamais une promesse de liaison vers le logement. None = aucune.
    rail: dict | None = field(default=None, compare=False, hash=False)
    # Station de MÉTRO à l'aéroport (V2-96e) : même règle de distance que la gare, sur
    # les seuls objets que OSM dit `station=subway`. Un fait de source, None = aucune.
    metro: dict | None = field(default=None, compare=False, hash=False)


@dataclass(frozen=True)
class Choice:
    airport: Airport
    reason: str                   # principal | second | regional | fallback
    drive_min: float
    crow_km: float


# ── Source locale ────────────────────────────────────────────────────────────

def csv_path() -> Path:
    return Path(os.getenv("CASAGUIDE_AIRPORTS_CSV") or DEFAULT_CSV)


def _int_or_none(v) -> int | None:
    """Entier d'une cellule facultative (`pax`, `pax_year`) : vide, absente ou
    illisible ⇒ None (un ancien fichier sans ces colonnes reste lisible)."""
    try:
        return int(str(v).strip()) if v is not None and str(v).strip() else None
    except ValueError:
        return None


@functools.lru_cache(maxsize=4)
def _load(path: str) -> tuple[tuple[Airport, ...], str]:
    p = Path(path)
    lines = p.read_text(encoding="utf-8").splitlines()
    header = next((ln for ln in lines if ln.startswith("#")), "")
    rows = csv.DictReader(ln for ln in lines if not ln.startswith("#"))
    out = []
    for r in rows:
        try:
            out.append(Airport(iata=r["iata"].strip().upper(), type=r["type"].strip(),
                               scheduled=r["scheduled"].strip() == "yes",
                               name=r["name"].strip(), lat=float(r["lat"]),
                               lon=float(r["lon"]), country=r.get("country") or "",
                               municipality=r.get("municipality") or "",
                               ident=r.get("ident") or "",
                               pax=_int_or_none(r.get("pax")),
                               pax_year=_int_or_none(r.get("pax_year"))))
        except (KeyError, ValueError):
            continue
    return tuple(out), header


def load_airports(path: Path | None = None) -> list[Airport]:
    """Aéroports à code IATA du fichier réduit (lu une fois par processus)."""
    return list(_load(str(path or csv_path()))[0])


def source_header(path: Path | None = None) -> str:
    """Première ligne du fichier réduit : source et date d'extraction."""
    return _load(str(path or csv_path()))[1].lstrip("# ").strip()


def scheduled_iata(path: Path | None = None) -> frozenset[str]:
    """Codes IATA des aéroports à vols réguliers selon la source."""
    return frozenset(a.iata for a in load_airports(path) if a.scheduled)


def has_scheduled_service(iata: str | None) -> bool:
    """Le code IATA (tel qu'OSM le porte, éventuellement « A;B ») désigne-t-il un
    aéroport à vols réguliers selon la source ? Sans fichier lisible : vrai (on ne
    disqualifie jamais un aéroport faute de référence — la sélection, elle, exige la
    référence)."""
    codes = [c.strip().upper() for c in (iata or "").split(";") if c.strip()]
    if not codes:
        return False
    try:
        sched = scheduled_iata()
    except OSError:
        log.warning("Fichier des aéroports illisible (%s)", csv_path())
        return True
    return any(c in sched for c in codes)


# ── Géométrie ────────────────────────────────────────────────────────────────

def crow_km(origin: tuple[float, float], a: Airport) -> float:
    from .overpass import haversine_m   # noqa: PLC0415 — évite un import circulaire
    return haversine_m(origin[0], origin[1], a.lat, a.lon) / 1000.0


def estimate_drive_min(km: float) -> float:
    return km * _DETOUR / _KMH * 60.0


def _eligible(a: Airport) -> bool:
    return a.scheduled and not a.military and a.type in (LARGE, MEDIUM, SMALL)


def shortlist(origin: tuple[float, float], airports: list[Airport]) -> list[Airport]:
    """Candidats dont il vaut la peine de calculer le temps de route (PURE) : les
    grands aéroports du rayon principal (6 plus proches à vol d'oiseau, plus ceux que
    la fenêtre de fréquentation peut atteindre, 10 au plus), les moyens du rayon
    principal (3), les moyens/petits à portée régionale (4), et, si rien de tout cela,
    les 3 plus proches du rayon de repli. Seulement des aéroports à vols réguliers : le
    reste est écarté d'office.

    Pourquoi « plus ceux de la fenêtre » (V2-96c) : en zone dense, le plus fréquenté
    n'est pas forcément parmi les 6 plus proches (Ontario, Californie : LAX est le 7e
    grand à vol d'oiseau, 92 km, et à moins de 90 min de route)."""
    major, fallback = settings.airport_major_radius_km, settings.airport_fallback_radius_km
    # Portée régionale à vol d'oiseau : 60 min de route ne dépassent pas ~120 km.
    regional_km = settings.airport_regional_max_min * 2.0
    # Portée de la fenêtre à vol d'oiseau : autoroute ~120 km/h, détour 1,3 ⇒ ~1,5 km
    # à vol d'oiseau par minute de route, au plus.
    window_km = min(settings.airport_major_window_min * 1.5, major)
    pool = sorted(((crow_km(origin, a), a) for a in airports if _eligible(a)),
                  key=lambda t: t[0])
    picked: list[Airport] = []

    def take(pred, n):
        for d, a in [t for t in pool if pred(*t)][:n]:
            if a not in picked:
                picked.append(a)

    take(lambda d, a: a.type == LARGE and d <= major, 6)
    take(lambda d, a: a.type == LARGE and d <= window_km, MAX_LARGE_CANDIDATES)
    take(lambda d, a: a.type == MEDIUM and d <= major, 3)
    take(lambda d, a: a.type in (MEDIUM, SMALL) and d <= regional_km, 4)
    if not picked:
        take(lambda d, a: d <= fallback, 3)
    return picked


# ── La règle ─────────────────────────────────────────────────────────────────

def select_airports(origin: tuple[float, float], candidates: list[Airport],
                    drive_minutes: dict[str, float | None]) -> list[Choice]:
    """Aéroports utiles au voyageur, motivés (règles 1 à 5 du module). PURE.

    `drive_minutes` : temps de route par code IATA ; un temps absent est estimé
    depuis la distance à vol d'oiseau (repli, sert seulement à ordonner)."""
    major = settings.airport_major_radius_km
    ratio = settings.airport_second_ratio
    window_min = settings.airport_major_window_min
    reg_max = settings.airport_regional_max_min
    fallback = settings.airport_fallback_radius_km

    pool = []
    for a in candidates:
        if not _eligible(a):
            continue                         # sans vols réguliers, militaire : écarté
        km = crow_km(origin, a)
        dm = drive_minutes.get(a.iata)
        pool.append((dm if dm is not None else estimate_drive_min(km), km, a))
    pool.sort(key=lambda t: (t[0], t[1], t[2].iata))

    chosen: list[Choice] = []

    def add(t, reason):
        chosen.append(Choice(t[2], reason, round(t[0], 1), round(t[1], 1)))

    def taken(a):
        return any(c.airport.iata == a.iata for c in chosen)

    larges = [t for t in pool if t[2].type == LARGE and t[1] <= major]
    window = [t for t in larges if t[0] <= window_min]
    if window:
        # Fréquentation décroissante, inconnue après les connues, puis temps de route.
        window.sort(key=lambda t: (t[2].pax is None, -(t[2].pax or 0), t[0], t[1],
                                   t[2].iata))
        add(window[0], "principal")
        rest = window[1:] or [t for t in larges if t[0] > window_min
                              and t[0] <= ratio * window[0][0]]
        if rest:
            add(rest[0], "second")
    elif larges:
        add(larges[0], "principal")
        principal_min = larges[0][0]
        for t in larges[1:]:
            if t[0] <= ratio * principal_min:
                add(t, "second")
                break
    else:
        mediums = [t for t in pool if t[2].type == MEDIUM and t[1] <= major]
        if mediums:
            add(mediums[0], "principal")

    for t in pool:
        if t[2].type in (MEDIUM, SMALL) and not taken(t[2]):
            if t[0] <= reg_max:
                add(t, "regional")
            break                            # seul le PLUS PROCHE est candidat

    if not chosen:
        near = [t for t in pool if t[1] <= fallback]
        if near:
            add(near[0], "fallback")
    return chosen[:MAX_AIRPORTS]


# ── Raccord OSM ──────────────────────────────────────────────────────────────

# Rayon autour de la position OurAirports dans lequel chercher l'objet OSM du même
# code IATA (le contour d'un grand aéroport s'étend sur plusieurs km).
OSM_MATCH_RADIUS_M = 6000
_TYPE_RANK = {"relation": 0, "way": 1, "node": 2}


TERMINAL_RADIUS_M = 4000

# Gare à l'aéroport (V2-96b) : une gare ou halte ferroviaire à ≤ 800 m d'une aérogare
# de l'aéroport. Cherchée dans la MÊME requête (aucune requête de plus), dans un cercle
# qui couvre toute aérogare retenue (≤ TERMINAL_RADIUS_M du point) + la marge.
RAIL_STATION_MAX_M = 800
RAIL_SEARCH_RADIUS_M = TERMINAL_RADIUS_M + RAIL_STATION_MAX_M

# Métro, tram, métro léger, monorail, funiculaire : jamais appelés « gare ferroviaire »
# (étiquetage hétérogène : `station=…`, `subway=yes`, `light_rail=yes`…) ; on ne garde
# comme TRAIN que ce qui l'est sûrement. Constat du 30/11 : à Haneda, la gare Keikyu est
# étiquetée `station=subway` (souterraine) → aucune gare, et le voyageur n'apprenait rien.
# V2-96e : ce que OSM dit MÉTRO (`station=subway`, et seulement cela) est désormais
# SIGNALÉ à part, sous son nom de source (« Métro à l'aéroport »), sans planificateur
# ferroviaire. Tram, monorail, métro léger, funiculaire, fret, lignes touristiques :
# toujours écartés.
_NOT_TRAIN_STATION = frozenset({"subway", "light_rail", "monorail", "tram", "funicular",
                                "miniature"})
_NOT_TRAIN_FLAGS = ("subway", "light_rail", "monorail", "tram", "funicular")


def is_train_station(tags: dict) -> bool:
    """Gare ou halte FERROVIAIRE (PURE) : `railway=station|halt`, nommée, et ni métro,
    ni tram, ni métro léger, ni monorail, ni funiculaire — sauf si l'objet dit aussi
    `train=yes` (gare d'échange). Une gare touristique ou préservée est écartée."""
    if tags.get("railway") not in ("station", "halt") or not (tags.get("name") or "").strip():
        return False
    if (tags.get("usage") in ("tourism", "freight")
            or tags.get("railway:traffic_mode") == "freight"
            or tags.get("railway:preserved") == "yes"):
        return False
    if tags.get("train") == "yes":
        return True
    if (tags.get("station") or "").lower() in _NOT_TRAIN_STATION:
        return False
    return not any(tags.get(k) == "yes" for k in _NOT_TRAIN_FLAGS)


def is_metro_station(tags: dict) -> bool:
    """Station de MÉTRO selon OSM (PURE, V2-96e) : `railway=station|halt`, nommée,
    `station=subway` — exactement ce que dit la source, rien de plus. Une station qui
    est AUSSI une gare (`train=yes`) relève de `is_train_station`, pas d'ici. Fret,
    ligne touristique ou préservée : écartées."""
    if tags.get("railway") not in ("station", "halt") or not (tags.get("name") or "").strip():
        return False
    if (tags.get("usage") in ("tourism", "freight")
            or tags.get("railway:traffic_mode") == "freight"
            or tags.get("railway:preserved") == "yes"):
        return False
    if tags.get("train") == "yes":
        return False
    return (tags.get("station") or "").lower() == "subway"


def build_osm_query(cands: list[Airport], timeout_s: int) -> str:
    """UNE requête légère : par candidat, l'aérodrome de même code IATA dans un petit
    cercle, ses aérogares (`aeroway=terminal`) autour de son point, et (V2-96b) les gares
    et haltes ferroviaires assez proches pour être « à l'aéroport »."""
    clauses = "".join(
        f'nwr["aeroway"="aerodrome"]["iata"~"(^|;){a.iata}(;|$)"]'
        f'(around:{OSM_MATCH_RADIUS_M},{a.lat},{a.lon});'
        f'nwr["aeroway"="terminal"](around:{TERMINAL_RADIUS_M},{a.lat},{a.lon});'
        f'nwr["railway"~"^(station|halt)$"](around:{RAIL_SEARCH_RADIUS_M},{a.lat},{a.lon});'
        for a in cands)
    return f"[out:json][timeout:{timeout_s}];({clauses});out center tags;"


def _station_fact(el: dict, dist_m: float, near: str) -> dict:
    """Ce que la fiche garde de la gare (`completion_meta._airport.rail_station`)."""
    tags = el.get("tags") or {}
    name_en = (tags.get("name:en") or tags.get("int_name") or "").strip() or None
    return {"name": tags["name"].strip(), "name_en": name_en,
            "dist_m": int(round(dist_m)), "near": near,
            "osm": f'{el.get("type")}/{el.get("id")}'}


def find_rail_station(center: tuple[float, float], terminals: list[tuple[float, float]],
                      stations: list[tuple[tuple[float, float], dict]]) -> dict | None:
    """Gare ferroviaire de l'aéroport (PURE) : la plus proche d'une AÉROGARE (toutes
    celles à ≤ TERMINAL_RADIUS_M du centre), ou du centre de l'aérodrome s'il n'en a
    aucune ; retenue seulement à ≤ RAIL_STATION_MAX_M. None sinon."""
    from .overpass import haversine_m   # noqa: PLC0415
    mine = [t for t in terminals
            if haversine_m(center[0], center[1], t[0], t[1]) <= TERMINAL_RADIUS_M]
    anchors, near = (mine, "terminal") if mine else ([center], "aerodrome")
    best = None
    for pos, el in stations:
        d = min(haversine_m(a[0], a[1], pos[0], pos[1]) for a in anchors)
        if d <= RAIL_STATION_MAX_M and (best is None or d < best[0]):
            best = (d, el)
    return _station_fact(best[1], best[0], near) if best else None


def _pos(el: dict) -> tuple[float, float] | None:
    """Point d'un élément Overpass (nœud, ou centre d'un contour). `is None`, jamais
    `or` : une longitude 0,0 (méridien de Greenwich) est une vraie position."""
    c = el.get("center") or {}
    lat = el["lat"] if el.get("lat") is not None else c.get("lat")
    lon = el["lon"] if el.get("lon") is not None else c.get("lon")
    return (float(lat), float(lon)) if lat is not None and lon is not None else None


def match_osm(cands: list[Airport], elements: list[dict]) -> list[Airport]:
    """Rattache à chaque candidat son objet OSM (même code IATA ; contour d'abord —
    relation, way —, puis le plus proche) et pose `military` d'après ses étiquettes.
    Un candidat sans objet garde `osm=None`. PURE."""
    from .overpass import _is_military, haversine_m   # noqa: PLC0415
    terminals = [p for el in elements
                 if (el.get("tags") or {}).get("aeroway") == "terminal"
                 and (p := _pos(el)) is not None]
    stations = [(p, el) for el in elements
                if is_train_station(el.get("tags") or {}) and (p := _pos(el)) is not None]
    metros = [(p, el) for el in elements
              if is_metro_station(el.get("tags") or {}) and (p := _pos(el)) is not None]
    out = []
    for a in cands:
        best = None
        for el in elements:
            tags = el.get("tags") or {}
            if tags.get("aeroway") != "aerodrome":
                continue
            codes = {c.strip().upper() for c in (tags.get("iata") or "").split(";")}
            if a.iata not in codes:
                continue
            pos = _pos(el)
            if pos is None or not tags.get("name"):
                continue
            key = (_TYPE_RANK.get(el.get("type"), 3), haversine_m(a.lat, a.lon, *pos))
            if best is None or key < best[0]:
                best = (key, el)
        if best is None:
            out.append(a)
            continue
        el = best[1]
        center = _pos(el)
        near = sorted((haversine_m(center[0], center[1], t[0], t[1]), t) for t in terminals)
        access = near[0][1] if near and near[0][0] <= TERMINAL_RADIUS_M else None
        out.append(replace(a, osm=el, military=_is_military(el.get("tags") or {}),
                           access=access,
                           rail=find_rail_station(center, terminals, stations),
                           metro=find_rail_station(center, terminals, metros)))
    return out


def choose(origin: tuple[float, float], matched: list[Airport],
           drive_minutes: dict[str, float | None]) -> tuple[list[Choice], list[Choice]]:
    """Choix FINAL et choix abandonnés faute d'objet OSM. La règle est jouée sur tous
    les candidats ; ceux qu'elle retient sans objet OSM sont abandonnés et la règle se
    rejoue sur les seuls candidats présents dans OSM. PURE."""
    first = select_airports(origin, matched, drive_minutes)
    missing = [c for c in first if c.airport.osm is None]
    if not missing:
        return first, []
    final = select_airports(origin, [a for a in matched if a.osm is not None],
                            drive_minutes)
    return final, missing


def display_rank(poi: dict) -> int:
    """Rang d'AFFICHAGE d'une fiche d'aéroport selon son motif (V2-96d) : principal 0,
    second 1, regional 2, fallback 3 ; sans motif (fiche antérieure à V2-96) ou motif
    inconnu : après toutes celles qui en ont un. Le motif vient de
    `completion_meta._airport.reason`, exposé par les requêtes en `airport_reason`."""
    reason = poi.get("airport_reason")
    if reason is None:
        reason = ((poi.get("completion_meta") or {}).get("_airport") or {}).get("reason")
    return REASONS.index(reason) if reason in REASONS else len(REASONS)


def order_airports(pois: list[dict]) -> list[dict]:
    """LA fonction de tri d'affichage des aéroports (V2-96d), partagée par la section
    d'arrivée, les cartes de chapitre en repli et la liste du propriétaire.

    Constat (La Zenia, 30/11) : la règle choisit Alicante « principal » et Murcie
    « second », mais l'affichage, rangé par temps de route, montrait Murcie d'abord.
    Les aéroports s'ordonnent donc par motif (`display_rank`) ; le tri est STABLE : à
    motif égal ou absent, l'ordre reçu (temps de route, comportement d'avant) est gardé.
    Seules les places occupées par des aéroports sont réordonnées : gares et gares
    routières ne bougent pas, ni entre elles ni par rapport aux aéroports."""
    slots = [i for i, p in enumerate(pois) if p.get("category_code") == "airport"]
    if len(slots) < 2:
        return list(pois)
    ranked = sorted((pois[i] for i in slots), key=display_rank)
    out = list(pois)
    for i, p in zip(slots, ranked):
        out[i] = p
    return out


def choice_meta(c: Choice) -> dict:
    """Ce que la fiche garde de son choix (`completion_meta._airport`)."""
    return {"reason": c.reason, "iata": c.airport.iata, "type": c.airport.type,
            "scheduled": True, "drive_min_selection": c.drive_min,
            "crow_km": c.crow_km, "source": "ourairports",
            "pax": c.airport.pax, "pax_year": c.airport.pax_year,
            # V2-96b : pays de l'aéroport (planificateur ferroviaire) et gare relevée à
            # l'aéroport. La CLÉ présente (même à None) dit que la recherche a été faite ;
            # une fiche antérieure n'a pas la clé.
            "country": (c.airport.country or "").upper() or None,
            "rail_station": c.airport.rail,
            # V2-96e : station de métro relevée à l'aéroport (même convention de clé).
            "metro_station": c.airport.metro}


# ── Moisson (réseau : OSRM + UNE requête Overpass ; aucun appel IA) ──────────

def _drive_table(origin: tuple[float, float], cands: list[Airport],
                 client) -> tuple[dict[str, float | None], dict[str, int | None]]:
    """Temps de route vers chaque candidat (une table OSRM) ; None si OSRM muet. Et,
    à part (V2-112b), les candidats INJOIGNABLES par la route — point rabattu au-delà du
    seuil, `{iata: distance de rabattement en m}` : ceux-là n'ont pas de temps, et ne
    doivent PAS être estimés à vol d'oiseau (`select_airports`)."""
    from . import distance   # noqa: PLC0415
    if not cands:
        return {}, {}
    rows = distance._osrm_table(settings.osrm_drive_url, origin,
                                [a.access or (a.lat, a.lon) for a in cands], client)
    out: dict[str, float | None] = {}
    unreachable: dict[str, int | None] = {}
    for i, a in enumerate(cands):
        row = (rows or [None] * len(cands))[i] or {}
        if distance.is_unreachable(row):
            unreachable[a.iata] = row.get("snap_m")
        dur = row.get("dur_s")
        out[a.iata] = round(dur / 60.0, 1) if dur else None
    return out, unreachable


def _drive_minutes(origin: tuple[float, float], cands: list[Airport],
                   client) -> dict[str, float | None]:
    """Temps de route vers chaque candidat (une table OSRM) ; None si OSRM muet."""
    return _drive_table(origin, cands, client)[0]


# ── Ferry (V2-112) : un aéroport ne se « rejoint par la route » que par la route ──
#
# Constat (Zahora, Barbate, 8/12) : la table OSRM emprunte les ferries comme des routes ;
# la règle proposait Tanger (49 min) et Tétouan (55 min) — une traversée maritime vers un
# autre continent. La table ne dit pas le mode ; l'itinéraire DÉTAILLÉ, si : chaque étape
# (`RouteStep`) porte `mode` (« A string signifying the mode of transportation », API
# OSRM v5) ; le profil voiture pose `mode.ferry` sur les voies `route=ferry` (et
# `route=shuttle_train`), sérialisé « ferry » (`travelModeToString`). Un appel `route`
# par aéroport que la règle s'apprête à retenir, jamais pour toute la liste.
# Le PAYS n'est jamais un critère : Genève pour la Haute-Savoie reste légitime.

FERRY_UNKNOWN = "inconnu"


def route_uses_ferry(origin: tuple[float, float], dest: tuple[float, float],
                     client, base_url: str | None = None) -> bool | None:
    """L'itinéraire routier OSRM origine → destination emprunte-t-il un FERRY ? True /
    False ; None si le service ne répond pas, refuse (HTTP 400, `code` ≠ « Ok » : NoRoute,
    NoSegment…), ou ne dit pas le mode d'une étape. Ne fait jamais échouer l'appelant et
    ne déclenche pas le disjoncteur de la table (une panne de `route` ne dit rien de
    `table`)."""
    import httpx  # noqa: PLC0415
    from . import distance   # noqa: PLC0415
    base = base_url or settings.osrm_drive_url
    if base in distance._UNAVAILABLE:
        return None
    coords = f"{origin[1]},{origin[0]};{dest[1]},{dest[0]}"
    try:
        resp = client.get(f"{base}/route/v1/driving/{coords}",
                          params={"overview": "false", "steps": "true"},
                          headers={"User-Agent": settings.user_agent},
                          timeout=distance._OSRM_TIMEOUT_S)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if data.get("code") != "Ok" or not data.get("routes"):
            return None
        modes = [st.get("mode") for leg in (data["routes"][0].get("legs") or [])
                 for st in (leg.get("steps") or [])]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError,
            IndexError):
        return None
    if not modes or any(not isinstance(m, str) for m in modes):
        return None
    return "ferry" in modes


def choose_by_road(origin: tuple[float, float], matched: list[Airport],
                   drive_minutes: dict[str, float | None],
                   ferry_of) -> tuple[list[Choice], list[Choice], dict]:
    """`choose`, puis la garde du FERRY (V2-112). `ferry_of(airport) -> True|False|None`
    n'est appelé que pour un aéroport que la règle RETIENT, une fois au plus par aéroport.

    Un aéroport retenu atteint par ferry sort du classement et la règle se rejoue sur les
    candidats restants (les suivants entrent alors en jeu), jusqu'à une sélection sans
    ferry. Si la règle ne retient plus RIEN (île sans aéroport joignable par la route), la
    première sélection est gardée, ses aéroports à ferry marqués. Un mode inconnu (`None`)
    vaut le comportement d'avant : l'aéroport reste, noté « inconnu ». PURE hors `ferry_of`.

    Rend `(final, abandonnés faute d'OSM, note)` ; `note` = `{checked: {iata: True|False|
    "inconnu"}, excluded: [...], kept_with_ferry: [...]}`."""
    first, missing = choose(origin, matched, drive_minutes)
    checked: dict[str, bool | None] = {}
    excluded: list[Choice] = []
    all_missing = list(missing)
    final = first
    while True:
        for c in final:
            if c.airport.iata not in checked:
                checked[c.airport.iata] = ferry_of(c.airport)
        by_sea = [c for c in final if checked[c.airport.iata] is True]
        if not by_sea:
            break
        excluded.extend(by_sea)
        gone = {c.airport.iata for c in excluded}
        pool = [a for a in matched if a.iata not in gone]
        again, miss = choose(origin, pool, drive_minutes) if pool else ([], [])
        for m in miss:
            if all(m.airport.iata != x.airport.iata for x in all_missing):
                all_missing.append(m)
        if not again:
            final = None
            break
        final = again
    kept_with_ferry: list[str] = []
    if final is None:                       # aucun aéroport joignable par la route
        final, excluded = first, []
        all_missing = list(missing)
        kept_with_ferry = [c.airport.iata for c in first
                           if checked.get(c.airport.iata) is True]
    note = {"checked": {k: (FERRY_UNKNOWN if v is None else v)
                        for k, v in checked.items()},
            "excluded": [{"iata": c.airport.iata, "name": c.airport.name,
                          "reason": c.reason, "drive_min": c.drive_min}
                         for c in excluded],
            "kept_with_ferry": kept_with_ferry}
    return final, all_missing, note


def harvest(origin: tuple[float, float], client, country_lang: str | None = None,
            *, airports_list: list[Airport] | None = None) -> tuple[list[dict], dict]:
    """POI `airport` d'un logement selon la règle V2-96, et la trace du choix.

    Lit le fichier local (aucun appel OurAirports), calcule les temps de route des
    candidats (OSRM), retrouve leurs objets OSM (UNE requête Overpass) puis applique
    `choose`. LÈVE si Overpass échoue (la catégorie passe en échec, ré-essayable comme
    toute catégorie, M-18). Les POI rendus ont la forme de la moisson OSM
    (`source='osm'`, `source_ref`), `completion_meta._airport` porte le motif."""
    from . import overpass   # noqa: PLC0415
    all_airports = airports_list if airports_list is not None else load_airports()
    cands = shortlist(origin, all_airports)
    trace: dict = {"source": source_header() if airports_list is None else "fourni",
                   "candidates": [a.iata for a in cands]}
    if not cands:
        trace["chosen"] = []
        return [], trace
    timeout_s = settings.overpass_timeout_s
    # Chemin CLI (`python -m enrich.pipeline`) : aucun client fourni — on en ouvre un,
    # et on le ferme (même règle que `fetch_grouped`). Un client passé n'est pas fermé.
    owned = client is None
    if owned:
        import httpx  # noqa: PLC0415
        client = httpx.Client(timeout=timeout_s + 10)
    try:
        elements = overpass._post_overpass(client, build_osm_query(cands, timeout_s),
                                           timeout_s=timeout_s)
        matched = match_osm(cands, elements)
        drive, unreachable = _drive_table(origin, matched, client)
        # V2-112b : un aéroport INJOIGNABLE par la route (point rabattu au-delà du seuil)
        # sort du classement AVANT la règle — jamais repêché par l'estimation à vol
        # d'oiseau, qui reste réservée au temps inconnu (service muet). La règle se joue
        # sur les candidats restants (les suivants entrent alors en jeu).
        reachable = [a for a in matched if a.iata not in unreachable]
        # V2-112 : un appel `route` par aéroport que la règle retient (mode « ferry »).
        final, missing, ferry = choose_by_road(
            origin, reachable, drive,
            lambda a: route_uses_ferry(origin, a.access or (a.lat, a.lon), client))
    finally:
        if owned:
            client.close()
    trace["not_in_osm"] = [{"iata": c.airport.iata, "name": c.airport.name,
                            "reason": c.reason} for c in missing]
    trace["military"] = [a.iata for a in matched if a.military]
    if unreachable:
        # V2-112b : écartés comme injoignables par la route, avec la distance (m) entre
        # le point demandé et le point de route où le service s'est rabattu.
        trace["unreachable"] = [{"iata": a.iata, "name": a.name, "snap_m": unreachable[a.iata]}
                                for a in matched if a.iata in unreachable]
    # V2-112 : mode de l'itinéraire de chaque aéroport retenu à un tour de la règle
    # (« inconnu » = routage muet : comportement d'avant), aéroports écartés pour ferry,
    # aéroports gardés malgré le ferry (aucun autre joignable par la route).
    trace["ferry"] = ferry["checked"]
    if ferry["excluded"]:
        trace["ferry_excluded"] = ferry["excluded"]
    if ferry["kept_with_ferry"]:
        trace["ferry_kept"] = ferry["kept_with_ferry"]
    by_sea = set(ferry["kept_with_ferry"])
    trace["chosen"] = [{"iata": c.airport.iata, "reason": c.reason,
                        "drive_min": c.drive_min, "crow_km": c.crow_km,
                        "pax": c.airport.pax}
                       for c in final]
    pois: list[dict] = []
    for c in final:
        p = overpass._element_to_poi(c.airport.osm, origin[0], origin[1], country_lang)
        if p is None:
            continue
        p.pop("_tags", None)
        meta = choice_meta(c)
        if c.airport.iata in by_sea:
            # Joignable seulement par ferry : la fiche ne dira pas « en voiture ».
            meta["ferry"] = True
        if c.airport.access:
            # La fiche se pose à l'aérogare (point OSM) : c'est là que le voyageur va,
            # et le temps affiché par le guide est celui de la route réelle.
            p["lat"], p["lon"] = c.airport.access
            p["crow_m"] = overpass.haversine_m(origin[0], origin[1], *c.airport.access)
            meta["position"] = "terminal"
        else:
            meta["position"] = "aerodrome"
        p["completion_meta"] = {**(p.get("completion_meta") or {}), "_airport": meta}
        pois.append(p)
    return pois, trace
