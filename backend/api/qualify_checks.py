"""Banc de qualification par pays (V2-111) — CONTRÔLES AUTOMATIQUES.

Chaque contrôle est une fonction PURE `check_x(guide) -> dict` sur l'INSTANTANÉ d'un guide
(`qualify.snapshot`, ce que voit le client, lu en base : aucun appel IA, aucune relecture
du web — le contrôle des sites web lit les réponses déjà relevées par `probe_websites`).
Chacun rend :

    {"key", "family", "label", "status", "figures", "defects", "defects_total", "note"}

`status` ∈ vert / orange / rouge / non mesurable (`qualify_rules`). Une donnée absente de
l'instantané donne « non mesurable », JAMAIS vert par défaut. La liste des défauts est
BORNÉE (`MAX_DEFECTS_LISTED`), son total toujours dit. Tous les seuils sont dans
`qualify_rules`.

Le VILLAGE est jugé avec tolérance sur la complétude (`VILLAGE_TOLERANT`).

Urgences : ce module ne compare PAS les numéros à une table de référence (une table
inventée de mémoire serait pire que pas de table) ; il contrôle présence, forme et
identité entre les trois guides du pays. L'exactitude est l'affaire de l'auditeur
(partie B), sur source officielle.
"""
from __future__ import annotations

import re
from typing import Callable

from enrich import content_rules

from . import qualify_rules as R

GREEN, ORANGE, RED, NM = R.GREEN, R.ORANGE, R.RED, R.NOT_MEASURABLE


def result(key: str, family: str, label: str, status: str, *, figures: dict | None = None,
           defects: list[str] | None = None, note: str | None = None) -> dict:
    defects = list(defects or [])
    return {"key": key, "family": family, "label": label, "status": status,
            "figures": figures or {}, "defects": defects[:R.MAX_DEFECTS_LISTED],
            "defects_total": len(defects), "note": note}


def _pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


def _graded(pct: float, red: float, orange: float, n_bad: int) -> str:
    if pct > red:
        return RED
    if n_bad and pct > orange:
        return ORANGE
    return GREEN


def _village(guide: dict) -> bool:
    return guide.get("profile") == "village"


def _published(guide: dict, cats) -> list[dict]:
    cats = set(cats)
    return [p for p in guide.get("pois") or [] if p.get("category") in cats]


# ── Technique ────────────────────────────────────────────────────────────────

def check_technical(guide: dict) -> dict:
    """Pannes de collecte RESTANTES (`job_failures` après la relance immédiate), lots du
    juge en échec, langues manquantes, guide retenu → rouge au premier. Une panne
    réparée par la relance immédiate est dite en orange (le client n'aurait rien vu,
    mais elle a coûté une relance)."""
    if guide.get("generation_error"):
        return result("technical", "Technique", "Pannes techniques", RED,
                      defects=[f"génération en échec : {guide['generation_error']}"])
    job = guide.get("job")
    if not job:
        return result("technical", "Technique", "Pannes techniques", NM,
                      note="journal de génération introuvable")
    defects: list[str] = []
    remaining = job.get("web_failures_remaining") or []
    recovered = job.get("web_failures_recovered") or []
    defects += [f"collecte {f.get('step')} en échec : {f.get('reason')}" for f in remaining]
    if job.get("judge_failed_batches"):
        defects.append(f"juge : {job['judge_failed_batches']} lot(s) en échec")
    missing = guide.get("missing_langs")
    if missing is None:
        return result("technical", "Technique", "Pannes techniques", NM,
                      note="langues publiées illisibles")
    if missing:
        defects.append("langues manquantes : " + ", ".join(missing))
    if guide.get("held"):
        defects.append("guide RETENU (V2-107) : incomplet après la relance immédiate")
    figures = {"collectes en échec": len(remaining),
               "réparées par la relance": len(recovered),
               "lots du juge en échec": job.get("judge_failed_batches") or 0,
               "langues manquantes": len(missing), "retenu": bool(guide.get("held"))}
    if defects:
        return result("technical", "Technique", "Pannes techniques", RED,
                      figures=figures, defects=defects)
    if recovered:
        return result("technical", "Technique", "Pannes techniques", ORANGE,
                      figures=figures,
                      defects=[f"collecte {f.get('step')} réparée par la relance immédiate "
                               f"({f.get('reason')})" for f in recovered])
    return result("technical", "Technique", "Pannes techniques", GREEN, figures=figures)


