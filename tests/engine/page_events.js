// Runs singlepane/web/app.js against a stub page and a stub SP with a fake clock, and prints the requests 20 events cause.
// usage: node page_events.js <app.js>
"use strict";
const fs = require("fs");
const vm = require("vm");
const source = fs.readFileSync(process.argv[2], "utf8");

function run(start, events) {
  let now = 1000000, timers = [];
  const requests = [];
  const element = () => {
    const node = { dataset: {}, classList: { toggle() {} }, hidden: false, textContent: "", className: "",
      append() {}, setAttribute() {}, addEventListener() {}, replaceChildren() {}, querySelector: () => element() };
    return node;
  };
  const tab = (name) => Object.assign(element(), { dataset: { screen: name } });
  const document = {
    createElement: () => element(),
    querySelector: () => element(),
    querySelectorAll: (selector) => (selector === "#nav button" ? ["tasks", "inbox", "queue", "history", "report", "chat"].map(tab) : []),
  };
  const hooks = {};
  const params = new Map(start.ref ? [["ref", start.ref]] : []);
  const SP = {
    hooks, params, ref: (ref) => "?ref=" + encodeURIComponent(ref),
    get: async (path) => { requests.push(path.split("?")[0]); return path.startsWith("/api/task") && path !== "/api/tasks" ? { title: "t", history: [] } : path === "/api/queue" ? { order: [], tasks: [], mode: "always", parallel: 1 } : path === "/api/report" ? { merged: [], ended: [], rounds: {}, gave_up: [], owner_answers: 0 } : []; },
    post: async () => ({}), put: async () => ({}), del: async () => ({}),
    health: async () => ({ list_refresh: 10 }), offlineText: () => "", start: async () => {},
  };
  const context = { document, SP, window: { SP }, console, Date: { now: () => now }, setInterval: () => 0,
    setTimeout: (fn, ms) => { timers.push({ at: now + ms, fn }); return timers.length; }, clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1].fn = null; } };
  context.window.document = document;
  vm.createContext(context);
  vm.runInContext(source, context);
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  const advance = async (ms) => {
    now += ms;
    for (const timer of timers.filter((t) => t.fn && t.at <= now)) { const fn = timer.fn; timer.fn = null; fn(); }
    for (let i = 0; i < 5; i++) await settle();
  };
  return (async () => {
    for (let i = 0; i < 5; i++) await settle();
    requests.length = 0;
    for (let i = 0; i < 20; i++) { hooks.event("journal", { kind: "journal", ref: events.ref, index: i, entry: {} }); await advance(50); }
    const during = requests.slice();
    await advance(10000);
    return { during, after: requests.slice() };
  })();
}

(async () => {
  const lists = await run({}, { ref: "a/b#9" });                 // the tasks screen; events of a task nobody looks at
  const history = await run({ ref: "a/b#1" }, { ref: "a/b#1" }); // the history of the task the events are about
  const other = await run({ ref: "a/b#1" }, { ref: "a/b#9" });   // the history of one task, events of another
  console.log(JSON.stringify({
    history_requests_for_another_ref: other.during.filter((p) => p === "/api/task").length,
    list_requests: lists.after.filter((p) => p === "/api/tasks").length,
    list_requests_in_the_second: lists.during.filter((p) => p === "/api/tasks").length,
    history_requests: history.during.filter((p) => p === "/api/task").length,
  }));
})();
