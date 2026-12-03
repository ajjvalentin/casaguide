"""Mémoire par lieu (V2-99b, migration 052) — la description courte d'un lieu et ses
traductions, reprises d'un guide au suivant.

Constat (prod, 2/12) : à moins de 500 m, 90 à 97 % des lieux de deux guides voyageur
sont les mêmes, mais la description du même lieu était réécrite à chaque guide, puis
retraduite en 6 langues. La mémoire range ce texte PAR LIEU (jamais par type de guide).

RÈGLE DE SÛRETÉ (gravée) : la mémoire ne se nourrit QUE de la sortie des appels de
génération — la réponse de `describe_pois`, la réponse du traducteur. Elle n'est
JAMAIS alimentée en relisant `pois`, `poi_translations` ou une section : aucun texte
humain (`human_fields`, `owner_comment`, fiche `edited`) ne peut y entrer, par
construction, aujourd'hui comme après l'ouverture aux guides de logement.

Périmètre de cette mission : seul le chemin VOYAGEUR (`properties.guest_guide`) lit et
alimente la mémoire (`enabled`). Une copie de guide (`clone_guest_guide`) ni ne la lit
ni ne l'alimente (SQL pur, aucun appel ici). Guide de logement : inchangé.

Best-effort ABSOLU : toute lecture ou écriture est sous SAVEPOINT ; une erreur est
journalisée et le guide se génère comme avant (tout redemandé), jamais un job en échec.

Identité d'un lieu (`identity_of`) :
  · référence MONDIALE (source osm/overture, ref ni `web:` ni `claude:`) →
    (source, source_ref, catégorie) ;
  · référence fabriquée depuis le NOM (`web:reputed:…`, `web:rental:…`) → pays +
    catégorie + nom normalisé (`dedup._norm`) + position à moins de
    `place_memory_name_radius_m` (la plus proche) ;
  · hors mémoire : `claude:*`, services sans position, aéroports.

Trace sur la fiche : `completion_meta._place_memory = {id, how, v}` (`how` = `reused`
si le texte vient de la mémoire, `written` si la fiche l'a alimentée) — recopiée d'office
par une copie de guide, lisible par la purge.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from . import dedup
from .claude_enrich import DESCRIBE_PROMPT_V
from .settings import settings

log = logging.getLogger("casaguide.place_memory")

WORLD_SOURCES = ("osm", "overture")
NAMED_PREFIXES = ("web:reputed:", "web:rental:")
EXCLUDED_CATEGORIES = ("airport",)
INVALIDATING_STATES = ("closed", "missing", "requalified")
WHY_FRESH = ("absent", "age", "version", "input", "invalidated")
META_KEY = "_place_memory"


def enabled(prop: dict | None) -> bool:
    """La mémoire est-elle lue/alimentée pour cette fiche ? Chemin voyageur seul."""
    return bool(settings.place_memory_enabled and prop and prop.get("guest_guide"))


def text_hash(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def input_hash(p: dict) -> str:
    """Empreinte de ce que le prompt reçoit pour ce lieu : nom, catégorie, sous-type,
    localité (mêmes champs, même nettoyage que `describe_pois`)."""
    payload = {"name": (p.get("name") or "").strip(),
               "category": p.get("category") or p.get("category_code") or "",
               "subtype": (p.get("subtype") or "").strip(),
               "locality": (p.get("locality") or "").strip()}
    return text_hash(json.dumps(payload, sort_keys=True, ensure_ascii=False))


def nature(category: str | None) -> str:
    return "stable" if category in settings.place_memory_stable_categories else "commerce"


def max_age_days(category: str | None) -> int:
    """Délai selon la NATURE de l'information (jamais le type de guide). Catégorie
    absente des deux listes → délai commerce."""
    if category in settings.place_memory_stable_categories:
        return settings.place_memory_stable_days
    return settings.place_memory_commerce_days


@dataclass(frozen=True)
class Identity:
    country_code: str
    category: str
    ref_source: str | None
    ref: str | None
    name: str
    name_norm: str
    lat: float | None
    lon: float | None

    @property
    def world(self) -> bool:
        return self.ref is not None


def identity_of(p: dict, country_code: str | None) -> Identity | None:
    """Identité mémoire d'une fiche candidate, ou None (hors mémoire)."""
    cat = p.get("category") or p.get("category_code")
    cc = (country_code or "").upper()
    if not cat or cat in EXCLUDED_CATEGORIES or len(cc) != 2:
        return None
    if p.get("has_location") is False:
        return None
    ref = p.get("source_ref") or ""
    name = (p.get("name") or "").strip()
    norm = dedup._norm(name)
    lat, lon = p.get("lat"), p.get("lon")
    if p.get("source") in WORLD_SOURCES and ref and not ref.startswith(("web:", "claude:")):
        return Identity(cc, cat, p["source"], ref, name or ref, norm or ref, lat, lon)
    if ref.startswith(NAMED_PREFIXES) and norm and lat is not None and lon is not None:
        return Identity(cc, cat, None, None, name, norm, lat, lon)
    return None


