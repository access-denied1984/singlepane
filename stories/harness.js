// Draws one of the page's screens as the page does: the same frame helpers (C6), the screen's own `register`, no server.
import "../singlepane/web/api.js";
import * as frame from "../singlepane/web/frame.js";
import * as tasks from "../singlepane/web/screens/tasks.js";
import * as inbox from "../singlepane/web/screens/inbox.js";
import * as report from "../singlepane/web/screens/report.js";
import * as settings from "../singlepane/web/screens/settings.js";

const SCREENS = { tasks, inbox, report, settings };

// The frame keeps its notice and footer in the page; a story has none, so the elements are made when first needed. Not at
// import: Storybook imports the next story's module while the last story's elements are still in the document.
export function ensureShared() {
  for (const id of ["notice", "footer"]) {
    if (!document.getElementById(id)) document.body.append(Object.assign(document.createElement("div"), { id, style: "display:none" }));
  }
}

// render(screen, page, arg) -> the page's <main>; it fills when the screen's reads answer, and `ready` settles then.
// A failed read is shown as the frame shows it, as a `.err` line.
export function render(screen, page, arg) {
  ensureShared();
  frame.footer(null);   // the footer and the notice are outside the story's canvas: what the last story left there goes
  frame.notice("");
  const pages = frame.makePages();
  const main = document.createElement("main");
  main.id = "page";
  const root = { fresh: true, live: () => true, replaceChildren: (...children) => main.replaceChildren(...children) };
  const again = () => pages[page].render(root, arg);
  SCREENS[screen].register(pages, { ...frame, refresh: again, show: () => {}, back: () => {}, count: () => {}, state: { pending: null, messages: {} } });
  main.ready = again().catch((error) => {
    main.replaceChildren(frame.el("p", { class: "err" }, error.message));
    main.dataset.failed = "";
  });
  return main;
}
