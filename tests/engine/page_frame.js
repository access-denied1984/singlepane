// Runs singlepane/web/app.js with its real screens against a stub page whose nodes persist and a stub SP whose reads can be
// held or made to fail, and prints what each case leaves on the page. usage: node page_frame.js <web directory>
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
const flat = (n) => (typeof n === "string" ? [n] : [n.textContent, ...n.children.flatMap(flat)]);
const text = (n) => flat(n).filter(Boolean).join(" ");
const all = (n, ok, out = []) => { if (typeof n === "string") return out; if (ok(n)) out.push(n); n.children.forEach((c) => all(c, ok, out)); return out; };
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };

const ROW = { ref: "o/r#1", title: "the task row", step: "worker", state: "running", kind: "now", epic: null, position: null };
const failure = (message, status) => Object.assign(new Error(message), { status });

async function world(failing) {
  const nodes = {}, held = {}, broken = Object.assign({}, failing), hooks = {}, inbox = [], posts = [];
  const $ = (selector) => (nodes[selector] = nodes[selector] || node(selector));
  const tabs = ["inbox", "tasks", "report", "settings"].map((name) => Object.assign(node("ion-tab-button"), { dataset: { tab: name } }));
  const document = { createElement: node, querySelector: $, documentElement: node("html"), body: node("body"),
    querySelectorAll: (selector) => (selector === "ion-tab-button" ? tabs : []) };
  const answer = (p) => {
    if (p === "/api/tasks") return [ROW];
    if (p === "/api/task") return { title: "the task page", history: [], step: "worker", closed: false, row: ROW };
    if (p === "/api/queue") return { order: [], mode: "always", parallel: 1 };
    if (p === "/api/settings") return { version: "v", sections: ["theme", "appearance", "font", "language"].map((k) => ({ path: "look." + k, segments: ["look", k], value: "", schema: { type: "string" } })), providers: [], roles: [] };
    if (p === "/api/look") return { theme: { name: "telegram", light: {}, dark: {} }, appearance: "system", font: "", language: "en", language_setting: "", mode: "auto", languages: ["en"], fonts: [], strings: require(path.join(web, "strings/en.json")) };
    return p === "/api/inbox" ? inbox.slice() : [];
  };
  const SP = { hooks, params: new Map(), ref: (ref) => "?ref=" + encodeURIComponent(ref),
    get: async (full) => {
      const p = full.split("?")[0];
      const found = answer(p);                 // as the server saw it when asked, however late it arrives
      if (held[p]) await held[p].gate;
      if (broken[p]) throw broken[p];
      return found;
    },
    post: async (url, body) => { posts.push(body); return {}; }, put: async () => ({}), del: async () => ({}),
    health: async () => ({ list_refresh: 10 }), offlineText: () => "", start: async () => {} };
  const window = { SP, document, navigator: { language: "en" } };
  Object.assign(globalThis, { document, SP, window, setInterval: () => 0,
    fetch: async (url) => ({ json: async () => JSON.parse(fs.readFileSync(path.join(web, url), "utf8")) }) });
  await import(pathToFileURL(path.join(web, "app.js")).href + "?instance=" + instances++);
  await settle();
  const w = {
    SP, hooks, broken, inbox, posts,
    badge: () => $("#inbox-count").textContent,
    question: async (qid) => { all($("#page"), (n) => n.attrs["data-qid"] === qid)[0].listeners.click(); await settle(); },
    send: async () => { all($("#footer"), (n) => n.tag === "ion-button")[0].listeners.click(); await settle(); },
    page: () => text($("#page")), footer: () => text($("#footer")), notice: () => text($("#notice")),
    busy: () => $("#page").attrs["aria-busy"] === "true",
    hold: (p) => { let release; const gate = new Promise((r) => { release = r; }); const mine = held[p] = { gate }; const open = async () => { if (held[p] === mine) delete held[p]; release(); await settle(); }; open.free = () => { if (held[p] === mine) delete held[p]; }; return open; },
    press: async (name) => { tabs.find((t) => t.dataset.tab === name).listeners.click(); await settle(); },
    back: async () => { $("#back").listeners.click(); await settle(); },
    open: async () => { all($("#page"), (n) => n.attrs["data-ref"] === ROW.ref)[0].listeners.click(); await settle(); },
    segment: async (value) => { all($("#page"), (n) => n.tag === "ion-segment")[0].listeners.ionChange({ detail: { value } }); await settle(); },
  };
  return w;
}

