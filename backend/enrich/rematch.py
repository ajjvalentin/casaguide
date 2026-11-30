"""Recherche d'un REMPLAÇANT pour une fiche OSM disparue ou requalifiée (V2-94).

« Disparu à la source » ne veut pas dire « lieu fermé » : la recette du 23/11 a montré
que l'objet OSM est souvent REMPLACÉ (le nœud « Aéroport de Sion » supprimé au profit
d'un contour) ou RÉÉTIQUETÉ, pas le lieu. Avant de poser la moindre question au
propriétaire, on cherche donc, autour de la fiche et dans sa catégorie, un autre
élément qui porte le même nom.

- `search_radius(category)` : rayon de recherche (large pour les objets étendus) ;
- `pick_replacement(poi, candidates)` : décision PURE (aucune base, aucun réseau),
  testée seule ;
- `default_fetch(…)` : la requête Overpass réelle (mêmes sélecteurs que la moisson) —
  injectable, les tests n'en font jamais.

Rattacher = `source_ref` prend la valeur du remplaçant ; RIEN d'autre (ni nom, ni
adresse, ni position, ni description) — c'est `enrich/refresh.py` qui l'écrit,
journalisé et annulable.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import fusion, overpass
from .settings import settings

# fetch(category, lat, lon, radius_m, country_code) -> [éléments Overpass bruts]
RematchFetch = Callable[[str, float, float, int, "str | None"], list[dict]]


def search_radius(category: str) -> int:
    """Rayon de recherche d'un remplaçant pour une catégorie (réglages)."""
    if category in settings.rematch_large_categories:
        return settings.rematch_radius_large_m
    return settings.rematch_radius_m


def can_search(category: str) -> bool:
    """Une catégorie sans sélecteur OSM (créée par le web) n'a pas de remplaçant OSM."""
    return category in overpass.CATEGORY_SELECTORS


def default_fetch(category: str, lat: float, lon: float, radius_m: int,
                  country_code: str | None) -> list[dict]:
    """Requête Overpass réelle : sélecteurs de la moisson (y compris ceux du pays),
    politique de nouvelles tentatives de la revérification."""
    return overpass.fetch_around(overpass._selectors_for(category, country_code),
                                 lat, lon, radius_m, policy=overpass.refresh_policy())


# ── Décision ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Candidate:
    """Un élément examiné : son score de nom et, s'il est écarté, pourquoi."""
    ref: str
    name: str | None
    score: float
    distance_m: int | None
    excluded: str | None = None     # origin | closed | category | unnamed | None

    def as_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "name": self.name, "score": round(self.score, 3),
                "distance_m": self.distance_m, "excluded": self.excluded}


@dataclass(frozen=True)
class Decision:
    """Issue de la recherche. `action` : 'relink' (rattacher à `ref`) | 'none'.
    `reason` : match | no_candidate | ambiguous | generic_name | no_position |
    no_selectors (catégorie sans sélecteur OSM)."""
    action: str
    reason: str
    ref: str | None = None
    score: float | None = None
    element: dict | None = field(default=None, compare=False)   # élément retenu (brut)
    candidates: tuple[Candidate, ...] = ()

    def evidence(self) -> dict[str, Any]:
        """Forme JSON pour `poi_reviews.evidence` (candidats écartés et pourquoi)."""
        return {"action": self.action, "reason": self.reason, "ref": self.ref,
                "score": None if self.score is None else round(self.score, 3),
                "min_similarity": settings.rematch_min_similarity,
                "candidates": [c.as_dict() for c in self.candidates]}


def _ref_of(el: dict) -> str:
    return f'{el.get("type")}/{el.get("id")}'


def _pos(el: dict) -> tuple[float | None, float | None]:
    c = el.get("center") or {}
    return (el.get("lat") if el.get("lat") is not None else c.get("lat"),
            el.get("lon") if el.get("lon") is not None else c.get("lon"))


def poi_names(poi: dict) -> list[str]:
    """Noms connus de la fiche : le nom affiché et sa variante locale
    (`completion_meta._name_local`, écriture d'origine)."""
    names = [poi.get("name")]
    local = ((poi.get("completion_meta") or {}).get("_name_local"))
    if local:
        names.append(local)
    return [n for n in names if n and n.strip()]


def pick_replacement(poi: dict, candidates: list[dict], *,
                     min_similarity: float | None = None) -> Decision:
    """Décide du remplaçant d'une fiche. PURE.

    `poi` : {source_ref, name, category_code, lat, lon, completion_meta, country_code}.
    `candidates` : éléments Overpass bruts autour de la fiche.

    Écartés : l'élément d'origine, les éléments fermés, ceux qui ne correspondent pas
    à la catégorie, ceux sans nom. Score = meilleure similarité (`fusion.
    name_similarity`) entre un nom connu de la fiche et le nom de l'élément.
    Rattachement si, et seulement si, EXACTEMENT un candidat atteint `min_similarity`
    et que le nom de la fiche n'est pas générique."""
    thr = settings.rematch_min_similarity if min_similarity is None else min_similarity
    names = poi_names(poi)
    cat, cc = poi.get("category_code"), poi.get("country_code")
    la, lo = poi.get("lat"), poi.get("lon")
    seen: set[str] = set()
    examined: list[Candidate] = []
    for el in candidates:
        ref = _ref_of(el)
        if ref in seen:
            continue
        seen.add(ref)
        tags = el.get("tags") or {}
        nm = tags.get("name")
        clat, clon = _pos(el)
        dist = (overpass.haversine_m(la, lo, clat, clon)
                if None not in (la, lo, clat, clon) else None)
        score = max((fusion.name_similarity(n, nm) for n in names), default=0.0) if nm else 0.0
        if ref == poi.get("source_ref"):
            why = "origin"
        elif not nm:
            why = "unnamed"
        elif overpass.is_closed(tags):
            why = "closed"
        elif not overpass.category_matches(cat, tags, cc):
            why = "category"
        else:
            why = None
        examined.append(Candidate(ref, nm, score, dist, why))
    examined.sort(key=lambda c: (-c.score, c.distance_m if c.distance_m is not None else 10**9))
    cands = tuple(examined)

    if overpass.is_generic_name(poi.get("name")):
        return Decision("none", "generic_name", candidates=cands)
    strong = [c for c in examined if c.excluded is None and c.score >= thr]
    if not strong:
        return Decision("none", "no_candidate", candidates=cands)
    if len(strong) > 1:
        return Decision("none", "ambiguous", candidates=cands)
    best = strong[0]
    element = next(el for el in candidates if _ref_of(el) == best.ref)
    return Decision("relink", "match", ref=best.ref, score=best.score,
                    element=element, candidates=cands)


def search(poi: dict, fetch: RematchFetch | None = None) -> Decision:
    """Cherche (réseau) puis décide. `poi` doit porter sa position."""
    if poi.get("lat") is None or poi.get("lon") is None:
        return Decision("none", "no_position")
    cat = poi.get("category_code")
    if not can_search(cat):
        return Decision("none", "no_selectors")
    fetch = fetch or default_fetch
    els = fetch(cat, poi["lat"], poi["lon"], search_radius(cat), poi.get("country_code"))
    return pick_replacement(poi, els)
