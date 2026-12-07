// The Report page: one ISO week's merges, ends, rounds and owner answers.
import { t } from "../strings.js";

export function register(PAGES, { el, button, guard }) {
  PAGES.report = {
    tab: "report", lists: true, title: () => t("page.report"),
    async render(root) {
      const week = el("input", { placeholder: t("report.week"), size: "9" });
      const load = async () => {
        const found = await SP.get("/api/report" + (week.value ? "?week=" + encodeURIComponent(week.value) : ""));
        week.value = found.week;
        const list = (items, text) => items.length ? items.map((item) => el("div", {}, text(item))) : [el("div", { class: "muted" }, t("report.none"))];
        root.replaceChildren(
          el("div", { class: "row" }, week, button(t("button.show"), () => guard(load))),
          el("div", { class: "muted" }, found.from + " → " + found.to),
          el("h3", {}, t("report.merged")), ...list(found.merged, (m) => m.ref + " " + (m.pr || "") + " " + m.at),
          el("h3", {}, t("report.ended")), ...list(found.ended, (m) => m.ref + ": " + m.reason + " " + m.at),
          el("h3", {}, t("report.rounds")), ...list(Object.entries(found.rounds), ([role, n]) => role + ": " + n),
          el("div", {}, t("report.owner_answers", { count: found.owner_answers })),
          el("h3", {}, t("report.gave_up")), ...list(found.gave_up, (ref) => ref));
      };
      await load();
    },
  };
}
