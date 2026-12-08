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
async function guard(work) {
  try { notice(""); return await work(); } catch (error) {
    notice(error.body && error.body.options ? t("error.options", { message: error.message, options: error.body.options.join(", ") }) : error.message);
  }
}

function top() {
  const stack = stacks[tab];
  return stack.length ? stack[stack.length - 1] : { name: tab, arg: null };
}

// show(name) switches to a tab (its own pushed pages stay; the tab pressed again returns to its page); show(name, arg) of any
// other page pushes it on the tab it belongs to (the current one when the page names none), with Back and the tab bar hidden.
function show(name, arg) {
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

async function render() {
  const { name, arg } = top();
  await guard(() => PAGES[name].render($("#page"), arg));
}

async function refresh() {
  listAt = Date.now();
  await render();
  if (top().name !== "inbox") guard(counts);
}

// The lists (tasks, inbox, queue, report, the inbox count) are re-read on an event at most once per `api.list_refresh` seconds.
async function refreshLists() {
  listAt = Date.now();
  if (PAGES[top().name].lists) await render();
  if (top().name !== "inbox") guard(counts);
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

function count(items) {
  $("#inbox-count").textContent = items.length ? String(items.length) : "";
  show_($("#inbox-badge"), items.length > 0);
}
async function counts() {
  count(await SP.get("/api/inbox"));
}

const telegram = window.Telegram && window.Telegram.WebApp;
function label() {
  for (const node of document.querySelectorAll("[data-t]")) node.textContent = t(node.dataset.t);
}
// The look (theme, appearance, font, language, strings) is read from /api/look and applied; a changed one redraws the page.
async function reread() {
  await guard(() => look.load(SP, telegram));
  label();
  draw();
  refresh();
}

// A page's footer: its action buttons above the tab bar (none hides it); a pushed page sets it on each render.
function footer(content) {
  const node = $("#footer");
  node.replaceChildren(...(content ? [content] : []));
  show_(node, !!content);
}

const ctx = { el, button, guard, notice, show, back, refresh, state, count, footer, look: { apply: reread, lang: () => lang } };
for (const screen of [tasks, inbox, report, settings]) screen.register(PAGES, ctx);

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
ready.then(() => SP.start()).then(() => guard(() => look.load(SP, telegram))).then(() => {
  label();
  const first = state.pending ? "inbox" : "tasks";
  return show(first).then(() => state.pending ? show("question", state.pending.qid) : params.get("ref") ? show("task", params.get("ref")) : null);
}, (error) => { notice(error.message); show("tasks"); });
