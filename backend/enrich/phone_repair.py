"""Téléphone privé de son indicatif (V2-118b) — réparation à la fabrication.

Constat (V2-118, fiche « Misajora », Barbate) : `+956437122`. C'est un numéro espagnol de
neuf chiffres, précédé d'un « + », sans l'indicatif 34. Tout numéro national espagnol ou
suisse privé de son indicatif commence comme l'indicatif d'un autre pays (95 Myanmar,
96x Syrie/Koweït, 27 Afrique du Sud, 216 Tunisie…). Aucune table maison : les plans de
numérotation viennent de `phonenumbers` (paquet `phonenumberslite`, portage Python de
libphonenumber, Apache-2.0, version épinglée dans `requirements.txt`).

LA RÈGLE (décisions d'André, 14 et 15/12). Pour chaque numéro écrit avec « + » ou « 00 »,
sur une fiche d'un guide dont le pays est OUVERT (registre `guest_countries`) :

  · valable en international et déjà dans le pays du guide → rien (conforme) ;
  · NON valable en international, VALABLE en national du pays du guide (ses chiffres, sans
    le « + ») → réécrit au format international de la bibliothèque (`+34 956 43 71 22`)
    — « sans ambiguïté » ;
  · valable des DEUX façons → réécrit SEULEMENT si le pays de la FICHE est connu et égal
    à celui du guide (« piste A ») ; sinon intact et listé « ambigu » ;
  · valable en international seulement → intact (vrai numéro étranger) ;
  · valable d'aucune façon → intact.

Une fiche dont le pays est CONNU et DIFFÉRENT de celui du guide n'est jamais réparée
(« hors du pays du guide »). Jamais une saisie humaine (`phone` dans `human_fields`),
jamais une fiche d'urgence ou de santé (`content_rules.PHONE_UNFILTERED_CATEGORIES`),
jamais un numéro rétabli à la main (`completion_meta._phone_repair_restored`).

PAYS DE LA FICHE (`fiche_country`) — seulement ce que la base garde déjà, aucun réseau :
  1. aéroport : le pays gardé par la fiche (`completion_meta._airport.country`), sinon
     celui d'OurAirports par le code IATA (fichier versionné) ;
  2. adresse OSM : `source_tags["addr:country"]` (relevé de la revérification) ;
  3. second recours de géocodage (`completion_meta._geocode`, V2-116) : le pays de son
     service (CartoCiudad → ES) ;
  4. fiche CRÉÉE par une passe web (`source` web ou claude) et placée (`has_location`) :
     sa position vient du géocodage du pipeline, dont la recherche est RESTREINTE au pays
     du guide (`geocode._search`, `countrycodes`) — ou de la mémoire d'un secteur de ce
     pays, elle-même géocodée ainsi ;
  5. sinon INCONNU : une fiche OSM ou Overture ne garde pas le pays de son adresse.

TRACE ET RÉVERSIBILITÉ (modèle `_dead_link`, V2-118) : `completion_meta._phone_repair`
garde l'ancienne et la nouvelle valeur, la classe, le pays de la fiche et sa provenance,
la date, le job ; une fiche RETENUE a en plus sa ligne `content_changes` (déclencheur).
Rétablir : `restore` ou `ops/revert_changes.py --phone-repair POI_ID`, qui marque
`_phone_repair_restored` pour que la fabrication suivante épargne ce numéro.

Réglage `CASAGUIDE_PHONE_REPAIR` (défaut 0 = fabrication d'avant, à l'octet près).
"""
from __future__ import annotations

import datetime as _dt
import functools
import json
import re
from collections.abc import Callable, Iterable

from enrich import content_rules

# Classes d'un numéro (une partie d'un champ « a ; b »).
CONFORM = "conforme"                 # déjà au bon indicatif : rien
REWRITE_CLEAR = "réécrit"            # non valable en international, valable en national
REWRITE_PLACE = "réécrit_piste_a"    # valable des deux façons, fiche du pays du guide
AMBIGUOUS = "ambigu"                 # valable des deux façons, pays de la fiche inconnu/autre
FOREIGN = "étranger"                 # valable en international seulement
INVALID = "non_valable"              # valable d'aucune façon
ABROAD = "hors_pays"                 # réparable, mais fiche située hors du pays du guide

