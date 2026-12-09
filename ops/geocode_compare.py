#!/usr/bin/env python3
"""Ce qu'un autre géocodeur SAUVERAIT — mesure en LECTURE SEULE (V2-115).

Depuis V2-113/V2-114, une adresse trouvée sur le web qu'on ne sait pas placer est ABANDONNÉE
(plus jamais posée au mauvais endroit). Le défaut restant est la PERTE : des recherches web
payées dont le résultat est jeté. Ce script mesure, adresse par adresse, ce que des
géocodeurs nationaux (ou Photon) placeraient là où le chemin actuel (Nominatim) échoue.
Il ne change RIEN : la décision de brancher un autre géocodeur se prend sur ses chiffres.

Pour chaque adresse :
  1. le CHEMIN ACTUEL de sa passe, rejoué tel quel par les fonctions du pipeline (aucune
     écriture) : placée ou non, précision, motif du refus ;
  2. chaque CANDIDAT du pays : trouvé ou non, précision selon l'indicateur du service,
     distance au point de collecte du fait (`area_facts.geom`) et, quand le chemin actuel
     place aussi l'adresse, écart entre les deux positions.

Puis un total par pays, par passe et par service : placées par le chemin actuel ; GAIN
(perdues, placées par le service à la rue ou au numéro à moins de 15 km du point) ;
DÉSACCORD (placées par les deux à plus de 500 m l'une de l'autre — à lire à l'œil, c'est là
que se cachent les faux positifs) ; perdues pour tout le monde.

Garanties : base ouverte en transaction LECTURE SEULE, refermée avant tout appel réseau ;
aucun appel au modèle (coût nul) ; au plus une requête par seconde et par service (3 s pour
GeoAdmin) ; Nominatim garde sa propre file (`geocode._nominatim_get`) ; un service en
erreur est noté et n'arrête pas le passage (trois erreurs de suite : mis hors jeu pour le
reste du passage) ; `User-Agent` = celui du dépôt (`settings.user_agent`).

Ce que le rejeu NE couvre PAS (il faudrait la moisson du guide) : l'appariement par NOM
contre les POI moissonnés (loueurs exceptés, toutes les passes l'essaient AVANT de géocoder),
le repli OSM par tag des activités, l'anti-empilement, les plafonds et budgets de géocodage.
Le baby-sitting n'est pas rejoué : il ne géocode rien (fiche posée au point du logement).

Usage (sur le serveur, dans le venv de l'app) :

    PY=/opt/casaguide/.venv/bin/python; P=/opt/casaguide/ops/geocode_compare.py
    sudo -u casaguide $PY $P --country ES --types markets,estancos --limit 50
    sudo -u casaguide $PY $P --save /tmp/geocode_compare.json        # réponses BRUTES
    $PY $P --addresses adresses.txt                                    # sans base

Fichier `--addresses` : une adresse par ligne, champs facultatifs séparés par « | » :
    adresse | passe | lat,lon du point | commune | pays
(`#` = commentaire). Sans point, le repère est le centre de la commune (Nominatim) — à
signaler dans toute lecture des distances.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                       # ops/ (import opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))    # backend/ (import enrich.*)
import opsenv  # noqa: E402

GAIN_MAX_M = 15000      # un service « sauve » une adresse à moins de 15 km du point
DISAGREE_M = 500        # au-delà, les deux positions se contredisent
PRECISE = frozenset({"numero", "rue"})
MAX_CONSECUTIVE_ERRORS = 3

# Passes qui portent des adresses : fait de secteur → (clé des éléments, chemin rejoué).
# Le baby-sitting (`babysitters`) n'y est pas : il ne géocode rien. La chicha
# (`shisha_bars`) non plus : rubrique supprimée par défaut (V2-96).
PASSES: dict[str, tuple[str, str]] = {
    "rental_web": ("renters", "rental"),
    "markets": ("markets", "market"),
    "estancos": ("estancos", "web_place"),
    "tobacco_shops": ("shops", "web_place"),
    "local_commerces": ("commerces", "web_place"),
    "activities": ("activities", "activity"),
}


# ── Découpage d'adresse pour les CANDIDATS (pur) ─────────────────────────────
#
# Constat (9/12, CartoCiudad) : « Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona »
# ne rend RIEN, « Carrer de Sardenya 209, Barcelona » rend le portail 209. Les candidats
# reçoivent donc une requête NETTOYÉE (rue + numéro, commune). `geocode.split_address`
# n'est pas réutilisé : il perd « 209 bis » et lit « A-2233 » comme un code postal — ce
# sont des propriétés du chemin ACTUEL, qu'on mesure, pas qu'on corrige ici.
_ROAD_RE = re.compile(r"\b([A-Z]{1,3}-\d{1,4}[A-Z]?)\b")
_KM_RE = re.compile(r"\bkm\.?\s*(\d+)(?:\.\d+)?", re.IGNORECASE)
_ROAD_HINT_RE = re.compile(r"\b(ctra|carretera|km|route|nationale|strada)\b", re.IGNORECASE)
_POSTCODE_RE = re.compile(r"\b(\d{4,5})\b")
_NUM_SEG_RE = re.compile(r"^(?:n[º°o]\.?\s*)?(\d+)\s*(?:[a-z]|bis|ter)?$", re.IGNORECASE)
_TRAIL_NUM_RE = re.compile(r"^(.*?[^\d\s])\s+(\d+)\s*(?:[a-z]|bis|ter)?$", re.IGNORECASE)
_LEAD_NUM_RE = re.compile(r"^(\d+)\s*(?:bis|ter|[a-z])?\s+(\D.*)$", re.IGNORECASE)
_STREET_WORD_RE = re.compile(
    r"\b(calle|c/|carrer|avenida|avda|avinguda|plaza|pla[çc]a|paseo|passeig|camino|cam[ií]|"
    r"traves[ií]a|rue|route|avenue|chemin|boulevard|bd|place|all[ée]e|impasse|quai|"
    r"strasse|stra[sß]e|gasse|weg|platz|via|viale|piazza|corso)\b", re.IGNORECASE)
_NOISE_RE = re.compile(
    r"^(urbanizaci[oó]n|urb\.?|edificio|edif\.?|residencial|local|bajo|planta|piso|"
    r"puerta|lieu-dit|zona|pol[ií]gono|km\b)", re.IGNORECASE)


def parse_address(address: str, city: str | None = None) -> dict:
    """`{"street", "number", "road", "km", "postcode", "city"}` d'une adresse libre (PUR).
    Mentions entre parenthèses, « local N », « Edificio X » et province retirés ; une
    route à point kilométrique (« Ctra. N-332, km 169 ») donne `road`/`km`."""
    text = re.sub(r"\([^)]*\)", " ", address or "")
    text = re.sub(r"(\d),(\d)", r"\1.\2", text)        # « km 10,3 » n'est pas deux segments
    road = km = None
    if _ROAD_HINT_RE.search(text):
        m = _ROAD_RE.search(text)
        k = _KM_RE.search(text)
        if m:
            road = m.group(1)
            km = int(k.group(1)) if k else None
    segs = [re.sub(r"\s+", " ", s).strip(" .") for s in text.split(",")]
    segs = [s for s in segs if s]
    postcode = town = None
    head: list[str] = []                               # segments AVANT le code postal
    for i, seg in enumerate(segs):
        bare = _ROAD_RE.sub(" ", seg)                  # « A-2233 » n'est pas un code postal
        m = _POSTCODE_RE.search(bare)
        if m and not _NUM_SEG_RE.match(seg) and not _KM_RE.search(seg):
            postcode = m.group(1)
            rest = (bare[:m.start()] + bare[m.end():]).strip(" -")
            town = rest or (segs[i + 1] if i + 1 < len(segs) else None)
            break
        head.append(seg)
    if postcode is None and len(head) > 1:
        town = head.pop()                              # « …, Barcelona » sans code postal
    useful = [s for s in head if not _NOISE_RE.match(s)]
    street = number = None
    number_first = False
    # La RUE : un segment « 1 route de Saint-Saturnin » (numéro en tête) d'abord, puis un
    # segment qui porte un mot de voie, sinon le premier — « Pharmacie Puyjoursain, 1 route
    # de … » ou « Le Gurp, route de l'océan » ne prennent pas le nom du lieu pour la rue.
    lead = next((s for s in useful
                 if _LEAD_NUM_RE.match(s) and not _NUM_SEG_RE.match(s)), None)
    typed = next((s for s in useful if _STREET_WORD_RE.search(s)), None)
    pick = lead or typed or (useful[0] if useful else None)
    if pick is not None:
        if pick is lead:
            m = _LEAD_NUM_RE.match(pick)
            street, number, number_first = m.group(2).strip(), int(m.group(1)), True
        else:
            t = _TRAIL_NUM_RE.match(pick)
            street, number = (t.group(1).strip(), int(t.group(2))) if t else (pick, None)
            nxt = useful.index(pick) + 1
            if number is None and nxt < len(useful) and _NUM_SEG_RE.match(useful[nxt]):
                number = int(_NUM_SEG_RE.match(useful[nxt]).group(1))
    return {"street": street, "number": number, "number_first": number_first,
            "road": road, "km": km, "postcode": postcode, "city": (town or city or None)}


def query_text(parts: dict, *, with_postcode: bool = False) -> str:
    """Requête libre nettoyée : « rue numéro, [CP] commune » ou « N-332 km 169, commune »."""
    if parts.get("road"):
        head = parts["road"] + (f" km {parts['km']}" if parts.get("km") is not None else "")
    else:
        pair = (parts.get("street"), parts.get("number"))
        if parts.get("number_first"):
            pair = pair[::-1]                          # « 18 rue du Huit Mai »
        head = " ".join(str(x) for x in pair if x)
    tail = " ".join(x for x in ((parts.get("postcode") if with_postcode else None),
                                parts.get("city")) if x)
    return ", ".join(x for x in (head, tail) if x)


# ── Distances ────────────────────────────────────────────────────────────────

def haversine_m(lat1, lon1, lat2, lon2) -> float:
    from enrich import overpass   # même formule que le pipeline
    return overpass.haversine_m(lat1, lon1, lat2, lon2)


# ── Lecture des réponses des services (PUR, testé sur réponses réelles) ─────

def _wkt_point(wkt: str | None) -> tuple[float, float] | None:
    """Un point d'une géométrie WKT CartoCiudad (`POINT`, `LINESTRING`, `MULTILINESTRING`) :
    le sommet du MILIEU de la liste — un point SUR la rue, pas un centroïde hors voie."""
    pts = re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", wkt or "")
    if not pts:
        return None
    lon, lat = pts[len(pts) // 2]
    return float(lat), float(lon)


def cartociudad_precision(item: dict, parts: dict) -> str:
    """`type` CartoCiudad (Guía técnica, § Geocoder) → précision. `portal` = portail OU point
    kilométrique : « numero » si son numéro est celui demandé, « rue » sinon (le service rend
    le portail VOISIN quand le numéro manque : « La Niña 7 » → 6). `callejero`/`carreteras`
    = la voie entière → « rue ». Code postal, commune, population → « localite ». Topónimo,
    expendeduría, borne… → « autre » (un point, mais pas une adresse)."""
    t = (item.get("type") or "").lower()
    if t == "portal":
        want = parts.get("km") if parts.get("road") else parts.get("number")
        return "numero" if want is not None and item.get("portalNumber") == want else "rue"
    if t in ("callejero", "carreteras", "carretera"):
        return "rue"
    if t in ("codpost", "municipio", "poblacion", "provincia", "comunidad autonoma"):
        return "localite"
    return "autre"


def geoadmin_precision(body: dict, res: dict, parts: dict) -> str:
    """GeoAdmin (`origins=address`) : une adresse du registre officiel des bâtiments. Mais
    une recherche FLOUE (`"fuzzy": "true"`, poids > 1000 — doc « weight > 1000 indicates fuzzy
    search results ») rend une AUTRE rue (« Rue du Bourg 5, Sion » → « Rue du Parc 1 »,
    relevé du 9/12) : « approx », jamais précise."""
    attrs = res.get("attrs") or {}
    weight = res.get("weight") or attrs.get("weight") or 0
    if str(body.get("fuzzy")).lower() == "true" or (isinstance(weight, (int, float))
                                                    and weight > 1000):
        return "approx"
    if attrs.get("origin") != "address":
        return "localite"
    want = parts.get("number")
    return "numero" if want is None or attrs.get("num") == want else "rue"


_GEOPF_TYPES = {"housenumber": "numero", "street": "rue",
                "locality": "localite", "municipality": "localite"}


def geopf_precision(props: dict) -> str:
    """Géoplateforme : `properties.type` (housenumber / street / locality / municipality)."""
    return _GEOPF_TYPES.get(props.get("type") or "", "autre")


def photon_precision(props: dict) -> str:
    """Photon (GeocodeJSON) : `type` house / street / … . NON VÉRIFIÉ sur une réponse réelle
    (API injoignable depuis le poste le 9/12) : lu d'après la documentation."""
    t = (props.get("type") or "").lower()
    if t == "house" or props.get("housenumber"):
        return "numero"
    if t == "street" or props.get("osm_key") == "highway":
        return "rue"
    if t in ("city", "district", "locality", "county", "state", "country"):
        return "localite"
    return "autre"


