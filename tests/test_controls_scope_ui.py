import subprocess
from pathlib import Path

from conftest import node_binary

PRELUDE = '''
const assert = require('assert');
const calls = [];
const jsx = (type, props) => ({type, props}); const jsxs = jsx;
const Row = 'Row', Section = 'Section', Button = 'Button', Switch = 'Switch', SegmentedControl = 'SegmentedControl';
const muted = '', haptic = () => {}, ModeTab = 'ModeTab';
const saveControls = (client, change) => calls.push(change);
const useQueryClient = () => ({});
let data;
const useControls = () => ({data});
function walk(node, result = []) { if (!node || typeof node !== 'object') return result;
  result.push(node); const c = node.props?.children; (Array.isArray(c) ? c : [c]).forEach(x => walk(x, result)); return result; }
const base = {ok: true, projects: ['a', 'b'], jobs: {pr_fixes: true, review_colleagues: true, comments_to_me: true, stack_sync: true},
  approvals: {open_pr: 'ask', tracker_move: 'ask', merge: 'ask', post_review: 'ask', publish_fixes: 'ask'}, policy: {priority: ['pr_fixes', 'cards'], on_comment: 'ask'}};
const effective = {a: {jobs: base.jobs, approvals: {...base.approvals, open_pr: 'auto'}, policy: base.policy},
                   b: {jobs: base.jobs, approvals: base.approvals, policy: base.policy}};
'''


def run(body):
    js = Path('plugins/singlepane/desktop/plugin.js').read_text()
    start = js.index('// whose controls the tabs show')
    end = js.index('// cards the harness never takes', start)
    result = subprocess.run([node_binary(), '-e', PRELUDE + js[start:end] + body], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_a_project_shows_effective_values_marks_its_own_and_reset_sends_reset():
    run('''
data = {...base, effective, per_project: {a: {approvals: {open_pr: 'auto'}}}};
const find = (tree, type, pred = () => true) => walk(tree).filter(x => x.type === type && pred(x));
const view = project => find(SafetyTab({project}), 'SegmentedControl');
const a = view('a'), b = view('b'), none = view('');
assert.equal(a[0].props.value, 'auto');            // effective value of the project
assert.equal(b[0].props.value, 'ask');             // another project keeps the default
assert.equal(none[0].props.value, 'ask');
const resets = tree => find(tree, 'Button', x => x.props.children === 'reset');
assert.equal(resets(SafetyTab({project: 'a'})).length, 1);   // only the own value is marked
assert.equal(resets(SafetyTab({project: 'b'})).length, 0);
assert.equal(resets(SafetyTab({project: ''})).length, 0);
resets(SafetyTab({project: 'a'}))[0].props.onClick();
a[1].props.onChange('auto');
none[1].props.onChange('auto');
assert.deepEqual(calls, [{project: 'a', reset: ['approvals.open_pr']},
  {project: 'a', approvals: {tracker_move: 'auto'}}, {approvals: {tracker_move: 'auto'}}]);
''')


def test_our_prs_and_colleagues_follow_the_project():
    run('''
data = {...base, effective: {...effective, a: {...effective.a, jobs: {...base.jobs, pr_fixes: false, review_colleagues: false}}},
        per_project: {a: {jobs: {pr_fixes: false}}}};
const find = (tree, type, pred = () => true) => walk(tree).filter(x => x.type === type && pred(x));
assert.equal(find(OurPrsTab({project: 'a'}), 'Switch')[0].props.checked, false);
assert.equal(find(OurPrsTab({project: 'b'}), 'Switch')[0].props.checked, true);
assert.equal(find(ColleaguesTab({project: 'a'}), 'Switch')[0].props.checked, false);
const reset = find(OurPrsTab({project: 'a'}), 'Button', x => x.props.children === 'reset');
assert.equal(reset.length, 1); reset[0].props.onClick();
find(ColleaguesTab({project: 'a'}), 'Switch')[0].props.onCheckedChange(true);
assert.deepEqual(calls, [{project: 'a', reset: ['jobs.pr_fixes']}, {project: 'a', jobs: {review_colleagues: true}}]);
''')
