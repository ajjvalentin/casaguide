/* Guide voyageur — enrichissement progressif de la page rendue côté serveur
   (M-08). Le contenu (sections, POI, area_facts, contacts) est déjà dans le
   HTML ; ce module ajoute l'interactif : carte Leaflet, filtres par chapitre
   synchronisés liste/carte, visionneuse photo, secrets (wifi/boîte à clés) +
   QR de connexion, et l'enregistrement du service worker (hors-ligne / PWA).

   Aucune dépendance lourde : Leaflet est fourni par la page, le QR est généré
   localement (qr.js). Tout échoue proprement — sans JS, la page reste lisible. */

import { qrCanvas, wifiPayload } from "./qr.js";
import { initSearch } from "./search.js";

// Préfixe d'API — UNE SEULE source de vérité (V2-23c volet 1bis). Le SSR le pose
// en `data-api-base` : `/g/{guide_token}` (maison), `/b/{stay_token}` (séjour),
// `/v/{showcase_token}` (vitrine). Tous les appels (secrets, demandes, médias) en
// dérivent → sur un lien de séjour, le `guide_token` éternel ne transite JAMAIS
// par le DOM. Repli robuste : `/g/{data-token ou segment d'URL}` (anciens rendus).
const apiBase = document.body.dataset.apiBase
  || `/g/${document.body.dataset.token || location.pathname.split("/")[2] || ""}`;
let GUIDE = { property: {}, pois: [] };
try { GUIDE = JSON.parse(document.getElementById("guide-data")?.textContent || "{}"); }
catch (_) { /* données de carte absentes : la page reste utilisable */ }

/* Distance « voyageur » (V2-24) : le mode préféré de la catégorie (travel_mode)
   prime sur l'auto — 'driving' toujours voiture, 'walking' à pied tant que
   raisonnable, sinon à pied si ≤ WALK_AUTO_MAX (20 min, V2-85) puis voiture. */
const WALK_MODE_MAX = 45;
// V2-85 — seuil de plausibilité piétonne (mode auto) : au-delà, la voiture. MÊME valeur que
// `guide_page._WALK_AUTO_MAX` (SSR) et l'autre fmtDist du front — alignés par test.
const WALK_AUTO_MAX = 20;
// Temps voiture : calculé, sinon ESTIMÉ depuis la distance (40 km/h, comme le pipeline) —
// jamais un repli sur un long temps de marche quand la voiture met le lieu à portée.
function driveOrEstimate(p) {
  if (p.drive_min != null) return p.drive_min;
  const d = p.dist_drive_m || p.dist_walk_m;
  return d ? Math.max(1, Math.round(d / 1000 / 40 * 60)) : null;
}
function fmtDist(p) {
  const mode = p.travel_mode;
  const drive = driveOrEstimate(p);
  // V2-112 : aéroport joignable seulement par ferry — le temps comprend une traversée.
  if (p.ferry === true && drive != null) return `${drive} min, traversée en ferry comprise`;
  if (mode === "driving" && drive != null) return `${drive} min en voiture`;
  if (mode === "walking" && p.walk_min != null && (drive == null || p.walk_min <= WALK_MODE_MAX))
    return `${p.walk_min} min à pied`;
  if (p.walk_min != null && p.walk_min <= WALK_AUTO_MAX) return `${p.walk_min} min à pied`;
  if (drive != null) return `${drive} min en voiture`;
  if (p.walk_min != null) return `${p.walk_min} min à pied`;
  return "";
}
function tel(raw) { return (String(raw).trim().startsWith("+") ? "+" : "") + String(raw).replace(/\D/g, ""); }

/* Jour du marché localisé (V2-33) : MÊME source (CLDR) que le SSR (Babel) via
   Intl.DateTimeFormat — aucune clé i18n, 7 langues gratuites, badge aligné sur le
   serveur. Pivot 2024-01-01 = lundi ; jour n (1..7 ISO) = pivot + (n-1). */
const GUIDE_LOCALE = document.documentElement.lang || document.body.dataset.lang || "fr";
function weekdayLabel(n) {
  const w = Number(n);
  if (!Number.isInteger(w) || w < 1 || w > 7) return "";
  const d = new Date(2024, 0, 1 + (w - 1));
  try { return new Intl.DateTimeFormat(GUIDE_LOCALE, { weekday: "long" }).format(d); }
  catch (_) { return new Intl.DateTimeFormat("en", { weekday: "long" }).format(d); }
}

// ── Carte Leaflet ────────────────────────────────────────────────────────────
// UNE SEULE instance de carte (window._guideMap), la plus robuste avec Leaflet :
// la carte vit toujours à la même place DOM (en tête de l'onglet « Autour », sous
// les onglets, avant la liste). Le mode filtré (V2-12e) ne déplace ni ne recrée
// rien — il masque simplement la grille au-dessus (CSS) et recadre les marqueurs.
// Marqueurs POI conservés à plat (`_allMarkers`, tagués `_catCode`/`_chapter`) pour
// filtrer par catégorie (mode filtré) ou par chapitre (puces) sans les recréer.
let allMarkers = [];      // marqueurs POI (jamais le logement)
let allBounds = null;     // cadrage complet (logement + tous les marqueurs, référence)
let nearBounds = null;    // cadrage « le proche d'abord » (V2-73b) : logement + marqueurs utiles

// Rayon utile de CADRAGE de la carte « Autour » (V2-73b, principe V2-63 des urgences) :
// on cadre sur le PROCHE, pas la province — un lieu lointain (plage à 20 km, marché de la
// sous-préfecture) reste POSÉ sur la carte mais ne commande pas la vue initiale (sinon la
// carte de Bégadan s'ouvrait sur tout le Médoc). Repli sur le plus proche si rien dans le
// rayon (zone rurale/alpine). La tuile d'une catégorie/activité recadre, elle, sur SON
// sous-ensemble (`fitFiltered`) — c'est là qu'on va voir le lieu lointain choisi.
const AROUND_FIT_RADIUS_M = 12000;

function haversineM(lat1, lon1, lat2, lon2) {
  const R = 6371000, toRad = (x) => (x * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1), dLon = toRad(lon2 - lon1);
  const a = Math.sin(dLat / 2) ** 2
    + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(a));
}

// Cadrage « le proche d'abord » : logement + marqueurs dans le rayon utile ; si aucun
// n'y est, repli sur le plus proche (jamais un cadrage vide). Les lointains restent
// affichés (ce sont des marqueurs à part entière), ils ne pèsent que sur les BORNES.
function computeNearBounds(P, markers) {
  if (!P || P.lat == null || P.lon == null) return null;
  const near = [[P.lat, P.lon]];
  let best = null, bd = Infinity;
  for (const m of markers) {
    const ll = m.getLatLng();
    const d = haversineM(P.lat, P.lon, ll.lat, ll.lng);
    if (d <= AROUND_FIT_RADIUS_M) near.push([ll.lat, ll.lng]);
    if (d < bd) { bd = d; best = [ll.lat, ll.lng]; }
  }
  if (near.length === 1 && best) near.push(best);   // rien dans le rayon → le plus proche
  return near;
}

// Cadrage de la carte « Autour » (V2-73b) : le proche d'abord (guide voyageur ET
// propriétaire), le logement TOUJOURS dans le cadre (héritage V2-54 : on ne dérive
// jamais vers l'arrière-pays). Un seul point (aucun marqueur) → vue centrée zoom 13.
function fitNear(map) {
  const P = GUIDE.property || {};
  if (!map || P.lat == null || P.lon == null) return;
  if (nearBounds && nearBounds.length > 1) {
    map.fitBounds(nearBounds, { padding: [30, 30], maxZoom: 15 });
  } else {
    map.setView([P.lat, P.lon], 13);
  }
}