(async () => {
  const out = {};

  // a held read of an earlier page writes neither the page nor the footer when it ends, whether it succeeds or fails
  let w = await world();
  let release = w.hold("/api/task");
  await w.open();
  await w.back();
  await release();
  out.stale = { page: w.page(), footer: w.footer() };
  release = w.hold("/api/settings");
  await w.press("settings");
  await w.press("tasks");
  w.broken["/api/settings"] = failure("late boom", 500);
  await release();
  out.stale_failure = { page: w.page(), notice: w.notice() };

  // the tab pressed shows its page although an earlier tab's read is still running
  w = await world();
  release = w.hold("/api/settings");
  await w.press("settings");
  await w.press("tasks");
  const before = w.page();
  await release();
  out.tab = { before, after: w.page() };

  // a failed render replaces the old content and footer with the server's message and the status; the next good one replaces it
  w = await world();
  await w.open();
  const shown = { page: w.page(), footer: w.footer() };
  w.broken["/api/task"] = failure("internal error: boom", 500);
  await w.hooks.reconnect();
  await settle();
  out.failed = { shown, page: w.page(), footer: w.footer(), busy: w.busy() };
  delete w.broken["/api/task"];
  await w.hooks.reconnect();
  await settle();
  out.recovered = w.page();

  // an error in the notice outlives the background reads, and the user's next action clears it
  w = await world({ "/api/look": failure("look is broken", 500) });
  const first = w.notice();
  await w.hooks.reconnect();
  await settle();
  const after = w.notice();
  await w.press("report");
  out.notice = { first, after, cleared: w.notice() };
  w = await world();
  w.broken["/api/inbox"] = failure("count is broken", 500);
  await w.hooks.reconnect();
  await settle();
  out.count_error = { notice: w.notice(), page: w.page() };

  // loading: a page not shown yet replaces the old content; a re-read of the page shown keeps it and marks it busy
  w = await world();
  release = w.hold("/api/settings");
  await w.press("settings");
  out.loading = { page: w.page(), busy: w.busy() };
  await release();
  out.loaded = { page: w.page(), busy: w.busy() };
  release = w.hold("/api/settings");
  await w.press("settings");
  out.reread = { page: w.page(), busy: w.busy() };
  await release();
  await w.press("report");
  release = w.hold("/api/settings");
  await w.press("settings");
  out.returned = w.page();
  await release();

  // a screen's own re-render (a segment) is a render of the frame: it takes a token, and its failure is the error state
  w = await world();
  release = w.hold("/api/queue");
  await w.segment("queue");
  await w.press("report");
  await release();
  out.segment_stale = w.page();
  w = await world();
  w.broken["/api/queue"] = failure("queue is broken", 503);
  await w.segment("queue");
  out.segment_failed = w.page();
  await w.segment("now");
  out.segment_back = w.page();

  // a question read that ends after another question is shown changes neither what that one has selected nor what Send posts
  const asked = (qid, option) => ({ qid, ref: "o/r#1", step: "worker", title: "question " + qid, kind: "question", options: [option] ,
    choices: [{ key: "e:" + option, label: option, recommended: true }] });
  for (const [name, path_, kind] of [["stale_question", "/api/task", "question"], ["stale_notice", "/api/inbox", "notice"]]) {
    w = await world();
    w.inbox.push(Object.assign(asked("A", "merge"), { kind }), asked("B", "retry"));
    await w.press("inbox");
    release = w.hold(path_);
    await w.question("A");
    release.free();
    await w.back();
    await w.question("B");
    await release();
    const page = w.page();
    await w.send();
    out[name] = { page, posts: w.posts };
  }

  // a stale inbox read leaves the tab badge at what the newer read counted
  for (const [name, open] of [["badge_inbox", false], ["badge_question", true]]) {
    w = await world();
    w.inbox.push(asked("A", "merge"), asked("B", "retry"));
    await w.press("inbox");
    release = w.hold("/api/inbox");
    if (open) await w.question("A"); else await w.press("inbox");
    release.free();
    w.inbox.pop();
    if (open) await w.back();
    await w.press("tasks");
    const recount = w.hold("/api/inbox");     // the count that follows the stale render is held, so its own write is seen
    await release();
    out[name] = w.badge();
    await recount();
  }

  // the report's failed read names the status once, also when the server sent no text and the status is the message
  for (const [name, message] of [["report_bare", "HTTP 502"], ["report_text", "report is broken"]]) {
    w = await world({ "/api/report": failure(message, 502) });
    await w.press("report");
    out[name] = w.page();
  }

  out.unhandled = unhandled;
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
