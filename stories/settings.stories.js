// The Settings screen in each of its states: the page's own code, answered by the fixtures of `states.json`.
import { expect, userEvent, waitFor, within } from "storybook/test";
import { render as screen } from "./harness.js";
import { fixtureOf, handlerOf, handlersFor } from "./mocks/handlers.js";

export default { title: "Settings" };

const shown = async (canvasElement) => { await canvasElement.querySelector("main").ready; return canvasElement; };

const story = (fixtures, play, page = "settings", extra = []) => ({
  render: () => screen("settings", page),
  parameters: { msw: { handlers: [...extra, ...handlersFor(...fixtures)] } },
  play: async ({ canvasElement }) => play(within(await shown(canvasElement)), canvasElement),
});

const paths = (root) => [...root.querySelectorAll("ion-item[data-path]")].map((row) => row.dataset.path);
const pages = (root) => [...root.querySelectorAll("ion-item[data-go]")].map((row) => row.dataset.go);

// The root page: its four groups; a search reads every listed section and shows the matching keys instead of the groups.
export const Groups = story(["settings/look.json", "settings/section_index.json", "settings/section_look.json", "settings/section_queue.json", "settings/section_roles.json"], async (canvas, root) => {
  expect([...root.querySelectorAll("ion-list-header")].map((one) => one.textContent)).toEqual(["Look", "Work", "Notifications", "All settings"]);
  expect(paths(root)).toEqual(["look.theme", "look.appearance", "look.font", "look.language"]);
  expect(pages(root)).toEqual(["settings-queue", "settings-roles", "settings-subs", "settings-providers", "settings-repos", "settings-notify", "settings-all"]);
  const search = (value) => root.querySelector("ion-searchbar").dispatchEvent(new CustomEvent("ionInput", { detail: { value } }));
  search("parallel");
  await waitFor(() => expect(paths(root)).toEqual(["queue.parallel"]));
  expect(pages(root)).toEqual([]);
  search("");
  await waitFor(() => expect(pages(root).length).toBe(7));
});

// A value the server refuses: its message is shown on that key's row and on no other.
const sent = [];
const refused = handlerOf(fixtureOf("settings/refused.json"), (body) => sent.push(body));

export const RefusedValue = story(["settings/section_queue.json", "settings/refused.json"], async (canvas, root) => {
  sent.length = 0;
  const row = (path) => root.querySelector(`ion-item[data-path="${path}"]`);
  expect(root.querySelector(".err")).toBeNull();
  const input = await waitFor(() => {
    const found = row("queue.schedule").querySelector("input");
    expect(found).not.toBeNull();                              // Ionic draws the native input after the page does
    return found;
  });
  await userEvent.type(input, "nights");
  await userEvent.tab();
  const { body } = fixtureOf("settings/refused.json");
  await waitFor(() => expect(within(row("queue.schedule")).getByText(body.error)).toBeInTheDocument());
  expect(root.querySelectorAll(".err").length).toBe(1);
  expect(sent).toEqual([{ version: fixtureOf("settings/section_queue.json").body.version, set: { "queue.schedule": ["nights"] } }]);
}, "settings-queue", [refused]);
