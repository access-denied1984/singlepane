#!/usr/bin/env node
// An example adapter: the tracker port over one JSON file named in `settings.file` (docs/adapters/protocol.md).
// No dependencies. Run by the engine as `command = ["node", "<this file>"]`; it speaks JSON lines on stdin and stdout.
//
// The file: {"tasks": [{"number", "title", "state", "status", "url", "body", "updated", "blockers": [numbers], "epic": id | null,
// "parent": number | null}], "epics": [{"id", "title", "state", "status", "url", "body", "updated"}], "mentions": [Mention]}.
"use strict";
const fs = require("fs");
const readline = require("readline");

let config = {settings: {}, repository_settings: {}};

class NotFound extends Error {}

function load() {
  const found = JSON.parse(fs.readFileSync(config.settings.file, "utf8"));
  return {tasks: found.tasks || [], epics: found.epics || [], mentions: found.mentions || []};
}

function save(data) {
  fs.writeFileSync(config.settings.file, JSON.stringify(data, null, 2) + "\n");
}

function task(data, number) {
  const found = data.tasks.find((one) => one.number === number);
  if (!found) throw new NotFound(`no task ${number}`);
  return found;
}

function epic(data, id) {
  const found = data.epics.find((one) => one.id === id);
  if (!found) throw new NotFound(`no epic ${id}`);
  return found;
}

const view = (one, keys) => Object.fromEntries(keys.filter((key) => key in one).map((key) => [key, one[key]]));
const TASK = ["number", "title", "state", "status", "url", "body", "updated"];
const EPIC = ["id", "title", "state", "status", "url", "body", "updated"];
const statusOf = (event) => (config.repository_settings.statuses || {})[event];

function setStatus(one, status) {
  if (one.status === status) return false;
  one.status = status;
  return true;
}

function close(one) {
  if (one.state === "closed") return false;
  one.state = "closed";
  one.status = null;
  return true;
}

const methods = {
  tracker: {
    task: ({number}) => view(task(load(), number), TASK),
    queue: () => {
      const data = load();
      const queued = (one) => one.state === "open" && one.status === statusOf("queue");
      return [...data.tasks.filter(queued).map((one) => ({kind: "task", task: view(one, TASK)})),
              ...data.epics.filter(queued).map((one) => ({kind: "epic", epic: view(one, EPIC)}))];
    },
    set_status: ({number, status}) => {
      const data = load();
      const changed = setStatus(task(data, number), status);
      save(data);
      return changed;
    },
    blockers: ({number}) => {
      const data = load();
      return (task(data, number).blockers || []).filter((other) => task(data, other).state === "open");
    },
    close: ({number}) => {
      const data = load();
      const changed = close(task(data, number));
      save(data);
      return changed;
    },
    closing_reference: ({number}) => `Closes #${number}`,
    epic: ({id}) => view(epic(load(), id), EPIC),
    epic_tasks: ({id}) => load().tasks.filter((one) => one.epic === id).map((one) => one.number),
    epic_of: ({number}) => task(load(), number).epic || null,
    set_epic_status: ({id, status}) => {
      const data = load();
      const changed = setStatus(epic(data, id), status);
      save(data);
      return changed;
    },
    close_epic: ({id}) => {
      const data = load();
      const changed = close(epic(data, id));
      save(data);
      return changed;
    },
    split: ({number, tasks}) => {
      const data = load();
      task(data, number);
      const made = tasks.map((wanted) => {
        let child = data.tasks.find((one) => one.parent === number && one.title === wanted.title);
        if (!child) {
          child = {number: Math.max(0, ...data.tasks.map((one) => one.number)) + 1, title: wanted.title, state: "open",
                   status: null, url: "", body: wanted.body || "", updated: "", blockers: [], epic: null, parent: number};
          data.tasks.push(child);
        }
        return child.number;
      });
      save(data);
      return made;
    },
    mentions: ({me, since}) => load().mentions.filter((one) => one.updated > since && one.body.includes(`@${me}`)),
    mention: ({id}) => load().mentions.find((one) => one.id === id) || null,
  },
};

// `hooks.before(request, write)` may take a request over (return true): the bridge's tests use it to make an adapter misbehave.
function serve(table, hooks = {}) {
  const out = (message) => process.stdout.write(JSON.stringify(message) + "\n");
  const lines = readline.createInterface({input: process.stdin});
  lines.on("line", (line) => {
    const request = JSON.parse(line);
    if (hooks.before && hooks.before(request, out)) return;
    try {
      let result;
      if (request.method === "hello") {
        config = {settings: request.params.settings || {}, repository_settings: request.params.repository_settings || {}};
        result = {protocol: 1, methods: Object.fromEntries(request.params.ports.map((port) => [port, Object.keys(table[port] || {})]))};
      } else {
        const [port, method] = request.method.split(".");
        if (!table[port] || !table[port][method]) throw Object.assign(new Error(`no method ${request.method}`), {kind: "unsupported"});
        result = table[port][method](request.params || {});
      }
      out({jsonrpc: "2.0", id: request.id, result});
    } catch (error) {
      const kind = error instanceof NotFound ? "not_found" : error.kind || "other";
      out({jsonrpc: "2.0", id: request.id, error: {code: -32000, message: String(error.message), data: {kind}}});
    }
  });
}

module.exports = {methods, serve};
if (require.main === module) serve(methods);
