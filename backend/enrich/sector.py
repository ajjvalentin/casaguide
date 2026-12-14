"""Mémoire de secteur — fraîcheur, version, fusion, traçabilité (V2-78).

POURQUOI. Les passes web pèsent ~150-170 ct sur ~200 ct de coût marginal par guide
(mesuré sur `api_costs`, 3 jours : reputed_sorties 47,8 ct en moyenne, rental_web 21,
activities 28, markets 21, babysitter 17, service_rules 12 ; la traduction 0,9 ct et le
juge 2 ct sont négligeables). Elles tournaient à neuf pour chaque guide, même dans un
secteur déjà exploré la veille.

LA PRIORITÉ N'EST PAS L'ÉCONOMIE. « La pertinence d'une information à jour prime sur
l'économie : une donnée périmée est un guide qui trompe » (André, 18/09). Ce module
n'est donc PAS un cache : c'est une mémoire **datée et versionnée**, qu'on ne consomme
que si l'on peut répondre OUI aux deux questions — est-elle assez RÉCENTE pour ce type
d'information ? a-t-elle été écrite par le PROMPT D'AUJOURD'HUI ?

LES DEUX QUESTIONS, ET POURQUOI LES DEUX.

1. **Fraîcheur, par NATURE de l'information.** Un commerce ferme, un loueur change de
   numéro, un bar à chicha ouvre : 21 jours. Une plage, un sentier, un site historique
   ne bougent pas : 90 jours. Le délai est un réglage, jamais une valeur en dur.

2. **Version de contenu — leçon payée DEUX FOIS.** Une mémoire récente mais écrite par
   un prompt PÉRIMÉ est pire qu'une absence de mémoire : elle rend tout correctif de
   prompt INVISIBLE, puisque l'appel n'a plus lieu. C'est arrivé aux activités (V2-73b :
   positions jamais tentées, l'étape sautée parce que le fait était « frais ») PUIS à la
   chicha d'Adeje (V2-77f : prompt élargi sans effet, contacts absents, « 3 candidats sur
   6 » — on corrigeait le prompt et rien ne changeait). Toute passe estampille donc sa
   version ; un bump invalide la mémoire du secteur. **Une passe sans version n'a pas le
   droit à la mémoire** (`memory_decision` l'exige).

L'INVARIANT (acquis V2-56c, généralisé ici) : **la mémoire s'ENRICHIT, ne se VIDE pas.**
Une collecte fraîche qui rend moins que ce qu'on savait ne doit jamais faire disparaître
ce qu'on savait — le web est capricieux, un guide ne doit pas maigrir parce qu'une
recherche a moins bien répondu ce jour-là. `merge_items` fusionne par identité de nom, le
FRAIS gagnant sur le champ (il est plus à jour), l'ancien survivant s'il n'est plus rendu.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class MemoryDecision:
    """Verdict sur la mémoire d'un secteur pour une passe donnée. PUR."""

    use: bool                      # consommer la mémoire (aucun appel web)
    age_days: int | None           # âge de la mémoire, None si aucune
    reason: str                    # 'memory' | 'absent' | 'stale' | 'version' | 'forced'
                                   # | 'empty' (V2-79 : marqueur sans pick, reputed_sorties)
    content: dict | None = None    # contenu mémorisé (même quand on re-collecte : fusion)

    def step_note(self, cost_cts: float | None = None) -> dict:
        """Traçabilité (V2-78 point 4) : ce que `steps` doit dire de cette passe, pour que
        le coût réel d'un guide soit LISIBLE — « mémoire (âge 3 j) » ou « collecte
        fraîche (12,4 ct) »."""
        if self.use:
            return {"source": "memory", "age_days": self.age_days}
        note: dict = {"source": "fresh", "why": self.reason}
        if self.age_days is not None:
            note["previous_age_days"] = self.age_days
        if cost_cts is not None:
            note["cost_cts"] = round(cost_cts, 2)
        return note

    def partial_note(self, cost_cts: float, asked: int) -> dict:
        """V2-118 — passe servie EN PARTIE par la mémoire (décision `use`) : les lieux
        INCONNUS du secteur (`asked`) ont été demandés au web et payés. L'étape le dit :
        source « mémoire + collecte partielle », nombre de lieux demandés, montant."""
        return {"source": PARTIAL, "source_label": PARTIAL_LABEL,
                "age_days": self.age_days, "asked": int(asked),
                "cost_cts": round(cost_cts, 2)}


