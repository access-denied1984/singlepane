// The page frame: the router (`show`, `PAGES`), the notice, the offline banner and the event hooks. The screens are modules
// in screens/, each registering its pages. Text is set with textContent on plain elements only, never on an ion-* one.
import { t, language, loadStrings } from "./strings.js";
import * as look from "./look.js";
import * as tasks from "./screens/tasks.js";
import * as inbox from "./screens/inbox.js";
import * as report from "./screens/report.js";
import * as settings from "./screens/settings.js";

const $ = (selector) => document.querySelector(selector);
const TABS = ["inbox", "tasks", "report", "settings"];
const PAGES = {};      // name -> { tab, title(arg), render(root, arg), footer?(arg), lists?, live? }
const stacks = {};     // tab -> [{ name, arg }]: the pages pushed on it, the tab's own page first
for (const tab of TABS) stacks[tab] = [];
let tab = "tasks";
const state = { pending: null, messages: {} };    // pending: {qid, choice} from a notification link, shown selected; messages: ref -> [ChatJson], this tab only

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child != null) node.append(child);
  return node;
}
const button = (text, onclick, extra) => el("button", Object.assign({ type: "button", onclick }, extra), text);
const show_ = (node, on) => { node.style.display = on ? "" : "none"; };

function notice(text) {
  const node = $("#notice");
  node.textContent = text || "";
  show_(node, !!text);
}
const messageOf = (error) => error.body && error.body.options ? t("error.options", { message: error.message, options: error.body.options.join(", ") }) : error.message;
// `background` shows what fails and leaves the notice otherwise; `guard`, for the user's own action, clears it first.
async function background(work) {
  try { return await work(); } catch (error) { notice(messageOf(error)); }
}
function guard(work) {
  notice("");
  return background(work);
}

function top() {
  const stack = stacks[tab];
  return stack.length ? stack[stack.length - 1] : { name: tab, arg: null };
}

// show(name) switches to a tab (its own pushed pages stay; the tab pressed again returns to its page); show(name, arg) of any
// other page pushes it on the tab it belongs to (the current one when the page names none), with Back and the tab bar hidden.
function show(name, arg) {
  notice("");
  return go(name, arg);
}

function go(name, arg) {
  const page = PAGES[name];
  if (TABS.includes(name) && arg === undefined) {
    if (tab === name) stacks[name].length = 0;
    tab = name;
  } else {
    tab = page.tab && page.tab !== name ? page.tab : tab;
    stacks[tab].push({ name, arg });
  }
  draw();
  return refresh();
}

function back() {
  if (!stacks[tab].length) return;
  notice("");
  stacks[tab].pop();
  draw();
  refresh();
}

function draw() {
  const { name, arg } = top();
  const page = PAGES[name];
  const pushed = stacks[tab].length > 0;
  $("#title span").textContent = page.title(arg);
  show_($("#back"), pushed);
  show_($("#tabs"), !pushed);
  for (const node of document.querySelectorAll("ion-tab-button")) {
    if (node.dataset.tab === tab) node.setAttribute("selected", ""); else node.removeAttribute("selected");
  }
  const footer = $("#footer");
  const content = page.footer ? page.footer(arg) : null;
  footer.replaceChildren(...(content ? [content] : []));
  show_(footer, !!content);
}

let listAt = 0, listTimer = null, listSeconds = 10;   // when the lists were last read, the pending re-read, `api.list_refresh` (from /health)
let flight = null, again = false;                     // the page's read in flight, and an event that came while it ran

// One read writes to the page: every render takes a token, and the screen gets a `root` of its own that stops writing once a newer
// render began. A root that has written stays good (its page's own repaints) until another page is shown or a render fails.
const views = {};                    // name -> the screen's own render; PAGES[name].render goes through the frame
let current = 0, visit = 0, visited = null;
const keyOf = (name, arg) => JSON.stringify([name, arg ?? null]);

async function render() {
  const { name, arg } = top();
  const token = ++current, key = keyOf(name, arg), page = $("#page");
  const fresh = key !== visited;     // the page holds only the frame's Loading
  if (fresh) {                       // another page: the old content goes at once; a re-read of the same one keeps it
    visited = key;
    visit++;
    page.replaceChildren(el("p", { class: "muted" }, t("page.loading")));
  }
  page.setAttribute("aria-busy", "true");
  const where = visit;
  let wrote = false;
  const root = {
    fresh,
    live: () => where === visit && (wrote || token === current),
    replaceChildren(...children) {
      if (!root.live()) return;
      wrote = true;
      page.replaceChildren(...children);
    },
  };
  try {
    await views[name](root, arg);
  } catch (error) {
    if (token === current) failed(error);
  }
  if (token === current) page.removeAttribute("aria-busy");
}

function failed(error) {
  visit++;
  const status = error.status ? t("api.http_error", { status: error.status }) : null;
  $("#page").replaceChildren(el("div", {}, el("p", { class: "err" }, messageOf(error)),
    status && status !== error.message ? el("p", { class: "muted" }, status) : null));
  footer(null);
}

