"""Accès PostgreSQL du pipeline (psycopg 3).

Toutes les écritures sont idempotentes :
  - pois       : ON CONFLICT (property_id, source, source_ref) -> mise à jour
                 (nécessite la migration 001, index unique partiel)
  - area_facts : réglementaire → ON CONFLICT sur la référence de commune ; géographique →
                 mise à jour du fait le plus proche retrouvé, sinon création (V2-97)
Un POI déjà 'approved'/'edited'/'rejected' par le propriétaire n'est jamais
écrasé par un nouvel enrichissement (respect du workflow §5.1 étape 5) — sauf, sur une
fiche RETENUE, les trois champs simples `phone`/`website`/`opening_hours`, qui suivent
la source selon le verrou par champ (V2-93, `locks.plan_refresh`).
"""
from __future__ import annotations

import json
from typing import Any

import psycopg
from psycopg.rows import dict_row

from . import content_rules, locks
from .journal import JournalConnection, acting
from .settings import settings


def connect() -> psycopg.Connection:
    """Connexion du projet. `JournalConnection` (V2-92) : identique à une connexion
    psycopg tant qu'aucun auteur n'y est lié (`journal.bind`, pipeline)."""
    return JournalConnection.connect(settings.db_dsn, row_factory=dict_row)


# ── Lectures ─────────────────────────────────────────────────────────────────

def load_property(conn, property_id: str) -> dict:
    row = conn.execute(
        """SELECT id, name, address_line1, address_line2, postal_code, city,
                  region, country_code, default_lang, guest_guide, demo,
                  official_commune, official_commune_norm, place_label,
                  ST_Y(geom) AS lat, ST_X(geom) AS lon, geocode_source
           FROM properties WHERE id = %s""",
        (property_id,),
    ).fetchone()
    if not row:
        raise LookupError(f"Logement introuvable : {property_id}")
    return row


def load_categories(conn) -> list[dict]:
    # `max_radius_m` (V2-44) : rayon maximal de complétion en rural. NULL = pas
    # d'escalade (l'appelant retombe sur `default_radius_m`).
    return conn.execute(
        "SELECT code, default_radius_m, max_radius_m FROM poi_categories ORDER BY code"
    ).fetchall()


# ── Écritures ────────────────────────────────────────────────────────────────

def save_geocode(conn, property_id: str, lat: float, lon: float,
                 source: str, accuracy: str) -> None:
    conn.execute(
        """UPDATE properties
           SET geom = ST_SetSRID(ST_MakePoint(%s, %s), 4326),
               geocode_source = %s, geocode_accuracy = %s
           WHERE id = %s""",
        (lon, lat, source, accuracy, property_id),
    )


def _plausible_or_none(phone: str | None, category: str | None = None) -> str | None:
    """V2-98 : un téléphone invraisemblable n'est jamais enregistré (pays inconnu ici —
    `content_rules.plausible_phone` ; V2-98b : jamais filtré en urgence/santé)."""
    return phone if content_rules.plausible_phone(phone, None, category) else None


