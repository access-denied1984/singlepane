// Runs singlepane/web/fields.js and screens/settings.js against stub nodes and a stub SP, and prints what each case gives.
// usage: node page_settings.js <web directory>
"use strict";
const path = require("path");
const { pathToFileURL } = require("url");
const web = process.argv[2];
const load = (name) => import(pathToFileURL(path.join(web, name)).href);

function node(tag, attrs) {
  return { tag, attrs: Object.assign({}, attrs), children: [], listeners: {}, style: {},
    append(...c) { this.children.push(...c); }, replaceChildren(...c) { this.children = c; },
    setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(k, f) { this.listeners[k] = f; } };
}
function el(tag, attrs, ...children) {
  const made = node(tag, {});
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") made.attrs.class = value;
    else if (key.startsWith("on")) made.listeners[key.slice(2)] = value;
    else made.attrs[key] = value;
  }
  for (const child of children.flat()) if (child != null) made.children.push(child);
  return made;
}
const button = (text, onclick, extra) => el("button", Object.assign({ onclick }, extra), text);
const flat = (n) => (typeof n === "string" ? [n] : n.children.flatMap(flat));
const text = (n) => flat(n).join(" ");
const all = (n, ok, out = []) => { if (typeof n === "string") return out; if (ok(n)) out.push(n); n.children.forEach((c) => all(c, ok, out)); return out; };
const byPath = (root, p) => all(root, (n) => n.attrs && n.attrs["data-path"] === p)[0];
const buttons = (root, label) => all(root, (n) => n.tag === "button" && flat(n).join("") === label);
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };

const sec = (path_, value, schema, extra) => Object.assign({ path: path_, segments: path_.split("."), value, layer: "shipped", below: null, schema,
  machine_only: false, secret: false, readonly: false }, extra);
const SECTIONS = () => [
  sec("queue.parallel", 2, { type: "integer", minimum: 1 }, { layer: "machine", below: { value: 1, layer: "shipped" } }),
  sec("queue.mode", "always", { type: "string", enum: ["always", "schedule", "pause"] }),
  sec("roles.worker.models", ["claude:sonnet"], { type: "array", items: { type: "string" } }),
  sec("roles.worker.effort", "medium", { type: "string", enum: ["low", "medium", "high"] }),
  sec("telegram.owners", [11, 22], { type: "array", items: { type: "integer" } }, { machine_only: true }),
  sec("telegram.token_file", "/x/token", { type: "string" }, { secret: true, readonly: true }),
  sec('repositories."o/r".base_order', [["name version", "commit date"]], { type: "array", items: { type: "array", items: { type: "string" } } }),
  sec('workflows.task.on."merge: behind"', "merge base", { oneOf: [{ type: "string" }, { type: "object" }] }),
  sec("agents.claude.env.X", "{env:X}", { type: "string" }),
  sec("daemon.poll_interval", 60, { type: "integer", minimum: 1, description: "Seconds between polls." }),
  sec("daemon.quiet_poll_interval", 600, { type: "integer", minimum: 1 }),
  sec("web.public_readonly", ["api"], { type: "array", items: { type: "string" } }, { readonly: true }),
  sec("look.theme", "telegram", { type: "string" }), sec("look.appearance", "system", { type: "string", enum: ["system", "light", "dark"] }),
  sec("look.font", "", { type: "string" }), sec("look.language", "", { type: "string" }),
  sec("look.fonts", ["Inter", "Roboto"], { type: "array", items: { type: "string" } }),
  sec("telegram.notify", ["all"], { type: "array", items: { type: "string" } }),
  sec("repository_defaults.merge_waits_for_threads", true, { type: "boolean" }),
];
function view(extra) {
  return Object.assign({ version: "v1", repository: null, listener: "local", editable: true, sections: SECTIONS(), tables: [],
    providers: [{ name: "claude", kind: "subscription", models: ["sonnet"], layers: ["shipped"], state: "open", reason: "ok", reopens: null, used_by: ["worker"], removable: false },
                { name: "extra", kind: "local", models: ["m"], layers: ["machine"], state: "closed", reason: "down", reopens: null, used_by: [], removable: true }],
    roles: [{ name: "worker", models: [{ model: "claude:sonnet", open: true, reason: "ok" }, { model: "extra:m", open: false, reason: "down" }], picks: "claude:sonnet", waits_until: null, error: null }],
  }, extra);
}
const LOOK = { theme: { name: "telegram", light: {}, dark: {} }, appearance: "system", font: "", language: "en", language_setting: "", mode: "auto",
  languages: ["en", "ru"], fonts: ["Inter", "Roboto"], strings: {} };