_COLS = """id, description_md, input_hash, prompt_v, invalidated_at,
           EXTRACT(EPOCH FROM (now() - described_at)) / 86400.0 AS age_days"""


def _row(r) -> dict | None:
    if r is None:
        return None
    return r if isinstance(r, dict) else dict(r)


def find(conn, ident: Identity) -> dict | None:
    """Ligne de mémoire de ce lieu (même invalidée ou périmée), ou None."""
    if ident.world:
        return _row(conn.execute(
            f"SELECT {_COLS} FROM place_memory WHERE ref_source = %s AND ref = %s "
            "AND category_code = %s", (ident.ref_source, ident.ref, ident.category)
        ).fetchone())
    return _row(conn.execute(
        f"""SELECT {_COLS} FROM place_memory
             WHERE ref IS NULL AND country_code = %(cc)s AND category_code = %(cat)s
               AND name_norm = %(n)s AND geom IS NOT NULL
               AND ST_DWithin(geom::geography,
                              ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography,
                              %(r)s)
             ORDER BY ST_Distance(geom::geography,
                       ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography), id
             LIMIT 1""",
        {"cc": ident.country_code, "cat": ident.category, "n": ident.name_norm,
         "lat": ident.lat, "lon": ident.lon,
         "r": settings.place_memory_name_radius_m}).fetchone())


def why_not_reusable(row: dict | None, ihash: str, category: str) -> str | None:
    """None si la description mémorisée est reprise ; sinon le motif (WHY_FRESH)."""
    if row is None:
        return "absent"
    if row["invalidated_at"] is not None:
        return "invalidated"
    if row["prompt_v"] != DESCRIBE_PROMPT_V:
        return "version"
    if row["input_hash"] != ihash:
        return "input"
    if float(row["age_days"]) >= max_age_days(category):
        return "age"
    return None


def _link(p: dict, place_id: str, how: str) -> None:
    p["completion_meta"] = {**(p.get("completion_meta") or {}),
                            META_KEY: {"id": str(place_id), "how": how,
                                       "v": DESCRIBE_PROMPT_V}}


def _apply(pois: list[dict], descs: dict) -> None:
    """Application d'origine (avant V2-99b) des descriptions rendues par l'appel."""
    for p in pois:
        if p["source_ref"] in descs:
            p["description_md"] = descs[p["source_ref"]]


def _new_stats() -> dict:
    return {"asked": 0, "reused": 0, "reused_empty": 0, "fresh": 0,
            "why_fresh": {k: 0 for k in WHY_FRESH}, "outside": 0, "written": 0}


# ── Descriptions : partage « repris » / « à demander », puis mémorisation ────

