// Runs singlepane/web/app.js with its real screens against a stub page and a stub SP that holds every read, and prints for each
// screen the waves of reads one `refresh()` makes: a wave is what is asked before any answer arrives. usage: node page_waves.js <web directory>
"use strict";
const fs = require("fs");
const path = require("path");
const { pathToFileURL } = require("url");
const web = process.argv[2];
let instances = 0;
const unhandled = [];
process.on("unhandledRejection", (error) => unhandled.push(error.message));

function node(tag) {
  return { tag, attrs: {}, dataset: {}, children: [], listeners: {}, style: {}, className: "", textContent: "",
    classList: { add() {}, toggle() {} },
    append(...c) { this.children.push(...c); }, replaceChildren(...c) { this.children = c; this.textContent = ""; }, remove() {},
    setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(k, f) { this.listeners[k] = f; } };
}
const all = (n, ok, out = []) => { if (typeof n === "string") return out; if (ok(n)) out.push(n); n.children.forEach((c) => all(c, ok, out)); return out; };
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };

const ROW = { ref: "o/r#1", title: "the task row", step: "worker", state: "running", kind: "now", epic: null, position: null };
const ITEM = { qid: "o/r#1@1", ref: "o/r#1", title: "task 1", step: "merge", kind: "merge", options: ["yes"], choices: [{ key: "e:yes", label: "yes" }],
  question: null, pr: null, output: null, epic: null, position: null };
const SECTIONS = ["theme", "appearance", "font", "language"].map((k) => ({ path: "look." + k, segments: ["look", k], value: "", schema: { type: "string" } }))
  .concat([{ path: "roles.worker.models", segments: ["roles", "worker", "models"], value: [], schema: { type: "array" } },
    { path: "roles.worker.instruction", segments: ["roles", "worker", "instruction"], value: "w.md", schema: { type: "string" } }]);

async function world(search) {
  const nodes = {}, hooks = {};
  let pending = [];
  const $ = (selector) => (nodes[selector] = nodes[selector] || node(selector));
  const tabs = ["inbox", "tasks", "report", "settings"].map((name) => Object.assign(node("ion-tab-button"), { dataset: { tab: name } }));
  const document = { createElement: node, querySelector: $, documentElement: node("html"), body: node("body"),
    querySelectorAll: (selector) => (selector === "ion-tab-button" ? tabs : []) };
  const answer = (p) => {
    if (p === "/api/tasks") return [ROW];
    if (p === "/api/task") return { title: "the task page", history: [], step: "worker", closed: false, row: ROW };
    if (p === "/api/queue") return { order: [], mode: "always", parallel: 1 };
    if (p === "/api/chat") return { id: "m", text: "hi", state: "queued" };
    if (p === "/api/settings") return { version: "v", sections: SECTIONS, providers: [], roles: [{ name: "worker", models: [], picks: null }] };
    if (p === "/api/look") return { theme: { name: "telegram", light: {}, dark: {} }, appearance: "system", font: "", language: "en", language_setting: "", mode: "auto", languages: ["en"], fonts: [], strings: require(path.join(web, "strings/en.json")) };
    if (p.startsWith("/api/roles/")) return { text: "t", version: "v" };
    if (p === "/api/report") return { done: { merged: [], epics: [], median_minutes: null, longest: null }, limits: { providers: [], by_task: [], by_role: [] },
      stuck: { first_review: { accepted: 0, all: 0 }, asked: 0, waited_minutes: null, gave_up: [], round_limit: [], fixes: [], fixes_since: null, causes: {} }, ended: [], rounds: {}, owner_answers: 0 };
    return p === "/api/inbox" ? [ITEM] : [];
  };
  let holding = false;
  const SP = { hooks, params: new Map(), ref: (ref) => "?ref=" + encodeURIComponent(ref),
    get: async (full) => {
      const found = answer(full.split("?")[0]);
      if (holding) await new Promise((release) => pending.push({ url: full, release }));
      return found;
    },
    post: async () => ({ id: "m", text: "hi", state: "queued" }), put: async () => ({}), del: async () => ({}),
    health: async () => ({ list_refresh: 10 }), offlineText: () => "", start: async () => {} };
  const window = { SP, document, navigator: { language: "en" } };
  Object.assign(globalThis, { document, SP, window, setInterval: () => 0,
    fetch: async (url) => ({ json: async () => JSON.parse(fs.readFileSync(path.join(web, url), "utf8")) }) });
  await import(pathToFileURL(path.join(web, "app.js")).href + "?instance=" + instances++);
  await settle();
  const click = async (found) => { found.listeners.click(); await settle(); };
  const w = {
    press: (name) => click(tabs.find((t) => t.dataset.tab === name)),
    go: (name) => click(all($("#page"), (n) => n.attrs["data-go"] === name)[0]),
    open: (key, value) => click(all($("#page"), (n) => n.attrs[key] === value)[0]),
    segment: async (value) => { all($("#page"), (n) => n.tag === "ion-segment")[0].listeners.ionChange({ detail: { value } }); await settle(); },
    chat: async () => { const input = all($("#page"), (n) => "data-chat" in n.attrs)[0]; input.value = "hi"; input.listeners.keydown({ key: "Enter" }); await settle(); },
    waves: async () => {
      holding = true;
      const found = [];
      hooks.reconnect();
      await settle();
      while (pending.length) {
        const now = pending;
        pending = [];
        found.push(now.map((one) => one.url));
        now.forEach((one) => one.release());
        await settle();
      }
      holding = false;
      return found;
    },
  };
  return w;
}

(async () => {
  const out = {};
  let w = await world();
  out.tasks = await w.waves();
  await w.segment("queue");
  out.queue = await w.waves();
  await w.segment("now");
  await w.open("data-ref", ROW.ref);
  await w.segment("chat");
  await w.chat();
  out["task-chat"] = await w.waves();
  w = await world();
  await w.press("inbox");
  out.inbox = await w.waves();
  await w.open("data-qid", ITEM.qid);
  out.question = await w.waves();
  w = await world();
  await w.press("report");
  out.report = await w.waves();
  await w.press("settings");
  out.settings = await w.waves();
  await w.go("settings-subs");
  out.providers = await w.waves();
  w = await world();
  await w.press("settings");
  await w.go("settings-roles");
  await w.open("data-go", "settings-role");
  out["settings-role"] = await w.waves();
  if (unhandled.length) throw new Error(unhandled.join("; "));
  console.log(JSON.stringify(out));
})();