REWRITES = frozenset({REWRITE_CLEAR, REWRITE_PLACE})
LISTED = (REWRITE_CLEAR, REWRITE_PLACE, AMBIGUOUS, FOREIGN, INVALID, ABROAD)
LABELS = {REWRITE_CLEAR: "réécrits sans ambiguïté", REWRITE_PLACE: "réécrits par la piste A",
          AMBIGUOUS: "ambigus laissés intacts", FOREIGN: "étrangers (intacts)",
          INVALID: "non valables (intacts)",
          ABROAD: "fiche hors du pays du guide (intacts)"}

_INTL = re.compile(r"^\s*(\+|00)")
_SPLIT_KEEP = re.compile(r"(\s*(?:[;,]|\s/\s)\s*)")
GEOCODE_SERVICE_COUNTRY = {"cartociudad": "ES"}
WEB_SOURCES = frozenset({"web", "claude"})


def _pn():
    import phonenumbers  # noqa: PLC0415 — chargé seulement quand le réglage est à 1
    return phonenumbers


# ── Règle PURE ──────────────────────────────────────────────────────────────

def _intl(pn, digits: str):
    try:
        n = pn.parse("+" + digits, None)
    except pn.NumberParseException:
        return None
    return n if pn.is_valid_number(n) else None


def _national(pn, digits: str, cc: str):
    try:
        n = pn.parse(digits, cc)
    except pn.NumberParseException:
        return None
    return n if pn.is_valid_number_for_region(n, cc) else None


def classify(number: str, guide_cc: str, fiche_cc: str | None = None) -> dict | None:
    """Classe d'UN numéro (une partie d'un champ). PURE (hors métadonnées de la
    bibliothèque). Rend None si le numéro n'est pas écrit avec « + » ou « 00 » (hors
    sujet), sinon `{"class", "intl"?, "intl_region"?, "new"?}`. Un poste (« x12 ») est
    ignoré pour le jugement et recopié après le numéro réécrit."""
    raw = (number or "").strip()
    if not _INTL.match(raw):
        return None
    pn = _pn()
    cc = (guide_cc or "").upper()
    m = content_rules._EXT_RE.search(raw)
    body, ext = (raw[:m.start()].rstrip(), raw[m.start():]) if m else (raw, "")
    digits = re.sub(r"\D", "", body)
    if body.startswith("00"):
        digits = digits[2:]
    if not digits:
        return None
    i = _intl(pn, digits)
    region = pn.region_code_for_number(i) if i is not None else None
    if i is not None and region == cc:
        return {"class": CONFORM, "intl_region": region}
    n = _national(pn, digits, cc)
    out: dict = {}
    if i is not None:
        out.update(intl=pn.format_number(i, pn.PhoneNumberFormat.INTERNATIONAL),
                   intl_region=region)
    if n is None:
        out["class"] = FOREIGN if i is not None else INVALID
        return out
    new = pn.format_number(n, pn.PhoneNumberFormat.INTERNATIONAL) + (
        f" {ext}" if ext else "")
    fiche = (fiche_cc or "").upper() or None
    if i is None:
        cls = ABROAD if fiche and fiche != cc else REWRITE_CLEAR
    else:
        cls = REWRITE_PLACE if fiche == cc else AMBIGUOUS
    out.update({"class": cls, "new": new})
    return out


def decide(phone: str | None, guide_cc: str, fiche_cc: str | None = None) -> dict:
    """Décision pour un CHAMP téléphone (plusieurs numéros possibles, « a ; b »). PURE.
    Rend `{"parts": [{"number", "class", …}], "new": valeur réécrite | None}` — `new`
    n'est posé que si au moins une partie est réécrite (les autres restent telles
    quelles, séparateurs compris)."""
    pieces = _SPLIT_KEEP.split(phone or "")
    parts, changed = [], False
    for k, piece in enumerate(pieces):
        if k % 2 or not piece.strip():
            continue
        d = classify(piece, guide_cc, fiche_cc)
        if d is None:
            continue
        parts.append({"number": piece.strip(), **d})
        if d["class"] in REWRITES:
            lead = piece[:len(piece) - len(piece.lstrip())]
            trail = piece[len(piece.rstrip()):]
            pieces[k] = lead + d["new"] + trail
            changed = True
    return {"parts": parts, "new": "".join(pieces) if changed else None}


# ── Pays de la fiche (aucun réseau) ─────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def _ourairports() -> dict[str, str]:
    from enrich import airports  # noqa: PLC0415 — fichier versionné, aucun réseau
    try:
        return {a.iata: (a.country or "").upper() for a in airports.load_airports()}
    except OSError:
        return {}


def _meta(v) -> dict:
    if isinstance(v, str):
        v = json.loads(v)
    return v if isinstance(v, dict) else {}