# V2-118 — étiquette d'une passe servie en partie par la mémoire, en partie collectée.
PARTIAL = "memory_partial"
PARTIAL_LABEL = "mémoire + collecte partielle"


def memory_decision(fact: dict | None, age_days: int | None, *, max_age_days: int,
                    schema_v: int | None, refresh: bool = False) -> MemoryDecision:
    """Décide si la mémoire du secteur est CONSOMMABLE. PURE (aucune E/S) — le fait et son
    âge sont lus par l'appelant, la règle vit ici et NULLE PART AILLEURS.

    Refuse dans quatre cas, et le dit (`reason`, repris dans `steps`) :
      · `absent`  — rien en mémoire ;
      · `forced`  — `--refresh-sector` (recette, ou signalement d'une info périmée) ;
      · `stale`   — plus vieille que le délai propre à cette nature d'information ;
      · `version` — écrite par un schéma/prompt périmé (le piège V2-73b / V2-77f) ;
                    `schema_v=None` : nature sans version (activités, réglementaire —
                    l'âge seul décide).

    Dans TOUS les cas de refus, `content` porte quand même la mémoire existante : la
    collecte fraîche doit FUSIONNER avec elle, jamais l'écraser (invariant V2-56c).
    """
    if fact is None:
        return MemoryDecision(False, None, "absent")
    if refresh:
        return MemoryDecision(False, age_days, "forced", fact)
    if schema_v is not None and fact.get("v") != schema_v:
        return MemoryDecision(False, age_days, "version", fact)
    if age_days is None or age_days > max_age_days:
        return MemoryDecision(False, age_days, "stale", fact)
    return MemoryDecision(True, age_days, "memory", fact)