// Marqueur POI partagé par les cartes « Autour » et « Urgences » (V2-61) : pastille
// à la COULEUR de la catégorie (map_color, = pastille de la carte) + popup (nom,
// catégorie, distance, jour de marché, téléphone, itinéraire). Ne l'ajoute PAS à une
// carte (l'appelant décide) ; tague catégorie/chapitre pour le filtrage « Autour ».
function makePoiMarker(p) {
  const m = L.circleMarker([p.lat, p.lon], {
    radius: 7, weight: 2, color: "#fff", fillColor: p.color || "#0E5A73", fillOpacity: 0.95,
  });
  const dist = fmtDist(p);
  let html = `<b>${escapeHtml(p.name)}</b><br>${escapeHtml(p.category || "")}`;
  if (dist) html += ` · ${dist}`;
  // Jour du marché (V2-33) : badge localisé dans la popup, aligné sur le SSR.
  if (p.category_code === "market" && p.weekday) {
    const day = weekdayLabel(p.weekday);
    const note = (p.weekday_note || "").trim();
    if (day) html += `<br>📅 <b>${escapeHtml(day)}</b>${note ? " · " + escapeHtml(note) : ""}`;
  }
  if (p.phone) html += `<br>📞 <a href="tel:${tel(p.phone)}">${escapeHtml(p.phone)}</a>`;
  // V2-86 : le site, comme dans la fiche (même libellé, langue du guide, nouvel onglet) —
  // on consulte le site avant d'appeler. Rien sans URL http(s) : jamais de lien mort.
  if (p.website && /^https?:\/\//i.test(p.website))
    html += `<br>🔗 <a href="${escapeHtml(p.website)}" target="_blank" rel="noopener nofollow">${escapeHtml(WEBSITE_LABEL)}</a>`;
  // V2-74b : commerce de village à position APPROXIMATIVE (adresse non résoluble → replié au
  // centre de la commune) → mention en popup + cercle d'approximation (réutilise V2-73f).
  if (p.approx) html += `<br><span class="approx-note">${escapeHtml(ACT_APPROX_LABEL)}</span>`;
  html += `<br><a href="https://www.google.com/maps/dir/?api=1&destination=${p.lat},${p.lon}" target="_blank" rel="noopener">Itinéraire ↗</a>`;
  m.bindPopup(html);
  if (p.approx) {
    const circle = L.circle([p.lat, p.lon], {
      radius: ACT_APPROX_RADIUS_M, className: "act-approx",
      color: p.color || ACT_COLOR, weight: 1, opacity: 0.5,
      fillColor: p.color || ACT_COLOR, fillOpacity: 0.12,
    });
    circle.bindPopup(html);
    m._circle = circle;               // affiché/masqué avec le marqueur (syncMarkers, V2-73f)
  }
  m._catCode = p.category_code || "";
  m._chapter = p.chapter || "";
  return m;
}

// Domaine lisible d'une URL (popup d'activité) : « medoc-tourisme.com » plutôt que
// l'URL brute. Repli sur la flèche seule si l'URL est illisible.
function linkDomain(url) {
  try { return new URL(url).hostname.replace(/^www\./, ""); } catch (_) { return ""; }
}

// Activités : cercle d'APPROXIMATION (V2-73f). Une plage/un spot n'est pas SUR une rue,
// il est au bout — le géocodage d'adresse tombe à ~1 km (surf du Gurp placé dans les dunes).
// On SITUE (cercle diffus, convention iOS : remplissage translucide + bord léger, couleur de
// la famille) au lieu de promettre un point précis qu'on n'a pas. Rayon configurable.
const ACT_COLOR = "#AD1457";                 // = couleur de famille ACT (SSR _CHAPTER_COLORS)
const ACT_APPROX_RADIUS_M = 1000;
// Libellés servis par le SSR dans la langue du guide (7 langues) ; replis FR assumés
// (défense contre un rendu ancien en cache, cf. V2-39).
const ACT_APPROX_LABEL = (document.body && document.body.dataset.approxLabel)
  || "Position approximative";
const ACT_IN_GUIDE_LABEL = (document.body && document.body.dataset.inGuideLabel)
  || "Voir dans le guide";
// V2-86 : libellé « Site web » des fiches, servi par le SSR dans la langue du guide.
const WEBSITE_LABEL = (document.body && document.body.dataset.websiteLabel) || "Site web";

// Marqueur d'ACTIVITÉ (V2-73/f/g) : DISTINCT des pastilles rondes de commerce — épingle
// boussole à la couleur de la famille. Position APPROCHÉE (géocodage) → cercle d'approximation
// (V2-73f) + mention « position approximative ». Position EXACTE (POI moissonné apparié, V2-73g,
// `a.exact`) → épingle SEULE (pas de cercle : on connaît le point) + lien « voir dans le guide »
// vers la fiche du POI (`a.poi_cat`). Le cercle éventuel est attaché à `m._circle` (affiché/
// masqué avec le marqueur) ; le CENTRE seul compte pour le cadrage (le cercle n'élargit rien).
function makeActivityMarker(a) {
  const m = L.marker([a.lat, a.lon], {
    icon: L.divIcon({ className: "", iconAnchor: [13, 13], html: '<div class="act-pin">🧭</div>' }),
    keyboard: false,
  });
  const circle = a.exact ? null : L.circle([a.lat, a.lon], {
    radius: ACT_APPROX_RADIUS_M, className: "act-approx",
    color: ACT_COLOR, weight: 1, opacity: 0.5, fillColor: ACT_COLOR, fillOpacity: 0.12,
  });
  let html = `<b>${escapeHtml(a.name || "")}</b>`;
  const detail = [a.where, a.season].filter(Boolean).join(" · ");
  if (detail) html += `<br>${escapeHtml(detail)}`;
  if (!a.exact) html += `<br><span class="approx-note">${escapeHtml(ACT_APPROX_LABEL)}</span>`;
  if (a.poi_cat) {
    html += `<br><a href="#${escapeHtml(TAB_HASH.around)}/${encodeURIComponent(a.poi_cat)}">`
      + `${escapeHtml(ACT_IN_GUIDE_LABEL)}</a>`;
  }
  if (a.source_url && /^https?:\/\//i.test(a.source_url)) {
    const dom = linkDomain(a.source_url);
    html += `<br><a href="${escapeHtml(a.source_url)}" target="_blank" rel="noopener nofollow">${escapeHtml(dom || "↗")}</a>`;
  }
  m.bindPopup(html);
  if (circle) { circle.bindPopup(html); m._circle = circle; }  // taper cercle/épingle = même popup
  m._catCode = "activities";
  m._chapter = "ACT";
  return m;
}

function initMap() {
  const mapEl = document.getElementById("map");
  const P = GUIDE.property || {};
  if (!mapEl || !window.L || P.lat == null || P.lon == null) return;

  const map = L.map(mapEl, { scrollWheelZoom: false }).setView([P.lat, P.lon], 14);
  // Tuile transparente en cas d'échec (hors-ligne, hors zone pré-chargée) : la
  // carte reste sobre au lieu d'afficher des vignettes cassées (M-10).
  const TRANSPARENT_TILE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
  const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    { attribution: "© OpenStreetMap", maxZoom: 19, errorTileUrl: TRANSPARENT_TILE });
  // Hors-ligne : si des tuiles manquent (au-delà de la zone pré-chargée), afficher
  // un message discret. Se retire au retour en ligne.
  tiles.on("tileerror", () => { if (!navigator.onLine) showMapOffline(mapEl); });
  tiles.addTo(map);
  // Guide voyageur (V2-54) : marqueur NEUTRE (point d'intérêt 📍) au lieu du 🏠
  // « votre logement » — le vacancier n'est pas encore sur place, la carte est
  // centrée sur l'adresse visée. Repli 🏠 pour un guide propriétaire normal.
  const guestGuide = document.body.dataset.guestGuide === "1";
  const homeMarker = L.marker([P.lat, P.lon], {
    icon: L.divIcon({ className: "", iconAnchor: [13, 13],
      html: `<div class="home-pin">${guestGuide ? "📍" : "🏠"}</div>` }),
    keyboard: false,
  }).addTo(map);
  if (!guestGuide) homeMarker.bindPopup(`<b>${escapeHtml(P.name || "Votre logement")}</b>`);

  const bounds = [[P.lat, P.lon]];
  allMarkers = [];
  for (const p of GUIDE.pois || []) {
    // Ajout RÉSILIENT par POI (V2-53d) : un POI illisible (coordonnée invalide, champ
    // inattendu) ne doit JAMAIS avorter la boucle et faire disparaître TOUS les suivants
    // (recette Ballarin v38 : 1 seul marqueur au lieu de ~126). Journalisé, jamais avalé.
    try {
      const m = makePoiMarker(p);
      m.addTo(map);
      if (m._circle) m._circle.addTo(map);   // cercle d'approximation (V2-74b)
      allMarkers.push(m);
      bounds.push([p.lat, p.lon]);
    } catch (e) {
      console.error("[guide] POI ignoré (marqueur illisible) :", (p && p.name) || "?", e);
    }
  }
  // Activités plaçables (V2-73) : marqueurs distincts, mêmes garanties de résilience
  // par élément que les POI (une activité illisible n'avorte jamais la boucle).
  for (const a of GUIDE.activities || []) {
    if (a.lat == null || a.lon == null) continue;
    try {
      const m = makeActivityMarker(a);
      m.addTo(map);
      if (m._circle) m._circle.addTo(map);
      allMarkers.push(m);
      bounds.push([a.lat, a.lon]);   // CENTRE seul : le cercle d'approximation n'élargit pas le cadrage
    } catch (e) {
      console.error("[guide] activité ignorée (marqueur illisible) :", (a && a.name) || "?", e);
    }
  }
  allBounds = bounds;
  nearBounds = computeNearBounds(P, allMarkers);   // V2-73b : cadrage « le proche d'abord »
  // RACINE du bug Ballarin (V2-53d) : cadrer MAINTENANT si l'onglet « Autour » est
  // MASQUÉ (conteneur 0×0) donne un cadrage faux (centre arrière-pays, villa hors
  // cadre) que le seul invalidateSize ne corrige pas. On ne cadre que si le conteneur
  // est visible ; sinon `recenterAround` s'en charge à la première activation.
  if (mapEl.offsetParent !== null) fitNear(map);
  // La carte est créée avant la mise en page finale : recalage.
  setTimeout(() => map.invalidateSize(), 80);
  window._guideMap = map;
}

// Recentrage de la carte « Autour » à CHAQUE activation de l'onglet (V2-53d). La carte
// est souvent créée alors que le panneau est MASQUÉ (taille 0×0) → le fitBounds initial
// part faux (centre aberrant, cas Ballarin 38.04,-0.84 loin de la villa). On recalcule la
// taille PUIS on recadre sur les POI affichés — la villa TOUJOURS dans le cadre. Les DEUX
// chemins d'entrée (onglet direct, bascule mini-carte) passent par `activate` → un seul
// point de vérité.
function recenterAround() {
  // V2-96b : plus de médaillon ici — il vit dans la carte de situation (« Arriver »),
  // bâti par sa propre visibilité ; le bâtir depuis « Autour » le ferait panneau masqué.
  const map = window._guideMap;
  if (!map) return;
  map.invalidateSize();
  const cat = window._filterCat || "";
  if (cat) fitFiltered(cat); else fitAll();
}

