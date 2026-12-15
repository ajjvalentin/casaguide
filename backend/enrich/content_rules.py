"""Qualité du contenu affiché (V2-98) — règles PURES, sans base ni réseau.

Depuis V2-97, une fiche de secteur sert tous les guides voisins pendant 21 à 90 jours :
un défaut de contenu ne touche plus un guide mais un quartier. Ce module regroupe les
quatre règles qui le corrigent, à UN seul endroit, partagées par la moisson
(`overpass`), la revérification (`locks.plan_refresh`), l'écriture (`db.upsert_pois`),
l'affichage (`prepare_guide_pois`, guide `/g` `/b` `/v` + `/data`, back-office) et la
recette (`ops/recette.py`, contrôle « Contenu ») :

1. NOM LOCAL — `local_name_allowed` : un nom en écriture d'origine n'a de sens que dans
   un pays d'écriture NON latine, et seulement dans l'écriture de la langue du pays (au
   Japon : japonais, jamais un `name:ru`). En Espagne : jamais (constat La Zenia 2/12 :
   « Музей моря и соли » sous le Museo del Mar y de la Sal).
2. TÉLÉPHONE — `plausible_phone` : ne refuse QUE l'invraisemblable (V2-98b : suite
   123456/654321, ou un seul chiffre répété) ; jamais en urgence/santé. Dans le doute :
   GARDÉ.
3. MARCHÉS — `market_name_rule` : une fiche `amenity=marketplace` dont le NOM désigne un
   étal ou une supérette n'est pas un marché (choix d'André, 03/12 : les étiquettes OSM
   ne les distinguent pas — cf. `MARKET_NAME_WORDS`).
4. NOMS PEU PARLANTS — `clear_name` : AFFICHAGE seulement (le champ `name` n'est jamais
   modifié) ; « Pharmacy » → « Pharmacie », « Playa Flamenca » (pharmacie) → « Pharmacie
   Playa Flamenca » quand le nom est un toponyme connu du guide.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from typing import Any


def _norm(s: str | None) -> str:
    """Sans accents, minuscule, ponctuation → espace, espaces compactés (mêmes règles
    que `overpass._norm_name`, recopiées ici pour rester sans dépendance)."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9\s]", " ", s.lower())
    return " ".join(s.split())


# ── 1. Nom local ─────────────────────────────────────────────────────────────

# Écritures (premier mot du nom Unicode du caractère) de chaque langue « du pays »
# (`overpass._COUNTRY_LANG`). Une langue absente d'ici n'admet aucun nom local.
_LANG_SCRIPTS: dict[str, frozenset[str]] = {
    "ja": frozenset({"cjk", "hiragana", "katakana", "katakana-hiragana"}),
    "zh": frozenset({"cjk"}),
    "ko": frozenset({"hangul", "cjk"}),
    "th": frozenset({"thai"}), "lo": frozenset({"lao"}), "km": frozenset({"khmer"}),
    "my": frozenset({"myanmar"}), "si": frozenset({"sinhala"}),
    "bn": frozenset({"bengali"}),
    "hi": frozenset({"devanagari"}), "ne": frozenset({"devanagari"}),
    "ar": frozenset({"arabic"}), "fa": frozenset({"arabic"}), "ur": frozenset({"arabic"}),
    "el": frozenset({"greek"}), "ka": frozenset({"georgian"}),
    "hy": frozenset({"armenian"}), "he": frozenset({"hebrew"}),
    **{lang: frozenset({"cyrillic"})
       for lang in ("ru", "uk", "be", "bg", "mk", "sr", "kk", "ky", "tg", "mn")},
}


def scripts_of(s: str | None) -> set[str]:
    """Écritures NON latines présentes dans `s` (lettres seulement ; chiffres, espaces et
    ponctuation ignorés). Un caractère sans nom Unicode compte comme « ? »."""
    out: set[str] = set()
    for ch in s or "":
        if not ch.isalpha():
            continue
        try:
            nm = unicodedata.name(ch)
        except ValueError:
            out.add("?")
            continue
        if "LATIN" in nm:
            continue
        out.add(nm.split()[0].lower())
    return out