def check_cost_time(guide: dict) -> dict:
    """Durée et coût du guide : information ; orange hors bornes ; jamais rouge."""
    d, c = guide.get("duration_s"), guide.get("cost_cts")
    if d is None or c is None:
        return result("cost_time", "Technique", "Durée et coût du guide", NM,
                      note="durée ou coût non relevé")
    out = []
    if d > R.GUIDE_MAX_DURATION_S:
        out.append(f"durée {d:.0f} s > {R.GUIDE_MAX_DURATION_S} s")
    if c > R.GUIDE_MAX_COST_CTS:
        out.append(f"coût {c:.2f} ct > {R.GUIDE_MAX_COST_CTS} ct")
    return result("cost_time", "Technique", "Durée et coût du guide",
                  ORANGE if out else GREEN,
                  figures={"durée (s)": round(d, 1), "coût (ct)": round(c, 2)},
                  defects=out)


# ── Complétude ───────────────────────────────────────────────────────────────

def emergency_items(guide: dict) -> list[dict] | None:
    """Numéros d'urgence affichés (fait `emergency_numbers` de SA génération) ; None si
    les faits du guide sont illisibles."""
    facts = guide.get("facts")
    if facts is None:
        return None
    em = facts.get("emergency_numbers") or {}
    return [i for i in (em.get("items") or []) if isinstance(i, dict)]


def check_essentials(guide: dict) -> dict:
    """Rubriques essentielles avec au moins une fiche publiée : urgences (numéros),
    pharmacie, supermarché ou épicerie, restaurant, accès (aéroport ou gare). Une absente
    en ville ou en station → rouge ; au village, restaurant absent → orange."""
    if guide.get("pois") is None:
        return result("essentials", "Complétude", "Rubriques essentielles", NM,
                      note="fiches du guide illisibles")
    present: dict[str, int] = {}
    items = emergency_items(guide)
    present["urgences (numéros)"] = len([i for i in (items or []) if i.get("number")])
    for name, cats in R.ESSENTIALS.items():
        present[name] = len(_published(guide, cats))
    missing = [k for k, n in present.items() if n == 0]
    if items is None:
        return result("essentials", "Complétude", "Rubriques essentielles", NM,
                      figures=present, note="faits de secteur illisibles")
    if not missing:
        return result("essentials", "Complétude", "Rubriques essentielles", GREEN,
                      figures=present)
    hard = [m for m in missing if not (_village(guide) and m in R.VILLAGE_TOLERANT)]
    return result("essentials", "Complétude", "Rubriques essentielles",
                  RED if hard else ORANGE, figures=present,
                  defects=[f"aucune fiche publiée : {m}" for m in missing])


def _zero_check(key: str, label: str, rubric: str, n: int | None, guide: dict,
                what: str) -> dict:
    if n is None:
        return result(key, "Complétude", label, NM, note=f"{what} illisible(s)")
    if n:
        return result(key, "Complétude", label, GREEN, figures={rubric: n})
    tolerant = _village(guide) and rubric in R.VILLAGE_TOLERANT
    return result(key, "Complétude", label, ORANGE if tolerant else RED,
                  figures={rubric: 0}, defects=[f"aucun(e) {what}"])


