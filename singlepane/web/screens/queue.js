// The Queue page (under Tasks): the mode, the parallel limit and the order of the queued tasks.
import { t } from "../strings.js";

export function register(PAGES, { el, button, guard, refresh }) {
  PAGES.queue = {
    tab: "tasks", lists: true, title: () => t("page.queue"),
    async render(root) {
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
      const add = el("input", { placeholder: t("queue.add") });
      const rows = found.tasks.map((task, index) => el("div", { class: "card" },
        el("div", { class: "row" }, el("span", { class: "title" }, task.title), el("span", { class: "state" }, task.state)),
        el("div", { class: "muted" }, task.ref + " · " + task.step),
        el("div", { class: "row" },
          button("↑", () => move(index, -1), index === 0 ? { disabled: "", "aria-label": t("button.up") } : { "aria-label": t("button.up") }),
          button("↓", () => move(index, 1), index === found.tasks.length - 1 ? { disabled: "", "aria-label": t("button.down") } : { "aria-label": t("button.down") }),
          button(t("button.remove"), () => guard(async () => { await SP.del("/api/queue/tasks" + SP.ref(task.ref)); await refresh(); })))));
      root.replaceChildren(
        el("div", { class: "row" }, el("label", {}, t("queue.mode") + " ", mode), el("label", {}, t("queue.parallel") + " ", parallel)),
        el("div", { class: "row grow" }, add, button(t("button.add"), () => guard(async () => {
          await SP.post("/api/queue/tasks", { ref: add.value.trim() }); await refresh(); }))),
        ...(rows.length ? rows : [el("p", { class: "muted" }, t("queue.empty"))]));
    },
  };
}