// as the server answers: no section = the list of sections, else that section alone
function read(full, p) {
  const name = new URL(p, "http://x").searchParams.get("section");
  if (!name) return { version: full.version, sections: [...new Set(full.sections.map((s) => s.segments[0]))].map((k) => ({ path: k, title: "Title " + k })) };
  return Object.assign(full, { sections: full.sections.filter((s) => s.segments[0] === name) });
}

function world(options) {
  options = options || {};
  const calls = [];
  const state = { view: options.view || view(), puts: [], failure: null, applied: 0 };
  const SP = {
    get: async (p) => {
      calls.push(["GET", p]);
      if (p.startsWith("/api/settings")) return read(JSON.parse(JSON.stringify(state.view)), p);
      if (p === "/api/providers") return options.providers || [];
      if (p.startsWith("/api/look")) return LOOK;
      if (p.startsWith("/api/roles/")) return { role: "worker", instruction: "/x.md", layer: "machine", text: "do it", version: "v1.abc" };
      return [];
    },
    put: async (p, body) => {
      calls.push(["PUT", p, body]);
      state.puts.push(body);
      if (state.failure) { const f = state.failure; state.failure = null; throw Object.assign(new Error(f.error), { status: f.status, body: f }); }
      const next = JSON.parse(JSON.stringify(state.view));
      for (const [key, value] of Object.entries(body.set || {})) { const s = next.sections.find((x) => x.path === key); if (s) { s.value = value; s.layer = "machine"; } }
      for (const key of body.reset || []) { const s = next.sections.find((x) => x.path === key); if (s) s.layer = "shipped"; }
      next.version = "v" + (state.puts.length + 1);
      state.view = next;
      return next;
    },
    post: async () => ({}), del: async () => ({}), params: new Map(),
  };
  const timers = [];
  globalThis.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
  globalThis.clearTimeout = () => {};
  const PAGES = {};
  const noticed = [];
  const refreshed = [];
  const reapplied = [];
  globalThis.SP = SP;
  globalThis.window = { SP };
  return { calls, state, SP, PAGES, noticed, refreshed, reapplied, timers,
    ctx: { el, button, notice: (m) => noticed.push(m), guard: async (w) => w(), refresh: async () => { refreshed.push(1); },
      show: (name, arg) => { shownPages.push([name, arg]); }, look: { apply: (l) => reapplied.push(l) } } };
}
const shownPages = [];

