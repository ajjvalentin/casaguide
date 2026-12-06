/* Écran de l'APERÇU du guide voyageur (V2-102b) — VRAI /frontend/guide/app.js
   (initPreview) dans Chrome headless, quatre harnais :
     · guide-preview-harness.html          aperçu → complet : interrogation, rechargement
                                           automatique, plus aucune interrogation ensuite ;
     · guide-preview-done-harness.html     page complète rechargée : confirmation quelques
                                           secondes puis disparition, aucune interrogation ;
     · guide-preview-gone-harness.html     aperçu dépublié (404) : message + lien commande,
                                           contenu conservé ;
     · guide-preview-stalled-harness.html  délai maximal : arrêt + « rechargez la page ».
   Temps virtuel (--virtual-time-budget) : les intervalles de plusieurs secondes passent
   sans attente réelle.

   Exécuter : node --test frontend-tests/*.test.mjs */

import { test } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import os from "node:os";
import { spawn } from "node:child_process";
import { requireChrome, reportVerdict } from "./_harness.mjs";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
};

function startServer() {
  const server = http.createServer((req, res) => {
    const rel = decodeURIComponent(req.url.split("?")[0]);
    const abs = path.join(REPO_ROOT, path.normalize(rel));
    if (!abs.startsWith(REPO_ROOT)) { res.writeHead(403).end(); return; }
    fs.readFile(abs, (err, buf) => {
      if (err) { res.writeHead(404).end(); return; }
      res.writeHead(200, { "Content-Type": MIME[path.extname(abs)] || "application/octet-stream" });
      res.end(buf);
    });
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server)));
}

async function runHarness(chrome, port, harness, budget = 30000) {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "casaguide-chrome-"));
  try {
    const url = `http://127.0.0.1:${port}/frontend-tests/${harness}`;
    const child = spawn(chrome, [
      "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
      "--no-first-run", "--disable-extensions", `--user-data-dir=${profile}`,
      `--virtual-time-budget=${budget}`, "--dump-dom", url,
    ], { stdio: ["ignore", "pipe", "ignore"] });

    let dom = "";
    return await new Promise((resolve, reject) => {
      const deadline = setTimeout(() => reject(new Error("délai dépassé (aucun verdict)")), 45000);
      const finish = (v) => { clearTimeout(deadline); resolve(v); };
      child.stdout.on("data", (chunk) => {
        dom += chunk;
        const m = dom.match(/<pre id="result">([\s\S]*?)<\/pre>/);
        if (m && m[1].trim() !== "PENDING") finish(m[1].trim());
      });
      child.on("error", (e) => { clearTimeout(deadline); reject(e); });
      child.on("close", () => {
        const m = dom.match(/<pre id="result">([\s\S]*?)<\/pre>/);
        finish(m ? m[1].trim() : "");
      });
    }).finally(() => { child.kill("SIGKILL"); });
  } finally {
    try { fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 120 }); }
    catch { /* profil temporaire : sans importance */ }
  }
}

test("V2-102b : aperçu → guide complet : rechargement automatique, puis plus d'interrogation", async (t) => {
  const chrome = requireChrome("guide-preview.test.mjs");
  if (!chrome) { t.skip("aucun navigateur — cf. bandeau final"); return; }
  const server = await startServer();
  try {
    const verdict = await runHarness(chrome, server.address().port, "guide-preview-harness.html");
    assert.ok(verdict, "verdict du harnais introuvable dans le DOM dumpé");
    reportVerdict("guide-preview-harness.html", verdict);
  } finally {
    server.close();
  }
});

test("V2-102b : guide complet rechargé : confirmation puis disparition, aucune interrogation", async (t) => {
  const chrome = requireChrome("guide-preview.test.mjs");
  if (!chrome) { t.skip("aucun navigateur — cf. bandeau final"); return; }
  const server = await startServer();
  try {
    const verdict = await runHarness(chrome, server.address().port, "guide-preview-done-harness.html");
    assert.ok(verdict, "verdict du harnais introuvable dans le DOM dumpé");
    reportVerdict("guide-preview-done-harness.html", verdict);
  } finally {
    server.close();
  }
});

test("V2-102b : aperçu dépublié : message, lien vers la commande, pas d'écran vide", async (t) => {
  const chrome = requireChrome("guide-preview.test.mjs");
  if (!chrome) { t.skip("aucun navigateur — cf. bandeau final"); return; }
  const server = await startServer();
  try {
    const verdict = await runHarness(chrome, server.address().port, "guide-preview-gone-harness.html");
    assert.ok(verdict, "verdict du harnais introuvable dans le DOM dumpé");
    reportVerdict("guide-preview-gone-harness.html", verdict);
  } finally {
    server.close();
  }
});

test("V2-102b : délai maximal : arrêt et « rechargez la page »", async (t) => {
  const chrome = requireChrome("guide-preview.test.mjs");
  if (!chrome) { t.skip("aucun navigateur — cf. bandeau final"); return; }
  const server = await startServer();
  try {
    const verdict = await runHarness(chrome, server.address().port, "guide-preview-stalled-harness.html");
    assert.ok(verdict, "verdict du harnais introuvable dans le DOM dumpé");
    reportVerdict("guide-preview-stalled-harness.html", verdict);
  } finally {
    server.close();
  }
});


test("V2-107 : aperçu d'un guide retenu — bandeau calme, aucun délai maximal, bascule au guide complet", async (t) => {
  const chrome = requireChrome("guide-preview.test.mjs");
  if (!chrome) { t.skip("aucun navigateur — cf. bandeau final"); return; }
  const server = await startServer();
  try {
    const verdict = await runHarness(chrome, server.address().port, "guide-preview-held-harness.html", 1200000);
    assert.ok(verdict, "verdict du harnais introuvable dans le DOM dumpé");
    reportVerdict("guide-preview-held-harness.html", verdict);
  } finally {
    server.close();
  }
});
