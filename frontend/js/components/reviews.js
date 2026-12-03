/* File de validation des lieux (V2-95) — panneau « À vérifier » et section
   « Retirés automatiquement » de la vue des lieux (`views/pois.js`).

   Le moteur de nuit (enrich/reviews.py) pose des questions au propriétaire quand un
   lieu a disparu de sa source, a fermé, a changé de nature, ne correspond plus à nos
   critères, ou figure deux fois. Ici, une carte par question :
     - le constat en clair (jamais de jargon : ni « source_state », ni « OSM ») ;
     - l'avis du juge EN MOTS (jamais un pourcentage), sa raison, sa source ;
     - les boutons = EXACTEMENT les actions permises renvoyées par le serveur
       (`can_accept`, `can_dismiss`, `can_merge`, `can_undo`) — le front ne décide rien.

   Back-office en français délibéré (hors inventaire i18n voyageur). Chaque libellé
   visible a son entrée dans `help/index.js` (invariant 19). */

import { api } from "../api.js";
import { el, icon, clear, refreshIcons } from "../ui.js";

// ── Fonctions pures (testées par le harnais) ─────────────────────────────────

const pluralDays = (n) => `${n} jour${n > 1 ? "s" : ""}`;

/** Le constat en clair, selon le motif. Le remplaçant présent comme fiche NON
 *  retenue l'emporte sur le motif (c'est lui qui appelle une action : fusionner). */
export function reviewFinding(rv) {
  const rep = rv.replacement_poi;
  if (rep && rep.relation === "unretained") {
    return rep.status === "suggested"
      ? "Ce lieu existe désormais sous une autre fiche, encore à valider."
      : "Ce lieu existe désormais sous une autre fiche, que vous aviez écartée.";
  }
  switch (rv.reason) {
    case "missing":
      return rv.days_since != null && rv.days_since > 0
        ? `Ce lieu n'apparaît plus dans sa source depuis ${pluralDays(rv.days_since)}.`
        : "Ce lieu n'apparaît plus dans sa source.";
    case "closed": return "Sa source indique que ce lieu est fermé.";
    case "requalified": return "Ce lieu a changé de nature dans sa source.";
    case "criteria": return "Ce lieu ne correspond plus à nos critères.";
    case "duplicate": return "Ce lieu figure deux fois dans votre guide.";
    default: return "Ce lieu demande votre attention.";
  }
}

// La règle qui écarte une fiche « criteria » (backend : overpass.category_mismatch,
// exposée par l'API en `criteria_rule`), en clair. Une règle absente d'ici n'ajoute RIEN
// (`specific_rule` est trop générale pour une phrase utile ; une règle future aussi).
export const CRITERIA_RULE_TEXT = {
  airport_not_public: "Ce n'est pas un aéroport ouvert au public.",
  // V2-96 : un aéroport est retenu s'il a des vols réguliers (source OurAirports).
  // V2-96c : « ou presque pas » — Sion a quelques vols saisonniers vers Majorque ; la
  // source dit « pas de lignes régulières », pas « aucun avion de ligne ».
  airport_no_scheduled: "Cet aéroport n'a pas, ou presque pas, de vols réguliers.",
  no_category_tag: "Sa source ne le classe plus dans cette catégorie.",
  disqualified: "Sa source le décrit comme un autre type de lieu.",
  // V2-98 : fiches `amenity=marketplace` que seul leur NOM trahit (liste unique côté
  // serveur : enrich/content_rules.MARKET_NAME_WORDS).
  market_name_stall: "Son nom désigne un étal d'un marché, pas le marché lui-même.",
  market_name_shop: "Son nom désigne une supérette ou un commerce, pas un marché.",
};

/** La raison en clair d'une demande « criteria », ou null. */
export function criteriaReason(rv) {
  if (!rv || rv.reason !== "criteria" || !rv.criteria_rule) return null;
  return Object.hasOwn(CRITERIA_RULE_TEXT, rv.criteria_rule)
    ? CRITERIA_RULE_TEXT[rv.criteria_rule] : null;
}

