// Runs singlepane/web/screens/tasks.js against stub nodes and a stub SP, and prints what each case gives.
// usage: node page_tasks.js <web directory>
"use strict";
const path = require("path");
const { pathToFileURL } = require("url");
const web = process.argv[2];
const load = (name) => import(pathToFileURL(path.join(web, name)).href);

function node(tag, attrs) {
  return { tag, attrs: Object.assign({}, attrs), children: [], listeners: {}, style: {},
    append(...c) { this.children.push(...c); }, replaceChildren(...c) { this.children = c; }, remove() {},
    setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(k, f) { this.listeners[k] = f; } };
}
const sheets = [];
function el(tag, attrs, ...children) {
  const made = node(tag, {});
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") made.attrs.class = value;
    else if (key.startsWith("on")) made.listeners[key.slice(2)] = value;
    else made.attrs[key] = value;
  }
  for (const child of children.flat()) if (child != null) made.children.push(child);
  if (tag === "ion-action-sheet") made.present = async () => { sheets.push(made); };
  return made;
}
const button = (text, onclick, extra) => el("button", Object.assign({ onclick }, extra), text);
const flat = (n) => (typeof n === "string" ? [n] : n.children.flatMap(flat));
const text = (n) => flat(n).join(" ");
const all = (n, ok, out = []) => { if (typeof n === "string") return out; if (ok(n)) out.push(n); n.children.forEach((c) => all(c, ok, out)); return out; };
const tagged = (root, tag) => all(root, (n) => n.tag === tag);
const withText = (root, tag, label) => all(root, (n) => n.tag === tag && flat(n).join("").trim() === label);
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };

const R = "o/r";
const row = (n, over) => Object.assign({ ref: `${R}#${n}`, title: `task ${n}`, step: "worker", state: "running", since: "10:00", last_output: null, pr: null,
  workflow: "task", id: String(n), number: n, epic: null, position: null, kind: "now" }, over);
const EPIC = { ref: `${R}#10`, title: "The epic", done: 2, all: 5, read: true };
const TASKS = [
  row(1, { epic: EPIC, position: 3 }), row(2, { epic: EPIC, position: 4, state: "asks the owner" }), row(3, { step: "" }),
  row(4, { kind: "queued", state: "queued", step: "none" }), row(5, { kind: "queued", state: "queued" }), row(6, { kind: "queued", state: "queued", epic: { ref: `${R}#11`, read: false } }),
  row(7, { kind: "done", state: "done", pr: "https://pr/7" }),
];

function world(options) {
  options = options || {};
  const calls = [], noticed = [], shown = [], footers = [];
  const state = { tasks: options.tasks || TASKS, detail: options.detail, failParallel: true, messages: [] };
  const SP = {
    ref: (ref) => "?ref=" + encodeURIComponent(ref),
    get: async (p) => {
      calls.push(["GET", p]);
      if (p.split("?")[0] === "/api/tasks") return JSON.parse(JSON.stringify(state.tasks));
      if (p.split("?")[0] === "/api/queue") return { mode: "schedule", parallel: 2, order: state.tasks.filter((t) => t.kind !== "done").map((t) => t.ref), tasks: [], ...(options.picked || {}) };
      if (p.startsWith("/api/settings")) return { sections: [{ path: "queue.schedule", value: ["22:00-07:00"] }] };
      if (p.startsWith("/api/task?")) return state.detail;
      if (p.startsWith("/api/chat")) return { id: "m1", ref: "x", text: "hi", state: "replied", reply: "hello", session: null, error: null };
      return [];
    },
    put: async (p, body) => {
      calls.push(["PUT", p, body]);
      if (body.parallel !== undefined && !(Number.isInteger(body.parallel) && body.parallel >= 1)) throw Object.assign(new Error("parallel must be an integer of at least 1"), { status: 400 });
      return {};
    },
    post: async (p, body) => { calls.push(["POST", p, body]); return p === "/api/chat" ? { id: "m1", ref: body.ref, text: body.text, state: "queued", reply: null, session: null, error: null } : {}; },
    del: async (p) => { calls.push(["DELETE", p]); return {}; },
  };
  globalThis.SP = SP;
  globalThis.window = { SP };
  globalThis.document = { body: { append() {} } };
  const PAGES = {};
  const ctx = { el, button, notice: (m) => noticed.push(m), guard: async (w) => { try { return await w(); } catch (e) { noticed.push(e.message); } },
    refresh: async () => { calls.push(["refresh"]); }, show: (name, arg) => shown.push([name, arg]), footer: (n) => footers.push(n),
    state: { messages: {} } };
  return { calls, noticed, shown, footers, state, PAGES, ctx, SP };
}

