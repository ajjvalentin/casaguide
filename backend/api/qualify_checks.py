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
l'existence d'un numéro COMMUN aux guides du passage (V2-117 : les numéros locaux
diffèrent légitimement d'une commune à l'autre, les différences vont à l'auditeur).
L'exactitude est l'affaire de l'auditeur (partie B), sur source officielle.

V2-117 — un résultat peut porter `to_audit` : ce que le contrôle a vu SANS que cela pèse
sur sa couleur (numéros propres à un guide, sites indéterminés, aéroports écartés…). Le
rapport le range sous « à vérifier par l'auditeur ».
"""
from __future__ import annotations

import re
from typing import Callable

from enrich import content_rules

from . import qualify_rules as R

GREEN, ORANGE, RED, NM = R.GREEN, R.ORANGE, R.RED, R.NOT_MEASURABLE


def result(key: str, family: str, label: str, status: str, *, figures: dict | None = None,
           defects: list[str] | None = None, note: str | None = None,
           to_audit: list[str] | None = None) -> dict:
    defects = list(defects or [])
    out = {"key": key, "family": family, "label": label, "status": status,
           "figures": figures or {}, "defects": defects[:R.MAX_DEFECTS_LISTED],
           "defects_total": len(defects), "note": note}
    if to_audit:
        out["to_audit"] = list(to_audit)[:R.MAX_DEFECTS_LISTED]
        out["to_audit_total"] = len(to_audit)
    return out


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

MEMORY_COST_EXPLAINED = (
    "passe servie en partie par la mémoire de secteur : les lieux INCONNUS du secteur ont "
    "été demandés au web et facturés (coût réel et attendu, V2-78b), mais l'étape du "
    "journal reste étiquetée « mémoire » — l'alerte du pipeline lit l'étiquette, pas une "
    "dépense cachée (défaut d'étiquette du pipeline, V2-117 partie 0 ; non corrigé ici)")
MEMORY_COST_UNEXPLAINED = ("passe déclarée « mémoire » mais facturée, sans collecte "
                           "partielle au journal : à examiner")


def memory_cost_lines(job: dict) -> list[str]:
    """Alertes « incohérence mémoire/coût » du job (`steps.memory_coherence`), chacune
    avec son explication (V2-117, partie 0). PURE."""
    partial = set(job.get("memory_partial_passes") or [])
    out = []
    for c in job.get("memory_contradictions") or []:
        name = c.get("pass")
        why = MEMORY_COST_EXPLAINED if name in partial else MEMORY_COST_UNEXPLAINED
        out.append(f"incohérence mémoire/coût : {name} ({float(c.get('cost_cts') or 0):.2f}"
                   f" ct) — {why}")
    return out


def check_technical(guide: dict) -> dict:
    """Pannes de collecte RESTANTES (`job_failures` après la relance immédiate), lots du
    juge en échec, langues manquantes, guide retenu → rouge au premier. Une panne
    réparée par la relance immédiate est dite en orange (le client n'aurait rien vu,
    mais elle a coûté une relance). V2-117 : l'alerte « incohérence mémoire/coût » du
    pipeline est dite en orange, avec son explication — jamais en rouge."""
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
    mem_cost = memory_cost_lines(job)
    figures = {"collectes en échec": len(remaining),
               "réparées par la relance": len(recovered),
               "lots du juge en échec": job.get("judge_failed_batches") or 0,
               "langues manquantes": len(missing), "retenu": bool(guide.get("held")),
               "incohérences mémoire/coût": len(mem_cost)}
    if defects:
        return result("technical", "Technique", "Pannes techniques", RED,
                      figures=figures, defects=defects + mem_cost)
    softer = [f"collecte {f.get('step')} réparée par la relance immédiate "
              f"({f.get('reason')})" for f in recovered] + mem_cost
    if softer:
        return result("technical", "Technique", "Pannes techniques", ORANGE,
                      figures=figures, defects=softer)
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


def _web_pass_bounds(pass_radius_m: dict) -> list[tuple[str, str, Callable[[], float | None]]]:
    """(préfixe de `source_ref`, passe, borne) des passes web qui CRÉENT des fiches,
    chaque borne lue là où le pipeline la lit (V2-117) :
      · estancos, chicha, commerces de village : `_place_web_address` sans `max_home_m`
        → `settings.web_place_max_home_m` (CASAGUIDE_WEB_PLACE_MAX_HOME_M) ;
      · boutiques de tabac : `max_home_m=settings.tobacco_shop_radius_m` ;
      · loueurs : rayon de la rubrique `rental`, `max_radius_m or default_radius_m` ;
      · marchés : `claude_enrich.MARKET_MAX_DIST_M` ;
      · adresses réputées : `pipeline._EDITORIAL_MAX_DIST_M`."""
    from enrich import claude_enrich  # noqa: PLC0415
    from enrich.settings import settings  # noqa: PLC0415

    def editorial():
        from enrich import pipeline  # noqa: PLC0415
        return pipeline._EDITORIAL_MAX_DIST_M
    home = lambda: settings.web_place_max_home_m  # noqa: E731
    return [("claude:estancos:", "estancos", home),
            ("claude:shisha_bars:", "chicha", home),
            ("claude:local:", "commerces de village", home),
            ("claude:tobacco_shops:", "boutiques de tabac",
             lambda: settings.tobacco_shop_radius_m),
            ("web:rental:", "loueurs", lambda: pass_radius_m.get("rental")),
            ("claude:market:", "marchés", lambda: claude_enrich.MARKET_MAX_DIST_M),
            ("web:reputed:", "adresses réputées", editorial)]


def web_pass_bound_m(source_ref: str | None, pass_radius_m: dict | None = None
                     ) -> tuple[str, float] | None:
    """(passe, borne en m) d'une fiche créée par une passe web, None sinon (la borne de
    sa catégorie s'applique)."""
    ref = source_ref or ""
    for prefix, name, bound in _web_pass_bounds(pass_radius_m or {}):
        if ref.startswith(prefix):
            b = bound()
            return (name, float(b)) if b else None
    return None


def check_distance(guide: dict) -> dict:
    """Fiche à distance plausible de l'ancre selon sa catégorie (bornes = rayon de
    collecte de la catégorie × tolérance ; aéroports à part). Fiches sans emplacement
    (service en ligne) exclues. V2-117 : une fiche créée par une PASSE WEB est jugée sur
    la borne que le pipeline applique à cette passe (`web_pass_bound_m`), mesurée comme
    le pipeline la mesure (`home_m`, vol d'oiseau depuis le point du guide)."""
    pois = guide.get("pois")
    bounds = guide.get("category_bounds_m")
    if pois is None or bounds is None:
        return result("distance", "Cohérence", "Distance à l'ancre", NM,
                      note="fiches ou rayons de catégorie illisibles")
    located = [p for p in pois if p.get("dist_m") is not None]
    bad = []
    by_pass: dict[str, int] = {}
    for p in sorted(located, key=lambda p: -(p["dist_m"] or 0)):
        web = web_pass_bound_m(p.get("source_ref"), guide.get("pass_radius_m"))
        if web is not None:
            name, lim = web
            d = p.get("home_m") if p.get("home_m") is not None else p["dist_m"]
            by_pass[name] = by_pass.get(name, 0) + 1
            what = f"passe {name}"
        else:
            lim, d = distance_bound_m(p.get("category"), bounds), p["dist_m"]
            what = "rubrique"
        if d > lim:
            bad.append(f"{p.get('name_shown') or p.get('name')} ({p.get('category')}) à "
                       f"{d / 1000:.1f} km (borne {what} {lim / 1000:g} km)")
    pct = _pct(len(bad), len(located))
    if not located:
        return result("distance", "Cohérence", "Distance à l'ancre", NM,
                      note="aucune fiche localisée")
    figures = {"fiches localisées": len(located), "hors borne": len(bad),
               "part (%)": pct}
    if by_pass:
        figures["fiches de passes web (borne de la passe)"] = sum(by_pass.values())
    return result("distance", "Cohérence", "Distance à l'ancre",
                  _graded(pct, R.DIST_RED_PCT, R.DIST_ORANGE_PCT, len(bad)),
                  figures=figures, defects=bad)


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


ALIVE, DEAD, UNDETERMINED = "vivant", "mort", "indéterminé"


def website_class(status: int | None, error: str | None = None,
                  error_kind: str | None = None) -> str:
    """Classe d'UNE réponse (V2-117) : vivant (2xx/3xx) ; mort (404/410, ou nom de
    domaine inexistant — `error_kind == "dns_nxdomain"`, reconnu par `qualify.
    probe_error`) ; indéterminé pour tout le reste (refus d'automate 401/403/405/406/429,
    autres 4xx, 5xx, délai dépassé, connexion refusée, panne DNS temporaire). PURE."""
    if error or status is None:
        return DEAD if error_kind == "dns_nxdomain" else UNDETERMINED
    if status < 400:
        return ALIVE
    if status in R.WEB_DEAD_STATUSES:
        return DEAD
    return UNDETERMINED


def probe_class(p: dict) -> str:
    """Classe d'un site relevé, sur ses DEUX essais : vivant si l'un des essais l'est ;
    mort si les deux le disent ; indéterminé sinon. Un relevé sans second essai (rapport
    d'avant V2-117) est classé sur son seul essai."""
    first = website_class(p.get("status"), p.get("error"), p.get("error_kind"))
    retry = p.get("retry")
    if not retry:
        return first
    second = website_class(retry.get("status"), retry.get("error"), retry.get("error_kind"))
    if ALIVE in (first, second):
        return ALIVE
    if first == second == DEAD:
        return DEAD
    return UNDETERMINED


def website_alive(status: int | None, error: str | None) -> bool:
    return website_class(status, error) == ALIVE


def _probe_text(p: dict) -> str:
    def one(x):
        if x.get("error"):
            return x["error"] + (" (nom de domaine inexistant)"
                                 if x.get("error_kind") == "dns_nxdomain" else "")
        return str(x.get("status"))
    r = p.get("retry")
    return f"{p['url']} : {one(p)}" + (f" puis {one(r)}" if r else "")


def check_websites(guide: dict) -> dict:
    """Sites web, sur l'échantillon relevé (`probes`, deux essais espacés pour un site
    non vivant). Les pourcentages ne comptent QUE les MORTS ; les indéterminés sont
    listés à part (« à vérifier par l'auditeur »), sans peser sur la couleur."""
    probes = guide.get("web_probes")
    if probes is None:
        return result("websites", "Cohérence", "Sites web qui répondent", NM,
                      note="sites non relevés")
    if not probes:
        return result("websites", "Cohérence", "Sites web qui répondent", NM,
                      note="aucun site web affiché")
    classes = [(p, probe_class(p)) for p in probes]
    dead = [_probe_text(p) for p, c in classes if c == DEAD]
    unsure = [_probe_text(p) for p, c in classes if c == UNDETERMINED]
    pct = _pct(len(dead), len(probes))
    status = RED if pct > R.WEB_RED_PCT else ORANGE if pct >= R.WEB_ORANGE_PCT and dead \
        else GREEN
    return result("websites", "Cohérence", "Sites web qui répondent", status,
                  figures={"échantillon": len(probes),
                           "sites affichés": guide.get("websites_total"),
                           "morts": len(dead), "indéterminés": len(unsure),
                           "part des morts (%)": pct},
                  defects=dead, to_audit=[f"indéterminé — {u}" for u in unsure],
                  note=("mort = 404/410 ou nom de domaine inexistant, aux deux essais ; "
                        "indéterminé = refus d'automate, 5xx, délai, connexion refusée"))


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


def check_emergency(guide: dict, common: list[str] | None = None,
                    n_guides: int = 1) -> dict:
    """Numéros d'un guide, jugés AVEC les autres guides du passage (V2-117) : rouge si le
    guide n'a aucun numéro vraisemblable ; sinon vert si les guides du passage ont au
    moins un numéro en commun (`common`), orange sinon. Les numéros propres à ce guide
    (locaux) et les numéros invraisemblables vont à l'auditeur, sans peser. Exactitude
    NON vérifiée (partie B) ; aucune table de référence."""
    nums = emergency_numbers(guide)
    note = "exactitude non vérifiée (auditeur, partie B)"
    if nums is None:
        return result("emergency", "Urgences", "Numéros d'urgence", NM,
                      note="faits de secteur illisibles")
    good = [n for n in nums if number_plausible(n)]
    audit = [f"numéro invraisemblable : {n}" for n in nums if not number_plausible(n)]
    if not good:
        return result("emergency", "Urgences", "Numéros d'urgence", RED,
                      figures={"numéros": ", ".join(nums)},
                      defects=["aucun numéro d'urgence"
                               + (" vraisemblable" if nums else "")],
                      note=note, to_audit=audit)
    common = sorted(common or [])
    own = [n for n in good if n not in common]
    if own and n_guides > 1:
        audit.append("numéros propres à ce guide (locaux ? à vérifier) : " + ", ".join(own))
    figures = {"numéros": ", ".join(nums), "communs aux guides": ", ".join(common) or "—"}
    if n_guides > 1 and not common:
        return result("emergency", "Urgences", "Numéros d'urgence", ORANGE,
                      figures=figures,
                      defects=["aucun numéro commun aux guides du passage"],
                      note=note, to_audit=audit)
    return result("emergency", "Urgences", "Numéros d'urgence", GREEN, figures=figures,
                  note=note, to_audit=audit)


# ── Aéroports ────────────────────────────────────────────────────────────────

ROLE_FR = {"principal": "principal", "second": "second", "regional": "régional",
           "fallback": "repli"}


def airport_time_bound(role: str | None, principal_min: float | None) -> float | None:
    """Temps de route (min) au-delà duquel le PIPELINE n'aurait pas retenu un aéroport
    dans ce rôle — mêmes réglages, lus au même endroit (`enrich.settings`,
    `airports.select_airports`) :
      · principal : aucune borne de temps (fenêtre vide → le grand aéroport le plus
        proche, à vol d'oiseau ≤ `airport_major_radius_km`) ;
      · second : dans la fenêtre (`airport_major_window_min`) ou ≤ `airport_second_ratio`
        × temps du principal — la plus large des deux ;
      · régional : `airport_regional_max_min` ;
      · repli : aucune borne de temps (rayon seulement).
    None = pas de borne de temps."""
    from enrich.settings import settings  # noqa: PLC0415
    if role == "second":
        b = settings.airport_major_window_min
        if principal_min is not None:
            b = max(b, settings.airport_second_ratio * principal_min)
        return float(b)
    if role == "regional":
        return float(settings.airport_regional_max_min)
    return None


def _role_rank(role: str | None) -> int:
    try:
        return R.AIRPORT_ROLE_ORDER.index(role)
    except ValueError:
        return len(R.AIRPORT_ROLE_ORDER)


def check_airports(guide: dict) -> dict:
    """Aéroports retenus (V2-117) : liste (pays, rôle, temps) ; rouge si aucun ; orange
    si l'aéroport principal est dans un autre pays que le guide ; orange si un temps de
    route dépasse la borne du pipeline pour son rôle (`airport_time_bound`). Un pays
    inconnu n'est PAS « étranger » : il va à l'auditeur. Les aéroports écartés par le
    pipeline comme injoignables par la route sont rappelés (à l'auditeur)."""
    pois = guide.get("pois")
    if pois is None:
        return result("airports", "Cohérence", "Aéroports", NM, note="fiches illisibles")
    home = (guide.get("country") or "").upper()
    aps = sorted((p for p in pois if p.get("category") == "airport"),
                 key=lambda p: (_role_rank(p.get("airport_role")),
                                p.get("drive_min") if p.get("drive_min") is not None
                                else float("inf")))
    audit = [f"écarté par le pipeline, injoignable par la route : {u.get('iata')}"
             + (f" {u['name']}" if u.get("name") else "")
             + (f" (rabattu de {u['snap_m']} m)" if u.get("snap_m") is not None else "")
             for u in (guide.get("job") or {}).get("airports_unreachable") or []]
    if not aps:
        return result("airports", "Cohérence", "Aéroports", RED,
                      defects=["aucun aéroport"], to_audit=audit)
    main = aps[0]
    principal_min = next((p.get("drive_min") for p in aps
                          if p.get("airport_role") == "principal"), None)
    listed, defects = [], []
    for p in aps:
        cc = (p.get("airport_country") or "?").upper()
        role = p.get("airport_role")
        t = p.get("drive_min")
        line = (f"{p.get('airport_iata') or '—'} {p.get('name_shown') or p.get('name')} "
                f"· {cc} · {ROLE_FR.get(role, role or '—')} · "
                + (f"{t:.0f} min" if t is not None else "temps inconnu")
                + (" (ferry)" if p.get("airport_ferry") else ""))
        listed.append(line)
        if cc == "?":
            audit.append(f"pays inconnu : {line}")
        bound = airport_time_bound(role, principal_min)
        if t is not None and bound is not None and t > bound:
            defects.append(f"temps de route au-delà de la borne du pipeline "
                           f"({ROLE_FR.get(role, role)} ≤ {bound:.0f} min) : {line}")
    main_cc = (main.get("airport_country") or "?").upper()
    if home and main_cc not in ("?", home):
        defects.insert(0, f"aéroport principal dans un autre pays ({main_cc}) que le "
                          f"guide ({home}) : {listed[0]}")
    return result("airports", "Cohérence", "Aéroports", ORANGE if defects else GREEN,
                  figures={"aéroports": " ; ".join(listed)}, defects=defects,
                  to_audit=audit)


# ── Ensemble ─────────────────────────────────────────────────────────────────

SITE_CHECKS: tuple[Callable[[dict], dict], ...] = (
    check_technical, check_cost_time, check_essentials, check_reputed, check_markets,
    check_activities, check_distance, check_airports, check_phones, check_websites,
    check_names, check_place, check_languages)


def run_site_checks(guide: dict) -> list[dict]:
    """Contrôles d'UN guide (hors urgences, qui se jugent sur les trois)."""
    return [fn(guide) for fn in SITE_CHECKS]


def common_numbers(guides: list[dict]) -> list[str]:
    """Numéros vraisemblables présents dans CHAQUE guide qui en a (V2-117). PURE."""
    sets = [{n for n in nums if number_plausible(n)} for g in guides
            if (nums := emergency_numbers(g))]
    sets = [x for x in sets if x]
    return sorted(set.intersection(*sets)) if sets else []


def run_country_checks(guides: list[dict]) -> list[dict]:
    """Contrôle des urgences sur les guides du passage, ensemble (V2-117) : chaque guide
    est jugé avec les numéros communs à tous ceux qui en ont."""
    common = common_numbers(guides)
    n = len([g for g in guides if emergency_numbers(g)])
    return [check_emergency(g, common, n) for g in guides]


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