# ── Services candidats ───────────────────────────────────────────────────────

@dataclass
class Throttle:
    """Au plus une requête par `interval_s` (horloge et sommeil injectables)."""
    interval_s: float
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.monotonic
    last: float = field(default=-1e9)

    def wait(self) -> None:
        delay = self.interval_s - (self.now() - self.last)
        if delay > 0:
            self.sleep(delay)
        self.last = self.now()


class Service:
    name = ""
    countries: frozenset | None = None     # None = tous pays
    interval_s = 1.0

    def __init__(self, client: httpx.Client, sleep=time.sleep, now=time.monotonic):
        self.client = client
        self.throttle = Throttle(self.interval_s, sleep, now)
        self.consecutive_errors = 0

    def serves(self, cc: str) -> bool:
        return self.countries is None or cc.upper() in self.countries

    def get(self, url: str, params: dict, raw: list) -> object:
        """GET poli, réponse BRUTE consignée dans `raw` ; lève sur erreur HTTP/réseau."""
        from enrich.settings import settings
        self.throttle.wait()
        entry = {"url": url, "params": params,
                 "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
        raw.append(entry)
        try:
            resp = self.client.get(url, params=params,
                                   headers={"User-Agent": settings.user_agent})
        except httpx.HTTPError as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"[:200]
            raise
        entry["status"] = resp.status_code
        try:
            entry["body"] = resp.json()
        except ValueError:
            entry["body"] = resp.text[:2000]
        if resp.status_code != 200:
            raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request,
                                        response=resp)
        return entry["body"]

    def locate(self, parts: dict, ref: tuple, raw: list) -> dict:   # pragma: no cover
        raise NotImplementedError


