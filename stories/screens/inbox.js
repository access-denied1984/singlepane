// The Inbox: the list of what waits for the owner (a badge of each item's kind), and a pushed question page where one choice is selected and Send answers.
// A notification's link opens its question with the link's choice selected; nothing is sent before Send.
import { t } from "../strings.js";

// What an item offers: its choices (a role's options `a:<id>` first, then the engine's `e:<option>`); an item of an older engine has options only.
export const choicesOf = (item) => item.choices || item.options.map((option) => ({ key: "e:" + option, label: option }));

// An engine option is labelled from the strings table (`option.<option with spaces as _>`), a role's option as written.
export function labelOf(choice) {
  if (!choice.key.startsWith("e:")) return choice.label;
  const key = "option." + choice.key.slice(2).replace(/ /g, "_"), found = t(key);
  return found === key ? choice.key.slice(2) : found;
}

const OWN = "own";
const COLORS = { question: "primary", merge: "success", notice: "medium" };
const kindText = (kind) => kind === "merge" ? t("inbox.kind.merge") : kind === "notice" ? t("inbox.kind.notice") : t("inbox.kind.question");

export function register(PAGES, { el, guard, notice, refresh, show, back, footer, state, count }) {
  let picked = { qid: null, key: null, text: "" };   // the question page's selection and own text; it outlives a re-read of the page

  // The frame drops a stale render's writes to `root` and the footer; what else a render changes (the badge, the selection) it must
  // not touch either, so it stops after a read once a newer render took over.
  const stale = (root) => !!root.live && !root.live();

  // The epic line of an item: the item names the epic and the position; of an older engine, which does not, its task's row does
  // (the row is none for a notice).
  async function rowOf(item) {
    if (item.epic !== undefined) return item;
    if (item.kind === "notice") return null;
    try { return (await SP.get("/api/task" + SP.ref(item.ref))).row || null; } catch (error) { return null; }
  }
  const epicLine = (row) => {
    if (!row || !row.epic) return null;
    const epic = row.epic.read ? t("inbox.epic", { title: row.epic.title, done: row.epic.done, all: row.epic.all }) : t("tasks.epic_unread", { ref: row.epic.ref });
    return el("div", { class: "muted", "data-epic": "" }, [epic, row.position ? t("inbox.position", { position: row.position }) : null].filter(Boolean).join(" · "));
  };

  PAGES.inbox = {
    tab: "inbox", lists: true, title: () => t("page.inbox"),
    async render(root) {
      const items = await SP.get("/api/inbox");
      if (stale(root)) return;
      count(items);
      const rows = await Promise.all(items.map(rowOf));
      const kind = (item) => item.kind || "question";
      root.replaceChildren(items.length
        ? el("ion-list", {}, items.map((item, index) => el("ion-item", { button: "", detail: "true", "data-qid": item.qid, onclick: () => show("question", item.qid) },
          el("ion-label", {}, el("h3", {}, item.title), el("p", {}, item.ref + " · " + item.step), epicLine(rows[index])),
          el("ion-badge", { slot: "end", color: COLORS[kind(item)] || "medium" }, el("span", {}, kindText(kind(item)))))))
        : el("p", { class: "muted" }, t("inbox.empty")));
    },
  };

  // The choice shown selected when the page first opens: the link's (when the item still offers it), else the recommended one.
  function firstPick(qid, choices) {
    const link = state.pending && state.pending.qid === qid ? state.pending.choice : null;
    if (state.pending && state.pending.qid === qid) state.pending = null;
    const found = choices.find((choice) => choice.key === link) || choices.find((choice) => choice.recommended);
    picked = { qid, key: found ? found.key : null, text: "" };
  }

  // `chosen` is the choice of `key`: one of an ask that is no question (`c:`) carries the action and the text to send.
  const requestOf = (qid, key, text, chosen) => key === OWN ? { qid, choice: { text: text.trim() } }
    : key.startsWith("c:") ? { qid, option: chosen.action, text: chosen.text }
    : key.startsWith("a:") ? { qid, choice: { option: key.slice(2) } } : { qid, option: key.slice(2) };

  PAGES.question = {
    tab: "inbox", lists: true, title: () => t("page.question"),
    async render(root, qid) {
      const items = await SP.get("/api/inbox");
      if (stale(root)) return;
      count(items);
      const item = items.find((one) => one.qid === qid);
      if (!item) {
        footer(null, root);
        root.replaceChildren(el("p", { class: "muted" }, t("inbox.already_answered")));
        return;
      }
      const row = await rowOf(item), choices = choicesOf(item), asked = item.question, seen = item.kind === "notice";
      if (stale(root)) return;
      if (picked.qid !== qid) firstPick(qid, choices);
      if (seen) picked.key = choices[0].key;

      const ready = () => !!picked.key && (picked.key !== OWN || !!picked.text.trim());
      const label = seen ? t("button.seen") : t("button.send");
      const send = el("ion-button", { expand: "block", onclick: () => submit() }, el("span", {}, label));
      const sync = () => { if (ready()) send.removeAttribute("disabled"); else send.setAttribute("disabled", ""); };
      async function submit() {
        if (!ready()) return;
        let conflict = false;
        await guard(async () => {
          try { await SP.post("/api/answer", requestOf(qid, picked.key, picked.text, choices.find((choice) => choice.key === picked.key))); } catch (error) { if (error.status !== 409) throw error; conflict = true; }
          picked = { qid: null, key: null, text: "" };
          back();
          await refresh();
          if (conflict) notice(t("inbox.already_answered"));
        });
      }

      const detailOf = (choice) => { const own = asked && asked.options.find((option) => "a:" + option.id === choice.key); return own ? own.detail : choice.detail || ""; };
      const radio = (key, name, detail, recommended) => el("ion-item", {},
        el("ion-radio", { value: key, justify: "start", "label-placement": "end" },
          el("div", {}, el("span", {}, name),
            recommended ? el("div", { class: "muted" }, t("inbox.recommended")) : null,
            detail ? el("div", { class: "muted" }, detail) : null)));
      const own = el("ion-textarea", { "auto-grow": "", fill: "outline", placeholder: t("inbox.own_placeholder"), value: picked.text,
        onionInput: (event) => { picked.text = event.target.value || ""; sync(); } });
      const box = el("ion-item", { lines: "none" }, own);
      const place = () => { own.style.display = box.style.display = picked.key === OWN ? "" : "none"; };
      place();
      const group = el("ion-radio-group", Object.assign({ onionChange: (event) => {
        picked.key = event.detail.value;
        place();
        sync();
      } }, picked.key ? { value: picked.key } : {}),
      choices.map((choice) => radio(choice.key, labelOf(choice), detailOf(choice), choice.recommended)),
      asked ? radio(OWN, t("inbox.own_answer")) : null);

      sync();
      footer(send, root);
      root.replaceChildren(...[
        el("ion-list", { inset: "true" },
          el("ion-item", {}, el("ion-label", {}, el("h2", {}, item.title), el("p", {}, item.ref + " · " + item.step), epicLine(row))),
          asked ? asked.done.map((line) => el("ion-item", {}, el("ion-label", { class: "ok" }, el("span", {}, t("inbox.done", { line }))))) : null,
          asked ? asked.not_done.map((line) => el("ion-item", {}, el("ion-label", { class: "warn" }, el("span", {}, t("inbox.not_done", { line }))))) : null),
        item.pr ? el("a", { href: item.pr, target: "_blank", rel: "noopener" }, t("button.pr")) : null,
        item.reason ? el("p", { class: "warn" }, t("inbox.unreadable", { reason: item.reason })) : null,
        seen ? null : el("ion-list", { inset: "true" },
          asked ? el("ion-list-header", {}, el("ion-label", {}, el("span", {}, asked.text))) : null, group,
          asked ? box : null),
        item.output ? el("ion-accordion-group", { expand: "inset" }, el("ion-accordion", { value: "raw" },
          el("ion-item", { slot: "header" }, el("ion-label", {}, el("span", {}, t("inbox.raw")))),
          el("div", { slot: "content" }, el("pre", {}, item.output)))) : null].filter(Boolean));
    },
  };
}
