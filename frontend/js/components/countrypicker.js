/* Sélecteur de pays avec recherche (V2-103) — combobox ARIA, sans bibliothèque.

   Le client tape quelques lettres du NOM (« irl », « united ») ou le code (« IE ») ; la
   liste se filtre ; il choisit à la souris, au doigt ou au clavier (↓ ↑ Entrée Échap).
   Chaque pays s'affiche « Nom (CODE) » dans la langue de la page. AUCUN pays préchoisi.

   `picker.code` = le code ISO à deux lettres CHOISI (majuscules), ou "" :
   – un choix dans la liste fixe le code ;
   – une saisie qui désigne un pays sans ambiguïté (code exact, nom exact, libellé complet)
     vaut choix (`exactCountry`) — jamais une devinette sur un début de nom ;
   – modifier le texte après un choix l'annule.

   V2-106 : `codes` restreint la liste (pays OUVERTS lus sur le serveur ; absent = tous
   les pays) ; `picker.choose(code)` choisit un pays par programme (un seul pays ouvert →
   préchoisi ; formulaire de demande prérempli). `required` (défaut vrai).

   V2-109 — la liste ne se ferme JAMAIS « parce que le champ a perdu le focus ». Sur iPhone
   (Safari), toucher une ligne fait perdre le focus au champ AVANT le `click` (le
   `preventDefault` du `pointerdown` n'y retient pas le focus) : l'ancien `blur → close()`
   masquait la liste, et le clic tombait sur ce qu'il y avait dessous. Désormais la liste
   se ferme sur : un choix ; Échap / Tab ; un appui qui commence HORS du sélecteur (champ
   + liste) ; un focus parti vers un AUTRE élément focalisable hors du sélecteur (clavier,
   lecteur d'écran). Un appui commencé dans la liste ne la ferme jamais avant que le choix
   soit traité. Au doigt, seul un toucher SANS déplacement choisit : un geste qui fait
   défiler la liste (pointermove > SLOP, liste défilée de plus de SLOP entre l'appui et le
   clic, `pointercancel`) ne choisit rien. Le défilement se MESURE (`scrollTop` à l'appui
   et au clic) : l'événement `scroll` est asynchrone et un défilement programmé (ligne
   active ramenée en vue) arriverait pendant l'appui.

   V2-109b — AU TACTILE, un `<select>` NATIF. Le correctif V2-109 (harnais vert) n'a rien
   changé sur un vrai iPhone : la cause réelle est inconnue, et on ne corrige pas une
   troisième fois à l'aveugle un composant fait main. Pointeur principal grossier
   (`lib/touchmode.js pickerMode`) → `nativePicker` : le système ouvre sa roulette ou sa
   liste, AUCUN gestionnaire de toucher. MÊME interface (`node`, `input` = le `<select>`,
   `codes`, `choose`, `code`) : l'appelant ne distingue pas les deux rendus. Première
   option vide = `placeholder` (« Choisir un pays ») ; libellés « Nom (CODE) » triés par
   nom (`countryList`). Réglage d'essai : `?picker=native` / `?picker=list`. */

import { el } from "../ui.js";
import { countryList, searchCountries, exactCountry } from "../lib/countries.js";
import { pickerMode } from "../lib/touchmode.js";

let SEQ = 0;

export function countryPicker(opts) {
  return pickerMode() === "native" ? nativePicker(opts) : listPicker(opts);
}

// Rendu tactile (V2-109b) : le sélecteur du système. Le `change` est celui du navigateur
// (un choix = un `change`) ; `choose(code)` en émet un, comme la liste maison.
function nativePicker({ lang, placeholder, codes, required = true }) {
  const list = countryList(lang, codes ? { codes } : {});
  const id = `country-pick-${++SEQ}`;
  const select = el("select", { id, class: "country-select", required: required ? true : null },
    el("option", { value: "" }, placeholder || ""),
    ...list.map((c) => el("option", { value: c.code }, c.label)));
  const wrap = el("div", { class: "combo combo-native" }, select);
  select.addEventListener("change", () => {
    if (select.value) select.classList.remove("input-error");
  });
  return {
    node: wrap,
    input: select,
    /** Codes proposés par ce sélecteur (après restriction). */
    codes: list.map((c) => c.code),
    /** Choisit un pays de la liste par son code ; faux si le code n'y est pas. */
    choose(code) {
      const c = list.find((x) => x.code === String(code || "").toUpperCase());
      if (!c) return false;
      select.value = c.code;
      select.classList.remove("input-error");
      select.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    },
    /** Code ISO à deux lettres choisi (majuscules), ou "" si aucun pays n'est choisi. */
    get code() { return select.value || ""; },
  };
}