def _found(lat, lon, precision, label, muni=None) -> dict:
    return {"found": True, "lat": float(lat), "lon": float(lon), "precision": precision,
            "label": label, "muni": muni}


NOT_FOUND = {"found": False, "lat": None, "lon": None, "precision": None, "label": None,
             "muni": None}


class CartoCiudad(Service):
    name, countries, interval_s = "cartociudad", frozenset({"ES"}), 1.0
    BASE = "https://www.cartociudad.es/geocoder/api/geocoder"

    def locate(self, parts, ref, raw):
        if parts.get("road"):
            q = parts["road"] + (f" {parts['km']}" if parts.get("km") is not None else "")
        else:
            q = query_text(parts)
        if not q:
            return dict(NOT_FOUND)
        body = self.get(f"{self.BASE}/candidates", {"q": q, "limit": 5}, raw)
        return self.read(body, parts, lambda it: self.get(
            f"{self.BASE}/find", {"id": it["id"], "type": it["type"]}, raw))

    @staticmethod
    def read(body, parts, find=None) -> dict:
        """Premier candidat (ordre du service). Une VOIE entière (`callejero`) arrive sans
        coordonnées (`lat = lng = 0`) : `find` rend sa géométrie (`find` injecté)."""
        items = body if isinstance(body, list) else []
        if not items:
            return dict(NOT_FOUND)
        it = items[0]
        prec = cartociudad_precision(it, parts)
        lat, lon = it.get("lat") or 0, it.get("lng") or 0
        if not lat and not lon:
            if find is None:
                return dict(NOT_FOUND)
            pt = _wkt_point((find(it) or {}).get("geom"))
            if pt is None:
                return dict(NOT_FOUND)
            lat, lon = pt
        return _found(lat, lon, prec, it.get("address"), it.get("muni"))


