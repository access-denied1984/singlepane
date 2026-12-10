"""Actions outside the code (docs/items.md §8): a registry, one entry per kind of action.

An entry is `{params: JSON Schema, default_mode, find(project, key, params), perform(project, params, key)}`.
`find` returns `{result}` when the action with this key was already performed, None when it was not, and raises
on a failed or partial search; `perform` returns `{result}`. A new action is a new entry here.
"""
import functools
import json

from . import item_collection, public_guard
from .items import MARKER
from ..ports import tracker as trackers
from ..ports.tracker import TrackerError


def tracker_client(project):
    return trackers.build(project)


def gh(*args, cwd=None):
    from .kanban_run import gh as run
    return run(*args, cwd=cwd)


def pr_query(project):
    return functools.partial(item_collection.gh_query, project.repo)


def key_marker(key):
    return f'<!-- harness:{key} -->'


def marked(text, key):
    return f'{text}\n\n{MARKER}\n{key_marker(key)}'


def key_of(item, name, index):
    return f"{item['id']}:{item['text_sha'][:12]}:{name}:{index}"


def schema(*names):
    return {'type': 'object', 'properties': {name: {'type': 'string'} for name in names},
            'required': list(names), 'additionalProperties': False}


TYPES = {'string': str, 'object': dict, 'array': list, 'boolean': bool}


def violation(spec, value, where):
    """What in `value` breaks the JSON Schema `spec` (type, enum, minimum, minLength, required, properties,
    additionalProperties, items), or None."""
    kind = spec.get('type')
    if kind in ('integer', 'number'):
        numbers = (int,) if kind == 'integer' else (int, float)
        if isinstance(value, bool) or not isinstance(value, numbers):
            return f'{where} must be {"an integer" if kind == "integer" else "a number"}'
    elif kind is not None and not isinstance(value, TYPES[kind]):
        return f'{where} must be {"an" if kind in ("object", "array") else "a"} {kind}'
    if 'enum' in spec and not any(type(value) is type(o) and value == o for o in spec['enum']):
        return f'{where} must be one of {spec["enum"]}'
    if 'minimum' in spec and value < spec['minimum']:
        return f'{where} must be at least {spec["minimum"]}'
    if 'minLength' in spec and len(value) < spec['minLength']:
        return f'{where} must not be shorter than {spec["minLength"]}'
    if kind == 'object':
        for field in spec.get('required', []):
            if field not in value:
                return f'{where}: {field} is required'
        for field, inner in value.items():
            if field in spec.get('properties', {}):
                found = violation(spec['properties'][field], inner, f'{where}.{field}')
                if found:
                    return found
            elif spec.get('additionalProperties', True) is False:
                return f'{where}: unexpected param {field}'
    if kind == 'array' and 'items' in spec:
        for index, inner in enumerate(value):
            found = violation(spec['items'], inner, f'{where}[{index}]')
            if found:
                return found
    return None


def problem(request):
    """What is wrong with an agent's `{name, params}` request, or None."""
    if not isinstance(request, dict):
        return f'request must be an object, got {request!r}'
    name = request.get('name')
    if not isinstance(name, str):
        return f'request has no name: {request!r}'
    if name not in ACTIONS:
        return f'unknown action {name!r}'
    params = request.get('params')
    if not isinstance(params, dict):
        return f'{name}: params must be an object'
    return violation(ACTIONS[name]['params'], params, name)


# -- tracker_task, tracker_comment --------------------------------------------------------------------------


def perform_task(project, params, key):
    created = tracker_client(project).create(params['title'], marked(params['body'], key))
    return {'result': str(created)}


def find_task(project, key, params):
    return tracker_client(project).find_action('tracker_task', key)


def perform_comment(project, params, key):
    client = tracker_client(project)
    reply = client.comment(params['card'], marked(params['text'], key))
    url = reply.get('html_url') if isinstance(reply, dict) else None
    if isinstance(url, str) and url:
        return {'result': url}
    found = client.find_action('tracker_comment', key, card=params['card'])
    if found is None:
        raise TrackerError(f"comment on {params['card']} was written but its result was not found")
    return found


def find_comment(project, key, params):
    return tracker_client(project).find_action('tracker_comment', key, card=params['card'])


# -- pr_reply --------------------------------------------------------------------------------------------------

THREAD_REPLY = ('mutation($t: ID!, $b: String!) { addPullRequestReviewThreadReply('
                'input: {pullRequestReviewThreadId: $t, body: $b}) { comment { url } } }')


def perform_reply(project, params, key):
    """The reply goes where the item lives (§7); `pr`, `source`, `thread`, `ref` and `slug` come from the item."""
    text = marked(params['text'], key)
    sent = text if params['source'] == 'thread_comment' else f"{params['ref']}\n\n{text}"
    public_guard.check(project, {'text': sent})
    if params['source'] == 'thread_comment':
        out = gh('api', 'graphql', '-f', f'query={THREAD_REPLY}', '-F', f"t={params['thread']}", '-f', f'b={text}',
                 cwd=project.repo)
        try:
            url = json.loads(out)['data']['addPullRequestReviewThreadReply']['comment']['url']
        except (ValueError, KeyError, TypeError) as error:
            raise TrackerError(f'invalid reply response: {error}') from error
    else:
        out = gh('api', f"repos/{params['slug']}/issues/{params['pr']}/comments", '-f',
                 f"body={params['ref']}\n\n{text}", cwd=project.repo)
        try:
            url = json.loads(out)['html_url']
        except (ValueError, KeyError, TypeError) as error:
            raise TrackerError(f'invalid reply response: {error}') from error
    return {'result': url}


def reply_context(project, item):
    """What a reply needs from the item it answers: the PR, the source, the thread, the link and the repository."""
    if not item['subject'].startswith('pr:'):
        raise TrackerError(f"{item['id']}: a reply needs a pull request, the item is of {item['subject']}")
    slug = gh('repo', 'view', '--json', 'nameWithOwner', '--jq', '.nameWithOwner', cwd=project.repo).strip()
    return {'pr': int(item['subject'][3:]), 'source': item['source'], 'thread': item['thread'], 'ref': item['ref'],
            'slug': slug}


def find_reply(project, key, params):
    owner, name = params['slug'].split('/')
    fetch = item_collection.pr_fetch(pr_query(project), owner, name, params['pr'])
    marker = key_marker(key)
    for thread in item_collection.pages(fetch, 'threads'):
        for node in item_collection.pages(fetch, 'thread_comments', thread['id']):
            if marker in node['body']:
                return {'result': node['url']}
    for node in item_collection.pages(fetch, 'comments'):
        if marker in node['body']:
            return {'result': node['url']}
    return None


ACTIONS = {
    'tracker_task': {'params': schema('title', 'body'), 'default_mode': 'ask', 'find': find_task,
                     'perform': perform_task},
    'tracker_comment': {'params': schema('card', 'text'), 'default_mode': 'ask', 'find': find_comment,
                        'perform': perform_comment},
    'pr_reply': {'params': schema('item', 'text'), 'default_mode': 'auto', 'find': find_reply,
                 'perform': perform_reply, 'context': reply_context},
}