function listPicker({ lang, placeholder, noMatch, codes, required = true }) {
  const list = countryList(lang, codes ? { codes } : {});
  const id = `country-pick-${++SEQ}`;
  const listbox = el("ul", { class: "combo-list hidden", role: "listbox", id: `${id}-list` });
  const input = el("input", {
    type: "text", id, role: "combobox", autocomplete: "off", autocapitalize: "off",
    spellcheck: "false", placeholder, required: required ? true : null,
    "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": `${id}-list`,
  });
  const wrap = el("div", { class: "combo" }, input, listbox);

  let chosen = null;        // pays choisi dans la liste
  let shown = [];           // pays affichés
  let active = -1;          // index actif (clavier)

  const MAX = 60;           // la liste complète reste rapide ; au-delà, on affine en tapant
  const SLOP = 10;          // px : au-delà, un geste du doigt est un défilement, pas un choix

  // Appui en cours commencé DANS la liste (V2-109) : tant qu'il n'est pas soldé (click,
  // pointercancel, ou nouvel appui), la sortie du champ ne ferme rien et ne devine rien.
  let press = null;         // { x, y, top, touch, moved }

  function setActive(i) {
    const items = listbox.children;
    if (active >= 0 && items[active]) items[active].setAttribute("aria-selected", "false");
    active = i;
    if (active >= 0 && items[active] && items[active].getAttribute("role") === "option") {
      items[active].setAttribute("aria-selected", "true");
      input.setAttribute("aria-activedescendant", items[active].id);
      items[active].scrollIntoView({ block: "nearest" });
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  function open() {
    const q = chosen && input.value === chosen.label ? "" : input.value;
    shown = searchCountries(list, q);
    listbox.textContent = "";
    if (!shown.length) {
      listbox.appendChild(el("li", { class: "combo-empty", "aria-disabled": "true" }, noMatch));
    }
    shown.slice(0, MAX).forEach((c) => {
      const li = el("li", {
        role: "option", id: `${id}-opt-${c.code}`, "aria-selected": "false",
        "data-code": c.code, class: chosen && chosen.code === c.code ? "is-chosen" : null,
      }, c.label);
      // pointerdown + preventDefault : à la souris, le champ garde le focus. Au doigt sur
      // iOS, il le perd quand même : la fermeture ne dépend donc plus du focus (V2-109).
      li.addEventListener("pointerdown", (e) => { e.preventDefault(); });
      li.addEventListener("click", () => {
        const moved = !!press && (press.moved || Math.abs(listbox.scrollTop - press.top) > SLOP);
        press = null;
        if (!moved) pick(c);     // un défilement au doigt ne choisit rien
      });
      listbox.appendChild(li);
    });
    listbox.classList.remove("hidden");
    input.setAttribute("aria-expanded", "true");
    setActive(shown.length && input.value.trim() ? 0 : -1);
    document.addEventListener("pointerdown", onDocPointerDown, true);
  }

  function close() {
    listbox.classList.add("hidden");
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    active = -1;
    press = null;
    document.removeEventListener("pointerdown", onDocPointerDown, true);
  }

  // Sortie du sélecteur : la liste se ferme, une saisie EXACTE vaut choix.
  function leave() {
    close();
    if (!chosen) {
      const c = exactCountry(list, input.value);
      if (c) pick(c);
    }
  }

  // Appui n'importe où dans la page (phase de capture, actif seulement liste ouverte).
  function onDocPointerDown(e) {
    if (!wrap.isConnected) { close(); return; }
    if (wrap.contains(e.target)) {
      press = listbox.contains(e.target)
        ? { x: e.clientX, y: e.clientY, top: listbox.scrollTop, touch: e.pointerType !== "mouse",
            moved: false }
        : null;
      return;
    }
    press = null;
    leave();                 // appui HORS du sélecteur
  }

  // Un geste du doigt qui bouge, fait défiler la liste ou est repris par le navigateur
  // n'est pas un choix.
  listbox.addEventListener("pointermove", (e) => {
    if (press && press.touch && !press.moved &&
        Math.hypot(e.clientX - press.x, e.clientY - press.y) > SLOP) press.moved = true;
  });
  listbox.addEventListener("pointercancel", () => { if (press) press.moved = true; });

  function pick(c) {
    chosen = c;
    input.value = c.label;
    input.classList.remove("input-error");
    close();
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  input.addEventListener("input", () => { chosen = null; open(); });
  input.addEventListener("focus", () => open());
  input.addEventListener("click", () => { if (listbox.classList.contains("hidden")) open(); });
  input.addEventListener("keydown", (e) => {
    const n = Math.min(shown.length, MAX);
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (listbox.classList.contains("hidden")) open();
      else if (n) setActive(active < n - 1 ? active + 1 : 0);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (n) setActive(active > 0 ? active - 1 : n - 1);
    } else if (e.key === "Enter") {
      if (!listbox.classList.contains("hidden") && active >= 0 && shown[active]) {
        e.preventDefault();
        pick(shown[active]);
      }
    } else if (e.key === "Escape") {
      if (!listbox.classList.contains("hidden")) { e.preventDefault(); close(); }
    } else if (e.key === "Tab") {
      close();
    }
  });
  // Sortie du champ (V2-109) : jamais de fermeture pendant un appui commencé dans la liste
  // (iOS : le blur précède le click). Focus parti vers un autre élément hors du sélecteur
  // (clavier, lecteur d'écran) → on quitte, comme avant. Focus perdu sans destination
  // (clavier virtuel replié, appui sur une zone inerte) → la saisie exacte est reconnue ;
  // la liste, elle, se fermera sur l'appui hors du sélecteur.
  input.addEventListener("blur", (e) => {
    if (press) return;
    const to = e.relatedTarget;
    if (to && !wrap.contains(to)) { leave(); return; }
    if (!chosen) {
      const c = exactCountry(list, input.value);
      if (c) pick(c);
    }
  });

  return {
    node: wrap,
    input,
    /** Codes proposés par ce sélecteur (après restriction). */
    codes: list.map((c) => c.code),
    /** Choisit un pays de la liste par son code ; faux si le code n'y est pas. */
    choose(code) {
      const c = list.find((x) => x.code === String(code || "").toUpperCase());
      if (!c) return false;
      pick(c);
      return true;
    },
    /** Code ISO à deux lettres choisi (majuscules), ou "" si aucun pays n'est choisi. */
    get code() {
      if (chosen && input.value === chosen.label) return chosen.code;
      const c = exactCountry(list, input.value);
      return c ? c.code : "";
    },
  };
}