// The page's reads and the inbox count (which the inbox page reads itself) go out together.
async function refresh() {
  listAt = Date.now();
  if (top().name !== "inbox") background(counts);
  await render();
}

// The lists (tasks, inbox, queue, report, the inbox count) are re-read on an event at most once per `api.list_refresh` seconds.
async function refreshLists() {
  listAt = Date.now();
  if (top().name !== "inbox") background(counts);
  if (PAGES[top().name].lists) await render();
}
function lists() {
  const wait = listAt + listSeconds * 1000 - Date.now();
  if (wait <= 0) { clearTimeout(listTimer); listTimer = null; refreshLists(); return; }
  if (!listTimer) listTimer = setTimeout(() => { listTimer = null; refreshLists(); }, wait);
}

// A journal or chat event of the reference shown (history, chat) re-reads that page alone; events during a read make one more.
function shown() {
  if (flight) { again = true; return; }
  flight = render().finally(() => { flight = null; if (again) { again = false; shown(); } });
}

let counting = 0;        // the badge's writes and the reads for it begun: a read that is not the latest of them writes nothing
function count(items) {
  counting++;
  $("#inbox-count").textContent = items.length ? String(items.length) : "";
  show_($("#inbox-badge"), items.length > 0);
}
async function counts() {
  const mine = ++counting;
  const items = await SP.get("/api/inbox");
  if (mine === counting) count(items);
}

const telegram = window.Telegram && window.Telegram.WebApp;
function label() {
  for (const node of document.querySelectorAll("[data-t]")) node.textContent = t(node.dataset.t);
}
// The look (theme, appearance, font, language, strings) is read from /api/look and applied; a changed one redraws the page.
async function reread() {
  await background(() => look.load(SP, telegram));
  label();
  draw();
  refresh();
}

// A page's footer: its action buttons above the tab bar (none hides it); a pushed page sets it on each render, giving its `root`.
function footer(content, root) {
  if (root && !root.live()) return;
  const node = $("#footer");
  node.replaceChildren(...(content ? [content] : []));
  show_(node, !!content);
}

const ctx = { el, button, guard, notice, show, back, refresh, state, count, footer, look: { apply: reread, lang: () => lang } };
for (const screen of [tasks, inbox, report, settings]) screen.register(PAGES, ctx);
// A screen that renders itself again (a segment, a sent message) asks the frame, which does nothing when that page is not shown.
for (const [name, page] of Object.entries(PAGES)) {
  views[name] = page.render;
  page.render = (_root, arg) => (keyOf(name, arg) === keyOf(top().name, top().arg) ? render() : Promise.resolve());
}

function offlineCheck() {
  SP.health().then((found) => {
    const banner = $("#offline");
    show_(banner, !found);
    if (!found) banner.textContent = SP.offlineText();
  });
}

SP.hooks.reconnect = refresh;
SP.hooks.forbidden = () => notice(t("api.reopen"));
SP.hooks.event = (kind, event) => {
  if (kind === "settings") { reread(); return; }
  if (event && event.kind === "chat" && event.chat && state.messages[event.chat.ref]) {
    const list = state.messages[event.chat.ref];
    const index = list.findIndex((m) => m.id === event.chat.id);
    if (index >= 0) list[index] = event.chat;
  }
  const ref = event && (event.ref || (event.chat && event.chat.ref));
  const { name, arg } = top();
  if (ref && ref === arg && PAGES[name].live) shown();
  lists();
};

const { params } = SP;
const lang = language(params, telegram && telegram.initDataUnsafe && telegram.initDataUnsafe.user, window.navigator ? window.navigator.language : "en");
if (document.documentElement) document.documentElement.setAttribute("lang", lang);
if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) document.documentElement.classList.add("ion-palette-dark");   // until /api/look answers

// A notification's link: `qid` opens that question, `choice` (a key of its choices) is shown selected; an older link has `option` (an engine option).
if (params.get("qid")) state.pending = { qid: params.get("qid"), choice: params.get("choice") || (params.get("option") ? "e:" + params.get("option") : null) };
const ready = loadStrings(lang).then(() => {
  label();
  for (const node of document.querySelectorAll("ion-tab-button")) node.addEventListener("click", () => show(node.dataset.tab));
  $("#back").addEventListener("click", back);
});

offlineCheck();
setInterval(offlineCheck, 5000);
SP.health().then((found) => { if (found && found.list_refresh > 0) listSeconds = found.list_refresh; });
ready.then(() => SP.start()).then(() => background(() => look.load(SP, telegram))).then(() => {
  label();
  const first = state.pending ? "inbox" : "tasks";
  return go(first).then(() => state.pending ? go("question", state.pending.qid) : params.get("ref") ? go("task", params.get("ref")) : null);
}, (error) => { notice(error.message); go("tasks"); });
