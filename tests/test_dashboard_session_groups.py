"""All sessions nests subagents under their session, with group cost and filters."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.dashboard_page import DASHBOARD_PAGE
from token_meter.app_helpers.common import _attach_child_agent_identity

HARNESS = r"""
const fs=require('fs');
const page=fs.readFileSync(process.argv[1],'utf8');
function extract(name){let start=page.indexOf(`function ${name}(`);if(start<0)throw Error(`missing ${name}`);let i=page.indexOf('{',start),depth=0;for(;i<page.length;i++){if(page[i]==='{')depth++;else if(page[i]==='}'&&--depth===0)return page.slice(start,i+1);}throw Error(`unclosed ${name}`);}
const load=names=>(0,eval)(names.map(extract).join('\n'));
var f=n=>String(n),money=n=>'$'+Number(n).toFixed(2),countWord=(n,w)=>n===1?w:w+'s',esc=s=>String(s),compactNumber=n=>String(n);
var metricAvailable=(row,key)=>row?.availability?.[key]!==false,sessionRowKey=row=>String(row?.session||row?.id||'');
var subagentModelName=m=>String(m||'').replace(/^claude-/,''),subagentTaskText=()=>null,subagentAgoLabel=()=>'1m ago';
var costValueHtml=(text)=>text,ensureSubagentTaskTexts=()=>{};
var childSessionMap=new Map(),expandedSessionGroups=new Set(),LATEST={xsession:{agent_usage:{inventory:[]}}};
var globalSubagentFilter={presence:'',role:'',model:'',branch:'',signal:''};
load(['childRootId','indexChildSessions','childAgentsFor','sessionGroupInventoryMap','sessionGroupChildren','sessionGroupCost','sessionChildMatches','sessionGroupMatch']);
var sessionGroupInventoryRef=null,sessionGroupInventory=new Map();
var subagentProfile=row=>({role:row.role||'unknown',models:row.models||[],modelLabel:(row.models||[]).join(', ')||'unknown',effort:row.effort||'unknown'});
var subagentRunMetrics=row=>({tokens:row.tokens_available?row.tokens:null,cost:row.cost_available?row.cost:null});
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
class SessionGroupBehaviorTests(unittest.TestCase):
    def run_node(self, body):
        result = subprocess.run(["node", "-e", HARNESS + body, str(DASHBOARD_PAGE)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_codex_child_threads_nest_under_their_root_and_add_to_group_cost(self):
        out = self.run_node(r"""
const rows=[
 {id:'cx',session:'root',provider:'codex',title:'Incident',cost:4,mtime:100,models:['gpt-6.2']},
 {id:'cx',session:'k1',provider:'codex',subagent:true,title:'Incident',child_agent_label:'Cicero',cost:.5,mtime:50,reasoning_effort:'low',models:['gpt-6.2']},
 {id:'cx',session:'k2',provider:'codex',subagent:true,title:'Incident',child_agent_role:'explorer',cost:.25,mtime:60,models:['gpt-6.2']},
 {id:'cx',session:'k3',provider:'codex',subagent:true,title:'Incident',cost:null,availability:{cost:false},mtime:70},
];
indexChildSessions(rows);
const kids=sessionGroupChildren(rows[0]);
process.stdout.write(JSON.stringify({titles:kids.map(k=>k.title),roles:kids.map(k=>k.role),cost:sessionGroupCost(rows[0],kids),root:childRootId(rows[1]),additive:kids.every(k=>k.additive)}));
""")
        # A Codex child that repeats its parent's title is named by nickname, then role.
        self.assertEqual(out["titles"], ["Cicero", "explorer", "Subagent 3"])
        self.assertEqual(out["roles"], ["", "explorer", ""])
        self.assertEqual(out["root"], "cx")
        self.assertTrue(out["additive"])
        # Separate child rows are priced apart from the parent, so they add to the group.
        self.assertEqual(out["cost"]["total"], 4.75)
        self.assertEqual(out["cost"]["own"], 4)
        # One child has no cost evidence, so the total is a lower bound, never a measured zero.
        self.assertTrue(out["cost"]["partial"])

    def test_claude_inventory_children_add_detail_but_no_spend(self):
        out = self.run_node(r"""
LATEST.xsession.agent_usage.inventory=[
 {id:'a1',root_session_id:'cl',runtime:'claude',role:'researcher',models:['claude-sonnet-5-5'],effort:'medium',cost:.5,cost_available:true,tokens:10,tokens_available:true,activity_state:'complete',attention:[{code:'peer_cost_outlier'}]},
 {id:'a2',root_session_id:'cl',runtime:'claude',role:'Explore',models:['claude-haiku-5-5'],effort:'low',cost:.01,cost_available:true,activity_state:'incomplete'},
 {id:'x',root_session_id:'other',runtime:'codex',role:'worker',cost:1,cost_available:true},
];
const parent={id:'cl',provider:'claude',title:'Saved carts',cost:3.87,models:['claude-opus-5-5'],branch:'feat/carts'};
indexChildSessions([parent]);
const kids=sessionGroupChildren(parent);
const match=(filter)=>{const r=sessionGroupMatch(parent,kids,{presence:'',role:'',model:'',branch:'',signal:'',...filter});return {match:r.match,ids:[...r.childIds]};};
process.stdout.write(JSON.stringify({
 titles:kids.map(k=>k.title),cost:sessionGroupCost(parent,kids),
 role:match({role:'researcher'}),missingRole:match({role:'worker'}),
 issue:match({signal:'issue'}),incomplete:match({signal:'incomplete'}),attention:match({signal:'attention'}),
 parentModel:match({model:'claude-opus-5-5'}),childModel:match({model:'claude-haiku-5-5'}),
 branch:match({branch:'feat/carts'}),otherBranch:match({branch:'main'}),
 withSubagents:match({presence:'with'}),without:match({presence:'without'}),
}));
""")
        # Untitled Claude children take the role as their title; only the claude inventory counts.
        self.assertEqual(out["titles"], ["researcher", "Explore"])
        # Claude folds subagents into the session cost, so the group total is unchanged.
        self.assertEqual(out["cost"]["total"], 3.87)
        self.assertFalse(out["cost"]["additive"])
        self.assertAlmostEqual(out["cost"]["childCost"], 0.51)
        self.assertEqual(out["role"], {"match": True, "ids": ["a1"]})
        self.assertFalse(out["missingRole"]["match"])
        self.assertEqual(out["issue"]["ids"], ["a1", "a2"])
        self.assertEqual(out["incomplete"]["ids"], ["a2"])
        self.assertEqual(out["attention"]["ids"], ["a1"])
        # A model filter keeps the session when its own model or a child's model matches.
        self.assertTrue(out["parentModel"]["match"])
        self.assertEqual(out["childModel"], {"match": True, "ids": ["a2"]})
        self.assertTrue(out["branch"]["match"])
        self.assertFalse(out["otherBranch"]["match"])
        self.assertTrue(out["withSubagents"]["match"])
        self.assertFalse(out["without"]["match"])

    def test_session_header_leads_with_group_cost_only_for_a_root_session(self):
        out = self.run_node(r"""
load(['sessionHeaderGroupCost']);
const agents=[{id:'r',kind:'root'},{id:'c1',kind:'spawned'},{id:'c2',kind:'spawned'}];
const root={agent_group:{agents,selected_agent_id:'r',totals:{cost_available:true,cost:5.16}}};
const child={agent_group:{agents,selected_agent_id:'c1',totals:{cost_available:true,cost:5.16}}};
const partial={agent_group:{agents,selected_agent_id:'r',hidden_agent_count:3,totals:{cost_available:false,known_cost:4}}};
const solo={agent_group:{agents:[{id:'r',kind:'root'}],selected_agent_id:'r',totals:{cost_available:true,cost:1}}};
process.stdout.write(JSON.stringify({root:sessionHeaderGroupCost(root),child:sessionHeaderGroupCost(child),partial:sessionHeaderGroupCost(partial),solo:sessionHeaderGroupCost(solo)}));
""")
        self.assertEqual(out["root"], {"children": 2, "cost": 5.16})
        # A child run's own page keeps its own cost.
        self.assertIsNone(out["child"])
        # Unavailable group cost stays unavailable, never a measured zero.
        self.assertEqual(out["partial"], {"children": 5, "cost": None})
        self.assertIsNone(out["solo"])


class SessionGroupMarkupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = Path(DASHBOARD_PAGE).read_text(encoding="utf-8")

    def test_all_sessions_owns_the_subagent_filters(self):
        for marker in ("id=g-more", "id=g-advanced hidden", "id=g-subagents", "id=g-role", "id=g-model",
                       "id=g-branch", "id=g-signal", "<option value=with>With subagents</option>",
                       "<option value=issue>Any issue</option>"):
            self.assertIn(marker, self.page)
        # Clear filters and the filter chips cover the subagent filters too.
        self.assertIn("clearGlobalSubagentFilters();\n paintGlobalFilters();", self.page)
        self.assertIn("if(key.startsWith('sub-'))setGlobalSubagentFilter(key.slice(4),'');", self.page)

    def test_rows_sort_and_scale_by_group_cost(self):
        self.assertIn("cost:(a,b)=>groupTotal(b)-groupTotal(a)||(b.mtime||0)-(a.mtime||0),", self.page)
        self.assertIn("const maxCost=Math.max(.001,...sessions.map(groupTotal));", self.page)
        self.assertIn("<div class=sessionOwnCost>${rowCost?`own ${money(s.cost)}`:'own cost unavailable'}</div>", self.page)

    def test_session_header_note_names_the_parent_cost(self):
        self.assertIn("this session alone ${money(s.total_cost)}", self.page)
        self.assertIn("some subagent cost unavailable", self.page)


class ChildAgentIdentityTests(unittest.TestCase):
    def test_child_row_takes_bounded_nickname_and_role_from_its_one_agent_record(self):
        row = {"_agent_records": [{"parent_id": "p", "label": "Cicero" + "x" * 100, "role": "explorer"}]}
        _attach_child_agent_identity(row)
        self.assertEqual(row["child_agent_label"], ("Cicero" + "x" * 100)[:80])
        self.assertEqual(row["child_agent_role"], "explorer")

    def test_existing_role_and_ambiguous_records_are_left_alone(self):
        kept = {"child_agent_role": "review", "_agent_records": [{"parent_id": "p", "role": "worker"}]}
        _attach_child_agent_identity(kept)
        self.assertEqual(kept["child_agent_role"], "review")
        many = {"_agent_records": [{"parent_id": "p", "label": "A"}, {"parent_id": "p", "label": "B"}]}
        _attach_child_agent_identity(many)
        self.assertNotIn("child_agent_label", many)


if __name__ == "__main__":
    unittest.main()
