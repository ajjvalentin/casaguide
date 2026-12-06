/* Liste des pays et recherche par nom (V2-103) — module PUR (aucun DOM), testé sous Node.

   Les NOMS viennent du navigateur (`Intl.DisplayNames`, dans la langue de la page) :
   aucune table de traductions à maintenir. Seuls les CODES sont listés ici — la liste
   ISO 3166-1 alpha-2 officielle (249 codes), plus « XK » (Kosovo, code d'usage, non ISO,
   déjà commandé par des clients et accepté par le géocodage — cf. V2-68c « Xërxë, XK »).

   Repli : navigateur sans `Intl.DisplayNames` (antérieur à Safari 14.1 / Chrome 81 /
   Firefox 86), ou code que le navigateur ne sait pas nommer → le pays s'affiche par son
   seul CODE (« IE ») et reste choisissable ; la recherche par code marche toujours.

   La liste est IDENTIQUE pour tous les pays (V2-103 §2.2) : elle ne lit JAMAIS la mémoire
   des pays refusés par la recherche web (V2-104), qui reste une affaire interne. */

export const ISO_ALPHA2 = (
  "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ " +
  "BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM " +
  "DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS " +
  "GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN " +
  "KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ " +
  "MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM " +
  "PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV " +
  "SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI " +
  "VN VU WF WS YE YT ZA ZM ZW"
).split(" ");

/** Codes proposés : ISO 3166-1 alpha-2 + XK (Kosovo, code d'usage). */
export const COUNTRY_CODES = [...ISO_ALPHA2, "XK"];

/** Minuscules, sans accents ni ponctuation (« États-Unis » → « etats unis »). */
export function normalize(s) {
  return String(s || "")
    .normalize("NFD").replace(/[̀-ͯ]/g, "")
    .toLowerCase()
    .replace(/ß/g, "ss")
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

/** Nommeur du navigateur pour `lang`, ou null s'il n'existe pas (navigateur ancien). */
function namer(lang) {
  try {
    if (typeof Intl === "undefined" || typeof Intl.DisplayNames !== "function") return null;
    const dn = new Intl.DisplayNames([lang], { type: "region", fallback: "none" });
    return (code) => {
      try {
        const n = dn.of(code);
        return n && n !== code ? n : null;
      } catch (_) { return null; }
    };
  } catch (_) { return null; }
}

/** Libellé affiché : « Irlande (IE) », ou « IE » si aucun nom n'est connu. */
export function countryLabel(c) {
  return c.name ? `${c.name} (${c.code})` : c.code;
}

/**
 * Liste des pays pour la langue `lang` : [{code, name|null, label, key}], triée par nom
 * (ordre alphabétique de la langue ; les pays sans nom, par code, en fin de liste).
 * `opts.displayNames` remplace le nommeur (tests du repli).
 * `opts.codes` (V2-106) RESTREINT la liste à ces codes — les pays OUVERTS lus sur le
 * serveur (`GET /api/guest-guides/countries`) ; absent = tous les pays (formulaire
 * « Mon pays n'est pas dans la liste »). Un code inconnu est gardé (nom du navigateur).
 */
export function countryList(lang, opts = {}) {
  const name = "displayNames" in opts ? opts.displayNames : namer(lang);
  const codes = Array.isArray(opts.codes)
    ? [...new Set(opts.codes.map((c) => String(c || "").trim().toUpperCase())
                           .filter((c) => /^[A-Z]{2}$/.test(c)))]
    : COUNTRY_CODES;
  const list = codes.map((code) => {
    const n = name ? name(code) : null;
    const c = { code, name: n };
    c.label = countryLabel(c);
    c.key = normalize(n || "");
    return c;
  });
  let coll;
  try { coll = new Intl.Collator(lang, { sensitivity: "base" }); } catch (_) { coll = null; }
  return list.sort((a, b) => {
    if (!!a.name !== !!b.name) return a.name ? -1 : 1;
    if (!a.name) return a.code < b.code ? -1 : 1;
    return coll ? coll.compare(a.name, b.name) : (a.key < b.key ? -1 : 1);
  });
}

/**
 * Pays qui correspondent à `query` (ni casse ni accents ; nom OU code à deux lettres).
 * Rang : code exact, puis nom qui commence par la saisie, puis un mot du nom qui commence
 * par la saisie, puis la saisie n'importe où dans le nom. Saisie vide → toute la liste.
 */
export function searchCountries(list, query) {
  const q = normalize(query);
  if (!q) return list.slice();
  const out = [];
  list.forEach((c, i) => {
    let rank = -1;
    if (q.length === 2 && c.code.toLowerCase() === q) rank = 0;
    else if (c.key.startsWith(q)) rank = 1;
    else if ((" " + c.key).includes(" " + q)) rank = 2;
    else if (c.key.includes(q)) rank = 3;
    if (rank >= 0) out.push({ c, rank, i });
  });
  return out.sort((a, b) => a.rank - b.rank || a.i - b.i).map((x) => x.c);
}

/**
 * Pays désigné SANS ambiguïté par une saisie : code exact (« ie »), nom exact
 * (« irlande ») ou libellé complet (« Irlande (IE) »). Sinon null — jamais de devinette.
 */
export function exactCountry(list, text) {
  const raw = String(text || "").trim();
  if (!raw) return null;
  const q = normalize(raw);
  return list.find((c) => normalize(c.label) === q)
    || (q.length === 2 && /^[a-z]{2}$/.test(q) ? list.find((c) => c.code.toLowerCase() === q) : null)
    || list.find((c) => c.key && c.key === q)
    || null;
}

/** Nom d'un pays dans la langue `lang` (« Espagne »), ou son code s'il est inconnu. */
export function countryName(code, lang, opts = {}) {
  const name = "displayNames" in opts ? opts.displayNames : namer(lang);
  return (name && name(code)) || code;
}

/**
 * « Espagne et Suisse » : noms des pays `codes` dans la langue `lang`, triés par nom et
 * liés comme une énumération de la langue (`Intl.ListFormat` ; repli : virgules).
 */
export function countryNamesList(codes, lang, opts = {}) {
  const names = countryList(lang, { ...opts, codes }).map((c) => c.name || c.code);
  try {
    if (typeof Intl !== "undefined" && typeof Intl.ListFormat === "function") {
      return new Intl.ListFormat([lang], { style: "long", type: "conjunction" }).format(names);
    }
  } catch (_) { /* repli */ }
  return names.join(", ");
}
