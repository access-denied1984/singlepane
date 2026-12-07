// Runs singlepane/web/api.js against stubs with the `ru` string table, and prints what its visible texts are and which
// events reach hooks.event on two page instances.
// usage: node page_strings.js <web directory>
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { pathToFileURL } = require("url");
const web = process.argv[2];
const read = (name) => fs.readFileSync(path.join(web, name), "utf8");

function instance(strings, { status = 200, initData = "" } = {}) {
  const store = new Map([["sp.auth", "token"]]);
  const sources = [];
  class EventSource {
    constructor() { this.listeners = {}; sources.push(this); }
    addEventListener(kind, fn) { this.listeners[kind] = fn; }
    close() {}
  }
  const local = new Map([["singlepane.lastHealth:http://x", "2026-12-07T10:30:00Z"]]);
  const window = {
    sessionStorage: { getItem: (k) => store.get(k) || null, setItem: (k, v) => store.set(k, v) },
    SPStrings: strings,
    Telegram: initData ? { WebApp: { initData, ready() {} } } : undefined,
  };
  const context = {
    window, EventSource, console, setTimeout: () => 0, clearTimeout() {}, URLSearchParams, encodeURIComponent,
    location: { hash: "", origin: "http://x", pathname: "/", search: "" }, history: { replaceState() {} },
    localStorage: { getItem: (k) => local.get(k) || null, setItem: (k, v) => local.set(k, v), removeItem: (k) => local.delete(k) },
    fetch: async () => ({ ok: status < 400, status, text: async () => "", json: async () => ({}) }),
    Date, Error,
  };
  context.window.localStorage = context.localStorage;
  vm.createContext(context);
  vm.runInContext(read("api.js"), context);
  return { SP: window.SP, sources, local, context };
}

(async () => {
  const strings = await import(pathToFileURL(path.join(web, "strings.js")).href);
  const ru = JSON.parse(read("strings/ru.json"));
  const en = JSON.parse(read("strings/en.json"));
  strings.setStrings(ru, en);
  const out = {};

  const page = instance(globalThis.SPStrings);
  out.offline_last = page.SP.offlineText();
  page.local.clear();
  out.offline_no_answer = page.SP.offlineText();

  const failing = instance(globalThis.SPStrings, { status: 500 });
  try { await failing.SP.get("/api/tasks"); } catch (error) { out.http_error = error.message; }

  const forbidden = instance(globalThis.SPStrings, { status: 403, initData: "init" });
  forbidden.SP.hooks.forbidden = () => {};
  try { await forbidden.SP.start(); } catch (error) { out.forbidden = error.message; }

  strings.setStrings({}, { "x.back": "Back", "x.p": "a {n} b" });
  out.fallback = strings.t("x.back");
  out.placeholder = strings.t("x.p", { n: 7 });

  out.settings = [];
  for (let i = 0; i < 2; i++) {
    const seen = [];
    const one = instance(globalThis.SPStrings);
    one.SP.hooks.event = (kind, event) => seen.push([kind, event]);
    one.SP.connect();
    const source = one.sources[0];
    source.listeners.settings({ data: JSON.stringify({ kind: "settings", seq: 1 }) });
    out.settings.push(seen);
  }
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