def country_scripts(country_code: str | None) -> frozenset[str] | None:
    """Écritures admises pour un nom local dans ce pays, ou None (pays d'écriture
    latine, ou inconnu) : aucun nom local n'y est retenu ni affiché."""
    from enrich.overpass import country_language   # différé : overpass nous importe
    lang = country_language(country_code)
    return _LANG_SCRIPTS.get(lang or "")


def local_name_allowed(local: str | None, country_code: str | None) -> bool:
    """Vrai si `local` peut être retenu/affiché comme nom LOCAL d'un lieu de ce pays :
    pays d'écriture non latine ET `local` écrit dans l'écriture de sa langue (au moins
    une lettre non latine, aucune d'une autre écriture). PURE."""
    allowed = country_scripts(country_code)
    if not allowed:
        return False
    found = scripts_of(local)
    return bool(found) and found <= allowed


# ── 2. Téléphones ────────────────────────────────────────────────────────────

# V2-98b — la règle ne refuse QUE deux formes, jugées sur le NUMÉRO NATIONAL (poste,
# préfixe international, indicatif et « 0 » national retirés) :
#   1. une suite croissante ou décroissante d'au moins 6 chiffres (123456, 654321) ;
#   2. un seul chiffre répété du début à la fin (000000000), à partir de 6 chiffres —
#      « 112 », « 999 », « 000 » (urgences GB/AU) sont des numéros courts, acceptés.
# Plus AUCUN critère de longueur ni de « six fois le même chiffre » : V2-98 refusait la
# Police cantonale vaudoise (+41 21 644 44 44), La Poste (0848 888 888), un poste
# (« x9648 ») et un numéro indonésien (constat production 3/12). Dans le doute : GARDÉ.

# Indicatifs E.164 (sans chevauchement : le plus long préfixe connu l'emporte) → pays.
# Ne sert qu'à RETIRER l'indicatif. Indicatif inconnu : on retire 3 chiffres (le plus
# long possible) — ne peut que raccourcir le numéro jugé, donc refuser MOINS.
_CALLING: dict[str, str] = {
    "1": "US", "7": "RU", "20": "EG", "27": "ZA", "30": "GR", "31": "NL", "32": "BE",
    "33": "FR", "34": "ES", "36": "HU", "39": "IT", "40": "RO", "41": "CH", "43": "AT",
    "44": "GB", "45": "DK", "46": "SE", "47": "NO", "48": "PL", "49": "DE", "51": "PE",
    "52": "MX", "54": "AR", "55": "BR", "56": "CL", "57": "CO", "60": "MY", "61": "AU",
    "62": "ID", "63": "PH", "64": "NZ", "65": "SG", "66": "TH", "81": "JP", "82": "KR",
    "84": "VN", "86": "CN", "90": "TR", "91": "IN", "92": "PK", "94": "LK", "95": "MM",
    "98": "IR", "212": "MA", "213": "DZ", "216": "TN", "351": "PT", "352": "LU",
    "353": "IE", "354": "IS", "355": "AL", "356": "MT", "357": "CY", "358": "FI",
    "359": "BG", "370": "LT", "371": "LV", "372": "EE", "380": "UA", "381": "RS",
    "382": "ME", "385": "HR", "386": "SI", "387": "BA", "389": "MK", "420": "CZ",
    "421": "SK", "852": "HK", "855": "KH", "856": "LA", "880": "BD", "886": "TW",
    "961": "LB", "962": "JO", "966": "SA", "971": "AE", "972": "IL", "974": "QA",
    "977": "NP",
}
_CODE_OF: dict[str, str] = {cc: code for code, cc in _CALLING.items()}
_CODE_OF["CA"] = "1"
_SPLIT_RE = re.compile(r"[;,]|\s/\s")
# Poste : « x9648 », « ext. 12 », « poste 3 », « extension 4 », « anexo 2 », « # 5 ».
_EXT_RE = re.compile(r"(?:\b(?:ext|extn|extension|poste|post|anexo|durchwahl|dw)\b\.?"
                     r"|(?<![a-z])x|#)\s*[:.]?\s*\d+\s*$", re.IGNORECASE)