def upsert_pois(conn, property_id: str, category: str, pois: list[dict],
                country_code: str | None = None) -> int:
    """Insère/actualise les POI suggérés. Ne touche JAMAIS le contenu d'une fiche
    déjà arbitrée (invariant 1) — À UNE EXCEPTION, gravée et étroite (V2-38bis) : la
    seule colonne `locality` est complétée quel que soit le statut.

    **Pourquoi cette exception ne viole pas l'invariant 1.** Le guide n'affiche que
    les fiches RETENUES (approved/edited) ; or l'upsert ne mettait à jour que les
    `suggested`, si bien qu'AUCUNE localité (V2-38) n'atteignait jamais le guide
    (re-run Ardon 18/08 : 0 localité affichée). `locality` est une **métadonnée**
    (jamais du contenu rédigé), issue de la **même source OSM** (même `source_ref`) :
    la compléter ne « réenrichit » pas la fiche, ça remplit un trou. La forme
    `COALESCE(pois.locality, EXCLUDED.locality)` pour les fiches retenues **interdit
    par construction tout écrasement** — une localité saisie ou éditée est conservée,
    seul un NULL est comblé. **Tous les autres champs** (nom, description, téléphone,
    catégorie, coup de cœur, distances, `fetched_at`…) restent STRICTEMENT hors
    upsert pour une fiche retenue (self-assignment `= pois.x`).

    Structure : plus de `WHERE pois.status = 'suggested'` global (il empêchait la
    branche retenue) ; chaque champ est gardé par un `CASE` sur le statut.

    **V2-93 — les trois champs simples d'une fiche retenue suivent la source.**
    `phone`, `website`, `opening_hours` d'une fiche `approved`/`edited` reçoivent la
    valeur de la SOURCE D'ORIGINE (`locks.source_values_of` : jamais un comblement
    Overture/éditorial/fusion) selon EXACTEMENT la règle de `locks.plan_refresh` —
    champ hors `human_fields`, valeur source non vide (`~ '\\S'`), sinon inchangé.
    Parité SQL ↔ Python prouvée par test sur la même matrice de cas. Une fiche
    `rejected` reste entièrement intouchée ; tout le reste d'une fiche retenue aussi."""
    n = 0
    for p in pois:
        # V2-98 : un téléphone invraisemblable (quelle que soit sa provenance : OSM,
        # Overture, mémoire éditoriale) n'est jamais enregistré — même règle que
        # `locks.plan_refresh` (parité SQL ↔ Python : `sv` est filtrée ici). V2-98b :
        # jugé ICI, catégorie connue (urgence/santé jamais filtrée) ; la valeur écartée
        # est notée en `completion_meta._phone_rejected` (rattrapage possible).
        sv = locks.source_values_of(p)
        if not content_rules.plausible_phone(sv.get("phone"), country_code, category):
            sv = {**sv, "phone": None}
        if not content_rules.plausible_phone(p.get("phone"), country_code, category):
            p = {**p, "phone": None,
                 "completion_meta": {**(p.get("completion_meta") or {}),
                                     "_phone_rejected": p["phone"]}}
        conn.execute(
            """INSERT INTO pois (property_id, category_code, name, geom, address,
                                 locality, phone, website, opening_hours, cuisine, subtype,
                                 description_md, owner_comment, completion_meta,
                                 dist_walk_m, walk_min, dist_drive_m, drive_min,
                                 source, source_ref, fetched_at, status)
               VALUES (%(pid)s, %(cat)s, %(name)s,
                       ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326),
                       %(address)s, %(locality)s, %(phone)s, %(website)s,
                       %(opening_hours)s, %(cuisine)s, %(subtype)s, %(description_md)s,
                       %(owner_comment)s, %(meta)s,
                       %(dist_walk_m)s, %(walk_min)s, %(dist_drive_m)s, %(drive_min)s,
                       %(source)s, %(source_ref)s, now(), 'suggested')
               ON CONFLICT (property_id, source, source_ref)
               WHERE source_ref IS NOT NULL
               DO UPDATE SET
                   -- SEULE exception à l'invariant 1 (V2-38bis) : la localité est
                   -- complétée quel que soit le statut. Fiche retenue → fill-NULL-only
                   -- (COALESCE(pois.locality, …) : jamais d'écrasement) ; suggested →
                   -- rafraîchie par OSM sans jamais s'effacer (COALESCE(EXCLUDED, …)).
                   locality = CASE
                       WHEN pois.status = 'suggested'
                           THEN COALESCE(EXCLUDED.locality, pois.locality)
                       ELSE COALESCE(pois.locality, EXCLUDED.locality)
                   END,
                   -- Tout le reste : rafraîchi UNIQUEMENT pour les suggested
                   -- (invariant 1) ; self-assignment (no-op) pour approved/edited —
                   -- SAUF phone/website/opening_hours d'une fiche retenue (V2-93) :
                   -- valeur de la source d'origine si le champ n'est pas verrouillé
                   -- et que la source parle (règle de locks.plan_refresh).
                   name = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.name ELSE pois.name END,
                   geom = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.geom ELSE pois.geom END,
                   address = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.address ELSE pois.address END,
                   phone = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.phone
                       WHEN pois.status IN ('approved', 'edited')
                            AND NOT ('phone' = ANY (pois.human_fields))
                            AND %(sv_phone)s::text ~ '\\S' THEN %(sv_phone)s::text
                       ELSE pois.phone END,
                   website = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.website
                       WHEN pois.status IN ('approved', 'edited')
                            AND NOT ('website' = ANY (pois.human_fields))
                            AND %(sv_website)s::text ~ '\\S' THEN %(sv_website)s::text
                       ELSE pois.website END,
                   opening_hours = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.opening_hours
                       WHEN pois.status IN ('approved', 'edited')
                            AND NOT ('opening_hours' = ANY (pois.human_fields))
                            AND %(sv_opening_hours)s::text ~ '\\S' THEN %(sv_opening_hours)s::text
                       ELSE pois.opening_hours END,
                   cuisine = CASE WHEN pois.status = 'suggested' THEN COALESCE(EXCLUDED.cuisine, pois.cuisine) ELSE pois.cuisine END,
                   subtype = CASE WHEN pois.status = 'suggested' THEN COALESCE(EXCLUDED.subtype, pois.subtype) ELSE pois.subtype END,
                   description_md = CASE WHEN pois.status = 'suggested' THEN COALESCE(EXCLUDED.description_md, pois.description_md) ELSE pois.description_md END,
                   -- Coup de cœur / raison éditoriale (V2-56) : porté par l'enrichissement
                   -- pour les picks « réputés » (source='web'). Complété sans s'effacer
                   -- pour un suggested ; intouché pour une fiche arbitrée (invariant 1 —
                   -- un coup de cœur SAISI par le propriétaire survit).
                   owner_comment = CASE WHEN pois.status = 'suggested' THEN COALESCE(EXCLUDED.owner_comment, pois.owner_comment) ELSE pois.owner_comment END,
                   -- completion_meta : FUSION (jamais un remplacement) pour préserver
                   -- ce que les étapes suivantes y accumulent (`_judge`, `_web`,
                   -- `_nearest_of_network`, complétions). Un suggested prend les clés
                   -- de la moisson (EXCLUDED gagne). Une fiche RETENUE ne se fait
                   -- COMPLÉTER (jamais écraser) que les clés ABSENTES (pois gagne) —
                   -- même exception étroite que `locality` (V2-38bis) : le nom LOCAL
                   -- V2-66 (`_name_local`, métadonnée OSM) doit atteindre le guide, qui
                   -- n'affiche que les fiches retenues, sans jamais toucher au contenu.
                   -- `NULLIF(…, '{}')` : rien des deux côtés → reste NULL (aucune
                   -- pollution de la colonne, comportement historique préservé).
                   completion_meta = CASE
                       WHEN pois.status = 'suggested'
                           THEN NULLIF(COALESCE(pois.completion_meta, '{}'::jsonb)
                                || COALESCE(EXCLUDED.completion_meta, '{}'::jsonb),
                                '{}'::jsonb)
                       ELSE NULLIF(COALESCE(EXCLUDED.completion_meta, '{}'::jsonb)
                                || COALESCE(pois.completion_meta, '{}'::jsonb),
                                '{}'::jsonb)
                   END,
                   dist_walk_m = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.dist_walk_m ELSE pois.dist_walk_m END,
                   walk_min = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.walk_min ELSE pois.walk_min END,
                   dist_drive_m = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.dist_drive_m ELSE pois.dist_drive_m END,
                   drive_min = CASE WHEN pois.status = 'suggested' THEN EXCLUDED.drive_min ELSE pois.drive_min END,
                   fetched_at = CASE WHEN pois.status = 'suggested' THEN now() ELSE pois.fetched_at END""",
            {
                "pid": property_id, "cat": category,
                "name": p["name"], "lat": p["lat"], "lon": p["lon"],
                "address": p.get("address"), "locality": p.get("locality"),
                "phone": p.get("phone"),
                "website": p.get("website"), "opening_hours": p.get("opening_hours"),
                "cuisine": p.get("cuisine"), "subtype": p.get("subtype"),
                "description_md": p.get("description_md"),
                "owner_comment": p.get("owner_comment"),
                "dist_walk_m": p.get("dist_walk_m"), "walk_min": p.get("walk_min"),
                "dist_drive_m": p.get("dist_drive_m"), "drive_min": p.get("drive_min"),
                "meta": json.dumps(p["completion_meta"]) if p.get("completion_meta")
                        else None,
                "source": p["source"], "source_ref": p["source_ref"],
                **{f"sv_{f}": sv[f] for f in locks.REFRESH_FIELDS},
            },
        )
        n += 1
    return n


# ── Mémoire de secteur (V2-97) : retrouvée par le LIEU ───────────────────────
#
# Deux clés, selon la NATURE du fait (`enrich/sector.is_regulatory`) :
#   · réglementaire → (pays, commune officielle normalisée), UNE référence par clé
#     (index unique partiel `ux_area_facts_commune`) ;
#   · géographique  → (pays, type) + PROXIMITÉ du point de collecte (`geom`) : le plus
#     proche que `sector.memory_decision` ACCEPTE dans le rayon de partage du guide
#     (V2-97c — le choix est fait par `SectorMemory.decide`, pas en SQL).
# Les doublons hérités (`superseded_at`) ne sont jamais lus.

_FACT_COLS = """id, content, admin_area, density, commune_norm,
                EXTRACT(EPOCH FROM (now() - fetched_at))::bigint / 86400 AS age_days"""


def find_facts_near(conn, country_code: str, fact_type: str, lat: float, lon: float,
                    radius_m: float) -> list[dict]:
    """TOUS les faits GÉOGRAPHIQUES du rayon (même pays, même type), du plus proche au plus
    lointain, à égalité de distance le plus récent d'abord. `[{id, content, age_days,
    dist_m, …}]`. AUCUN filtre d'âge ni de version ici (V2-97c) : c'est
    `sector.memory_decision` qui dit lequel est consommable, et nulle part ailleurs. Un
    fait sans point (hérité sans correspondance) n'est jamais retrouvé ; un point INCONNU
    ne retrouve rien."""
    if lat is None or lon is None:
        return []
    rows = conn.execute(
        f"""SELECT {_FACT_COLS},
                   ST_Distance(geom::geography,
                               ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography)
                       AS dist_m
              FROM area_facts
             WHERE country_code = %(cc)s AND fact_type = %(ft)s
               AND geom IS NOT NULL AND superseded_at IS NULL
               AND ST_DWithin(geom::geography,
                              ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography,
                              %(r)s)
             ORDER BY dist_m, fetched_at DESC, id""",
        {"cc": country_code.upper(), "ft": fact_type, "lat": lat, "lon": lon,
         "r": radius_m}).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d["age_days"] = int(d["age_days"])
        d["dist_m"] = int(round(float(d["dist_m"])))
        out.append(d)
    return out