// Chapitre actif de la puce de filtre (vide = « Tout ») — source de vérité du
// filtrage par chapitre, partagée entre les puces et la sortie du mode filtré.
function activeChapter() {
  const chip = document.querySelector('.tab-panel[data-tab="around"] .chip.on');
  return chip ? (chip.dataset.chapter || "") : "";
}

// Un SEUL point de décision de la visibilité des marqueurs (jamais de recréation,
// donc jamais de doublon même après N aller-retours). Priorité au mode filtré
// (catégorie choisie) ; sinon repli sur le filtre chapitre des puces.
function syncMarkers() {
  const map = window._guideMap;
  if (!map) return;
  const cat = window._filterCat || "";
  const ch = cat ? "" : activeChapter();
  for (const m of allMarkers) {
    const show = cat ? (m._catCode === cat) : (!ch || m._chapter === ch);
    if (show) {
      m.addTo(map);
      if (m._circle) m._circle.addTo(map);             // cercle d'approximation (V2-73f)
    } else {
      map.removeLayer(m);                              // addTo est idempotent
      if (m._circle) map.removeLayer(m._circle);
    }
  }
}

// Recadrage sur le sous-ensemble d'une catégorie (mode filtré) : logement + POI
// de la catégorie. Un seul POI → zoom plafonné (sinon fitBounds sur 2 points très
// proches zoomerait à l'excès). Reste dans la zone pré-cachée (invariant M-10 :
// aucun nouveau téléchargement de tuile).
function fitFiltered(code) {
  const map = window._guideMap;
  const P = GUIDE.property || {};
  if (!map || P.lat == null) return;
  const pts = [[P.lat, P.lon]];
  for (const m of allMarkers) if (m._catCode === code) { const ll = m.getLatLng(); pts.push([ll.lat, ll.lng]); }
  map.fitBounds(pts, { padding: [40, 40], maxZoom: pts.length <= 2 ? 15 : 16 });
}

// Retour au cadrage « grille » (sortie du mode filtré, ré-activation d'onglet) : le
// proche d'abord (V2-73b), logement toujours dans le cadre. Les lieux lointains restent
// sur la carte mais ne rouvrent pas la vue sur toute la région.
function fitAll() {
  const map = window._guideMap;
  if (!map) return;
  fitNear(map);
}

// Guide voyageur (V2-54) : signalé par le SSR sur le <body> (data-guest-guide).
function isGuestGuide() { return document.body.dataset.guestGuide === "1"; }

// ── Carte de l'onglet Urgences (V2-61) ───────────────────────────────────────
// Urgences était le seul onglet SANS carte — là où localiser compte le plus
// (pharmacie de garde, hôpital, police). Même grammaire que « Autour » (pastilles
// colorées, popups, itinéraire, épingle du logement), limitée aux POI de CET onglet
// (santé & sécurité, `GUIDE.emergency`). TROISIÈME instance Leaflet → discipline
// V2-53e : construite à la PREMIÈRE activation de l'onglet (conteneur VISIBLE →
// cadrage juste, jamais sur un conteneur 0×0), puis invalidateSize + recadrage à
// CHAQUE activation. `initEmergencyMap` n'expose qu'un BÂTISSEUR paresseux
// (`window._buildEmergencyMap`) appelé par `activate("emergency")` — un seul point
// d'entrée (onglet direct, hash, retour arrière) comme `recenterAround` pour « Autour ».
let emapMarkers = [];
// Rayon utile de CADRAGE de la carte des urgences (V2-63) : dans l'urgence on
// cherche le proche, pas la province. Le cadrage initial ne s'appuie que sur les
// lieux santé/sécurité dans ce rayon (les plus lointains restent sur la carte —
// dé-zoom possible — mais ne commandent pas la vue). Repli sur le plus proche si
// aucun POI n'est dans le rayon (cas alpin : distances naturellement plus grandes).
const EMAP_FIT_RADIUS_M = 12000;
function fitEmergency() {
  const map = window._emapMap;
  if (!map) return;
  map.invalidateSize();
  const P = GUIDE.property || {};
  const pts = [];
  if (P.lat != null && P.lon != null) pts.push([P.lat, P.lon]);
  const located = (GUIDE.emergency || []).filter((p) => p.lat != null && p.lon != null);
  let near = located.filter((p) => p.dist_m != null && p.dist_m <= EMAP_FIT_RADIUS_M);
  if (!near.length && located.length) {
    // Repli : le plus proche existant (rayon utile vide, cf. Ardon alpin).
    const withDist = located.filter((p) => p.dist_m != null)
      .sort((a, b) => a.dist_m - b.dist_m);
    near = withDist.length ? [withDist[0]] : [located[0]];
  }
  for (const p of near) pts.push([p.lat, p.lon]);
  if (pts.length > 1) {
    map.fitBounds(pts, { padding: [30, 30], maxZoom: 15 });
  } else if (P.lat != null && P.lon != null) {
    map.setView([P.lat, P.lon], 14);
  }
}
function initEmergencyMap() {
  const mapEl = document.getElementById("emap");
  const P = GUIDE.property || {};
  if (!mapEl || !window.L || P.lat == null || P.lon == null) {
    window._buildEmergencyMap = () => {};   // pas de carte d'urgences : no-op
    return;
  }
  let map = null;
  const build = () => {
    if (map) { fitEmergency(); return; }   // déjà construit → recadrage seul (V2-53e)
    try {
      map = L.map(mapEl, { scrollWheelZoom: false }).setView([P.lat, P.lon], 14);
      const TRANSPARENT_TILE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
      const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        { attribution: "© OpenStreetMap", maxZoom: 19, errorTileUrl: TRANSPARENT_TILE });
      tiles.on("tileerror", () => { if (!navigator.onLine) showMapOffline(mapEl); });
      tiles.addTo(map);
      // Épingle du logement : NEUTRE (📍) pour un guide voyageur, 🏠 sinon — comme « Autour ».
      L.marker([P.lat, P.lon], {
        icon: L.divIcon({ className: "", iconAnchor: [13, 13],
          html: `<div class="home-pin">${isGuestGuide() ? "📍" : "🏠"}</div>` }),
        keyboard: false,
      }).addTo(map);
      emapMarkers = [];
      for (const p of GUIDE.emergency || []) {
        // Résilience par POI (V2-53d) : un point illisible n'avorte jamais la boucle.
        try {
          const m = makePoiMarker(p);
          m.addTo(map);
          if (m._circle) m._circle.addTo(map);   // pharmacie approx. de village (V2-74b)
          emapMarkers.push(m);
        } catch (e) {
          console.error("[guide] POI urgences ignoré :", (p && p.name) || "?", e);
        }
      }
      window._emapMap = map;
      // Conteneur désormais visible (activation) → cadrage juste, après un tour de
      // boucle pour la mise en page finale (même précaution que « Autour »).
      setTimeout(fitEmergency, 60);
    } catch (e) {
      console.error("[guide] carte Urgences : initialisation échouée", e);
    }
  };
  window._buildEmergencyMap = build;
}

// ── Carte de SITUATION du logement (onglet Logement, V2-53) ───────────────────
// Aperçu compact de l'emplacement, sous l'adresse/GPS. Instance dédiée
// (window._situMap), MÊME config tuiles/attribution/hors-ligne que « Autour ».
// Initialisation PARESSEUSE (IntersectionObserver) : aucune tuile tant que le
// conteneur n'est pas visible (onglet Logement non ouvert ou map hors écran). Non
// éditable ; un tap n'importe où bascule vers « Autour de vous ».
function initSituationMap() {
  const mapEl = document.getElementById("situ-map");
  const P = GUIDE.property || {};
  if (!mapEl || !window.L || P.lat == null || P.lon == null) return;

  // Handlers d'interaction à couper (image de situation, pas un widget). On les
  // désactive APRÈS l'init, en GARDANT chaque accès : Leaflet 1.9.4 a SUPPRIMÉ le
  // handler `tap` (map.tap absent) — un `tap:false` en OPTION du constructeur ou un
  // `map.tap.disable()` codé en dur plante l'init (recette 10/09). Jamais de nom de
  // handler supposé présent contre une version de Leaflet.
  const INTERACTION_HANDLERS = ["dragging", "scrollWheelZoom", "doubleClickZoom",
    "touchZoom", "boxZoom", "keyboard", "tap"];
  let built = false;
  const build = () => {
    if (built) return;
    built = true;
    try {
      // V2-59 : un guide VOYAGEUR (data-guest-guide) situe le lieu — vue quartier (z13),
      // marqueur NEUTRE (📍). Un guide propriétaire garde z15, 🏠. V2-96b : la carte de
      // situation du voyageur vit dans l'onglet « Arriver » → un tap bascule vers
      // « Autour de vous », comme pour le guide propriétaire.
      const guest = document.body.dataset.guestGuide === "1";
      const map = L.map(mapEl, { zoomControl: false })   // zoomControl = option de contrôle, sûre partout
        .setView([P.lat, P.lon], guest ? 13 : 15);       // zoom de QUARTIER (contexte, pas la parcelle)
      for (const h of INTERACTION_HANDLERS) {
        if (map[h] && map[h].disable) map[h].disable();  // accès GARDÉ (tap absent en 1.9)
      }
      const TRANSPARENT_TILE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
      const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        { attribution: "© OpenStreetMap", maxZoom: 19, errorTileUrl: TRANSPARENT_TILE });
      // Hors-ligne : dégradation propre, MÊME comportement que « Autour » (tuiles
      // transparentes + note discrète, jamais de vignette cassée). L'adresse reste
      // affichée juste au-dessus (bloc neutre).
      tiles.on("tileerror", () => { if (!navigator.onLine) showMapOffline(mapEl); });
      tiles.addTo(map);
      const marker = L.marker([P.lat, P.lon], {
        icon: L.divIcon({ className: "", html: `<div class="home-pin">${guest ? "📍" : "🏠"}</div>`, iconAnchor: [13, 13] }),
        keyboard: false,
      }).addTo(map);
      // Bascule via l'API LEAFLET elle-même : un écouteur DOM concurrent était capturé
      // par les handlers Leaflet (le tap ne basculait pas — recette 10/09).
      const go = () => { if (window._activateTab) window._activateTab("around"); };
      map.on("click", go);
      marker.on("click", go);
      setTimeout(() => map.invalidateSize(), 80);
      window._situMap = map;
      buildMedallion(P, go);   // V2-59 : médaillon pays (z5) dans le coin
    } catch (e) {
      // JAMAIS de silence (V2-53c) : trace explicite + dégradation propre (la boîte
      // reste neutre, l'adresse est affichée au-dessus). L'init morte de la mini-carte
      // ne doit pas non plus casser le reste du guide.
      console.error("[guide] carte de situation : initialisation échouée", e);
    }
  };

  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) { build(); io.disconnect(); }
    });
    io.observe(mapEl);
  } else {
    build();   // repli (navigateurs sans IntersectionObserver) : construit d'emblée
  }
}