_RUN = 6          # suite d'au moins 6 chiffres consécutifs : invraisemblable

# V2-98b — catégories d'URGENCE et de SANTÉ : aucun filtrage (un faux numéro y est
# moins grave qu'un vrai numéro masqué). Liste vitale V2-80 (`pipeline._VITAL_CATEGORIES`
# : hôpital, pharmacie, police — un test garde l'inclusion) + médecin et vétérinaire
# (chapitre D « Urgences & santé » du seed). Il n'existe pas de catégorie « pompiers ».
PHONE_UNFILTERED_CATEGORIES: frozenset[str] = frozenset(
    {"hospital", "pharmacy", "police", "doctor", "veterinary"})


def _has_sequence(d: str) -> bool:
    """Au moins `_RUN` chiffres consécutifs croissants (1234567) ou décroissants."""
    up = down = 1
    for a, b in zip(d, d[1:]):
        x, y = int(a), int(b)
        up = up + 1 if y == x + 1 else 1
        down = down + 1 if y == x - 1 else 1
        if up >= _RUN or down >= _RUN:
            return True
    return False


def national_number(raw: str, country_code: str | None = None) -> str:
    """Chiffres du NUMÉRO NATIONAL : poste retiré, préfixe international (« + »/« 00 »)
    et indicatif retirés, indicatif du pays du lieu écrit sans « + » retiré, puis un
    « 0 » national retiré. PURE. Chaque retrait ne fait que raccourcir le numéro jugé."""
    s = _EXT_RE.sub("", raw.strip())
    digits = re.sub(r"\D", "", s)
    if s.startswith("+") or digits.startswith("00"):
        digits = digits[2:] if not s.startswith("+") else digits
        code = next((c for c in (digits[:3], digits[:2], digits[:1]) if c in _CALLING),
                    None)
        digits = digits[len(code):] if code else digits[3:]
    else:
        own = _CODE_OF.get((country_code or "").upper())
        if own and digits.startswith(own) and len(digits) - len(own) >= 8:
            digits = digits[len(own):]       # « 34966… » : indicatif sans « + »
    return digits[1:] if digits.startswith("0") else digits


def _plausible_one(raw: str, country_code: str | None) -> bool:
    nsn = national_number(raw, country_code)
    if not nsn:
        return True                          # rien à juger (texte libre) : gardé
    # Un seul chiffre répété (000000000, 999999999) — jugé aussi sur tous les chiffres :
    # « 000000000 » commence par « 00 », qui n'est pas ici un préfixe international.
    whole = re.sub(r"\D", "", _EXT_RE.sub("", raw.strip()))
    if any(len(d) >= _RUN and len(set(d)) == 1 for d in (nsn, whole)):
        return False
    return not _has_sequence(nsn)


def plausible_phone(number: str | None, country_code: str | None = None,
                    category_code: str | None = None) -> bool:
    """Vrai si le numéro n'est pas MANIFESTEMENT faux. PURE.

    Refusé seulement (V2-98b) : une suite croissante/décroissante d'au moins 6 chiffres
    dans le numéro national (« +34 966 123 456 »), ou un numéro national fait d'un seul
    chiffre répété (« 000 000 000 »). Un poste (« x9648 ») est ignoré pour le test ; les
    numéros courts et de service sont acceptés ; aucune contrainte de longueur.
    Catégorie d'urgence ou de santé (`PHONE_UNFILTERED_CATEGORIES`) : toujours vrai.
    Plusieurs numéros (« ; ») : refusé si l'un d'eux l'est. Vide : vrai."""
    if category_code in PHONE_UNFILTERED_CATEGORIES:
        return True
    if not number or not str(number).strip():
        return True
    parts = [p for p in _SPLIT_RE.split(str(number)) if p.strip()]
    return all(_plausible_one(p, country_code) for p in parts)


