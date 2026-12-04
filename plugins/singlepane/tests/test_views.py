"""Every view of the window, rendered under node with the Hermes SDK stubbed: the chips, the page and its five tabs,
the epic card of the chat, the controls. The scope checks are the two scope checks of the old harness window
(project controls, capacity) run on this plugin's file."""
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
JS = (ROOT / "plugins" / "singlepane" / "desktop" / "plugin.js").read_text()
IMPORTS = re.compile(r"^import [\s\S]*?from '[^']+'\n", re.M)

PRELUDE = '''
const assert = require('assert');
const calls = [];            // what the controls sent: [path, options] or [action, value]
const notes = [];
const jsx = (type, props, key) => ({type, props: props ?? {}, key}); const jsxs = jsx;
const Button = 'Button', Switch = 'Switch', SegmentedControl = 'SegmentedControl', StatusDot = 'StatusDot', Tip = 'Tip';
const ROUTES_AREA = 'routes', SIDEBAR_NAV_AREA = 'nav', TRANSCRIPT_DIRECTIVE_AREA = 'directive';
const STATUSBAR_AREAS = {right: 'status-right'};
const cn = (...a) => a.filter(Boolean).join(' ');
const haptic = () => {};
const SOURCES = {active: 'conn-1', agents: [
  {connectionId: 'conn-1', connectionKind: 'ssh', profile: 'codex', targetProfile: 'codex', handle: '@codex'},
  {connectionId: 'conn-1', connectionKind: 'ssh', profile: 'claude-personal', handle: '@c'},
  {connectionId: 'conn-1', connectionKind: 'ssh', profile: 'down', reachable: false, handle: '@d'},
  {connectionId: 'local', connectionKind: 'local', profile: 'codex', handle: '@codex-local'}], fail: null};
const DRAFT = {text: null, fail: false, shown: true};   // the composer of the fresh chat draft
const host = {navigate: p => calls.push(['navigate', p]), notify: n => notes.push(n),
  newChat: route => calls.push(['newChat', route]),
  composer: {submit: (s, text) => { calls.push(['submit', s, text]); return true },
    setDraft: async (id, text) => { calls.push(['setDraft', id, text]); if (DRAFT.fail) return false; DRAFT.text = text; return true },
    getDraft: async id => { calls.push(['getDraft', id]); return DRAFT.shown ? DRAFT.text : null },
    insertText: async () => { calls.push(['insertText']); return true }},
  activeConnectionId: () => SOURCES.active, agents: async () => ({agents: SOURCES.agents, sources: []}),
  openSession: async (id, options) => { calls.push(['openSession', id, options]); if (SOURCES.fail) throw SOURCES.fail }};
const QUERIES = {};          // queryKey[1] -> data
const useQuery = o => ({data: QUERIES[o.queryKey[1]], isError: !!QUERIES.__error, refetch() {}});
const useQueryClient = () => ({invalidateQueries() {}, setQueryData() {}});
// state lives in slots by call order within one render; an effect runs where it is declared
let slots = [], slot = 0;
const useState = init => { const i = slot++; if (!(i in slots)) slots[i] = typeof init === 'function' ? init() : init;
  return [slots[i], v => { slots[i] = typeof v === 'function' ? v(slots[i]) : v }] };
const useEffect = fn => { fn() };
function expand(node) {      // a tree of host elements: function components are called
  if (!node || typeof node !== 'object') return node;
  if (Array.isArray(node)) return node.map(expand);
  if (typeof node.type === 'function') return expand(node.type(node.props));
  const c = node.props.children;
  return {...node, props: {...node.props, children: c === undefined ? c : Array.isArray(c) ? c.map(expand) : expand(c)}};
}
function walk(node, out = []) {
  if (Array.isArray(node)) { node.forEach(x => walk(x, out)); return out }
  if (!node || typeof node !== 'object') return out;
  out.push(node); walk(node.props?.children, out); return out;
}
const at = (fn, props = {}) => { slot = 0; return fn(props) };
const render = tree => expand(tree);
const find = (tree, type, pred = () => true) => walk(render(tree)).filter(x => x.type === type && pred(x));
const text = tree => walk(render(tree)).flatMap(x => [x.props?.children, x.props?.label])
  .flat(Infinity).filter(x => typeof x === 'string').join(' | ');
const bodies = () => calls.map(c => c[1].body);
const POOLS = {pools: [
  {pool: 'claude-work', label: 'W', tone: 'good', five_hour: 17, week: 64, open: true, reason: 'ok',
   five_hour_resets: null, week_resets: null},
  {pool: 'codex', label: 'C', tone: 'bad', five_hour: null, week: null, open: false, reason: 'unreadable: x',
   five_hour_resets: null, week_resets: null}], age_s: 30, error: null, refreshing: false};
const MODE = {ok: true, active: 1, effective: {kind: 'window', max_active: 2}, mode: {kind: 'window', max_active: 2}};
const CONTROLS = {ok: true, projects: ['a', 'b'], max_active_limit: 3, queue: [{kind: 'card', project: 'a', number: 7}],
  skip: [{project: 'a', number: 9}], jobs: {pr_fixes: true, review_colleagues: true, comments_to_me: true, stack_sync: true},
  approvals: {open_pr: 'ask', tracker_move: 'ask', merge: 'ask', post_review: 'ask', publish_fixes: 'ask'},
  policy: {priority: ['pr_fixes', 'cards'], on_comment: 'ask'}, per_project: {}, effective: {}};
const EPIC = {id: 'EC-2', kind: 'epic', phase: 'RUN', title: 'Epic two', step: 'review', step_since: new Date().toISOString(),
  tasks: [{id: 'T1', title: 'one', status: 'accepted'}, {id: 'T2', title: 'two', status: 'working'}], current: 'T2'};
const PR = {id: 'nt-pr9', kind: 'kanban', phase: 'WAITING_OWNER', title: 'Fix', pr: 'https://x/pull/9', board: 't_1',
  question: 'Push?', question_from: 'worker', options: ['ok nt-pr9', 'no'], recommendation: 'ok nt-pr9', tasks: []};
let rest = async (path, options) => { calls.push([path, options]); return {ok: true, state: 'done', output: ''} };
const later = fn => new Promise(resolve => setTimeout(() => { fn(); resolve() }, 5));
'''