// Médaillon PAYS (V2-59) : mini-carte z5 dans le coin de la carte de situation, le
// point posé sur la péninsule (« ah, c'est en Espagne, sur la côte est »). Non
// interactive (mêmes handlers coupés que la situation), hors-ligne propre (le
// médaillon s'estompe, jamais de vignette cassée). Un tap suit la carte de situation.
function buildMedallion(P, onTap) {
  const medEl = document.getElementById("situ-medallion");
  // Déjà bâti (V2-96b : la carte de situation ET l'observateur du médaillon visent le
  // même élément) → jamais une 2e init (Leaflet lèverait, le médaillon serait masqué).
  if (window._medMap) return;
  if (!medEl || !window.L || P.lat == null || P.lon == null) return;
  try {
    const m = L.map(medEl, { zoomControl: false, attributionControl: false })
      .setView([P.lat, P.lon], 5);
    for (const h of ["dragging", "scrollWheelZoom", "doubleClickZoom", "touchZoom",
      "boxZoom", "keyboard", "tap"]) {
      if (m[h] && m[h].disable) m[h].disable();
    }
    const T = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
      { maxZoom: 19, errorTileUrl: T });
    tiles.on("tileerror", () => { if (!navigator.onLine) medEl.style.opacity = "0.35"; });
    tiles.addTo(m);
    L.marker([P.lat, P.lon], {
      icon: L.divIcon({ className: "", html: '<div class="med-dot"></div>', iconAnchor: [5, 5] }),
      keyboard: false,
    }).addTo(m);
    if (onTap) m.on("click", onTap);
    setTimeout(() => m.invalidateSize(), 90);
    window._medMap = m;
  } catch (e) {
    console.error("[guide] médaillon pays : initialisation échouée", e);
    medEl.style.display = "none";   // dégradation propre : jamais de cadre mort
  }
}

// Médaillon pays du guide voyageur. V2-72 l'avait posé dans la carte « Autour » ; V2-96b
// le ramène dans le coin de la carte de SITUATION (onglet « Arriver », dessin V2-59) : un
// seul élément qui situe. Bâti à la PREMIÈRE VISIBILITÉ RÉELLE (discipline V2-53e), jamais
// sur un conteneur caché. No-op pour un guide propriétaire (`#situ-medallion` absent) ou
// si déjà bâti (`_medMap`).
function ensureMedallion() {
  if (window._medMap) return;
  const medEl = document.getElementById("situ-medallion");
  const P = GUIDE.property || {};
  if (medEl && window.L && P.lat != null && P.lon != null) buildMedallion(P, null);
}

function initMedallion() {
  const medEl = document.getElementById("situ-medallion");
  const P = GUIDE.property || {};
  if (!medEl || window._medMap || !window.L || P.lat == null || P.lon == null) return;
  // La carte est EN TÊTE (V2-72b) → généralement dans le viewport au chargement : l'IO
  // déclenche seul. `recenterAround` couvre en plus le retour sur l'onglet.
  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver((es) => {
      if (es.some((e) => e.isIntersecting)) { ensureMedallion(); io.disconnect(); }
    });
    io.observe(medEl);
  } else {
    ensureMedallion();
  }
}

// Message discret « hors ligne / hors zone » sur la carte (M-10).
function showMapOffline(mapEl) {
  if (mapEl.querySelector(".map-offline")) return;
  const note = el("div", { class: "map-offline" },
    "Hors ligne — carte limitée à la zone du logement");
  mapEl.appendChild(note);
  window.addEventListener("online", () => note.remove(), { once: true });
}

// ── Onglets « Le logement / Urgences / Autour de vous » (V2-09) ───────────────
// Une seule page : navigation sans rechargement, état dans l'URL (#logement /
// #urgences / #autour) pour que liens profonds + retour arrière fonctionnent.
// Les ancres de section (#<code>) mènent au bon onglet et défilent jusqu'à elle.
// « arriver » (V2-96b) : premier onglet du guide VOYAGEUR (comment rejoindre le point).
const TAB_HASH = { home: "logement", emergency: "urgences", around: "autour", arrive: "arriver" };
const HASH_TAB = { logement: "home", urgences: "emergency", autour: "around", arriver: "arrive" };

// ── Mode filtré « une catégorie = un écran » (V2-12b) ────────────────────────
// Un tap sur une tuile de la grille (#autour/{code}) n'est plus un simple
// défilement : on entre dans un mode où seuls le bloc de la catégorie choisie
// et le titre de son chapitre restent affichés — la grille, la carte, les puces
// et tous les autres blocs sont masqués. Le retour à la grille (#autour) sort du
// mode. Piloté PAR DES CLASSES (CSS gated sur `html.js`) : sans JS, la classe
// n'est jamais posée et tout reste visible (ancres natives, dégradation propre).
function aroundPanel() { return document.querySelector('.tab-panel[data-tab="around"]'); }

function setServiceFilter(code) {
  const around = aroundPanel();
  if (!around) return;
  code = code || "";
  const on = !!code;
  const changed = (window._filterCat || "") !== code;
  window._filterCat = code;
  around.classList.toggle("cat-filtered", on);
  // La barre d'urgences d'en-tête vit HORS du panneau (dans <header>) : une classe
  // au niveau du <body> pilote son retrait en mode filtré (V2-12e).
  document.body.classList.toggle("cat-filtered", on);
  // Le code cible désigne SOIT une catégorie POI (.cat[data-cat]) SOIT une SECTION
  // de fait de zone (.sec-card[id], tuile V2-07 1quinquies) : MÊME mode filtré, une
  // seule mécanique. Un fait de zone n'a pas de POI → la carte n'a rien à montrer :
  // classe `fact-filtered` pour la masquer (le bloc de section occupe l'écran).
  const factTarget = on && [...around.querySelectorAll(".sec-card[id]")]
    .some((s) => s.id === code);
  around.classList.toggle("fact-filtered", factTarget);
  // Blocs de catégorie : seul le choisi reste visible en mode filtré (aucun ne
  // correspond à une cible de section → tous masqués, la section prend l'écran).
  around.querySelectorAll(".cat").forEach((cat) => {
    cat.classList.toggle("cat-off", on && cat.dataset.cat !== code);
  });
  // Section de fait ciblée : marquée pour SURVIVRE au masquage du chapitre hôte
  // (règle CSS qui, sinon, masque tout enfant de chapitre hors h2/chapline/.cat).
  around.querySelectorAll(".sec-card[id]").forEach((sec) => {
    sec.classList.toggle("filter-target", on && sec.id === code);
  });
  // Chapitres : on ne garde (avec son titre) que celui qui contient le bloc choisi
  // — catégorie OU section de fait ; les autres sont masqués (titre = contexte).
  around.querySelectorAll(".chapter[data-chapter]").forEach((ch) => {
    const holds = [...ch.querySelectorAll(".cat")].some((c) => c.dataset.cat === code)
               || [...ch.querySelectorAll(".sec-card[id]")].some((s) => s.id === code);
    ch.classList.toggle("chapter-off", on && !holds);
  });
  // Carte (V2-12e) : filtrer les marqueurs sur la catégorie choisie et recadrer.
  // On n'agit QUE sur une vraie transition (setServiceFilter("") est appelé à
  // chaque navigation, y compris hors « Autour » : ne pas re-cadrer inutilement).
  if (!changed) return;
  // Fait de zone : aucun marqueur, carte masquée → rien à filtrer ni recadrer.
  if (factTarget) return;
  syncMarkers();
  const map = window._guideMap;
  if (!map) return;
  // La carte peut être masquée juste avant (changement d'onglet) ou remonter (grille
  // masquée) : invalider la taille avant de recadrer sur le nouvel ensemble.
  setTimeout(() => {
    map.invalidateSize();
    if (on) fitFiltered(code); else fitAll();
  }, 60);
}
// Exposé pour la recherche (V2-33) : révéler une cible masquée par un filtre actif
// lève ce filtre (généralise la levée du filtre cuisine — search.js `reveal`).
window._setServiceFilter = setServiceFilter;

