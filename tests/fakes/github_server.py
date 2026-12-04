"""An in-memory GitHub REST/GraphQL server for the issue adapter, as a `fetch(method, url, headers, body)` function.

Shapes copied from reads of the real API (`gh api -i repos/cli/cli/issues?per_page=2`): a list answers with a
`Link: <...>; rel="next"` header whose URL uses `/repositories/<id>/...`, the issue list holds pull requests
(with a `pull_request` key), a missing issue is `404 {"message": "Not Found", ...}`, an issue has
`sub_issues_summary` and `issue_dependencies_summary`, and `/dependencies/blocked_by` answers a list of issues.
Rate limit and 5xx answers are synthetic (documented, not provoked)."""
import json
import re
import urllib.parse

API = "https://api.github.com"
REPO_ID = 4242


def issue(number, title=None, state="open", labels=(), assignees=(), body="A body", reason=None, repo="o/r", **more):
    record = {"number": number, "id": 1000 + number, "node_id": f"I_{number}", "title": title or f"Card {number}",
              "body": body, "state": state, "state_reason": reason,
              "labels": [{"name": name} for name in labels], "assignees": [{"login": login} for login in assignees],
              "html_url": f"https://github.com/{repo}/issues/{number}",
              "repository_url": f"{API}/repos/{repo}"}
    record.update(more)
    return record


def pull(number, **more):
    return issue(number, **{"pull_request": {"url": f"{API}/repos/o/r/pulls/{number}"}, **more})


