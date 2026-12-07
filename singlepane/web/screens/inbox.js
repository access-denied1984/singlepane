// The Inbox page: the questions waiting for the owner, each answered by one of its options; a deep link asks to confirm first.
import { t } from "../strings.js";

// What an item offers: its choices (a role's options `a:<id>` first, then the engine's `e:<option>`); an item of an older engine has options only.
export const choicesOf = (item) => item.choices || item.options.map((option) => ({ key: "e:" + option, label: option }));

// An engine option is labelled from the strings table (`option.<option with spaces as _>`), a role's option as written.
export function labelOf(choice) {
  if (!choice.key.startsWith("e:")) return choice.label;
  const key = "option." + choice.key.slice(2).replace(/ /g, "_"), found = t(key);
  return found === key ? choice.key.slice(2) : found;
}

export function register(PAGES, { el, button, guard, refresh, state, count }) {
  async function answer(item, key, text) {
    await guard(async () => {
      const own = key.slice(2), note = text || undefined;
      await SP.post("/api/answer", key.startsWith("a:") ? { qid: item.qid, choice: { option: own, text: note } } : { qid: item.qid, option: own, text: note });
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
        const choices = choicesOf(item);
        const mine = state.pending && state.pending.qid === item.qid ? choices.find((c) => c.key === state.pending.choice) : null;
        return el("div", { class: "card" + (mine ? " confirm" : "") },
          el("div", { class: "title" }, item.title),
          el("div", { class: "muted" }, item.ref + " · " + item.step),
          item.question ? el("p", {}, item.question.text) : null,
          item.question ? el("ol", {}, item.question.options.map((o) => el("li", {}, o.label + (o.detail ? " — " + o.detail : "")))) : null,
          item.output ? el("pre", {}, item.output) : null,
          item.pr ? el("a", { href: item.pr, target: "_blank", rel: "noopener" }, t("button.pr")) : null,
          mine ? el("div", {}, t("inbox.confirm", { option: labelOf(mine) })) : null,
          el("div", { class: "row" }, text, mine
            ? [button(t("button.confirm"), () => answer(item, mine.key, text.value)), button(t("button.cancel"), () => { state.pending = null; refresh(); })]
            : choices.map((choice) => button(labelOf(choice), () => answer(item, choice.key, text.value)))));
      });
      root.replaceChildren(...(cards.length ? cards : [el("p", { class: "muted" }, t("inbox.empty"))]));
    },
  };
}