class GeoAdmin(Service):
    name, countries, interval_s = "geoadmin", frozenset({"CH", "LI"}), 3.0
    URL = "https://api3.geo.admin.ch/rest/services/ech/SearchServer"

    def locate(self, parts, ref, raw):
        text = " ".join(query_text(parts, with_postcode=True).replace(",", " ").split()[:10])
        if not text:
            return dict(NOT_FOUND)
        body = self.get(self.URL, {"type": "locations", "origins": "address",
                                   "searchText": text, "sr": 4326, "limit": 3}, raw)
        return self.read(body, parts)

    @staticmethod
    def read(body, parts) -> dict:
        res = (body or {}).get("results") or [] if isinstance(body, dict) else []
        if not res:
            return dict(NOT_FOUND)
        a = res[0].get("attrs") or {}
        label = re.sub(r"<[^>]+>", "", a.get("label") or "")
        return _found(a["lat"], a["lon"], geoadmin_precision(body, res[0], parts), label)


class Geoplateforme(Service):
    name, countries, interval_s = "geoplateforme", frozenset({"FR"}), 1.0
    URL = "https://data.geopf.fr/geocodage/search"

    def locate(self, parts, ref, raw):
        q = query_text(parts, with_postcode=True)
        if not q:
            return dict(NOT_FOUND)
        return self.read(self.get(self.URL, {"q": q, "limit": 1}, raw))

    @staticmethod
    def read(body) -> dict:
        feats = (body or {}).get("features") or [] if isinstance(body, dict) else []
        if not feats:
            return dict(NOT_FOUND)
        p = feats[0].get("properties") or {}
        lon, lat = feats[0]["geometry"]["coordinates"][:2]
        c = _found(lat, lon, geopf_precision(p), p.get("label"), p.get("city"))
        c["score"] = p.get("score")
        return c


class Photon(Service):
    name, countries, interval_s = "photon", None, 1.0
    URL = "https://photon.komoot.io/api/"

    def locate(self, parts, ref, raw):
        q = query_text(parts, with_postcode=True)
        if not q:
            return dict(NOT_FOUND)
        params = {"q": q, "limit": 1}
        if ref and ref[0] is not None:
            params.update({"lat": round(ref[0], 5), "lon": round(ref[1], 5)})
        return self.read(self.get(self.URL, params, raw))

    @staticmethod
    def read(body) -> dict:
        feats = (body or {}).get("features") or [] if isinstance(body, dict) else []
        if not feats:
            return dict(NOT_FOUND)
        p = feats[0].get("properties") or {}
        lon, lat = feats[0]["geometry"]["coordinates"][:2]
        label = ", ".join(str(x) for x in (p.get("name"), p.get("street"), p.get("housenumber"),
                                           p.get("city")) if x)
        return _found(lat, lon, photon_precision(p), label, p.get("city"))


