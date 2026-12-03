/* Validation des suggestions de POI (M-04, §5.1 étape 5).

   Liste par catégorie synchronisée avec une carte Leaflet (survol liste ↔
   surbrillance carte). Pour chaque POI : Approuver / Rejeter / Modifier (nom,
   téléphone, site, description, coup de cœur). Actions groupées par catégorie,
   filtres suggérés / approuvés / rejetés. Un POI arbitré reste modifiable :
   c'est toujours le propriétaire qui décide. */

import { api } from "../api.js";
import {
  el, icon, mount, clear, t, fmtDist, toast, openModal, confirmDialog,
  loadingBlock, emptyBlock, refreshIcons,
} from "../ui.js";
import { navigate } from "../nav.js";
import { chapterMeta } from "../constants.js";
import { mountReviewPanel, recentAutoApplied } from "../components/reviews.js";

const FILTERS = [
  ["suggested", "À valider", (p) => p.status === "suggested"],
  ["kept", "Retenus", (p) => p.status === "approved" || p.status === "edited"],
  ["rejected", "Rejetés", (p) => p.status === "rejected"],
  ["all", "Tous", () => true],
];
const FILTER_KEYS = new Set(FILTERS.map((f) => f[0]));

// Jour du marché (V2-33) : le champ est À NOUS (jamais OSM), proposé quand la
// catégorie est « Marché local ». Back-office FR délibéré → libellés en dur.
// 1=lundi … 7=dimanche (ISO). Le badge du guide est TRADUIT au rendu (Intl/Babel).
const WEEKDAY_OPTIONS = [
  ["", "— aucun —"], ["1", "Lundi"], ["2", "Mardi"], ["3", "Mercredi"],
  ["4", "Jeudi"], ["5", "Vendredi"], ["6", "Samedi"], ["7", "Dimanche"],
];

// Bloc « Jour du marché » (select + précision), masquable. `get()` renvoie
// {weekday, weekday_note} prêts pour l'API ; `setVisible(on)` le montre/cache.
function marketDayField(weekday, note) {
  const sel = el("select", {}, ...WEEKDAY_OPTIONS.map(([v, l]) =>
    el("option", { value: v, selected: String(weekday || "") === v }, l)));
  const noteInput = el("input", { type: "text", value: note || "",
    placeholder: "Précision (ex. été seulement)" });
  const node = el("div", { class: "field market-day-field" },
    el("label", {}, "Jour du marché"),
    el("div", { class: "grid-2" }, sel, noteInput));
  return {
    node, select: sel, note: noteInput,
    get: () => ({
      weekday: sel.value ? parseInt(sel.value, 10) : null,
      weekday_note: noteInput.value.trim() || null,
    }),
    setVisible: (on) => { node.style.display = on ? "" : "none"; },
  };
}
const STATUS_BADGE = {
  suggested: ["badge-suggested", "À valider"],
  approved: ["badge-approved", "Approuvé"],
  edited: ["badge-edited", "Modifié"],
  rejected: ["badge-rejected", "Rejeté"],
};

