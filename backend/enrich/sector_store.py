"""Mémoire de secteur d'UNE génération (V2-97) : où retrouver chaque fait, et lesquels
ont été retenus.

Le pipeline ne connaît plus de clé : il demande `mem.get(conn, fact_type)` et écrit
`mem.put(conn, fact_type, contenu)`. La nature du fait (`sector.is_regulatory`) choisit
la clé — commune officielle, ou proximité du point dans le rayon de partage du guide.

`put` met à jour LE fait retrouvé par `get` (le plus proche dans le rayon, même périmé)
— la fusion des contenus (`merge_items`) reste à l'appelant, comme avant — sinon en crée
un au point du guide. Chaque fait lu ou écrit est noté dans `used` ({type: id}) : la
fiche les garde (`properties.area_fact_ids`) et l'affichage les lit tels quels.

La doctrine de consommation (`sector.memory_decision`) est INCHANGÉE.
"""
from __future__ import annotations

from enrich import db, sector
from enrich.settings import settings


class SectorMemory:
    def __init__(self, *, country_code: str, lat: float, lon: float,
                 density: int | None, place: dict, density_source: str = "none",
                 place_source: str = "reverse") -> None:
        self.country_code = (country_code or "").upper()
        self.lat, self.lon = lat, lon
        self.density = density
        self.density_source = density_source
        self.radius_m = sector.share_radius_m(density, settings)
        self.place = place
        self.place_source = place_source
        self._found: dict[str, dict | None] = {}
        self.used: dict[str, str] = {}

    # ── Lecture ─────────────────────────────────────────────────────────────
    def find(self, conn, fact_type: str) -> dict | None:
        if sector.is_regulatory(fact_type):
            row = db.find_fact_commune(conn, self.country_code,
                                       self.place["commune_norm"], fact_type)
        else:
            row = db.find_fact_near(conn, self.country_code, fact_type,
                                    self.lat, self.lon, self.radius_m)
        self._found[fact_type] = row
        if row is not None:
            self.used[fact_type] = str(row["id"])
        return row

    def get(self, conn, fact_type: str) -> tuple[dict | None, int | None]:
        """`(contenu, âge en jours)` — même contrat que l'ancien `get_area_fact_with_age`."""
        row = self.find(conn, fact_type)
        if row is None:
            return None, None
        return row["content"], row["age_days"]

    def content(self, conn, fact_type: str) -> dict | None:
        """Contenu ACTUEL du fait retenu (après une écriture dans la même transaction)."""
        fid = self.used.get(fact_type)
        if fid:
            return db.get_fact_content(conn, fid)
        content, _age = self.get(conn, fact_type)
        return content

    # ── Écriture ────────────────────────────────────────────────────────────
    def put(self, conn, fact_type: str, content: dict, source: str) -> str:
        if fact_type not in self._found:
            self.find(conn, fact_type)
        if sector.is_regulatory(fact_type):
            fid = db.save_fact_commune(
                conn, country_code=self.country_code, commune=self.place["commune"],
                commune_norm=self.place["commune_norm"], fact_type=fact_type,
                content=content, source=source)
        else:
            prev = self._found.get(fact_type)
            fid = db.save_fact_near(
                conn, fact_id=str(prev["id"]) if prev else None,
                country_code=self.country_code, admin_area=self.place["commune"],
                fact_type=fact_type, content=content, source=source,
                lat=self.lat, lon=self.lon, density=self.density)
            if prev is None:
                # Le fait vient de naître ICI : la suite du run le retrouve à 0 m.
                self._found[fact_type] = {"id": fid, "content": content, "age_days": 0,
                                          "dist_m": 0}
        self.used[fact_type] = fid
        return fid

    def put_many(self, conn, facts: dict[str, dict], source: str) -> None:
        for ft, content in facts.items():
            self.put(conn, ft, content, source)

    def forget(self, conn, fact_type: str, fact_id: str) -> None:
        """Annule un fait RÉSERVÉ dans cette transaction et resté vide (marqueur
        éditorial sans pick persisté, V2-79)."""
        db.delete_fact(conn, fact_id)
        self._found.pop(fact_type, None)
        if self.used.get(fact_type) == fact_id:
            self.used.pop(fact_type)

    # ── Traçabilité ─────────────────────────────────────────────────────────
    def note(self, fact_type: str) -> dict:
        """Où la mémoire a été cherchée/trouvée, pour `steps` (distance ou commune)."""
        row = self._found.get(fact_type)
        if sector.is_regulatory(fact_type):
            return {"key": "commune", "commune": self.place["commune_norm"]}
        out: dict = {"key": "near", "radius_m": self.radius_m}
        if row is not None and row.get("dist_m") is not None:
            out["memory_m"] = row["dist_m"]
        return out

    def describe(self) -> dict:
        return {"commune": self.place["commune"],
                "commune_norm": self.place["commune_norm"],
                "label": self.place["label"], "place_source": self.place_source,
                "density": self.density, "density_source": self.density_source,
                "radius_m": self.radius_m}
