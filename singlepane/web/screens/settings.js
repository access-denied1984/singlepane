// The Settings page: a placeholder until the settings screens of Task 10 replace this module.
import { t } from "../strings.js";

export function register(PAGES, { el }) {
  PAGES.settings = {
    tab: "settings", title: () => t("page.settings"),
    async render(root) {
      root.replaceChildren(el("p", { class: "muted" }, t("settings.soon")));
    },
  };
}