def find_fact_near(conn, country_code: str, fact_type: str, lat: float, lon: float,
                   radius_m: float) -> dict | None:
    """Le fait GÉOGRAPHIQUE le plus proche du rayon (valable ou non), ou None."""
    rows = find_facts_near(conn, country_code, fact_type, lat, lon, radius_m)
    return rows[0] if rows else None


def find_fact_commune(conn, country_code: str, commune_norm: str,
                      fact_type: str) -> dict | None:
    """Fait RÉGLEMENTAIRE de référence d'une commune (pays + commune normalisée)."""
    row = conn.execute(
        f"""SELECT {_FACT_COLS} FROM area_facts
             WHERE country_code = %s AND commune_norm = %s AND fact_type = %s
               AND superseded_at IS NULL""",
        (country_code.upper(), commune_norm, fact_type)).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["age_days"] = int(out["age_days"])
    return out


def save_fact_near(conn, *, fact_id: str | None, country_code: str, admin_area: str | None,
                   fact_type: str, content: dict, source: str, lat: float, lon: float,
                   density: int | None) -> str:
    """Écrit un fait GÉOGRAPHIQUE. `fact_id` (le plus proche retrouvé dans le rayon, même
    périmé) → CE fait est mis à jour (la fusion des contenus est faite par l'appelant,
    `merge_items`) ; sinon un nouveau fait naît au point de collecte. Un fait hérité (point
    déduit d'une fiche, densité inconnue) prend le point et la densité de la collecte
    réelle ; un fait V2-97 garde son point d'origine (pas de dérive du secteur)."""
    if fact_id:
        row = conn.execute(
            """UPDATE area_facts
                  SET content = %(c)s, source = %(src)s, fetched_at = now(),
                      geom = CASE WHEN density IS NULL
                                  THEN ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)
                                  ELSE geom END,
                      density = COALESCE(density, %(d)s)
                WHERE id = %(id)s RETURNING id""",
            {"c": json.dumps(content), "src": source, "lat": lat, "lon": lon,
             "d": density, "id": fact_id}).fetchone()
        if row is not None:
            return str(row["id"])
    row = conn.execute(
        """INSERT INTO area_facts (country_code, admin_area, fact_type, content, source,
                                   fetched_at, geom, density)
           VALUES (%s, %s, %s, %s, %s, now(), ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s)
           RETURNING id""",
        (country_code.upper(), admin_area, fact_type, json.dumps(content), source,
         lon, lat, density)).fetchone()
    return str(row["id"])


def save_fact_commune(conn, *, country_code: str, commune: str | None, commune_norm: str,
                      fact_type: str, content: dict, source: str) -> str:
    """Écrit (ou met à jour) la référence RÉGLEMENTAIRE d'une commune."""
    row = conn.execute(
        """INSERT INTO area_facts (country_code, admin_area, fact_type, content, source,
                                   fetched_at, commune_norm)
           VALUES (%s, %s, %s, %s, %s, now(), %s)
           ON CONFLICT (country_code, commune_norm, fact_type)
              WHERE commune_norm IS NOT NULL AND superseded_at IS NULL
           DO UPDATE SET content = EXCLUDED.content, source = EXCLUDED.source,
                         fetched_at = now()
           RETURNING id""",
        (country_code.upper(), commune, fact_type, json.dumps(content), source,
         commune_norm)).fetchone()
    return str(row["id"])


def delete_fact(conn, fact_id: str) -> None:
    """Retire un fait RÉSERVÉ dans la transaction courante et resté vide (marqueur
    éditorial sans aucun pick persisté, V2-79). Jamais appelé sur un fait existant."""
    conn.execute("DELETE FROM area_facts WHERE id = %s", (fact_id,))


def get_fact_content(conn, fact_id: str) -> dict | None:
    row = conn.execute("SELECT content FROM area_facts WHERE id = %s",
                       (fact_id,)).fetchone()
    return row["content"] if row else None


def save_property_place(conn, property_id: str, place: dict) -> None:
    """Colonnes SYSTÈME du lieu de la fiche (V2-97). `city` et l'adresse saisis ne sont
    JAMAIS touchés."""
    conn.execute(
        """UPDATE properties SET official_commune = %s, official_commune_norm = %s,
                                 place_label = %s
            WHERE id = %s""",
        (place["commune"], place["commune_norm"], place["label"], property_id))


def save_property_fact_ids(conn, property_id: str, ids: dict[str, str]) -> None:
    """Faits retenus par CETTE génération ({fact_type: id}), FUSIONNÉS avec ceux déjà
    connus de la fiche (un passage partiel ou une passe en échec ne perd pas le fait
    précédent de ce type)."""
    if not ids:
        return
    conn.execute(
        """UPDATE properties
              SET area_fact_ids = COALESCE(area_fact_ids, '{}'::jsonb) || %s::jsonb
            WHERE id = %s""", (json.dumps(ids), property_id))


# ── Complétion des fiches de service (V2-07 volet 2) ─────────────────────────

def category_label_fr(conn, category: str) -> str:
    """Libellé français d'une catégorie (pour le prompt de complétion)."""
    row = conn.execute(
        "SELECT name_i18n FROM poi_categories WHERE code = %s", (category,)
    ).fetchone()
    if not row:
        return category
    n = row["name_i18n"] or {}
    return n.get("fr") or n.get("en") or category


def pois_needing_completion(conn, property_id: str, category: str,
                            fields: tuple[str, ...],
                            max_age_days: int) -> list[dict]:
    """POI RETENUS (approved/edited) d'une catégorie auxquels il MANQUE au moins un
    champ du périmètre (`fields` ⊆ {phone, website, opening_hours}), et non revérifiés
    récemment (marqueur `completion_meta->>'_checked_on'`, cadence propre → jamais de
    re-appel en boucle). Chaque ligne porte `missing` = les champs NULL du périmètre.

    `fields` est CODE-CONTRÔLÉ (constantes du périmètre) → interpolé sans risque.
    Ne remonte JAMAIS un POI 'suggested'/'rejected' : la complétion ne vise que ce
    que le propriétaire a retenu (invariant du volet : compléter, jamais écraser)."""
    safe = [f for f in fields if f in ("phone", "website", "opening_hours")]
    if not safe:
        return []
    null_clause = " OR ".join(f"{f} IS NULL" for f in safe)
    rows = conn.execute(
        f"""SELECT id, name, address, phone, website, opening_hours
            FROM pois
            WHERE property_id = %s AND category_code = %s
              AND status IN ('approved', 'edited')
              AND ({null_clause})
              AND (completion_meta->>'_checked_on' IS NULL
                   OR (completion_meta->>'_checked_on')::date
                        < (now()::date - make_interval(days => %s)))""",
        (property_id, category, max_age_days),
    ).fetchall()
    out = []
    for r in rows:
        missing = [f for f in safe if r[f] is None]
        if missing:
            out.append({"id": str(r["id"]), "name": r["name"],
                        "address": r["address"], "missing": missing})
    return out