// Tuiles de fait de zone (V2-07 volet 1quinquies) : elles ouvrent le MÊME mode
// filtré que les tuiles de catégorie (mécanique `setServiceFilter` réutilisée),
// mais leur `href="#{code}"` reste l'ANCRE native (repli sans JS). Au tap, on
// filtre DIRECTEMENT et on pose le hash de l'ancre via `pushState` (qui NE
// déclenche PAS de hashchange → applyHash ne relance rien, le filtre tient).
// Un deep-link nu `#{code}` (lien partagé, rechargement) reste donc une ancre.
// Générique : toute tuile `data-fact` en hérite, sans nouveau code.
function initServiceFacts() {
  document.querySelectorAll(".svc-tile[data-fact]").forEach((tile) => {
    tile.addEventListener("click", (e) => {
      const code = tile.dataset.fact;
      if (!code || !document.getElementById(code)) return;  // repli : ancre native
      e.preventDefault();
      // S'assurer que l'onglet « Autour » est actif (la section y vit), puis filtrer
      // sur elle et poser l'ancre en pushState (aucun hashchange → le filtre n'est
      // ni relancé ni levé). Le pushState « #autour » d'activate donne un retour
      // arrière naturel vers la grille.
      if (window._activateTab) window._activateTab("around");
      setServiceFilter(code);   // section de fait ciblée → un bloc à l'écran
      if (location.hash !== "#" + code) history.pushState(null, "", "#" + code);
      window.scrollTo({ top: 0, behavior: "auto" });
    });
  });
}

function initTabs() {
  const tabs = [...document.querySelectorAll(".guide-tabs .tab[data-tab]")];
  const panels = [...document.querySelectorAll(".tab-panel[data-tab]")];
  if (!tabs.length || !panels.length) return;
  // Onglet par défaut = celui que le SSR a marqué actif (V2-59). Un guide VOYAGEUR
  // n'a PAS d'onglet « Logement » : imposer « home » masquait TOUS les panneaux à
  // l'ouverture sans hash (QR, e-mail, démo → page vide, bug V2-54/58). On lit le
  // panneau réellement présent, jamais un nom d'onglet supposé.
  const hasPanel = (k) => panels.some((p) => p.dataset.tab === k);
  const defaultTab = (panels.find((p) => p.classList.contains("tab-active"))
                      || panels[0]).dataset.tab;

  function activate(tabKey, { push = true } = {}) {
    if (!TAB_HASH[tabKey] || !hasPanel(tabKey)) tabKey = defaultTab;
    // Quitter « Autour » (tap d'onglet → pushState, pas de hashchange) doit lever
    // le mode filtré, sinon `body.cat-filtered` masquerait la barre d'urgences sur
    // les autres onglets (V2-12e). Sur #autour/{code}, applyHash a déjà posé le
    // filtre AVANT d'appeler activate("around") → on ne le touche pas ici.
    if (tabKey !== "around") setServiceFilter("");
    tabs.forEach((t) => {
      const on = t.dataset.tab === tabKey;
      t.classList.toggle("on", on);
      t.setAttribute("aria-selected", on ? "true" : "false");
    });
    panels.forEach((p) => p.classList.toggle("tab-active", p.dataset.tab === tabKey));
    // V2-12f : classe d'onglet au niveau body → l'onglet Urgences masque la barre
    // SOS d'en-tête (doublon avec les cartes du contenu). Même mécanique que
    // `body.cat-filtered` (V2-12e). Les autres onglets gardent la barre.
    Object.values(TAB_HASH).forEach((h) => document.body.classList.toggle("tab-" + h, h === TAB_HASH[tabKey]));
    if (push) {
      const h = "#" + TAB_HASH[tabKey];
      if (location.hash !== h) history.pushState(null, "", h);
    }
    // La carte « Autour » est souvent créée panneau masqué (taille 0) : à CHAQUE
    // activation on recalcule la taille ET on RECADRE (V2-53d) — sinon le centrage
    // initial faux persiste. Vaut pour l'onglet direct ET la bascule mini-carte.
    if (tabKey === "around" && window._guideMap) {
      setTimeout(recenterAround, 30);
    }
    // Idem carte de situation à l'ouverture de l'onglet Logement (V2-53) ou de l'onglet
    // « Arriver » du guide voyageur (V2-96b, même carte, même médaillon).
    if ((tabKey === "home" || tabKey === "arrive") && window._situMap) {
      setTimeout(() => window._situMap.invalidateSize(), 30);
      if (window._medMap) setTimeout(() => window._medMap.invalidateSize(), 30);
    }
    // Carte de l'onglet Urgences (V2-61) : construite à la 1re activation (conteneur
    // visible → cadrage juste), puis invalidateSize + recadrage à chaque retour.
    if (tabKey === "emergency" && window._buildEmergencyMap) {
      setTimeout(window._buildEmergencyMap, 30);
    }
    updateLangHash();
  }

  // Résout le hash courant : onglet fixe (#logement…) OU ancre de section
  // (#B_wifi → l'onglet qui contient cette section, puis défilement).
  function applyHash({ push = false } = {}) {
    const raw = decodeURIComponent(location.hash.replace(/^#/, ""));
    let tabKey = HASH_TAB[raw];
    let scrollEl = null;
    let catCode = "";    // V2-12b : catégorie du mode filtré (#autour/{code}), sinon ""
    if (!tabKey && raw) {
      // Ancre directe : section (#B_wifi, #E_food_delivery) OU catégorie de la
      // grille (#autour/{code}, l'id du bloc `.cat` est « autour/{code} », V2-12).
      const elt = document.getElementById(raw);
      const panel = elt && elt.closest(".tab-panel[data-tab]");
      if (panel) { tabKey = panel.dataset.tab; scrollEl = elt; }
      // V2-12b : une tuile de la grille (#autour/{code}) ouvre le MODE FILTRÉ
      // (une catégorie = un écran), pas un simple défilement vers le bloc.
      if (elt && tabKey === "around" && elt.classList.contains("cat")) {
        catCode = elt.dataset.cat || "";
      }
      // NB (V2-07 1quinquies) : un deep-link nu vers une section de fait
      // (#E_food_delivery, lien partagé) reste une ANCRE — défilement, section
      // visible dans la page complète. Le mode filtré n'est ouvert QUE par le tap
      // de la tuile (`initServiceFacts`, filtrage direct + pushState).
    }
    const filterCode = catCode;
    // V2-12 : si la cible est un bloc de catégorie masqué par une puce de filtre
    // (chapitre), on rétablit « Tout » pour la rendre visible avant le défilement.
    if (scrollEl && scrollEl.classList.contains("cat")) {
      const around = scrollEl.closest('.tab-panel[data-tab="around"]');
      const activeChip = around && around.querySelector(".chip.on");
      if (activeChip && activeChip.dataset.chapter) {
        const allChip = around.querySelector('.chip[data-chapter=""]');
        if (allChip) allChip.click();
      }
    }
    // V2-12b/1quinquies : (dés)active le mode filtré (catégorie OU section de fait).
    // Hors mode filtré (onglet fixe, grille #autour, deep-link de section nu) →
    // filterCode="" → grille + tous les blocs.
    setServiceFilter(filterCode);
    activate(tabKey || defaultTab, { push });
    if (filterCode) {
      // Mode filtré : un bloc = un écran → défilement remis EN HAUT (la grille et
      // les autres blocs ont disparu, le bloc choisi occupe l'écran).
      setTimeout(() => window.scrollTo({ top: 0, behavior: "auto" }), 0);
    } else if (scrollEl) {
      setTimeout(() => scrollEl.scrollIntoView({ behavior: "smooth", block: "start" }), 80);
    }
  }

  tabs.forEach((t) => t.addEventListener("click", () => activate(t.dataset.tab)));
  window.addEventListener("hashchange", () => applyHash({ push: false }));
  window.addEventListener("popstate", () => applyHash({ push: false }));
  applyHash({ push: false });   // état initial (deep link / retour arrière)
  window._activateTab = (k) => activate(k);
}

// Le sélecteur de langue recharge la page (?lang=xx) : on lui joint le hash
// courant pour conserver l'onglet actif après changement de langue (V2-09).
function updateLangHash() {
  document.querySelectorAll(".langs a[data-lang]").forEach((a) => {
    a.setAttribute("href", "?lang=" + encodeURIComponent(a.dataset.lang) + location.hash);
  });
}

// ── Retour aux services (V2-27) : ramener le voyageur à la grille V2-12 ──────
// Chemin de retour visible depuis une liste de catégorie profonde. Les liens de
// fin de liste sont rendus SSR (ancre native `#autour` → grille, sans JS) ; ici
// on garantit l'onglet actif + le défilement doux, et on révèle un bouton
// flottant discret pendant le défilement dans « Autour de vous ».
function initBackToServices() {
  // V2-60 : le sommaire est désormais un conteneur `.svc-toc` (blocs par famille) ;
  // on défile vers lui (repli `.svc-grid` pour un rendu ancien resté en cache).
  const grid = document.querySelector(".svc-toc, .svc-grid");
  const links = [...document.querySelectorAll(".back-services")];
  if (!grid || !links.length) return;
  const aroundHash = "#" + TAB_HASH.around;

  links.forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault();
    if (window._activateTab) window._activateTab("around");
    // V2-12b : sortie du mode filtré → grille + tous les blocs de nouveau visibles.
    // (pushState ne déclenche pas de hashchange → on désactive le mode à la main.)
    setServiceFilter("");
    // Nettoie le hash vers l'onglet (#autour) → historique cohérent avec V2-12.
    if (location.hash !== aroundHash) history.pushState(null, "", aroundHash);
    grid.scrollIntoView({ behavior: "smooth", block: "start" });
  }));

  // Bouton flottant : visible seulement dans l'onglet « Autour » et une fois
  // défilé au-delà d'un seuil raisonnable (disparaît en haut de page). Bonus JS.
  const float = document.querySelector(".back-float");
  if (!float) return;
  const around = document.querySelector('.tab-panel[data-tab="around"]');
  let ticking = false;
  const evaluate = () => {
    ticking = false;
    const active = around && around.classList.contains("tab-active");
    // V2-12b : en mode filtré, le flottant est TOUJOURS offert (chemin de retour
    // à la grille) ; hors mode filtré, seulement une fois défilé assez bas.
    const filtered = around && around.classList.contains("cat-filtered");
    float.classList.toggle("show", !!(active && (filtered || window.scrollY > 480)));
  };
  const onScroll = () => { if (!ticking) { ticking = true; requestAnimationFrame(evaluate); } };
  window.addEventListener("scroll", onScroll, { passive: true });
  // Réévalue à tout changement d'onglet, quel que soit son déclencheur (bouton,
  // hash, retour arrière) : l'onglet actif se lit sur la classe du panneau.
  if (around) new MutationObserver(evaluate).observe(around, {
    attributes: true, attributeFilter: ["class"],
  });
  evaluate();
}