def check_reputed(guide: dict) -> dict:
    """Adresses réputées (sélection éditoriale) AVEC un coup de cœur affiché."""
    pois = guide.get("pois")
    n = None if pois is None else len([p for p in pois if p.get("editorial")
                                       and (p.get("owner_comment") or "").strip()])
    return _zero_check("reputed", "Adresses réputées avec coup de cœur",
                       "adresses réputées", n, guide, "adresse réputée avec coup de cœur")


def check_markets(guide: dict) -> dict:
    pois = guide.get("pois")
    n = None if pois is None else len(_published(guide, ("market",)))
    return _zero_check("markets", "Marchés", "marchés", n, guide, "marché publié")


def check_activities(guide: dict) -> dict:
    facts = guide.get("facts")
    n = None if facts is None else len(
        [a for a in ((facts.get("activities") or {}).get("activities") or [])
         if isinstance(a, dict)])
    return _zero_check("activities", "Activités", "activités", n, guide, "activité")


# ── Cohérence ────────────────────────────────────────────────────────────────

def distance_bound_m(category: str | None, bounds: dict) -> int:
    if category == "airport":
        return R.DIST_AIRPORT_MAX_M
    b = bounds.get(category or "")
    return int(b * R.DIST_TOLERANCE) if b else R.DIST_FALLBACK_MAX_M


def check_distance(guide: dict) -> dict:
    """Fiche à distance plausible de l'ancre selon sa catégorie (bornes = rayon de
    collecte de la catégorie × tolérance ; aéroports à part). Fiches sans emplacement
    (service en ligne) exclues."""
    pois = guide.get("pois")
    bounds = guide.get("category_bounds_m")
    if pois is None or bounds is None:
        return result("distance", "Cohérence", "Distance à l'ancre", NM,
                      note="fiches ou rayons de catégorie illisibles")
    located = [p for p in pois if p.get("dist_m") is not None]
    bad = []
    for p in sorted(located, key=lambda p: -(p["dist_m"] or 0)):
        lim = distance_bound_m(p.get("category"), bounds)
        if p["dist_m"] > lim:
            bad.append(f"{p.get('name_shown') or p.get('name')} ({p.get('category')}) à "
                       f"{p['dist_m'] / 1000:.1f} km (borne {lim / 1000:.0f} km)")
    pct = _pct(len(bad), len(located))
    if not located:
        return result("distance", "Cohérence", "Distance à l'ancre", NM,
                      note="aucune fiche localisée")
    return result("distance", "Cohérence", "Distance à l'ancre",
                  _graded(pct, R.DIST_RED_PCT, R.DIST_ORANGE_PCT, len(bad)),
                  figures={"fiches localisées": len(located), "hors borne": len(bad),
                           "part (%)": pct}, defects=bad)


_INTL = re.compile(r"^\s*(\+|00)")


def phone_matches_country(phone: str, cc: str) -> bool | None:
    """Indicatif du numéro = celui du pays ? Numéro écrit au format national (sans « + »
    ni « 00 ») : accepté (rien à comparer). None si l'indicatif du pays est inconnu."""
    own = content_rules._CODE_OF.get((cc or "").upper())
    if not own:
        return None
    first = re.split(r"[;,]|\s/\s", phone)[0]
    if not _INTL.match(first):
        return True
    digits = re.sub(r"\D", "", first)
    if first.strip().startswith("00"):
        digits = digits[2:]
    return digits.startswith(own)