def shown_phone(phone: str | None, human_fields: Iterable[str] | None,
                country_code: str | None, category_code: str | None = None) -> str | None:
    """Le téléphone à MONTRER : tel quel s'il est saisi par un humain (`phone` dans
    `human_fields` — jamais filtré) ou d'une catégorie d'urgence/santé, sinon None s'il
    est invraisemblable."""
    if not phone or "phone" in (human_fields or ()):
        return phone
    return phone if plausible_phone(phone, country_code, category_code) else None


# ── 3. Marchés venus d'OSM ───────────────────────────────────────────────────

# LA liste (décision d'André, 03/12) : mots du NOM qui disent qu'une fiche
# `amenity=marketplace` n'est pas un marché. Formes NORMALISÉES (`_norm` : sans accent,
# minuscule). À compléter ici seulement. Chaque règle porte son nom : il remonte en
# motif `criteria` (`overpass.category_mismatch`) jusqu'à la demande au propriétaire.
MARKET_NAME_WORDS: dict[str, dict] = {
    # Un ÉTAL d'un marché : le mot SUIVI D'UN NUMÉRO (« puesto nº 12 », « stand 4 »).
    "market_name_stall": {"words": ("puesto", "stand", "parada", "banco"),
                          "needs_number": True},
    # Une SUPÉRETTE ou un commerce d'alimentation étiqueté marché.
    "market_name_shop": {"words": ("minimarket", "mini market", "supermercado",
                                   "supermarket", "superette", "alimentacion"),
                         "needs_number": False},
}


def _market_rule_regex(spec: dict) -> re.Pattern:
    words = "|".join(re.escape(w) for w in spec["words"])
    tail = r"\s+(?:n|no|nr|num|numero)?\s*\d+\b" if spec["needs_number"] else r"\b"
    return re.compile(rf"\b(?:{words}){tail}")


_MARKET_RULES = [(name, _market_rule_regex(spec)) for name, spec in MARKET_NAME_WORDS.items()]


def market_name_rule(tags: Mapping[str, Any] | None) -> str | None:
    """Règle nommée qui écarte une fiche `amenity=marketplace` d'après son NOM
    (`market_name_stall`, `market_name_shop`), ou None. Ne s'applique qu'à
    `amenity=marketplace` : jamais au nom d'un autre lieu. PURE."""
    tags = tags or {}
    if tags.get("amenity") != "marketplace":
        return None
    name = _norm(tags.get("name"))
    for rule, rx in _MARKET_RULES:
        if rx.search(name):
            return rule
    return None


# ── 4. Noms peu parlants (AFFICHAGE seulement) ───────────────────────────────