def apply_poi_completion(conn, poi_id: str, fields: dict, source_url: str,
                         verified_on: str, checked_on: str,
                         category_code: str | None = None) -> int:
    """COMPLÈTE un POI retenu : ne remplit que les champs NULL (COALESCE — jamais
    d'écrasement d'une saisie propriétaire), sans toucher au `status` ni au `source`
    (ce n'est pas une édition propriétaire). La provenance par champ (source_url +
    date) et le marqueur `_checked_on` vont dans `completion_meta`. Retourne le
    nombre de POI modifiés (0 si aucun champ n'était NULL — course bénigne).

    Garde-fou : n'agit QUE sur les POI approved/edited ; `fields` est restreint aux
    trois colonnes du périmètre."""
    cols = {f: v for f, v in fields.items()
            if f in ("phone", "website", "opening_hours")}
    if "phone" in cols and not content_rules.plausible_phone(
            cols["phone"], None, category_code):
        cols.pop("phone")                    # V2-98 : jamais un numéro invraisemblable
    meta = {f: {"source_url": source_url, "verified_on": verified_on} for f in cols}
    meta["_checked_on"] = checked_on
    set_parts = [f"{f} = COALESCE({f}, %({f})s)" for f in cols]
    set_parts.append("completion_meta = COALESCE(completion_meta, '{}'::jsonb) || %(meta)s")
    set_parts.append("updated_at = now()")
    params = dict(cols)
    params["meta"] = json.dumps(meta)
    params["pid"] = poi_id
    cur = conn.execute(
        f"UPDATE pois SET {', '.join(set_parts)} "
        "WHERE id = %(pid)s AND status IN ('approved', 'edited')",
        params,
    )
    return cur.rowcount


def mark_pois_checked(conn, poi_ids: list[str], checked_on: str) -> None:
    """Marque des POI retenus « revérifiés le {checked_on} » sans rien remplir
    (champs restés introuvables) → pas de re-appel avant l'échéance suivante."""
    if not poi_ids:
        return
    conn.execute(
        """UPDATE pois
           SET completion_meta = COALESCE(completion_meta, '{}'::jsonb) || %s
           WHERE id = ANY(%s) AND status IN ('approved', 'edited')""",
        (json.dumps({"_checked_on": checked_on}), list(poi_ids)),
    )


# ── Juge IA & auto-publication (offre « Guide Voyageur », V2-54) ──────────────

def load_pois_for_judge(conn, property_id: str) -> list[dict]:
    """POI encore à arbitrer (`status='suggested'`) d'un logement, avec les champs
    dont le prompt du juge a besoin. Seuls les 'suggested' sont chargés : les fiches
    déjà arbitrées (jamais le cas d'un guide guest neuf) ne sont pas re-jugées."""
    return conn.execute(
        """SELECT id::text AS id, name, category_code, address, locality,
                  walk_min, drive_min, source, description_md, completion_meta
           FROM pois
           WHERE property_id = %s AND status = 'suggested'
           ORDER BY category_code, name""", (property_id,)).fetchall()


def apply_judge_verdict(conn, poi_id: str, status: str, judge_meta: dict) -> int:
    """Arbitre un POI `suggested` d'après le verdict du juge (offre Guide Voyageur) :
    fixe `status` ('approved' ou 'rejected') et TRACE le motif dans
    `completion_meta._judge` (verdict, confiance, motif, seuil) — patron V2-07, aucun
    nouveau champ de schéma. N'agit QUE sur un POI encore `suggested` (idempotent, ne
    touche jamais une fiche déjà arbitrée). Provenance (V2-91) : `status_by='judge'`,
    `status_at=now()`."""
    with acting(conn, "judge"):   # journal V2-92 : auteur `judge`
        cur = conn.execute(
            """UPDATE pois
               SET status = %s,
                   completion_meta = COALESCE(completion_meta, '{}'::jsonb) || %s,
                   status_by = 'judge', status_at = now(),
                   updated_at = now()
               WHERE id = %s AND status = 'suggested'""",
            (status, json.dumps({"_judge": judge_meta}), poi_id),
        )
        return cur.rowcount


def publish_property(conn, property_id: str, guest_stage: str | None = None) -> None:
    """Publie un logement (`status='published'`) — auto-publication en fin de pipeline
    pour un guide voyageur. `published_langs` est rempli séparément par la traduction.
    V2-102a : `guest_stage` ('preview' | 'complete') pose l'étape du guide voyageur."""
    if guest_stage is None:
        conn.execute(
            "UPDATE properties SET status = 'published', updated_at = now() WHERE id = %s",
            (property_id,),
        )
        return
    conn.execute(
        "UPDATE properties SET status = 'published', guest_stage = %s, updated_at = now() "
        "WHERE id = %s", (guest_stage, property_id))


def unpublish_guest_preview(conn, property_id: str) -> int:
    """V2-102a — un aperçu ne survit pas à un échec : la fiche encore à l'étape
    `preview` est dépubliée (`draft`, étape remise à NULL). Sans effet sur un guide
    complet ou jamais publié. Rend le nombre de fiches dépubliées (0 ou 1)."""
    return conn.execute(
        "UPDATE properties SET status = 'draft', guest_stage = NULL, updated_at = now() "
        "WHERE id = %s AND guest_stage = 'preview'", (property_id,)).rowcount


def load_pois_for_zone(conn, property_id: str) -> list[dict]:
    """Toutes les fiches du guide, quel que soit leur statut, avec ce que lit
    `judge.zone_hint` (catégorie, temps en voiture). V2-102a : seconde passe du juge —
    à une première génération, c'est exactement l'ensemble que le juge d'avant voyait
    (tout était encore `suggested`)."""
    return conn.execute(
        "SELECT category_code, drive_min FROM pois WHERE property_id = %s",
        (property_id,)).fetchall()


# ── Mémoire de secteur des picks éditoriaux « sorties » (V2-56c) ──────────────

def upsert_editorial_pick(conn, *, sector_fact_id: str, country_code: str, city: str,
                          city_norm: str, name: str, name_norm: str, category: str,
                          reason: str | None, source_url: str | None,
                          verified_on: str | None, lat: float, lon: float,
                          phone: str | None, website: str | None,
                          locality: str | None, name_local: str | None = None) -> None:
    """Mémorise un pick éditorial POSITIONNÉ pour son SECTEUR — le marqueur
    `reputed_sorties` (V2-97 : un secteur est un lieu, plus un nom de commune saisi).
    Idempotent par (secteur, catégorie, nom normalisé) : un re-run rafraîchit position/
    contacts/raison (les plus récents gagnent) et `last_seen`. La connaissance du secteur
    s'accumule (V2-56c). `city`/`city_norm` = commune officielle (lisibilité seulement)."""
    conn.execute(
        """INSERT INTO editorial_picks
             (sector_fact_id, country_code, city, city_norm, name, name_norm, category,
              reason, source_url, verified_on, geom, phone, website, locality, name_local)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                   ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s, %s, %s, %s)
           ON CONFLICT (sector_fact_id, category, name_norm)
              WHERE sector_fact_id IS NOT NULL
           DO UPDATE SET
               reason      = COALESCE(EXCLUDED.reason, editorial_picks.reason),
               source_url  = COALESCE(EXCLUDED.source_url, editorial_picks.source_url),
               verified_on = COALESCE(EXCLUDED.verified_on, editorial_picks.verified_on),
               geom        = EXCLUDED.geom,
               phone       = COALESCE(EXCLUDED.phone, editorial_picks.phone),
               website     = COALESCE(EXCLUDED.website, editorial_picks.website),
               locality    = COALESCE(EXCLUDED.locality, editorial_picks.locality),
               name_local  = COALESCE(EXCLUDED.name_local, editorial_picks.name_local),
               last_seen   = now()""",
        (sector_fact_id, country_code.upper(), city, city_norm, name, name_norm, category,
         reason, source_url, verified_on, lon, lat, phone, website, locality, name_local),
    )