class Server:
    def __init__(self, page=2, me="Me"):
        self.issues, self.blocked_by, self.subs, self.log, self.page, self.me = {}, {}, {}, [], page, me
        self.fail = {}          # path -> (status, body, headers)
        self.statuses = {}      # number -> native issue status name (GraphQL `Issue.status`)
        self.status_items = {}  # number -> Project items, sent along but never the source of the status
        self.repo_readable = True
        self.comments = {}      # number -> comment rows, oldest first
        self.extra_labels = set()   # repository labels that no issue carries
        self.lose = set()       # (method, path): the write is applied, the answer never arrives (connection dropped)
        self.glose = set()      # GraphQL mutation names applied with the answer dropped
        self.gdrop = set()      # GraphQL mutation names whose answer is dropped and whose effect is not (yet) visible
        self.status_names = [(f"PS_{n}", n) for n in ("Backlog", "Todo", "In Progress", "In Review", "Done")]   # `Repository.planningStatuses` (read from the real schema)
        self.sent = []          # (method, path, payload) of every REST write
        self.mutated = []       # GraphQL mutations received, by name
        self.next_number = 100
        self.next_comment = 9000

    def add(self, *records):
        for record in records:
            self.issues[record["number"]] = record
        return self

    def __call__(self, method, url, headers, body):
        self.log.append((method, url))
        assert headers["Authorization"] == "Bearer test-token", headers
        parts = urllib.parse.urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}" == API, url
        path = re.sub(r"^/repositories/%d" % REPO_ID, "/repos/o/r", parts.path)
        query = dict(urllib.parse.parse_qsl(parts.query))
        for pattern, answer in self.fail.items():
            if path == pattern:
                status, text, extra = answer
                return status, {k.lower(): v for k, v in extra.items()}, json.dumps({"message": text}).encode()
        if method == "POST" and path == "/graphql":
            return self.graphql(json.loads(body))
        if method != "GET":
            answer = self.write(method, path, json.loads(body) if body else None)
            if (method, path) in self.lose:
                raise OSError("connection dropped")
            return answer
        return self.route(path, query)

    def write(self, method, path, payload):
        """The writes of the REST API, shapes of the documented answers (create 201, update 200, labels 200)."""
        self.sent.append((method, path, payload))
        found = re.fullmatch(r"/repos/o/r/issues(?:/(\d+)(?:/(comments|labels|assignees|dependencies/blocked_by|sub_issues|sub_issue))?)?", path)
        if found is None:
            return self.missing()
        number, tail = (int(found.group(1)) if found.group(1) else None), found.group(2)
        if number is None:
            assert method == "POST", method
            self.next_number += 1
            made = issue(self.next_number, payload["title"], body=payload.get("body"),
                         labels=payload.get("labels", ()), assignees=payload.get("assignees", ()),
                         user={"login": self.me})
            made["comments"] = 0
            self.issues[self.next_number] = made
            return 201, {}, json.dumps(made).encode()
        if number not in self.issues:
            return self.missing()
        record = self.issues[number]
        if tail is None:
            assert method == "PATCH", method
            for key in ("title", "body", "state", "state_reason"):
                if key in payload:
                    record[key] = payload[key]
            if "assignees" in payload:
                record["assignees"] = [{"login": login} for login in payload["assignees"]]
            if payload.get("state") == "open":
                record["state_reason"] = None
            if "labels" in payload:
                record["labels"] = [{"name": n} for n in payload["labels"]]
            return self.reply(record)
        if tail == "comments":
            assert method == "POST", method
            self.next_comment += 1
            row = {"id": self.next_comment, "body": payload["body"], "user": {"login": self.me},
                   "html_url": f"https://github.com/o/r/issues/{number}#issuecomment-{self.next_comment}"}
            self.comments.setdefault(number, []).append(row)
            return 201, {}, json.dumps(row).encode()
        if tail == "assignees":
            # POST /repos/{o}/{r}/issues/{n}/assignees adds logins and answers 201 with the issue (REST docs, "Add assignees")
            assert method == "POST", method
            logins = [a["login"] for a in record["assignees"]]
            record["assignees"] = [{"login": login} for login in logins + [x for x in payload["assignees"] if x not in logins]]
            return 201, {}, json.dumps(record).encode()
        if tail == "dependencies/blocked_by":
            # POST .../dependencies/blocked_by {"issue_id": <id of the blocking issue>} answers 201 with the issue (REST docs, "Add a dependency an issue is blocked by")
            assert method == "POST", method
            blocker = next((r for r in self.issues.values() if r["id"] == payload["issue_id"]), None)
            if blocker is None:
                return 422, {}, json.dumps({"message": "Validation Failed"}).encode()
            rows = self.blocked_by.setdefault(number, [])
            if blocker["number"] not in rows:
                rows.append(blocker["number"])
            return 201, {}, json.dumps(record).encode()
        if tail in ("sub_issues", "sub_issue"):
            return self.write_sub_issue(method, tail, number, record, payload)
        names = [label["name"] for label in record["labels"]]
        if method == "POST":
            names += [n for n in payload["labels"] if n not in names]
        else:
            assert method == "PUT", method
            names = list(payload["labels"])
        record["labels"] = [{"name": n} for n in names]
        return self.reply(record["labels"])

    def parent_of(self, number):
        return next((p for p, rows in self.subs.items() if number in rows), None)

    def write_sub_issue(self, method, tail, number, record, payload):
        """POST .../sub_issues {sub_issue_id, replace_parent?} answers 201 with the parent issue and is a 422 for a
        sub-issue that has another parent unless `replace_parent` is true; DELETE .../sub_issue {sub_issue_id} answers
        200 with the parent issue (REST docs, "Add sub-issue" and "Remove sub-issue")."""
        child = next((r for r in self.issues.values() if r["id"] == payload["sub_issue_id"]), None)
        if child is None:
            return 422, {}, json.dumps({"message": "Validation Failed"}).encode()
        rows, old = self.subs.setdefault(number, []), self.parent_of(child["number"])
        if method == "DELETE":
            assert tail == "sub_issue", tail
            if child["number"] not in rows:
                return 404, {}, json.dumps({"message": "Not Found", "status": "404"}).encode()
            rows.remove(child["number"])
            return self.reply(record)
        assert method == "POST" and tail == "sub_issues", (method, tail)
        if old not in (None, number):
            if not payload.get("replace_parent"):
                return 422, {}, json.dumps({"message": "Validation Failed"}).encode()
            self.subs[old].remove(child["number"])
        if child["number"] not in rows:
            rows.append(child["number"])
        return 201, {}, json.dumps(record).encode()

    def reply(self, data, extra=None):
        return 200, {k.lower(): v for k, v in (extra or {}).items()}, json.dumps(data).encode()

    def missing(self):
        return 404, {}, json.dumps({"message": "Not Found", "status": "404"}).encode()

    def paged(self, path, query, rows):
        size, number = int(query.get("per_page", 30)), int(query.get("page", 1))
        chunk = rows[(number - 1) * size:number * size]
        extra = {}
        if number * size < len(rows):
            more = dict(query, page=number + 1)
            extra["Link"] = (f'<{API}{path.replace("/repos/o/r", f"/repositories/{REPO_ID}")}?'
                             f'{urllib.parse.urlencode(more)}>; rel="next"')
        return self.reply(chunk, extra)

    def route(self, path, query):
        if path == "/user":
            return self.reply({"login": self.me})
        if path == "/repos/o/r":
            if not self.repo_readable:
                return self.missing()
            return self.reply({"id": REPO_ID, "full_name": "o/r"})
        if path == "/repos/o/r/labels":
            names = sorted({label["name"] for record in self.issues.values() for label in record["labels"]}
                           | self.extra_labels)
            return self.paged(path, query, [{"name": name} for name in names])
        if path == "/repos/o/r/issues":
            rows = [r for _, r in sorted(self.issues.items()) if query.get("state", "open") in (r["state"], "all")]
            if query.get("direction") == "desc":
                rows.reverse()
            if "labels" in query:
                wanted = set(query["labels"].split(","))
                rows = [r for r in rows if wanted <= {label["name"] for label in r["labels"]}]
            return self.paged(path, query, rows)
        found = re.fullmatch(r"/repos/o/r/issues/(\d+)(?:/(dependencies/blocked_by|sub_issues|comments|parent))?", path)
        comment = re.fullmatch(r"/repos/o/r/issues/comments/(\d+)", path)
        if comment:
            row = next((c for rows in self.comments.values() for c in rows if c["id"] == int(comment.group(1))), None)
            return self.reply(row) if row else self.missing()
        if found is None or int(found.group(1)) not in self.issues:
            return self.missing()
        number, tail = int(found.group(1)), found.group(2)
        record = self.issues[number]
        if tail is None:
            subs = self.subs.get(number, [])
            return self.reply(dict(record, comments=len(self.comments.get(number, [])), sub_issues_summary={
                "total": len(subs), "completed": sum(1 for n in subs if isinstance(n, int) and self.issues[n]["state"] == "closed"),
                "percent_completed": 0}))
        if tail == "comments":
            return self.paged(path, query, self.comments.get(number, []))
        if tail == "parent":
            # GET .../issues/{n}/parent answers the parent issue, 404 for an issue that has none (REST docs, "Get parent issue")
            above = self.parent_of(number)
            return self.reply(self.issues[above]) if above is not None else self.missing()
        if tail == "sub_issues":
            return self.paged(path, query, [self.issues[n] if isinstance(n, int) else n
                                            for n in self.subs.get(number, [])])
        return self.paged(path, query, [self.issues[n] if isinstance(n, int) else n
                                        for n in self.blocked_by.get(number, [])])

    def graphql(self, request):
        variables = request["variables"]
        text = request["query"].replace(" ", "")
        if "planningStatuses" in text:
            nodes = [{"id": i, "name": n} for i, n in self.status_names]
            data = {"data": {"repository": {"planningStatuses": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                                                                  "nodes": nodes}}}}
            return 200, {}, json.dumps(data).encode()
        if "setIssueStatus" in text:
            record = next(r for r in self.issues.values() if r["node_id"] == variables["issue"])
            self.mutated.append("setIssueStatus")
            if "setIssueStatus" in self.gdrop:
                raise OSError("connection dropped")
            name = dict(self.status_names)[variables["status"]]
            self.statuses[record["number"]] = name
            if name == "Done":
                record["state"], record["state_reason"] = "closed", "completed"
            if "setIssueStatus" in self.glose:
                raise OSError("connection dropped")
            return self.reply({"data": {"setIssueStatus": {"issue": self.node(record)}}})
        if "node(id" in text:
            record = next(r for r in self.issues.values() if r["node_id"] == variables["id"])
            return self.reply({"data": {"node": self.node(record)}})
        numbers = sorted(n for n, r in self.issues.items() if r["state"] == "open" and "pull_request" not in r)
        size = variables["size"]
        start = int(variables.get("after") or 0)
        chunk = numbers[start:start + size]
        end = start + size
        assert "projectItems" not in request["query"] and "status{" in request["query"].replace(" ", ""), request
        nodes = [{"number": n, "status": ({"id": f"PS_{self.statuses[n]}", "name": self.statuses[n]}
                                          if n in self.statuses else None),
                  "projectItems": {"pageInfo": {"hasNextPage": False}, "nodes": self.status_items.get(n, [])}}
                 for n in chunk]
        data = {"data": {"repository": {"issues": {
            "pageInfo": {"hasNextPage": end < len(numbers), "endCursor": str(end)}, "nodes": nodes}}}}
        return 200, {}, json.dumps(data).encode()

    def node(self, record):
        n = record["number"]
        return {"number": n, "status": ({"id": f"PS_{self.statuses[n]}", "name": self.statuses[n]}
                                        if n in self.statuses else None)}

    def writes(self):
        return [entry for entry in self.log if entry[0] not in ("GET", "POST") or
                (entry[0] == "POST" and not entry[1].endswith("/graphql"))]


def item(project, status):
    return {"project": {"id": project}, "fieldValueByName": {"name": status}}
