/* Journal d'événements à l'écran, pour diagnostiquer le TACTILE sans outils de
   développement (V2-109b ; resservira pour le repère au doigt, V2-110).

   ÉTEINT par défaut : ce module n'est même pas chargé sans `journal=1` dans l'adresse
   (`/?journal=1#/voyageur/adresse`, ou `#/voyageur/adresse?journal=1` ; cf.
   `lib/touchmode.js urlFlag`) — aucun nœud, aucun écouteur. Allumé, il liste en bas de
   page, horodatés, `pointerdown/up/cancel`, `touchstart/end/cancel`, `click`, `focus`,
   `blur`, `change`, avec la cible (balise, id, rôle, texte court). « Copier » met le
   journal dans le presse-papiers. Il n'enregistre RIEN (ni stockage, ni réseau) : tout
   vit dans cette page et disparaît avec elle. Le contenu d'un champ de saisie libre
   (adresse, e-mail…) n'est jamais affiché : seulement sa longueur.

   V2-110 — `watch(node, label)` observe un élément (la carte de placement) : en plus des
   types ci-dessus, `pointermove`, `touchmove` (au plus un par 200 ms et par type),
   `contextmenu`, `dragstart` ; chaque ligne porte l'étiquette rendue par `label(cible)`
   (« repère », « carte »), et, pour `touchstart`/`touchmove`/`contextmenu`/`dragstart`,
   si l'événement a été annulé (« annulé ») une fois tous les gestionnaires passés — c'est
   ce qui dit si iOS a encore la main. `note(texte)` ajoute une ligne libre (événements
   Leaflet). Les événements d'un élément observé ne sont pas notés deux fois. */

const TYPES = ["pointerdown", "pointerup", "pointercancel", "touchstart", "touchend",
               "touchcancel", "click", "focus", "blur", "change"];
const WATCH_TYPES = ["pointerdown", "pointermove", "pointerup", "pointercancel",
                     "touchstart", "touchmove", "touchend", "touchcancel",
                     "contextmenu", "dragstart", "click"];
const THROTTLED = new Set(["pointermove", "touchmove"]);
const CANCEL_INFO = new Set(["touchstart", "touchmove", "contextmenu", "dragstart"]);
const MOVE_EVERY_MS = 200;
const MAX_LINES = 400;
const PANEL_ID = "evlog";

function short(s, n = 28) {
  s = String(s || "").replace(/\s+/g, " ").trim();
  return s.length > n ? s.slice(0, n - 1) + "…" : s;
}

/** Description courte d'une cible : `select#country-pick-1[combobox] "Suisse (CH)"`. */
export function describeTarget(t) {
  if (!t || t.nodeType !== 1) return t === document ? "document" : t === window ? "window" : String(t);
  let d = t.tagName.toLowerCase();
  if (t.id) d += "#" + t.id;
  else if (t.classList && t.classList.length) d += "." + [...t.classList].slice(0, 2).join(".");
  const role = t.getAttribute("role");
  if (role) d += "[" + role + "]";
  let text;
  if (t.tagName === "SELECT") {
    const o = t.options[t.selectedIndex];
    text = "value=" + (t.value || "∅") + (o ? " " + o.textContent : "");
  } else if (t.tagName === "INPUT" || t.tagName === "TEXTAREA") {
    // Le pays (combobox) est utile au diagnostic ; le reste est une saisie personnelle.
    text = role === "combobox" ? "value=" + (t.value || "∅")
      : (t.type || "text") + " len=" + String(t.value || "").length;
  } else {
    text = t.textContent;
  }
  text = short(text);
  return text ? `${d} "${text}"` : d;
}