const render = async (w, page, arg) => { const root = node("main", {}); await w.PAGES[page].render(root, arg); await settle(); return root; };
const choose = async (root, value) => { tagged(root, "ion-segment")[0].listeners.ionChange({ detail: { value } }); await settle(); };
const puts = (w) => w.calls.filter((c) => c[0] === "PUT").map((c) => c.slice(1));

const DETAIL = (state, over) => Object.assign({ ref: `${R}#1`, title: "task 1", closed: false, pr: null, step: "worker",
  history: [{ index: 1, at: "10:00", step: "worker", result: "done", output: "ok" }, { index: 2, at: "10:05", step: "merge", result: "failed", output: "boom" },
            { index: 3, at: "10:06", asked: "owner yes" }],
  row: row(1, { state, epic: EPIC, position: 3, kind: state === "queued" ? "queued" : state === "done" ? "done" : "now" }) }, over);

(async () => {
  const strings = await load("strings.js");
  const en = require(path.join(web, "strings/en.json"));
  strings.setStrings(en, en);
  const out = {};
  const mod = await load("screens/tasks.js");
  const start = async (options) => { const w = world(options); mod.register(w.PAGES, w.ctx); return w; };

  // --- Now: grouped by epic, the rows that wait for the owner first
  let w = await start();
  let root = await render(w, "tasks");
  out.now_titles = all(root, (n) => n.tag === "h3").map(text);
  out.now_headers = tagged(root, "ion-list-header").map(text);
  out.now_has_queued_or_done = out.now_titles.some((x) => /task [4567]/.test(x));
  out.no_step_line = text(tagged(all(root, (n) => n.tag === "ion-item" && n.attrs["data-ref"] === `${R}#3`)[0], "p")[0]);
  out.segments = tagged(root, "ion-segment-button").map((n) => n.attrs.value);
  out.tap_opens = (() => { const item = all(root, (n) => n.tag === "ion-item" && n.attrs["data-ref"] === `${R}#3`)[0]; item.listeners.click({ target: {} }); return w.shown.pop(); })();

  // --- Queue: mode row, parallel, schedule windows, drag, swipe, add
  root = await render(w, "tasks");
  await choose(root, "queue");
  root = w.last = w.root = root;
  const q = () => w.PAGES.tasks.render(root).then(settle);
  out.queue_titles = all(root, (n) => n.tag === "h3").map(text);
  out.queue_text = text(root);
  const modeItem = all(root, (n) => n.attrs && n.attrs["data-mode"] !== undefined)[0];
  out.mode_item_is_there = !!modeItem;
  await modeItem.listeners.click({ target: {} }); await settle();
  const sheet = sheets[sheets.length - 1];
  out.mode_options = sheet.buttons.map((b) => b.text.replace(/\s*✓$/, ""));
  await sheet.buttons.find((b) => /schedule|Schedule/.test(b.text) === false && b.role !== "cancel" && /pause|Pause/.test(b.text)).handler(); await settle();
  out.mode_put = puts(w).pop();
  const input = all(root, (n) => n.tag === "input" && n.attrs["data-parallel"] !== undefined)[0];
  input.value = "3"; await input.listeners.change(); await settle();
  out.parallel_put = puts(w).pop();
  w.noticed.length = 0;
  input.value = "0"; await input.listeners.change(); await settle();
  out.parallel_zero_put = puts(w).pop();
  out.parallel_zero_notice = w.noticed.slice();
  const group = tagged(root, "ion-reorder-group")[0];
  let completed = 0;
  await group.listeners.ionItemReorder({ detail: { from: 0, to: 1, complete: () => { completed++; } } }); await settle();
  out.reorder_put = puts(w).pop(); out.reorder_completed = completed;
  const rm = all(root, (n) => n.tag === "ion-item-option" && n.attrs["data-ref"] === `${R}#5`)[0];
  await rm.listeners.click({ stopPropagation() {} }); await settle();
  out.remove_call = w.calls.filter((c) => c[0] === "DELETE")[0];
  const add = all(root, (n) => n.tag === "input" && n.attrs["data-add"] !== undefined)[0];
  add.value = " o/r#9 ";
  await withText(root, "button", en["button.add"])[0].listeners.click(); await settle();
  out.add_call = w.calls.filter((c) => c[0] === "POST")[0];

  // --- Queue by order: the take, the cards not in the order, the names that resolve to nothing
  w = await start({ picked: { take: { "o/r": "order" }, not_in_order: [{ ref: `${R}#20`, title: "left out" }], unresolved: [{ ref: `${R}#21`, reason: "no open task" }] } });
  const picked = await render(w, "tasks");
  await choose(picked, "queue");
  out.picked_text = text(picked);
  await tagged(picked, "ion-reorder-group")[0].listeners.ionItemReorder({ detail: { from: 0, to: 1, complete: () => {} } }); await settle();
  out.picked_reorder_put = puts(w).pop();

  // --- Done
  w = await start();
  root = await render(w, "tasks");
  await choose(root, "done");
  out.done_titles = all(root, (n) => n.tag === "h3").map(text);

  // --- The task page: footer by state
  out.footer = {};
  for (const s of ["asks the owner", "running", "waiting", "queued", "done"]) {
    w = await start({ detail: DETAIL(s) });
    await render(w, "task", `${R}#1`);
    const last = w.footers[w.footers.length - 1];
    out.footer[s] = last ? tagged(last, "ion-button").map(text).map((x) => x.trim()) : null;
  }
  // answer / stop / move to top
  w = await start({ detail: DETAIL("asks the owner") });
  await render(w, "task", `${R}#1`);
  await tagged(w.footers[w.footers.length - 1], "ion-button")[0].listeners.click(); await settle();
  out.answer_shows = w.shown.pop();

  w = await start({ detail: DETAIL("running") });
  await render(w, "task", `${R}#1`);
  const stop = tagged(w.footers[w.footers.length - 1], "ion-button")[0];
  const before = sheets.length;
  await stop.listeners.click(); await settle();
  out.stop_sheet_opened = sheets.length === before + 1;
  out.stop_posted_before_confirm = w.calls.some((c) => c[0] === "POST");
  const confirm = sheets[sheets.length - 1];
  out.stop_sheet_buttons = confirm.buttons.map((b) => b.role || "confirm");
  await confirm.buttons.find((b) => b.role === "cancel").handler(); await settle();
  out.stop_posted_after_cancel = w.calls.some((c) => c[0] === "POST");
  await confirm.buttons.find((b) => b.role !== "cancel").handler(); await settle();
  out.stop_call = w.calls.filter((c) => c[0] === "POST")[0];

  w = await start({ detail: DETAIL("queued") });
  await render(w, "task", `${R}#5`);
  await tagged(w.footers[w.footers.length - 1], "ion-button")[0].listeners.click(); await settle();
  out.top_put = puts(w).pop();

  w = await start({ detail: DETAIL("queued"), picked: { take: { "o/r": "order" } } });
  await render(w, "task", `${R}#5`);
  await tagged(w.footers[w.footers.length - 1], "ion-button")[0].listeners.click(); await settle();
  out.picked_top_put = puts(w).pop();

  // --- Log: history, failures marked
  w = await start({ detail: DETAIL("running") });
  root = await render(w, "task", `${R}#1`);
  const entries = all(root, (n) => n.attrs && n.attrs["data-entry"] !== undefined);
  out.log_entries = entries.length;
  out.log_failed = entries.filter((n) => /\bfailed\b/.test(n.attrs.class || "")).map((n) => n.attrs["data-entry"]);
  out.task_header = text(root);

  // --- Chat keeps its send and poll behaviour
  await choose(root, "chat");
  w.ctx.state.messages[`${R}#1`] = [{ id: "m0", ref: `${R}#1`, text: "earlier", state: "queued" }];
  root = await render(w, "task", `${R}#1`);
  await choose(root, "chat");
  out.chat_polled = w.calls.some((c) => c[0] === "GET" && c[1].startsWith("/api/chat?ref=") && c[1].endsWith("&id=m0"));
  const box = all(root, (n) => n.tag === "input" && n.attrs["data-chat"] !== undefined)[0];
  box.value = "hello agent";
  await withText(root, "button", en["button.send"])[0].listeners.click(); await settle();
  out.chat_post = w.calls.filter((c) => c[0] === "POST")[0];
  console.log(JSON.stringify(out));
})();