export async function renderPois(view, pid, initialFilter) {
  mount(view, el("div", { class: "page" }, loadingBlock("Chargement des suggestions…")));

  let property, pois, pendingReviews, autoReviews;
  // File de validation (V2-95) : un échec de chargement ne bloque jamais l'écran.
  const reviewsOf = (state) => api.listReviews(pid, state)
    .then((r) => (Array.isArray(r) ? r : [])).catch(() => []);
  try {
    [property, pois, pendingReviews, autoReviews] = await Promise.all([
      api.getProperty(pid), api.listPois(pid), reviewsOf("pending"), reviewsOf("auto_applied")]);
  } catch (err) {
    return mount(view, el("div", { class: "page" },
      el("div", { class: "errbox" }, err.message || "Impossible de charger les suggestions.")));
  }

  // Filtre initial transmis par la navigation (V2-11 : deep-link depuis les
  // pastilles de « Mes logements »). À défaut, comportement historique :
  // « À valider » s'il reste des suggestions, sinon « Tous ».
  let filter = FILTER_KEYS.has(initialFilter)
    ? initialFilter
    : (pois.some((p) => p.status === "suggested") ? "suggested" : "all");
  const markers = new Map();
  const cardsById = new Map();
  // Actions réversibles (M-23) : POI récemment approuvé/rejeté → id → {prev, action, timer}.
  // La carte reste visible et grisée ~5 s avec un bandeau « Annuler » avant de quitter la vue.
  const justActed = new Map();
  const UNDO_MS = 5000;
  function clearJustActed() {
    for (const info of justActed.values()) clearTimeout(info.timer);
    justActed.clear();
  }

  const filterBar = el("div", { class: "filters" });
  const reviewHost = el("div", { class: "reviews-host" });
  const listCol = el("div", {});
  const mapEl = el("div", { id: "poi-map" });
  const summary = el("div", { class: "muted", style: { fontSize: "13px", marginTop: "10px" } });

  const page = el("div", { class: "page" },
    el("div", { class: "crumbs" },
      el("a", { href: "#/properties" }, "Mes logements"), icon("chevron-right", 14),
      el("a", { href: `#/properties/${pid}/editor` }, property.name), icon("chevron-right", 14),
      el("span", {}, "Suggestions")),
    el("div", { class: "row", style: { justifyContent: "space-between", alignItems: "flex-start", marginBottom: "14px" } },
      el("div", {}, el("div", { class: "eyebrow" }, "Validation des lieux"),
        el("h1", { class: "page-title", style: { margin: "2px 0 0" } }, "Suggestions à valider")),
      el("div", { class: "row", style: { gap: "8px" } },
        el("button", { class: "btn btn-primary btn-sm", onClick: () => openAddPlace() },
          icon("plus", 16), "Ajouter un lieu"),
        el("button", { class: "btn btn-sm", onClick: () => navigate(`#/properties/${pid}/editor`) },
          icon("arrow-left", 16), "Retour à l'éditeur"))),
    reviewHost,
    filterBar,
    el("div", { class: "pois-layout" },
      el("div", { class: "pois-list-col" }, listCol),
      el("div", { class: "pois-map-col" }, mapEl, summary)));
  mount(view, page);

  // ── Carte ─────────────────────────────────────────────────────────────────
  const center = property.lat != null ? [property.lat, property.lon] : [0, 0];
  const map = L.map(mapEl).setView(center, property.lat != null ? 14 : 2);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { attribution: "© OpenStreetMap" }).addTo(map);
  if (property.lat != null) {
    L.marker([property.lat, property.lon], {
      icon: L.divIcon({ className: "", html: '<div class="home-pin">🏠</div>', iconAnchor: [12, 12] }),
    }).addTo(map).bindPopup("<b>Votre logement</b>");
  }
  setTimeout(() => map.invalidateSize(), 60);

  function addMarker(p) {
    if (p.lat == null) return;
    const m = L.circleMarker([p.lat, p.lon], markerStyle(p));
    m.bindPopup(`<b>${escapeHtml(p.display_name || p.name)}</b><br>${t(p.category_name, p.category_code)}`);
    m.on("mouseover", () => highlightCard(p.id, true));
    m.on("mouseout", () => highlightCard(p.id, false));
    m.on("click", () => { const c = cardsById.get(p.id); if (c) c.scrollIntoView({ behavior: "smooth", block: "center" }); });
    m.addTo(map);
    markers.set(p.id, m);
  }
  for (const p of pois) addMarker(p);

  function markerStyle(p) {
    const dimmed = p.status === "rejected";
    return { radius: 7, weight: 2, color: "#fff", fillColor: p.map_color || "#0E5A73",
      fillOpacity: dimmed ? 0.35 : 0.95, opacity: dimmed ? 0.5 : 1 };
  }
  function highlightMarker(id, on) {
    const m = markers.get(id); if (!m) return;
    const p = pois.find((x) => x.id === id);
    m.setStyle({ radius: on ? 11 : 7, weight: on ? 3 : 2, fillColor: on ? "#0E5A73" : (p.map_color || "#0E5A73") });
    if (on) m.bringToFront();
  }
  function highlightCard(id, on) {
    const c = cardsById.get(id); if (c) c.classList.toggle("hi", on);
  }

  // ── File de validation (V2-95) ──────────────────────────────────────────────
  // Panneau « À vérifier » (visible seulement s'il y a des demandes en attente) et
  // « Retirés automatiquement » (30 derniers jours). Après une action, la liste des
  // lieux est relue depuis l'API (une fusion supprime une fiche, un retrait en
  // change le statut) — sans rechargement de page.
  const categoryName = (code) => {
    const p = pois.find((x) => x.category_code === code);
    return p ? t(p.category_name, code) : code;
  };
  async function refreshPoisAfterReview() {
    try {
      const fresh = await api.listPois(pid);
      const ids = new Set(fresh.map((p) => p.id));
      for (const [id, m] of markers) if (!ids.has(id)) { map.removeLayer(m); markers.delete(id); }
      const known = new Set(pois.map((p) => p.id));
      pois.splice(0, pois.length, ...fresh);
      for (const p of fresh) if (!known.has(p.id)) addMarker(p);
    } catch (_) { /* la liste reste celle d'avant ; la carte de demande a disparu */ }
    renderFilters(); renderList();
  }
  mountReviewPanel(reviewHost, {
    pid, pending: pendingReviews, autoApplied: recentAutoApplied(autoReviews),
    categoryName, onResolved: refreshPoisAfterReview,
  });

  // ── Filtres ───────────────────────────────────────────────────────────────
  function renderFilters() {
    clear(filterBar);
    for (const [key, label, pred] of FILTERS) {
      const n = pois.filter(pred).length;
      filterBar.append(el("button", {
        class: "chip" + (filter === key ? " on" : ""),
        onClick: () => { filter = key; clearJustActed(); renderFilters(); renderList(); },
      }, label, el("span", { class: "chip-n" }, String(n))));
    }
    refreshIcons();
  }

  // ── Liste par catégorie ───────────────────────────────────────────────────
  function renderList() {
    clear(listCol); cardsById.clear();
    const pred = FILTERS.find((f) => f[0] === filter)[2];
    // Les POI juste arbitrés restent affichés (grisés) le temps de l'annulation,
    // même si leur nouveau statut ne correspond plus au filtre courant.
    const shown = pois.filter((p) => pred(p) || justActed.has(p.id));

    // Résumé sur la carte
    const nSug = pois.filter((p) => p.status === "suggested").length;
    const nKept = pois.filter((p) => p.status === "approved" || p.status === "edited").length;
    const nRej = pois.filter((p) => p.status === "rejected").length;
    summary.textContent = `${nSug} à valider · ${nKept} retenus · ${nRej} rejetés`;

    // Mise à jour des marqueurs (opacité selon statut)
    for (const p of pois) { const m = markers.get(p.id); if (m) m.setStyle(markerStyle(p)); }

    if (!pois.length) {
      mount(listCol, emptyBlock({
        icon: "map-pin-off", title: "Aucune suggestion",
        text: "Lancez l'enrichissement depuis l'éditeur pour obtenir des suggestions de lieux autour du logement.",
        action: el("button", { class: "btn btn-primary", onClick: () => navigate(`#/properties/${pid}/editor`) }, "Aller à l'éditeur"),
      }));
      return;
    }
    if (!shown.length) {
      // État vide utile quand « À valider » est vide : orienter vers Retenus (M-23).
      if (filter === "suggested") {
        mount(listCol, emptyBlock({
          icon: "check-check", title: "Aucune suggestion en attente",
          text: `Tout est traité. Vos ${nKept} lieu(x) retenu(s) sont dans l'onglet « Retenus ».`,
          action: el("button", { class: "btn btn-primary",
            onClick: () => { filter = "kept"; clearJustActed(); renderFilters(); renderList(); } },
            "Voir les lieux retenus"),
        }));
        return;
      }
      mount(listCol, emptyBlock({ icon: "check-check", title: "Rien dans ce filtre",
        text: "Aucun lieu ne correspond à ce filtre pour le moment." }));
      return;
    }

    // Groupement par catégorie (ordre déjà trié par l'API)
    const groups = [];
    const idx = new Map();
    for (const p of shown) {
      if (!idx.has(p.category_code)) { idx.set(p.category_code, groups.length); groups.push({ code: p.category_code, items: [] }); }
      groups[idx.get(p.category_code)].items.push(p);
    }

    for (const g of groups) {
      const sample = g.items[0];
      const meta = chapterMeta(sample.chapter);
      const pendingHere = g.items.filter((p) => p.status === "suggested");
      const head = el("div", { class: "cat-head" },
        el("span", { class: "cat-ic", style: { background: sample.map_color || meta.color } }, icon(sample.category_icon || "map-pin", 15)),
        el("h3", {}, t(sample.category_name, sample.category_code)),
        el("span", { class: "cnt" }, `${g.items.length}`),
        el("span", { class: "spacer" }),
        pendingHere.length > 1
          ? el("button", { class: "btn btn-sm btn-ghost", onClick: () => approveCategory(g.code, pendingHere) },
            icon("check-check", 15), "Tout approuver")
          : null);
      const groupEl = el("div", { class: "cat-group" }, head);
      for (const p of g.items) groupEl.append(poiCard(p));
      listCol.append(groupEl);
    }
    refreshIcons();
  }

  function actedCard(p, info) {
    const label = info.action === "approve" ? "Approuvé" : "Rejeté";
    const card = el("div", {
      class: "poi-card is-acted",
      style: { borderLeftColor: p.map_color || "#0E5A73" },
    },
      el("div", { class: "acted-banner" },
        icon(info.action === "approve" ? "check" : "x", 15),
        el("span", { class: "acted-lbl" }, `${label} — ${p.display_name || p.name}`),
        el("span", { class: "spacer" }),
        el("button", { class: "btn btn-sm btn-ghost", onClick: () => undoAction(p) },
          icon("undo-2", 15), "Annuler")));
    cardsById.set(p.id, card);
    return card;
  }

  function poiCard(p) {
    const acted = justActed.get(p.id);
    if (acted) return actedCard(p, acted);
    const d = fmtDist(p);
    const [badgeCls, badgeLbl] = STATUS_BADGE[p.status] || ["", p.status];
    const card = el("div", {
      class: "poi-card" + (p.status === "rejected" ? " is-rejected" : ""),
      style: { borderLeftColor: p.map_color || "#0E5A73" },
      onMouseenter: () => highlightMarker(p.id, true),
      onMouseleave: () => highlightMarker(p.id, false),
    },
      el("div", { class: "dist" }, el("b", {}, String(d.n)), el("span", {}, d.u)),
      el("div", { class: "body" },
        el("div", { class: "row", style: { justifyContent: "space-between", gap: "8px" } },
          el("h4", {}, p.display_name || p.name),
          el("span", { class: "badge " + badgeCls }, badgeLbl)),
        p.address ? el("div", { class: "sub" }, p.address) : null,
        // V2-95 : fiche retenue dont l'objet a disparu de sa source — ses horaires
        // et contacts ne se mettent plus à jour seuls.
        (p.status === "approved" || p.status === "edited") && p.source_state === "missing"
          ? el("div", { class: "sub poi-untracked", title: "Ses horaires et contacts ne se mettent plus à jour automatiquement." },
            icon("unlink", 13), " N'est plus suivi par sa source")
          : null,
        p.cuisine ? el("div", { class: "sub" }, "🍽 " + p.cuisine) : null,
        p.description_md ? el("p", {}, p.description_md) : null,
        p.owner_comment ? el("div", { class: "fav" }, icon("heart", 14), el("span", {}, p.owner_comment)) : null,
        el("div", { class: "poi-meta" },
          p.phone ? el("a", { href: "tel:" + p.phone }, icon("phone", 13), " ", p.phone) : null,
          p.website ? el("a", { href: p.website, target: "_blank", rel: "noopener" }, icon("globe", 13), " Site") : null),
        el("div", { class: "poi-actions" },
          actionBtn(p, "approve", "Approuver", "check", "btn-ok", p.status === "approved"),
          actionBtn(p, "reject", "Rejeter", "x", "btn-danger", p.status === "rejected"),
          el("button", { class: "btn btn-sm", onClick: () => openEdit(p) }, icon("pencil-line", 15), "Modifier"))));
    cardsById.set(p.id, card);
    return card;
  }

  function actionBtn(p, action, label, ic, cls, active) {
    return el("button", {
      class: "btn btn-sm " + (active ? cls : "btn-ghost"),
      title: label, onClick: () => doAction(p, action),
    }, icon(ic, 15), label);
  }

  async function doAction(p, action) {
    try {
      const prev = p.status;
      const res = action === "approve" ? await api.approvePoi(pid, p.id) : await api.rejectPoi(pid, p.id);
      p.status = res.status;
      // Réversible : on garde la carte visible (grisée + bandeau Annuler) ~5 s.
      const existing = justActed.get(p.id);
      if (existing) clearTimeout(existing.timer);
      const timer = setTimeout(() => { justActed.delete(p.id); renderList(); }, UNDO_MS);
      justActed.set(p.id, { prev, action, timer });
      renderFilters(); renderList();
    } catch (err) { toast(err.message || "Action impossible.", "err"); }
  }

  async function undoAction(p) {
    const info = justActed.get(p.id);
    if (!info) return;
    clearTimeout(info.timer);
    justActed.delete(p.id);
    try {
      const res = await api.setPoiStatus(pid, p.id, info.prev);
      p.status = res.status;
      renderFilters(); renderList();
    } catch (err) {
      toast(err.message || "Annulation impossible.", "err");
      renderList();
    }
  }

  async function approveCategory(code, pending) {
    if (!(await confirmDialog(`Approuver les ${pending.length} suggestions restantes de cette catégorie ?`,
      { title: "Tout approuver", okLabel: "Approuver" }))) return;
    let ok = 0;
    for (const p of pending) {
      try { const res = await api.approvePoi(pid, p.id); p.status = res.status; ok++; } catch (_) {}
    }
    toast(`${ok} lieu(x) approuvé(s).`, "ok");
    renderFilters(); renderList();
  }

  // ── Catégories du seed (partagées entre Ajouter et Modifier) ───────────────
  // Jamais de liste en dur (invariant 8) : les catégories viennent de l'API
  // (poi_categories). Chargées une seule fois, réutilisées par les deux modales.
  let categoriesCache = null;
  async function ensureCategories() {
    if (!categoriesCache) categoriesCache = await api.poiCategories(pid);
    return categoriesCache;
  }
  // Sélecteur de catégorie (optgroup par chapitre), pré-sélectionné sur `selected`.
  function buildCategorySelect(selected) {
    const sel = el("select", {});
    const byChapter = new Map();
    for (const c of categoriesCache) {
      if (!byChapter.has(c.chapter)) byChapter.set(c.chapter, []);
      byChapter.get(c.chapter).push(c);
    }
    for (const [ch, list] of byChapter) {
      const og = el("optgroup", { label: chapterMeta(ch).name });
      for (const c of list) og.append(el("option", { value: c.code }, t(c.name_i18n, c.code)));
      sel.append(og);
    }
    if (selected) sel.value = selected;
    return sel;
  }

  async function openEdit(p) {
    // V2-37 volet 2 : requalifier une fiche EN DEUX CLICS (sélecteur + Enregistrer)
    // là où une requalification imposait rejet + recréation manuelle complète.
    try { await ensureCategories(); }
    catch (err) { return toast(err.message || "Catégories indisponibles.", "err"); }

    const f = (label, name, value, type = "text") => {
      const control = type === "textarea" ? el("textarea", {}) : el("input", { type });
      if (value != null) control.value = value;
      return { control, node: el("div", { class: "field" }, el("label", {}, label), control) };
    };
    // Sélecteur de catégorie (MÊME liste que la modale Ajouter), pré-rempli.
    const catSel = buildCategorySelect(p.category_code);
    const catField = el("div", { class: "field" }, el("label", {}, "Catégorie"), catSel);
    const name = f("Nom", "name", p.name);
    // Commune / localité (V2-38) : affichée sur la carte du guide quand elle diffère
    // de la commune du logement. Optionnelle ; l'édition classe « Modifié ».
    const locality = f("Commune / localité", "locality", p.locality);
    const phone = f("Téléphone", "phone", p.phone, "tel");
    const website = f("Site web", "website", p.website, "url");
    // Type de cuisine (M-16) : toujours présent (comme dans Ajouter) ; le guide ne
    // l'exploite que pour les restaurants (filtre par cuisine).
    const cuisine = f("Type de cuisine (restaurants)", "cuisine", p.cuisine);
    // Jour du marché (V2-33) : construit TOUJOURS, visible seulement si la catégorie
    // CHOISIE est « Marché local » (réagit au sélecteur, comme dans Ajouter).
    const marketDay = marketDayField(p.weekday, p.weekday_note);
    const desc = f("Description", "description_md", p.description_md, "textarea");
    const fav = f("Coup de cœur (commentaire personnel)", "owner_comment", p.owner_comment, "textarea");
    const save = el("button", { class: "btn btn-primary" }, "Enregistrer");
    const modal = openModal({
      title: "Modifier le lieu", size: "lg",
      body: el("form", { onSubmit: (e) => e.preventDefault() },
        catField, name.node, locality.node,
        el("div", { class: "grid-2" }, phone.node, website.node),
        cuisine.node, marketDay.node,
        desc.node, fav.node,
        el("div", { class: "notice notice-info" }, icon("info", 18),
          el("div", {}, "Enregistrer classe ce lieu comme « Modifié » : il sera retenu dans le guide."))),
      footer: [el("button", { class: "btn btn-ghost", type: "button", onClick: () => modal.close() }, "Annuler"), save],
    });
    // Le « Jour du marché » réagit au sélecteur (visible ⇔ catégorie « Marché local »).
    const syncMarketDay = () => marketDay.setVisible(catSel.value === "market");
    catSel.addEventListener("change", syncMarketDay);
    syncMarketDay();

    save.addEventListener("click", async () => {
      save.disabled = true; save.textContent = "Enregistrement…";
      try {
        const body = {
          category_code: catSel.value,
          name: name.control.value.trim(),
          locality: locality.control.value.trim() || null,
          phone: phone.control.value.trim() || null,
          website: website.control.value.trim() || null,
          cuisine: cuisine.control.value.trim().toLowerCase() || null,
          description_md: desc.control.value.trim() || null,
          owner_comment: fav.control.value.trim() || null,
        };
        // Jour du marché : envoyé SEULEMENT si la catégorie EST « Marché local ». En
        // quittant market, weekday/weekday_note restent STOCKÉS mais inertes (non
        // effacés — seul le rendu market les affiche) : on ne les envoie pas, et
        // l'édition ne les touche pas (edit_poi ignore les champs absents).
        if (catSel.value === "market") Object.assign(body, marketDay.get());
        const res = await api.editPoi(pid, p.id, body);
        Object.assign(p, body, { status: res.status, category_code: catSel.value });
        modal.close();
        toast("Lieu modifié.", "ok");
        renderFilters(); renderList();
      } catch (err) {
        toast(err.message || "Modification impossible.", "err");
        save.disabled = false; save.textContent = "Enregistrer";
      }
    });
  }

  // ── Ajout manuel d'un lieu (M-22) ──────────────────────────────────────────

  async function openAddPlace() {
    try { await ensureCategories(); }
    catch (err) { return toast(err.message || "Catégories indisponibles.", "err"); }

    const f = (label, value, type = "text") => {
      const control = type === "textarea" ? el("textarea", {}) : el("input", { type });
      if (value != null) control.value = value;
      return { control, node: el("div", { class: "field" }, el("label", {}, label), control) };
    };

    // Sélecteur de catégorie (MÊME liste que la modale Modifier — helper partagé).
    const catSel = buildCategorySelect(null);
    const catField = el("div", { class: "field" }, el("label", {}, "Catégorie"), catSel);

    const name = f("Nom du lieu");
    const address = f("Adresse");
    // Commune / localité (V2-38) : pré-remplie depuis le géocodeur s'il connaît la
    // ville ; affichée sur la carte du guide quand elle diffère de la commune du logement.
    const locality = f("Commune / localité");
    const phone = f("Téléphone", null, "tel");
    const website = f("Site web", null, "url");
    const cuisine = f("Type de cuisine (restaurants)");
    // Jour du marché (V2-33) : visible seulement quand la catégorie est « Marché local ».
    const marketDay = marketDayField(null, null);
    const comment = f("Coup de cœur (commentaire personnel)", null, "textarea");

    // Recherche Nominatim (debounce) → candidats cliquables
    const searchInput = el("input", { type: "search", placeholder: "Rechercher un lieu (ex. El Meson de la Costa Torrevieja)…" });
    const results = el("div", { class: "poi-search-results" });
    const manualBtn = el("button", { class: "btn btn-sm btn-ghost", type: "button" },
      icon("pencil-line", 15), "Saisie manuelle");

    const mapEl2 = el("div", { id: "addpoi-map" });
    const coordLine = el("div", { class: "muted", style: { fontSize: "12.5px", marginTop: "6px" } });
    const add = el("button", { class: "btn btn-primary" }, "Ajouter au guide");

    const modal = openModal({
      title: "Ajouter un lieu", size: "lg",
      body: el("form", { onSubmit: (e) => e.preventDefault() },
        el("div", { class: "field" }, el("label", {}, "Recherche"),
          el("div", { class: "row", style: { gap: "8px" } }, searchInput, manualBtn)),
        results,
        el("hr", { class: "soft" }),
        catField, name.node,
        el("div", { class: "grid-2" }, phone.node, website.node),
        address.node, locality.node, cuisine.node, marketDay.node, comment.node,
        el("label", { class: "muted", style: { fontSize: "12.5px" } },
          "Position (faites glisser le marqueur ou cliquez sur la carte)"),
        mapEl2, coordLine),
      footer: [el("button", { class: "btn btn-ghost", type: "button", onClick: () => modal.close() }, "Annuler"), add],
    });

    // Le « Jour du marché » n'apparaît que pour la catégorie « Marché local ».
    const syncMarketDay = () => marketDay.setVisible(catSel.value === "market");
    catSel.addEventListener("change", syncMarketDay);
    syncMarketDay();

    // Mini-carte avec marqueur ajustable (repli sur une vue large si logement non placé)
    let lat = property.lat != null ? property.lat : 0;
    let lon = property.lon != null ? property.lon : 0;
    const amap = L.map(mapEl2).setView([lat, lon], property.lat != null ? 15 : 2);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { attribution: "© OpenStreetMap" }).addTo(amap);
    const marker = L.marker([lat, lon], { draggable: true }).addTo(amap);
    const showCoords = () => { coordLine.textContent = `Latitude ${lat.toFixed(6)}, longitude ${lon.toFixed(6)}`; };
    showCoords();
    marker.on("dragend", () => { const p = marker.getLatLng(); lat = p.lat; lon = p.lng; showCoords(); });
    amap.on("click", (e) => { lat = e.latlng.lat; lon = e.latlng.lng; marker.setLatLng(e.latlng); showCoords(); });
    setTimeout(() => amap.invalidateSize(), 80);

    function fillFrom(c) {
      if (c.category_code) { catSel.value = c.category_code; syncMarketDay(); }
      name.control.value = c.name || "";
      address.control.value = c.address || "";
      locality.control.value = c.locality || "";   // V2-38 : ville devinée par Nominatim
      phone.control.value = c.phone || "";
      website.control.value = c.website || "";
      if (c.lat != null && c.lon != null) {
        lat = c.lat; lon = c.lon;
        marker.setLatLng([lat, lon]); amap.setView([lat, lon], 16); showCoords();
      }
      clear(results);
      name.control.focus();
    }

    let timer;
    searchInput.addEventListener("input", () => {
      clearTimeout(timer);
      const q = searchInput.value.trim();
      if (q.length < 2) { clear(results); return; }
      timer = setTimeout(async () => {
        results.textContent = "Recherche…";
        try {
          const cands = await api.searchPois(pid, q);
          clear(results);
          if (!cands.length) { results.append(el("div", { class: "muted", style: { padding: "6px 2px" } }, "Aucun résultat — utilisez « Saisie manuelle ».")); return; }
          for (const c of cands) {
            results.append(el("button", { class: "poi-cand", type: "button", onClick: () => fillFrom(c) },
              el("b", {}, c.name || "(sans nom)"),
              c.address ? el("span", {}, c.address) : null));
          }
        } catch (err) { results.textContent = err.message || "Recherche impossible."; }
      }, 400);
    });
    manualBtn.addEventListener("click", () => { clear(results); name.control.focus(); });

    add.addEventListener("click", async () => {
      const nm = name.control.value.trim();
      if (!nm) return toast("Donnez un nom au lieu.", "err");
      add.disabled = true; add.textContent = "Ajout…";
      try {
        const created = await api.createPoi(pid, {
          category_code: catSel.value, name: nm,
          lat, lon,
          address: address.control.value.trim() || null,
          locality: locality.control.value.trim() || null,
          phone: phone.control.value.trim() || null,
          website: website.control.value.trim() || null,
          cuisine: cuisine.control.value.trim().toLowerCase() || null,
          owner_comment: comment.control.value.trim() || null,
          ...(catSel.value === "market" ? marketDay.get()
            : { weekday: null, weekday_note: null }),
        });
        pois.push(created);
        addMarker(created);
        modal.close();
        toast("Lieu ajouté au guide.", "ok");
        filter = "kept"; clearJustActed();
        renderFilters(); renderList();
      } catch (err) {
        toast(err.message || "Ajout impossible.", "err");
        add.disabled = false; add.textContent = "Ajouter au guide";
      }
    });
  }

  renderFilters();
  renderList();
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
