// The Chat page (under Tasks): the owner's messages to one task's agent and its replies.
import { t } from "../strings.js";

export function register(PAGES, { el, button, guard, state }) {
  const draw = (list) => list.map((message) => el("div", {},
    el("div", { class: "msg me" }, message.text),
    message.state === "replied" ? el("div", { class: "msg" }, message.reply)
      : message.state === "failed" ? el("div", { class: "msg bad" }, message.error || t("chat.failed"))
      : el("div", { class: "msg muted" }, message.state + "…")));

  async function render(root, ref) {
    if (!ref) return root.replaceChildren(el("p", { class: "muted" }, t("pick.task")));
    const list = state.messages[ref] = state.messages[ref] || [];
    for (const [index, message] of list.entries()) {
      if (message.state === "queued" || message.state === "sent") {
        try { list[index] = await SP.get("/api/chat" + SP.ref(ref) + "&id=" + encodeURIComponent(message.id)); } catch (error) { /* shown on send */ }
      }
    }
    const text = el("input", { placeholder: t("chat.placeholder") });
    const send = () => guard(async () => {
      if (!text.value.trim()) return;
      list.push(await SP.post("/api/chat", { ref, text: text.value }));
      text.value = "";
      await render(root, ref);
    });
    text.addEventListener("keydown", (event) => { if (event.key === "Enter") send(); });
    root.replaceChildren(...draw(list), el("div", { class: "row grow" }, text, button(t("button.send"), send)));
  }

  PAGES.chat = { tab: "tasks", live: true, title: (ref) => t("page.chat") + (ref ? " " + ref : ""), render };
}