def sector_editorial_picks(conn, sector_fact_id: str | None, category: str,
                           max_age_days: int) -> list[dict]:
    """Picks éditoriaux mémorisés du SECTEUR (marqueur) pour une catégorie, récents
    (< max_age) — l'UNION que la fusion consomme (V2-56c). Déjà positionnés. `id` : la
    fiche porte celui de son pick (`completion_meta._editorial.pick_id`, V2-99c)."""
    if not sector_fact_id:
        return []
    return conn.execute(
        """SELECT id, name, category, reason, source_url, verified_on,
                  ST_Y(geom) AS lat, ST_X(geom) AS lon, phone, website, locality,
                  name_local
           FROM editorial_picks
           WHERE sector_fact_id = %s AND category = %s
             AND last_seen > now() - make_interval(days => %s)
           ORDER BY last_seen DESC""",
        (sector_fact_id, category, max_age_days),
    ).fetchall()


def sector_editorial_count(conn, sector_fact_id: str | None, max_age_days: int) -> int:
    """Nombre de picks éditoriaux mémorisés (récents) du secteur, toutes catégories —
    sert à démasquer un marqueur de secteur ORPHELIN (V2-79 : marqueur sans pick)."""
    if not sector_fact_id:
        return 0
    row = conn.execute(
        """SELECT count(*) AS n FROM editorial_picks
           WHERE sector_fact_id = %s
             AND last_seen > now() - make_interval(days => %s)""",
        (sector_fact_id, max_age_days)).fetchone()
    return int(row["n"] if isinstance(row, dict) else row[0])


def sector_editorial_touched_now(conn, sector_fact_id: str) -> int:
    """Picks du secteur écrits par la TRANSACTION COURANTE (`last_seen = now()`, et
    `now()` est figé au début de la transaction). C'est le compteur « persisted » de
    V2-79 : ce que la base a réellement reçu, pas ce que le code croit avoir écrit."""
    row = conn.execute(
        """SELECT count(*) AS n FROM editorial_picks
           WHERE sector_fact_id = %s AND last_seen = now()""",
        (sector_fact_id,)).fetchone()
    return int(row["n"] if isinstance(row, dict) else row[0])


def insert_service_poi(conn, property_id: str, category: str, name: str,
                       lat: float, lon: float, *, phone: str | None,
                       website: str | None, source_ref: str,
                       completion_meta: dict | None = None) -> int:
    """Crée un POI de SERVICE issu de Claude+web (baby-sitting, V2-07 volet 2) :
    `source='claude'`, `status='suggested'` (validation propriétaire comme tout le
    pipeline). Idempotent par (property_id, source, source_ref) → un ré-enrichissement
    ne duplique pas ; ne réécrit QUE si la fiche est encore 'suggested' (invariant 1).
    V2-96f : un service en ligne ou téléphonique n'a PAS d'emplacement physique —
    `has_location = FALSE` (ni pastille, ni itinéraire, ni distance dans le guide). La
    géométrie, imposée par le modèle, vaut le point du logement qui la porte et n'est
    jamais affichée. Retourne 1 si inséré, 0 si conflit ignoré."""
    cur = conn.execute(
        """INSERT INTO pois (property_id, category_code, name, geom, phone, website,
                             completion_meta, source, source_ref, fetched_at, status,
                             has_location)
           VALUES (%(pid)s, %(cat)s, %(name)s,
                   ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326),
                   %(phone)s, %(website)s, %(meta)s, 'claude', %(ref)s, now(), 'suggested',
                   FALSE)
           ON CONFLICT (property_id, source, source_ref) WHERE source_ref IS NOT NULL
           DO UPDATE SET name = EXCLUDED.name, phone = EXCLUDED.phone,
                         website = EXCLUDED.website,
                         completion_meta = EXCLUDED.completion_meta, fetched_at = now()
           WHERE pois.status = 'suggested'""",
        {"pid": property_id, "cat": category, "name": name, "lat": lat, "lon": lon,
         "phone": _plausible_or_none(phone, category), "website": website,
         "meta": json.dumps(completion_meta) if completion_meta else None,
         "ref": source_ref},
    )
    return cur.rowcount


def property_has_pois(conn, property_id: str) -> bool:
    """Vrai si le logement a au moins une fiche en base, tous statuts et sources
    confondus (V2-101 : seule une PREMIÈRE génération réordonne la moisson)."""
    return conn.execute("SELECT EXISTS (SELECT 1 FROM pois WHERE property_id = %s) AS x",
                        (property_id,)).fetchone()["x"]


def existing_pois_for_dedup(conn, property_id: str, category: str) -> list[dict]:
    """POI déjà ARBITRÉS (approved/edited/rejected) d'une catégorie, pour le
    dédoublonnage à la suggestion (V2-40). Les `suggested` sont exclus : ils
    n'existent pas encore, ou seront ré-upsertés à l'identique par `source_ref`.
    Position en lat/lon + statut (la règle diffère selon retenue/rejetée) + le
    `source_ref` (le dédoublonnage ne retire QUE les doublons sous un AUTRE
    source_ref : la MÊME fiche re-moissonnée passe par l'upsert, idempotent et
    respectueux du statut — invariant 1, V2-38bis pour la localité)."""
    return conn.execute(
        """SELECT name, ST_Y(geom) AS lat, ST_X(geom) AS lon, status, source_ref
           FROM pois
           WHERE property_id = %s AND category_code = %s
             AND status IN ('approved', 'edited', 'rejected')""",
        (property_id, category),
    ).fetchall()


def existing_suggested_pois(conn, property_id: str, category: str) -> list[dict]:
    """POI encore SUGGESTED d'une catégorie, avec assez de champs pour comparer leur
    « renseignement » (V2-44 volet 2, réconciliation OSM/web). Sert à éviter un DOUBLON
    INTER-RUN : quand la fusion OSM/web fait basculer le source_ref gagnant d'un run à
    l'autre, une même place pourrait laisser deux fiches suggested sous des source_ref
    différents. On ne renvoie QUE du suggested (jamais l'arbitré — invariant 1)."""
    return conn.execute(
        """SELECT id, name, ST_Y(geom) AS lat, ST_X(geom) AS lon, source, source_ref,
                  phone, website, opening_hours, cuisine, locality, walk_min, drive_min
           FROM pois
           WHERE property_id = %s AND category_code = %s AND status = 'suggested'""",
        (property_id, category),
    ).fetchall()