// En dessous de cette confiance, l'avis du juge se dit « Incertain » (choix V2-95 :
// au-dessus, le sens du verdict est lisible ; en dessous, il ne l'est pas).
export const JUDGE_UNCERTAIN_BELOW = 0.6;

/** L'avis du juge en mots, ou null s'il n'a pas été consulté. */
export function judgeOpinion(judge) {
  if (!judge || !judge.verdict) return null;
  if (judge.confidence == null || judge.confidence < JUDGE_UNCERTAIN_BELOW) return "Incertain";
  return judge.verdict === "keep" ? "Probablement toujours ouvert" : "Probablement fermé";
}

/** URL http(s) seulement — tout le reste (javascript:, data:, relative) n'est pas un lien. */
export function safeHttpUrl(u) {
  if (typeof u !== "string") return null;
  try {
    const url = new URL(u);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch { return null; }
}

const REASON_SHORT = {
  missing: "Disparu de sa source", closed: "Fermé selon sa source",
  requalified: "Changé de nature", criteria: "Hors de nos critères",
  duplicate: "En double dans le guide",
};
export const reasonShort = (r) => REASON_SHORT[r] || "Autre motif";

const DATE_FMT = new Intl.DateTimeFormat("fr-FR", { day: "numeric", month: "long", year: "numeric" });
export function fmtDate(iso) {
  const d = iso ? new Date(iso) : null;
  return d && !isNaN(d) ? DATE_FMT.format(d) : "";
}

const STATUS_WORD = { suggested: "à valider", rejected: "écartée", approved: "dans le guide",
  edited: "dans le guide" };

// ── Panneau ──────────────────────────────────────────────────────────────────

/** Monte le panneau dans `host`. `pending` / `autoApplied` : listes de l'API.
 *  `categoryName(code)` → libellé de catégorie. `onResolved(rv, action)` est appelé
 *  après chaque action réussie (l'écran recharge la liste des lieux). Renvoie
 *  `{ count() }` (demandes encore en attente). */
export function mountReviewPanel(host, { pid, pending, autoApplied, categoryName, onResolved }) {
  const open = [...pending];
  const recent = [...autoApplied];

  function render() {
    clear(host);
    if (open.length) host.append(pendingPanel());
    if (recent.length) host.append(autoPanel());
    refreshIcons();
  }

  function pendingPanel() {
    const list = el("div", { class: "review-list" });
    for (const rv of open) list.append(pendingCard(rv));
    return el("section", { class: "review-panel", "aria-label": "Lieux à vérifier" },
      el("div", { class: "review-head" },
        icon("circle-help", 18),
        el("h2", {}, "À vérifier"),
        el("span", { class: "review-count", dataset: { count: String(open.length) } },
          String(open.length))),
      el("p", { class: "review-intro" },
        "Holaguia revérifie vos lieux chaque semaine. Ceux-ci ont changé : dites-nous quoi en faire."),
      // V2-95b : une seule fois, en tête du panneau (vaut pour chaque carte).
      el("p", { class: "review-keep" },
        "Ce lieu reste affiché dans votre guide tant que vous n'avez pas répondu."),
      list);
  }

  function pendingCard(rv) {
    const err = el("div", { class: "review-err", role: "alert", hidden: true });
    const buttons = [];
    const act = (label, ic, cls, fn, action) => {
      const b = el("button", { class: "btn btn-sm " + cls, type: "button",
        dataset: { action }, onClick: () => run(rv, card, err, buttons, fn, action) },
      icon(ic, 15), label);
      buttons.push(b);
      return b;
    };
    const opinion = judgeOpinion(rv.judge);
    const src = rv.judge ? safeHttpUrl(rv.judge.evidence_url) : null;
    const rep = rv.replacement_poi;
    const why = criteriaReason(rv);
    const card = el("article", { class: "review-card", dataset: { reviewId: String(rv.id), reason: rv.reason } },
      el("div", { class: "review-title" },
        el("h4", {}, rv.poi_name || "Lieu"),
        el("span", { class: "review-cat" }, categoryName(rv.category_code))),
      el("p", { class: "review-finding" }, reviewFinding(rv)),
      why ? el("p", { class: "review-why" }, why) : null,
      rep ? el("p", { class: "review-rep" }, "Autre fiche : « ", el("b", {}, rep.name || "sans nom"),
        " » (" + (STATUS_WORD[rep.status] || rep.status) + ")") : null,
      opinion ? el("div", { class: "review-judge" },
        el("span", { class: "review-opinion" }, "Notre vérification : ", el("b", {}, opinion)),
        rv.judge.reason ? el("span", { class: "review-reason" }, rv.judge.reason) : null,
        src ? el("a", { class: "review-src", href: src, target: "_blank",
          rel: "noopener noreferrer" }, icon("external-link", 13), " Voir la source") : null) : null,
      rv.replacement_has_human_fields && !rv.can_merge && rep && rep.relation === "unretained"
        ? el("p", { class: "review-note" },
          "L'autre fiche contient des informations que vous avez saisies : reportez-les à la main si besoin.")
        : null,
      err,
      el("div", { class: "review-actions" },
        rv.can_merge ? act("Fusionner les deux fiches", "merge", "btn-primary", api.mergeReview, "merge") : null,
        rv.can_accept ? act("Retirer du guide", "x", "btn-danger", api.acceptReview, "accept") : null,
        rv.can_dismiss ? act("Garder", "check", "btn-ghost", api.dismissReview, "dismiss") : null));
    return card;
  }

  function autoPanel() {
    const list = el("div", { class: "review-list" });
    for (const rv of recent) {
      const err = el("div", { class: "review-err", role: "alert", hidden: true });
      const buttons = [];
      const card = el("article", { class: "review-card review-card-auto", dataset: { reviewId: String(rv.id) } },
        el("div", { class: "review-title" },
          el("h4", {}, rv.poi_name || "Lieu"),
          el("span", { class: "review-cat" }, categoryName(rv.category_code))),
        el("p", { class: "review-finding" }, reasonShort(rv.reason),
          rv.resolved_at ? " · retiré le " + fmtDate(rv.resolved_at) : ""),
        err);
      if (rv.can_undo) {
        const b = el("button", { class: "btn btn-sm", type: "button", dataset: { action: "undo" },
          onClick: () => run(rv, card, err, buttons, api.undoReview, "undo") },
        icon("undo-2", 15), "Rétablir");
        buttons.push(b);
        card.append(el("div", { class: "review-actions" }, b));
      }
      list.append(card);
    }
    return el("section", { class: "review-panel review-panel-auto", "aria-label": "Lieux retirés automatiquement" },
      el("div", { class: "review-head" }, icon("history", 18), el("h2", {}, "Retirés automatiquement")),
      el("p", { class: "review-intro" }, "Ces 30 derniers jours. Un clic les remet dans votre guide."),
      list);
  }

  async function run(rv, card, err, buttons, fn, action) {
    for (const b of buttons) b.disabled = true;
    err.hidden = true;
    try {
      await fn(pid, rv.id);
    } catch (e) {
      err.textContent = (e && e.message) || "Action impossible pour le moment.";
      err.hidden = false;
      for (const b of buttons) b.disabled = false;
      return;
    }
    const from = action === "undo" ? recent : open;
    const i = from.indexOf(rv);
    if (i >= 0) from.splice(i, 1);
    render();
    if (onResolved) await onResolved(rv, action);
  }

  render();
  return { count: () => open.length };
}

/** Demandes retirées automatiquement depuis moins de `days` jours. */
export function recentAutoApplied(list, days = 30, now = Date.now()) {
  const limit = now - days * 86400000;
  return (list || []).filter((r) => r.state === "auto_applied"
    && r.resolved_at && new Date(r.resolved_at).getTime() >= limit);
}
