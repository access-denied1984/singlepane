// The screens: tasks, inbox, queue, history, report, chat. Text is set with textContent only.
"use strict";
(function () {
  const $ = (selector) => document.querySelector(selector);
  const body = (id) => $("#" + id + " .body");
  let screen = "tasks", current = null, pending = null;      // current: the task of history/chat; pending: {qid, option} to confirm
  const messages = {};                                          // ref -> [ChatJson], this tab only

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

  function notice(text) {
    const node = $("#notice");
    node.textContent = text || "";
    node.hidden = !text;
  }
  async function guard(work) {
    try { notice(""); return await work(); } catch (error) {
      notice(error.body && error.body.options ? error.message + " (options: " + error.body.options.join(", ") + ")" : error.message);
    }
  }

  function show(name, ref) {
    screen = name;
    if (ref) current = ref;
    for (const section of document.querySelectorAll("main section")) section.hidden = section.id !== name;
    for (const tab of document.querySelectorAll("#nav button")) tab.classList.toggle("on", tab.dataset.screen === name);
    for (const mark of document.querySelectorAll("#" + name + " .ref")) mark.textContent = current || "";
    refresh();
  }

  const renderers = { tasks, inbox, queue, history, report, chat };
  let listAt = 0, listTimer = null, listSeconds = 10;   // when the lists were last read, the pending re-read, `api.list_refresh` (from /health)
  let flight = null, again = false;                     // the screen's read in flight, and an event that came while it ran

  async function refresh() {
    listAt = Date.now();
    await guard(() => renderers[screen]());
    if (screen !== "inbox") guard(counts);
  }

  // The lists (tasks, inbox, queue, report, the inbox count) are re-read on an event at most once per `api.list_refresh` seconds.
  async function refreshLists() {
    listAt = Date.now();
    if (["tasks", "inbox", "queue", "report"].includes(screen)) await guard(() => renderers[screen]());
    if (screen !== "inbox") guard(counts);
  }
  function lists() {
    const wait = listAt + listSeconds * 1000 - Date.now();
    if (wait <= 0) { clearTimeout(listTimer); listTimer = null; refreshLists(); return; }
    if (!listTimer) listTimer = setTimeout(() => { listTimer = null; refreshLists(); }, wait);
  }

  // A journal or chat event of the reference shown (history, chat) re-reads that screen alone; events during a read make one more.
  function shown() {
    if (flight) { again = true; return; }
    flight = guard(() => renderers[screen]()).finally(() => { flight = null; if (again) { again = false; shown(); } });
  }
  async function counts() {
    const items = await SP.get("/api/inbox");
    $("#inbox-count").textContent = items.length ? "(" + items.length + ")" : "";
  }

  function taskCard(task) {
    return el("div", { class: "card" },
      el("div", { class: "row" }, el("span", { class: "title" }, task.title), el("span", { class: "state " + task.state.replace(/ /g, "-") }, task.state)),
      el("div", { class: "muted" }, task.ref + " · " + task.step + (task.since ? " · since " + task.since : "")),
      task.last_output ? el("pre", {}, task.last_output) : null,
      el("div", { class: "row" },
        button("History", () => show("history", task.ref)), button("Chat", () => show("chat", task.ref)),
        task.pr ? el("a", { href: task.pr, target: "_blank", rel: "noopener" }, "PR") : null));
  }

  async function tasks() {
    const list = await SP.get("/api/tasks");
    body("tasks").replaceChildren(...(list.length ? list.map(taskCard) : [el("p", { class: "muted" }, "No tasks.")]));
  }

  async function answer(item, option, text) {
    await guard(async () => {
      await SP.post("/api/answer", { qid: item.qid, option, text: text || undefined });
      pending = null;
      await refresh();
    });
  }

  async function inbox() {
    const items = await SP.get("/api/inbox");
    $("#inbox-count").textContent = items.length ? "(" + items.length + ")" : "";
    const cards = items.map((item) => {
      const text = el("input", { placeholder: "note (optional)" });
      const chosen = pending && pending.qid === item.qid && item.options.includes(pending.option) ? pending.option : null;
      return el("div", { class: "card" + (chosen ? " confirm" : "") },
        el("div", { class: "title" }, item.title),
        el("div", { class: "muted" }, item.ref + " · " + item.step),
        item.output ? el("pre", {}, item.output) : null,
        item.pr ? el("a", { href: item.pr, target: "_blank", rel: "noopener" }, "PR") : null,
        chosen ? el("div", {}, "Answer “" + chosen + "”?") : null,
        el("div", { class: "row" }, text, chosen
          ? [button("Confirm " + chosen, () => answer(item, chosen, text.value)), button("Cancel", () => { pending = null; refresh(); })]
          : item.options.map((option) => button(option, () => answer(item, option, text.value)))));
    });
    body("inbox").replaceChildren(...(cards.length ? cards : [el("p", { class: "muted" }, "Nothing is asked of you.")]));
  }

  async function queue() {
    const found = await SP.get("/api/queue");
    const edit = (change) => guard(async () => { await SP.put("/api/queue", change); await refresh(); });
    const move = (index, step) => {
      const order = found.order.slice();
      [order[index], order[index + step]] = [order[index + step], order[index]];
      edit({ order });
    };
    const mode = el("select", { onchange: () => edit({ mode: mode.value }) },
      ["always", "schedule", "pause", found.mode].filter((v, i, all) => all.indexOf(v) === i).map((name) => el("option", name === found.mode ? { selected: "" } : {}, name)));
    const parallel = el("input", { type: "number", min: "1", value: String(found.parallel), size: "3",
      onchange: () => edit({ parallel: parseInt(parallel.value, 10) }) });
    const add = el("input", { placeholder: "repository#number" });
    const rows = found.tasks.map((task, index) => el("div", { class: "card" },
      el("div", { class: "row" }, el("span", { class: "title" }, task.title), el("span", { class: "state" }, task.state)),
      el("div", { class: "muted" }, task.ref + " · " + task.step),
      el("div", { class: "row" },
        button("↑", () => move(index, -1), index === 0 ? { disabled: "" } : {}),
        button("↓", () => move(index, 1), index === found.tasks.length - 1 ? { disabled: "" } : {}),
        button("Remove", () => guard(async () => { await SP.del("/api/queue/tasks" + SP.ref(task.ref)); await refresh(); })))));
    body("queue").replaceChildren(
      el("div", { class: "row" }, el("label", {}, "mode ", mode), el("label", {}, "parallel ", parallel)),
      el("div", { class: "row grow" }, add, button("Add", () => guard(async () => {
        await SP.post("/api/queue/tasks", { ref: add.value.trim() }); await refresh(); }))),
      ...(rows.length ? rows : [el("p", { class: "muted" }, "The queue is empty.")]));
  }

  async function history() {
    if (!current) return body("history").replaceChildren(el("p", { class: "muted" }, "Pick a task."));
    const found = await SP.get("/api/task" + SP.ref(current));
    body("history").replaceChildren(
      el("div", { class: "title" }, found.title + (found.closed ? " (closed)" : "")),
      el("div", { class: "muted" }, "step: " + (found.step || "—") + (found.pr ? " · " : "") ),
      found.pr ? el("a", { href: found.pr, target: "_blank", rel: "noopener" }, "PR") : null,
      el("div", { class: "row" }, button("Chat", () => show("chat", current))),
      ...found.history.map((entry) => el("div", { class: "entry" },
        el("div", { class: "muted" }, "#" + entry.index + " " + (entry.at || "")),
        el("div", {}, entry.step ? entry.step + ": " + (entry.result || "") : "asked: " + (entry.asked || "")),
        entry.output ? el("pre", {}, entry.output) : null)));
  }

  async function report() {
    const week = el("input", { placeholder: "YYYY-Www", size: "9" });
    const load = async () => {
      const found = await SP.get("/api/report" + (week.value ? "?week=" + encodeURIComponent(week.value) : ""));
      week.value = found.week;
      const list = (items, text) => items.length ? items.map((item) => el("div", {}, text(item))) : [el("div", { class: "muted" }, "none")];
      body("report").replaceChildren(
        el("div", { class: "row" }, week, button("Show", () => guard(load))),
        el("div", { class: "muted" }, found.from + " → " + found.to),
        el("h3", {}, "Merged"), ...list(found.merged, (m) => m.ref + " " + (m.pr || "") + " " + m.at),
        el("h3", {}, "Ended"), ...list(found.ended, (m) => m.ref + ": " + m.reason + " " + m.at),
        el("h3", {}, "Rounds"), ...list(Object.entries(found.rounds), ([role, n]) => role + ": " + n),
        el("div", {}, "Owner answers: " + found.owner_answers),
        el("h3", {}, "Gave up"), ...list(found.gave_up, (ref) => ref));
    };
    await load();
  }

  function draw(list) {
    return list.map((message) => el("div", {},
      el("div", { class: "msg me" }, message.text),
      message.state === "replied" ? el("div", { class: "msg" }, message.reply)
        : message.state === "failed" ? el("div", { class: "msg", style: "color:var(--bad)" }, message.error || "failed")
        : el("div", { class: "msg muted" }, message.state + "…")));
  }
  async function chat() {
    if (!current) return body("chat").replaceChildren(el("p", { class: "muted" }, "Pick a task."));
    const list = messages[current] = messages[current] || [];
    for (const [index, message] of list.entries()) {
      if (message.state === "queued" || message.state === "sent") {
        try { list[index] = await SP.get("/api/chat" + SP.ref(current) + "&id=" + encodeURIComponent(message.id)); } catch (error) { /* shown on send */ }
      }
    }
    const text = el("input", { placeholder: "message to the agent" });
    const send = () => guard(async () => {
      if (!text.value.trim()) return;
      list.push(await SP.post("/api/chat", { ref: current, text: text.value }));
      text.value = "";
      await chat();
    });
    text.addEventListener("keydown", (event) => { if (event.key === "Enter") send(); });
    body("chat").replaceChildren(...draw(list), el("div", { class: "row grow" }, text, button("Send", send)));
  }

  function offlineCheck() {
    SP.health().then((found) => {
      const banner = $("#offline");
      banner.hidden = !!found;
      if (!found) banner.textContent = SP.offlineText();
    });
  }

  SP.hooks.reconnect = refresh;
  SP.hooks.forbidden = () => notice("reopen the Mini App");
  SP.hooks.event = (kind, event) => {
    if (event && event.kind === "chat" && event.chat && messages[event.chat.ref]) {
      const list = messages[event.chat.ref];
      const index = list.findIndex((m) => m.id === event.chat.id);
      if (index >= 0) list[index] = event.chat;
    }
    const ref = event && (event.ref || (event.chat && event.chat.ref));
    if (ref && ref === current && (screen === "history" || screen === "chat")) shown();
    lists();
  };
  for (const tab of document.querySelectorAll("#nav button")) tab.addEventListener("click", () => show(tab.dataset.screen));

  const { params } = SP;
  if (params.get("ref")) current = params.get("ref");
  if (params.get("qid") && params.get("option")) pending = { qid: params.get("qid"), option: params.get("option") };
  offlineCheck();
  setInterval(offlineCheck, 5000);
  SP.health().then((found) => { if (found && found.list_refresh > 0) listSeconds = found.list_refresh; });
  SP.start().then(() => show(pending ? "inbox" : params.get("ref") ? "history" : "tasks"), (error) => { notice(error.message); show("tasks"); });
})();