# Catégories concernées et leurs mots GÉNÉRIQUES (formes normalisées), toutes langues du
# produit + anglais + langues des pays desservis. Liste unique, à compléter ici.
CLEAR_NAME_GENERIC: dict[str, frozenset[str]] = {
    "pharmacy": frozenset({
        "pharmacie", "pharmacy", "farmacia", "farmacie", "apotheke", "apotheek",
        "chemist", "drugstore", "drug store"}),
    "tobacco": frozenset({
        "tabac", "tabacs", "bureau de tabac", "tobacconist", "tobacco", "tobacco shop",
        "estanco", "tabacos", "tabaco", "expendeduria", "tabaccheria", "tabacaria",
        "tabak", "tabakladen", "tabaktrafik", "tabak trafik"}),
    "atm": frozenset({
        "distributeur", "distributeur de billets", "dab", "atm", "cash machine",
        "cashpoint", "cash point", "cajero", "cajero automatico", "caixer",
        "caixer automatic", "geldautomat", "bancomat", "multibanco", "caixa automatico",
        "caixa automatica", "geldautomaat"}),
    "post_office": frozenset({
        "poste", "la poste", "bureau de poste", "post office", "post", "correos",
        "oficina de correos", "correo", "correus", "correios", "postamt", "postfiliale",
        "die post", "ufficio postale", "poste italiane", "postkantoor"}),
    "laundry": frozenset({
        "laverie", "laverie automatique", "laundry", "laundrette", "launderette",
        "laundromat", "lavanderia", "bugaderia", "waschsalon", "wasserette",
        "self service laundry"}),
    "supermarket": frozenset({
        "supermarche", "supermarket", "supermercado", "supermercat", "supermercato",
        "supermarkt", "grocery", "grocery store", "epicerie", "alimentation",
        "alimentacion", "convenience store"}),
}


def _place_variants(label: str | None) -> set[str]:
    """Formes normalisées d'un toponyme et de ses morceaux : « La Zenia (Orihuela
    Costa) » → {« la zenia orihuela costa », « la zenia », « orihuela costa »}."""
    raw = (label or "").strip()
    if not raw:
        return set()
    out = {_norm(raw)}
    out.update(_norm(part) for part in re.split(r"[(),/]", raw))
    return {p for p in out if p}


def guide_places(prop: Mapping[str, Any] | None, pois: Iterable[Mapping[str, Any]] = ()
                 ) -> frozenset[str]:
    """Toponymes CONNUS du guide (décision d'André, 03/12 : rien hors de la base, aucun
    réseau) : ville, libellé de lieu et commune officielle du logement, puis localité et
    `addr:city|suburb|place|hamlet|neighbourhood` des fiches du guide (`source_places`).
    Un quartier qu'aucune donnée du guide ne nomme n'y est pas : on ne devine rien."""
    out: set[str] = set()
    prop = prop or {}
    for k in ("city", "place_label", "official_commune"):
        out |= _place_variants(prop.get(k))
    for p in pois:
        out |= _place_variants(p.get("locality"))
        for v in (p.get("source_places") or []):
            out |= _place_variants(v)
    return frozenset(out)


def clear_kind(name: str | None, category_code: str | None,
               places: Iterable[str] = ()) -> str | None:
    """Pourquoi le nom ne dit pas ce qu'est le lieu, indépendamment de la langue :
    `generic` (mot générique de sa catégorie), `place` (toponyme connu du guide), ou
    None (nom parlant, ou catégorie hors liste). PURE."""
    generic = CLEAR_NAME_GENERIC.get(category_code or "")
    key = _norm(name)
    if not generic or not key:
        return None
    if key in generic:
        return "generic"
    if key in set(places):
        return "place"
    return None


def apply_clear_kind(name: str | None, kind: str | None, label: str | None) -> str:
    """Nom affiché selon `clear_kind` : libellé seul, libellé + nom, ou le nom."""
    name = (name or "").strip()
    label = (label or "").strip()
    if not label or kind is None:
        return name
    return label if kind == "generic" else f"{label} {name}"


def clear_name(name: str | None, category_code: str | None, label: str | None,
               places: Iterable[str] = ()) -> str:
    """Nom à AFFICHER pour une fiche de catégorie à nom souvent peu parlant. PURE.

    - nom = mot générique de sa catégorie (« Pharmacy ») → le libellé de catégorie dans
      la langue du guide (« Pharmacie ») ;
    - nom = toponyme connu du guide (« Dehesa de Campoamor », tabac) → libellé + nom
      (« Tabac Dehesa de Campoamor ») ;
    - sinon (« Xenia ») : le nom tel quel. Hors des catégories listées : tel quel."""
    return apply_clear_kind(name, clear_kind(name, category_code, places), label)


