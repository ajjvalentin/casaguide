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
2. TÉLÉPHONE — `plausible_phone` : refuse l'invraisemblable (suite 123456/654321, six
   fois le même chiffre, longueur impossible pour le pays). Dans le doute : GARDÉ.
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

# Indicatif → (pays, longueurs admises du NUMÉRO NATIONAL SIGNIFICATIF, `trunk` : le
# « 0 » national se retire). Pas de bibliothèque : `phonenumbers` n'est pas dans le
# projet et pèse plusieurs Mo de métadonnées pour une règle qui ne vise que
# l'invraisemblable. Un indicatif absent d'ici n'est jugé que sur la longueur E.164.
_CALLING: dict[str, tuple[str, frozenset[int], bool]] = {
    "34": ("ES", frozenset({9}), False),
    "33": ("FR", frozenset({9}), True),
    "41": ("CH", frozenset({9}), True),
    "81": ("JP", frozenset({9, 10}), True),
    "39": ("IT", frozenset(range(6, 12)), False),
    "351": ("PT", frozenset({9}), False),
    "44": ("GB", frozenset({9, 10}), True),
    "49": ("DE", frozenset(range(5, 14)), True),
    "43": ("AT", frozenset(range(4, 14)), True),
    "32": ("BE", frozenset({8, 9}), True),
    "31": ("NL", frozenset({9}), True),
    "352": ("LU", frozenset(range(4, 12)), False),
    "30": ("GR", frozenset({10}), False),
    "385": ("HR", frozenset({8, 9}), True),
    "212": ("MA", frozenset({9}), True),
    "66": ("TH", frozenset({8, 9}), True),
    "82": ("KR", frozenset(range(8, 11)), True),
    "86": ("CN", frozenset(range(7, 12)), True),
    "1": ("US", frozenset({10}), False),
}
_BY_COUNTRY = {cc: (code, lens, trunk) for code, (cc, lens, trunk) in _CALLING.items()}
_BY_COUNTRY["CA"] = ("1", frozenset({10}), False)
_SPLIT_RE = re.compile(r"[;,]|\s/\s")
_RUN = 6          # suite ou répétition de 6 chiffres : invraisemblable


def _has_run(d: str) -> bool:
    """Six chiffres identiques, ou six chiffres consécutifs croissants/décroissants."""
    same = up = down = 1
    for a, b in zip(d, d[1:]):
        x, y = int(a), int(b)
        same = same + 1 if y == x else 1
        up = up + 1 if y == x + 1 else 1
        down = down + 1 if y == x - 1 else 1
        if max(same, up, down) >= _RUN:
            return True
    return False


def _plausible_one(raw: str, country_code: str | None) -> bool:
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return True                       # rien à juger (texte libre) : gardé
    intl = raw.strip().startswith("+") or digits.startswith("00")
    if intl:
        digits = digits[2:] if digits.startswith("00") else digits
        code = next((c for c in (digits[:3], digits[:2], digits[:1]) if c in _CALLING),
                    None)
        if code is None:
            return 7 <= len(digits) <= 15 and not _has_run(digits)
        _cc, lens, trunk = _CALLING[code]
        nsn = digits[len(code):]
        if trunk and nsn.startswith("0"):  # « +41 (0)27 … »
            nsn = nsn[1:]
        return len(nsn) in lens and not _has_run(nsn)
    if len(digits) <= 6:                   # numéro court national (« 3631 », « 010 »)
        return not _has_run(digits)
    known = _BY_COUNTRY.get((country_code or "").upper())
    if known is None:
        return len(digits) <= 15 and not _has_run(digits)
    code, lens, trunk = known
    if digits.startswith(code) and len(digits) - len(code) in lens:
        nsn = digits[len(code):]          # indicatif sans « + » (« 34966… »)
    elif trunk:
        if not digits.startswith("0"):
            return False
        nsn = digits[1:]
    else:
        nsn = digits
    return len(nsn) in lens and not _has_run(nsn)


def plausible_phone(number: str | None, country_code: str | None = None) -> bool:
    """Vrai si le numéro n'est pas MANIFESTEMENT faux. PURE.

    Refusé : une suite évidente (« 123456 », « 654321 ») ou six fois le même chiffre
    dans le numéro national, ou une longueur impossible pour le pays (indicatif connu ;
    à défaut, le pays du lieu ; à défaut, les bornes E.164). Plusieurs numéros (« ; »)
    : refusé si l'un d'eux l'est. Vide ou sans chiffre : rien à juger → vrai. Dans le
    doute, le numéro est GARDÉ : la règle ne vise que l'invraisemblable."""
    if not number or not str(number).strip():
        return True
    parts = [p for p in _SPLIT_RE.split(str(number)) if p.strip()]
    return all(_plausible_one(p, country_code) for p in parts)


def shown_phone(phone: str | None, human_fields: Iterable[str] | None,
                country_code: str | None) -> str | None:
    """Le téléphone à MONTRER : tel quel s'il est saisi par un humain (`phone` dans
    `human_fields` — jamais filtré), sinon None s'il est invraisemblable."""
    if not phone or "phone" in (human_fields or ()):
        return phone
    return phone if plausible_phone(phone, country_code) else None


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
        p["phone"] = shown_phone(p.get("phone"), human, country_code)
        base = (p.get("name_latin") or p.get("name") or "").strip()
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
