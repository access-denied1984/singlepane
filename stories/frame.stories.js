// The page's frame: its own markup (`index.html`) and router (`app.js`), answered by the fixtures. A tab click must show
// that screen's content, not only its title.
import { http, HttpResponse } from "msw";
import { expect, userEvent, waitFor } from "storybook/test";
import html from "../singlepane/web/index.html?raw";
import english from "../singlepane/web/strings/en.json";
import "../singlepane/web/api.js";
import { fixtureOf, handlersFor } from "./mocks/handlers.js";

export default { title: "Frame" };

// app.js runs once and holds on to the elements it found, so the story keeps one page. It is parked, hidden, when the
// story is left: the router's timers still find their elements. Parked, it gives up the footer's and the notice's ids,
// which the other stories use (`harness.js`).
let app = null;
let shared = [];      // [element, id]
const page = () => {
  if (!app) {
    app = new DOMParser().parseFromString(html, "text/html").querySelector("ion-app");
    shared = ["notice", "footer"].map((id) => [app.querySelector(`#${id}`), id]);
  }
  for (const [node, id] of shared) node.id = id;
  app.style.display = "";
  return app;
};

// The look carries the page's own string table, not a copy of it in the fixture.
const look = fixtureOf("settings/look.json");
const strings = http.get("/api/look", () => HttpResponse.json({ ...look.body, strings: english }));

export const TabsSwitch = {
  render: page,
  beforeEach: () => () => {
    if (!app) return;
    app.style.display = "none";
    for (const [node] of shared) node.removeAttribute("id");
    document.body.append(app);
  },
  parameters: {
    msw: {
      handlers: [strings, ...handlersFor("settings/health.json", "inbox/question_with_options.json", "tasks/running.json",
        "report/week.json", "settings/section_look.json")],
    },
  },
  play: async ({ canvasElement }) => {
    await import("../singlepane/web/app.js");
    const main = canvasElement.querySelector("#page");
    // For each tab: what only its screen draws, and a line of the data its read answered.
    const screens = {
      tasks: ['ion-segment-button[value="queue"]', "Tests are green."],
      inbox: ["ion-item[data-qid]", "Pick the export format"],
      report: ['ion-segment-button[value="week"]', "Onboarding"],
      settings: ["ion-searchbar[data-search]", "Roboto"],
    };
    const showing = async (tab) => waitFor(() => {
      for (const [name, [own]] of Object.entries(screens)) expect([name, main.querySelector(own) !== null]).toEqual([name, name === tab]);
      expect(main.textContent).toContain(screens[tab][1]);
    });
    await showing("tasks");
    for (const tab of ["inbox", "report", "settings", "tasks"]) {
      const button = canvasElement.querySelector(`ion-tab-button[data-tab="${tab}"]`);
      await waitFor(() => expect(button.classList.contains("hydrated")).toBe(true));
      await userEvent.click(button);
      await showing(tab);
      expect(canvasElement.querySelector("#title span").textContent).toBe(english[`page.${tab}`]);
    }
  },
};
