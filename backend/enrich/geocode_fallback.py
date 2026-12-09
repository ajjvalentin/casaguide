"""Second recours de géocodage — CartoCiudad pour l'Espagne (V2-116).

Constat (9/12, `ops/geocode_compare.py --country ES --limit 150`) : le chemin actuel
(Nominatim) place 109 adresses sur 150 trouvées sur le web ; CartoCiudad en place 23 des 41
perdues. Ce module interroge le géocodeur national QUAND ET SEULEMENT QUAND le chemin
actuel d'une passe ne rend AUCUNE position acceptable — il ne remplace jamais une position
trouvée (les appelants l'appellent à l'endroit exact où ils abandonnaient).

Une réponse n'est retenue que si TOUT est vrai :
  - précision « numero » ou « rue » (jamais commune, code postal, toponyme) — premier
    candidat du service seulement (règle mesurée en V2-115) ;
  - commune du service = commune de l'adresse, ou commune officielle du guide
    (`commune_match`, règle ci-dessous) ;
  - distance au logement ≤ rayon que la passe applique déjà.
Une position « rue » est APPROXIMATIVE (cercle sur la carte), « numero » est précise. La
fiche garde l'origine (`origin_meta` : service, précision, date, règle de commune).

Règle de commune (relevés du 9/12, `tests/fixtures/v2116_geocoders_20261209.json`) :
CartoCiudad rend dans `muni` le nom OFFICIEL de la municipalité (INE), bilingue sous la
forme « Xàbia/Jávea », « Alacant/Alicante » ; une seule langue pour « Calp » (jamais
« Calpe ») ; « Teulada » (jamais « Teulada-Moraira ») ; un lieu-dit n'est jamais la
municipalité (« AVINGUDA BALADRAR (Benissa) » → `muni` Benissa, `poblacion`
« Baladrar-Punta Estrella,… »). On compare donc, après normalisation (accents, casse,
ponctuation) et par ÉGALITÉ :
  (a) chaque forme du nom du service (`muni` coupé sur « / », et chaque `poblacion`)
      à chaque forme des noms attendus (commune de l'adresse, commune officielle du
      guide, saisie du guide, coupés sur « / »), un nom à trait d'union valant aussi
      chacune de ses parties (« Teulada-Moraira » vaut « Teulada ») ;
  (b) à défaut, le CODE POSTAL écrit dans l'adresse, s'il figure parmi ceux que le
      service donne au résultat (« 03710 Calpe » ↔ portail de Calp en 03710).
Jamais un mot ISOLÉ d'un nom (« Alacant » ne vaut pas « Sant Joan d'Alacant »), jamais
un segment quelconque de l'adresse (« Calle Alacant » n'est pas une commune). Aucune
table de correspondance : les formes viennent du service et de la saisie.

Réglages : `CASAGUIDE_GEOCODE_FALLBACK` (pays ; vide = rien, comportement d'avant à
l'octet), délai court, une requête par intervalle (file partagée par le processus), trois
échecs de suite dans un guide = hors jeu pour ce guide (`session()`, posé par job).
Mention de la source : « CC-BY 4.0 scne.es » (pied du guide, quand une position en vient).
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as _dt
import logging
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field

import httpx

from .settings import settings

log = logging.getLogger(__name__)

PRECISE = frozenset({"numero", "rue"})
ATTRIBUTION = "CC-BY 4.0 scne.es"
SERVICES = {"ES": "cartociudad"}


# ── Découpage d'adresse (PUR — repris de `ops/geocode_compare.py`, V2-115) ───
#
# Constat (9/12, CartoCiudad) : « Carrer de Sardenya, 209 bis, local 2, 08013 Barcelona »
# ne rend RIEN, « Carrer de Sardenya 209, Barcelona » rend le portail 209. Le service reçoit
# donc une requête NETTOYÉE (rue + numéro, commune). `geocode.split_address` n'est pas
# réutilisé : il perd « 209 bis » et lit « A-2233 » comme un code postal.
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
    # segment qui porte un mot de voie, sinon le premier.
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


def cartociudad_query(parts: dict) -> str:
    """Requête `candidates` : « N-332 169 » pour un point kilométrique (relevé V2-115),
    sinon « rue numéro, commune »."""
    if parts.get("road"):
        return parts["road"] + (f" {parts['km']}" if parts.get("km") is not None else "")
    if not parts.get("street"):
        return ""
    return query_text(parts)


# ── Lecture des réponses CartoCiudad (PUR, testé sur réponses réelles) ───────

def wkt_point(wkt: str | None) -> tuple[float, float] | None:
    """Un point d'une géométrie WKT CartoCiudad (`POINT`, `LINESTRING`, `MULTILINESTRING`) :
    le sommet du MILIEU de la liste — un point SUR la rue, pas un centroïde hors voie."""
    pts = re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", wkt or "")
    if not pts:
        return None
    lon, lat = pts[len(pts) // 2]
    return float(lat), float(lon)


def cartociudad_precision(item: dict, parts: dict) -> str:
    """`type` CartoCiudad → précision. `portal` = portail OU point kilométrique : « numero »
    si son numéro est celui demandé, « rue » sinon (le service rend le portail VOISIN :
    « La Niña 7 » → 6). `callejero`/`carreteras` = la voie entière → « rue ». Code postal,
    commune, population → « localite ». Topónimo, expendeduría, borne… → « autre »."""
    t = (item.get("type") or "").lower()
    if t == "portal":
        want = parts.get("km") if parts.get("road") else parts.get("number")
        return "numero" if want is not None and item.get("portalNumber") == want else "rue"
    if t in ("callejero", "carreteras", "carretera"):
        return "rue"
    if t in ("codpost", "municipio", "poblacion", "provincia", "comunidad autonoma"):
        return "localite"
    return "autre"


NOT_FOUND = {"found": False, "lat": None, "lon": None, "precision": None, "label": None,
             "muni": None, "poblacion": None, "postcodes": ()}


def read_candidate(body, parts: dict) -> dict:
    """Le PREMIER candidat (ordre du service), sans ses coordonnées s'il s'agit d'une voie
    entière (`lat = lng = 0`, `needs_find`). PUR."""
    items = body if isinstance(body, list) else []
    if not items:
        return dict(NOT_FOUND)
    it = items[0]
    lat, lon = it.get("lat") or 0, it.get("lng") or 0
    return {"found": True, "precision": cartociudad_precision(it, parts),
            "label": it.get("address"), "muni": it.get("muni"),
            "poblacion": it.get("poblacion"),
            "postcodes": tuple((it.get("postalCode") or "").split()),
            "lat": float(lat) if (lat or lon) else None,
            "lon": float(lon) if (lat or lon) else None,
            "needs_find": not lat and not lon, "id": it.get("id"), "type": it.get("type")}


def read_cartociudad(body, parts: dict, find=None) -> dict:
    """Premier candidat AVEC position : une voie entière prend sa géométrie de `find`
    (injecté). Sans `find` ou sans géométrie → non trouvé. PUR (forme de `ops/`)."""
    c = read_candidate(body, parts)
    if not c["found"] or not c.pop("needs_find", False):
        c.pop("needs_find", None)
        return c
    pt = wkt_point((find(c) or {}).get("geom")) if find else None
    if pt is None:
        return dict(NOT_FOUND)
    c["lat"], c["lon"] = pt
    return c


# ── Gardes (PURES) ───────────────────────────────────────────────────────────

def _norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def name_forms(name: str | None) -> set[str]:
    """Formes comparables d'un nom de commune : chaque langue d'un nom officiel bilingue
    (« Xàbia/Jávea », « Xàbia / Jávea »), et, pour un nom à trait d'union, le nom entier ET
    chacune de ses parties (« Teulada-Moraira » → teulada moraira, teulada, moraira).
    Jamais un mot isolé d'un nom à espaces (« Sant Joan d'Alacant » ne donne pas
    « alacant »)."""
    out: set[str] = set()
    for variant in re.split(r"\s*/\s*", name or ""):
        whole = _norm(variant)
        if not whole:
            continue
        out.add(whole)
        if "-" in variant:
            out.update(p for p in (_norm(x) for x in variant.split("-")) if p)
    return out


def commune_match(cand: dict, address_commune: str | None, prop: dict,
                  address_postcode: str | None = None,
                  extra: tuple = ()) -> str | None:
    """« nom » | « code postal » | None (cf. docstring du module). `extra` : autres noms
    de commune propres à l'adresse (commune d'une activité, `place_city`)."""
    got: set[str] = set(name_forms(cand.get("muni")))
    for p in (cand.get("poblacion") or "").split(","):
        got |= name_forms(p)
    want: set[str] = set()
    for n in (address_commune, prop.get("official_commune"), prop.get("city"), *extra):
        want |= name_forms(n)
    if got & want:
        return "nom"
    if address_postcode and address_postcode in (cand.get("postcodes") or ()):
        return "code postal"
    return None


def judge(cand: dict, parts: dict, prop: dict, origin: tuple | None, max_m: float,
          extra: tuple = ()) -> dict:
    """Verdict de CHAQUE garde, indépendamment (une réponse peut échouer à plusieurs) :
    `{"precision": bool, "commune": "nom"|"code postal"|None, "distance": bool|None,
    "ok": bool, "refused": [gardes en échec]}`. `distance` None = non évaluable (voie sans
    géométrie demandée : on ne paie pas `find` pour une réponse déjà refusée). PUR."""
    from .overpass import haversine_m
    prec_ok = cand.get("precision") in PRECISE
    commune = commune_match(cand, parts.get("city"), prop, parts.get("postcode"), extra)
    dist_ok = None
    if cand.get("lat") is not None and origin and origin[0] is not None:
        dist_ok = haversine_m(origin[0], origin[1], cand["lat"], cand["lon"]) <= max_m
    refused = [g for g, ok in (("precision", prec_ok), ("commune", commune is not None),
                               ("distance", dist_ok)) if ok is False]
    return {"precision": prec_ok, "commune": commune, "distance": dist_ok,
            "ok": not refused and dist_ok is True, "refused": refused}


# ── Session par guide : hors jeu, compteurs, cache ───────────────────────────

@dataclass
class PassStats:
    asked: int = 0            # requêtes de second recours (une par adresse)
    placed: int = 0
    not_found: int = 0
    errors: int = 0
    out_of_play: int = 0      # adresses non demandées : service hors jeu
    refused_precision: int = 0
    refused_commune: int = 0
    refused_distance: int = 0

    def note(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v}


@dataclass
class Session:
    countries: frozenset | None = None     # None = réglage `geocode_fallback_countries`
    consecutive_errors: int = 0
    out: bool = False
    stats: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)

    def pass_stats(self, name: str) -> PassStats:
        return self.stats.setdefault(name, PassStats())


_SESSION: contextvars.ContextVar[Session | None] = contextvars.ContextVar(
    "geocode_fallback_session", default=None)


@contextlib.contextmanager
def session(countries: frozenset | None = None):
    """Une session par GUIDE (job) : trois échecs de suite → hors jeu pour ce guide.
    Imbriquable (un bloc interne réutilise la session externe). `countries` force la
    liste des pays (mesure `ops/geocode_compare.py --with-fallback`)."""
    cur = _SESSION.get()
    if cur is not None:
        yield cur
        return
    token = _SESSION.set(Session(countries=countries))
    try:
        yield _SESSION.get()
    finally:
        _SESSION.reset(token)


def current() -> Session:
    """Session courante ; hors job (appel direct), une session jetable."""
    return _SESSION.get() or Session()


def enabled_for(country_code: str | None) -> bool:
    cc = (country_code or "").upper()
    s = _SESSION.get()
    countries = s.countries if (s is not None and s.countries is not None) \
        else settings.geocode_fallback_countries
    return cc in countries and cc in SERVICES


def step_note(name: str) -> dict:
    """Compteurs d'une passe pour son `steps.<passe>` — VIDE si rien n'a été demandé (le
    journal d'un guide sans second recours reste identique à l'octet)."""
    s = _SESSION.get()
    if s is None or name not in s.stats:
        return {}
    note = s.stats[name].note()
    return {"geocode_fallback": note} if note else {}


def progress_text(name: str) -> str:
    s = _SESSION.get()
    st = s.stats.get(name) if s else None
    if not st or not (st.asked or st.out_of_play):
        return ""
    return (f" ; second recours : {st.placed} placée(s) sur {st.asked} demandée(s)"
            f" (refus précision {st.refused_precision}, commune {st.refused_commune},"
            f" distance {st.refused_distance}"
            + (f", erreurs {st.errors}" if st.errors else "")
            + (f", hors jeu {st.out_of_play}" if st.out_of_play else "") + ")")


# ── Appel réseau (file partagée par le processus) ────────────────────────────

_LOCK = threading.Lock()
_state = {"last": -1e9}
_sleep = time.sleep           # injectables (tests : aucun vrai sommeil)
_now = time.monotonic


def _get(client: httpx.Client, path: str, params: dict):
    with _LOCK:
        wait = settings.geocode_fallback_min_interval_s - (_now() - _state["last"])
        if wait > 0:
            _sleep(wait)
        try:
            resp = client.get(f"{settings.cartociudad_url}/{path}", params=params,
                              headers={"User-Agent": settings.user_agent},
                              timeout=settings.geocode_fallback_timeout_s)
        finally:
            _state["last"] = _now()
    resp.raise_for_status()
    return resp.json()


def origin_meta(cand: dict, commune_rule: str, today: str | None = None) -> dict:
    """Trace de l'origine d'une position (`completion_meta._geocode`) : de quoi compter les
    fiches placées par le second recours et revenir en arrière."""
    return {"service": "cartociudad", "precision": cand["precision"],
            "approx": cand["precision"] != "numero", "commune": commune_rule,
            "label": cand.get("label"),
            "on": today or _dt.date.today().isoformat(), "attribution": ATTRIBUTION}


def locate(address: str | None, *, pass_name: str, prop: dict, origin: tuple | None,
           max_m: float, client: httpx.Client | None, extra_communes: tuple = (),
           allowed: bool = True, trace: dict | None = None) -> dict | None:
    """Second recours pour UNE adresse que le chemin actuel n'a pas placée.

    Renvoie `{"lat", "lon", "accuracy", "approx", "locality", "origin"}` ou None. Ne lève
    jamais : une erreur du service est journalisée, comptée, et rend None ; trois de suite
    mettent le service hors jeu pour le guide. `allowed=False` : borne de géocodage de la
    passe atteinte, aucune requête. Aucun appel si le pays n'est pas listé ou si l'adresse
    n'a pas de rue exploitable. `trace["asked"]` passe à True quand une requête part (les
    bornes de géocodage des passes la comptent)."""
    if not address or not enabled_for(prop.get("country_code")) or not allowed:
        return None
    sess = current()
    st = sess.pass_stats(pass_name)
    parts = parse_address(address, prop.get("city"))
    q = cartociudad_query(parts)
    if not q:
        return None
    if sess.out:
        st.out_of_play += 1
        return None
    own = client is None
    client = client or httpx.Client(timeout=settings.geocode_fallback_timeout_s)
    st.asked += 1
    if trace is not None:
        trace["asked"] = True
    try:
        try:
            key = ("candidates", q)
            body = sess.cache.get(key)
            if body is None:
                body = _get(client, "candidates", {"q": q, "limit": 5})
                sess.cache[key] = body
            cand = read_candidate(body, parts)
            if not cand["found"]:
                st.not_found += 1
                sess.consecutive_errors = 0
                return None
            verdict = judge(cand, parts, prop, origin, max_m, extra_communes)
            if cand.get("needs_find") and verdict["precision"] and verdict["commune"]:
                key = ("find", cand["id"], cand["type"])
                geom = sess.cache.get(key)
                if geom is None:
                    geom = _get(client, "find", {"id": cand["id"], "type": cand["type"]})
                    sess.cache[key] = geom
                pt = wkt_point((geom or {}).get("geom"))
                if pt is not None:
                    cand["lat"], cand["lon"] = pt
                    verdict = judge(cand, parts, prop, origin, max_m, extra_communes)
        except Exception as exc:  # noqa: BLE001 — un service en erreur n'arrête rien
            st.errors += 1
            sess.consecutive_errors += 1
            if sess.consecutive_errors >= settings.geocode_fallback_max_errors:
                sess.out = True
            log.warning("Second recours (CartoCiudad) en erreur pour %r : %s%s", q,
                        f"{type(exc).__name__}: {exc}"[:160],
                        " — hors jeu pour ce guide" if sess.out else "")
            return None
        sess.consecutive_errors = 0
        for g in verdict["refused"]:
            setattr(st, f"refused_{g}", getattr(st, f"refused_{g}") + 1)
        if not verdict["ok"]:
            if not verdict["refused"]:
                st.not_found += 1          # voie sans géométrie rendue par `find`
            log.info("Second recours refusé pour %r : %s (« %s », %s)", q,
                     ", ".join(verdict["refused"]) or "sans position", cand.get("label"),
                     cand.get("muni"))
            return None
        st.placed += 1
        meta = origin_meta(cand, verdict["commune"])
        return {"lat": cand["lat"], "lon": cand["lon"],
                "accuracy": "rooftop" if cand["precision"] == "numero" else "street",
                "approx": meta["approx"], "locality": (cand.get("muni") or "").split("/")[0]
                or None, "origin": meta}
    finally:
        if own:
            client.close()