# ── 5. Ordre des noms (V2-105) ───────────────────────────────────────────────
# Constat (Oía, 6/12) : l'aéroport de Santorin s'affichait « Διεθνής Αερολιμένας
# Σαντορίνης », en grec seul, dans l'onglet « Arriver » — le bloc de trajet lisait `name`
# sans passer par la règle des lieux OSM (V2-68 p5). Règle : un nom en écriture non latine
# n'est JAMAIS affiché seul quand un nom latin est connu ; le latin en tête, l'original en
# second. `name_order` est LA fonction qui en décide (fiches, trajets, gares/métros de
# l'aéroport) ; `poi_name_order` ne fait que rassembler les entrées d'une fiche. Aucune
# translittération : sans nom latin dans les sources, l'original reste seul.

def is_non_latin(s: str | None) -> bool:
    """Vrai si `s` porte au moins une lettre hors écriture latine (même règle que
    `overpass._is_non_latin`)."""
    return bool(scripts_of(s))


def name_order(name: str | None, *, latin: Iterable[str | None] = (),
               local: str | None = None, human: bool = False,
               original_ok: bool = False, local_row: bool = False,
               latin_part_ok: bool = False) -> tuple[str, str | None]:
    """(nom en TÊTE, nom en SECOND ou None). PURE.

    - tête : le premier candidat `latin` réellement latin quand `name` est en écriture
      non latine — sauf si un humain a saisi le nom (`human` : jamais écrasé) ; sinon
      `name` ;
    - V2-119 : sans aucun candidat latin, et si `latin_part_ok` (pays d'écriture latine
      connu, interrupteur posé — décidé par `poi_name_order`), un nom à DEUX écritures
      (« Lavanda прачечная самообслуживания ») a pour tête sa partie latine
      (`latin_part` : « Lavanda ») et rien en second — la partie retirée n'est affichée
      nulle part. Saisie humaine : jamais ;
    - second : `local` (nom en écriture d'origine connu) s'il n'est pas déjà dans la
      tête ; à défaut, quand la tête a remplacé l'original, l'original lui-même si
      `original_ok` (il a sa place comme nom local) ; à défaut, V2-66b cas (b) : nom
      non latin sans aucun nom latin → le même nom en second (copie / écoute) si
      `local_row`."""
    name = (name or "").strip()
    loc = (local or "").strip()
    latins = [c.strip() for c in latin if c and c.strip() and not is_non_latin(c)]
    if latin_part_ok and not human and not latins:
        part = latin_part(name)
        if part:
            return part, None
    head = latins[0] if latins and not human and is_non_latin(name) else name
    if loc:
        return head, (loc if loc != head and loc not in head else None)
    if head != name:
        return head, (name if original_ok else None)
    if local_row and not latins and is_non_latin(name):
        return head, name
    return head, None


def airport_source_name(p: Mapping[str, Any]) -> str | None:
    """Nom de l'aéroport dans sa SOURCE de choix (OurAirports, écriture latine), retrouvé
    par le code IATA que la fiche garde (`completion_meta._airport.iata`). None hors
    aéroport, sans code, ou si le fichier ne le connaît plus."""
    if p.get("category_code") != "airport":
        return None
    meta = p.get("airport_meta")
    if meta is None:
        meta = (p.get("completion_meta") or {}).get("_airport")
    iata = (meta.get("iata") or "").strip().upper() if isinstance(meta, Mapping) else ""
    if not iata:
        return None
    from enrich import airports   # noqa: PLC0415 — fichier versionné, lu une fois
    try:
        return next((a.name for a in airports.load_airports() if a.iata == iata), None)
    except OSError:
        return None


