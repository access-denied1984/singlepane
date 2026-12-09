// The Tasks screen in each of its states: the page's own code, answered by the fixtures of `states.json`.
import { expect, userEvent, waitFor, within } from "storybook/test";
import { render as screen } from "./harness.js";
import { handlersFor } from "./mocks/handlers.js";

export default { title: "Tasks" };

const rows = (canvas) => [...canvas.querySelectorAll("ion-item[data-ref]")].map((row) => row.dataset.ref);
const shown = async (canvasElement) => { await canvasElement.querySelector("main").ready; return canvasElement; };

const story = (fixture, play) => ({
  render: () => screen("tasks", "tasks"),
  parameters: { msw: { handlers: handlersFor(fixture) } },
  play: async ({ canvasElement }) => play(within(await shown(canvasElement)), canvasElement),
});

export const Empty = story("tasks/empty.json", async (canvas, root) => {
  await expect(canvas.getByText("No tasks.")).toBeInTheDocument();
  expect(rows(root)).toEqual([]);
});

export const Running = story("tasks/running.json", async (canvas, root) => {
  expect(rows(root)).toEqual(["demo/app#11"]);
  await expect(canvas.getByText("Add the export button")).toBeInTheDocument();
  await expect(canvas.getByText("Tests are green.")).toBeInTheDocument();
});

export const AgentQuestion = story("tasks/agent_question.json", async (canvas, root) => {
  expect(rows(root)).toEqual(["demo/app#12"]);
  await expect(canvas.getByText("asks the owner")).toBeInTheDocument();
});

export const NowWithoutEnded = story("tasks/now_without_ended.json", async (canvas, root) => {
  expect(rows(root)).toEqual(["demo/app#13"]);
  expect(canvas.queryByText("Fix the footer")).toBeNull();
});

export const DoneThisWeek = story("tasks/done_this_week.json", async (canvas, root) => {
  await userEvent.click(root.querySelector('ion-segment-button[value="done"]'));
  await waitFor(() => expect(rows(root)).toEqual(["demo/app#15", "demo/app#16"]));
});

export const GroupedByEpic = story("tasks/grouped_by_epic.json", async (canvas, root) => {
  expect(rows(root)).toEqual(["demo/app#17", "demo/app#19", "demo/app#20"]);
  await expect(canvas.getByText("Onboarding · 1/3")).toBeInTheDocument();
  await expect(canvas.getByText("demo/app#e-2 · not read yet")).toBeInTheDocument();
  await expect(canvas.getByText("No epic")).toBeInTheDocument();
});

// A call no handler answers is an error of the story, not a request to a daemon.
export const UnhandledRoute = {
  render: () => screen("tasks", "tasks"),
  parameters: { msw: { handlers: [] } },
  play: async ({ canvasElement }) => {
    const page = canvasElement.querySelector("main");
    await page.ready;
    expect("failed" in page.dataset).toBe(true);
    expect(page.querySelector(".err")).not.toBeNull();
    expect(rows(canvasElement)).toEqual([]);
  },
};