def describe(conn, prop: dict, pois: list[dict],
             ask: Callable[[list[dict]], tuple[dict, dict]], *,
             refresh: bool = False) -> tuple[int, dict, dict | None]:
    """Fonction COMMUNE aux deux appels de `describe_pois` (étape 4b et reprise des
    catégories en échec). Pose `description_md` sur les fiches (reprises ou demandées)
    et la trace `_place_memory`. Renvoie (descriptions rendues par l'appel, méta coût,
    statistiques mémoire — None hors chemin voyageur ou interrupteur à 0).

    `ask(liste)` = l'appel réel (`describe_pois` lié à la ville/au client) ; il n'est
    PAS appelé si la liste à demander est vide. Une exception de `ask` remonte (la
    gestion best-effort de l'étape est celle d'avant)."""
    if not enabled(prop):
        descs, meta = ask(pois)
        _apply(pois, descs)
        return len(descs), meta, None

    stats = _new_stats()
    cc = prop.get("country_code")
    # 1. Lecture (SAVEPOINT) : décisions en mémoire, AUCUNE mutation des fiches tant
    # que la lecture n'a pas abouti (une panne → tout redemander, comme avant).
    plan: list[tuple[dict, Identity | None, str | None, dict | None]] = []
    try:
        with conn.transaction():
            for p in pois:
                ident = identity_of(p, cc)
                if ident is None:
                    plan.append((p, None, None, None))
                    continue
                ih = input_hash(p)
                row = find(conn, ident)
                why = "refresh" if refresh else why_not_reusable(row, ih, ident.category)
                plan.append((p, ident, ih, {"row": row, "why": why}))
    except Exception as exc:  # noqa: BLE001 — best-effort : tout redemander
        log.warning("Mémoire par lieu illisible (%s) — tout est redemandé", exc)
        stats["error"] = f"lecture : {type(exc).__name__}"
        plan = [(p, None, None, None) for p in pois]

    to_ask: list[dict] = []
    for p, ident, _ih, d in plan:
        if ident is None:
            if not stats.get("error"):
                stats["outside"] += 1           # hors mémoire (claude:*, aéroport…)
            to_ask.append(p)
        elif d["why"] is None:
            row = d["row"]
            if row["description_md"] is not None:
                p["description_md"] = row["description_md"]
                stats["reused"] += 1
            else:
                stats["reused_empty"] += 1      # « rien à dire » : pas de question
            _link(p, row["id"], "reused")
        else:
            stats["fresh"] += 1
            if d["why"] in stats["why_fresh"]:
                stats["why_fresh"][d["why"]] += 1
            else:
                stats["why_fresh"][d["why"]] = 1
            to_ask.append(p)
    stats["asked"] = len(to_ask)

    # 2. L'appel (seulement s'il reste des lieux à demander).
    if to_ask:
        descs, meta = ask(to_ask)
    else:
        descs, meta = {}, {"units": 0, "cost_cts": 0.0, "attempts": []}
    _apply(to_ask, descs)

    # 3. Écriture (SAVEPOINT) : la SORTIE de l'appel, descriptions vides comprises.
    if to_ask and not stats.get("error"):
        links: list[tuple[dict, str]] = []
        try:
            with conn.transaction():
                for p, ident, ih, d in plan:
                    if ident is None or d["why"] is None:
                        continue
                    # Clé absente ou remplissage écarté par `describe_pois` → « rien à
                    # dire » (NULL) : on ne repose pas la question au guide suivant.
                    pid = write_description(conn, ident, ih, descs.get(p["source_ref"]))
                    links.append((p, pid))
            for p, pid in links:
                _link(p, pid, "written")
            stats["written"] = len(links)
        except Exception as exc:  # noqa: BLE001 — best-effort
            log.warning("Mémoire par lieu : écriture impossible (%s)", exc)
            stats["error"] = f"écriture : {type(exc).__name__}"
    return len(descs), meta, stats


def write_description(conn, ident: Identity, ihash: str, description: str | None) -> str:
    """Écrit (ou met à jour) la ligne du lieu avec la sortie de l'appel. Une ligne
    invalidée ou périmée est RÉÉCRITE (jamais supprimée). Renvoie son id."""
    params = {"cc": ident.country_code, "cat": ident.category, "src": ident.ref_source,
              "ref": ident.ref, "name": ident.name, "n": ident.name_norm,
              "lat": ident.lat, "lon": ident.lon, "d": description, "ih": ihash,
              "v": DESCRIBE_PROMPT_V, "model": settings.anthropic_model}
    geom = ("CASE WHEN %(lat)s::float8 IS NULL OR %(lon)s::float8 IS NULL THEN NULL "
            "ELSE ST_SetSRID(ST_MakePoint(%(lon)s::float8, %(lat)s::float8), 4326) END")
    sets = f"""name = %(name)s, name_norm = %(n)s, country_code = %(cc)s,
               geom = COALESCE({geom}, place_memory.geom),
               description_md = %(d)s, input_hash = %(ih)s, prompt_v = %(v)s,
               model = %(model)s, described_at = now(), invalidated_at = NULL,
               invalidated_why = NULL, updated_at = now()"""
    if ident.world:
        row = conn.execute(
            f"""INSERT INTO place_memory (country_code, category_code, ref_source, ref,
                    name, name_norm, geom, description_md, input_hash, prompt_v, model)
                VALUES (%(cc)s, %(cat)s, %(src)s, %(ref)s, %(name)s, %(n)s, {geom},
                        %(d)s, %(ih)s, %(v)s, %(model)s)
                ON CONFLICT (ref_source, ref, category_code) WHERE ref IS NOT NULL
                DO UPDATE SET {sets}
                RETURNING id""", params).fetchone()
        return str(_row(row)["id"])
    existing = find(conn, ident)
    if existing is not None:
        conn.execute(f"UPDATE place_memory SET {sets} WHERE id = %(id)s",
                     {**params, "id": existing["id"]})
        return str(existing["id"])
    row = conn.execute(
        f"""INSERT INTO place_memory (country_code, category_code, name, name_norm, geom,
                description_md, input_hash, prompt_v, model)
            VALUES (%(cc)s, %(cat)s, %(name)s, %(n)s, {geom}, %(d)s, %(ih)s, %(v)s,
                    %(model)s) RETURNING id""", params).fetchone()
    return str(_row(row)["id"])


