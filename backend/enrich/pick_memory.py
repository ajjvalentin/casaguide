"""Mémoire des coups de cœur traduits (V2-99c, migration 053) — la traduction, par
langue, de la phrase de réputation d'un pick éditorial, reprise d'un guide au suivant.

Constat (prod, 3/12, Dehesa de Campoamor) : après V2-99b, un second guide voyageur voisin
envoyait encore 50 segments par langue au traducteur, dont 44 coups de cœur. Dans un
guide voyageur, `pois.owner_comment` est écrit par le SYSTÈME depuis
`editorial_picks.reason` (`pipeline._build_editorial_poi` / `_mark_editorial`) ; deux
guides voisins lisent les mêmes picks, donc le même texte.

Rangement : PAR PICK (`editorial_picks.id`), jamais par guide ni par type de guide. La
fiche porte l'identifiant de son pick : `completion_meta._editorial.pick_id`.

RÈGLES DE SÛRETÉ (mêmes exigences que V2-99b, `place_memory`) :
  · la mémoire ne se nourrit QUE de la SORTIE du traducteur, jamais d'une relecture de
    `poi_translations` ;
  · deux verrous, tous deux obligatoires : le chemin voyageur seul
    (`place_memory.enabled`, même interrupteur `CASAGUIDE_PLACE_MEMORY`) ET l'égalité
    d'empreinte entre l'`owner_comment` de la fiche et le `reason` ACTUEL du pick. Un coup
    de cœur saisi ou retouché par un humain n'a pas l'empreinte du pick : il n'entre pas
    et ne reçoit rien ;
  · best-effort sous SAVEPOINT : une panne est journalisée, tout est traduit comme avant.

Fraîcheur : aucun délai propre. Une traduction suit sa phrase source — `reason` réécrit
par la collecte éditoriale → empreinte différente → retraduction (et mise à jour).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import place_memory
from .place_memory import _row, text_hash

log = logging.getLogger("casaguide.pick_memory")

FIELD = "owner_comment"


@dataclass
class PickContext:
    """Ce que la traduction d'un guide voyageur sait des coups de cœur mémorisés : pour
    chaque fiche rattachée à un pick, son pick et l'empreinte de son coup de cœur ; pour
    chaque pick, l'empreinte de son `reason` actuel ; les traductions reprises, par
    langue."""
    poi_pick: dict[str, str] = field(default_factory=dict)      # poi_id -> pick_id
    poi_hash: dict[str, str] = field(default_factory=dict)      # poi_id -> hash fiche
    pick_hash: dict[str, str] = field(default_factory=dict)     # pick_id -> hash reason
    memo: dict[str, dict[str, str]] = field(default_factory=dict)   # lang -> {poi: texte}
    written: int = 0
    error: str | None = None


def translation_context(conn, prop: dict, property_id: str,
                        langs: list[str]) -> PickContext | None:
    """Traductions mémorisées VALABLES des coups de cœur des fiches retenues de ce guide
    voyageur : `source_hash` = empreinte de l'`owner_comment` ACTUEL de la fiche = empreinte
    du `reason` ACTUEL du pick, `prompt_v` = version du jour. None hors chemin voyageur ;
    contexte vide (erreur notée) si la mémoire est illisible."""
    if not place_memory.enabled(prop):
        return None
    from .translate import TRANSLATE_PROMPT_V   # noqa: PLC0415 — import circulaire
    ctx = PickContext(memo={lang: {} for lang in langs})
    try:
        with conn.transaction():
            rows = conn.execute(
                """SELECT p.id, p.owner_comment,
                          p.completion_meta->'_editorial'->>'pick_id' AS pick_id
                     FROM pois p
                    WHERE p.property_id = %s AND p.status IN ('approved', 'edited')
                      AND p.completion_meta->'_editorial' ? 'pick_id'""",
                (property_id,)).fetchall()
            for r in map(_row, rows):
                if not (isinstance(r["owner_comment"], str) and r["owner_comment"].strip()
                        and r["pick_id"]):
                    continue
                ctx.poi_pick[str(r["id"])] = r["pick_id"]
                ctx.poi_hash[str(r["id"])] = text_hash(r["owner_comment"])
            pick_ids = sorted(set(ctx.poi_pick.values()))
            if not pick_ids:
                return ctx
            for r in map(_row, conn.execute(
                    "SELECT id, reason FROM editorial_picks WHERE id = ANY(%s::uuid[])",
                    (pick_ids,)).fetchall()):
                if isinstance(r["reason"], str) and r["reason"].strip():
                    ctx.pick_hash[str(r["id"])] = text_hash(r["reason"])
            trs: dict[tuple[str, str], dict] = {}
            for r in map(_row, conn.execute(
                    """SELECT pick_id, lang, reason, source_hash, prompt_v
                         FROM editorial_pick_translations
                        WHERE pick_id = ANY(%s::uuid[]) AND lang = ANY(%s)""",
                    (pick_ids, list(langs))).fetchall()):
                trs[(str(r["pick_id"]), r["lang"])] = r
            for poi_id, pick_id in ctx.poi_pick.items():
                src = ctx.poi_hash[poi_id]
                if ctx.pick_hash.get(pick_id) != src:   # retouché, ou reason réécrit
                    continue
                for lang in langs:
                    t = trs.get((pick_id, lang))
                    if (t is not None and t["prompt_v"] == TRANSLATE_PROMPT_V
                            and t["source_hash"] == src):
                        ctx.memo[lang][poi_id] = t["reason"]
    except Exception as exc:  # noqa: BLE001 — best-effort : tout traduire
        log.warning("Mémoire des coups de cœur illisible (%s) — tout est traduit", exc)
        return PickContext(memo={lang: {} for lang in langs},
                           error=f"lecture : {type(exc).__name__}")
    return ctx


def remember_translations(conn, ctx: PickContext | None, lang: str,
                          translated: dict[str, dict]) -> int:
    """Mémorise les traductions de coups de cœur RENDUES PAR LE TRADUCTEUR (`translated`
    = {poi_id: {"owner_comment": …}}) des fiches dont le coup de cœur a l'empreinte du
    `reason` actuel de leur pick. SAVEPOINT, best-effort. Renvoie le nombre écrit."""
    if ctx is None or ctx.error:
        return 0
    from .translate import TRANSLATE_PROMPT_V   # noqa: PLC0415
    todo = []
    for poi_id, tr in translated.items():
        text = (tr or {}).get(FIELD)
        pick_id = ctx.poi_pick.get(poi_id)
        if not (isinstance(text, str) and text.strip()) or pick_id is None:
            continue
        src = ctx.poi_hash.get(poi_id)
        if src is None or ctx.pick_hash.get(pick_id) != src:
            continue
        todo.append((pick_id, text, src))
    if not todo:
        return 0
    try:
        with conn.transaction():
            for pick_id, text, src in todo:
                conn.execute(
                    """INSERT INTO editorial_pick_translations
                           (pick_id, lang, reason, source_hash, prompt_v)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (pick_id, lang) DO UPDATE SET
                           reason = EXCLUDED.reason,
                           source_hash = EXCLUDED.source_hash,
                           prompt_v = EXCLUDED.prompt_v, translated_at = now()""",
                    (pick_id, lang, text, src, TRANSLATE_PROMPT_V))
    except Exception as exc:  # noqa: BLE001
        log.warning("Mémoire des coups de cœur : traductions %s non écrites (%s)",
                    lang, exc)
        ctx.error = f"écriture : {type(exc).__name__}"
        return 0
    ctx.written += len(todo)
    return len(todo)


def stats(conn) -> dict:
    """Recette (lecture seule) : traductions de coups de cœur en mémoire, picks couverts,
    traductions d'une ancienne version de prompt."""
    from .translate import TRANSLATE_PROMPT_V   # noqa: PLC0415
    r = _row(conn.execute(
        """SELECT count(*) AS n, count(DISTINCT pick_id) AS picks,
                  count(*) FILTER (WHERE prompt_v <> %s) AS old_v
             FROM editorial_pick_translations""", (TRANSLATE_PROMPT_V,)).fetchone())
    return {"translations": int(r["n"]), "picks": int(r["picks"]),
            "translations_old_version": int(r["old_v"])}