def _key(name: str | None) -> str:
    """Identité d'un lieu pour la fusion : nom sans accents, minuscule, alphanumérique.
    Assez souple pour reconnaître « Café de Roberte » et « Cafe de Roberte », assez strict
    pour ne pas confondre deux établissements distincts."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return " ".join("".join(c if c.isalnum() else " " for c in s.lower()).split())


def merge_items(old: list | None, fresh: list | None, *, key=None) -> list:
    """Fusionne la mémoire et une collecte fraîche — INVARIANT V2-78/V2-56c : **la mémoire
    s'enrichit, ne se vide pas**.

    Le FRAIS gagne sur le champ (il est plus à jour) ; ce que la collecte du jour n'a pas
    rendu SURVIT (le web est capricieux — un guide ne doit pas maigrir parce qu'une
    recherche a moins bien répondu). L'ordre est déterministe : les frais d'abord, dans
    leur ordre, puis les rescapés de la mémoire dans le leur → idempotent.

    `key` : identité d'un élément (défaut : son `name` normalisé). Un élément sans
    identité ne survit pas (il ne pourrait pas être reconnu au passage suivant).
    """
    ident = key or (lambda it: _key(it.get("name")))
    fresh = [it for it in (fresh or []) if isinstance(it, dict)]
    old = [it for it in (old or []) if isinstance(it, dict)]
    seen = {ident(it) for it in fresh if ident(it)}
    survivors = [it for it in old if ident(it) and ident(it) not in seen]
    return fresh + survivors


def activity_key(it: dict) -> str:
    """Identité d'une ACTIVITÉ (V2-97) : l'activité ET son lieu — « Surf » à deux plages
    reste deux entrées."""
    return _key(" ".join(str(it.get(k) or "") for k in ("activity", "place_name")))


def merge_map(old: dict | None, fresh: dict | None) -> dict:
    """Même invariant que `merge_items`, pour une mémoire en DICTIONNAIRE (V2-78b) —
    les règles de service mémorisent `{nom_normalisé: {phone, website, subtype…}}`.
    Le frais gagne clé par clé, ce qui n'a pas été redemandé SURVIT.

    MÉMOIRE NÉGATIVE (V2-78c) : une réponse VIDE (`{}` — « demandé, rien trouvé ») entre
    en mémoire pour une clé INCONNUE (sinon le lieu reste inconnu et relance l'appel à
    chaque guide), mais n'écrase JAMAIS une réponse pleine déjà acquise (le web est
    capricieux — le même invariant, clé par clé)."""
    out = dict(old or {})
    for k, v in (fresh or {}).items():
        if v or k not in out:
            out[k] = v or {}
    return out


def unknown_names(memory: dict | None, names) -> list:
    """Ce que la mémoire du secteur NE SAIT PAS encore (V2-78b). Les règles de service
    ne se sautent pas en bloc : deux guides voisins partagent l'essentiel de leur moisson,
    mais pas tout. On n'interroge donc le web que sur les lieux INCONNUS — la passe coûte
    alors proportionnellement à ce qu'elle apprend, et zéro quand elle n'apprend rien."""
    known = set(memory or {})
    return [n for n in names if n not in known]


def _billed_operation(step: str) -> str:
    """Opération `api_costs` qui facture un step. Les noms coïncident, SAUF les règles de
    service : un step PAR catégorie (`service_rules_rental`…), une seule opération
    `service_rules` pour toutes."""
    return "service_rules" if step.startswith("service_rules_") else step


def memory_contradictions(steps: dict | None, costs: dict | None) -> list[dict]:
    """GARDE DE COHÉRENCE (V2-78c). PURE. Compare, pour UN job, ce que `steps` DÉCLARE
    (`source: memory` = aucun appel) à ce qu'`api_costs` a ENCAISSÉ. Toute passe déclarée
    mémoire qui a facturé est une contradiction, renvoyée `[{"pass", "cost_cts"}]`.

    POURQUOI. Altea, 2e guide : `reputed_sorties` disait `memory` pendant qu'`api_costs`
    enregistrait 47,74 ct — l'économie annoncée était en partie fictive, et rien ne le
    signalait. Une mesure qui se contredit vaut moins que pas de mesure : on ne corrige
    pas seulement le cas vu, on rend le suivant IMPOSSIBLE À TAIRE.

    Opération partagée (`service_rules`) : la contradiction n'est certaine que si TOUS ses
    steps disent `memory` — dès qu'un seul a collecté à frais, le coût lui revient.

    V2-118 — une passe servie EN PARTIE par la mémoire qui a demandé des lieux au web
    (`source: memory_partial`, ou `memory` avec `asked > 0` — journal d'avant V2-118, cas
    de Barbate) a une RAISON de payer : pas d'alerte. Une passe « mémoire » qui paie sans
    aucun lieu demandé reste une contradiction."""
    steps = steps or {}
    costs = costs or {}
    by_op: dict[str, list[bool]] = {}       # opération → [la step justifie-t-elle un coût]
    for name, st in steps.items():
        if not isinstance(st, dict):
            continue
        src = st.get("source")
        if src in ("memory", "fresh", PARTIAL):
            justified = (src == "fresh"
                         or (src in ("memory", PARTIAL) and (st.get("asked") or 0) > 0))
            by_op.setdefault(_billed_operation(name), []).append(justified)
    out: list[dict] = []
    for op, justified in sorted(by_op.items()):
        billed = float(costs.get(op) or 0)
        if billed > 0 and not any(justified):
            out.append({"pass": op, "cost_cts": round(billed, 2)})
    return out


# ── V2-97 : RETROUVER la mémoire par le LIEU, plus par le nom tapé ────────────
#
# Constat (prod, 30/11) : deux guides à La Zenia, 113 m d'écart — le second a tout repayé
# (`why=absent`) parce que la mémoire était rangée sous `prop.city`, une SAISIE (« orihuela »,
# « ORIHUELA », « Orihuela », « La Zenia » : quatre fois le même lieu). Deux natures de faits,
# deux clés. La doctrine ci-dessus (fraîcheur + version, `memory_decision`) est INCHANGÉE :
# seule la manière de retrouver le fait change.

# Faits RÉGLEMENTAIRES : fixés par la commune (numéros d'urgence, tri, bruit) → clé =
# pays + commune OFFICIELLE du point (géocodage inverse), quelle que soit la saisie.
REGULATORY_FACT_TYPES = ("emergency_numbers", "waste_rules", "noise_rules")


def is_regulatory(fact_type: str) -> bool:
    """Nature d'un fait de secteur. Tout ce qui n'est pas réglementaire est GÉOGRAPHIQUE
    (lieux, services, activités : retrouvés par la proximité du point)."""
    return fact_type in REGULATORY_FACT_TYPES


def share_radius_m(density: int | None, cfg) -> int:
    """RAYON DE PARTAGE d'un fait géographique pour un guide de densité `density` (lieux de
    sortie nommés dans 5 km). PURE ; réglages dans `cfg` (settings), aucune valeur en dur.

      · densité inconnue ou nulle → rayon de base (5 km) ;
      · densité < seuil rural (60) → rayon rural (10 km) ;
      · sinon base × √(pivot / densité), borné entre le plancher (1 km) et la base.
    """
    base = cfg.sector_share_base_m
    if not density or density <= 0:
        return int(base)
    if density < cfg.sector_share_rural_density:
        return int(cfg.sector_share_rural_m)
    r = base * (cfg.sector_share_pivot_density / density) ** 0.5
    return int(round(max(cfg.sector_share_floor_m, min(base, r))))


def norm_place(name: str | None) -> str:
    """Forme normalisée d'un nom de commune (clé) : sans accents, casse neutralisée,
    ponctuation → espace. MÊME règle que `dedup._norm` (et que la fonction SQL
    `casaguide_norm` de la migration 051 — parité testée)."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return " ".join("".join(c if c.isalnum() else " " for c in s.lower()).split())


