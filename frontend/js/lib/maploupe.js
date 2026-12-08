/* Repère au doigt et loupe de placement (V2-110).

   Constat d'André (8/12, iPhone, Safari) : le doigt posé sur le repère ouvrait le menu
   d'image d'iOS (« Partager / Enregistrer dans Photos / Copier le sujet ») et le repère
   ne glissait pas. Deux causes, lues dans Leaflet 1.9.4 :
     1. l'icône par défaut est une balise <img> ; leaflet.css lui retire la sélection et le
        glisser (`-webkit-user-drag`) mais PAS `-webkit-touch-callout` → appui long = menu
        d'image ;
     2. dans la page, la carte a `dragging: false` (V2-108) ; Leaflet pose alors sur le
        conteneur `touch-action: pan-x pan-y`, hérité par le repère : au premier mouvement
        du doigt, le navigateur fait défiler la PAGE ; le `preventDefault` que Leaflet
        appelle ensuite sur `touchmove` (après 3 px) arrive trop tard.
   Correction : le repère n'est plus une image (`L.divIcon`, SVG en ligne, même goutte
   bleue à point blanc, pointe = point envoyé) ; sa zone de prise fait 48 × 56 px ; il
   porte `touch-action: none` (CSS) et annule lui-même `touchstart`/`touchmove` (ni
   défilement, ni loupe système, ni sélection, ni menu), `contextmenu`, `dragstart`,
   `selectstart`. Le glissement reste celui de Leaflet (L.Draggable, `touchstart` →
   `touchmove` sur document → `dragend`).

   La loupe : PAS une seconde carte Leaflet. Un encart rond de 132 px affiche les tuiles
   de la même source au zoom de la carte + 2 (plafonné au zoom maximal des tuiles ; au-delà,
   mise à l'échelle), centrées sur la pointe du repère ; au plus 2 × 2 tuiles visibles
   (132 px < 256 px), créées à la demande et réutilisées pendant le glissement. Elle
   n'existe que pendant un glissement AU DOIGT (ou au stylet) ; à la souris, seulement si
   `LOUPE.withMouse` vaut true. `pointer-events: none`, `aria-hidden`.

   Fonctions pures (`loupeZoom`, `loupeTiles`, `loupePlacement`) testées sous Node
   (frontend-tests/maploupe.test.mjs) ; le reste se monte dans le cadre de la carte. */

export const LOUPE = {
  size: 132,          // diamètre de l'encart (px)
  zoomPlus: 2,        // niveaux de zoom de plus que la carte
  gap: 64,            // entre la pointe du repère et le bas de l'encart (doigt + tête du repère)
  sideGap: 44,        // entre la pointe et l'encart quand il bascule sur le côté
  margin: 6,          // marge minimale au bord de la carte
  withMouse: false,   // RÉGLAGE : true → loupe aussi quand on déplace le repère à la souris
};

const TILE = 256;

/** Zoom des tuiles de la loupe et mise à l'échelle restante. */
export function loupeZoom(mapZoom, maxZoom, plus = LOUPE.zoomPlus) {
  const target = mapZoom + plus;
  const z = Math.max(0, Math.min(Math.round(target), maxZoom));
  return { z, scale: Math.pow(2, target - z) };
}

/** Tuiles nécessaires pour un encart `size` centré sur le pixel monde (px, py) au zoom z,
 *  affiché à l'échelle `scale`. Rend [{ x, y, left, top }] (position dans l'encart). */
export function loupeTiles(px, py, scale, size, z) {
  const half = size / 2 / scale;
  const n = Math.pow(2, z);
  const out = [];
  const x0 = Math.floor((px - half) / TILE), x1 = Math.floor((px + half - 1e-6) / TILE);
  const y0 = Math.floor((py - half) / TILE), y1 = Math.floor((py + half - 1e-6) / TILE);
  for (let ty = y0; ty <= y1; ty++) {
    if (ty < 0 || ty >= n) continue;
    for (let tx = x0; tx <= x1; tx++) {
      out.push({ x: ((tx % n) + n) % n, y: ty,
                 left: (tx * TILE - px) * scale + size / 2,
                 top: (ty * TILE - py) * scale + size / 2 });
    }
  }
  return out;
}

/** Place l'encart (coin haut-gauche) dans un cadre w × h, pour une pointe en (x, y).
 *  Au-dessus du doigt ; près d'un bord latéral, décalé vers l'intérieur ; près du bord
 *  haut, sur le côté. Jamais hors du cadre. side : above | above-left | above-right |
 *  left | right. */
export function loupePlacement({ x, y, w, h, size = LOUPE.size, gap = LOUPE.gap,
                                 sideGap = LOUPE.sideGap, margin = LOUPE.margin }) {
  let side, left, top;
  if (y - gap - size >= margin) {
    side = "above";
    top = y - gap - size;
    left = x - size / 2;
    if (left < margin) { side = "above-right"; left = x + sideGap / 2; }
    else if (left + size > w - margin) { side = "above-left"; left = x - sideGap / 2 - size; }
  } else {
    side = x < w / 2 ? "right" : "left";
    left = side === "right" ? x + sideGap : x - sideGap - size;
    top = y - size / 2 - gap / 2;
  }
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(v, hi));
  left = clamp(left, margin, Math.max(margin, w - size - margin));
  top = clamp(top, margin, Math.max(margin, h - size - margin));
  return { left, top, side };
}

