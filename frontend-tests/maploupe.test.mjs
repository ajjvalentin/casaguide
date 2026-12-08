/* Loupe de placement (V2-110) — fonctions PURES de frontend/js/lib/maploupe.js :
   zoom des tuiles, tuiles nécessaires (au plus 2 × 2), placement de l'encart (au-dessus
   du doigt, bascule près des bords, jamais hors du cadre). Sans navigateur.
   Exécuter : node --test frontend-tests/*.test.mjs */

import { test } from "node:test";
import assert from "node:assert/strict";
import { loupeZoom, loupeTiles, loupePlacement, LOUPE, PIN } from "../frontend/js/lib/maploupe.js";

test("zoom de la loupe : carte + 2, plafonné au zoom maximal des tuiles, puis mise à l'échelle", () => {
  assert.deepEqual(loupeZoom(16, 19), { z: 18, scale: 1 });
  assert.deepEqual(loupeZoom(17, 19), { z: 19, scale: 1 });
  assert.deepEqual(loupeZoom(18, 19), { z: 19, scale: 2 });
  assert.deepEqual(loupeZoom(19, 19), { z: 19, scale: 4 });
  assert.equal(LOUPE.zoomPlus, 2);
  assert.equal(LOUPE.withMouse, false, "pas de loupe à la souris par défaut");
});

test("tuiles : au plus 2 × 2, et le point visé tombe au centre exact de l'encart", () => {
  const size = LOUPE.size;
  for (const [px, py, scale] of [[1000.5, 2000.25, 1], [256 * 7 + 1, 256 * 9 + 255, 1],
                                 [256 * 7 + 128, 256 * 9 + 128, 1], [5000, 7000, 2], [5000, 7000, 4]]) {
    const tiles = loupeTiles(px, py, scale, size, 20);
    assert.ok(tiles.length >= 1 && tiles.length <= 4, `${tiles.length} tuiles pour (${px},${py})×${scale}`);
    // La tuile qui contient le point : sa position + décalage interne = centre de l'encart.
    const tx = Math.floor(px / 256), ty = Math.floor(py / 256);
    const t = tiles.find((u) => u.x === tx && u.y === ty);
    assert.ok(t, "la tuile du point est demandée");
    assert.ok(Math.abs(t.left + (px - tx * 256) * scale - size / 2) < 1e-9);
    assert.ok(Math.abs(t.top + (py - ty * 256) * scale - size / 2) < 1e-9);
    // Toutes les tuiles rendues recoupent l'encart.
    for (const u of tiles) {
      assert.ok(u.left < size && u.left + 256 * scale > 0 && u.top < size && u.top + 256 * scale > 0);
    }
  }
  // Un point au milieu d'une tuile, sans mise à l'échelle : UNE seule tuile suffit.
  assert.equal(loupeTiles(256 * 3 + 128, 256 * 3 + 128, 1, size, 10).length, 1);
  // Bord du monde : rien hors des rangées valides ; colonnes enroulées.
  assert.ok(loupeTiles(10, 10, 1, size, 2).every((u) => u.y >= 0 && u.x >= 0 && u.x < 4));
});

test("placement : au-dessus du doigt, centré, jamais hors du cadre", () => {
  const w = 390, h = 523, s = LOUPE.size;
  const p = loupePlacement({ x: 195, y: 300, w, h });
  assert.equal(p.side, "above");
  assert.equal(p.left, 195 - s / 2);
  assert.equal(p.top + s, 300 - LOUPE.gap, "le bas de l'encart est à `gap` au-dessus de la pointe");
});

test("placement : bascule près du bord haut et des bords latéraux, sans couvrir la pointe", () => {
  const w = 390, h = 523, s = LOUPE.size, m = LOUPE.margin;
  const inside = (p) => p.left >= m && p.top >= m && p.left + s <= w - m && p.top + s <= h - m;
  const covers = (p, x, y) => x >= p.left && x <= p.left + s && y >= p.top && y <= p.top + s;
  const cases = [
    [40, 300, "above-right"], [350, 300, "above-left"],      // bords latéraux
    [100, 40, "right"], [300, 40, "left"],                   // bord haut
    [10, 10, "right"], [385, 10, "left"], [385, 520, "above-left"], [5, 520, "above-right"],
  ];
  for (const [x, y, side] of cases) {
    const p = loupePlacement({ x, y, w, h });
    assert.equal(p.side, side, `(${x},${y})`);
    assert.ok(inside(p), `(${x},${y}) : encart dans le cadre ${JSON.stringify(p)}`);
    assert.ok(!covers(p, x, y), `(${x},${y}) : l'encart ne couvre pas la pointe`);
  }
  // Partout dans le cadre : toujours dedans.
  for (let x = 0; x <= w; x += 13) for (let y = 0; y <= h; y += 17) {
    assert.ok(inside(loupePlacement({ x, y, w, h })), `(${x},${y})`);
  }
});

test("repère : zone de prise d'au moins 44 × 44 px, pointe dans la boîte", () => {
  assert.ok(PIN.w >= 44 && PIN.h >= 44);
  assert.ok(PIN.tipX > 0 && PIN.tipX < PIN.w && PIN.tipY > 0 && PIN.tipY <= PIN.h);
});
