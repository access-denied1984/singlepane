// The Tasks page: every task with its state, and the way to its history, chat and the queue.
import { t } from "../strings.js";

export function register(PAGES, { el, button, show }) {
  function card(task) {
    return el("div", { class: "card" },
      el("div", { class: "row" }, el("span", { class: "title" }, task.title), el("span", { class: "state " + task.state.replace(/ /g, "-") }, task.state)),
      el("div", { class: "muted" }, task.ref + " · " + task.step + (task.since ? " · " + t("tasks.since", { since: task.since }) : "")),
      task.last_output ? el("pre", {}, task.last_output) : null,
      el("div", { class: "row" },
        button(t("button.history"), () => show("history", task.ref)), button(t("button.chat"), () => show("chat", task.ref)),
        task.pr ? el("a", { href: task.pr, target: "_blank", rel: "noopener" }, t("button.pr")) : null));
  }

  PAGES.tasks = {
    tab: "tasks", lists: true, title: () => t("page.tasks"),
    async render(root) {
      const list = await SP.get("/api/tasks");
      root.replaceChildren(
        el("div", { class: "row" }, button(t("button.queue"), () => show("queue"))),
        ...(list.length ? list.map(card) : [el("p", { class: "muted" }, t("tasks.none"))]));
    },
  };
}