// ── Filtres par chapitre (chips ↔ sections ↔ marqueurs) ──────────────────────
// Scopés à l'onglet « Autour de vous » : ne masque jamais les chapitres des
// autres onglets (qui ne portent pas de puce).
function initChips() {
  const around = document.querySelector('.tab-panel[data-tab="around"]');
  if (!around) return;
  const chips = [...around.querySelectorAll(".chip")];
  if (!chips.length) return;
  chips.forEach((chip) => chip.addEventListener("click", () => {
    chips.forEach((c) => c.classList.remove("on"));
    chip.classList.add("on");
    const ch = chip.dataset.chapter || "";
    around.querySelectorAll(".chapter[data-chapter]").forEach((sec) => {
      sec.style.display = (!ch || sec.dataset.chapter === ch) ? "" : "none";
    });
    // Les puces ne sont visibles qu'en grille (masquées en mode filtré) : la
    // synchro des marqueurs lit le chapitre actif via activeChapter().
    syncMarkers();
  }));
}

// ── Listes de lieux : repli à 4 + filtre par cuisine (V2-09, M-16) ───────────
// Chaque catégorie (`.cat`) affiche 4 cartes (coups de cœur ❤ d'abord — tri
// serveur — puis les plus proches) et un bouton « Voir les N autres » qui déplie
// le reste (puis « Réduire »). Repli PUREMENT client : le HTML contient tout
// (sans JS, tout est visible). Pour les restaurants, le filtre par cuisine et le
// repli coopèrent : le compte du bouton suit les cartes réellement éligibles.
const POI_LIMIT = 4;
function initCategoryLists() {
  document.querySelectorAll(".cat").forEach((cat) => {
    const group = cat.querySelector(".poi-group");
    if (!group) return;
    const cards = [...group.querySelectorAll(":scope > .poi-card")];
    const moreBtn = cat.querySelector(".more-btn");
    const chips = [...cat.querySelectorAll(".cuisines .cchip")];
    const state = { cuisine: "", expanded: false };

    const eligible = (card) => !state.cuisine || card.dataset.cuisine === state.cuisine;

    function apply() {
      let shown = 0;
      cards.forEach((card) => {
        if (!eligible(card)) { card.style.display = "none"; return; }
        shown += 1;
        card.style.display = (state.expanded || shown <= POI_LIMIT) ? "" : "none";
      });
      if (moreBtn) {
        const total = cards.filter(eligible).length;
        if (total > POI_LIMIT) {
          moreBtn.classList.add("show");
          moreBtn.textContent = state.expanded
            ? (moreBtn.dataset.less || "")
            : (moreBtn.dataset.moreTpl || "").replace("{n}", total - POI_LIMIT);
        } else {
          moreBtn.classList.remove("show");   // filtre laissant ≤ 4 : rien à replier
        }
      }
    }

    if (moreBtn) {
      moreBtn.addEventListener("click", () => { state.expanded = !state.expanded; apply(); });
    }
    chips.forEach((chip) => chip.addEventListener("click", () => {
      chips.forEach((c) => c.classList.remove("on"));
      chip.classList.add("on");
      state.cuisine = chip.dataset.cuisine || "";
      state.expanded = false;
      apply();
    }));
    apply();   // repli initial à 4
  });
}

// ── Adresse & GPS copiables (M-19) ───────────────────────────────────────────
// Boutons rendus côté serveur (data-copy = texte à copier, data-copied = libellé
// de confirmation localisé). Presse-papiers si dispo, sinon repli : on sélectionne
// le texte pour que le voyageur puisse le copier à la main.
function initCopy() {
  document.querySelectorAll(".copy-btn[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const text = btn.dataset.copy || "";
      const done = btn.dataset.copied || "✓";
      const original = btn.textContent;
      let ok = false;
      try {
        await navigator.clipboard.writeText(text);
        ok = true;
      } catch (_) {
        ok = selectValue(btn);   // repli : sélection du texte affiché
      }
      if (ok) {
        btn.textContent = done;
        btn.classList.add("done");
        setTimeout(() => { btn.textContent = original; btn.classList.remove("done"); }, 1600);
      }
    });
  });
}

// ── Écouter le nom local (V2-67) ─────────────────────────────────────────────
// Sur le nom local (V2-66), un bouton « écouter » fait PRONONCER le nom par l'appareil
// (speechSynthesis, natif, hors ligne). Langue = pays du guide (`data-speak-lang`, ex.
// « ja-JP »). GARDE-FOU (pièce 2) : le bouton n'apparaît QUE si une voix de cette langue
// existe sur l'appareil — mieux vaut rien qu'un nom japonais lu par une voix française.
// La vérification se fait à l'AFFICHAGE (pas au tap). Rien dans un pays latin (attribut
// absent). Aucune dépendance, aucun réseau.
function initSpeak() {
  const lang = (document.body.dataset.speakLang || "").trim();
  const synth = window.speechSynthesis;
  if (!lang || !synth || typeof SpeechSynthesisUtterance === "undefined") return;
  const label = document.body.dataset.listen || "Écouter";
  const base = lang.split("-")[0].toLowerCase();

  const build = () => {
    const voices = synth.getVoices() || [];
    const voice = voices.find(
      (v) => (v.lang || "").toLowerCase().replace("_", "-").startsWith(base));
    if (!voice) return false;                 // aucune voix → pas de bouton (garde-fou)
    document.querySelectorAll(".poi-local[data-speak]").forEach((row) => {
      if (row.querySelector(".speak-btn")) return;      // idempotent
      const val = row.querySelector("[data-copy-value]");
      const text = val ? val.textContent.trim() : "";
      if (!text) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "speak-btn";
      btn.setAttribute("aria-label", label);
      btn.title = label;
      btn.textContent = "🔊";
      btn.addEventListener("click", () => {
        try {
          synth.cancel();                     // coupe une lecture en cours
          const u = new SpeechSynthesisUtterance(text);
          u.lang = lang;
          u.voice = voice;
          synth.speak(u);
        } catch (_) { /* lecture impossible : sans effet */ }
      });
      row.appendChild(btn);
    });
    return true;
  };

  // Les voix peuvent charger de façon ASYNCHRONE : si vide, réessayer à voiceschanged.
  if (!build() && "onvoiceschanged" in synth) {
    synth.addEventListener("voiceschanged", build, { once: true });
  }
}

function selectValue(btn) {
  const row = btn.closest(".copy-row");
  const val = row && row.querySelector("[data-copy-value]");
  if (!val) return false;
  try {
    const range = document.createRange();
    range.selectNodeContents(val);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    return true;
  } catch (_) { return false; }
}

// ── Visionneuse plein écran ──────────────────────────────────────────────────
function initLightbox() {
  const figures = [...document.querySelectorAll(".gphoto")];
  if (!figures.length) return;
  let box = null;
  const open = (src, caption) => {
    close();
    const img = el("img", { src, alt: caption || "Photo" });
    const cap = caption ? el("div", { class: "lb-cap" }, caption) : null;
    const btn = el("button", { class: "lb-close", "aria-label": "Fermer" }, "×");
    box = el("div", { class: "lightbox", role: "dialog", "aria-modal": "true" }, btn, img, cap);
    box.addEventListener("click", (e) => { if (e.target === box || e.target === btn) close(); });
    document.body.appendChild(box);
    document.addEventListener("keydown", onKey);
  };
  const close = () => { if (box) { box.remove(); box = null; document.removeEventListener("keydown", onKey); } };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  figures.forEach((fig) => {
    const act = () => open(fig.dataset.full, fig.dataset.caption || "");
    fig.addEventListener("click", act);
    fig.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); act(); } });
  });
}

// ── Secrets : wifi + boîte à clés (mode 'link'), chargés à la demande ────────
// Libellés servis par le SSR dans la LANGUE DU GUIDE (data-secret-labels, blob JSON
// posé sur le body — V2-39). Le bloc secrets est rendu ICI (wifi chiffré AES,
// déchiffré côté client), donc ses libellés ne peuvent pas venir du HTML SSR
// autour : on les LIT au lieu de les porter en dur. Repli FR si l'attribut manque
// (rendu ancien resté en cache SW), pour ne jamais afficher une clé nue.
const SECRET_LABELS = (() => {
  try { return JSON.parse(document.body.dataset.secretLabels || "{}"); }
  catch (_) { return {}; }
})();
const sl = (key, fallback) => SECRET_LABELS[key] || fallback;

