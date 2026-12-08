/* Tactile ou pas ? Réglages d'essai lus dans l'adresse (V2-109b).

   Le sélecteur de pays fait main (V2-103/V2-109) ne marche pas au doigt sur un vrai iPhone,
   alors que le harnais qui rejoue l'ordre d'événements d'iOS est vert (8/12). On cesse d'en
   dépendre là où on ne peut pas l'essayer : au TACTILE, le système fournit le sélecteur
   (`<select>` natif) ; sur ordinateur, la liste avec recherche reste.

   Règle de détection : pointeur PRINCIPAL grossier, `matchMedia("(pointer: coarse)")`.
   Un ordinateur à écran tactile a une souris ou un pavé comme pointeur principal
   (`pointer: fine`) : il garde la liste avec recherche — le tactile secondaire ne compte
   pas (ce serait `any-pointer`). Sans `matchMedia` (navigateur hors d'âge) : repli sur
   `navigator.maxTouchPoints > 0`.

   Réglages d'essai, lus à l'ouverture de chaque écran, dans la requête de l'adresse
   (`/?picker=native#/voyageur/adresse` — survit à la navigation par ancre) OU dans la
   requête de l'ancre (`#/voyageur/adresse?picker=native`) :
     picker=native  force le `<select>` natif      picker=list  force la liste maison
     journal=1      affiche le journal d'événements à l'écran (`lib/eventlog.js`)
   Rien n'est mémorisé : sans le paramètre, le comportement par défaut revient. */

/** Valeur du paramètre `name` dans la requête de l'adresse ou de l'ancre, ou null. */
export function urlFlag(name, loc = globalThis.location) {
  if (!loc) return null;
  try {
    const fromSearch = new URLSearchParams(loc.search || "").get(name);
    if (fromSearch !== null) return fromSearch;
    const h = String(loc.hash || "");
    const i = h.indexOf("?");
    return i < 0 ? null : new URLSearchParams(h.slice(i + 1)).get(name);
  } catch (_) { return null; }
}

/** Décision PURE : "native" | "list". `param` = valeur de `picker` (ou null). */
export function decidePickerMode({ param, matchMedia, maxTouchPoints }) {
  const p = String(param || "").trim().toLowerCase();
  if (p === "native") return "native";
  if (p === "list") return "list";
  if (typeof matchMedia === "function") {
    try { return matchMedia("(pointer: coarse)").matches ? "native" : "list"; }
    catch (_) { /* repli ci-dessous */ }
  }
  return Number(maxTouchPoints) > 0 ? "native" : "list";
}

/** Rendu du sélecteur de pays pour CET appareil, réglage d'essai compris. */
export function pickerMode() {
  const w = globalThis;
  return decidePickerMode({
    param: urlFlag("picker"),
    matchMedia: typeof w.matchMedia === "function" ? w.matchMedia.bind(w) : null,
    maxTouchPoints: w.navigator ? w.navigator.maxTouchPoints : 0,
  });
}