def check_phones(guide: dict) -> dict:
    """Téléphone affiché au format du pays — contrôle de l'INDICATIF seulement : aucune
    bibliothèque de validation par pays n'est installée (pas de dépendance ajoutée)."""
    pois = guide.get("pois")
    if pois is None:
        return result("phones", "Cohérence", "Téléphones au format du pays", NM,
                      note="fiches illisibles")
    cc = guide.get("country") or ""
    with_phone = [p for p in pois if (p.get("phone") or "").strip()]
    if not with_phone:
        return result("phones", "Cohérence", "Téléphones au format du pays", NM,
                      note="aucun téléphone affiché")
    if phone_matches_country("+0", cc) is None:
        return result("phones", "Cohérence", "Téléphones au format du pays", NM,
                      note=f"indicatif de {cc} inconnu de content_rules")
    bad = [f"{p.get('name_shown') or p.get('name')} : {p['phone']}"
           for p in with_phone if phone_matches_country(p["phone"], cc) is False]
    pct = _pct(len(bad), len(with_phone))
    return result("phones", "Cohérence", "Téléphones au format du pays",
                  _graded(pct, R.PHONE_RED_PCT, R.PHONE_ORANGE_PCT, len(bad)),
                  figures={"téléphones": len(with_phone), "autre indicatif": len(bad),
                           "part (%)": pct},
                  defects=bad, note="indicatif seulement (aucune validation complète)")


def website_alive(status: int | None, error: str | None) -> bool:
    if error or status is None:
        return False
    return status < 400 or status in R.WEB_ALIVE_REFUSALS


def check_websites(guide: dict) -> dict:
    """Sites web qui répondent, sur l'échantillon relevé (`probes`)."""
    probes = guide.get("web_probes")
    if probes is None:
        return result("websites", "Cohérence", "Sites web qui répondent", NM,
                      note="sites non relevés")
    if not probes:
        return result("websites", "Cohérence", "Sites web qui répondent", NM,
                      note="aucun site web affiché")
    bad = [f"{p['url']} : {p.get('error') or p.get('status')}" for p in probes
           if not website_alive(p.get("status"), p.get("error"))]
    pct = _pct(len(bad), len(probes))
    status = RED if pct > R.WEB_RED_PCT else ORANGE if pct >= R.WEB_ORANGE_PCT and bad \
        else GREEN
    return result("websites", "Cohérence", "Sites web qui répondent", status,
                  figures={"échantillon": len(probes),
                           "sites affichés": guide.get("websites_total"),
                           "en erreur": len(bad), "part (%)": pct}, defects=bad)


# ── Lisibilité ───────────────────────────────────────────────────────────────

def check_names(guide: dict) -> dict:
    """Nom AFFICHÉ (règle `name_order`, déjà appliquée par l'instantané) entièrement ou
    majoritairement hors écriture latine."""
    pois = guide.get("pois")
    if pois is None:
        return result("names", "Lisibilité", "Noms lisibles", NM, note="fiches illisibles")
    shown = [p for p in pois if (p.get("name_shown") or "").strip()]
    bad = [p["name_shown"] for p in shown if _non_latin_share(p["name_shown"]) > 0.5]
    pct = _pct(len(bad), len(shown))
    if not shown:
        return result("names", "Lisibilité", "Noms lisibles", NM, note="aucun nom")
    return result("names", "Lisibilité", "Noms lisibles",
                  _graded(pct, R.NAMES_RED_PCT, R.NAMES_ORANGE_PCT, len(bad)),
                  figures={"noms": len(shown), "illisibles": len(bad), "part (%)": pct},
                  defects=bad)