async function initSecrets() {
  const slots = [...document.querySelectorAll(".secret-slot")];
  if (!slots.length) return;
  let sec;
  try {
    const resp = await fetch(`${apiBase}/secrets`);
    if (!resp.ok) return;
    sec = await resp.json();
  } catch (_) { return; } // hors-ligne au premier chargement : blocs simplement masqués

  for (const slot of slots) {
    if (slot.dataset.secret === "wifi") fillWifi(slot, sec);
    else if (slot.dataset.secret === "keybox") fillKeybox(slot, sec);
  }
}

function fillWifi(slot, sec) {
  // Multi-wifi (M-15) : une carte par réseau (nom d'usage, SSID, mot de passe, QR).
  // Repli si un ancien guide ne renvoie encore que les champs simples.
  let networks = Array.isArray(sec.wifi_networks) ? sec.wifi_networks : [];
  if (!networks.length && (sec.wifi_ssid || sec.wifi_pass)) {
    networks = [{ label: "Wifi", ssid: sec.wifi_ssid, pass: sec.wifi_pass }];
  }
  if (!networks.length) return;

  const cards = networks.map((n) => wifiCard(n, networks.length > 1));
  slot.replaceChildren(...cards.filter(Boolean));
  slot.hidden = false;
}

function wifiCard(net, showLabel) {
  const ssid = net.ssid || "";
  const pass = net.pass || "";
  if (!ssid && !pass) return null;
  const title = showLabel && net.label ? `📶 ${net.label}` : `📶 ${sl("wifiTitle", "Connexion Wifi")}`;
  const card = el("div", { class: "secret-card" }, el("div", { class: "sc-title" }, title));
  if (ssid) card.appendChild(secretRow(sl("wifiNetwork", "Réseau"), ssid));
  if (pass) card.appendChild(secretRow(sl("wifiPassword", "Mot de passe"), pass, { mono: true }));

  // QR de connexion automatique (norme WIFI:…), généré via le module mutualisé
  if (ssid && pass) {
    const qrLabel = `${sl("wifiTitle", "Connexion Wifi")}${net.label ? " — " + net.label : ""}`;
    const canvas = qrCanvas(wifiPayload(ssid, pass), { label: qrLabel });
    if (canvas) {
      card.appendChild(el("div", { class: "qr-wrap" }, canvas,
        el("div", { class: "qr-cap" },
          sl("wifiScan", "Scannez pour vous connecter automatiquement au Wifi."))));
    }
  }
  return card;
}

function fillKeybox(slot, sec) {
  if (!sec.keybox_code && !sec.keybox_notes) return;
  const card = el("div", { class: "secret-card" },
    el("div", { class: "sc-title" }, `🔑 ${sl("keyboxTitle", "Boîte à clés")}`));
  if (sec.keybox_code) card.appendChild(secretRow(sl("keyboxCode", "Code"), sec.keybox_code, { mono: true }));
  if (sec.keybox_notes) card.appendChild(el("p", { class: "sc-notes" }, sec.keybox_notes));
  slot.replaceChildren(card);
  slot.hidden = false;
}

function secretRow(label, value, { mono } = {}) {
  const copyLabel = sl("copy", "Copier");
  const btn = el("button", { class: "copy-btn", type: "button" }, copyLabel);
  btn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(value);
      btn.textContent = sl("copied", "Copié ✓"); btn.classList.add("done");
      setTimeout(() => { btn.textContent = copyLabel; btn.classList.remove("done"); }, 1600);
    } catch (_) { btn.textContent = "—"; }
  });
  return el("div", { class: "sc-row" },
    el("span", { class: "k" }, label),
    el("span", { class: "v", style: mono ? "font-family:ui-monospace,monospace" : "" }, value),
    btn);
}

// ── Langue (M-09) : mémorisation du choix + détection initiale ────────────────
// Le sélecteur est rendu côté serveur (liens ?lang=xx qui rechargent la page
// dans la bonne langue). Ici : on mémorise le dernier choix (localStorage) et,
// au tout premier chargement sans ?lang explicite, on redirige vers la langue
// préférée (choix mémorisé, sinon navigator.language) si elle est disponible.
const LANG_KEY = "casaguide:lang";
// §3.5 amendement 2 (V2-23c) — clé guest DÉDIÉE aux liens de séjour /b/, distincte
// de LANG_KEY (M-09) : écrite UNIQUEMENT depuis une page /b/ (clic sur une puce, ou
// branche `?lang=` explicite), lue par TOUS les liens /b/ nus (tout logement, tout
// séjour), JAMAIS par /g/. Ainsi le choix explicite suit le locataire d'un lien /b/
// à l'autre sans polluer la devinette M-09 du QR maison (le rappel serveur du guest
// récurrent, périmètre owner, est une mission à part adossée à V2-23d).
const B_LANG_KEY = "casaguide:lang:b";
function initLang() {
  const current = document.body.dataset.lang || "fr";
  const opts = Array.from(document.querySelectorAll(".langs a[data-lang]"));
  // Marqueur « on est sur un lien de séjour » = le préfixe de l'API base, UNE seule
  // source de vérité déjà en place (/g/ maison · /b/ séjour · /v/ vitrine) — jamais
  // `data-guest-lang` (qui, lui, dit seulement si la fiche connaît la langue).
  const onStay = apiBase.startsWith("/b/");
  opts.forEach((a) => a.addEventListener("click", () => {
    try {
      localStorage.setItem(LANG_KEY, a.dataset.lang);
      if (onStay) localStorage.setItem(B_LANG_KEY, a.dataset.lang);  // clic retenu sous le guest
    } catch (_) { /* privé */ }
  }));

  const hasExplicit = new URLSearchParams(location.search).has("lang");
  if (hasExplicit) {                       // l'URL fixe la langue → on la mémorise
    try {
      localStorage.setItem(LANG_KEY, current);
      if (onStay) localStorage.setItem(B_LANG_KEY, current);       // ?lang= explicite alimente la clé guest
    } catch (_) { /* privé */ }
    return;
  }

  const available = new Set(opts.map((a) => a.dataset.lang));
  if (!available.size) return;

  // §3.5 amendement 2 — précédence sur un lien de séjour /b/ NU (sans `?lang=`) :
  //   clé guest (casaguide:lang:b) si posée et offerte → guest_lang de la fiche →
  //   M-09 (fiche muette). /g/ ne lit JAMAIS la clé guest (onStay=false) : là
  //   `data-guest-lang` est absent → on tombe directement dans M-09, intact.
  if (onStay) {
    let bpref = null;
    try { bpref = localStorage.getItem(B_LANG_KEY); } catch (_) { /* privé */ }
    if (bpref && available.has(bpref)) {
      if (bpref !== current) location.replace("?lang=" + encodeURIComponent(bpref));
      return;   // la clé guest fait foi, avant guest_lang et avant la devinette
    }
  }

  // §3.5 (V2-23c) — la FICHE connaît la langue du locataire : `data-guest-lang`
  // (posé par le SSR `/b/`, UNE seule source de vérité) fait foi. La langue servie
  // EST déjà `guest_lang` ; on ne laisse NI `navigator.language` NI la préférence
  // mémorisée (souvent héritée d'un autre guide) l'écraser — le microcopy promet
  // « le lien part dans cette langue ». Un clic explicite passe par `?lang=` (traité
  // ci-dessus) et gagne. Sans `data-guest-lang` (lien maison `/g/`, ou séjour dont
  // la fiche ne sait pas), comportement M-09 intact.
  if (document.body.dataset.guestLang) return;

  let pref = null;
  try { pref = localStorage.getItem(LANG_KEY); } catch (_) { /* privé */ }
  if (!pref) {
    const nav = (navigator.language || "").slice(0, 2).toLowerCase();
    if (available.has(nav)) pref = nav;
  }
  if (pref && available.has(pref) && pref !== current) {
    location.replace("?lang=" + encodeURIComponent(pref));  // recharge en SSR
  }
}

// ── Service worker (hors-ligne + PWA) ────────────────────────────────────────
function initPwa() {
  if (!("serviceWorker" in navigator)) return;
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/guide/sw.js", { scope: "/" })
      .then(() => navigator.serviceWorker.ready)
      .then((reg) => {
        // Hors-ligne complet (M-10) : à la 1re visite EN LIGNE, demander au SW
        // de pré-charger les tuiles de la zone du logement (en tâche de fond).
        const P = GUIDE.property || {};
        if (navigator.onLine && reg.active && P.lat != null && P.lon != null) {
          reg.active.postMessage({ type: "prefetch-tiles", lat: P.lat, lon: P.lon });
        }
      })
      .catch(() => { /* non bloquant */ });
  });
}