(async () => {
  const strings = await load("strings.js");
  const en = require(path.join(web, "strings/en.json"));
  strings.setStrings(en, en);
  const fields = await load("fields.js");
  const out = {};

  // --- the field builder: one widget per key kind
  const kinds = {};
  for (const s of SECTIONS()) kinds[s.path] = fields.describe(s, view()).widget;
  out.widgets = kinds;
  const d = (p, v) => fields.describe(SECTIONS().find((s) => s.path === p), v || view());
  out.description = d("daemon.poll_interval").description;
  out.secret_reason = d("telegram.token_file").reason;
  out.phone_reason = d("web.public_readonly", view({ listener: "public" })).reason;
  out.not_editable_reason = d("queue.mode", view({ editable: false })).reason;
  out.parse_int_bad = fields.parse(d("queue.parallel"), "0").error;
  out.parse_int_ok = fields.parse(d("queue.parallel"), "4").value;
  out.parse_list_ints = fields.parse(d("telegram.owners"), "5, 6").value;
  out.parse_json_bad = fields.parse(d('repositories."o/r".base_order'), "{").error;

  // --- the screen
  const settings = await load("screens/settings.js");
  const w = world();
  settings.register(w.PAGES, w.ctx);
  const root = el("div", {});
  await w.PAGES.settings.render(root);
  out.root_groups = ["settings.group.look", "settings.group.work", "settings.group.notifications", "settings.group.all"].map((k) => text(root).includes(en[k]));

  // search: `poll` finds both keys
  const search = all(root, (n) => n.attrs && n.attrs["data-search"] !== undefined)[0];
  search.listeners.ionInput({ detail: { value: "poll" } });
  await settle();
  out.search_paths = all(root, (n) => n.attrs && n.attrs["data-path"]).map((n) => n.attrs["data-path"]).sort();

  // a saved change shows the toast with Undo, and Undo sends the previous value
  const w2 = world();
  settings.register(w2.PAGES, w2.ctx);
  const all2 = el("div", {});
  await w2.PAGES["settings-section"].render(all2, "queue");
  const parallel = byPath(all2, "queue.parallel");
  const input = all(parallel, (n) => n.attrs && n.attrs["data-input"] !== undefined)[0];
  input.attrs.value = "5";
  await input.listeners.ionChange({ detail: { value: "5" } });
  await settle();
  out.put_set = w2.state.puts[0];
  out.toast_text = text(all2).includes(en["settings.saved"]);
  const undo = buttons(all2, en["button.undo"])[0];
  out.has_undo = !!undo;
  // the `settings` event of our own PUT re-renders the same page: the toast stays
  await w2.PAGES["settings-section"].render(all2, "queue");
  out.toast_after_event = text(all2).includes(en["settings.saved"]) && buttons(all2, en["button.undo"]).length === 1;
  await undo.listeners.click();
  await settle();
  out.undo_put = w2.state.puts[1];
  // no machine value before → Undo is a reset
  const mode = byPath(all2, "queue.mode");
  const select = all(mode, (n) => n.attrs && n.attrs["data-input"] !== undefined)[0];
  await select.listeners.ionChange({ detail: { value: "pause" } });
  await settle();
  const undo2 = buttons(all2, en["button.undo"])[0];
  await undo2.listeners.click();
  await settle();
  out.undo_reset_put = w2.state.puts[w2.state.puts.length - 1];

  // 409 → reload and notice; 400 with a path → the error at that field
  const w3 = world();
  settings.register(w3.PAGES, w3.ctx);
  const page3 = el("div", {});
  await w3.PAGES["settings-section"].render(page3, "queue");
  const gets = () => w3.calls.filter((c) => c[1].startsWith("/api/settings")).length;
  const before = gets();
  w3.state.failure = { status: 409, error: "settings changed", version: "v9" };
  await all(byPath(page3, "queue.parallel"), (n) => n.attrs && n.attrs["data-input"] !== undefined)[0].listeners.ionChange({ detail: { value: "3" } });
  await settle();
  out.conflict_reloaded = gets() > before;
  out.conflict_notice = w3.noticed.includes(en["settings.conflict"]);
  w3.state.failure = { status: 400, error: "must be at least 1", path: "queue.parallel" };
  await all(byPath(page3, "queue.parallel"), (n) => n.attrs && n.attrs["data-input"] !== undefined)[0].listeners.ionChange({ detail: { value: "3" } });
  await settle();
  out.field_error = text(byPath(page3, "queue.parallel")).includes("must be at least 1");
  out.field_error_not_elsewhere = !text(byPath(page3, "queue.mode")).includes("must be at least 1");

  // public listener: a read-only key shows the lock and no input
  const wp = world({ view: view({ listener: "public" }) });
  settings.register(wp.PAGES, wp.ctx);
  const pub = el("div", {});
  await wp.PAGES["settings-section"].render(pub, "web");
  const lock = byPath(pub, "web.public_readonly");
  out.locked_icon = all(lock, (n) => n.tag === "ion-icon" && n.attrs.name === "lock-closed-outline").length;
  out.locked_inputs = all(lock, (n) => n.attrs && n.attrs["data-input"] !== undefined).length;

  // Look rows write the look keys and the page re-applies the look
  const wl = world();
  settings.register(wl.PAGES, wl.ctx);
  const rootl = el("div", {});
  await wl.PAGES.settings.render(rootl);
  const written = {};
  for (const key of ["theme", "appearance", "font", "language"]) {
    const row = byPath(rootl, "look." + key);
    const sel = all(row, (n) => n.attrs && n.attrs["data-input"] !== undefined)[0];
    const value = { theme: "linear", appearance: "dark", font: "Roboto", language: "ru" }[key];
    await sel.listeners.ionChange({ detail: { value } });
    await settle();
    written[key] = wl.state.puts[wl.state.puts.length - 1].set;
  }
  out.look_written = written;
  out.look_reapplied = wl.reapplied.length >= 4;
  out.look_options = {
    font: all(byPath(rootl, "look.font"), (n) => n.tag === "ion-select-option").map((n) => n.attrs.value),
    language: all(byPath(rootl, "look.language"), (n) => n.tag === "ion-select-option").map((n) => n.attrs.value),
  };

  // Subscriptions: bars from /api/providers, a stale reading marked with its time, «not read yet» for null
  const reading = (stale) => ({ at: "2026-12-07T10:30:00+00:00", five_hour: 42, week: 17, five_hour_resets: "2026-12-07T15:00:00+00:00", week_resets: "2026-12-10T00:00:00+00:00", stale });
  const provs = (r1, r2) => [{ name: "claude", kind: "subscription", state: "open", reason: "ok", reopens: null, reading: r1 },
                             { name: "codex", kind: "subscription", state: "open", reason: "ok", reopens: null, reading: r2 }];
  const ws = world({ providers: provs(reading(false), null) });
  settings.register(ws.PAGES, ws.ctx);
  const subs = el("div", {});
  await ws.PAGES["settings-subs"].render(subs);
  out.bars = all(subs, (n) => n.tag === "ion-progress-bar").map((n) => n.attrs.value);
  out.not_read = text(subs).includes(en["settings.not_read"]);
  out.fresh_has_no_stale = !text(subs).includes(en["settings.stale"].replace("{time}", ""));
  const ws2 = world({ providers: provs(reading(true), null) });
  settings.register(ws2.PAGES, ws2.ctx);
  const subs2 = el("div", {});
  await ws2.PAGES["settings-subs"].render(subs2);
  out.stale_marked = text(subs2).includes(en["settings.stale"].replace("{time}", "10:30"));

  // providers view: Remove only when removable; Add provider is one PUT
  const wv = world();
  settings.register(wv.PAGES, wv.ctx);
  const provPage = el("div", {});
  await wv.PAGES["settings-providers"].render(provPage);
  const removes = buttons(provPage, en["button.remove"]);
  out.remove_count = removes.length;
  const name = all(provPage, (n) => n.attrs && n.attrs["data-add"] === "name")[0];
  const kind = all(provPage, (n) => n.attrs && n.attrs["data-add"] === "kind")[0];
  name.attrs.value = "local2"; name.listeners.ionInput && name.listeners.ionInput({ detail: { value: "local2" } });
  kind.attrs.value = "local"; kind.listeners.ionChange && kind.listeners.ionChange({ detail: { value: "local" } });
  const before2 = wv.state.puts.length;
  await buttons(provPage, en["button.add_provider"])[0].listeners.click();
  await settle();
  out.add_puts = wv.state.puts.length - before2;
  out.add_body = wv.state.puts[wv.state.puts.length - 1] && wv.state.puts[wv.state.puts.length - 1].set;
  await removes[0].listeners.click();
  await settle();
  out.remove_body = wv.state.puts[wv.state.puts.length - 1].reset;

  // roles view: offers provider:model not yet in the list, and shows the pick
  const wr = world();
  settings.register(wr.PAGES, wr.ctx);
  const rolePage = el("div", {});
  await wr.PAGES["settings-role"].render(rolePage, "worker");
  out.role_picks = text(rolePage).includes("claude:sonnet") && text(rolePage).includes(en["settings.picks"].replace("{model}", "claude:sonnet"));
  out.role_offers = all(rolePage, (n) => n.tag === "ion-select-option").map((n) => n.attrs.value).filter((v) => v.includes(":"));

  // the instruction of a role: shown, saved with its version, reset
  const wi = world({ view: view({ sections: [...SECTIONS(), sec("roles.worker.instruction", "/x.md", { type: "string" })] }) });
  settings.register(wi.PAGES, wi.ctx);
  const instr = el("div", {});
  await wi.PAGES["settings-role"].render(instr, "worker");
  const area = all(instr, (n) => n.tag === "ion-textarea" && n.attrs.value === "do it")[0];
  out.instruction_shown = !!area;
  const puts = [], dels = [];
  wi.SP.put = async (p, body) => { puts.push([p, body]); return {}; };
  wi.SP.del = async (p) => { dels.push(p); return {}; };
  area.listeners.ionInput({ detail: { value: "new text" } });
  await buttons(instr, en["button.save"])[0].listeners.click();
  await buttons(instr, en["button.reset"])[0].listeners.click();
  out.instruction_put = puts[0];
  out.instruction_del = dels[0];

  // the page refreshes on a `settings` event: the page re-reads /api/settings on render (app.js re-renders the current page)
  const w4 = world();
  settings.register(w4.PAGES, w4.ctx);
  const a = el("div", {}), b = el("div", {});
  await w4.PAGES.settings.render(a);
  const n0 = w4.calls.filter((c) => c[1].startsWith("/api/settings")).length;
  await w4.PAGES.settings.render(b);
  out.rerender_reads = w4.calls.filter((c) => c[1].startsWith("/api/settings")).length - n0;

  // the page reads a section only when the owner opens it
  const wo = world();
  settings.register(wo.PAGES, wo.ctx);
  const reads = () => wo.calls.splice(0).map((c) => c[1]).filter((p) => p.startsWith("/api/settings"));
  await wo.PAGES.settings.render(el("div", {}));
  out.reads_root = reads();
  const listPage = el("div", {});
  await wo.PAGES["settings-all"].render(listPage);
  out.reads_list = reads();
  out.listed = text(listPage).includes("Title daemon");
  all(listPage, (n) => n.attrs && n.attrs["data-go"] === "settings-section" && text(n).includes("Title daemon"))[0].listeners.click();
  out.opened = shownPages[shownPages.length - 1];
  const sectionPage = el("div", {});
  await wo.PAGES["settings-section"].render(sectionPage, "daemon");
  out.reads_section = reads();
  out.section_paths = all(sectionPage, (n) => n.attrs && n.attrs["data-path"]).map((n) => n.attrs["data-path"]);
  // the list of the first page is drawn before any answer
  const wh = world();
  wh.SP.get = () => new Promise(() => {});
  settings.register(wh.PAGES, wh.ctx);
  const early = el("div", {});
  wh.PAGES.settings.render(early);
  await settle();
  out.early = all(early, (n) => n.attrs && n.attrs["data-go"]).map((n) => n.attrs["data-go"]);

  // a section read that answers after a later page's does not replace what that page holds
  const wq = world();
  const plain = wq.SP.get;
  let release;
  const gate = new Promise((r) => { release = r; });
  wq.SP.get = async (p) => { if (p.endsWith("section=roles")) await gate; return plain(p); };
  settings.register(wq.PAGES, wq.ctx);
  const slow = wq.PAGES["settings-roles"].render(el("div", {}));
  const queuePage = el("div", {});
  await wq.PAGES["settings-queue"].render(queuePage);
  release();
  await slow;
  await all(byPath(queuePage, "queue.parallel"), (n) => n.attrs && n.attrs["data-input"] !== undefined)[0].listeners.ionChange({ detail: { value: "7" } });
  await settle();
  await buttons(queuePage, en["button.undo"])[0].listeners.click();
  await settle();
  out.late_undo = wq.state.puts[wq.state.puts.length - 1].set;

  // a toast whose timer fires after its page was left paints nothing and throws nothing
  const wt = world();
  settings.register(wt.PAGES, wt.ctx);
  let left = false;
  const rootLeft = Object.assign(el("div", {}), { live: () => !left });
  await wt.PAGES.settings.render(rootLeft);
  await all(byPath(rootLeft, "look.theme"), (n) => n.attrs && n.attrs["data-input"] !== undefined)[0].listeners.ionChange({ detail: { value: "linear" } });
  await settle();
  left = true;
  await wt.PAGES["settings-queue"].render(el("div", {}));
  try { wt.timers[wt.timers.length - 1].fn(); out.late_toast = "quiet"; } catch (error) { out.late_toast = error.message; }

  // a conflict after a write: the search still reads what the page does not hold
  const wc = world();
  settings.register(wc.PAGES, wc.ctx);
  const rootc = el("div", {});
  await wc.PAGES.settings.render(rootc);
  const choose = async (value) => {
    await all(byPath(rootc, "look.theme"), (n) => n.attrs && n.attrs["data-input"] !== undefined)[0].listeners.ionChange({ detail: { value } });
    await settle();
  };
  await choose("linear");
  wc.state.failure = { status: 409, error: "settings changed", version: "v9" };
  await choose("github");
  all(rootc, (n) => n.attrs && n.attrs["data-search"] !== undefined)[0].listeners.ionInput({ detail: { value: "poll" } });
  await settle();
  out.search_after_conflict = all(rootc, (n) => n.attrs && n.attrs["data-path"]).map((n) => n.attrs["data-path"]).sort();

  // back at the root (the frame holds only its Loading): the list is drawn before any answer
  const wb = world();
  settings.register(wb.PAGES, wb.ctx);
  await wb.PAGES.settings.render(el("div", {}));
  wb.SP.get = () => new Promise(() => {});
  const back = Object.assign(el("div", {}), { fresh: true });
  wb.PAGES.settings.render(back);
  await settle();
  out.early_on_return = all(back, (n) => n.attrs && n.attrs["data-go"]).map((n) => n.attrs["data-go"]);

  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
