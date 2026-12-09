#!/usr/bin/env node
// An example adapter (docs/adapters/protocol.md): the tracker port over one JSON file named in `settings.file`; the host port (a minimal
// code host: its pull requests are in the same file, its branches in the bare repository `settings.repository`); the notify port (every item
// it is sent is a line of the file `settings.notes`; with `settings.tap_user` it answers by tapping the item's first option as that user).
// No dependencies. Run by the engine as `command = ["node", "<this file>"]`; it speaks JSON lines on stdin and stdout.
//
// The file: {"tasks": [{"number", "title", "state", "status", "url", "body", "updated", "labels": [names], "created", "open_blockers", "blockers_total", "subtasks" (counts, optional), "blockers": [numbers], "epic": id | null,
// "parent": number | null}], "epics": [{"id", "title", "state", "status", "url", "body", "updated", "labels": [names]}], "mentions": [Mention]}.
"use strict";
const fs = require("fs");
const {execFileSync} = require("child_process");
const readline = require("readline");

let config = {settings: {}, repository_settings: {}};

class NotFound extends Error {}

function load() {
  const found = JSON.parse(fs.readFileSync(config.settings.file, "utf8"));
  return {tasks: found.tasks || [], epics: found.epics || [], mentions: found.mentions || [], prs: found.prs || [], checks: found.checks || {},
          reviews: found.reviews || []};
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
const TASK = ["number", "title", "state", "status", "url", "body", "updated", "labels", "created", "open_blockers", "blockers_total", "subtasks"];
const EPIC = ["id", "title", "state", "status", "url", "body", "updated", "labels"];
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

// ---- the host port

const PR = ["number", "state", "head", "base", "branch", "url", "title", "author", "merge_commit"];

function git(...args) {
  return execFileSync("git", ["--git-dir", config.settings.repository, ...args], {encoding: "utf8", stdio: ["ignore", "pipe", "ignore"]}).trim();
}

function branchHead(branch) {
  try {
    return git("rev-parse", "--verify", "--quiet", `refs/heads/${branch}`);
  } catch (error) {
    return null;
  }
}

function pr(data, number) {
  const found = data.prs.find((one) => one.number === number);
  if (!found) throw new NotFound(`no pull request ${number}`);
  return found;
}

// an open pull request's head is its branch's head now
const prView = (one) => view({...one, head: one.state === "open" ? branchHead(one.branch) || one.head : one.head}, PR);

const host = {
  pr_for_branch: ({branch}) => {
    const mine = load().prs.filter((one) => one.branch === branch);
    const found = ["open", "merged", "closed"].map((state) => mine.filter((one) => one.state === state).pop()).find(Boolean);
    return found ? prView(found) : null;
  },
  open_pr: ({branch, base, title, body}) => {
    const data = load();
    let found = data.prs.find((one) => one.branch === branch && one.state === "open");
    if (!found) {
      const head = branchHead(branch);
      if (!head) throw new NotFound(`no branch ${branch}`);
      found = {number: Math.max(0, ...data.prs.map((one) => one.number)) + 1, state: "open", head, base, branch, title, body, author: "file",
               url: `file://pr/${data.prs.length + 1}`};
      data.prs.push(found);
      save(data);
    }
    return prView(found);
  },
  edit_pr: ({pr: number, body}) => {
    const data = load();
    const found = pr(data, number);
    if (found.body === body) return false;
    found.body = body;
    save(data);
    return true;
  },
  merge: ({pr: number, head}) => {
    const data = load();
    const found = pr(data, number);
    if (found.state === "merged" && found.head === head) return false;
    if (found.state !== "open") throw Object.assign(new Error(`pull request ${number} is ${found.state}`), {kind: "refused"});
    if (branchHead(found.branch) !== head) throw Object.assign(new Error(`the head of ${found.branch} is not ${head}`), {kind: "stale_head"});
    try {
      git("merge-base", "--is-ancestor", `refs/heads/${found.base}`, head);
    } catch (error) {
      throw Object.assign(new Error(`${found.base} is not an ancestor of ${head}: not a fast-forward`), {kind: "refused"});
    }
    git("update-ref", `refs/heads/${found.base}`, head);
    Object.assign(found, {state: "merged", head, merge_commit: head});
    save(data);
    return true;
  },
  retarget: ({pr: number, base}) => {
    const data = load();
    const found = pr(data, number);
    if (found.base === base) return false;
    found.base = base;
    save(data);
    return true;
  },
  checks: ({head}) => load().checks[head] || "none",
  branch_head: ({branch}) => branchHead(branch),
  default_branch: () => git("symbolic-ref", "--short", "HEAD"),
  me: () => "file",
  pr: ({number}) => prView(pr(load(), number)),
  open_prs: () => load().prs.filter((one) => one.state === "open").map(prView),
  threads: () => [],
  reviews_by: ({pr: number, me}) => load().reviews.filter((one) => one.pr === number && one.author === me).map(({id, commit, body, state}) => ({id, commit, body, state})),
  post_review: ({pr: number, head, draft, marker}) => {
    const data = load();
    const mine = data.reviews.find((one) => one.pr === number && one.body.includes(marker));
    if (mine) return mine.id;
    const body = `${draft.body || ""}\n${marker}`;
    const id = `review-${data.reviews.length + 1}`;
    data.reviews.push({id, pr: number, author: "file", commit: head, body, state: "COMMENTED"});
    save(data);
    return id;
  },
  reply: ({thread_id, marker}) => `${thread_id}-${marker}`,
  resolve: () => false,
  first_parents: ({sha, count}) => git("rev-list", "--first-parent", "-n", String(count + 1), sha).split("\n").slice(1),
};

// ---- the notify port

const emit = (message) => process.stdout.write(JSON.stringify({jsonrpc: "2.0", ...message}) + "\n");

const notify = {
  send: ({item, open_url}) => {
    if (item.title === "fail") throw Object.assign(new Error("the notes file is refused"), {kind: "refused"});
    const notes = config.settings.notes;
    fs.appendFileSync(notes, JSON.stringify({item, open_url}) + "\n");
    const message = fs.readFileSync(notes, "utf8").split("\n").filter(Boolean).length;
    if ("tap_user" in config.settings) emit({method: "tap", params: {qid: item.qid, option: item.options[0], user: config.settings.tap_user}});
    return [{chat: 7, message}];
  },
  taps: () => [],      // taps are events the process sends on its own
  close: () => null,
};

const methods = {
  host,
  notify,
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
    add_blocker: ({number, blocker}) => {
      const data = load();
      const wanted = task(data, number);
      task(data, blocker);
      if ((wanted.blockers || []).includes(blocker)) return false;
      wanted.blockers = [...(wanted.blockers || []), blocker];
      save(data);
      return true;
    },
    blocking: ({number}) => {
      const data = load();
      task(data, number);
      return data.tasks.filter((one) => one.state === "open" && (one.blockers || []).includes(number)).map((one) => one.number);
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
    epic_members: ({id}) => load().tasks.filter((one) => one.epic === id).map((one) => view(one, TASK)),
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
    create_task: ({title, body, labels = []}) => {
      const data = load();
      const number = Math.max(0, ...data.tasks.map((one) => one.number)) + 1;
      data.tasks.push({number, title, state: "open", status: null, url: "", body, updated: "", labels, blockers: [], epic: null});
      save(data);
      return number;
    },
    // a task number as parent makes a sub-task (what `split` makes); an epic's id makes the task a member of the epic
    attach: ({parent, child}) => {
      const data = load();
      const wanted = task(data, child);
      if (typeof parent === "number") {
        task(data, parent);
        if (wanted.parent === parent) return false;
        wanted.parent = parent;
      } else {
        epic(data, parent);
        if (wanted.epic === parent) return false;
        wanted.epic = parent;
      }
      save(data);
      return true;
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
