/* Règle de détection du rendu du sélecteur de pays (V2-109b) — module PUR, sous Node.
   Exécuter : node --test frontend-tests/*.test.mjs */

import { test } from "node:test";
import assert from "node:assert/strict";
import { decidePickerMode, urlFlag } from "../frontend/js/lib/touchmode.js";

const mm = (coarse) => (q) => ({ matches: q === "(pointer: coarse)" ? coarse : false });

test("pointeur principal grossier → <select> natif ; fin → liste maison", () => {
  assert.equal(decidePickerMode({ param: null, matchMedia: mm(true), maxTouchPoints: 5 }), "native");
  assert.equal(decidePickerMode({ param: null, matchMedia: mm(false), maxTouchPoints: 0 }), "list");
});

test("ordinateur à écran tactile (pointeur principal fin, points de contact > 0) → liste", () => {
  assert.equal(decidePickerMode({ param: null, matchMedia: mm(false), maxTouchPoints: 10 }), "list");
});

test("sans matchMedia : repli sur maxTouchPoints", () => {
  assert.equal(decidePickerMode({ param: null, matchMedia: null, maxTouchPoints: 5 }), "native");
  assert.equal(decidePickerMode({ param: null, matchMedia: null, maxTouchPoints: 0 }), "list");
  assert.equal(decidePickerMode({ param: null, matchMedia: null, maxTouchPoints: undefined }), "list");
  const throws = () => { throw new Error("x"); };
  assert.equal(decidePickerMode({ param: null, matchMedia: throws, maxTouchPoints: 1 }), "native");
});

test("réglage d'essai picker=native|list prime sur la détection ; valeur inconnue ignorée", () => {
  assert.equal(decidePickerMode({ param: "native", matchMedia: mm(false), maxTouchPoints: 0 }), "native");
  assert.equal(decidePickerMode({ param: "LIST", matchMedia: mm(true), maxTouchPoints: 5 }), "list");
  assert.equal(decidePickerMode({ param: "bof", matchMedia: mm(true), maxTouchPoints: 5 }), "native");
});

test("urlFlag lit la requête de l'adresse puis celle de l'ancre", () => {
  assert.equal(urlFlag("picker", { search: "?picker=native", hash: "#/voyageur/adresse" }), "native");
  assert.equal(urlFlag("journal", { search: "", hash: "#/voyageur/adresse?lang=fr&journal=1" }), "1");
  assert.equal(urlFlag("picker", { search: "?picker=list", hash: "#/x?picker=native" }), "list");
  assert.equal(urlFlag("journal", { search: "", hash: "#/voyageur/adresse" }), null);
  assert.equal(urlFlag("journal", undefined), null);
});