def delete_pois(conn, ids: list[str]) -> int:
    """Supprime des POI par id (V2-44 volet 2 : fiches suggested rendues obsolètes par
    la réconciliation OSM/web). Ne supprime QUE ce que l'appelant a filtré (jamais de
    fiche arbitrée). Retourne le nombre supprimé."""
    if not ids:
        return 0
    cur = conn.execute("DELETE FROM pois WHERE id = ANY(%s)", (list(ids),))
    return cur.rowcount


def existing_market_pois(conn, property_id: str) -> list[dict]:
    """POI `market` du logement — TOUS statuts (V2-07 volet 3, déduplication) :
    un marché déjà présent (`edited` du propriétaire) n'est jamais recréé, un
    `rejected` ne ressuscite jamais. Position en lat/lon pour le rapprochement."""
    return conn.execute(
        """SELECT id, name, weekday, weekday_note, locality, opening_hours,
                  ST_Y(geom) AS lat, ST_X(geom) AS lon, status
           FROM pois WHERE property_id = %s AND category_code = 'market'""",
        (property_id,),
    ).fetchall()


def fill_market_poi(conn, poi_id, *, weekday: int | None = None,
                    weekday_note: str | None = None, locality: str | None = None) -> None:
    """COMPLÈTE un POI `market` existant (V2-90) — jour, précision horaire, commune —
    UNIQUEMENT là où ils manquent (COALESCE) : rien d'écrit par le propriétaire ou une
    passe précédente n'est jamais écrasé (esprit de l'invariant 1, comme la complétion des
    fiches de service V2-07 volet 2)."""
    conn.execute(
        """UPDATE pois SET weekday = COALESCE(weekday, %s),
                          weekday_note = COALESCE(NULLIF(weekday_note, ''), %s),
                          locality = COALESCE(NULLIF(locality, ''), %s)
           WHERE id = %s AND category_code = 'market'""",
        (weekday, weekday_note, locality, poi_id))


def insert_market_poi(conn, property_id: str, market: dict) -> int:
    """Crée un POI `market` issu de Claude+web (V2-07 volet 3) : `source='claude'`,
    `status='suggested'` (validation propriétaire), avec `weekday`/`weekday_note`
    (V2-33), position RÉELLE et distances pré-calculées, preuve en `completion_meta`.
    Idempotent par (property_id, source, source_ref) ; ne réécrit QUE si encore
    'suggested' (invariant 1). Retourne 1 si inséré, 0 si conflit ignoré."""
    cur = conn.execute(
        """INSERT INTO pois (property_id, category_code, name, geom, address,
                             weekday, weekday_note, dist_walk_m, walk_min,
                             dist_drive_m, drive_min, completion_meta,
                             source, source_ref, fetched_at, status)
           VALUES (%(pid)s, 'market', %(name)s,
                   ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326),
                   %(address)s, %(weekday)s, %(weekday_note)s,
                   %(dist_walk_m)s, %(walk_min)s, %(dist_drive_m)s, %(drive_min)s,
                   %(meta)s, 'claude', %(ref)s, now(), 'suggested')
           ON CONFLICT (property_id, source, source_ref) WHERE source_ref IS NOT NULL
           DO UPDATE SET name = EXCLUDED.name, geom = EXCLUDED.geom,
                         address = EXCLUDED.address, weekday = EXCLUDED.weekday,
                         weekday_note = EXCLUDED.weekday_note,
                         dist_walk_m = EXCLUDED.dist_walk_m, walk_min = EXCLUDED.walk_min,
                         dist_drive_m = EXCLUDED.dist_drive_m, drive_min = EXCLUDED.drive_min,
                         completion_meta = EXCLUDED.completion_meta, fetched_at = now()
           WHERE pois.status = 'suggested'""",
        {"pid": property_id, "name": market["name"],
         "lat": market["lat"], "lon": market["lon"],
         "address": market.get("address"), "weekday": market["weekday"],
         "weekday_note": market.get("weekday_note"),
         "dist_walk_m": market.get("dist_walk_m"), "walk_min": market.get("walk_min"),
         "dist_drive_m": market.get("dist_drive_m"), "drive_min": market.get("drive_min"),
         "meta": json.dumps(market["completion_meta"]) if market.get("completion_meta")
                 else None,
         "ref": market["source_ref"]},
    )
    return cur.rowcount


def insert_local_commerce_poi(conn, property_id: str, poi: dict) -> int:
    """Crée un POI de COMMERCE/SERVICE de village issu de Claude+web (V2-74) : catégorie
    ESSENTIELLE réelle (pharmacy/supermarket/bakery/doctor/post_office/tobacco — V2-77),
    `status='suggested'` (validation propriétaire), position RÉELLE (adresse géocodée) +
    distances pré-calculées + `locality` (commune, honnêteté de la distance V2-38) + preuve
    en `completion_meta`. Idempotent par (property_id, source, source_ref) ; ne réécrit QUE si
    encore 'suggested' (invariant 1). Retourne 1 si inséré, 0 si conflit ignoré."""
    cur = conn.execute(
        """INSERT INTO pois (property_id, category_code, name, geom, address, locality,
                             phone, website, dist_walk_m, walk_min,
                             dist_drive_m, drive_min,
                             completion_meta, subtype, source, source_ref,
                             fetched_at, status)
           VALUES (%(pid)s, %(cat)s, %(name)s,
                   ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326),
                   %(address)s, %(locality)s, %(phone)s, %(website)s,
                   %(dist_walk_m)s, %(walk_min)s, %(dist_drive_m)s, %(drive_min)s,
                   %(meta)s, %(subtype)s, 'claude', %(ref)s, now(),
                   'suggested')
           ON CONFLICT (property_id, source, source_ref) WHERE source_ref IS NOT NULL
           DO UPDATE SET name = EXCLUDED.name, geom = EXCLUDED.geom,
                         address = EXCLUDED.address, locality = EXCLUDED.locality,
                         phone = EXCLUDED.phone,
                         website = COALESCE(EXCLUDED.website, pois.website),
                         dist_walk_m = EXCLUDED.dist_walk_m, walk_min = EXCLUDED.walk_min,
                         dist_drive_m = EXCLUDED.dist_drive_m, drive_min = EXCLUDED.drive_min,
                         completion_meta = EXCLUDED.completion_meta,
                         subtype = COALESCE(EXCLUDED.subtype, pois.subtype),
                         fetched_at = now()
           WHERE pois.status = 'suggested'""",
        {"pid": property_id, "cat": poi["category"], "name": poi["name"],
         "lat": poi["lat"], "lon": poi["lon"], "address": poi.get("address"),
         "locality": poi.get("locality"), "phone": _plausible_or_none(poi.get("phone"), poi["category"]),
         "website": poi.get("website"),
         "dist_walk_m": poi.get("dist_walk_m"), "walk_min": poi.get("walk_min"),
         "dist_drive_m": poi.get("dist_drive_m"), "drive_min": poi.get("drive_min"),
         "meta": json.dumps(poi["completion_meta"]) if poi.get("completion_meta") else None,
         "subtype": poi.get("subtype"), "ref": poi["source_ref"]},
    )
    return cur.rowcount