def _non_latin_share(s: str) -> float:
    letters = [ch for ch in s if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(bool(content_rules.scripts_of(ch)) for ch in letters) / len(letters)


def check_place(guide: dict) -> dict:
    ok = (guide.get("job") or {}).get("place_ok")
    if ok is None:
        return result("place", "Lisibilité", "Commune officielle retrouvée", NM,
                      note="étape `place` absente du journal")
    return result("place", "Lisibilité", "Commune officielle retrouvée",
                  GREEN if ok else ORANGE,
                  figures={"commune": (guide.get("job") or {}).get("place_commune")},
                  defects=[] if ok else ["géocodage inverse en échec : repli sur la saisie"])


# ── Langues ──────────────────────────────────────────────────────────────────

def check_languages(guide: dict) -> dict:
    """Chaque texte traduisible (description, coup de cœur) présent dans CHAQUE langue
    publiée du registre."""
    pois, expected = guide.get("pois"), guide.get("expected_langs")
    if pois is None or expected is None:
        return result("languages", "Langues", "Les langues pour chaque texte", NM,
                      note="fiches ou registre des langues illisibles")
    texts = 0
    bad = []
    for p in pois:
        for field in ("description_md", "owner_comment"):
            if not (p.get(field + "_src") or "").strip():
                continue
            texts += 1
            have = set((p.get("translated") or {}).get(field) or [])
            miss = [l for l in expected if l not in have]
            if miss:
                bad.append(f"{p.get('name_shown') or p.get('name')} ({field}) : "
                           + ", ".join(miss))
    status = RED if bad else GREEN
    if not texts:
        return result("languages", "Langues", "Les langues pour chaque texte", NM,
                      note="aucun texte traduisible")
    return result("languages", "Langues", "Les langues pour chaque texte", status,
                  figures={"textes": texts, "langues attendues": len(expected),
                           "textes incomplets": len(bad)}, defects=bad)


# ── Urgences ─────────────────────────────────────────────────────────────────

def emergency_numbers(guide: dict) -> list[str] | None:
    items = emergency_items(guide)
    if items is None:
        return None
    return sorted({re.sub(r"[\s\-.()]", "", str(i.get("number") or ""))
                   for i in items if str(i.get("number") or "").strip()})


def number_plausible(n: str) -> bool:
    d = n[1:] if n.startswith("+") else n
    return d.isdigit() and R.EMERGENCY_MIN_DIGITS <= len(d) <= R.EMERGENCY_MAX_DIGITS


def check_emergency(guide: dict, reference: list[str] | None = None) -> dict:
    """Numéros présents et plausibles (chiffres, longueur) ; IDENTIQUES à ceux des autres
    guides du pays (`reference` = numéros du premier guide qui en a). Exactitude NON
    vérifiée (partie B)."""
    nums = emergency_numbers(guide)
    note = "exactitude non vérifiée (auditeur, partie B)"
    if nums is None:
        return result("emergency", "Urgences", "Numéros d'urgence", NM,
                      note="faits de secteur illisibles")
    if not nums:
        return result("emergency", "Urgences", "Numéros d'urgence", RED,
                      defects=["aucun numéro d'urgence"], note=note)
    bad = [f"numéro invraisemblable : {n}" for n in nums if not number_plausible(n)]
    if reference is not None and nums != reference:
        bad.append("numéros différents des autres guides du pays : "
                   f"{', '.join(nums)} au lieu de {', '.join(reference)}")
    return result("emergency", "Urgences", "Numéros d'urgence", RED if bad else GREEN,
                  figures={"numéros": ", ".join(nums)}, defects=bad, note=note)


# ── Ensemble ─────────────────────────────────────────────────────────────────

SITE_CHECKS: tuple[Callable[[dict], dict], ...] = (
    check_technical, check_cost_time, check_essentials, check_reputed, check_markets,
    check_activities, check_distance, check_phones, check_websites, check_names,
    check_place, check_languages)


def run_site_checks(guide: dict) -> list[dict]:
    """Contrôles d'UN guide (hors urgences, qui se jugent sur les trois)."""
    return [fn(guide) for fn in SITE_CHECKS]


def run_country_checks(guides: list[dict]) -> list[dict]:
    """Contrôle des urgences sur les guides du pays, dans l'ordre : la référence est le
    premier guide qui porte des numéros."""
    ref = next((n for g in guides if (n := emergency_numbers(g))), None)
    return [check_emergency(g, ref) for g in guides]


def verdict(statuses: list[str], n_sites: int) -> str:
    """ROUGE si un rouge ; ORANGE si un orange ou un « non mesurable » (jamais vert par
    défaut) ; VERT sinon ; « non concluant » si moins de trois lieux."""
    if n_sites < R.SITES_PER_COUNTRY:
        return "non_concluant"
    if RED in statuses:
        return "rouge"
    if ORANGE in statuses or NM in statuses:
        return "orange"
    return "vert"
