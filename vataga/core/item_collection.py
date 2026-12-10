"""Read all pages of pull request items before updating their durable subject."""
import fcntl
import functools
import json
import re
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .items import Store

FINISHED = frozenset(('MERGED', 'PUBLISHED', 'DECLINED', 'SYNCED', 'NO_CHANGES', 'PREPARE_FAILED'))


class ReadError(Exception):
    pass


def graphql_data(text):
    try:
        result = json.loads(text)
        if result.get('errors') or not isinstance(result.get('data'), dict):
            raise ReadError('GitHub returned an error or partial response')
        return result['data']
    except (ValueError, AttributeError) as error:
        raise ReadError('invalid GitHub response') from error


def gh_query(repo, document, **variables):
    from .kanban_run import gh
    args = ['api', 'graphql', '-f', f'query={document}']
    for name, value in variables.items():
        if value is not None:
            args.extend(['-F' if isinstance(value, int) else '-f', f'{name}={value}'])
    return graphql_data(gh(*args, cwd=repo))


@contextmanager
def collection(store):
    """The project's collection lock. A lock another process holds means that process is collecting for this project
    already: it yields False at once, and the caller goes on with the other projects instead of waiting for it."""
    store.directory.mkdir(parents=True, exist_ok=True)
    with (store.directory / '.collect.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _live_fixes(runs):
    return {r.get('pr_number') for r in runs if r.get('kind') == 'fix' and r.get('phase') not in FINISHED}


def _needs_fix(store, number):
    try:
        data = store.read(f'pr:{number}')
    except KeyError:
        return False
    return not data.get('unreadable') and any(
        i['status'] == 'open' and i['source'] in ('thread_comment', 'conversation', 'review') for i in data['items'])


def fixable(store, collect, recover=None):
    """Collects the project's PR items (the caller holds `collection`) and yields, in the order `collect` gives them, the
    PR numbers that have open items and no fix run; a number is read only when the caller asks for it."""
    from .kanban_run import run_files
    state_dir = store.directory.parent
    old = state_dir / 'pr-fixes-seen.json'
    if old.exists():
        old.replace(state_dir / 'pr-fixes-seen.json.retired')
    runs = [json.loads(path.read_text()) for path in run_files(state_dir)]
    if recover is not None:
        for run in runs:
            if run.get('kind') == 'fix' and run.get('phase') == 'PREPARE' and not run.get('tasks') and 'brief_pr' in run:
                recover(run)
    numbers = collect()
    live = _live_fixes(runs)
    for number in numbers:
        if number not in live and _needs_fix(store, number):
            live.add(number)
            yield number


def collect_ready(store, collect, recover=None):
    """The PR numbers to fix now (`fixable`), collected under the project's collection lock; none when another process
    holds the lock."""
    with collection(store) as held:
        return list(fixable(store, collect, recover)) if held else []


def collect_and_start(store, collect, start, budget, recover=None):
    """`collect_ready` and starting up to `budget` of them while the collection lock is held."""
    with collection(store) as held:
        if not held:
            return 0
        count = 0
        for number in fixable(store, collect, recover):
            if count >= budget:
                break
            start(number)
            count += 1
        return count


def detect_fixes(store, collect):
    """The pull requests that need a fix: `collect()` reads their items, and a PR with an open item to answer and no
    live fix run is one. Decides nothing about starting."""
    from .kanban_run import run_files
    state_dir = store.directory.parent
    store.directory.mkdir(parents=True, exist_ok=True)
    with (store.directory / '.collect.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = state_dir / 'pr-fixes-seen.json'
        if old.exists():
            old.replace(state_dir / 'pr-fixes-seen.json.retired')
        live = _live_fixes([json.loads(path.read_text()) for path in run_files(state_dir)])
        return [number for number in collect() if number not in live and _needs_fix(store, number)]


def start_fixes(store, numbers, start, budget, recover=None):
    """Starts the fix of the given pull requests, at most `budget`, and recovers a fix whose start was cut short. A PR
    that has a live fix run or no open item left is skipped."""
    from .kanban_run import run_files
    state_dir = store.directory.parent
    store.directory.mkdir(parents=True, exist_ok=True)
    with (store.directory / '.collect.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        runs = [json.loads(path.read_text()) for path in run_files(state_dir)]
        if recover is not None:
            for run in runs:
                if run.get('kind') == 'fix' and run.get('phase') == 'PREPARE' and not run.get('tasks') and 'brief_pr' in run:
                    recover(run)
        live = _live_fixes(runs)
        count = 0
        for number in numbers:
            if count >= budget:
                break
            if number not in live and _needs_fix(store, number):
                start(number)
                live.add(number)
                count += 1
        return count


def subjects(run):
    number = run.get('pr_number')
    from .projection import pr_url
    if not number and pr_url(run):
        from urllib.parse import urlparse
        path = urlparse(pr_url(run)).path.rstrip('/').split('/')
        if len(path) >= 2 and path[-2] in ('pull', 'pulls') and path[-1].isdigit():
            number = int(path[-1])
    return [f"run:{run['id']}"] + ([f"pr:{number}"] if number else [])


HANDOFFS = ('review_requested', 'completed')


def _block_answer(task, body):
    return re.search(rf'harness:blocked:{re.escape(task)}(?![\w-])', body) is not None


SERVICE_COMMENTS = {'Specified — updated ': 'specified', 'Invalidated: ancestor ': 'descendant_invalidated'}



def _service_kind(body):
    return next((kind for prefix, kind in SERVICE_COMMENTS.items() if body.startswith(prefix)), None)


def _fits(payload, author, body):
    """Whether a written comment fits the payload of the `commented` event at its position (author and length)."""
    try:
        data = json.loads(payload) if payload else None
    except ValueError:
        return False
    return data is None or (str(data.get('author', '')).strip() == author and data.get('len', len(body)) >= len(body))


def _placed(conn, task, comments):
    """The task's events and the event of each comment. Times have one-second resolution, so a comment is placed among
    the events by order. The board appends one `commented` event (author, length) in the transaction of a comment
    written by `add_comment`; its own service comments (a triage specification, the invalidation of a descendant) are
    inserted without it and are recorded by a `specified` or `descendant_invalidated` event. A comment with the text of
    a service comment is one only when the events confirm it and the other comments then pair with the `commented`
    events; a plain comment may start with the same words. The readings are counted by walking the comments in order
    against the `commented` events without recursion (a state is the event and the service comments of each kind taken
    so far), so any number of comments is handled. When more than one reading fits, or none, no comment is placed."""
    rows = conn.execute('SELECT id, kind, payload FROM task_events WHERE task_id = ? ORDER BY id', (task,)).fetchall()
    events = [(ident, kind) for ident, kind, _ in rows]
    posted = [(ident, payload) for ident, kind, payload in rows if kind == 'commented']
    confirmed = Counter(kind for _, kind, _ in rows)
    kinds = list(SERVICE_COMMENTS.values())
    # layer i maps a state (j, taken) to [number of readings capped at 2, previous state, event or None]
    layer = {(0, (0,) * len(kinds)): [1, None, None]}
    layers = [layer]
    for _, author, body, _ in comments:
        nxt = {}
        kind = _service_kind(body)
        for state, (count, _, _) in layer.items():
            j, taken = state
            steps = []
            if j < len(posted) and _fits(posted[j][1], author, body):
                steps.append(((j + 1, taken), posted[j][0]))
            if kind and taken[kinds.index(kind)] < confirmed[kind]:
                at = kinds.index(kind)
                steps.append(((j, taken[:at] + (taken[at] + 1,) + taken[at + 1:]), None))
            for target, event in steps:
                entry = nxt.setdefault(target, [0, state, event])
                entry[0] = min(2, entry[0] + count)
        layer = nxt
        layers.append(layer)
    ends = [state for state in layer if state[0] == len(posted)]
    if sum(layer[state][0] for state in ends) != 1:
        return events, {}
    state = ends[0] if layer[ends[0]][0] == 1 else next(st for st in ends if layer[st][0] == 1)
    placed = {}
    for i in range(len(comments), 0, -1):
        _, state_before, event = layers[i][state]
        if event is not None:
            placed[comments[i - 1][0]] = event
        state = state_before
    return events, placed


def collect_runs(store, runs, db):
    for run in runs:
        if run['phase'] in FINISHED:
            continue
        subject = f"run:{run['id']}"
        try:
            records = []
            answered = {}
            with closing(sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as conn:
                for task in run.get('tasks', []):
                    comments = conn.execute('SELECT id, author, body, created_at FROM task_comments WHERE task_id = ? ORDER BY id', (task,)).fetchall()
                    events = placed = None
                    for ident, author, body, created in comments:
                        if body.startswith('Owner decision:'):
                            if _block_answer(task, body):
                                if events is None:
                                    events, placed = _placed(conn, task, comments)
                                handoff = next(((i, kind) for i, kind in events if i > placed.get(ident, len(events) and events[-1][0]) and kind in HANDOFFS), None)
                                if handoff:
                                    answered[f"decision:{task}:{ident}"] = f'{handoff[1]}, событие {handoff[0]} на задаче {task}'
                            records.append(dict(id=f"decision:{task}:{ident}", subject=subject, source='decision',
                                                ref=f"board:{task}", thread=None, author=author, text=body,
                                                created_at=datetime.fromtimestamp(created, timezone.utc).isoformat()))
            store.collect(subject, records, complete=True, unreadable=False)
            if answered:
                open_ids = {i['id'] for i in store.read(subject)['items'] if i['status'] == 'open'}
                for ident, evidence in answered.items():
                    if ident in open_ids:
                        store.mark(subject, ident, 'done', f'Ответ на вопрос о блокировке; после него задача сдана: {evidence}',
                                   by='action:block-answer')
        except (sqlite3.Error, OSError, ValueError) as error:
            store.set_unreadable(subject)
            raise ReadError(f"{subject}: {error}") from error


def recollect(project, store, run, query=None):
    """Reads the subjects of one run again before a gate (§3): its board task's owner decisions and, with a pull
    request, the PR. A failed read marks the subject `unreadable` and the gate refuses for it."""
    from . import alarms
    from .kanban_run import KanbanError, gh
    from .test_gate import board_db
    try:
        collect_runs(store, [run], board_db())
    except ReadError as error:
        alarms.report(str(error))
    number = next((int(s[3:]) for s in subjects(run) if s.startswith('pr:')), None)
    if number is None:
        return
    subject = f'pr:{number}'
    try:
        before = store.read(subject).get('unreadable', False)
    except KeyError:
        before = False
    try:
        me = gh('api', 'user', '--jq', '.login', cwd=project.repo).strip()
        slug = gh('repo', 'view', '--json', 'nameWithOwner', '--jq', '.nameWithOwner', cwd=project.repo).strip()
        owner, name = slug.split('/')
        query = query or functools.partial(gh_query, project.repo)
        collect_pr(store, number, pr_fetch(query, owner, name, number), me, include_bots=project.items['include_bots'],
                   resolved_closes=project.items['resolved_closes'])
    except (ReadError, KanbanError, subprocess.SubprocessError, OSError, ValueError) as error:
        store.set_unreadable(subject)
        if not before:
            alarms.report(f'{subject} unreadable: {error}')


def pages(fetch, kind, thread_id=None):
    cursor = None
    seen = set()
    while True:
        page = fetch(kind, cursor, thread_id)
        if not isinstance(page, dict) or not isinstance(page.get("nodes"), list):
            raise ReadError(f"partial {kind} page")
        info = page.get("pageInfo")
        if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
            raise ReadError(f"partial {kind} pageInfo")
        yield from page["nodes"]
        if not info["hasNextPage"]:
            return
        cursor = info.get("endCursor")
        if not cursor or cursor in seen:
            raise ReadError(f"missing or repeated {kind} cursor")
        seen.add(cursor)


SEARCH = '''query($search: String!, $cursor: String) {
  search(query: $search, type: ISSUE, first: 100, after: $cursor) {
    nodes { ... on PullRequest { number } } pageInfo { hasNextPage endCursor }
  }
}'''


def open_prs(query, slug, me):
    def fetch(kind, cursor, thread_id):
        try:
            return query(SEARCH, search=f'is:pr is:open author:{me} repo:{slug}', cursor=cursor)['search']
        except (KeyError, TypeError) as error:
            raise ReadError('partial PR search') from error
    try:
        numbers = [node['number'] for node in pages(fetch, 'search')]
        if any(type(number) is not int or number <= 0 for number in numbers):
            raise ValueError('invalid PR number')
        return numbers
    except (KeyError, TypeError, ValueError) as error:
        raise ReadError('partial PR search') from error


FIELDS = 'databaseId url author { login } body createdAt'
PAGE_INFO = 'pageInfo { hasNextPage endCursor }'


def pr_fetch(query, owner, name, number):
    def fetch(kind, cursor, thread_id=None):
        try:
            if kind == 'thread_comments':
                document = f'''query($id: ID!, $cursor: String) {{ node(id: $id) {{
                  ... on PullRequestReviewThread {{ comments(first: 100, after: $cursor) {{ nodes {{ {FIELDS} }} {PAGE_INFO} }} }}
                }} }}'''
                return query(document, id=thread_id, cursor=cursor)['node']['comments']
            field = {'threads': 'reviewThreads', 'comments': 'comments', 'reviews': 'reviews'}[kind]
            nodes = 'id isResolved resolvedBy { login }' if kind == 'threads' else FIELDS
            document = f'''query($owner: String!, $name: String!, $number: Int!, $cursor: String) {{
              repository(owner: $owner, name: $name) {{ pullRequest(number: $number) {{
                {field}(first: 100, after: $cursor) {{ nodes {{ {nodes} }} {PAGE_INFO} }}
              }} }}
            }}'''
            return query(document, owner=owner, name=name, number=number, cursor=cursor)['repository']['pullRequest'][field]
        except (KeyError, TypeError) as error:
            raise ReadError(f'partial {kind} response') from error
    return fetch


def collect_pr(store, number, fetch, me, *, include_bots=False, resolved_closes=True):
    subject = f"pr:{number}"
    records = []
    resolved = {}

    def add(node, source, thread=None):
        author = node['author'] or {}
        records.append(dict(id=f"{'review' if source == 'review' else 'comment'}:{node['databaseId']}",
                            subject=subject, source=source, ref=node['url'], thread=thread,
                            author=author.get('login') or '', text=node['body'], created_at=node['createdAt']))
    try:
        for thread in pages(fetch, 'threads'):
            thread_id = thread['id']
            if thread['isResolved']:
                resolved[thread_id] = (thread.get('resolvedBy') or {}).get('login')
            for node in pages(fetch, 'thread_comments', thread_id):
                add(node, 'thread_comment', thread_id)
        for kind, source in (('comments', 'conversation'), ('reviews', 'review')):
            for node in pages(fetch, kind):
                add(node, source)
        store.collect(subject, records, include_bots=include_bots, resolved=resolved, me=me,
                      resolved_closes=resolved_closes, complete=True, unreadable=False)
    except Exception as error:
        store.set_unreadable(subject)
        if isinstance(error, ReadError):
            raise
        raise ReadError(f"{subject}: {error}") from error
