"""Mémoire de secteur d'UNE génération (V2-97) : où retrouver chaque fait, et lesquels
ont été retenus.

Le pipeline ne connaît plus de clé : il demande `mem.get(conn, fact_type)` et écrit
`mem.put(conn, fact_type, contenu)`. La nature du fait (`sector.is_regulatory`) choisit
la clé — commune officielle, ou proximité du point dans le rayon de partage du guide.

V2-97c — PRÉFÉRER UN FAIT VALABLE À UN FAIT PLUS PROCHE. `decide` parcourt les faits
géographiques du rayon du plus proche au plus lointain et retient le PREMIER que
`sector.memory_decision` accepte (à distance égale, le plus récent). S'il n'y en a aucun,
la décision est celle du plus proche (motif stale/version/forced, son contenu porté pour
la fusion) et `put` met à jour CETTE ligne. Avant V2-97c, seul le plus proche était
regardé : un fait d'ancienne version à 50 m masquait un fait valable à 423 m (La Zenia,
2/12 — marchés et livraison repayés). La règle (âge, version, forçage) reste dans
`memory_decision` : aucun filtre recopié en SQL ni ici.

Un fait périmé du rayon qui n'est jamais le plus proche valable n'est ni lu ni écrit : il
reste en base, intact, sans effet — jusqu'au jour où plus aucun fait valable ne le
devance ET qu'il est le plus proche ; une collecte fraîche le met alors à jour (fusion).

`put` met à jour LE fait retenu par `decide`/`get` — la fusion des contenus
(`merge_items`) reste à l'appelant, comme avant — sinon en crée un au point du guide.
Chaque fait lu ou écrit est noté dans `used` ({type: id}) : la fiche les garde
(`properties.area_fact_ids`) et l'affichage les lit tels quels.

Les faits RÉGLEMENTAIRES (une seule référence par commune) ne sont pas concernés.
"""
from __future__ import annotations

import contextlib

from enrich import db, sector
from enrich.settings import settings


def _is_truncated(content) -> bool:
    """Le fait est-il né d'une réponse TRONQUÉE (V2-112, `claude_enrich.truncation_mark`) ?"""
    return isinstance(content, dict) and content.get("truncated") is True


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
        self._passed: dict[str, list[dict]] = {}   # plus proches refusés (V2-97c)
        # V2-112 : faits retenus (relus ou écrits) nés d'une réponse TRONQUÉE.
        self._truncated: dict[str, bool] = {}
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
        self._passed.pop(fact_type, None)
        if row is not None:
            self.used[fact_type] = str(row["id"])
        return row

    def decide(self, conn, fact_type: str, *, max_age_days: int, schema_v: int | None,
               refresh: bool = False) -> sector.MemoryDecision:
        """Décision de mémoire d'une passe (V2-97c). Géographique : le plus proche fait du
        rayon que `memory_decision` ACCEPTE ; aucun → la décision du plus proche (son
        contenu, pour la fusion, et c'est lui que `put` mettra à jour) ; `refresh` →
        collecte forcée sur le plus proche. Réglementaire : la référence de la commune."""
        def judge(row):
            return sector.memory_decision(
                row["content"] if row else None, row["age_days"] if row else None,
                max_age_days=max_age_days, schema_v=schema_v, refresh=refresh)

        if sector.is_regulatory(fact_type):
            return judge(self.find(conn, fact_type))
        rows = db.find_facts_near(conn, self.country_code, fact_type,
                                  self.lat, self.lon, self.radius_m)
        chosen, dec, passed = None, None, []
        if not refresh:
            for row in rows:
                d = judge(row)
                if d.use:
                    chosen, dec = row, d
                    break
                passed.append({"id": str(row["id"]), "dist_m": row["dist_m"],
                               "age_days": row["age_days"], "why": d.reason})
        if chosen is None:
            chosen = rows[0] if rows else None
            dec, passed = judge(chosen), []
        self._found[fact_type] = chosen
        self._passed[fact_type] = passed
        if chosen is not None:
            self.used[fact_type] = str(chosen["id"])
        self._truncated[fact_type] = bool(dec.use and _is_truncated(chosen["content"]))
        return dec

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

    @contextlib.contextmanager
    def preview(self):
        """Décisions SANS trace (V2-100) : le lancement anticipé des collectes web prend la
        décision que chaque passe prendra à sa place, sans toucher à ce que la passe lira
        (fait retenu, faits écartés, `used`) — tout est rétabli à la sortie du bloc."""
        found, passed, used = dict(self._found), dict(self._passed), dict(self.used)
        try:
            yield self
        finally:
            self._found.clear(); self._found.update(found)
            self._passed.clear(); self._passed.update(passed)
            self.used.clear(); self.used.update(used)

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
        self._truncated[fact_type] = _is_truncated(content)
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
        if self._truncated.get(fact_type):
            # V2-112 : le fait retenu est né d'une réponse tronquée (liste incomplète).
            out["fact_truncated"] = True
        passed = self._passed.get(fact_type)
        if passed:
            # V2-97c : des faits plus proches ont été écartés (périmés / ancienne version)
            # au profit d'un fait valable plus loin — on le DIT.
            out["passed_over"] = [{"m": p["dist_m"], "why": p["why"]} for p in passed]
        return out

    def passed_over(self, fact_type: str) -> list[dict]:
        """Faits plus proches écartés par la dernière `decide` de ce type (V2-97c)."""
        return list(self._passed.get(fact_type) or [])

    def describe(self) -> dict:
        return {"commune": self.place["commune"],
                "commune_norm": self.place["commune_norm"],
                "label": self.place["label"], "place_source": self.place_source,
                "density": self.density, "density_source": self.density_source,
                "radius_m": self.radius_m}
