// The Inbox page: the questions waiting for the owner, each answered by one of its options; a deep link asks to confirm first.
import { t } from "../strings.js";

export function register(PAGES, { el, button, guard, refresh, state, count }) {
  async function answer(item, option, text) {
    await guard(async () => {
      await SP.post("/api/answer", { qid: item.qid, option, text: text || undefined });
      state.pending = null;
      await refresh();
    });
  }

  PAGES.inbox = {
    tab: "inbox", lists: true, title: () => t("page.inbox"),
    async render(root) {
      const items = await SP.get("/api/inbox");
      count(items);
      const cards = items.map((item) => {
        const text = el("input", { placeholder: t("inbox.note") });
        const chosen = state.pending && state.pending.qid === item.qid && item.options.includes(state.pending.option) ? state.pending.option : null;
        return el("div", { class: "card" + (chosen ? " confirm" : "") },
          el("div", { class: "title" }, item.title),
          el("div", { class: "muted" }, item.ref + " · " + item.step),
          item.output ? el("pre", {}, item.output) : null,
          item.pr ? el("a", { href: item.pr, target: "_blank", rel: "noopener" }, t("button.pr")) : null,
          chosen ? el("div", {}, t("inbox.confirm", { option: chosen })) : null,
          el("div", { class: "row" }, text, chosen
            ? [button(t("button.confirm"), () => answer(item, chosen, text.value)), button(t("button.cancel"), () => { state.pending = null; refresh(); })]
            : item.options.map((option) => button(option, () => answer(item, option, text.value)))));
      });
      root.replaceChildren(...(cards.length ? cards : [el("p", { class: "muted" }, t("inbox.empty"))]));
    },
  };
}
