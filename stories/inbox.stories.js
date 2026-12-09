// The Inbox screen and its question page in each state: the page's own code, answered by the fixtures of `states.json`.
import { expect, userEvent, waitFor, within } from "storybook/test";
import * as frame from "../singlepane/web/frame.js";
import { ensureShared, render as screen } from "./harness.js";
import { fixtureOf, handlerOf, handlersFor } from "./mocks/handlers.js";

export default { title: "Inbox" };

const QUESTION = "q-21-1";
const shown = async (canvasElement) => { await canvasElement.querySelector("main").ready; return canvasElement; };

const story = (fixture, play, page = "inbox", arg, extra = []) => ({
  render: () => screen("inbox", page, arg),
  parameters: { msw: { handlers: [...handlersFor(fixture), ...extra] } },
  play: async ({ canvasElement }) => play(within(await shown(canvasElement)), canvasElement),
});

export const List = story("inbox/question_with_options.json", async (canvas, root) => {
  expect([...root.querySelectorAll("ion-item[data-qid]")].map((row) => row.dataset.qid)).toEqual([QUESTION, "q-22-1", "q-23-1"]);
  await expect(canvas.getByText("Pick the export format")).toBeInTheDocument();
  await expect(canvas.getByText("merge")).toBeInTheDocument();
  await expect(canvas.getByText("Export · 1 of 4 · #2")).toBeInTheDocument();
});

export const Empty = story("inbox/empty.json", async (canvas, root) => {
  await expect(canvas.getByText("Nothing is asked of you.")).toBeInTheDocument();
  expect(root.querySelectorAll("ion-item[data-qid]").length).toBe(0);
});

// A story opened after another one starts clean: what that one left in the shared footer and notice is gone.
Empty.render = () => {
  ensureShared();
  frame.footer(frame.button("Left over", () => {}));
  frame.notice("Left over");
  return screen("inbox", "inbox");
};
const clean = Empty.play;
Empty.play = async (context) => {
  await clean(context);
  for (const id of ["footer", "notice"]) {
    const node = document.getElementById(id);
    expect([node.textContent, node.style.display]).toEqual(["", "none"]);
  }
};

// The question page: the recommended option is marked and selected; tapping the other one and Send posts that choice.
const posted = [];
const answer = handlerOf(fixtureOf("inbox/answer_ok.json"), (body) => posted.push(body));

export const QuestionWithOptions = story("inbox/question_with_options.json", async (canvas, root) => {
  posted.length = 0;
  await expect(canvas.getByText("Which format should the export use?")).toBeInTheDocument();
  const option = (key) => within(root.querySelector(`ion-radio[value="${key}"]`));
  await expect(option("a:csv").getByText("Recommended")).toBeInTheDocument();
  expect(option("a:json").queryByText("Recommended")).toBeNull();
  const group = root.querySelector("ion-radio-group");
  await waitFor(() => expect(group.value).toBe("a:csv"));
  const json = root.querySelector('ion-radio[value="a:json"]');
  await waitFor(() => expect(json.classList.contains("hydrated")).toBe(true));   // Ionic draws the radio after the page does
  await userEvent.click(json);
  await waitFor(() => expect(group.value).toBe("a:json"));
  expect(posted).toEqual([]);                                 // nothing is sent before Send
  await userEvent.click(within(document.getElementById("footer")).getByText("Send"));
  await waitFor(() => expect(posted).toEqual([{ qid: QUESTION, choice: { option: "json" } }]));
}, "question", QUESTION, [answer]);
