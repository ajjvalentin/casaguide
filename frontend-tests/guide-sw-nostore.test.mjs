/* Service worker du guide (V2-102b) : une réponse `no-store` n'entre JAMAIS en cache.

   Exécute le VRAI /frontend/guide/sw.js dans un bac à sable Node (vm) : `self`,
   `caches` et `fetch` sont simulés, les événements `fetch` sont rejoués comme le ferait
   le navigateur (respondWith). Vérifie :
     · un APERÇU (page + /data servis `no-store`) n'est pas mis en cache → hors ligne,
       il ne ressert pas ;
     · un guide COMPLET (`public, max-age=…`) reste lisible hors ligne (page + /data) ;
     · /secrets reste mis en cache malgré son `no-store` (exception voulue : wifi hors
       ligne, piège consigné dans CLAUDE.md) ;
     · un aperçu PUIS le guide complet à la même adresse : hors ligne, c'est le complet.
   Pas de navigateur requis : c'est du JavaScript pur, l'API Cache est simulée.

   Exécuter : node --test frontend-tests/*.test.mjs */

import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SW_SRC = fs.readFileSync(path.join(REPO_ROOT, "frontend/guide/sw.js"), "utf-8");
const ORIGIN = "https://holaguia.test";

function loadSw() {
  const stores = new Map();                 // nom de cache → Map(url → Response)
  const open = (name) => {
    if (!stores.has(name)) stores.set(name, new Map());
    const m = stores.get(name);
    const key = (r) => (typeof r === "string" ? new URL(r, ORIGIN).href : r.url);
    return {
      match: async (r) => (m.has(key(r)) ? m.get(key(r)).clone() : undefined),
      put: async (r, resp) => { m.set(key(r), resp); },
      keys: async () => [...m.keys()].map((u) => new Request(u)),
      delete: async (r) => m.delete(key(r)),
      addAll: async () => {},
    };
  };
  const net = { online: true, routes: new Map() };
  const listeners = {};
  const sandbox = {
    self: { location: new URL(ORIGIN + "/"), addEventListener: (t, f) => { listeners[t] = f; },
            skipWaiting() {}, clients: { claim() {} } },
    caches: { open: async (n) => open(n), keys: async () => [...stores.keys()],
              delete: async (n) => stores.delete(n), match: async () => undefined },
    fetch: async (req) => {
      if (!net.online) throw new TypeError("Failed to fetch (hors ligne)");
      const url = typeof req === "string" ? req : req.url;
      const r = net.routes.get(new URL(url).pathname);
      if (!r) return new Response("introuvable", { status: 404 });
      return new Response(r.body, { status: 200, headers: r.headers });
    },
    Request, Response, URL, Headers, setTimeout, console,
  };
  sandbox.self.caches = sandbox.caches;
  vm.createContext(sandbox);
  vm.runInContext(SW_SRC, sandbox);
  const get = async (pathname) => {
    let p = null;
    listeners.fetch({ request: new Request(ORIGIN + pathname), respondWith: (x) => { p = x; },
                      waitUntil() {} });
    assert.ok(p, `le SW doit répondre à ${pathname}`);
    return p;                                 // promesse (peut rejeter hors ligne)
  };
  const settle = () => new Promise((r) => setTimeout(r, 0));   // cache.put non attendu
  return { net, get, settle, stores };
}

const NO_STORE = { "Cache-Control": "no-store", "Content-Type": "text/html" };
const PUBLIC = { "Cache-Control": "public, max-age=300", "Content-Type": "text/html" };

test("V2-102b : un aperçu (no-store) n'entre pas en cache ; un guide complet reste lisible hors ligne", async () => {
  const log = [];
  const chk = (c, m) => { log.push((c ? "✓ " : "✗ ") + m); assert.ok(c, m); };
  const sw = loadSw();

  // 1. Aperçu : page + /data en no-store.
  sw.net.routes.set("/g/tokp", { body: "APERCU", headers: NO_STORE });
  sw.net.routes.set("/g/tokp/data", { body: '{"property":{"guest_stage":"preview"}}',
                                       headers: { ...NO_STORE, "Content-Type": "application/json" } });
  chk((await (await sw.get("/g/tokp")).text()) === "APERCU", "en ligne : l'aperçu est servi");
  await (await sw.get("/g/tokp/data")).text();
  await sw.settle();
  sw.net.online = false;
  let failed = false;
  try { await sw.get("/g/tokp").then((r) => r.text()); } catch (_) { failed = true; }
  chk(failed, "hors ligne : la page d'aperçu n'est PAS resservie depuis le cache");
  failed = false;
  try { await sw.get("/g/tokp/data").then((r) => r.text()); } catch (_) { failed = true; }
  chk(failed, "hors ligne : /data de l'aperçu n'est PAS resservi depuis le cache");

  // 2. Guide complet : page + /data en cache public → lisibles hors ligne.
  sw.net.online = true;
  sw.net.routes.set("/g/tokc", { body: "COMPLET", headers: PUBLIC });
  sw.net.routes.set("/g/tokc/data", { body: '{"property":{"guest_stage":"complete"}}',
                                       headers: { ...PUBLIC, "Content-Type": "application/json" } });
  await (await sw.get("/g/tokc")).text();
  await (await sw.get("/g/tokc/data")).text();
  await sw.settle();
  sw.net.online = false;
  chk((await (await sw.get("/g/tokc")).text()) === "COMPLET",
    "hors ligne : la page du guide complet est servie depuis le cache");
  chk((await (await sw.get("/g/tokc/data")).json()).property.guest_stage === "complete",
    "hors ligne : /data du guide complet est servi depuis le cache");

  // 3. /secrets : no-store MAIS mis en cache (wifi hors ligne, exception voulue).
  sw.net.online = true;
  sw.net.routes.set("/g/tokc/secrets", { body: '{"wifi_ssid":"Casa"}',
                                          headers: { "Cache-Control": "no-store" } });
  await (await sw.get("/g/tokc/secrets")).text();
  await sw.settle();
  sw.net.online = false;
  chk((await (await sw.get("/g/tokc/secrets")).json()).wifi_ssid === "Casa",
    "hors ligne : /secrets reste lisible (exception consignée, inchangée)");

  // 4. Aperçu puis complet à la même adresse : hors ligne, c'est le complet.
  sw.net.online = true;
  sw.net.routes.set("/g/tokx", { body: "APERCU", headers: NO_STORE });
  await (await sw.get("/g/tokx")).text();
  sw.net.routes.set("/g/tokx", { body: "COMPLET", headers: PUBLIC });
  await (await sw.get("/g/tokx")).text();
  await sw.settle();
  sw.net.online = false;
  chk((await (await sw.get("/g/tokx")).text()) === "COMPLET",
    "aperçu puis complet : hors ligne, c'est le guide complet");

  // 5. Le nom du cache a changé (les caches v58 qui ont pu garder un aperçu sont purgés).
  chk(/casaguide-guide-v61-/.test(SW_SRC), "VERSION du cache incrémentée (v61)");
  console.log("PASS\n" + log.join("\n"));
});
