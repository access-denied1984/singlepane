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

// The reads of the settings share one route: the fixture whose `section` is the asked one answers (none: the list of sections).
function settingsHandler(fixtures) {
  return http.get("/api/settings", ({ request }) => {
    const asked = new URL(request.url).searchParams.get("section");
    const found = fixtures.find((fixture) => (fixture.body.section ?? null) === asked);
    return found && HttpResponse.json(found.body, { status: found.status });   // none: unhandled, an error of the story
  });
}

export function handlersFor(...names) {
  const fixtures = names.map(fixtureOf);
  const settings = fixtures.filter((fixture) => fixture.route === "GET /api/settings");
  const others = fixtures.filter((fixture) => !settings.includes(fixture)).map((fixture) => handlerOf(fixture));
  return settings.length ? [...others, settingsHandler(settings)] : others;
}
