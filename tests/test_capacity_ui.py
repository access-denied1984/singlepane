import subprocess
from pathlib import Path

from conftest import node_binary


def test_capacity_project_selection_and_writes():
    js = Path('plugins/singlepane/desktop/plugin.js').read_text()
    start = js.index('function CapacityTab(')
    end = js.index('\n// cards the harness never takes', start)
    code = '''
const assert = require('assert');
const calls = [];
const jsx = (type, props) => ({type, props}); const jsxs = jsx;
const Row='Row', Section='Section', ModeTab='ModeTab', Button='Button', SegmentedControl='SegmentedControl';
const useSettings = () => ({data: {ok:true, projects:['a','b'], max_active_limit:3,
  policy:{priority:['pr_fixes','cards']}, effective:{a:{max_active:2,policy:{priority:['cards','pr_fixes']}}},
  per_project:{a:{max_active:2,policy:{priority:['cards','pr_fixes']}}}}, save: c => calls.push({project: 'a', ...c})});
''' + js[start:end] + '''
const tree = CapacityTab({project: 'a'});
function walk(node, result=[]) { if (!node || typeof node !== 'object') return result;
  result.push(node); const c=node.props?.children; (Array.isArray(c)?c:[c]).forEach(x=>walk(x,result)); return result; }
const nodes=walk(tree);
const capacity = nodes.find(x=>x.type==='select' && x.props['aria-label']==='Cards at once');
assert(capacity); assert.equal(capacity.props.value, '2');
capacity.props.onChange({currentTarget:{value:'3'}});
capacity.props.onChange({currentTarget:{value:''}});
const order = nodes.find(x=>x.type==='SegmentedControl');
assert.equal(order.props.value,'cards'); order.props.onChange('fixes');
const reset = nodes.find(x=>x.type==='Button' && x.props.children==='Use default order');
assert(reset); reset.props.onClick();
assert.deepEqual(calls,[{project:'a',max_active:3},{project:'a',reset:['max_active']},
 {project:'a',policy:{priority:['pr_fixes','cards']}},{project:'a',reset:['policy.priority']}]);
'''
    result = subprocess.run([node_binary(), '-e', code], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