# Niveaux Nominatim. Commune : `city` > `town` > `village` > `municipality` — la
# `municipality` n'est qu'un dernier recours : en France elle désigne l'ARRONDISSEMENT
# (« Nîmes » pour Le Grau-du-Roi, mesuré le 01/12) ; une clé plus fine ne fait que moins
# partager, une clé trop large partagerait des règles fausses.
_COMMUNE_KEYS = ("city", "town", "village", "municipality")
# Localité lisible (quartier, lieu-dit) : le premier niveau présent et DIFFÉRENT de la
# commune. `suburb` d'abord : c'est le nom que l'on reconnaît (Seminyak, Ciutat Vella).
_LOCALITY_KEYS = ("suburb", "quarter", "neighbourhood", "hamlet", "village")
# Préfixes de lotissement retirés du libellé (« Urbanización La Zenia II » → « La Zenia »).
_DEVELOPMENT_PREFIX = ("urbanizacion ", "urbanización ", "urb. ", "urb ",
                       "residencial ", "lotissement ")
_TRAILING_ROMAN = (" ii", " iii", " iv", " v", " vi")


def _clean_locality(name: str) -> str:
    s = (name or "").strip()
    low = s.lower()
    for p in _DEVELOPMENT_PREFIX:
        if low.startswith(p):
            s = s[len(p):].strip()
            low = s.lower()
            break
    for suf in _TRAILING_ROMAN:
        if low.endswith(suf) and len(s) > len(suf) + 2:
            s = s[: -len(suf)].strip()
            break
    return s


