// The Report screen in each of its states: the page's own code, answered by the fixtures of `states.json`.
import { expect, within } from "storybook/test";
import { render as screen } from "./harness.js";
import { handlersFor } from "./mocks/handlers.js";

export default { title: "Report" };

const story = (fixture, play) => ({
  render: () => screen("report", "report"),
  parameters: { msw: { handlers: handlersFor(fixture) } },
  play: async ({ canvasElement }) => {
    await canvasElement.querySelector("main").ready;
    await play(within(canvasElement), canvasElement);
  },
});

export const Week = story("report/week.json", async (canvas, root) => {
  expect(root.querySelector("ion-segment").value).toBe("week");
  expect([...root.querySelectorAll("ion-item[data-ref]")].map((row) => row.dataset.ref)).toContain("demo/app#11");
  await expect(canvas.getAllByText("Add the export button").length).toBeGreaterThan(0);
  await expect(canvas.getByText("Onboarding")).toBeInTheDocument();
  await expect(canvas.getAllByText("demo").length).toBeGreaterThan(0);
});