// Installation PWA (V2-54 Mission C) — RÉSERVÉE au guide voyageur (data-guest-guide) :
// bouton natif via beforeinstallprompt (Chrome/Android), repli iOS (Safari ne le
// déclenche jamais → instructions « Sur l'écran d'accueil »). Libellés servis par le
// SSR (data-install-*, 7 langues). N'altère jamais un guide propriétaire.
let _deferredInstall = null;
function initInstall() {
  if (document.body.dataset.guestGuide !== "1") return;
  if (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) return;
  const cta = document.body.dataset.installCta || "Installer";
  const iosHint = document.body.dataset.installIos || "";

  const bar = document.createElement("div");
  bar.className = "install-bar";
  bar.style.cssText = "position:fixed;left:0;right:0;bottom:0;z-index:1200;padding:10px 14px;"
    + "background:#0E5A73;color:#fff;display:none;align-items:center;justify-content:center;"
    + "gap:10px;box-shadow:0 -2px 8px rgba(0,0,0,.2);font-size:15px";
  const close = document.createElement("button");
  close.textContent = "✕";
  close.setAttribute("aria-label", "×");
  close.style.cssText = "background:none;border:none;color:#fff;font-size:18px;cursor:pointer";
  close.onclick = () => { bar.style.display = "none"; };
  bar.appendChild(close);
  document.body.appendChild(bar);

  const showButton = () => {
    bar.querySelectorAll(".ins-el").forEach((n) => n.remove());
    const btn = document.createElement("button");
    btn.className = "ins-el";
    btn.textContent = "⤓ " + cta;
    btn.style.cssText = "background:#fff;color:#0E5A73;border:none;border-radius:8px;"
      + "padding:8px 16px;font-weight:600;cursor:pointer";
    btn.onclick = async () => {
      if (!_deferredInstall) return;
      _deferredInstall.prompt();
      try { await _deferredInstall.userChoice; } catch (_) { /* ignore */ }
      _deferredInstall = null;
      bar.style.display = "none";
    };
    bar.insertBefore(btn, close);
    bar.style.display = "flex";
  };
  const showIos = () => {
    if (!iosHint) return;
    const span = document.createElement("span");
    span.className = "ins-el";
    span.textContent = iosHint;
    bar.insertBefore(span, close);
    bar.style.display = "flex";
  };

  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault(); _deferredInstall = e; showButton();
  });
  window.addEventListener("appinstalled", () => {
    _deferredInstall = null; bar.style.display = "none";
  });
  // iOS Safari : pas d'événement → repli instructions (une seule fois).
  const isIos = /iphone|ipad|ipod/i.test(navigator.userAgent);
  const isSafari = isIos && !/crios|fxios/i.test(navigator.userAgent);
  if (isSafari) showIos();
}

// ── Demander un service (V2-23b, §3.1) ───────────────────────────────────────
// Les sections « sur demande » portent un bouton rendu côté serveur (`.svc-request`
// avec ses libellés localisés en data-*). Ici on l'enrichit en petit formulaire :
// un message facultatif, puis POST vers `${apiBase}/requests` (ACTION du voyageur —
// invariant 4 intact). Sur un lien de séjour, `apiBase=/b/{stay_token}` rattache
// la demande au séjour du token côté serveur. Sans JS, le bouton reste inerte.
function initRequestService() {
  document.querySelectorAll(".svc-request").forEach((box) => {
    const btn = box.querySelector(".svc-request-btn");
    if (!btn) return;
    const L = box.dataset;
    const section = L.section || "";
    btn.addEventListener("click", () => openForm(box, btn, section, L));
  });
}

function openForm(box, btn, section, L) {
  if (box.querySelector(".svc-request-form")) return;   // déjà ouvert
  btn.hidden = true;
  const note = el("textarea", { class: "svc-note", rows: "2",
    placeholder: L.note || "", maxlength: "500" });
  const msg = el("div", { class: "svc-msg", hidden: true });
  const send = el("button", { type: "button", class: "svc-send" }, L.send || "Envoyer");
  const cancel = el("button", { type: "button", class: "svc-cancel btn-ghost" },
    L.cancel || "Annuler");
  const intro = L.intro ? el("p", { class: "svc-intro" }, L.intro) : null;
  const form = el("div", { class: "svc-request-form" }, intro, note,
    el("div", { class: "svc-actions" }, cancel, send));

  const finish = () => { form.remove(); btn.hidden = false; };
  cancel.addEventListener("click", finish);
  send.addEventListener("click", async () => {
    send.disabled = cancel.disabled = true;
    msg.hidden = true; msg.className = "svc-msg";
    try {
      const resp = await fetch(`${apiBase}/requests`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ section, note: note.value.trim() || null }),
      });
      if (!resp.ok) throw new Error(await detail(resp) || (L.error || "Erreur"));
      // Succès : on remplace le formulaire par un accusé de réception sobre.
      form.replaceWith(el("div", { class: "svc-done" }, L.sent || "Demande envoyée ✓"));
    } catch (e) {
      msg.textContent = e.message || L.error || "Envoi impossible.";
      msg.hidden = false;
      send.disabled = cancel.disabled = false;
    }
  });
  form.insertBefore(msg, form.querySelector(".svc-actions"));
  box.append(form);
  note.focus();
}

async function detail(resp) {
  try { const j = await resp.json(); return typeof j.detail === "string" ? j.detail : ""; }
  catch (_) { return ""; }
}

// ── Aperçu du guide voyageur (V2-102b) ───────────────────────────────────────
// À l'étape `preview`, le SSR pose `#preview-banner` (textes et rythme en data-*, AUCUNE
// chaîne ici). La page interroge `${apiBase}/data` : dès que `property.guest_stage` vaut
// `complete`, elle se RECHARGE (moyen le plus sûr : carte, sommaire, recherche, tout est
// reconstruit par le serveur ; l'URL garde `?lang=` et le hash garde l'onglet) et la
// confirmation « Votre guide est complet » s'affiche quelques secondes sur la page
// rechargée — son texte voyage par sessionStorage, le HTML du guide complet n'en porte
// rien. 404 = aperçu dépublié (échec de la génération) : le bandeau le dit, le contenu
// déjà affiché reste. Au-delà du délai maximal : arrêt, « rechargez la page ». Hors de
// l'étape `preview` (pas de bandeau) : AUCUNE interrogation.
const PREVIEW_DONE_KEY = "casaguide:preview-done";
// Écrit par la page d'attente du tunnel (voyageur.js) : jeton de la commande, pour que
// le lien du bandeau « aperçu dépublié » mène à SA page de suivi (repli : page de l'offre).
const GUEST_ORDER_KEY = "casaguide:guest-order";
const PREVIEW_DONE_MS = 6000;

function showPreviewDone() {
  let text = null;
  try {
    const raw = sessionStorage.getItem(PREVIEW_DONE_KEY);
    if (raw) {
      sessionStorage.removeItem(PREVIEW_DONE_KEY);
      const d = JSON.parse(raw);
      if (d && d.api === apiBase) text = d.text;
    }
  } catch (_) { /* stockage indisponible : pas de confirmation, rien de cassé */ }
  if (!text) return;
  const wrap = document.querySelector(".wrap") || document.body;
  const b = el("div", { class: "preview-banner pb-done", id: "preview-banner",
    role: "status", "aria-live": "polite" }, el("span", { class: "pb-text" }, text));
  wrap.prepend(b);
  setTimeout(() => b.remove(), PREVIEW_DONE_MS);
}

function initPreview() {
  const banner = document.getElementById("preview-banner");
  if (!banner) { showPreviewDone(); return; }
  const d = banner.dataset;
  const pollMs = Math.max(1, Number(d.pollS) || 5) * 1000;
  const maxMs = (Number(d.pollMaxS) || 0) * 1000;
  const started = Date.now();
  const text = banner.querySelector(".pb-text") || banner;
  let stopped = false;

  const say = (cls, msg, link) => {
    stopped = true;
    banner.classList.add(cls);
    text.textContent = msg || "";
    if (link) banner.append(link);
  };
  const tick = async () => {
    if (stopped) return;
    try {
      const resp = await fetch(`${apiBase}/data`, { cache: "no-store" });
      if (resp.status === 404) {
        let href = "/#/voyageur";
        try {
          const t = localStorage.getItem(GUEST_ORDER_KEY);
          if (t) href = `/#/voyageur/merci/${encodeURIComponent(t)}`;
        } catch (_) { /* privé : repli sur la page de l'offre */ }
        return say("pb-gone", d.gone, el("a", { href }, d.goneLink || ""));
      }
      if (resp.ok) {
        const data = await resp.json();
        const stage = data && data.property ? data.property.guest_stage : null;
        if (stage && stage !== "preview") {
          stopped = true;
          try {
            sessionStorage.setItem(PREVIEW_DONE_KEY,
              JSON.stringify({ api: apiBase, text: d.done || "" }));
          } catch (_) { /* privé : rechargement sans confirmation */ }
          window._previewReload();
          return;
        }
      }
    } catch (_) { /* hors ligne / transitoire : on réessaie au prochain tour */ }
    if (maxMs && Date.now() - started >= maxMs) {
      return say("pb-stalled", d.reload, null);
    }
    setTimeout(tick, pollMs);
  };
  setTimeout(tick, pollMs);
}
// Rechargement isolé (remplaçable par un harnais headless : `location.reload` n'est pas
// stubable).
window._previewReload = window._previewReload || (() => location.reload());

// ── Utilitaires DOM ──────────────────────────────────────────────────────────
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "style") node.setAttribute("style", v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children) if (c != null) node.append(c.nodeType ? c : document.createTextNode(c));
  return node;
}
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ── Démarrage ────────────────────────────────────────────────────────────────
initLang();
initPreview();        // V2-102b : aperçu → guide complet (rien hors de l'étape `preview`)
initMap();
initSituationMap();
initMedallion();      // V2-72 : médaillon pays DANS la carte « Autour » (guide voyageur)
initEmergencyMap();   // V2-61 : enregistre le bâtisseur paresseux (aucune carte tant
                      // que l'onglet Urgences n'est pas activé — discipline V2-53e)
initTabs();
initChips();
initBackToServices();
initServiceFacts();
initCategoryLists();
// Recherche dans le guide (V2-33 volet 2) : après initTabs (utilise _activateTab)
// et initCategoryLists (le dépliage des listes), AVANT initSecrets (l'index se
// construit sur le DOM SANS les secrets déchiffrés — ceux-ci arrivent après).
initSearch();
initCopy();
initSpeak();
initLightbox();
initSecrets();
initRequestService();
initPwa();
initInstall();
