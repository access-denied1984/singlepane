// The History page (under Tasks): one task's journal, as written by its agents.
import { t } from "../strings.js";

export function register(PAGES, { el, button, show }) {
  PAGES.history = {
    tab: "tasks", live: true, title: (ref) => t("page.history") + (ref ? " " + ref : ""),
    async render(root, ref) {
      if (!ref) return root.replaceChildren(el("p", { class: "muted" }, t("pick.task")));
      const found = await SP.get("/api/task" + SP.ref(ref));
      root.replaceChildren(
        el("div", { class: "title" }, found.closed ? t("history.closed", { title: found.title }) : found.title),
        el("div", { class: "muted" }, t("history.step", { step: found.step || "—" })),
        found.pr ? el("a", { href: found.pr, target: "_blank", rel: "noopener" }, t("button.pr")) : null,
        el("div", { class: "row" }, button(t("button.chat"), () => show("chat", ref))),
        ...found.history.map((entry) => el("div", { class: "entry" },
          el("div", { class: "muted" }, "#" + entry.index + " " + (entry.at || "")),
          el("div", {}, entry.step ? t("history.entry", { step: entry.step, result: entry.result || "" }) : t("history.asked", { asked: entry.asked || "" })),
          entry.output ? el("pre", {}, entry.output) : null)));
    },
  };
}