SERVICE_CLASSES = (CartoCiudad, GeoAdmin, Geoplateforme, Photon)


def ask_service(svc: Service, parts: dict, ref: tuple) -> tuple[dict, list]:
    """Interroge un service SANS jamais lever : `(candidat, réponses brutes)`. Une erreur est
    notée (`status='erreur'`) ; trois de suite mettent le service hors jeu."""
    raw: list = []
    if svc.consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
        return {**NOT_FOUND, "status": "hors_jeu"}, raw
    try:
        cand = svc.locate(parts, ref, raw)
    except Exception as exc:  # noqa: BLE001 — un service en erreur n'arrête pas le passage
        svc.consecutive_errors += 1
        return {**NOT_FOUND, "status": "erreur",
                "error": f"{type(exc).__name__}: {exc}"[:160]}, raw
    svc.consecutive_errors = 0
    return {**cand, "status": "ok"}, raw


# ── Chemin ACTUEL, rejoué sans écrire ────────────────────────────────────────

@contextlib.contextmanager
def trace_geocode(log: list):
    """Consigne chaque appel à `geocode.geocode` (requête, précision, position ou erreur)
    pendant le bloc. Rien n'est modifié sur disque : le pipeline appelle `geocode.geocode`
    par l'attribut du module (et `geocode_place` par le nom global du module), les deux
    voient l'enveloppe le temps du bloc, puis la fonction d'origine est rétablie."""
    from enrich import geocode
    real = geocode.geocode

    def traced(*args, **kw):
        q = kw.get("address") or ", ".join(
            str(kw[k]) for k in ("street", "postalcode", "city") if kw.get(k))
        try:
            r = real(*args, **kw)
        except geocode.GeocodeError as exc:
            log.append({"query": q, "error": str(exc)[:160]})
            raise
        log.append({"query": q, "accuracy": r.get("accuracy"), "lat": r["lat"],
                    "lon": r["lon"], "locality": r.get("locality")})
        return r

    geocode.geocode = traced
    try:
        yield
    finally:
        geocode.geocode = real


def _prop_of(case: "Case") -> dict:
    """La fiche minimale que les fonctions de placement lisent. Le point = point de collecte
    du fait ; la commune = `area_facts.admin_area` (commune officielle). En production, la
    saisie du logement peut différer : c'est la limite assumée du rejeu."""
    return {"id": None, "city": case.city, "country_code": case.country,
            "lat": case.ref[0], "lon": case.ref[1], "place_label": case.label or case.city,
            "official_commune": case.city}


def _precision_at(trace: list, lat, lon) -> str | None:
    for t in reversed(trace):
        if t.get("lat") is not None and abs(t["lat"] - lat) < 1e-9 \
                and abs(t["lon"] - lon) < 1e-9:
            return t.get("accuracy")
    return None


def replay_current(case: "Case", client: httpx.Client, centres: dict) -> dict:
    """Rejoue le chemin de placement de la passe, à l'identique (fonctions du pipeline).
    Renvoie `{"placed", "lat", "lon", "precision", "motif", "trace"}`."""
    from enrich import geocode, pipeline
    from enrich.settings import settings
    prop, item, cc = _prop_of(case), case.item, case.country
    origin = case.ref
    trace: list = []
    out = {"placed": False, "lat": None, "lon": None, "precision": None, "motif": None,
           "trace": trace}
    kind = PASSES[case.pass_][1]
    if kind == "web_place":
        key = (case.city, cc)
        if key not in centres:                      # hors trace : ce n'est pas l'adresse
            centres[key] = pipeline._commune_center(prop, client)
    with geocode.request_cache(), trace_geocode(trace):
        if kind == "rental":
            # `_discover_web_rentals` : l'adresse libre, AUCUNE garde de précision ni de
            # distance — tout résultat est posé.
            try:
                geo = geocode.geocode(address=case.address, country_code=cc, client=client)
                pos, prec = (geo["lat"], geo["lon"]), geo.get("accuracy")
            except geocode.GeocodeError:
                pos, out["motif"] = None, "adresse non géocodable"
        elif kind == "market":
            lat, lon = pipeline._resolve_market_position(item, prop, client)
            pos = (lat, lon) if lat is not None else None
            prec = None
        elif kind == "web_place":
            why: list = []
            kw = {"allow_centre_fallback": case.pass_ == "local_commerces"}
            if case.pass_ == "tobacco_shops":
                kw["max_home_m"] = settings.tobacco_shop_radius_m
            got = pipeline._geocode_local_commerce(
                {**item, "place_address": case.address}, prop, centres[(case.city, cc)],
                client, origin, why=why, **kw)
            pos = (got[0], got[1]) if got else None
            prec = None
            if got and got[3] and centres[(case.city, cc)] == (got[0], got[1]):
                prec = "centre de commune"
            if not got:
                out["motif"] = {"far": "trouvée trop loin du point",
                                "unplaced": "aucune position acceptable"}.get(
                                    why[-1] if why else "", "aucune position acceptable")
        else:  # activity — moisson et repli OSM absents : étapes 2 et 3 seules
            got = pipeline._position_activity(item, [], prop, origin, client,
                                              osm_places=None)
            pos = (got[0], got[1]) if got else None
            prec = None
    if pos is None:
        if out["motif"] is None:
            out["motif"] = _motif_from_trace(trace, kind)
        return out
    out.update(placed=True, lat=pos[0], lon=pos[1])
    out["precision"] = prec or _precision_at(trace, *pos) or (
        "coordonnées de la source" if kind == "market" else None)
    return out


