/* Page d'ATTENTE du tunnel voyageur (V2-102b) — VRAI /frontend/js/views/voyageur.js
   (renderMerci) dans Chrome headless (harnais voyageur-merci-harness.html) :
   generating sans aperçu (inchangé), generating avec preview_url (« Voir l'aperçu »,
   proposé), done (« Ouvrir le guide complet »), failed (inchangé), ouverture
   automatique quand le serveur la demande (une fois). Temps virtuel : les 4 s entre
   deux interrogations passent sans attente réelle.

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

test("V2-102b : page d'attente — aperçu proposé, guide complet à la fin", async (t) => {
  const chrome = requireChrome("voyageur-merci.test.mjs");
  if (!chrome) { t.skip("aucun navigateur — cf. bandeau final"); return; }
  const server = await startServer();
  try {
    const verdict = await runHarness(chrome, server.address().port,
                                     "voyageur-merci-harness.html", 60000);
    assert.ok(verdict, "verdict du harnais introuvable dans le DOM dumpé");
    reportVerdict("voyageur-merci-harness.html", verdict);
  } finally {
    server.close();
  }
});

test("V2-107 : page d'attente d'une commande retenue — message calme, aperçu, pas de roue, livraison", async (t) => {
  const chrome = requireChrome("voyageur-merci.test.mjs");
  if (!chrome) { t.skip("aucun navigateur — cf. bandeau final"); return; }
  const server = await startServer();
  try {
    const verdict = await runHarness(chrome, server.address().port, "voyageur-merci-held-harness.html", 1200000);
    assert.ok(verdict, "verdict du harnais introuvable dans le DOM dumpé");
    reportVerdict("voyageur-merci-held-harness.html", verdict);
  } finally {
    server.close();
  }
});
