// Runs singlepane/web/screens/inbox.js against stub nodes and a stub SP (the English table), and prints what each case gives.
// usage: node page_inbox.js <web directory>
"use strict";
const fs = require("fs");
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
function el(tag, attrs, ...children) {
  const made = node(tag, {});
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key.startsWith("on")) made.listeners[key.slice(2)] = value;
    else made.attrs[key] = value;
  }
  for (const child of children.flat()) if (child != null) made.children.push(child);
  return made;
}
const button = (text, onclick, extra) => el("button", Object.assign({ onclick }, extra), text);
const flat = (n) => (typeof n === "string" ? [n] : n.children.flatMap(flat));
const text = (n) => flat(n).join(" ");
const all = (n, ok, out = []) => { if (typeof n === "string") return out; if (ok(n)) out.push(n); n.children.forEach((c) => all(c, ok, out)); return out; };
const tagged = (root, tag) => all(root, (n) => n.tag === tag);
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };

const R = "o/r";
const EPIC = { ref: `${R}#10`, title: "The epic", done: 2, all: 5, read: true };
const choice = (key, label, recommended) => ({ key, label, recommended: !!recommended });
const QUESTION = { qid: `${R}#1@1`, ref: `${R}#1`, title: "task 1", step: "worker", kind: "question", options: [], pr: null, output: "the agent's full text",
  question: { text: "Who runs the live check?", done: ["docs written"], not_done: ["live check"],
    options: [{ id: "worker", label: "The worker runs it", detail: "in a separate folder", recommended: true }, { id: "me", label: "I run it", detail: "", recommended: false }] },
  choices: [choice("a:worker", "The worker runs it", true), choice("a:me", "I run it"), choice("e:stop", "stop"), choice("e:one more round", "one more round")],
  recommended: "worker" };
const MERGE = { qid: `${R}#2@4`, ref: `${R}#2`, title: "task 2", step: "merge", kind: "merge", options: ["yes", "no", "stop"], pr: "https://pr/2", output: null, question: null,
  choices: [choice("e:yes", "yes"), choice("e:no", "no"), choice("e:stop", "stop")], recommended: null };
const NOTICE = { qid: `${R}#0@3`, ref: `${R}#0`, title: "a notice", step: "notify", kind: "notice", options: ["seen"], pr: null, output: "FYI", question: null,
  choices: [choice("e:seen", "seen")], recommended: null };
const UNREAD = { qid: `${R}#3@2`, ref: `${R}#3`, title: "task 3", step: "worker", kind: "question", options: ["retry", "stop"], pr: null,
  output: 'worker: ask_owner {"summary": "raw-marker"}', question: null, reason: "the data holds no `question`",
  choices: [Object.assign(choice("c:0", "Fix it here"), { action: "retry", text: "Fix Here: Fix it here", detail: "in this branch" }), choice("e:retry", "retry"), choice("e:stop", "stop")],
  recommended: null };
const ROWS = { [`${R}#1`]: { epic: EPIC, position: 3 }, [`${R}#2`]: { epic: { ref: `${R}#11`, read: false }, position: 1 } };

async function world(items, options) {
  options = options || {};
  const strings = await load("strings.js");
  strings.setStrings(JSON.parse(fs.readFileSync(path.join(web, "strings", "en.json"), "utf8")));
  const calls = [], noticed = [], shown = [], footers = [], backs = [];
  const SP = {
    ref: (ref) => "?ref=" + encodeURIComponent(ref),
    get: async (p) => {
      calls.push(["GET", p]);
      if (p === "/api/inbox") return JSON.parse(JSON.stringify(items));
      if (p.startsWith("/api/task?")) { const ref = decodeURIComponent(p.split("ref=")[1]); return { ref, row: Object.assign({ epic: null, position: null }, ROWS[ref]) }; }
      return [];
    },
    post: async (p, body) => { calls.push(["POST", p, body]); if (options.fail) throw Object.assign(new Error("already answered"), { status: 409 }); return {}; },
  };
  globalThis.SP = SP;
  globalThis.window = { SP };
  globalThis.document = { body: { append() {} } };
  const PAGES = {};
  const state = { pending: options.pending || null, messages: {} };
  const ctx = { el, button, notice: (m) => noticed.push(m), guard: async (w) => { try { return await w(); } catch (e) { noticed.push(e.message); } },
    refresh: async () => { calls.push(["refresh"]); }, show: (name, arg) => shown.push([name, arg]), back: () => backs.push(1), footer: (n) => footers.push(n),
    count: (list) => calls.push(["count", list.length]), state };
  (await load("screens/inbox.js")).register(PAGES, ctx);
  return { calls, noticed, shown, footers, backs, state, PAGES };
}
const render = async (w, page, arg) => { const root = node("main", {}); await w.PAGES[page].render(root, arg); await settle(); return root; };
const posts = (w) => w.calls.filter((c) => c[0] === "POST").map((c) => c.slice(1));
const radios = (root) => tagged(root, "ion-radio").map((n) => ({ value: n.attrs.value, text: text(n) }));
const group = (root) => tagged(root, "ion-radio-group")[0];
const send = (w) => { const last = w.footers[w.footers.length - 1]; return last && tagged(last, "ion-button").concat(last.tag === "ion-button" ? [last] : [])[0]; };
const pick = async (root, value) => { group(root).listeners.ionChange({ detail: { value } }); await settle(); };
const open = async (items, qid, options) => { const w = await world(items, options); const root = await render(w, "question", qid); return { w, root }; };