def set_poi_subtype_by_name(conn, property_id: str, category: str, name: str,
                            subtype: str, meta_key: str, meta: dict,
                            fill: dict | None = None) -> int:
    """Pose le SOUS-TYPE d'un POI déjà moissonné, identifié par (logement, catégorie, nom) —
    V2-77b : c'est ainsi que la passe web marque « cet établissement-ci EST un estanco » ou
    « ce bar-ci sert la chicha », sans créer de doublon (cascade V2-73g : on s'accroche au
    lieu déjà connu plutôt que d'en poser un second).

    **Exception étroite à l'invariant 1, du même régime EXACT que `locality` (V2-38bis)** :
    le sous-type est une MÉTADONNÉE, pas du contenu rédigé, et il est **complété si NULL**
    quel que soit le statut — `COALESCE(subtype, %(subtype)s)` rend l'écrasement impossible
    par construction (un sous-type tagué par OSM ou saisi par le propriétaire survit
    intact). Sans cela, un guide déjà arbitré — le cas d'Adeje, dont les POI sont
    `approved` — n'afficherait JAMAIS la puce, puisque le guide ne sert que les fiches
    retenues. La preuve est FUSIONNÉE dans `completion_meta` (jamais remplacée). Retourne
    le nombre de fiches touchées (0 si le nom ne correspond à aucune).

    `fill` (V2-77e) : coordonnées publiées par le lieu (`phone`, `website`) complétées au
    MÊME régime fill-NULL-only — un bar qu'OSM connaît sans téléphone gagne celui que
    l'établissement publie, sans qu'une valeur existante soit jamais touchée."""
    cur = conn.execute(
        """UPDATE pois
              SET subtype = COALESCE(subtype, %(subtype)s),
                  phone = COALESCE(phone, %(phone)s),
                  website = COALESCE(website, %(website)s),
                  completion_meta = COALESCE(completion_meta, '{}'::jsonb)
                                    || jsonb_build_object(%(key)s::text, %(meta)s::jsonb)
            WHERE property_id = %(pid)s AND category_code = %(cat)s AND name = %(name)s""",
        {"pid": property_id, "cat": category, "name": name, "subtype": subtype,
         "phone": _plausible_or_none((fill or {}).get("phone"), category),
         "website": (fill or {}).get("website"),
         "key": meta_key, "meta": json.dumps(meta)},
    )
    return cur.rowcount


def categories_with_pois(conn, property_id: str) -> set[str]:
    """Catégories réellement GARNIES pour ce logement, tous statuts (V2-77f).

    Le récapitulatif « catégories sans résultat » se calculait à la fin de la MOISSON, soit
    400 lignes avant les passes web (marchés, commerces de village, estancos, chicha) : une
    rubrique remplie par le web était donc annoncée VIDE. Défaut trompeur — il a fait
    chercher un problème inexistant sur le guide d'Adeje, dont la rubrique `shisha`
    contenait deux POI approuvés. La base est la seule source de vérité après coup."""
    rows = conn.execute(
        "SELECT DISTINCT category_code FROM pois WHERE property_id = %s",
        (property_id,)).fetchall()
    return {r["category_code"] for r in rows}

def poi_source_ref_exists(conn, property_id: str, source_ref: str) -> bool:
    """True si un POI de ce (logement, source_ref) existe déjà (TOUS statuts) →
    idempotence AVANT géocodage (on ne re-géocode pas un marché déjà matérialisé)."""
    return conn.execute(
        "SELECT 1 FROM pois WHERE property_id = %s AND source = 'claude' "
        "AND source_ref = %s LIMIT 1", (property_id, source_ref),
    ).fetchone() is not None


def poi_positions(conn, property_id: str, categories, *,
                  exclude_rejected: bool = False) -> list[dict]:
    """Fiches DÉJÀ en base de ce logement dans ces catégories, avec emplacement (V2-113) :
    `{category, source_ref, subtype, lat, lon}`. Tous statuts par défaut (une fiche rejetée
    occupe toujours son point : la recréer à côté serait un doublon). Sert l'anti-empilement
    des lieux web et le plafond des estancos. `exclude_rejected` (V2-114) : seulement les
    fiches NON rejetées — celles qui couvrent une rubrique (`_void_essentials`). LECTURE."""
    cats = [c for c in dict.fromkeys(categories) if c]
    if not cats:
        return []
    return conn.execute(
        "SELECT category_code AS category, source_ref, subtype, "
        "       ST_Y(geom) AS lat, ST_X(geom) AS lon FROM pois "
        "WHERE property_id = %s AND category_code = ANY(%s) "
        "AND COALESCE(has_location, TRUE)"
        + (" AND status <> 'rejected'" if exclude_rejected else ""),
        (property_id, cats)).fetchall()


def recent_operation(conn, property_id: str, operation: str,
                     max_age_days: int) -> bool:
    """True si une opération `operation` (api_costs) a été enregistrée pour ce
    logement dans la fenêtre — sert de mémoire « on a déjà cherché » (baby-sitting :
    un vide est un résultat valide qu'on ne re-cherche pas à chaque run)."""
    # V2-78b : PLUS AUCUN APPELANT dans le pipeline — les trois dernières passes qui s'en
    # servaient (rental_web, babysitter, et la garde de reputed_sorties) sont passées à la
    # MÉMOIRE DE SECTEUR (`enrich/sector.py`). Conservée : c'est la brique « ce LOGEMENT
    # a-t-il déjà payé telle opération ? », utile si une passe redevient un jour propre au
    # logement. La retirer serait une perte sèche pour zéro gain.
    row = conn.execute(
        """SELECT 1 FROM api_costs
           WHERE property_id = %s AND operation = %s
             AND created_at > now() - make_interval(days => %s)
           LIMIT 1""",
        (property_id, operation, max_age_days),
    ).fetchone()
    return row is not None


# ── Suivi de job et coûts (§5.2) ─────────────────────────────────────────────

def job_start(conn, property_id: str, trigger: str) -> str:
    row = conn.execute(
        """INSERT INTO enrichment_jobs (property_id, trigger, status, started_at)
           VALUES (%s, %s, 'running', now()) RETURNING id""",
        (property_id, trigger),
    ).fetchone()
    return str(row["id"])


def job_mark_running(conn, job_id: str) -> None:
    """Passe un job pré-créé (status 'pending' par l'API) en 'running'."""
    conn.execute(
        "UPDATE enrichment_jobs SET status = 'running', started_at = now() "
        "WHERE id = %s",
        (job_id,),
    )


def job_step(conn, job_id: str, step: str, state: dict) -> None:
    conn.execute(
        "UPDATE enrichment_jobs SET steps = steps || %s WHERE id = %s",
        (json.dumps({step: state}), job_id),
    )


def job_step_merge(conn, job_id: str, step: str, fields: dict) -> None:
    """Complète l'étape `step` de `fields` sans effacer ce qu'elle porte (V2-100 : `call_s`
    des collectes web, posé au solde de fin de job). Étape absente → créée."""
    conn.execute(
        """UPDATE enrichment_jobs
              SET steps = steps || jsonb_build_object(
                  %s::text,
                  CASE WHEN jsonb_typeof(steps -> %s::text) = 'object'
                       THEN steps -> %s::text ELSE '{}'::jsonb END || %s::jsonb)
            WHERE id = %s""",
        (step, step, step, json.dumps(fields), job_id),
    )


