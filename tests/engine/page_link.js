// The page opened from a notification's Open button: api.js opens a session with Telegram's initData and keeps `qid`/`choice` of the link, and
// app.js hands them to the Inbox screen (the question opens with that choice selected; nothing is sent).
// usage: node page_link.js <web directory>
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { pathToFileURL } = require("url");
const web = process.argv[2];
let instances = 0;

function bootstrap(hash) {
  const calls = [], replaced = [];
  const store = new Map();
  const window = { sessionStorage: { getItem: (k) => store.get(k) || null, setItem: (k, v) => store.set(k, v) }, Telegram: { WebApp: { initData: "init=1", ready() {} } } };
  class EventSource { addEventListener() {} close() {} }
  const context = {
    window, EventSource, console, setTimeout: () => 0, clearTimeout() {}, URLSearchParams, encodeURIComponent,
    location: { hash, origin: "http://x", pathname: "/", search: "" }, history: { replaceState: (...args) => replaced.push(args) },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    fetch: async (url, options) => { calls.push({ url, method: options && options.method, init: options && options.headers && options.headers["X-Telegram-Init-Data"] });
      return { ok: true, status: 200, text: async () => "{}", json: async () => ({ session: "s", expires: Date.now() / 1000 + 3600 }) }; },
    Date, Error,
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(web, "api.js"), "utf8"), context);
  return { SP: window.SP, calls, replaced };
}

async function inbox(params, items) {
  const texts = [];
  const element = () => ({ dataset: {}, classList: { toggle() {}, add() {} }, style: {}, textContent: "", className: "", append(...kids) { for (const k of kids) if (typeof k === "string") texts.push(k); },
    setAttribute() {}, removeAttribute() {}, addEventListener() {}, replaceChildren() {}, querySelector: () => element() });
  const document = { createElement: () => element(), querySelector: () => element(), documentElement: element(),
    querySelectorAll: (selector) => (selector === "ion-tab-button" ? ["inbox", "tasks", "report", "settings"].map((name) => Object.assign(element(), { dataset: { tab: name } })) : []) };
  const requests = [], hooks = {};
  const SP = { hooks, params: new Map(params), ref: (ref) => "?ref=" + ref, health: async () => ({ list_refresh: 10 }), offlineText: () => "", start: async () => {},
    get: async (p) => { requests.push(p.split("?")[0]); return p.startsWith("/api/inbox") ? items : []; }, post: async () => ({}), put: async () => ({}), del: async () => ({}) };
  Object.assign(globalThis, { document, SP, window: { SP, document, navigator: { language: "en" } }, setInterval: () => 0, fetch: async () => ({ json: async () => ({}) }) });
  await import(pathToFileURL(path.join(web, "app.js")).href + "?instance=" + instances++);
  for (let i = 0; i < 10; i++) await new Promise((resolve) => setImmediate(resolve));
  return { requests, texts };
}

(async () => {
  const link = "#api=https%3A%2F%2Fbox.ts.net&ref=a%2Fb%235&qid=a%2Fb%235%401&choice=a:worker-runs";
  const page = bootstrap(link);
  await page.SP.start();
  const item = { qid: "a/b#5@1", title: "t", ref: "a/b#5", step: "worker", options: ["stop"], pr: null, output: null, question: null,
    choices: [{ key: "a:worker-runs", label: "Worker runs it" }, { key: "e:stop" }] };
  const chosen = await inbox([["qid", "a/b#5@1"], ["choice", "a:worker-runs"]], [item]);
  const plain = await inbox([["qid", "a/b#5@1"]], [item]);
  const old = await inbox([["qid", "a/b#5@1"], ["option", "stop"]], [item]);
  console.log(JSON.stringify({
    session: page.calls.filter((c) => c.method === "POST" && c.url === "https://box.ts.net/api/session").map((c) => c.init),
    qid: page.SP.params.get("qid"), choice: page.SP.params.get("choice"), api: page.SP.params.get("api"), cleared: page.replaced.length,
    first: chosen.requests[0], confirm_for_choice: chosen.texts.includes("button.confirm") && chosen.texts.includes("inbox.confirm"),
    confirm_for_qid_only: plain.texts.includes("button.confirm"), confirm_for_old_option: old.texts.includes("button.confirm"),
  }));
})();