def _motif_from_trace(trace: list, kind: str) -> str:
    if not trace:
        return "aucune rue exploitable (non interrogé)"
    last_ok = [t for t in trace if "accuracy" in t]
    if not last_ok:
        return "adresse non géocodable"
    acc = last_ok[-1]["accuracy"]
    if acc == "city":
        return "position non fiable (précision ville)"
    if acc == "mismatch":
        return "position non fiable (autre commune)"
    return "position non fiable (trop loin)" if kind != "activity" else \
        "position non fiable (centroïde ou trop loin)"


# ── Classement (PUR, testé) ──────────────────────────────────────────────────

def service_places(cand: dict, ref: tuple) -> bool:
    """Le service « place » : position à la rue ou au numéro, à moins de 15 km du point."""
    if not cand.get("found") or cand.get("precision") not in PRECISE:
        return False
    if ref is None or ref[0] is None:
        return False
    return haversine_m(ref[0], ref[1], cand["lat"], cand["lon"]) <= GAIN_MAX_M


def classify(current: dict, cand: dict, ref: tuple) -> str:
    """`gain` | `desaccord` | `accord` | `actuel_seul` | `perdu` (perdue par les deux)."""
    svc = service_places(cand, ref)
    if current.get("placed"):
        if not svc:
            return "actuel_seul"
        gap = haversine_m(current["lat"], current["lon"], cand["lat"], cand["lon"])
        return "desaccord" if gap > DISAGREE_M else "accord"
    return "gain" if svc else "perdu"


@dataclass
class Case:
    country: str
    pass_: str
    address: str
    city: str | None
    ref: tuple                 # (lat, lon) du point de collecte
    item: dict = field(default_factory=dict)
    source: str = ""           # id du fait, ou « ligne N »
    label: str | None = None
    ref_note: str = "point de collecte"


def totals(results: list[dict]) -> dict:
    """{(pays, passe, service): compteurs} + {(pays, passe, '*'): personne}."""
    out: dict = {}
    for r in results:
        key0 = (r["country"], r["pass"])
        anyone = r["current"]["placed"]
        for name, s in r["services"].items():
            row = out.setdefault((*key0, name), {"n": 0, "actuel": 0, "gain": 0,
                                                 "desaccord": 0, "perdu": 0, "erreur": 0})
            row["n"] += 1
            row["actuel"] += int(r["current"]["placed"])
            row[s["verdict"]] = row.get(s["verdict"], 0) + (
                1 if s["verdict"] in ("gain", "desaccord", "perdu") else 0)
            row["erreur"] += int(s["candidate"].get("status") != "ok")
            anyone = anyone or s["verdict"] == "gain"
        tot = out.setdefault((*key0, "*"), {"n": 0, "actuel": 0, "personne": 0})
        tot["n"] += 1
        tot["actuel"] += int(r["current"]["placed"])
        tot["personne"] += int(not anyone)
    return out


# ── Entrées ──────────────────────────────────────────────────────────────────

def open_readonly(dsn: str):
    """Connexion en LECTURE SEULE : toute transaction s'ouvre `BEGIN READ ONLY` (psycopg) —
    une écriture lèverait `ReadOnlySqlTransaction`."""
    import psycopg
    from psycopg.rows import dict_row
    conn = psycopg.connect(dsn, row_factory=dict_row)
    conn.read_only = True
    return conn


def _item_address(pass_: str, item: dict) -> str | None:
    if pass_ == "rental_web" or pass_ == "markets":
        return (item.get("address") or "").strip() or None
    if pass_ == "activities":
        addr = (item.get("place_address") or "").strip()
        if addr:
            return addr
        place = (item.get("place_name") or "").strip()
        return f"{place}, {item.get('place_city') or ''}".strip(" ,") if place else None
    return (item.get("place_address") or "").strip() or None