def job_record_timing(conn, job_id: str, report: dict) -> None:
    """Durées réelles (V2-97, `enrich.steptime`) : `duration_s` posé dans CHAQUE étape de
    `steps` (créée si l'étape n'avait rien écrit d'autre), et le résumé `timing`
    `{total_s, attributed_s, unattributed_s}`. Les durées sont ADDITIONNÉES à celles déjà
    enregistrées (reprises, traduction après le job) : un second rapport complète le
    premier, il ne l'efface pas."""
    row = conn.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                       (job_id,)).fetchone()
    steps = dict((row["steps"] if row else None) or {})
    for name, sec in (report.get("steps") or {}).items():
        st = steps.get(name)
        st = dict(st) if isinstance(st, dict) else {}
        st["duration_s"] = round(float(st.get("duration_s") or 0) + sec, 2)
        steps[name] = st
    prev = steps.get("timing") if isinstance(steps.get("timing"), dict) else {}
    timing = {k: round(float(prev.get(k) or 0) + float(report.get(k) or 0), 2)
              for k in ("total_s", "attributed_s", "unattributed_s")}
    steps["timing"] = timing
    conn.execute("UPDATE enrichment_jobs SET steps = %s WHERE id = %s",
                 (json.dumps(steps), job_id))


def job_steps_and_costs(conn, job_id: str) -> tuple[dict, dict]:
    """Les deux sources de vérité d'un job, côte à côte (garde de cohérence V2-78c) :
    `steps` (ce que le pipeline DÉCLARE) et `{operation: centimes}` (ce qu'`api_costs`
    a ENCAISSÉ pour CE job)."""
    row = conn.execute("SELECT steps FROM enrichment_jobs WHERE id = %s",
                       (job_id,)).fetchone()
    costs = {r["operation"]: float(r["c"]) for r in conn.execute(
        """SELECT operation, sum(cost_cts) AS c FROM api_costs
            WHERE job_id = %s GROUP BY operation""", (job_id,))}
    return (row["steps"] if row else None) or {}, costs


def job_finish(conn, job_id: str, status: str, error: str | None = None) -> None:
    conn.execute(
        """UPDATE enrichment_jobs
           SET status = %s, error = %s, finished_at = now() WHERE id = %s""",
        (status, error, job_id),
    )


def record_cost(conn, property_id: str, job_id: str, provider: str,
                operation: str, units: int, cost_cts: float) -> None:
    conn.execute(
        """INSERT INTO api_costs (property_id, job_id, provider, operation,
                                  units, cost_cts)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (property_id, job_id, provider, operation, units, cost_cts),
    )


def record_costs(conn, property_id: str, job_id: str, provider: str,
                 operation: str, attempts: list[dict]) -> None:
    """Une ligne `api_costs` PAR essai d'appel (V2-07 volet 3bis) : un appel
    web_search régénéré après JSON invalide a été PAYÉ deux fois — l'argent est
    dépensé à la réponse, pas au succès. `attempts` = [{units, cost_cts}, …]."""
    for c in attempts or []:
        record_cost(conn, property_id, job_id, provider, operation,
                    c["units"], c["cost_cts"])


# ── Traductions du guide voyageur (M-09, §9) ─────────────────────────────────
# Lectures/écritures utilisées par le pipeline de traduction (tâche de fond,
# connexion propre). Ne concernent QUE les sections voyageur (audience='guest')
# et les POI retenus (approved/edited) — jamais les secrets ni le cahier staff.

def translatable_sections(conn, property_id: str) -> list[dict]:
    """Sections voyageur instanciées d'un logement (avec leur field_schema et
    leur contenu source) candidates à la traduction."""
    return conn.execute(
        """SELECT ps.id AS section_id, t.field_schema, ps.content, ps.body_md,
                  ps.title_override
           FROM property_sections ps
           JOIN section_templates t ON t.code = ps.template_code
           WHERE ps.property_id = %s AND t.audience = 'guest'
           ORDER BY t.sort_order""",
        (property_id,),
    ).fetchall()


def translatable_pois(conn, property_id: str) -> list[dict]:
    """POI retenus (approved/edited) porteurs de texte éditorial à traduire."""
    return conn.execute(
        """SELECT id, description_md, owner_comment FROM pois
           WHERE property_id = %s AND status IN ('approved', 'edited')""",
        (property_id,),
    ).fetchall()


def get_section_translation(conn, section_id: str, lang: str) -> dict | None:
    return conn.execute(
        "SELECT is_stale FROM section_translations "
        "WHERE section_id = %s AND lang = %s",
        (section_id, lang),
    ).fetchone()


def get_poi_translation(conn, poi_id: str, lang: str) -> dict | None:
    return conn.execute(
        "SELECT is_stale FROM poi_translations WHERE poi_id = %s AND lang = %s",
        (poi_id, lang),
    ).fetchone()


def upsert_section_translation(conn, section_id: str, lang: str,
                               content: dict, body_md: str | None,
                               title_override: str | None = None) -> None:
    """Écrit une traduction de section (is_stale=FALSE : fraîche par définition).
    `title_override` (V2-42) : titre de rubrique traduit, motif de `body_md`."""
    conn.execute(
        """INSERT INTO section_translations (section_id, lang, content, body_md,
                                             title_override, is_stale, updated_at)
           VALUES (%s, %s, %s, %s, %s, FALSE, now())
           ON CONFLICT (section_id, lang) DO UPDATE SET
               content = EXCLUDED.content, body_md = EXCLUDED.body_md,
               title_override = EXCLUDED.title_override,
               is_stale = FALSE, updated_at = now()""",
        (section_id, lang, json.dumps(content), body_md, title_override),
    )


def upsert_poi_translation(conn, poi_id: str, lang: str,
                           description_md: str | None,
                           owner_comment: str | None) -> None:
    conn.execute(
        """INSERT INTO poi_translations (poi_id, lang, description_md,
                                         owner_comment, is_stale)
           VALUES (%s, %s, %s, %s, FALSE)
           ON CONFLICT (poi_id, lang) DO UPDATE SET
               description_md = EXCLUDED.description_md,
               owner_comment = EXCLUDED.owner_comment, is_stale = FALSE""",
        (poi_id, lang, description_md, owner_comment),
    )


def delete_section_translation(conn, section_id: str, lang: str) -> None:
    conn.execute("DELETE FROM section_translations "
                 "WHERE section_id = %s AND lang = %s", (section_id, lang))


def delete_poi_translation(conn, poi_id: str, lang: str) -> None:
    conn.execute("DELETE FROM poi_translations WHERE poi_id = %s AND lang = %s",
                 (poi_id, lang))


def published_language_codes(conn) -> list[str]:
    """Codes des langues PUBLIÉES du registre (`languages`, V2-21a), ordonnés par
    `sort_order`. Source unique des cibles de traduction quand aucune n'est
    imposée par l'appelant (chemin CLI) — plus de liste MVP en dur."""
    rows = conn.execute(
        "SELECT code FROM languages WHERE status = 'published' ORDER BY sort_order, code"
    ).fetchall()
    return [r["code"] for r in rows]


def set_published_langs(conn, property_id: str, langs: list[str]) -> None:
    """Publie la liste des langues traduites disponibles (pilote le sélecteur du
    guide). N'inclut jamais la langue source (déduite au rendu)."""
    conn.execute(
        "UPDATE properties SET published_langs = %s WHERE id = %s",
        (list(langs), property_id),
    )