def poi_name_order(p: Mapping[str, Any], country_code: str | None = None
                   ) -> tuple[str, str | None]:
    """`name_order` d'une fiche : candidats latins (aéroport : nom OurAirports d'abord,
    puis `name_latin` = `int_name`/`name:en`/romanisation OSM), nom local, saisie
    humaine (`human_fields` ou `name_human` posé par `prepare_guide_pois`). V2-119 : la
    partie latine d'un nom à deux écritures, si l'interrupteur est posé et le pays connu
    et d'écriture latine (`latin_part_applies`)."""
    human = bool(p.get("name_human")) or "name" in (p.get("human_fields") or ())
    name = p.get("name")
    return name_order(
        name, latin=(airport_source_name(p), p.get("name_latin")),
        local=p.get("name_local"), human=human,
        original_ok=local_name_allowed(name, country_code),
        local_row=not p.get("no_local_row"),
        latin_part_ok=latin_part_enabled() and latin_part_applies(country_code))


# ── 6. Nom à deux écritures (V2-119) ─────────────────────────────────────────
# Constat (banc ES, Calp, 15/12) : une laverie s'affichait « Lavanda прачечная
# самообслуживания » — latin pour un quart, russe pour le reste, aucun nom latin dans les
# sources. Directive d'André : afficher le nom sous lequel le commerce se présente et se
# retrouve (« Lavanda »). AFFICHAGE seulement : `name` n'est jamais modifié, rien n'est
# écrit, l'identité de la mémoire par lieu ne change pas. Appliquée par `name_order`
# (tête), donc par tous les affichages qui lisent `name_pair`.

# Lettres latines minimales du reste ; en dessous, le nom reste entier (« La кафе »).
NAME_LATIN_PART_MIN_LETTERS = 3
# Interrupteur (0 par défaut : aucun affichage ne change). Lu à chaque appel.
NAME_LATIN_PART_ENV = "CASAGUIDE_NAME_LATIN_PART"
_PART_EDGE = "-–/|·,:"                       # séparateurs orphelins en début / fin
_PART_EMPTY_BRACKETS_RE = re.compile(r"[(\[][\s\-–/|·,:]*[)\]]")
_PAIRS = {")": "(", "]": "["}


def latin_part_enabled() -> bool:
    """Interrupteur `CASAGUIDE_NAME_LATIN_PART` (« 1 » = règle active)."""
    import os   # noqa: PLC0415
    return (os.getenv(NAME_LATIN_PART_ENV) or "").strip() == "1"


def latin_part_applies(country_code: str | None) -> bool:
    """Pays CONNU et d'écriture latine. Pays absent ou mal formé : non."""
    cc = (country_code or "").strip()
    if len(cc) != 2 or not cc.isalpha():
        return False
    from enrich.overpass import country_language   # différé : overpass nous importe
    return country_language(cc) is None and country_scripts(cc) is None


# Indicateurs ordinaux (« nº 12 », « 1ª planta ») : lettres pour Unicode, sans « LATIN »
# dans leur nom — `scripts_of` les compte hors écriture latine. La règle les tient pour
# latins (constat base de dév. : « puesto nº 12 » aurait perdu « nº »). `scripts_of`
# reste inchangé : il décide aussi de V2-105.
_LATIN_EXTRA = frozenset("ªº")


def foreign_letters(s: str | None) -> bool:
    """Vrai si `s` porte une lettre hors écriture latine, indicateurs ordinaux exclus."""
    return any(ch.isalpha() and ch not in _LATIN_EXTRA and scripts_of(ch) for ch in s or "")


def _latin_letters(s: str) -> int:
    return sum(1 for ch in s if ch.isalpha() and (ch in _LATIN_EXTRA or not scripts_of(ch)))


def _drop_unmatched_brackets(s: str) -> str:
    """Retire les parenthèses/crochets sans partenaire (« Café (de » → « Café de »)."""
    stack: list[int] = []
    drop: set[int] = set()
    for i, ch in enumerate(s):
        if ch in "([":
            stack.append(i)
        elif ch in ")]":
            if stack and s[stack[-1]] == _PAIRS[ch]:
                stack.pop()
            else:
                drop.add(i)
    drop.update(stack)
    return "".join(ch for i, ch in enumerate(s) if i not in drop)