def load_cases(conn, country: str | None, types: list[str], limit: int | None) -> list[Case]:
    """Faits de secteur EN VIGUEUR des passes à adresses → une `Case` par adresse."""
    sql = ("SELECT id::text AS id, country_code, admin_area, fact_type, content, "
           "ST_Y(geom) AS lat, ST_X(geom) AS lon FROM area_facts "
           "WHERE superseded_at IS NULL AND geom IS NOT NULL AND fact_type = ANY(%s)")
    params: list = [types]
    if country:
        sql += " AND country_code = %s"
        params.append(country.upper())
    rows = conn.execute(sql + " ORDER BY country_code, admin_area, fact_type, id",
                        params).fetchall()
    cases: list[Case] = []
    for row in rows:
        items_key = PASSES[row["fact_type"]][0]
        for item in (row["content"] or {}).get(items_key) or []:
            addr = _item_address(row["fact_type"], item)
            if not addr:
                continue
            cases.append(Case(country=row["country_code"].strip().upper(),
                              pass_=row["fact_type"], address=addr, city=row["admin_area"],
                              ref=(row["lat"], row["lon"]), item=item,
                              source=f"fait {row['id'][:8]}"))
            if limit and len(cases) >= limit:
                return cases
    return cases


def parse_addresses_file(text: str, default_pass: str, default_cc: str) -> list[dict]:
    """Lignes `adresse | passe | lat,lon | commune | pays` (champs facultatifs). PUR."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        f = [x.strip() for x in line.split("|")] + [""] * 4
        ref = None
        if f[2]:
            lat, lon = (float(x) for x in f[2].split(","))
            ref = (lat, lon)
        pass_ = f[1] or default_pass
        if pass_ not in PASSES:
            raise ValueError(f"ligne {n} : passe inconnue {pass_!r}")
        out.append({"line": n, "address": f[0], "pass": pass_, "ref": ref,
                    "city": f[3] or None, "country": (f[4] or default_cc).upper()})
    return out


def cases_from_lines(lines: list[dict], client: httpx.Client) -> list[Case]:
    from enrich import geocode
    cases = []
    for ln in lines:
        city = ln["city"] or parse_address(ln["address"])["city"]
        ref, note = ln["ref"], "point fourni"
        if ref is None:
            got = geocode.coarse_locate(city=city, country_code=ln["country"], client=client)
            ref = (got["lat"], got["lon"]) if got else (None, None)
            note = "centre de la commune (Nominatim)"
        addr = ln["address"]
        item = {"name": addr, "address": addr, "place_address": addr}
        if ln["pass"] == "activities":
            item.update(place_name=addr.split(",")[0].strip(), place_city=city or "")
        cases.append(Case(country=ln["country"], pass_=ln["pass"], address=addr, city=city,
                          ref=ref, item=item, source=f"ligne {ln['line']}", ref_note=note))
    return cases


# ── Passage ──────────────────────────────────────────────────────────────────

def _km(m: float | None) -> str:
    if m is None:
        return "—"
    return f"{m / 1000:.1f} km".replace(".", ",") if m >= 1000 else f"{m:.0f} m"


def run(cases: list[Case], client: httpx.Client, services: list[Service],
        out=print) -> list[dict]:
    results: list[dict] = []
    centres: dict = {}
    for case in cases:
        try:
            current = replay_current(case, client, centres)
        except Exception as exc:  # noqa: BLE001 — Nominatim en erreur : noté, on continue
            current = {"placed": False, "lat": None, "lon": None, "precision": None,
                       "motif": f"chemin actuel en erreur ({type(exc).__name__})",
                       "trace": []}
        parts = parse_address(case.address, case.city)
        res = {"country": case.country, "pass": case.pass_, "address": case.address,
               "source": case.source, "ref": case.ref, "ref_note": case.ref_note,
               "parts": parts, "current": current, "services": {}}
        for svc in services:
            if not svc.serves(case.country):
                continue
            cand, raw = ask_service(svc, parts, case.ref)
            if cand.get("found") and case.ref[0] is not None:
                cand["dist_ref_m"] = round(haversine_m(case.ref[0], case.ref[1],
                                                       cand["lat"], cand["lon"]))
                if current["placed"]:
                    cand["gap_m"] = round(haversine_m(current["lat"], current["lon"],
                                                      cand["lat"], cand["lon"]))
            verdict = (classify(current, cand, case.ref) if cand.get("status") == "ok"
                       else "erreur")          # une erreur n'est pas une perte constatée
            res["services"][svc.name] = {"candidate": cand, "verdict": verdict, "raw": raw}
        results.append(res)
        _print_case(res, out)
    return results


def _print_case(r: dict, out) -> None:
    c = r["current"]
    out(f"[{r['country']}] {r['pass']} · {r['address']}  ({r['source']}, repère : "
        f"{r['ref_note']})")
    if c["placed"]:
        d = haversine_m(r["ref"][0], r["ref"][1], c["lat"], c["lon"]) \
            if r["ref"][0] is not None else None
        out(f"    actuel      : placée ({c['precision'] or '?'}) à {_km(d)} du repère")
    else:
        out(f"    actuel      : PERDUE — {c['motif']}")
    for name, s in r["services"].items():
        k = s["candidate"]
        if k.get("status") != "ok":
            out(f"    {name:<12}: {k.get('status')} {k.get('error') or ''}".rstrip())
            continue
        if not k["found"]:
            out(f"    {name:<12}: rien → {s['verdict'].upper()}")
            continue
        gap = f", écart {_km(k['gap_m'])} avec l'actuel" if "gap_m" in k else ""
        out(f"    {name:<12}: {k['precision']} « {k['label']} » à {_km(k.get('dist_ref_m'))}"
            f" du repère{gap} → {s['verdict'].upper()}")


def print_totals(results: list[dict], out=print) -> None:
    t = totals(results)
    out("")
    out("TOTAUX — pays · passe · service : adresses, placées par l'actuel, GAIN, "
        "DÉSACCORD, perdues par les deux, erreurs du service")
    for key in sorted(k for k in t if k[2] != "*"):
        r = t[key]
        out(f"  {key[0]} · {key[1]:<15} · {key[2]:<13} : {r['n']:>3} adr., actuel "
            f"{r['actuel']:>3}, GAIN {r['gain']:>3}, DÉSACCORD {r['desaccord']:>3}, "
            f"perdues {r['perdu']:>3}, erreurs {r['erreur']:>3}")
    for key in sorted(k for k in t if k[2] == "*"):
        r = t[key]
        out(f"  {key[0]} · {key[1]:<15} · tous services   : {r['n']:>3} adr., actuel "
            f"{r['actuel']:>3}, placées par PERSONNE {r['personne']:>3}")


def build_services(client, names: list[str] | None, sleep=time.sleep,
                   now=time.monotonic) -> list[Service]:
    classes = [c for c in SERVICE_CLASSES if not names or c.name in names]
    return [c(client, sleep, now) for c in classes]


def save(path: str, results: list[dict]) -> None:
    from enrich.settings import settings
    doc = {"_provenance": {
        "script": "ops/geocode_compare.py (V2-115)",
        "relevé_le": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "user_agent": settings.user_agent,
        "contenu": "réponses BRUTES de chaque service (url, paramètres, statut, corps), "
                   "trace du chemin actuel (Nominatim), verdicts"},
        "cases": results}
    Path(path).write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=str),
                          encoding="utf-8")


def main(argv=None, *, client: httpx.Client | None = None, sleep=time.sleep,
         out=print) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--country", help="code pays (ES, CH, FR…)")
    ap.add_argument("--types", help="passes, séparées par des virgules : "
                    + ",".join(PASSES))
    ap.add_argument("--limit", type=int, help="nombre maximal d'adresses")
    ap.add_argument("--save", help="fichier JSON des réponses BRUTES")
    ap.add_argument("--addresses", help="fichier : une adresse par ligne (sans base)")
    ap.add_argument("--services", help="restreindre aux services nommés : "
                    + ",".join(c.name for c in SERVICE_CLASSES))
    ap.add_argument("--dsn", help="base (défaut : CASAGUIDE_DB)")
    ap.add_argument("--env-file", help="chemin du .env (défaut : backend/.env)")
    args = ap.parse_args(argv)
    opsenv.load_env(args.env_file)
    types = [t.strip() for t in (args.types or ",".join(PASSES)).split(",") if t.strip()]
    bad = [t for t in types if t not in PASSES]
    if bad:
        ap.error(f"passe(s) inconnue(s) : {', '.join(bad)}")
    own = client is None
    client = client or httpx.Client(timeout=20)
    try:
        if args.addresses:
            lines = parse_addresses_file(Path(args.addresses).read_text(encoding="utf-8"),
                                         types[0], (args.country or "ES"))
            if args.limit:
                lines = lines[:args.limit]
            cases = cases_from_lines(lines, client)
        else:
            dsn = args.dsn or os.getenv("CASAGUIDE_DB", "postgresql:///casaguide")
            conn = open_readonly(dsn)
            try:
                cases = load_cases(conn, args.country, types, args.limit)
            finally:
                conn.rollback()        # rien à valider : transaction en lecture seule
                conn.close()           # refermée AVANT tout appel réseau
        names = [s.strip() for s in args.services.split(",")] if args.services else None
        services = build_services(client, names, sleep=sleep)
        ccs = {c.country for c in cases}
        services = [s for s in services if any(s.serves(cc) for cc in ccs)]
        out(f"{len(cases)} adresse(s) — services : {', '.join(s.name for s in services)}")
        results = run(cases, client, services, out=out)
        print_totals(results, out=out)
        if args.save:
            save(args.save, results)
            out(f"Réponses brutes enregistrées : {args.save}")
    finally:
        if own:
            client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