# ── Traductions ──────────────────────────────────────────────────────────────

@dataclass
class TranslationContext:
    """Ce que la traduction d'une fiche voyageur sait de la mémoire : pour chaque fiche
    rattachée, son lieu et l'empreinte de sa description ; pour chaque lieu, l'empreinte
    de SA description mémorisée ; les traductions reprises, par langue."""
    poi_place: dict[str, str] = field(default_factory=dict)     # poi_id -> place_id
    poi_hash: dict[str, str] = field(default_factory=dict)      # poi_id -> hash fiche
    place_hash: dict[str, str] = field(default_factory=dict)    # place_id -> hash mémoire
    memo: dict[str, dict[str, str]] = field(default_factory=dict)   # lang -> {poi: texte}
    written: int = 0
    error: str | None = None


def translation_context(conn, prop: dict, property_id: str,
                        langs: list[str]) -> TranslationContext | None:
    """Traductions mémorisées VALABLES pour les fiches retenues de ce guide voyageur :
    `source_hash` = empreinte de la description ACTUELLE de la fiche, `prompt_v` = version
    du jour, lieu non invalidé. None hors chemin voyageur ; contexte vide (et erreur
    notée) si la mémoire est illisible."""
    if not enabled(prop):
        return None
    from .translate import TRANSLATE_PROMPT_V   # noqa: PLC0415 — import circulaire
    ctx = TranslationContext(memo={lang: {} for lang in langs})
    try:
        with conn.transaction():
            rows = conn.execute(
                """SELECT p.id, p.description_md,
                          p.completion_meta->'_place_memory'->>'id' AS place_id
                     FROM pois p
                    WHERE p.property_id = %s AND p.status IN ('approved', 'edited')
                      AND p.completion_meta ? '_place_memory'""",
                (property_id,)).fetchall()
            for r in map(_row, rows):
                if not (isinstance(r["description_md"], str) and r["description_md"].strip()):
                    continue
                ctx.poi_place[str(r["id"])] = r["place_id"]
                ctx.poi_hash[str(r["id"])] = text_hash(r["description_md"])
            place_ids = sorted(set(ctx.poi_place.values()))
            if not place_ids:
                return ctx
            for r in map(_row, conn.execute(
                    "SELECT id, description_md, invalidated_at FROM place_memory "
                    "WHERE id = ANY(%s::uuid[])", (place_ids,)).fetchall()):
                if r["description_md"] is not None and r["invalidated_at"] is None:
                    ctx.place_hash[str(r["id"])] = text_hash(r["description_md"])
            trs: dict[tuple[str, str], dict] = {}
            for r in map(_row, conn.execute(
                    """SELECT place_id, lang, description_md, source_hash, prompt_v
                         FROM place_memory_translations
                        WHERE place_id = ANY(%s::uuid[]) AND lang = ANY(%s)""",
                    (place_ids, list(langs))).fetchall()):
                trs[(str(r["place_id"]), r["lang"])] = r
            for poi_id, place_id in ctx.poi_place.items():
                if place_id not in ctx.place_hash:          # lieu invalidé / sans texte
                    continue
                for lang in langs:
                    t = trs.get((place_id, lang))
                    if (t is not None and t["prompt_v"] == TRANSLATE_PROMPT_V
                            and t["source_hash"] == ctx.poi_hash[poi_id]):
                        ctx.memo[lang][poi_id] = t["description_md"]
    except Exception as exc:  # noqa: BLE001 — best-effort : tout traduire
        log.warning("Mémoire par lieu illisible pour la traduction (%s)", exc)
        return TranslationContext(memo={lang: {} for lang in langs},
                                  error=f"lecture : {type(exc).__name__}")
    return ctx