def fiche_country(row: dict, guide_cc: str,
                  airports: Callable[[], dict[str, str]] = _ourairports
                  ) -> tuple[str | None, str]:
    """(pays, provenance) de la fiche — `(None, "inconnu")` à défaut. Lit seulement ce que
    la base garde (cf. l'en-tête du module) ; aucun appel réseau."""
    meta = _meta(row.get("completion_meta"))
    if row.get("category_code") == "airport":
        a = meta.get("_airport") if isinstance(meta.get("_airport"), dict) else {}
        cc = (a.get("country") or "").strip().upper()
        if cc:
            return cc, "aéroport (pays gardé par la fiche)"
        iata = (a.get("iata") or "").strip().upper()
        cc = airports().get(iata, "") if iata else ""
        if cc:
            return cc, "aéroport (OurAirports)"
    tags = _meta(row.get("source_tags"))
    cc = str(tags.get("addr:country") or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}", cc):
        return cc, "adresse OSM (addr:country)"
    geo = meta.get("_geocode") if isinstance(meta.get("_geocode"), dict) else None
    if geo:
        cc = GEOCODE_SERVICE_COUNTRY.get(str(geo.get("service") or "").lower())
        if cc:
            return cc, f"géocodage {geo.get('service')}"
    if (row.get("source") in WEB_SOURCES and row.get("has_location") is not False
            and guide_cc):
        return guide_cc.upper(), "géocodage du pipeline (restreint au pays du guide)"
    return None, "inconnu"


# ── Base : candidats, réécriture tracée, rétablissement ─────────────────────

CANDIDATES_SQL = """
    SELECT id, name, category_code, phone, human_fields, status, source, has_location,
           completion_meta, source_tags
      FROM pois
     WHERE property_id = %s AND status <> 'rejected'
       AND phone IS NOT NULL AND phone ~ '(\\+|00)'
     ORDER BY id
"""


def _rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    rows = cur.fetchall()
    if rows and not isinstance(rows[0], dict):
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in rows]
    return rows


def open_countries(conn) -> set[str]:
    """Pays OUVERTS du registre (`guest_countries`) — lu ici en SQL (enrich n'importe pas
    `api`). Ne limite pas la bibliothèque : limite l'application."""
    return {(r["country_code"] if isinstance(r, dict) else r[0]).upper()
            for r in conn.execute("SELECT country_code FROM guest_countries "
                                  "WHERE status = 'open'").fetchall()}


def spared(row: dict) -> str | None:
    """Motif d'épargne d'une fiche, ou None. PURE."""
    if "phone" in (row.get("human_fields") or ()):
        return "saisie humaine"
    if row.get("category_code") in content_rules.PHONE_UNFILTERED_CATEGORIES:
        return "urgence ou santé"
    restored = _meta(row.get("completion_meta")).get("_phone_repair_restored") or {}
    if restored.get("phone") and restored["phone"] == (row.get("phone") or ""):
        return "rétabli à la main"
    return None


def plan(rows: Iterable[dict], guide_cc: str,
         airports: Callable[[], dict[str, str]] = _ourairports) -> dict:
    """Ce que la règle ferait sur ces fiches. PURE hors `airports`. Rend `{"rewrite":
    [{row, new, decision, fiche_cc, how}], "parts": [{poi_id, name, number, class, …}],
    "spared": {motif: n}, "known_country": n, "fiches": n}`."""
    out = {"rewrite": [], "parts": [], "spared": {}, "known_country": 0, "fiches": 0}
    for r in rows:
        why = spared(r)
        if why:
            out["spared"][why] = out["spared"].get(why, 0) + 1
            continue
        fcc, how = fiche_country(r, guide_cc, airports)
        d = decide(r.get("phone"), guide_cc, fcc)
        if not d["parts"]:
            continue
        out["fiches"] += 1
        out["known_country"] += fcc is not None
        for p in d["parts"]:
            if p["class"] != CONFORM:
                out["parts"].append({"poi_id": str(r["id"]), "name": r.get("name"),
                                     "fiche_country": fcc, "how": how, **p})
        if d["new"] is not None:
            out["rewrite"].append({"row": r, "new": d["new"], "decision": d,
                                   "fiche_cc": fcc, "how": how})
    return out


REWRITE_SQL = """
    UPDATE pois
       SET phone = %s,
           completion_meta = COALESCE(completion_meta, '{}'::jsonb)
                             || jsonb_build_object('_phone_repair', %s::jsonb)
     WHERE id = %s AND phone = %s AND NOT ('phone' = ANY (human_fields))
     RETURNING id
"""


