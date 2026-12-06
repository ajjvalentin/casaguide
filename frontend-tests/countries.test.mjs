/* Liste des pays et recherche par nom (V2-103) — module PUR frontend/js/lib/countries.js.
   Les noms viennent d'Intl.DisplayNames (ICU de Node, le même moteur de noms que Chrome).
   Exécuter : node --test frontend-tests/*.test.mjs */

import { test } from "node:test";
import assert from "node:assert/strict";
import {
  ISO_ALPHA2, COUNTRY_CODES, countryList, searchCountries, exactCountry, normalize,
  countryNamesList,
} from "../frontend/js/lib/countries.js";

const first = (lang, q) => searchCountries(countryList(lang), q)[0];

test("la liste porte les 249 codes ISO 3166-1 alpha-2 (+ XK), sans doublon", () => {
  assert.equal(ISO_ALPHA2.length, 249);
  assert.equal(new Set(ISO_ALPHA2).size, 249);
  assert.ok(ISO_ALPHA2.every((c) => /^[A-Z]{2}$/.test(c)));
  assert.ok(COUNTRY_CODES.includes("XK"), "Kosovo (code d'usage) reste commandable");
});

test("tous les codes que le navigateur sait nommer sont dans la liste, nommés", () => {
  const dn = new Intl.DisplayNames(["fr"], { type: "region", fallback: "none" });
  const list = countryList("fr");
  const byCode = new Map(list.map((c) => [c.code, c]));
  for (const code of COUNTRY_CODES) {
    const n = dn.of(code);
    assert.ok(byCode.has(code), `${code} présent`);
    if (n && n !== code) assert.equal(byCode.get(code).name, n, `${code} nommé ${n}`);
  }
  assert.equal(list.length, COUNTRY_CODES.length);
});

test("affichage « Nom (CODE) » dans la langue de la page", () => {
  const ie = (lang) => countryList(lang).find((c) => c.code === "IE").label;
  assert.equal(ie("fr"), "Irlande (IE)");
  assert.equal(ie("en"), "Ireland (IE)");
  assert.equal(ie("es"), "Irlanda (IE)");
});

test("recherche : irl/ire/espa/IE/etats, casse et accents ignorés", () => {
  assert.equal(first("fr", "irl").label, "Irlande (IE)");
  assert.equal(first("en", "ire").label, "Ireland (IE)");
  assert.equal(first("es", "espa").label, "España (ES)");
  assert.equal(first("fr", "IE").code, "IE");
  assert.equal(first("fr", "ie").code, "IE");
  assert.equal(first("fr", "etats").label, "États-Unis (US)");
  assert.equal(first("fr", "ÉTATS").label, "États-Unis (US)");
  assert.equal(first("fr", "irlande").code, "IE");
  const united = searchCountries(countryList("en"), "united").map((c) => c.code);
  assert.deepEqual(united.slice(0, 3).sort(), ["AE", "GB", "US"]);
  assert.equal(searchCountries(countryList("fr"), "zzzz").length, 0);
  assert.equal(searchCountries(countryList("fr"), "").length, COUNTRY_CODES.length);
});

test("choix sans ambiguïté seulement : code, nom ou libellé exact — jamais un début", () => {
  const fr = countryList("fr");
  assert.equal(exactCountry(fr, "IE").code, "IE");
  assert.equal(exactCountry(fr, "irlande").code, "IE");
  assert.equal(exactCountry(fr, "Irlande (IE)").code, "IE");
  assert.equal(exactCountry(fr, "irl"), null);
  assert.equal(exactCountry(fr, ""), null);
  assert.equal(exactCountry(fr, "ZZ"), null);
});

test("repli sans Intl.DisplayNames : le pays s'affiche par son code, reste trouvable", () => {
  const list = countryList("fr", { displayNames: null });
  assert.equal(list.length, COUNTRY_CODES.length);
  const ie = list.find((c) => c.code === "IE");
  assert.equal(ie.label, "IE");
  assert.equal(searchCountries(list, "ie")[0].code, "IE");
  assert.equal(exactCountry(list, "ie").code, "IE");
});

test("normalize : minuscules, sans accents ni ponctuation", () => {
  assert.equal(normalize("  États-Unis "), "etats unis");
  assert.equal(normalize("Côte d’Ivoire"), "cote d ivoire");
});

test("la liste ne lit jamais la mémoire des pays refusés (V2-104)", async () => {
  const fs = await import("node:fs");
  const src = fs.readFileSync(new URL("../frontend/js/lib/countries.js", import.meta.url), "utf8")
    + fs.readFileSync(new URL("../frontend/js/components/countrypicker.js", import.meta.url), "utf8");
  assert.ok(!/fetch\(|\bapi\.|refus|web_search|import\s.*api\.js/i.test(src.replace(/\/\*[\s\S]*?\*\//g, "")),
    "aucun appel ni grisage dans le sélecteur");
});

// ── V2-106 : liste restreinte aux pays OUVERTS, énumération des noms ─────────

test("V2-106 : `codes` restreint la liste (casse, doublons et codes invalides ignorés)", () => {
  const l = countryList("fr", { codes: ["es", "CH", "ES", "", "IRL", null] });
  assert.deepEqual(l.map((c) => c.code), ["ES", "CH"]);           // triés par NOM : Espagne, Suisse
  assert.deepEqual(l.map((c) => c.label), ["Espagne (ES)", "Suisse (CH)"]);
  assert.equal(countryList("fr", { codes: [] }).length, 0);
  assert.equal(countryList("fr").length, COUNTRY_CODES.length);    // sans `codes` : tous
  assert.equal(searchCountries(l, "irl").length, 0);
  assert.equal(exactCountry(l, "IE"), null);                       // un pays fermé n'est jamais choisi
});

test("V2-106 : « Espagne et Suisse » dans la langue de la page", () => {
  assert.equal(countryNamesList(["ES", "CH"], "fr"), "Espagne et Suisse");
  assert.equal(countryNamesList(["CH", "ES"], "en"), "Spain and Switzerland");
  assert.equal(countryNamesList(["ES", "CH"], "es"), "España y Suiza");
  assert.equal(countryNamesList(["ES"], "fr"), "Espagne");
  assert.equal(countryNamesList(["ES", "CH", "PT"], "fr"), "Espagne, Portugal et Suisse");
  // Sans noms du navigateur : les codes.
  assert.equal(countryNamesList(["ES", "CH"], "fr", { displayNames: null }), "CH et ES");
});