(async () => {
  const out = {};

  // the list
  {
    const w = await world([QUESTION, MERGE, NOTICE]);
    const root = await render(w, "inbox");
    const rows = tagged(root, "ion-item");
    out.list_rows = rows.length;
    out.list_badges = rows.map((r) => tagged(r, "ion-badge").map(text).join(""));
    out.list_epics = rows.map((r) => all(r, (n) => "data-epic" in n.attrs).map(text));
    rows[0].listeners.click();
    out.list_open = w.shown.pop();
    out.list_count = w.calls.filter((c) => c[0] === "count").pop();
    const empty = await world([]);
    out.list_empty = text(await render(empty, "inbox"));
  }

  // a question: text, done / not done, choices (the agent's first, the recommended preselected, the engine's after), an own answer
  {
    const { w, root } = await open([QUESTION], QUESTION.qid);
    out.q_text = text(root);
    out.q_radios = radios(root);
    out.q_selected = group(root).attrs.value;
    out.q_send_enabled = !("disabled" in send(w).attrs);
    out.q_send_label = text(send(w));
    out.q_own_hidden = tagged(root, "ion-textarea")[0].style.display;
    await pick(root, "own");
    out.q_own_shown = tagged(root, "ion-textarea")[0].style.display;
    out.q_own_empty_disabled = "disabled" in send(w).attrs;
    tagged(root, "ion-textarea")[0].listeners.ionInput({ target: { value: "do it by hand" } });
    out.q_own_filled_enabled = !("disabled" in send(w).attrs);
    out.q_posted_before_send = posts(w).length;
    await send(w).listeners.click();
    await settle();
    out.q_own_post = posts(w);
    out.q_after_send = { backs: w.backs.length, refreshed: w.calls.some((c) => c[0] === "refresh") };
  }
  {
    const { w, root } = await open([QUESTION], QUESTION.qid);
    await pick(root, "a:me");
    await send(w).listeners.click();
    await settle();
    out.q_agent_post = posts(w);
  }
  {
    const { w, root } = await open([QUESTION], QUESTION.qid);
    await pick(root, "e:one more round");
    await send(w).listeners.click();
    await settle();
    out.q_engine_post = posts(w);
  }

  // an item without a question shows its choices (engine labels translated), and no own answer
  {
    const { w, root } = await open([MERGE], MERGE.qid);
    out.m_radios = radios(root);
    out.m_selected = group(root).attrs.value || null;
    out.m_send_enabled = !("disabled" in send(w).attrs);
    out.m_own = tagged(root, "ion-textarea").length;
    out.m_pr = all(root, (n) => n.tag === "a").map((n) => n.attrs.href);
  }

  // 409: said, and the list is read again
  {
    const { w, root } = await open([QUESTION], QUESTION.qid, { fail: true });
    await send(w).listeners.click();
    await settle();
    out.conflict = { noticed: w.noticed, backs: w.backs.length, refreshed: w.calls.some((c) => c[0] === "refresh") };
  }

  // a link: its choice is selected and nothing is sent; a link with no choice (or one not offered) takes the recommended
  {
    const { w, root } = await open([QUESTION], QUESTION.qid, { pending: { qid: QUESTION.qid, choice: "a:me" } });
    out.link_selected = group(root).attrs.value;
    out.link_posts = posts(w).length;
    out.link_send_enabled = !("disabled" in send(w).attrs);
    out.link_consumed = w.state.pending;
    const bare = await open([QUESTION], QUESTION.qid, { pending: { qid: QUESTION.qid, choice: null } });
    out.link_bare_selected = group(bare.root).attrs.value;
    const gone = await open([QUESTION], QUESTION.qid, { pending: { qid: QUESTION.qid, choice: "a:vanished" } });
    out.link_gone_selected = group(gone.root).attrs.value;
  }

  // a notice: one button, Seen
  {
    const { w, root } = await open([NOTICE], NOTICE.qid);
    out.n_radios = radios(root).length;
    out.n_button = text(send(w));
    out.n_enabled = !("disabled" in send(w).attrs);
    await send(w).listeners.click();
    await settle();
    out.n_post = posts(w);
  }

  // the epic line
  {
    const { root } = await open([QUESTION], QUESTION.qid);
    out.epic_line = all(root, (n) => "data-epic" in n.attrs).map(text);
    const unread = await open([MERGE], MERGE.qid);
    out.epic_unread = all(unread.root, (n) => "data-epic" in n.attrs).map(text);
    const none = await open([NOTICE], NOTICE.qid);
    out.epic_none = all(none.root, (n) => "data-epic" in n.attrs).length;
    const bare = await open([Object.assign({}, NOTICE, { kind: "question", ref: `${R}#7`, qid: `${R}#7@1` })], `${R}#7@1`);
    out.epic_none_task = all(bare.root, (n) => "data-epic" in n.attrs).length;
  }
  // an ask that is no question: the reason, the buttons, the raw text under the fold only
  {
    const { w, root } = await open([UNREAD], UNREAD.qid);
    out.u_text = text(root);
    out.u_radios = radios(root);
    const folds = tagged(root, "ion-accordion-group");
    out.u_fold_open = folds.map((n) => n.attrs.value || null);
    out.u_raw_in_fold = folds.flatMap((n) => all(n, (m) => m.attrs.slot === "content")).map(text);
    const outside = (n) => (typeof n === "string" ? n : n.tag === "ion-accordion-group" ? "" : n.children.map(outside).join(" "));
    out.u_outside_fold = outside(root);
    await pick(root, "c:0");
    await send(w).listeners.click();
    await settle();
    out.u_custom_post = posts(w);
  }
  console.log(JSON.stringify(out));
})();
