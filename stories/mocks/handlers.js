// MSW handlers built from the fixtures: a fixture names its route and answer, a story names the fixtures it needs.
import { http, HttpResponse } from "msw";

const FIXTURES = import.meta.glob("../fixtures/**/*.json", { eager: true, import: "default" });

export const fixtureOf = (name) => {
  const found = FIXTURES[`../fixtures/${name}`];
  if (!found) throw new Error(`no fixture ${name}`);
  return found;
};

// `seen` is given the JSON body of each request the handler answers.
export function handlerOf(fixture, seen) {
  const [method, path] = fixture.route.split(" ");
  return http[method.toLowerCase()](path.replace(/\{(\w+)\}/g, ":$1"), async ({ request }) => {
    if (seen) seen(await request.json());
    return HttpResponse.json(fixture.body, { status: fixture.status });
  });
}

export const handlersFor = (...names) => names.map((name) => handlerOf(fixtureOf(name)));
