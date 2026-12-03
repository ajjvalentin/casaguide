"""Validation des POI suggérés par le pipeline (§5.1 étape 5).

Le propriétaire approuve, édite ou rejette chaque suggestion. Ces statuts sont
ensuite respectés par le pipeline : un POI arbitré n'est jamais réécrit lors
d'un ré-enrichissement (invariant 1, couvert côté enrich/db.py).
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from enrich import content_rules

from .. import repo
from ..deps import (Conn, DistanceComputer, NominatimSearcher, OwnedProperty,
                    get_distance_computer, get_poi_searcher,
                    require_write_access)
from ..schemas import PoiCandidateOut, PoiCreateIn, PoiEditIn, PoiStatusIn

router = APIRouter(prefix="/api/properties/{property_id}/pois", tags=["pois"])

_STATUSES = {"suggested", "approved", "edited", "rejected"}


@router.get("")
def list_pois(conn: Conn, prop: OwnedProperty,
              status_filter: str | None = Query(default=None, alias="status")):
    """Liste les POI du logement, éventuellement filtrés par statut (écran de
    validation : `?status=suggested`)."""
    if status_filter and status_filter not in _STATUSES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Statut invalide : {status_filter}")
    rows = repo.list_pois(conn, str(prop["id"]), status_filter)
    return with_display_names(rows, prop)


def with_display_names(rows: list[dict], prop: dict) -> list[dict]:
    """V2-98 : `display_name` = le nom tel que le guide l'affiche (« Pharmacie Playa
    Flamenca »), en LECTURE seulement — `name` reste le champ édité. Libellé français
    (back-office FR). Même règle que le guide (`content_rules.clear_kind`)."""
    places = content_rules.guide_places(prop, rows)
    for r in rows:
        kind = content_rules.clear_kind(r.get("name"), r.get("category_code"), places)
        label = (r.get("category_name") or {}).get("fr") if kind else None
        r["display_name"] = content_rules.apply_clear_kind(r.get("name"), kind, label)
        r.pop("source_places", None)
    return rows


# ── Ajout manuel de lieux (M-22) ─────────────────────────────────────────────

@router.get("/categories")
def poi_categories(conn: Conn, prop: OwnedProperty):
    """Catalogue des catégories POI (pour le sélecteur de l'ajout manuel)."""
    return repo.list_categories(conn)


@router.get("/search", response_model=list[PoiCandidateOut])
def search_pois(conn: Conn, prop: OwnedProperty,
                searcher: Annotated[NominatimSearcher, Depends(get_poi_searcher)],
                q: Annotated[str, Query(min_length=2)]):
    """Recherche Nominatim biaisée autour du logement (M-22). Hors quota
    d'enrichissement (aucun appel IA). Le propriétaire édite puis valide les
    candidats via POST. `OwnedProperty` garantit l'isolation multi-tenant."""
    return searcher(q, prop.get("lat"), prop.get("lon"))


@router.post("", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_write_access)])
def create_poi(payload: PoiCreateIn, conn: Conn, prop: OwnedProperty,
               computer: Annotated[DistanceComputer, Depends(get_distance_computer)]):
    """Crée un POI saisi par le propriétaire (source='owner', status='approved').
    Distances calculées à l'insertion (OSRM + repli haversine, comme le pipeline).
    Sans rapport avec le quota d'enrichissement (aucun job, aucun appel IA)."""
    if not repo.poi_category_exists(conn, payload.category_code):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Catégorie inconnue : {payload.category_code}")
    data = payload.model_dump()
    dist = {"dist_walk_m": None, "walk_min": None,
            "dist_drive_m": None, "drive_min": None}
    if prop.get("lat") is not None and prop.get("lon") is not None:
        pts = [{"lat": payload.lat, "lon": payload.lon}]
        computer((prop["lat"], prop["lon"]), pts)
        dist = {k: pts[0].get(k) for k in dist}
    poi = repo.create_manual_poi(conn, str(prop["id"]), {**data, **dist})
    if not poi:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Création du lieu impossible")
    return poi


def _require_poi(conn, property_id: str, poi_id: str) -> dict:
    poi = repo.get_poi(conn, property_id, poi_id)
    if not poi:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="POI introuvable pour ce logement")
    return poi


@router.post("/{poi_id}/approve", dependencies=[Depends(require_write_access)])
def approve_poi(poi_id: str, conn: Conn, prop: OwnedProperty):
    _require_poi(conn, str(prop["id"]), poi_id)
    return repo.set_poi_status(conn, str(prop["id"]), poi_id, "approved")


@router.post("/{poi_id}/reject", dependencies=[Depends(require_write_access)])
def reject_poi(poi_id: str, conn: Conn, prop: OwnedProperty):
    _require_poi(conn, str(prop["id"]), poi_id)
    return repo.set_poi_status(conn, str(prop["id"]), poi_id, "rejected")


@router.post("/{poi_id}/status", dependencies=[Depends(require_write_access)])
def set_poi_status(poi_id: str, payload: PoiStatusIn, conn: Conn, prop: OwnedProperty):
    """Positionne le statut d'un POI (annulation réversible d'un Approuver/Rejeter,
    M-23 : restaure le statut précédent, y compris 'suggested')."""
    _require_poi(conn, str(prop["id"]), poi_id)
    return repo.set_poi_status(conn, str(prop["id"]), poi_id, payload.status)


@router.patch("/{poi_id}", dependencies=[Depends(require_write_access)])
def edit_poi(poi_id: str, payload: PoiEditIn, conn: Conn, prop: OwnedProperty):
    """Édite un POI (catégorie, nom, description, commentaire…) et le passe en
    'edited'. La requalification de catégorie (V2-37 volet 2) est validée contre
    poi_categories (422 si inconnue). V2-93 : un enregistrement sans aucun
    changement laisse la fiche telle quelle (statut compris) ; un champ envoyé vide
    l'efface et le verrouille ; vider le nom ou la catégorie → 422."""
    _require_poi(conn, str(prop["id"]), poi_id)
    if (payload.category_code is not None
            and not repo.poi_category_exists(conn, payload.category_code)):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Catégorie inconnue : {payload.category_code}")
    try:
        return repo.edit_poi(conn, str(prop["id"]), poi_id,
                             payload.model_dump(exclude_unset=True))
    except repo.PoiEditError as exc:   # nom / catégorie vidés (V2-93)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=str(exc)) from exc
