// Runs singlepane/web/screens/report.js against stub nodes and a stub SP, and prints what each case gives.
// usage: node page_report.js <web directory>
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
  if (tag === "ion-modal") made.present = async () => { sheets.push(made); };
  return made;
}
const button = (text, onclick, extra) => el("button", Object.assign({ onclick }, extra), text);
const flat = (n) => (typeof n === "string" ? [n] : n.children.flatMap(flat));
const text = (n) => flat(n).join(" ");
const all = (n, ok, out = []) => { if (typeof n === "string") return out; if (ok(n)) out.push(n); n.children.forEach((c) => all(c, ok, out)); return out; };
const tagged = (root, tag) => all(root, (n) => n.tag === tag);
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };

const two = (n) => String(n).padStart(2, "0");
const ymd = (d) => `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}`;
const shift = (d, days) => { const x = new Date(d); x.setDate(x.getDate() + days); return x; };
const today = new Date(); today.setHours(12, 0, 0, 0);
const monday = shift(today, -((today.getDay() + 6) % 7));

const R = "o/r";
const BASE = () => ({
  week: "2026-W49", from: "2026-11-30T00:00:00+01:00", to: "2026-12-07T00:00:00+01:00",
  merged: [{ ref: `${R}#1`, pr: "u", at: "2026-12-02T10:00:00+00:00" }],
  ended: [{ ref: `${R}#1`, reason: "done", at: "2026-12-02T10:30:00+00:00" }],
  rounds: { worker: 2, reviewer: 1 }, owner_answers: 3, gave_up: [`${R}#4`],
  done: { merged: [{ ref: `${R}#1`, title: "task one", pr: "u", at: "x", took_minutes: 125 }], median_minutes: 125, longest: { ref: `${R}#1`, minutes: 125 },
          epics: [{ ref: `${R}#epic-10`, title: "The epic", done: 1, all: 3, added: 1, added_known: true }] },
  limits: { state: "measured", not_recorded: false,
            providers: [{ name: "claude", five_hour: 20, week: 55, five_hour_resets: null, week_resets: null, at: "x" }],
            by_task: [{ ref: `${R}#1`, title: "task one", tokens: { input: 1, output: 2, cache_read: 3, cache_write: 4 }, percent_week: 3.4, measured_runs: 2, unmeasured_runs: 1, rate: null }],
            by_role: [{ role: "worker", tokens: { input: 1, output: 2, cache_read: 3, cache_write: 4 }, percent_week: 3.4, measured_runs: 2, unmeasured_runs: 0, rate: null }],
            rates: [] },
  stuck: { first_review: { accepted: 1, reviewed: 2 }, asked: 2, waited_minutes: 40, round_limit: [`${R}#2`], gave_up: [`${R}#4`], fixes: [`${R}#3`],
           fixes_since: "2026-11-20T10:00:00+01:00", causes: { checks_failed: 2, base_conflict: 0 } },
});

function world(report) {
  const calls = [], shown = [];
  const SP = { get: async (p) => { calls.push(p); return JSON.parse(JSON.stringify(typeof report === "function" ? report(p) : report)); } };
  globalThis.SP = SP;
  globalThis.window = { SP };
  globalThis.document = { body: { append() {} } };
  const PAGES = {};
  const ctx = { el, button, notice() {}, guard: async (w) => w(), show: (name, arg) => shown.push([name, arg]) };
  return { calls, shown, PAGES, ctx };
}
const query = (call) => Object.fromEntries(new URLSearchParams(call.split("?")[1]));
const render = async (w) => { const root = node("main", {}); await w.PAGES.report.render(root); await settle(); return root; };
const choose = async (root, value) => { tagged(root, "ion-segment")[0].listeners.ionChange({ detail: { value } }); await settle(); };
const click = async (n) => { await n.listeners.click({ stopPropagation() {} }); await settle(); };