def run(body):
    """The plugin's source (imports removed, the default export a constant) followed by `body`, run under node."""
    source = IMPORTS.sub("", JS).replace("export default {", "const PLUGIN = {").replace("let rest = null", "")
    code = PRELUDE + source + "\n;(async () => {\n" + body + "\n})().catch(e => { console.error(e); process.exit(1) })\n"
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "case.js"
        file.write_text(code)
        result = subprocess.run(["node", str(file)], text=True, capture_output=True, cwd=tmp)
    assert result.returncode == 0, result.stderr


def test_the_window_parses_as_a_module():
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "plugin.mjs"
        file.write_text(JS)
        result = subprocess.run(["node", "--check", str(file)], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_register_puts_every_chip_the_page_the_nav_entry_and_the_epic_directive_in_one_plugin():
    run('''
const registered = [];
PLUGIN.register({rest, register: x => registered.push(x), registerMany: xs => registered.push(...xs)});
assert.equal(PLUGIN.id, 'singlepane');
assert.deepEqual(registered.map(r => r.id).sort(), ['chip', 'epic-card', 'limits-chip', 'nav', 'page']);
const by = id => registered.find(r => r.id === id);
assert.equal(by('epic-card').area, TRANSCRIPT_DIRECTIVE_AREA);
assert.equal(by('epic-card').data.name, 'epic');
assert.equal(by('limits-chip').area, STATUSBAR_AREAS.right); assert.equal(by('chip').area, STATUSBAR_AREAS.right);
assert.notEqual(by('limits-chip').order, by('chip').order);
assert.equal(by('page').data.path, '/singlepane'); assert.equal(by('nav').data.path, '/singlepane');
assert.equal(registered.filter(r => r.area === ROUTES_AREA).length, 1);
assert.equal(registered.filter(r => r.area === SIDEBAR_NAV_AREA).length, 1);
''')


def test_limits_chip_shows_a_dot_per_pool_and_opens_the_page():
    run('''
QUERIES.limits = POOLS;
assert.deepEqual(find(at(LimitsChip), 'StatusDot').map(d => d.props.tone), ['good', 'bad']);
const t = text(at(LimitsChip));
assert(t.includes('W 17·64'), t); assert(t.includes('C ?·?'), t); assert(t.includes('unreadable: x'), t);
find(at(LimitsChip), 'button')[0].props.onClick();
assert.deepEqual(calls, [['navigate', '/singlepane']]);
QUERIES.limits = undefined; assert(text(at(LimitsChip)).includes('limits…'));
QUERIES.limits = {pools: [], error: 'status: broken'}; assert(text(at(LimitsChip)).includes('limits ⚠'));
QUERIES.__error = true; QUERIES.limits = undefined; assert(text(at(LimitsChip)).includes('limits ⚠'));
''')


def test_limits_panel_says_when_a_pool_is_on_credits_or_past_its_plan():
    run('''
QUERIES.limits = {...POOLS, pools: [
  {pool: 'codex', label: 'C', tone: 'warn', five_hour: 100, week: 58, open: true, reason: 'on credits',
   five_hour_resets: '2026-12-04T07:45:00+00:00', week_resets: null},
  {pool: 'codex2', label: 'D', tone: 'bad', five_hour: 100, week: 58, open: false,
   reason: 'plan limit used, resets 07:45 UTC; credits not allowed', five_hour_resets: null, week_resets: null}]};
const t = text(at(LimitsPanel));
assert(t.includes('open on credits'), t); assert(t.includes('plan limit used, resets 07:45 UTC; credits not allowed'), t);
const chip = text(at(LimitsChip));
assert(chip.includes('open on credits'), chip);
''')


def test_limits_panel_lists_every_pool_and_refresh_reads_the_providers_now():
    run('''
QUERIES.limits = {...POOLS, refreshing: true};
const t = text(at(LimitsPanel));
for (const word of ['Agent limits', 'claude-work', '17%', '64%', 'open', 'codex', 'unreadable: x', 'refreshing']) assert(t.includes(word), word + ' in ' + t);
await find(at(LimitsPanel), 'Button')[0].props.onClick();
assert.deepEqual(calls, [['/limits/refresh', {method: 'POST'}]]);
QUERIES.limits = {pools: [], error: 'status: broken', age_s: null};
assert(text(at(LimitsPanel)).includes('status: broken'));
''')


def test_mode_chip_shows_the_mode_and_cards_in_work():
    run('''
QUERIES.mode = MODE;
const t = text(at(ModeChip));
assert(t.includes('🕑 1/2'), t); assert(t.includes('1 of 2 cards in work'), t);
find(at(ModeChip), 'button')[0].props.onClick();
assert.deepEqual(calls, [['navigate', '/singlepane']]);
QUERIES.mode = {...MODE, effective: {kind: 'pause', max_active: 1}}; assert(text(at(ModeChip)).includes('⏸ 1/1'));
QUERIES.mode = {ok: false, error: 'no config'}; assert(text(at(ModeChip)).includes('harness ⚠'));
QUERIES.mode = undefined; assert(text(at(ModeChip)).includes('harness…'));
''')


def test_header_buttons_press_the_three_switches_and_show_the_queue_line_and_problems():
    run('''
QUERIES.mode = MODE; QUERIES.controls = CONTROLS;
QUERIES.queue = {ok: true, queue: [{ref: 'a#1'}, {ref: 'a#2'}, {ref: 'a#3'}],
  problems: [{name: 'git', detail: 'down', blocking: true}, {name: 'gh', detail: 'slow', blocking: false}]};
const buttons = find(at(Header), 'Button');
assert.deepEqual(buttons.map(b => b.props.children), ['▶ Start', '⏸ Stop']);
const t = text(at(Header));
assert(t.includes('next: a#1, a#2') && !t.includes('a#3'), t);
assert(t.includes('⛔ no new cards — git: down') && t.includes('⚠ gh: slow'), t);
for (const b of buttons) await b.props.onClick();
assert.deepEqual(calls.map(c => c[0]), ['/switch/start', '/switch/stop']);
assert(calls.every(c => c[1].method === 'POST'));
''')


def test_page_has_the_limits_the_header_and_five_tabs():
    run('''
QUERIES.limits = POOLS; QUERIES.mode = MODE; QUERIES.queue = {ok: true, queue: []}; QUERIES.controls = CONTROLS;
const tree = at(Page);
const types = tree.props.children.filter(Boolean).map(k => typeof k.type === 'function' ? k.type.name : k.type);
assert(types.includes('LimitsPanel') && types.includes('Header') && types.includes('Tabs'), types);
const tabs = find(tree, 'button').map(b => b.props.children?.[0]).filter(x => typeof x === 'string');
assert.deepEqual(tabs.filter(x => ['Queue', 'Capacity', 'Our PRs', 'Colleagues', 'Safety'].includes(x)),
  ['Queue', 'Capacity', 'Our PRs', 'Colleagues', 'Safety']);
const t = text(tree);
assert(t.includes('Singlepane') && t.includes('Agent limits') && t.includes('Questions to you: Corkboard'), t);
assert(t.includes('+ Epic') && t.includes('+ Card'), t);   // the queue tab is the first
''')


def test_queue_tab_lists_the_queue_and_reorders_removes_and_saves_it():
    run('''
QUERIES.controls = {...CONTROLS, queue: [{kind: 'card', project: 'a', number: 7}, {kind: 'epic', project: 'a', name: '5'}]};
QUERIES.queue = {ok: true, queue: [{ref: 'a#7', on_prs: [3]}], titles: [{project: 'a', number: 7, title: 'Seven'}]};
QUERIES.picker = {ok: true, items: [{number: 7, title: 'Seven', status: 'open'}]};
render(at(QueueTab));                              // the first render takes the queue from the controls
const t = text(at(QueueTab));
for (const word of ['#7', 'Seven', '#5', 'Next to start: a#7 (on #3)', 'Never taken by the harness', '#9']) assert(t.includes(word), word + ' in ' + t);
const buttons = find(at(QueueTab), 'Button');
assert.deepEqual(buttons.slice(0, 2).map(b => b.props.children), ['+ Epic', '+ Card']);
const rows = buttons.filter(b => ['↑', '↓', '✕'].includes(b.props.children));
assert.equal(rows.length, 7);   // three per queue row, the skip list's ✕ last
await rows[1].props.onClick();   // first row, down
await rows[5].props.onClick();   // second row, remove
assert.deepEqual(bodies(), [{queue: [{kind: 'epic', project: 'a', name: '5'}, {kind: 'card', project: 'a', number: 7}]},
  {queue: [{kind: 'card', project: 'a', number: 7}]}]);
''')


def test_a_project_shows_effective_values_marks_its_own_and_reset_sends_reset():
    run('''
QUERIES.controls = {...CONTROLS, effective: {a: {jobs: CONTROLS.jobs, approvals: {...CONTROLS.approvals, open_pr: 'auto'}, policy: CONTROLS.policy},
  b: {jobs: CONTROLS.jobs, approvals: CONTROLS.approvals, policy: CONTROLS.policy}}, per_project: {a: {approvals: {open_pr: 'auto'}}}};
const view = project => find(at(SafetyTab, {project}), 'SegmentedControl');
const a = view('a'), b = view('b'), none = view('');
assert.equal(a[0].props.value, 'auto');            // effective value of the project
assert.equal(b[0].props.value, 'ask');             // another project keeps the default
assert.equal(none[0].props.value, 'ask');
const resets = tree => find(tree, 'Button', x => x.props.children === 'reset');
assert.equal(resets(at(SafetyTab, {project: 'a'})).length, 1);   // only the own value is marked
assert.equal(resets(at(SafetyTab, {project: 'b'})).length, 0);
assert.equal(resets(at(SafetyTab, {project: ''})).length, 0);
await resets(at(SafetyTab, {project: 'a'}))[0].props.onClick();
await a[1].props.onChange('auto');
await none[1].props.onChange('auto');
assert.deepEqual(bodies(), [{project: 'a', reset: ['approvals.open_pr']},
  {project: 'a', approvals: {tracker_move: 'auto'}}, {approvals: {tracker_move: 'auto'}}]);
''')


def test_our_prs_and_colleagues_follow_the_project():
    run('''
const jobs = {...CONTROLS.jobs, pr_fixes: false, review_colleagues: false};
QUERIES.controls = {...CONTROLS, effective: {a: {jobs, approvals: CONTROLS.approvals, policy: CONTROLS.policy},
  b: {jobs: CONTROLS.jobs, approvals: CONTROLS.approvals, policy: CONTROLS.policy}}, per_project: {a: {jobs: {pr_fixes: false}}}};
assert.equal(find(at(OurPrsTab, {project: 'a'}), 'Switch')[0].props.checked, false);
assert.equal(find(at(OurPrsTab, {project: 'b'}), 'Switch')[0].props.checked, true);
assert.equal(find(at(ColleaguesTab, {project: 'a'}), 'Switch')[0].props.checked, false);
const reset = find(at(OurPrsTab, {project: 'a'}), 'Button', x => x.props.children === 'reset');
assert.equal(reset.length, 1); await reset[0].props.onClick();
await find(at(ColleaguesTab, {project: 'a'}), 'Switch')[0].props.onCheckedChange(true);
assert.deepEqual(bodies(), [{project: 'a', reset: ['jobs.pr_fixes']}, {project: 'a', jobs: {review_colleagues: true}}]);
''')


def test_our_prs_comment_policy_sends_the_policy_and_the_publish_approval_together():
    run('''
QUERIES.controls = {...CONTROLS, effective: {}};
await find(at(OurPrsTab, {project: ''}), 'SegmentedControl')[0].props.onChange('fix');
assert.deepEqual(bodies(), [{policy: {on_comment: 'fix'}, approvals: {publish_fixes: 'auto'}}]);
''')


def test_capacity_project_selection_and_writes():
    run('''
QUERIES.controls = {ok: true, projects: ['a', 'b'], max_active_limit: 3, policy: {priority: ['pr_fixes', 'cards']},
  effective: {a: {max_active: 2, policy: {priority: ['cards', 'pr_fixes']}}}, per_project: {a: {max_active: 2, policy: {priority: ['cards', 'pr_fixes']}}}};
const tree = at(CapacityTab, {project: 'a'});
const capacity = find(tree, 'select', x => x.props['aria-label'] === 'Cards at once')[0];
assert(capacity); assert.equal(capacity.props.value, '2');
await capacity.props.onChange({currentTarget: {value: '3'}});
await capacity.props.onChange({currentTarget: {value: ''}});
const order = find(tree, 'SegmentedControl')[0];
assert.equal(order.props.value, 'cards'); await order.props.onChange('fixes');
await find(tree, 'Button', x => x.props.children === 'Use default order')[0].props.onClick();
assert.deepEqual(bodies(), [{project: 'a', max_active: 3}, {project: 'a', reset: ['max_active']},
  {project: 'a', policy: {priority: ['pr_fixes', 'cards']}}, {project: 'a', reset: ['policy.priority']}]);
''')


def test_capacity_without_a_project_embeds_the_mode_panel():
    run('''
QUERIES.controls = CONTROLS; QUERIES.mode = MODE;
const tree = at(CapacityTab, {project: ''});
assert(walk(tree.props.children.filter(Boolean)).some(x => x.type === ModeTab));
assert(find(at(CapacityTab, {project: ''}), 'SegmentedControl').length >= 1);
''')


def test_mode_panel_sends_its_form_to_the_mode_route():
    run('''
QUERIES.mode = MODE;
text(at(ModeTab));                                   // the first render sets the draft from the mode in force
const t = text(at(ModeTab));
for (const word of ['When to take new cards', 'Window', 'A new card every', 'Cards at once', 'Today only']) assert(t.includes(word), word + ' in ' + t);
await find(at(ModeTab), 'Button', x => x.props.children === 'Apply')[0].props.onClick();
assert.deepEqual(calls.map(c => [c[0], c[1].method, c[1].body]),
  [['/mode', 'POST', {kind: 'window', max_active: 2, start: '14:00', end: '19:00', every_min: 90, today: false}]]);
assert.equal(notes[0].kind, 'success');
''')


def test_skip_list_removes_a_card_of_the_list():
    run('''
QUERIES.controls = CONTROLS;
const tree = at(SkipList, {project: 'a', titles: {}});
assert(text(tree).includes('#9'));
await find(tree, 'Button', x => x.props.children === '✕')[0].props.onClick();
assert.deepEqual(bodies(), [{skip: []}]);
''')


def test_epic_card_shows_state_and_a_kanban_run_publishes_with_its_button():
    run('''
let t = text(at(EpicCard, {epic: EPIC}));
for (const word of ['EC-2', 'RUN', 'Epic two', 'now: review', 'T1', 'T2']) assert(t.includes(word), word + ' in ' + t);
t = text(at(EpicCard, {epic: PR}));
for (const word of ['WAITING', 'PR #9', 'board t_1', '❓ worker: Push?', 'ok nt-pr9']) assert(t.includes(word), word + ' in ' + t);
const buttons = find(at(EpicCard, {epic: PR}), 'Button');
assert.deepEqual(buttons.map(b => b.props.children), ['ok nt-pr9', 'no']);
assert.equal(buttons[0].props.variant, 'default'); assert.equal(buttons[1].props.variant, 'outline');
await buttons[0].props.onClick();
assert.deepEqual(calls, [['/publish/nt-pr9', {method: 'POST'}]]);
assert.equal(notes[notes.length - 1].kind, 'success');
''')


def test_epic_card_of_a_plain_epic_answers_in_the_chat_composer():
    run('''
const epic = {...EPIC, phase: 'WAITING_OWNER', question: 'Which?', question_from: 'architect', options: ['A', 'B']};
await find(at(EpicCard, {epic, sessionId: 's1'}), 'Button')[1].props.onClick();
assert.deepEqual(calls, [['submit', 's1', 'EC-2 B']]);
''')


def test_epic_directive_picks_epics_by_id_or_all_and_says_what_is_wrong():
    run('''
QUERIES.epics = {epics: [EPIC, PR]};
const one = text(at(EpicDirective, {attrs: {id: 'EC-2'}}));
assert(one.includes('Epic two') && !one.includes('Fix'), one);
const all = text(at(EpicDirective, {attrs: {id: 'all'}}));
assert(all.includes('Epic two') && all.includes('Fix'), all);
assert(text(at(EpicDirective, {attrs: {id: 'EC-9'}})).includes('EC-9'));
assert(text(at(EpicDirective, {attrs: {}})).includes('::epic needs id='));
QUERIES.epics = {epics: []}; assert(text(at(EpicDirective, {attrs: {id: 'all'}})).includes('Nothing running.'));
QUERIES.epics = undefined; assert(text(at(EpicDirective, {attrs: {id: 'all'}})).includes('loading the epic'));
QUERIES.__error = true; assert(text(at(EpicDirective, {attrs: {id: 'all'}})).includes('singlepane: backend unreachable'));
''')

HISTORY = '''
const ev = (id, extra = {}) => ({id, kind: 'attempt', at: '2026-12-01T10:00:00Z', run: 'P-7', source: {type: 'board_run'},
  evidence: {type: 'board_run', task: 't_a', run: 10}, details: {profile: 'codex', outcome: 'blocked'}, session: {status: 'known', id: 'S-1'}, ...extra});
const PAGE1 = {ok: true, kind: 'task', subject: {project: 'a', ref: 7}, complete: false, total: 3,
  incomplete: [{source: 'board:default:t_x', reason: 'unreadable'}], focus: null, next: 'CUR1', events: [ev('e1'), ev('e2', {kind: 'board.blocked', question: 'e2', session: null})]};
const PAGE2 = {...PAGE1, next: null, events: [ev('e3', {at: null})]};
const view = (props = {}) => at(HistoryView, {kind: 'task', project: 'a', reference: '7', ...props});
'''


def test_history_view_lists_events_gaps_and_sessions_and_loads_the_next_page_by_cursor():
    run(HISTORY + '''
QUERIES.history = PAGE1;
let t = text(view());
assert(t.includes('Task a #7: 3 events, some data is missing'), t);
assert(t.includes('Missing: board:default:t_x (unreadable)'), t);
assert(t.includes('attempt') && t.includes('board.blocked') && t.includes('blocked · codex'), t);
assert(!t.includes('session S-1'), t);                       // details stay closed until asked
rest = async (path, options) => { calls.push([path, options]); return PAGE2 };
const more = find(view(), 'Button', b => b.props.children === 'Load more');
assert.equal(more.length, 1); await more[0].props.onClick();
assert.deepEqual(calls, [['/history/task/a/7?after=CUR1', undefined]]);
t = text(view());
assert(t.includes('no time recorded'), t);
assert.equal(find(view(), 'Button', b => b.props.children === 'Load more').length, 0);
assert.equal(find(view(), 'li').length, 3);
''')


def test_history_details_expand_and_show_evidence_and_session_as_text():
    run(HISTORY + '''
QUERIES.history = PAGE1;
view();
find(view(), 'Button', b => b.props.children === 'Details')[0].props.onClick();
const t = text(view());
assert(t.includes('Hide details') && t.includes('session S-1') && t.includes('evidence:') && t.includes('"task":"t_a"'), t);
assert.deepEqual(calls, []);                                  // opening details asks for nothing
''')


def test_history_text_is_never_markup_and_only_http_links_are_made():
    run(HISTORY + '''
const bad = '<img src=x onerror=alert(1)>';
QUERIES.history = {...PAGE1, next: null, events: [ev('e1', {details: {title: bad, url: 'javascript:alert(1)'}}),
  ev('e2', {details: {title: 'ok', url: 'https://forge.example/pull/1'}})]};
view(); for (const b of find(view(), 'Button', b => b.props.children === 'Details')) b.props.onClick();
const tree = view(), t = text(tree);
assert(t.includes(bad), t);                                   // shown as the text it is
assert.equal(find(tree, 'img').length, 0);
assert.deepEqual(find(tree, 'a').map(a => a.props.href), ['https://forge.example/pull/1']);
assert(walk(tree).every(n => !('dangerouslySetInnerHTML' in (n.props ?? {}))));
''')


def test_history_source_has_no_way_to_inject_markup():
    source = JS
    for bad in ("innerHTML", "dangerouslySetInnerHTML", "insertAdjacentHTML", "eval("):
        assert bad not in source, bad


def test_history_stale_cursor_is_explained_and_reload_starts_again():
    run(HISTORY + '''
QUERIES.history = PAGE1;
view();
rest = async () => ({ok: false, error: 'stale_cursor', detail: null});
await find(view(), 'Button', b => b.props.children === 'Load more')[0].props.onClick();
let t = text(view());
assert(t.includes('The history changed while you were reading it'), t);
find(view(), 'Button', b => b.props.children === 'Reload')[0].props.onClick();
t = text(view());
assert(!t.includes('The history changed'), t);
''')


def test_history_errors_and_unknown_subjects_are_shown_not_hidden():
    run(HISTORY + '''
QUERIES.history = {ok: false, error: 'unknown_subject', detail: null};
assert(text(view()).includes('No history: unknown_subject'));
QUERIES.history = undefined; assert(text(view()).includes('loading'));
QUERIES.__error = true; assert(text(view()).includes('History could not be read.'));
''')


def test_history_focus_marks_exactly_the_events_of_the_question_and_sends_it():
    run(HISTORY + '''
QUERIES.history = {...PAGE1, focus: {question: 'e2', events: ['e2']}};
const tree = view({question: 'e2'});
assert.deepEqual(find(tree, 'li').map(li => li.props['aria-current']), [undefined, 'true']);
assert(text(tree).includes('Showing from question e2'));
rest = async (path, options) => { calls.push([path, options]); return PAGE2 };
await find(tree, 'Button', b => b.props.children === 'Load more')[0].props.onClick();
assert.deepEqual(calls, [['/history/task/a/7?after=CUR1&question=e2', undefined]]);
''')


def test_history_tab_asks_for_nothing_until_a_valid_subject_is_chosen():
    run(HISTORY + '''
QUERIES.controls = CONTROLS;
const show = () => find(at(HistoryTab), 'Button', b => b.props.children === 'Show history')[0];
assert.equal(show().props.disabled, true);
find(at(HistoryTab), 'select')[0].props.onChange({currentTarget: {value: 'a'}});
find(at(HistoryTab), 'input')[0].props.onChange({currentTarget: {value: '4x'}});
assert.equal(show().props.disabled, true);
find(at(HistoryTab), 'input')[0].props.onChange({currentTarget: {value: '489'}});
find(at(HistoryTab), 'SegmentedControl')[0].props.onChange('review');
find(at(HistoryTab), 'input')[1].props.onChange({currentTarget: {value: 'q:1'}});
assert.equal(show().props.disabled, false);
show().props.onClick();
assert(!text(at(HistoryTab)).includes('Pick a task'));
QUERIES.history = {...PAGE1, kind: 'review'};
assert(text(at(HistoryTab)).includes('Colleague review a #489: 3 events'), text(at(HistoryTab)));
assert.deepEqual(calls, []);
''')


def test_the_page_has_a_history_tab_and_registers_no_new_route():
    run('''
QUERIES.limits = POOLS; QUERIES.mode = MODE; QUERIES.queue = {ok: true, queue: []}; QUERIES.controls = CONTROLS;
const tabs = find(at(Page), 'button').map(b => b.props.children?.[0]).filter(x => typeof x === 'string');
assert(tabs.includes('History'), tabs);
const registered = [];
PLUGIN.register({rest, register: x => registered.push(x), registerMany: xs => registered.push(...xs)});
assert.deepEqual(registered.map(r => r.id).sort(), ['chip', 'epic-card', 'limits-chip', 'nav', 'page']);
''')


OPEN = "find(view(), 'Button', b => b.props.children === 'Open session')"
KNOWN = "{status: 'known', id: 'S-1', profile: 'codex'}"


def test_history_opens_the_exact_stored_session_on_its_owning_connection_and_profile():
    run(HISTORY + f'''
QUERIES.history = {{...PAGE1, next: null, events: [ev('e1', {{session: {KNOWN}}}), ev('e2', {{session: null}})]}};
assert.equal({OPEN}.length, 1);                                // only the step with a known session and profile
assert.deepEqual(calls, []);                                    // rendering opens and sends nothing
await {OPEN}[0].props.onClick();
assert.deepEqual(calls, [['openSession', 'S-1', {{route: {{connectionId: 'conn-1', mode: 'remote', profile: 'codex',
  targetProfile: 'codex'}}, awaitHydration: true, forceResume: true, expectHistory: true}}]]);
''')


def test_two_attempts_of_one_profile_open_their_own_sessions():
    run(HISTORY + f'''
QUERIES.history = {{...PAGE1, next: null, events: [ev('e1', {{session: {{status: 'known', id: 'S-A', profile: 'codex'}}}}),
  ev('e2', {{session: {{status: 'known', id: 'S-B', profile: 'codex'}}}})]}};
const open = {OPEN};
await open[0].props.onClick(); await open[1].props.onClick();
assert.deepEqual(calls.map(c => c[1]), ['S-A', 'S-B']);
''')


def test_the_local_connection_is_routed_as_local_and_no_active_connection_means_local():
    run(HISTORY + f'''
SOURCES.active = null;
QUERIES.history = {{...PAGE1, next: null, events: [ev('e1', {{session: {KNOWN}}})]}};
await {OPEN}[0].props.onClick();
assert.deepEqual(calls[0][2].route, {{connectionId: 'local', mode: 'local', profile: 'codex', targetProfile: 'codex'}});
''')


def test_a_step_without_a_trusted_session_or_profile_has_no_button_and_says_why():
    run(HISTORY + '''
const cases = [[null, null], [{status: 'missing', id: null, profile: 'codex'}, 'session missing'],
  [{status: 'ambiguous', id: null, profile: 'codex'}, 'session ambiguous'],
  [{status: 'known', id: 'S-1', profile: null}, 'profile not recorded']];
for (const [session, why] of cases) {
  QUERIES.history = {...PAGE1, next: null, events: [ev('e1', {session})]};
  slots = []; view(); find(view(), 'Button', b => b.props.children === 'Details')[0].props.onClick();
  assert.equal(find(view(), 'Button', b => b.props.children === 'Open session').length, 0);
  if (why) assert(text(view()).includes(why), text(view()));
}
assert.deepEqual(calls, []);
''')


def test_a_profile_the_connection_does_not_serve_is_never_replaced_by_the_same_name_elsewhere():
    run(HISTORY + f'''
QUERIES.history = {{...PAGE1, next: null, events: [ev('e1', {{session: {{status: 'known', id: 'S-1', profile: 'down'}}}})]}};
await {OPEN}[0].props.onClick();
assert(text(view()).includes('not available on this gateway'), text(view()));
SOURCES.active = 'conn-2';       // serves nothing: the local profile also named codex must not be used
QUERIES.history = {{...PAGE1, next: null, events: [ev('e3', {{session: {KNOWN}}})]}};
await {OPEN}[0].props.onClick();
assert.deepEqual(calls, []);
assert(text(view()).includes('not available on this gateway'), text(view()));
''')


def test_an_open_that_fails_or_is_unsupported_keeps_the_step_and_opens_no_other_chat():
    run(HISTORY + f'''
QUERIES.history = {{...PAGE1, next: null, events: [ev('e1', {{session: {KNOWN}}})]}};
SOURCES.fail = new Error('Timed out loading S-1');
await {OPEN}[0].props.onClick();
const t = text(view());
assert(t.includes('Could not open the session: Timed out loading S-1') && t.includes('attempt'), t);
assert.deepEqual(calls.map(c => c[0]), ['openSession']);        // no navigate, no new chat, no submit
delete host.openSession;
await {OPEN}[0].props.onClick();
assert(text(view()).includes('This Desktop cannot open a stored session'), text(view()));
assert.deepEqual(calls.map(c => c[0]), ['openSession']);
''')


def test_a_stale_selection_does_not_report_over_the_newer_one():
    run(HISTORY + '''
QUERIES.history = {...PAGE1, next: null, events: [ev('e1', {session: {status: 'known', id: 'S-1', profile: 'codex'}}),
  ev('e2', {session: {status: 'known', id: 'S-2', profile: 'codex'}})]};
let release; const gate = new Promise(r => { release = r });
let n = 0;
host.openSession = async (id) => { calls.push(['openSession', id]); if (n++ === 0) { await gate; throw new Error('Session open was superseded by a newer selection.') } };
const open = find(view(), 'Button', b => b.props.children === 'Open session');
const first = open[0].props.onClick();
await open[1].props.onClick();
release(); await first;
assert(!text(view()).includes('superseded'), text(view()));
assert.deepEqual(calls.map(c => c[1]), ['S-1', 'S-2']);
''')


def test_the_history_code_sends_nothing_and_opens_no_new_chat():
    start, end = JS.index("function HistoryEvent"), JS.index("// start a discussion")
    for bad in ("composer", "navigate(", "newChat", "submit"):
        assert bad not in JS[start:end], bad


TALK = "find(view(), 'Button', b => b.props.children === 'Discuss with the orchestrator')"
DRAFT_OK = "{ok: true, kind: 'task', subject: {project: 'a', ref: 7}, profile: 'codex', source: 'project', starter: 'Discuss P-7 please.'}"
TALK_SETUP = f'''
QUERIES.history = {{...PAGE1, next: null, events: [ev('e1', {{session: null}})]}};
let asked = [];
rest = async (path, options) => {{ asked.push([path, options]); return {DRAFT_OK} }};
const writes = () => calls.filter(c => ['submit', 'navigate', 'openSession', 'insertText'].includes(c[0]) || c[0].startsWith('/'));
'''


def test_discussion_opens_one_draft_on_the_configured_profile_and_prefills_it_without_sending():
    run(HISTORY + TALK_SETUP + f'''
assert.equal({TALK}.length, 1);                       // offered although no orchestrator took part in the history
assert.deepEqual(calls, []); assert.deepEqual(asked, []);   // rendering asks and opens nothing
await {TALK}[0].props.onClick();
assert.deepEqual(asked, [['/discussion/task/a/7', undefined]]);
assert.deepEqual(calls, [['newChat', {{connectionId: 'conn-1', mode: 'remote', profile: 'codex', targetProfile: 'codex'}}],
  ['setDraft', 'new', 'Discuss P-7 please.'], ['getDraft', 'new']]);
assert(text(view()).includes('Draft opened'), text(view()));
assert.deepEqual(writes(), []);
''')


def test_a_rapid_double_click_opens_one_draft():
    run(HISTORY + TALK_SETUP + f'''
const button = {TALK}[0];
await Promise.all([button.props.onClick(), button.props.onClick(), button.props.onClick()]);
assert.equal(calls.filter(c => c[0] === 'newChat').length, 1);
assert.equal(asked.length, 1);
await button.props.onClick();                           // a later, separate click is a new request
assert.equal(calls.filter(c => c[0] === 'newChat').length, 2);
''')


def test_a_profile_the_gateway_does_not_serve_opens_nothing_and_says_why_with_no_fallback_to_the_active_chat():
    run(HISTORY + TALK_SETUP + f'''
rest = async () => ({{ok: true, profile: 'down', source: 'machine', starter: 'x'}});
await {TALK}[0].props.onClick();
assert(text(view()).includes('Profile down is not available on this gateway'), text(view()));
assert.deepEqual(calls, []);                            // no draft, no insert into the chat that is open
rest = async () => ({{ok: true, profile: 'missing', source: 'machine', starter: 'x'}});
await {TALK}[0].props.onClick();
assert.deepEqual(calls, []);
''')


def test_a_missing_route_or_unreadable_subject_shows_the_reason_and_opens_nothing():
    run(HISTORY + TALK_SETUP + f'''
for (const [reply, shown] of [[{{ok: false, error: 'no_profile', detail: 'set discussion_profile'}}, 'no_profile'],
    [{{ok: false, error: 'unauthorised_subject'}}, 'unauthorised_subject'], [{{ok: false, error: 'boom'}}, 'boom']]) {{
  rest = async () => reply;
  await {TALK}[0].props.onClick();
  assert(text(view()).includes(shown), text(view()));
}}
rest = async () => {{ throw new Error('offline') }};
await {TALK}[0].props.onClick();
assert(text(view()).includes('offline'), text(view()));
assert.deepEqual(calls, []);
''')


def test_a_draft_that_cannot_be_verified_offers_the_starter_to_copy_and_still_sends_nothing():
    run(HISTORY + TALK_SETUP + f'''
DRAFT.fail = true;                                      // no fresh draft answers: nothing is prefilled
await {TALK}[0].props.onClick();
let t = text(view());
assert(t.includes('Discuss P-7 please.') && t.includes('copy'), t);
assert.deepEqual(writes(), []);
DRAFT.fail = false; DRAFT.shown = false;                // written but not read back
await {TALK}[0].props.onClick();
assert(text(view()).includes('Discuss P-7 please.'), text(view()));
delete host.composer.setDraft;                          // an older Desktop
await {TALK}[0].props.onClick();
assert(text(view()).includes('Discuss P-7 please.'), text(view()));
assert.deepEqual(writes(), []);
''')


def test_a_desktop_that_cannot_open_a_chat_for_a_profile_opens_nothing():
    run(HISTORY + TALK_SETUP + f'''
delete host.newChat;
await {TALK}[0].props.onClick();
assert(text(view()).includes('This Desktop cannot start a new chat'), text(view()));
assert.deepEqual(calls, []);
''')


def test_the_copyable_starter_is_text_and_a_failed_copy_is_reported():
    run(HISTORY + TALK_SETUP + f'''
rest = async () => ({{ok: true, profile: 'codex', source: 'machine', starter: '<b>x</b>'}});
DRAFT.fail = true;
await {TALK}[0].props.onClick();
const copy = find(view(), 'Button', b => b.props.children === 'Copy starter');
assert.equal(copy.length, 1);
Object.defineProperty(globalThis, 'navigator', {{configurable: true, value: {{clipboard: {{writeText: async v => {{ calls.push(['copy', v]) }}}}}}}});
await copy[0].props.onClick();
assert.deepEqual(calls.filter(c => c[0] === 'copy'), [['copy', '<b>x</b>']]);
Object.defineProperty(globalThis, 'navigator', {{configurable: true, value: {{clipboard: {{writeText: async () => {{ throw new Error('denied') }}}}}}}});
await find(view(), 'Button', b => b.props.children === 'Copy starter')[0].props.onClick();
assert(text(view()).includes('Could not copy'), text(view()));
assert(!JSON.stringify(view()).includes('dangerouslySetInnerHTML'));
''')


def test_the_discussion_code_never_sends_navigates_or_submits():
    start, end = JS.index("// start a discussion"), JS.index("// choose a subject")
    for bad in ("submit", "navigate(", "openSession", "insertText", "method: 'POST'"):
        assert bad not in JS[start:end], bad
