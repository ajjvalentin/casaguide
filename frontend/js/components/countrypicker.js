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
   préchoisi ; formulaire de demande prérempli). `required` (défaut vrai). */

import { el } from "../ui.js";
import { countryList, searchCountries, exactCountry } from "../lib/countries.js";

let SEQ = 0;

export function countryPicker({ lang, placeholder, noMatch, codes, required = true }) {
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
      // pointerdown + preventDefault : le champ garde le focus (pas de blur avant le choix)
      li.addEventListener("pointerdown", (e) => { e.preventDefault(); });
      li.addEventListener("click", () => pick(c));
      listbox.appendChild(li);
    });
    listbox.classList.remove("hidden");
    input.setAttribute("aria-expanded", "true");
    setActive(shown.length && input.value.trim() ? 0 : -1);
  }

  function close() {
    listbox.classList.add("hidden");
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    active = -1;
  }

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
  input.addEventListener("blur", () => {
    close();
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