function stamp(d) {
  const p = (n, k = 2) => String(n).padStart(k, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
}

/** Installe le journal (une seule fois par page). Rend { node, lines, uninstall }. */
export function installEventLog({ header = [] } = {}) {
  const existing = document.getElementById(PANEL_ID);
  if (existing && existing.__evlog) return existing.__evlog;

  const lines = [];
  let last = 0;
  const panel = document.createElement("div");
  panel.id = PANEL_ID;
  panel.setAttribute("aria-label", "Journal d'événements");
  panel.style.cssText = "position:fixed;left:0;right:0;bottom:0;z-index:99999;" +
    "background:rgba(20,28,34,.94);color:#e8f0f2;font:11px/1.35 ui-monospace,Menlo,monospace;" +
    "border-top:2px solid #0E5A73;max-height:38vh;display:flex;flex-direction:column";
  const bar = document.createElement("div");
  bar.style.cssText = "display:flex;gap:6px;align-items:center;padding:6px 8px;flex:none";
  const title = document.createElement("strong");
  title.textContent = "Journal";
  title.style.cssText = "flex:1;font-size:12px";
  const mkBtn = (label) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.style.cssText = "font:600 12px system-ui,sans-serif;padding:6px 10px;border-radius:6px;" +
      "border:1px solid #6b8a94;background:#0E5A73;color:#fff";
    return b;
  };
  const copyBtn = mkBtn("Copier");
  const clearBtn = mkBtn("Vider");
  const foldBtn = mkBtn("Réduire");
  const pre = document.createElement("pre");
  pre.style.cssText = "margin:0;padding:0 8px 8px;overflow:auto;white-space:pre-wrap;" +
    "word-break:break-all;flex:1;-webkit-overflow-scrolling:touch";
  bar.append(title, copyBtn, clearBtn, foldBtn);
  panel.append(bar, pre);

  const render = () => {
    pre.textContent = lines.join("\n");
    pre.scrollTop = pre.scrollHeight;
  };
  const add = (s) => {
    lines.push(s);
    if (lines.length > MAX_LINES) lines.splice(0, lines.length - MAX_LINES);
    if (!pre.hidden) render();
  };
  const watched = [];                               // [{ node, label }]
  const watchedBy = (t) => watched.find((w) => t && t.nodeType === 1 && w.node.contains(t));

  const line = (e, tag = "") => {
    const now = new Date();
    const t = performance.now();
    const delta = last ? "+" + Math.round(t - last) : "";
    last = t;
    let extra = "";
    if (e.pointerType !== undefined && e.type.startsWith("pointer"))
      extra = ` ${e.pointerType} (${Math.round(e.clientX)},${Math.round(e.clientY)})`;
    else if (e.type.startsWith("touch"))
      extra = ` touches=${e.touches ? e.touches.length : "?"}`;
    else if (e.type === "click")
      extra = ` (${Math.round(e.clientX)},${Math.round(e.clientY)})${e.isTrusted ? "" : " synth"}`;
    else if ((e.type === "focus" || e.type === "blur") && e.relatedTarget)
      extra = " → " + describeTarget(e.relatedTarget);
    return `${stamp(now)} ${delta.padStart(6)} ${e.type.padEnd(13)} ${tag}${describeTarget(e.target)}${extra}`;
  };
  const onEvent = (e) => {
    if (panel.contains(e.target)) return;           // le journal ne se journalise pas
    if (WATCH_TYPES.includes(e.type) && watchedBy(e.target)) return;   // noté par `watch`
    add(line(e));
  };
  // Phase de capture sur `document` : on voit l'événement AVANT tout gestionnaire de la
  // page (et `focus`/`blur`, qui ne remontent pas, sont vus en capture). Passifs : le
  // journal n'empêche jamais un défilement.
  for (const type of TYPES) document.addEventListener(type, onEvent, { capture: true, passive: true });

  copyBtn.addEventListener("click", async () => {
    const text = lines.join("\n");
    let ok = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        ok = true;
      }
    } catch (_) { /* repli ci-dessous */ }
    if (!ok) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
      panel.appendChild(ta);
      ta.select();
      try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
      ta.remove();
    }
    copyBtn.textContent = ok ? "Copié ✓" : "Échec";
    setTimeout(() => { copyBtn.textContent = "Copier"; }, 1500);
  });
  clearBtn.addEventListener("click", () => { lines.length = 0; last = 0; render(); });
  foldBtn.addEventListener("click", () => {
    pre.hidden = !pre.hidden;
    foldBtn.textContent = pre.hidden ? "Déplier" : "Réduire";
    if (!pre.hidden) render();
  });

  document.body.appendChild(panel);
  const pad = document.body.style.paddingBottom;
  document.body.style.paddingBottom = "40vh";      // la page reste lisible au-dessus
  header.forEach((h) => add("# " + h));

  const note = (text) => {
    const t = performance.now();
    const delta = last ? "+" + Math.round(t - last) : "";
    last = t;
    add(`${stamp(new Date())} ${delta.padStart(6)} ${text}`);
  };
  const watch = (node, label = () => "") => {
    const lastMove = {};
    const onWatched = (e) => {
      if (THROTTLED.has(e.type)) {
        const t = performance.now();
        if (lastMove[e.type] && t - lastMove[e.type] < MOVE_EVERY_MS) return;
        lastMove[e.type] = t;
      }
      const s = line(e, "[" + (label(e.target) || "?") + "] ");
      add(s);
      // Annulé ou non : lu APRÈS tous les gestionnaires (la capture passe avant eux).
      if (CANCEL_INFO.has(e.type)) {
        setTimeout(() => {
          const i = lines.lastIndexOf(s);
          if (i >= 0) { lines[i] = s + (e.defaultPrevented ? " annulé" : " NON annulé") +
                                       (e.cancelable === false ? " (non annulable)" : "");
                        if (!pre.hidden) render(); }
        }, 0);
      }
    };
    const w = { node };
    watched.push(w);
    w.label = label;
    for (const type of WATCH_TYPES) node.addEventListener(type, onWatched, { capture: true, passive: true });
    return () => {
      for (const type of WATCH_TYPES) node.removeEventListener(type, onWatched, { capture: true });
      const i = watched.indexOf(w);
      if (i >= 0) watched.splice(i, 1);
    };
  };

  const api = {
    node: panel, lines, note, watch,
    uninstall() {
      for (const type of TYPES) document.removeEventListener(type, onEvent, { capture: true });
      document.body.style.paddingBottom = pad;
      panel.remove();
    },
  };
  panel.__evlog = api;
  return api;
}