def _tidy_part(s: str) -> str:
    prev = None
    while prev != s:
        prev = s
        s = _drop_unmatched_brackets(s)
        s = _PART_EMPTY_BRACKETS_RE.sub(" ", s)
        s = " ".join(s.split()).strip(_PART_EDGE + " ")
    return s


def latin_part(name: str | None) -> str | None:
    """Partie LATINE d'un nom à deux écritures, ou None si la règle ne s'applique pas.
    PURE, sans pays ni interrupteur (décidés par l'appelant).

    Nom découpé en mots sur les espaces ; tout mot portant une lettre non latine est
    retiré (un mot mêlé aussi) ; les autres gardent leur ordre, chiffres compris ;
    séparateurs (`- – / | · , :`) orphelins en bord, parenthèses/crochets vides ou
    orphelins et espaces doublés sont nettoyés. None si le nom n'a pas les deux
    écritures, ou si le reste compte moins de `NAME_LATIN_PART_MIN_LETTERS` lettres
    latines (le nom reste alors entier)."""
    s = (name or "").strip()
    if not foreign_letters(s) or not _latin_letters(s):
        return None
    rest = _tidy_part(" ".join(w for w in s.split() if not foreign_letters(w)))
    if _latin_letters(rest) < NAME_LATIN_PART_MIN_LETTERS:
        return None
    return rest


# ── Passe d'affichage (guide, /data, back-office) ────────────────────────────

def prepare_guide_pois(pois: list[dict], *, country_code: str | None,
                       guest_guide: bool = False,
                       label_for: Callable[[dict], str] | None = None,
                       prop: Mapping[str, Any] | None = None) -> list[dict]:
    """Applique les quatre règles aux fiches d'un guide AVANT tout affichage, sans
    jamais toucher la base. Renvoie la liste des fiches à montrer (dicts modifiés EN
    PLACE pour l'affichage seulement) :

    - `name_local` hors de propos (pays latin, autre écriture) → retiré, et la ligne
      « nom local » du cas (b) V2-66b n'est plus proposée (`no_local_row`) ;
    - `phone` invraisemblable et non saisi par un humain → retiré ;
    - `clear_kind` (langue indifférente, libellé posé au rendu) et, si `label_for` est
      fourni, `display_name` (nom à afficher, `/data`) ; `name` reste intact ;
    - guide VOYAGEUR : une fiche marché OSM que `market_name_rule` écarte n'est plus
      montrée (pas de propriétaire pour arbitrer la demande « criteria »), sauf si un
      humain a fixé sa catégorie.
    Les clés de travail (`source_places`, `human_fields`) sont retirées."""
    places = guide_places(prop, pois)
    latin_country = country_scripts(country_code) is None
    shown: list[dict] = []
    for p in pois:
        human = p.get("human_fields") or ()
        if p.get("name_local") and not local_name_allowed(p["name_local"], country_code):
            p["name_local"] = None
        if latin_country:
            p["no_local_row"] = True
        p["phone"] = shown_phone(p.get("phone"), human, country_code,
                                 p.get("category_code"))
        # V2-105 : l'ordre des noms se décide ICI, une fois (saisie humaine encore
        # connue, pays connu) ; le rendu lit `name_pair`.
        if "name" in human:
            p["name_human"] = True
        p["name_pair"] = poi_name_order(p, country_code)
        base = p["name_pair"][0]
        p["clear_kind"] = clear_kind(base, p.get("category_code"), places)
        if label_for:
            p["display_name"] = apply_clear_kind(base, p["clear_kind"], label_for(p))
        p.pop("source_places", None)
        p.pop("human_fields", None)
        if guest_guide and p.get("category_code") == "market" \
                and p.get("source") == "osm" and "category_code" not in human \
                and market_name_rule({"amenity": "marketplace", "name": p.get("name")}):
            continue
        shown.append(p)
    return shown