def remember_translations(conn, ctx: TranslationContext | None, lang: str,
                          translated: dict[str, dict]) -> int:
    """Mémorise les traductions RENDUES PAR LE TRADUCTEUR (`translated` = {poi_id:
    {"description_md": …}}) des fiches dont la description a la même empreinte que la
    description mémorisée de leur lieu. Une fiche dont le texte diffère (retouché, autre
    génération) n'entre jamais. SAVEPOINT, best-effort. Renvoie le nombre écrit."""
    if ctx is None or ctx.error:
        return 0
    from .translate import TRANSLATE_PROMPT_V   # noqa: PLC0415
    todo = []
    for poi_id, tr in translated.items():
        text = (tr or {}).get("description_md")
        place_id = ctx.poi_place.get(poi_id)
        if not (isinstance(text, str) and text.strip()) or place_id is None:
            continue
        src = ctx.poi_hash.get(poi_id)
        if src is None or ctx.place_hash.get(place_id) != src:
            continue
        todo.append((place_id, text, src))
    if not todo:
        return 0
    try:
        with conn.transaction():
            for place_id, text, src in todo:
                conn.execute(
                    """INSERT INTO place_memory_translations
                           (place_id, lang, description_md, source_hash, prompt_v)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (place_id, lang) DO UPDATE SET
                           description_md = EXCLUDED.description_md,
                           source_hash = EXCLUDED.source_hash,
                           prompt_v = EXCLUDED.prompt_v, translated_at = now()""",
                    (place_id, lang, text, src, TRANSLATE_PROMPT_V))
    except Exception as exc:  # noqa: BLE001
        log.warning("Mémoire par lieu : traductions %s non écrites (%s)", lang, exc)
        ctx.error = f"écriture : {type(exc).__name__}"
        return 0
    ctx.written += len(todo)
    return len(todo)


# ── Revérification nocturne : invalidation ───────────────────────────────────

def invalidate_ref(conn, ref_source: str, ref: str, why: str, *,
                   dry_run: bool = False) -> int:
    """Invalide (toutes catégories) la mémoire d'un lieu à référence mondiale constaté
    fermé, disparu ou requalifié. En `dry_run`, compte sans écrire. Rien d'autre n'est
    écrit en mémoire, aucun texte de fiche n'y est lu."""
    if not settings.place_memory_enabled or why not in INVALIDATING_STATES:
        return 0
    if ref_source not in WORLD_SOURCES or not ref:
        return 0
    if dry_run:
        r = conn.execute(
            "SELECT count(*) AS n FROM place_memory WHERE ref_source = %s AND ref = %s "
            "AND invalidated_at IS NULL", (ref_source, ref)).fetchone()
        return int(_row(r)["n"])
    return conn.execute(
        """UPDATE place_memory SET invalidated_at = now(), invalidated_why = %s,
                  updated_at = now()
            WHERE ref_source = %s AND ref = %s AND invalidated_at IS NULL""",
        (why, ref_source, ref)).rowcount


# ── Purge (ops/purge_place_memory.py) ────────────────────────────────────────

