// The Tasks page (Now / Queue / Done) and the task page (Log / Chat): the owner's view of the work, its queue and one task's journal and chat.
import { t } from "../strings.js";

export function register(PAGES, { el, button, guard, notice, refresh, show, footer, state }) {
  const asking = (task) => task.state.startsWith("asks");
  // Under `queue.take = "order"` the order says what is taken: the server is told which rows moved and keeps the names (an epic, a closed card).
  const byOrder = (found) => Object.values(found.take || {}).includes("order");
  let view = "now", taskView = "log", taskRef = null;

  const segment = (value, labels, change) => el("ion-segment", { value, onionChange: (event) => change(event.detail.value) },
    Object.entries(labels).map(([name, label]) => el("ion-segment-button", { value: name }, el("ion-label", {}, el("span", {}, label)))));
  const MARK = "\u2713";

  const sheet = async (header, buttons) => {
    const made = el("ion-action-sheet", { header });
    made.buttons = buttons;
    document.body.append(made);
    await made.present();
  };

  // ---- the lists
  const epicHeader = (epic) => !epic ? t("tasks.no_epic")
    : epic.read ? t("tasks.epic", { title: epic.title, done: epic.done, all: epic.all }) : t("tasks.epic_unread", { ref: epic.ref });

  const item = (task, extra) => el("ion-item", { "data-ref": task.ref, button: "", detail: "false", onclick: () => show("task", task.ref) },
    el("ion-label", {},
      el("h3", {}, task.title),
      el("p", {}, task.ref + (task.step ? " · " + task.step : "") + (task.since ? " · " + t("tasks.since", { since: task.since }) : "")),
      task.last_output ? el("p", {}, task.last_output) : null),
    el("ion-note", { slot: "end" }, el("span", {}, task.position ? "#" + task.position + " · " + task.state : task.state)),
    extra);

  function now(list) {
    const rows = list.filter((task) => task.kind === "now");
    rows.sort((a, b) => asking(b) - asking(a));
    const groups = new Map();
    for (const task of rows) {
      const key = task.epic ? task.epic.ref : "";
      if (!groups.has(key)) groups.set(key, { epic: task.epic, rows: [] });
      groups.get(key).rows.push(task);
    }
    if (!rows.length) return [el("p", { class: "muted" }, t("tasks.none"))];
    return [...groups.values()].map((group) => el("ion-list", {},
      el("ion-list-header", {}, el("ion-label", {}, el("span", {}, epicHeader(group.epic)))), group.rows.map((task) => item(task))));
  }

  function done(list) {
    const rows = list.filter((task) => task.kind === "done");
    return rows.length ? [el("ion-list", {}, rows.map((task) => item(task)))] : [el("p", { class: "muted" }, t("tasks.none_done"))];
  }

  const queueReads = () => Promise.all([SP.get("/api/queue?view=page"), SP.get("/api/settings?section=queue")]);

  function queue(list, [found, settings]) {
    const queued = list.filter((task) => task.kind === "queued");
    const windows = (settings.sections.find((section) => section.path === "queue.schedule") || {}).value || [];
    const edit = (change) => guard(async () => { await SP.put("/api/queue", change); await refresh(); });
    const modes = { always: t("queue.mode.always"), schedule: t("queue.mode.schedule"), pause: t("queue.mode.pause") };
    const pick = () => sheet(t("queue.mode"), [
      ...Object.entries(modes).map(([mode, label]) => ({ text: mode === found.mode ? label + " " + MARK : label, handler: () => edit({ mode }) })),
      { text: t("button.cancel"), role: "cancel", handler: () => {} }]);
    const parallel = el("input", { type: "number", min: "1", value: String(found.parallel), "data-parallel": "",
      onchange: () => edit({ parallel: parseInt(parallel.value, 10) }) });
    const add = el("input", { placeholder: t("queue.add"), "data-add": "" });
    const reorder = (event) => {
      const { from, to, complete } = event.detail;
      const refs = queued.map((task) => task.ref);
      refs.splice(to, 0, refs.splice(from, 1)[0]);
      complete();
      const queuedSet = new Set(refs);
      return edit(byOrder(found) ? { rows: refs } : { order: [...found.order.filter((ref) => !queuedSet.has(ref)), ...refs] });
    };
    const remove = (task) => (event) => {
      event.stopPropagation();
      return guard(async () => { await SP.del("/api/queue/tasks" + SP.ref(task.ref)); await refresh(); });
    };
    const reasons = { closed: t("queue.unresolved.closed"), unknown: t("queue.unresolved.unknown"), no_open_task: t("queue.unresolved.no_open_task") };
    const aside = (heading, rows) => ((rows || []).length ? el("ion-list", {}, el("ion-list-header", {}, el("ion-label", {}, el("span", {}, t(heading)))),
      rows.map(([ref, note]) => el("ion-item", {}, el("ion-label", {}, el("span", {}, ref), el("div", { class: "desc" }, note))))) : null);
    return [
      el("ion-list", {},
        el("ion-item", { "data-mode": "", button: "", onclick: pick },
          el("ion-label", {}, el("span", {}, t("queue.mode"))), el("ion-note", { slot: "end" }, el("span", {}, modes[found.mode] || found.mode))),
        el("ion-item", {}, el("ion-label", {}, el("span", {}, t("queue.parallel"))), parallel),
        windows.length ? el("ion-item", {}, el("ion-label", {}, el("span", {}, t("queue.schedule", { windows: windows.join(", ") })))) : null),
      el("ion-list", {}, el("ion-item", {}, add, button(t("button.add"), () => guard(async () => {
        await SP.post("/api/queue/tasks", { ref: add.value.trim() }); await refresh(); })))),
      queued.length
        ? el("ion-list", {}, el("ion-reorder-group", { disabled: "false", onionItemReorder: reorder }, queued.map((task) => el("ion-item-sliding", {},
          item(task, el("ion-reorder", { slot: "end" })),
          el("ion-item-options", { side: "end" }, el("ion-item-option", { color: "danger", "data-ref": task.ref, onclick: remove(task) }, el("span", {}, t("button.remove"))))))))
        : el("p", { class: "muted" }, t("queue.empty")),
      aside("queue.not_in_order", (found.not_in_order || []).map((one) => [one.ref, one.title])),
      aside("queue.unresolved", (found.unresolved || []).map((one) => [one.ref, reasons[one.reason.replaceAll(" ", "_")] || one.reason])),
    ].filter(Boolean);
  }

  // A failed Queue read keeps the segment above it: `view` stays "queue", so without it Now and Done could not be reached.
  const unread = (error) => {
    const status = error.status ? t("api.http_error", { status: error.status }) : null;
    return [el("p", { class: "err" }, error.message), status && status !== error.message ? el("p", { class: "muted" }, status) : null].filter(Boolean);
  };

  PAGES.tasks = {
    tab: "tasks", lists: true, title: () => t("page.tasks"),
    async render(root) {
      const shown = view;
      const reading = shown === "queue" ? queueReads().then((found) => ({ found }), (error) => ({ error })) : null;   // beside the tasks
      const list = await SP.get("/api/tasks?view=page");
      const queued = await reading;
      const body = queued ? (queued.error ? unread(queued.error) : queue(list, queued.found)) : shown === "done" ? done(list) : now(list);
      root.replaceChildren(segment(view, { now: t("segment.now"), queue: t("segment.queue"), done: t("segment.done") }, (value) => { view = value; guard(() => PAGES.tasks.render(root)); }), ...body);
    },
  };

  // ---- one task
  const logOf = (found) => found.history.map((entry) => el("div", { class: "entry" + (/fail/.test(entry.result || "") ? " failed" : ""), "data-entry": String(entry.index) },
    el("div", { class: "muted" }, "#" + entry.index + " " + (entry.at || "")),
    el("div", {}, entry.step ? t("history.entry", { step: entry.step, result: entry.result || "" }) : t("history.asked", { asked: entry.asked || "" })),
    entry.output ? el("pre", {}, entry.output) : null));

  const draw = (list) => list.map((message) => el("div", {},
    el("div", { class: "msg me" }, message.text),
    message.state === "replied" ? el("div", { class: "msg" }, message.reply)
      : message.state === "failed" ? el("div", { class: "msg bad" }, message.error || t("chat.failed"))
      : el("div", { class: "msg muted" }, message.state + "…")));

  const messagesOf = (ref) => (state.messages[ref] = state.messages[ref] || []);
  // The messages still on their way are read again.
  const reread = (ref) => Promise.all(messagesOf(ref).map(async (message, index) => {
    if (message.state === "queued" || message.state === "sent") {
      try { messagesOf(ref)[index] = await SP.get("/api/chat" + SP.ref(ref) + "&id=" + encodeURIComponent(message.id)); } catch (error) { /* shown on send */ }
    }
  }));

  function chat(root, ref) {
    const list = messagesOf(ref);
    const text = el("input", { placeholder: t("chat.placeholder"), "data-chat": "" });
    const send = () => guard(async () => {
      if (!text.value.trim()) return;
      list.push(await SP.post("/api/chat", { ref, text: text.value }));
      text.value = "";
      await PAGES.task.render(root, ref);
    });
    text.addEventListener("keydown", (event) => { if (event.key === "Enter") send(); });
    return [...draw(list), el("div", { class: "row grow" }, text, button(t("button.send"), send))];
  }

  const action = (label, onclick, color) => el("ion-button", color ? { expand: "block", color, onclick } : { expand: "block", onclick }, el("span", {}, label));

  function footerOf(found, ref) {
    const row = found.row;
    if ((found.actions || []).includes("restart")) return action(t("button.restart"), () => guard(async () => { await SP.post("/api/task/restart", { ref }); await refresh(); }));
    if (!row || found.closed || row.kind === "done") return null;
    if (asking(row)) return action(t("button.answer"), () => show("inbox"));
    if (row.kind === "queued" || row.state === "queued") {
      return action(t("button.top"), () => guard(async () => {
        const found_ = await SP.get("/api/queue?view=page");
        const moved = [ref, ...found_.order.filter((one) => one !== ref)];
        await SP.put("/api/queue", byOrder(found_) ? { rows: moved } : { order: moved });
        await refresh();
      }));
    }
    return action(t("button.stop"), () => sheet(t("task.stop_confirm"), [
      { text: t("button.stop"), role: "destructive", handler: () => guard(async () => { await SP.post("/api/task/stop", { ref }); await refresh(); }) },
      { text: t("button.cancel"), role: "cancel", handler: () => {} }]), "danger");
  }

  PAGES.task = {
    tab: "tasks", live: true, title: (ref) => t("page.task") + (ref ? " " + ref : ""),
    async render(root, ref) {
      if (!ref) return root.replaceChildren(el("p", { class: "muted" }, t("pick.task")));
      if (ref !== taskRef) { taskRef = ref; taskView = "log"; }
      const reading = taskView === "chat" ? reread(ref) : null;
      const found = await SP.get("/api/task" + SP.ref(ref));
      await reading;
      footer(footerOf(found, ref), root);
      const row = found.row;
      const head = [
        el("div", { class: "title" }, found.closed ? t("history.closed", { title: found.title }) : found.title),
        el("div", { class: "muted" }, t("history.step", { step: found.step || "—" }) + (row ? " · " + row.state : "")),
        row && row.epic ? el("div", { class: "muted" }, epicHeader(row.epic) + (row.position ? " · #" + row.position : "")) : null,
        found.pr ? el("a", { href: found.pr, target: "_blank", rel: "noopener" }, t("button.pr")) : null];
      const body = taskView === "chat" ? chat(root, ref) : logOf(found);
      root.replaceChildren(...head.filter(Boolean), segment(taskView, { log: t("segment.log"), chat: t("segment.chat") }, (value) => { taskView = value; guard(() => PAGES.task.render(root, ref)); }), ...body);
    },
  };
}