def trace(old: str, item: dict, *, job_id: str | None, when: str) -> dict:
    classes = sorted({p["class"] for p in item["decision"]["parts"]
                      if p["class"] in REWRITES})
    return {"old": old, "new": item["new"], "classes": classes,
            "fiche_country": item["fiche_cc"], "fiche_country_from": item["how"],
            "repaired_at": when, **({"job_id": str(job_id)} if job_id else {})}


def apply(conn, items: list[dict], *, job_id: str | None = None,
          now: Callable[[], _dt.datetime] = lambda: _dt.datetime.now(_dt.timezone.utc)
          ) -> list[dict]:
    """Réécrit les numéros de `items` (sortie de `plan`). La garde `human_fields` est
    REDITE dans le SQL (une saisie arrivée entre-temps gagne). N'ouvre ni ne valide de
    transaction. Rend `[{poi_id, old, new}]`."""
    when = now().isoformat(timespec="seconds")
    done = []
    for it in items:
        r = it["row"]
        got = conn.execute(REWRITE_SQL, (it["new"], json.dumps(
            trace(r["phone"], it, job_id=job_id, when=when), ensure_ascii=False),
            r["id"], r["phone"])).fetchone()
        if got:
            done.append({"poi_id": str(r["id"]), "old": r["phone"], "new": it["new"]})
    return done


def restore(conn, poi_id: str) -> dict:
    """Rétablit l'ancien numéro d'une fiche réparée (`completion_meta._phone_repair`) :
    seulement si le numéro est toujours celui écrit par la réparation et non saisi par un
    humain. Marque `_phone_repair_restored`. Rend `{"outcome": restored|nothing|conflict,
    "phone"?, "reason"?}`. N'ouvre ni ne valide de transaction."""
    rows = _rows(conn, "SELECT id, phone, human_fields, completion_meta FROM pois "
                       "WHERE id = %s FOR UPDATE", (str(poi_id),))
    if not rows:
        return {"outcome": "nothing", "reason": "fiche introuvable"}
    r = rows[0]
    tr = _meta(r["completion_meta"]).get("_phone_repair")
    if not tr or not tr.get("old"):
        return {"outcome": "nothing", "reason": "aucun numéro réparé sur cette fiche"}
    if "phone" in (r.get("human_fields") or ()):
        return {"outcome": "conflict", "reason": "numéro saisi par un humain depuis",
                "phone": tr["old"]}
    if (r.get("phone") or "") != tr.get("new"):
        return {"outcome": "conflict", "reason": "le numéro a changé depuis la réparation",
                "phone": tr["old"]}
    restored = {"phone": tr["old"], "was": tr.get("new"),
                "repaired_at": tr.get("repaired_at"),
                "restored_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                    timespec="seconds")}
    conn.execute("UPDATE pois SET phone = %s, completion_meta = (completion_meta - "
                 "'_phone_repair') || jsonb_build_object('_phone_repair_restored', "
                 "%s::jsonb) WHERE id = %s",
                 (tr["old"], json.dumps(restored, ensure_ascii=False), str(poi_id)))
    return {"outcome": "restored", "phone": tr["old"]}


MAX_LISTED = 50


def counts(parts: list[dict]) -> dict:
    """Nombre de numéros par classe listée. PURE."""
    return {c: sum(1 for p in parts if p["class"] == c) for c in LISTED}


def run(conn, prop: dict, *, job_id: str | None = None,
        open_codes: set[str] | None = None) -> dict:
    """La réparation d'UN guide (fabrication) : rend le journal de l'étape `phone_repair`.
    N'ouvre ni ne valide de transaction."""
    cc = (prop.get("country_code") or "").upper()
    opened = open_countries(conn) if open_codes is None else open_codes
    if cc not in opened:
        return {"ok": True, "skipped": f"pays {cc or '?'} hors du registre des pays ouverts"}
    p = plan(_rows(conn, CANDIDATES_SQL, (str(prop["id"]),)), cc)
    done = apply(conn, p["rewrite"], job_id=job_id)
    left = [x for x in p["parts"] if x["class"] not in REWRITES]
    return {"ok": True, "country": cc, "fiches": p["fiches"],
            "fiche_country_known": p["known_country"], **counts(p["parts"]),
            "repaired": len(done), "spared": p["spared"],
            "rewritten": done[:MAX_LISTED],
            "left": [{k: x.get(k) for k in ("poi_id", "number", "class", "intl_region",
                                             "fiche_country")} for x in left[:MAX_LISTED]]}