_PARTICLES = {"de", "del", "della", "di", "du", "des", "da", "do", "dos", "das", "la",
              "le", "les", "el", "els", "lo", "los", "las", "sa", "ses", "y", "i", "e",
              "et", "en", "sur", "sous", "am", "an", "im", "der", "die", "van", "von",
              "aan", "op", "ter", "ten"}


def _cap_word(w: str, first: bool) -> str:
    if not w:
        return w
    if "'" in w or "’" in w:                       # l'escala → L'Escala, d'avray → d'Avray
        q = "'" if "'" in w else "’"
        head, _, tail = w.partition(q)
        return (_cap_word(head, first) if first else head.lower()) + q + _cap_word(tail, True)
    if not first and w.lower() in _PARTICLES:
        return w.lower()
    return w[:1].upper() + w[1:].lower()


def _cap(s: str) -> str:
    """Nom de lieu CORRECTEMENT capitalisé. Une graphie à casse mixte vient d'une source
    soignée (« el Gòtic » → « El Gòtic », « McAllen » intact) : seule l'initiale est
    relevée. Une graphie tout en minuscules ou tout en capitales (saisie : « orihuela »,
    « ORIHUELA ») est recomposée mot à mot, particules en minuscules hors tête
    (« le grau-du-roi » → « Le Grau-du-Roi »)."""
    if not s:
        return s
    if s != s.lower() and s != s.upper():
        return s[:1].upper() + s[1:]
    out, first = [], True
    for word in s.split(" "):
        parts = word.split("-")
        parts = [_cap_word(pt, first and i == 0) for i, pt in enumerate(parts)]
        out.append("-".join(parts))
        if word:
            first = False
    return " ".join(out)


def place_from_reverse(address: dict | None) -> dict | None:
    """Commune officielle + libellé de lieu depuis le bloc `address` d'un géocodage inverse
    Nominatim. PURE. `None` si aucune commune n'est lisible (repli sur la saisie).

    Renvoie `{"commune", "commune_norm", "label"}` — libellé = « localité, commune » quand
    elles diffèrent (« La Zenia, Orihuela »), la commune seule sinon."""
    if not isinstance(address, dict):
        return None
    commune = next((address[k].strip() for k in _COMMUNE_KEYS
                    if isinstance(address.get(k), str) and address[k].strip()), None)
    if not commune or not norm_place(commune):
        return None
    cn = norm_place(commune)
    locality = None
    for k in _LOCALITY_KEYS:
        v = address.get(k)
        if isinstance(v, str) and v.strip():
            cleaned = _clean_locality(v)
            if cleaned and norm_place(cleaned) != cn and norm_place(cleaned) not in cn:
                locality = cleaned
                break
            if norm_place(cleaned) == cn:
                break      # le niveau le plus fin EST la commune : rien à ajouter
    label = f"{_cap(locality)}, {_cap(commune)}" if locality else _cap(commune)
    return {"commune": _cap(commune), "commune_norm": cn, "label": label}


def place_fallback(city: str | None) -> dict:
    """Repli quand le géocodage inverse échoue : la SAISIE normalisée sert de clé, le
    libellé reste la saisie telle quelle (aucune capitalisation inventée)."""
    city = (city or "").strip()
    return {"commune": city, "commune_norm": norm_place(city), "label": city}


def display_place(prop: dict) -> str | None:
    """Nom de lieu à AFFICHER pour un guide VOYAGEUR : le libellé système (correctement
    capitalisé) s'il existe, sinon la ville saisie (fiches antérieures : affichage
    inchangé). Le guide de LOGEMENT n'appelle jamais cette fonction."""
    label = (prop.get("place_label") or "").strip()
    if label:
        return ", ".join(_cap(p.strip()) for p in label.split(","))
    return prop.get("city")