// ── Repère ────────────────────────────────────────────────────────────────────
// Boîte 48 × 56 ; la goutte (25 × 41, celle de Leaflet) est centrée, pointe en (24, 50).
export const PIN = { w: 48, h: 56, tipX: 24, tipY: 50 };
const PIN_SVG =
  `<svg xmlns="http://www.w3.org/2000/svg" width="${PIN.w}" height="${PIN.h}" viewBox="0 0 48 56" focusable="false" aria-hidden="true">` +
  `<ellipse cx="27" cy="50" rx="9" ry="3.2" fill="rgba(0,0,0,.28)"/>` +
  `<path d="M24 10C17.65 10 12.5 15.15 12.5 21.5c0 8.6 11.5 28.5 11.5 28.5S35.5 30.1 35.5 21.5C35.5 15.15 30.35 10 24 10z" fill="#2A81CB" stroke="#24689E" stroke-width="1.3"/>` +
  `<circle cx="24" cy="21.5" r="4.7" fill="#fff"/></svg>`;

/** Icône du repère : un <div> + SVG en ligne, jamais une image aux yeux d'iOS. */
export function pinIcon(L) {
  return L.divIcon({ className: "voyageur-pin", html: PIN_SVG,
                     iconSize: [PIN.w, PIN.h], iconAnchor: [PIN.tipX, PIN.tipY] });
}

/** Garde-fous tactiles du repère. Rend un lecteur du type du dernier pointeur posé
 *  ("mouse" | "touch" | "pen" | null). */
export function guardPin(pin) {
  let last = null;
  const cancel = (e) => { if (e.cancelable) e.preventDefault(); };
  pin.addEventListener("pointerdown", (e) => { last = e.pointerType || last; });
  pin.addEventListener("touchstart", (e) => { last = "touch"; cancel(e); }, { passive: false });
  pin.addEventListener("touchmove", cancel, { passive: false });
  pin.addEventListener("contextmenu", (e) => { if (last !== "mouse") cancel(e); });
  pin.addEventListener("dragstart", cancel);
  pin.addEventListener("selectstart", cancel);
  return () => last;
}

// ── Loupe ─────────────────────────────────────────────────────────────────────
/** Monte la loupe dans `frame` (le cadre de la carte, même origine que le canevas).
 *  `map` : la carte Leaflet ; `url` : gabarit des tuiles ({z}/{x}/{y}). */
export function createLoupe(frame, map, { url, maxZoom }) {
  const node = document.createElement("div");
  node.className = "voyageur-loupe";
  node.setAttribute("aria-hidden", "true");
  node.hidden = true;
  const layer = document.createElement("div");
  layer.className = "voyageur-loupe-tiles";
  const cross = document.createElement("div");
  cross.className = "voyageur-loupe-cross";
  node.append(layer, cross);
  frame.appendChild(node);

  const imgs = new Map();          // "z/x/y" → <img>, gardées le temps de la page
  let seen = new Set();            // tuiles montrées pendant le glissement en cours
  let raf = 0, pending = null;
  const stats = { drags: 0, lastDragTiles: 0, created: 0 };

  const render = (ll) => {
    const { z, scale } = loupeZoom(map.getZoom(), maxZoom);
    const p = map.project(ll, z);
    const want = loupeTiles(p.x, p.y, scale, LOUPE.size, z);
    const keep = new Set();
    for (const t of want) {
      const key = `${z}/${t.x}/${t.y}`;
      let img = imgs.get(key);
      if (!img) {
        img = document.createElement("img");
        img.alt = "";
        img.draggable = false;
        img.decoding = "async";
        img.src = url.replace("{z}", z).replace("{x}", t.x).replace("{y}", t.y);
        imgs.set(key, img);
        layer.appendChild(img);
        stats.created++;
      }
      img.style.width = img.style.height = TILE * scale + "px";
      img.style.transform = `translate(${t.left}px, ${t.top}px)`;
      img.hidden = false;
      keep.add(img);
      seen.add(key);
    }
    for (const img of imgs.values()) if (!keep.has(img)) img.hidden = true;
    const cp = map.latLngToContainerPoint(ll);
    const pl = loupePlacement({ x: cp.x, y: cp.y, w: frame.clientWidth, h: frame.clientHeight });
    node.style.transform = `translate(${pl.left}px, ${pl.top}px)`;
    node.dataset.side = pl.side;
    node.dataset.zoom = String(z);
    node.dataset.scale = String(scale);
    stats.lastDragTiles = seen.size;
  };

  return {
    node, stats,
    show(ll) {
      seen = new Set();
      stats.drags++;
      node.hidden = false;
      render(ll);
    },
    move(ll) {                       // une mise à jour par image affichée, pas plus
      if (node.hidden) return;
      pending = ll;
      if (!raf) raf = requestAnimationFrame(() => { raf = 0; if (!node.hidden) render(pending); });
    },
    hide() {
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      node.hidden = true;
    },
    destroy() { this.hide(); node.remove(); imgs.clear(); },
  };
}