(async () => {
  const strings = await load("strings.js");
  const en = require(path.join(web, "strings/en.json"));
  const ru = require(path.join(web, "strings/ru.json"));
  strings.setStrings(en, en);
  const out = {};
  const mod = await load("screens/report.js");
  const start = async (report) => { const w = world(report || BASE()); mod.register(w.PAGES, w.ctx); return w; };

  // --- the first read is this week, and the three blocks come before More
  let w = await start();
  let root = await render(w);
  out.first_query = query(w.calls[0]);
  out.segments = tagged(root, "ion-segment-button").map((n) => n.attrs.value);
  const headers = tagged(root, "ion-list-header").map(text);
  out.headers = headers.map((h) => h.trim());
  out.more_after_blocks = headers.findIndex((h) => h.includes(en["report.more"])) > headers.findIndex((h) => h.includes(en["report.stuck"]));
  const whole = text(root);
  out.more = { ended: whole.includes("done") && whole.includes(`${R}#1`), rounds: /worker\s*:?\s*2/.test(whole), answers: whole.includes(en["report.owner_answers"].replace("{count}", "3")) };
  out.done_row = text(all(root, (n) => n.tag === "ion-item" && n.attrs["data-ref"] === `${R}#1`)[0]);
  out.percent_shown = whole.includes("≈ 3.4 %") && whole.includes("+ 1 not measured");
  out.caveat = tagged(root, "ion-note").concat(all(root, (n) => n.attrs && n.attrs.class === "muted")).some((n) => text(n).includes(en["report.limits_caveat"]));
  out.fixes_scope = whole.includes(en["report.fixes_scope"]);
  out.cause_rows = whole.includes("Checks failed") && !whole.includes("Base conflict");
  out.epic_row = text(all(root, (n) => n.tag === "ion-item" && n.attrs["data-ref"] === `${R}#epic-10`)[0]);

  // --- a task row opens the task page
  await click(all(root, (n) => n.tag === "ion-item" && n.attrs["data-ref"] === `${R}#1`)[0]);
  out.row_opens = w.shown.pop();

  // --- Day / Week / Month set from and to; arrows step; Next is off at the current one
  const nav = (r) => tagged(r, "ion-button").filter((n) => n.attrs["data-nav"]);
  const next = (r) => nav(r).find((n) => n.attrs["data-nav"] === "next");
  const prev = (r) => nav(r).find((n) => n.attrs["data-nav"] === "prev");
  out.next_disabled_now = "disabled" in next(root).attrs;
  await choose(root, "day"); out.day = query(w.calls[w.calls.length - 1]);
  root = await render(w); out.day_expected = [ymd(today), ymd(shift(today, 1))];
  await click(prev(root)); out.day_prev = query(w.calls[w.calls.length - 1]);
  out.day_prev_expected = [ymd(shift(today, -1)), ymd(today)];
  w.calls.length = 0; root = await render(w); out.next_enabled_after_prev = !("disabled" in next(root).attrs);
  await click(next(root)); out.day_next_back = query(w.calls[w.calls.length - 1]);
  await choose(root, "week"); out.week = query(w.calls[w.calls.length - 1]); out.week_expected = [ymd(monday), ymd(shift(monday, 7))];
  await choose(root, "month");
  out.month = query(w.calls[w.calls.length - 1]);
  out.month_expected = [ymd(new Date(today.getFullYear(), today.getMonth(), 1)), ymd(new Date(today.getFullYear(), today.getMonth() + 1, 1))];
  root = await render(w);
  await click(prev(root));
  out.month_prev = query(w.calls[w.calls.length - 1]);
  out.month_prev_expected = [ymd(new Date(today.getFullYear(), today.getMonth() - 1, 1)), ymd(new Date(today.getFullYear(), today.getMonth(), 1))];

  // --- Custom opens the date sheet; its Show sets from and to (to is the last day shown)
  const before = sheets.length;
  await choose(root, "custom");
  out.custom_sheet = sheets.length === before + 1;
  const sheet = sheets[sheets.length - 1];
  const dates = tagged(sheet, "ion-datetime");
  dates[0].value = "2026-12-01T09:00:00"; dates[1].value = "2026-12-03T09:00:00";
  const ok = all(sheet, (n) => n.attrs && n.attrs["data-show"] !== undefined)[0];
  sheet.dismiss = async () => {};
  await click(ok);
  out.custom = query(w.calls[w.calls.length - 1]);
  root = await render(w);
  out.custom_arrows_off = "disabled" in next(root).attrs && "disabled" in prev(root).attrs;

  // --- limits that were not recorded
  for (const state of ["none", "no_readings"]) {
    const report = BASE();
    report.limits = Object.assign(report.limits, { state, not_recorded: true, providers: [], by_role: state === "none" ? [] : report.limits.by_role.map((r) => Object.assign(r, { percent_week: null, measured_runs: 0, unmeasured_runs: 1 })),
      by_task: state === "none" ? [] : report.limits.by_task.map((r) => Object.assign(r, { percent_week: null, measured_runs: 0, unmeasured_runs: 1 })) });
    w = await start(report);
    root = await render(w);
    out["state_" + state] = { not_recorded: text(root).includes(en["report.not_recorded"]), no_percent: !text(root).includes("≈") && !text(root).includes(en["report.limits_caveat"]) };
  }

  // --- fixes: the scope line, and where the record starts
  const recent = BASE(); recent.stuck.fixes_since = "2026-12-03T10:00:00+01:00";                       // the week starts before the record does
  w = await start(recent);
  root = await render(w);
  out.since_shown = text(root).includes(en["report.fixes_since"].replace("{since}", "2026-12-03"));
  const later = BASE(); later.stuck.fixes_since = "2026-11-01T10:00:00+01:00";
  w = await start(later); root = await render(w);
  out.since_hidden = !text(root).includes(en["report.fixes_since"].replace("{since}", "2026-11-01"));
  const none = BASE(); none.stuck.fixes = []; none.stuck.fixes_since = null;
  w = await start(none); root = await render(w);
  out.scope_without_fixes = text(root).includes(en["report.fixes_scope"]);

  // --- a read that fails: the page shows the error, not what the tab before it left; the period can still be changed
  let failing = true;
  w = await start(() => { if (failing) throw new Error("internal error: boom"); return BASE(); });
  root = node("main", {});
  root.append(el("p", {}, "left by another tab"));
  await w.PAGES.report.render(root); await settle();
  out.failed = { error: text(root).includes("internal error: boom"), title: text(root).includes(en["report.failed"]), stale: text(root).includes("left by another tab"),
                 segments: tagged(root, "ion-segment-button").length };
  failing = false;
  await choose(root, "day");
  out.recovered = text(root).includes("task one") && !text(root).includes("internal error: boom");

  // --- Russian
  strings.setStrings(ru, en);
  w = await start(); root = await render(w);
  out.ru_caveat = text(root).includes("Включает другое использование тех же аккаунтов");
  console.log(JSON.stringify(out));
})();
