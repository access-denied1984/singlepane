#!/usr/bin/env node
// An example adapter (docs/adapters/protocol.md): the tracker and host ports' reads over the GitHub REST API; every write is refused.
// No dependencies (Node 18+: global fetch). `settings.slug` is "owner/name"; `settings.token_file` (optional) is a path to a token file.
// Run by the engine as `command = ["node", "<this file>"]`; the first page of each list is read (it is a check's subject, not a daemon's source).
"use strict";
const fs = require("fs");
const readline = require("readline");

let config = {settings: {}, repository_settings: {}};

class Failure extends Error {
  constructor(message, kind) {
    super(message);
    this.kind = kind;
  }
}

async function api(path) {
  const {slug, token_file: tokenFile} = config.settings;
  const headers = {accept: "application/vnd.github+json", "user-agent": "singlepane-github-reader"};
  if (tokenFile) headers.authorization = `Bearer ${fs.readFileSync(tokenFile.replace(/^~/, process.env.HOME), "utf8").trim()}`;
  const response = await fetch(`https://api.github.com${path.replace("{repo}", `/repos/${slug}`)}`, {headers});
  if (response.status === 404) throw new Failure(`${path}: not found`, "not_found");
  if (!response.ok) throw new Failure(`${path}: HTTP ${response.status}`, response.status >= 500 || response.status === 403 ? "transient" : "other");
  return response.json();
}

const statuses = () => config.repository_settings.statuses || {};
const statusOf = (labels) => {
  const mapped = Object.values(statuses());
  const found = labels.map((label) => label.name).find((name) => mapped.includes(name));
  return found === undefined ? null : found;
};
const task = (issue) => ({number: issue.number, title: issue.title, state: issue.state, status: statusOf(issue.labels || []), url: issue.html_url,
                          body: issue.body || "", updated: issue.updated_at});
const pr = (found) => ({number: found.number, state: found.merged_at ? "merged" : found.state, head: found.head.sha, base: found.base.ref, branch: found.head.ref,
                        url: found.html_url, title: found.title, author: found.user.login, draft: Boolean(found.draft), updated: found.updated_at,
                        requested: (found.requested_reviewers || []).map((one) => one.login), merge_commit: found.merge_commit_sha || ""});
const refuse = () => {
  throw new Failure("github-reader only reads", "refused");
};

const tracker = {
  task: async ({number}) => task(await api(`{repo}/issues/${number}`)),
  queue: async () => {
    const label = encodeURIComponent(statuses().queue || "queue");
    return (await api(`{repo}/issues?state=open&labels=${label}&per_page=100`)).filter((one) => !one.pull_request).map((one) => ({kind: "task", task: task(one)}));
  },
  blockers: async () => [],
  blocking: async () => [],
  closing_reference: async ({number}) => `Closes #${number}`,
  epic: async ({id}) => { throw new Failure(`no epic ${id}`, "not_found"); },
  epic_tasks: async () => [],
  epic_members: async () => [],
  epic_of: async () => null,
  mentions: async () => [],
  mention: async () => null,
  set_status: refuse, add_blocker: refuse, close: refuse, set_epic_status: refuse, close_epic: refuse, split: refuse, create_task: refuse, attach: refuse,
};

const host = {
  me: async () => (await api("/user")).login,
  default_branch: async () => (await api("{repo}")).default_branch,
  open_prs: async () => (await api("{repo}/pulls?state=open&per_page=100")).map(pr),
  pr: async ({number}) => pr(await api(`{repo}/pulls/${number}`)),
  pr_for_branch: async ({branch}) => {
    const found = await api(`{repo}/pulls?state=all&head=${encodeURIComponent(`${config.settings.slug.split("/")[0]}:${branch}`)}&per_page=1`);
    return found.length ? pr(found[0]) : null;
  },
  branch_head: async ({branch}) => {
    try {
      return (await api(`{repo}/git/ref/heads/${encodeURIComponent(branch).replace(/%2F/g, "/")}`)).object.sha;
    } catch (error) {
      if (error.kind === "not_found") return null;
      throw error;
    }
  },
  checks: async ({head}) => {
    const state = (await api(`{repo}/commits/${head}/status`)).state;
    return {success: "passed", failure: "failed", error: "failed", pending: "pending"}[state] || "none";
  },
  first_parents: async ({sha, count}) => {
    const found = [];
    let at = sha;
    for (let index = 0; index < count; index += 1) {
      const commit = await api(`{repo}/commits/${at}`);
      if (!commit.parents.length) break;
      at = commit.parents[0].sha;
      found.push(at);
    }
    return found;
  },
};

const table = {tracker, host};
const out = (message) => process.stdout.write(JSON.stringify({jsonrpc: "2.0", ...message}) + "\n");
const lines = readline.createInterface({input: process.stdin});
lines.on("line", async (line) => {
  const request = JSON.parse(line);
  try {
    let result;
    if (request.method === "hello") {
      config = {settings: request.params.settings || {}, repository_settings: request.params.repository_settings || {}};
      result = {protocol: 1, methods: Object.fromEntries(request.params.ports.map((port) => [port, Object.keys(table[port] || {})]))};
    } else {
      const [port, method] = request.method.split(".");
      if (!table[port] || !table[port][method]) throw new Failure(`no method ${request.method}`, "unsupported");
      result = await table[port][method](request.params || {});
    }
    out({id: request.id, result});
  } catch (error) {
    out({id: request.id, error: {code: -32000, message: String(error.message), data: {kind: error.kind || "other"}}});
  }
});