def find_for_purge(conn, *, ref_source: str | None = None, ref: str | None = None,
                   name: str | None = None, lat: float | None = None,
                   lon: float | None = None, radius_m: float | None = None) -> list[dict]:
    """Lignes désignées : par référence (toutes catégories) ou par nom + position
    (lieux web, rayon de la mémoire). Avec langues traduites et âge."""
    base = """SELECT m.id, m.country_code, m.category_code, m.ref_source, m.ref, m.name,
                     m.description_md, m.prompt_v, m.invalidated_at, m.invalidated_why,
                     EXTRACT(EPOCH FROM (now() - m.described_at)) / 86400.0 AS age_days,
                     COALESCE((SELECT array_agg(t.lang ORDER BY t.lang)
                                 FROM place_memory_translations t
                                WHERE t.place_id = m.id), '{}') AS langs
                FROM place_memory m"""
    if ref is not None:
        rows = conn.execute(base + " WHERE m.ref_source = %s AND m.ref = %s "
                            "ORDER BY m.category_code", (ref_source, ref)).fetchall()
    else:
        rows = conn.execute(
            base + """ WHERE m.ref IS NULL AND m.name_norm = %(n)s AND m.geom IS NOT NULL
                         AND ST_DWithin(m.geom::geography,
                             ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography,
                             %(r)s)
                       ORDER BY m.category_code""",
            {"n": dedup._norm(name), "lat": lat, "lon": lon,
             "r": radius_m or settings.place_memory_name_radius_m}).fetchall()
    return [_row(r) for r in rows]


def served_guides(conn, place_ids: list[str]) -> list[dict]:
    """Guides dont une fiche a reçu (ou fourni) ce contenu — lecture seule."""
    if not place_ids:
        return []
    return [_row(r) for r in conn.execute(
        """SELECT pr.id AS property_id, pr.name, pr.guest_guide, pr.status,
                  count(*) AS pois,
                  array_agg(DISTINCT p.completion_meta->'_place_memory'->>'how') AS how
             FROM pois p JOIN properties pr ON pr.id = p.property_id
            WHERE p.completion_meta ? '_place_memory'
              AND p.completion_meta->'_place_memory'->>'id' = ANY(%s)
            GROUP BY pr.id, pr.name, pr.guest_guide, pr.status
            ORDER BY pr.name""", ([str(i) for i in place_ids],)).fetchall()]


def purge(conn, place_ids: list[str]) -> int:
    """Marque les lignes invalidées (`purge`) — jamais supprimées ; aucune fiche de guide
    n'est touchée (un guide vendu reste tel qu'il a été livré)."""
    if not place_ids:
        return 0
    return conn.execute(
        """UPDATE place_memory SET invalidated_at = now(), invalidated_why = 'purge',
                  updated_at = now() WHERE id = ANY(%s::uuid[])""",
        ([str(i) for i in place_ids],)).rowcount


# ── Recette (lecture seule) ──────────────────────────────────────────────────

def stats(conn) -> dict:
    """Comptes de la mémoire pour la recette : lieux par nature, « rien à dire »,
    invalidés, traductions, âge du plus ancien, périmés par l'âge ou la version."""
    from .translate import TRANSLATE_PROMPT_V   # noqa: PLC0415
    r = _row(conn.execute(
        """SELECT count(*) AS places,
                  count(*) FILTER (WHERE category_code = ANY(%(st)s)) AS stable,
                  count(*) FILTER (WHERE NOT (category_code = ANY(%(st)s))) AS commerce,
                  count(*) FILTER (WHERE description_md IS NULL) AS empty,
                  count(*) FILTER (WHERE invalidated_at IS NOT NULL) AS invalidated,
                  max(EXTRACT(EPOCH FROM (now() - described_at)) / 86400.0) AS oldest_days,
                  count(*) FILTER (WHERE invalidated_at IS NULL AND prompt_v = %(v)s AND
                        EXTRACT(EPOCH FROM (now() - described_at)) / 86400.0 >=
                        CASE WHEN category_code = ANY(%(st)s) THEN %(sd)s ELSE %(cd)s END
                  ) AS stale_age,
                  count(*) FILTER (WHERE invalidated_at IS NULL AND prompt_v <> %(v)s)
                      AS stale_version
             FROM place_memory""",
        {"st": list(settings.place_memory_stable_categories), "v": DESCRIBE_PROMPT_V,
         "sd": settings.place_memory_stable_days,
         "cd": settings.place_memory_commerce_days}).fetchone())
    t = _row(conn.execute(
        "SELECT count(*) AS n, count(*) FILTER (WHERE prompt_v <> %s) AS old_v "
        "FROM place_memory_translations", (TRANSLATE_PROMPT_V,)).fetchone())
    return {**{k: (int(v) if isinstance(v, int) else v) for k, v in r.items()},
            "translations": int(t["n"]), "translations_old_version": int(t["old_v"])}
