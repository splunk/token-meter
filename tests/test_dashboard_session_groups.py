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
load(['childRunRootId','childRootId','indexChildSessions','childAgentsFor','indexSessionGroupInventory','sessionGroupInventoryMap','childAgentInventoryRecord','sessionGroupInventoryTruncated','separateChildSignal','separateChildShape','sessionGroupChildren','sessionGroupCost','sessionChildMatches','sessionGroupMatch']);
var sessionGroupInventoryRef=null,sessionGroupInventory=new Map(),sessionGroupInventoryByAgent=new Map(),childRootRowIds=new Set(),IN_ROW_CHILD_RUNTIMES=new Set(['claude','pi']);
const blank={presence:'',role:'',model:'',branch:'',signal:''};
const match=(row,kids,filter)=>{const r=sessionGroupMatch(row,kids,{...blank,...filter});return {match:r.match,ids:[...r.childIds]};};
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
const matchParent=filter=>match(parent,kids,filter);
process.stdout.write(JSON.stringify({
 titles:kids.map(k=>k.title),cost:sessionGroupCost(parent,kids),
 role:matchParent({role:'researcher'}),missingRole:matchParent({role:'worker'}),
 issue:matchParent({signal:'issue'}),incomplete:matchParent({signal:'incomplete'}),attention:matchParent({signal:'attention'}),
 parentModel:matchParent({model:'claude-opus-5-5'}),childModel:matchParent({model:'claude-haiku-5-5'}),
 branch:matchParent({branch:'feat/carts'}),otherBranch:matchParent({branch:'main'}),
 withSubagents:matchParent({presence:'with'}),without:matchParent({presence:'without'}),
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

    def test_codex_child_with_its_own_id_nests_through_its_inventory_record(self):
        out = self.run_node(r"""
LATEST.xsession.agent_usage.inventory=[
 {id:'agent-child',root_session_id:'parent-public',runtime:'codex',activity_state:'incomplete',attention:[]},
];
const parent={id:'parent-public',session:'p',provider:'codex',title:'Incident',cost:4,mtime:100};
const child={id:'child-public',session:'c',provider:'codex',subagent:true,child_agent_id:'agent-child',title:'Incident',cost:2,mtime:90};
indexChildSessions([parent,child]);
const kids=sessionGroupChildren(parent);
process.stdout.write(JSON.stringify({root:childRootId(child),kids:kids.map(k=>k.id),cost:sessionGroupCost(parent,kids).total,
 incomplete:match(parent,kids,{signal:'incomplete'})}));
""")
        self.assertEqual(out["root"], "parent-public")
        self.assertEqual(out["kids"], ["c"])
        self.assertEqual(out["cost"], 6)
        # Signal reads the child's inventory state, so Codex children are not invisible to it.
        self.assertEqual(out["incomplete"], {"match": True, "ids": ["c"]})

    def test_child_whose_root_is_not_listed_stays_its_own_row(self):
        out = self.run_node(r"""
const parent={id:'parent-public',session:'p',provider:'codex',title:'Incident',cost:4};
const orphan={id:'child-public',session:'c',provider:'codex',subagent:true,child_agent_role:'worker',child_agent_state:'incomplete',title:'Incident',cost:2,models:['gpt-6.2']};
indexChildSessions([parent,orphan]);
process.stdout.write(JSON.stringify({root:childRootId(orphan),parentKids:sessionGroupChildren(parent).length,
 role:match(orphan,[],{role:'worker'}),otherRole:match(orphan,[],{role:'explorer'}),
 withSubagents:match(orphan,[],{presence:'with'}),without:match(orphan,[],{presence:'without'}),
 incomplete:match(orphan,[],{signal:'incomplete'}),model:match(orphan,[],{model:'gpt-6.2'})}));
""")
        # Its spend is never hidden: it is not nested, so it lists as a row of its own.
        self.assertEqual(out["root"], "")
        self.assertEqual(out["parentKids"], 0)
        # The subagent filters match it as its own child (state from the row when no record).
        self.assertTrue(out["role"]["match"])
        self.assertFalse(out["otherRole"]["match"])
        self.assertTrue(out["withSubagents"]["match"])
        self.assertFalse(out["without"]["match"])
        self.assertTrue(out["incomplete"]["match"])
        self.assertTrue(out["model"]["match"])

    def test_orphan_children_list_as_rows_and_a_child_counts_under_one_root_copy(self):
        out = self.run_node(r"""
var appFilterGroup=s=>s.provider,projectFilterValue=p=>p||'';(0,eval)(page.slice(page.indexOf('function allSessionsView('),page.indexOf('function allSessionsCountText(')));
LATEST.xsession.agent_usage.inventory=[{id:'agent-child',root_session_id:'parent-public',runtime:'codex'}];
const rows=[
 {id:'parent-public',session:'p',provider:'codex',title:'Incident',cost:4,mtime:100},
 {id:'parent-public',session:'p2',provider:'codex',title:'Incident',cost:1,mtime:300},
 {id:'child-public',session:'c',provider:'codex',subagent:true,child_agent_id:'agent-child',cost:2,mtime:110},
 {id:'lost-child',session:'lc',provider:'codex',subagent:true,cost:3,mtime:120},
 {id:'oc',session:'oc',provider:'opencode',is_child_session:true,root_session_id:'gone',cost:5,mtime:130},
];
indexChildSessions(rows);
const view=allSessionsView(rows,{});
process.stdout.write(JSON.stringify({rows:view.rows.map(sessionRowKey),p:sessionGroupChildren(rows[0]).map(k=>k.id),p2:sessionGroupChildren(rows[1]).map(k=>k.id),statsCost:view.statsRows.reduce((a,b)=>a+b.cost,0)}));
""")
        # Children whose root is not listed (Codex or OpenCode) stay rows of their own.
        self.assertEqual(out["rows"], ["p", "p2", "lc", "oc"])
        # A child counts under one resumed copy of its root: the nearest copy still
        # active after the child ran.
        self.assertEqual(out["p"], [])
        self.assertEqual(out["p2"], ["c"])
        self.assertEqual(out["statsCost"], 15)

    def test_pi_inventory_children_nest_like_claude_and_truncation_is_reported(self):
        out = self.run_node(r"""
LATEST.xsession.agent_usage={inventory_truncated:true,inventory:[
 {id:'p1',root_session_id:'pi-root',runtime:'pi',role:'scout',cost:.2,cost_available:true},
 {id:'k1',root_session_id:'cur-root',runtime:'cursor',role:'worker',cost:.3,cost_available:true},
]};
const pi={id:'pi-root',provider:'pi',title:'Pi run',cost:1},cursor={id:'cur-root',provider:'cursor',title:'Cursor run',cost:1};
indexChildSessions([pi,cursor]);
process.stdout.write(JSON.stringify({pi:sessionGroupChildren(pi).map(k=>[k.title,k.additive]),cursor:sessionGroupChildren(cursor).length,truncated:sessionGroupInventoryTruncated()}));
""")
        self.assertEqual(out["pi"], [["scout", False]])
        # Cursor children are rows of their own, never folded inventory detail.
        self.assertEqual(out["cursor"], 0)
        self.assertTrue(out["truncated"])

    def test_role_link_opens_the_subagents_page_on_that_role(self):
        out = self.run_node(r"""
load(['openSubagentRolePage']);
var subagentFilterDefaults={query:'',role:'',kind:'',runtime:'',window:'30d',sort:'recent'},subagentFilters={...subagentFilterDefaults,query:'old',kind:'spawned'};
var persisted=[],persistSubagentFilter=key=>persisted.push(key),resetSubagentResultView=()=>persisted.push('reset'),location={hash:'#sessions-all'};
openSubagentRolePage('token-meter-reviewer','claude');
process.stdout.write(JSON.stringify({filters:subagentFilters,hash:location.hash,persisted}));
""")
        # Stale search and kind narrowing are cleared; all history is shown for that role and app.
        self.assertEqual(out["filters"], {"query": "token-meter-reviewer", "role": "", "kind": "", "runtime": "claude", "window": "all", "sort": "recent"})
        self.assertEqual(out["hash"], "#subagents")
        self.assertEqual(out["persisted"], ["query", "role", "kind", "runtime", "window", "sort", "reset"])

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
        # Estimate wording survives beside the group note.
        self.assertIn(":groupNote?source.pricing_note||'':", self.page)

    def test_unnested_subagent_rows_keep_their_badge_and_truncation_is_stated(self):
        self.assertIn("${s.subagent&&!childRootId(s)?'<span class=chip>Subagent</span> ':''}", self.page)
        self.assertIn("subagent detail covers only the 1,000 most recent subagent runs", self.page)

    def test_child_rows_name_their_role_and_signal_to_assistive_tech(self):
        self.assertIn("const openLabel=`Open ${child.title}${child.role&&child.role!==child.title?`, ${child.role}`:''}${child.attention?', cost or retry signal':''}`;", self.page)
        self.assertIn("<span class=sessionChildSignal aria-hidden=true></span>", self.page)
        self.assertIn('data-subagent-role-link="${esc(child.role)}" data-subagent-role-runtime="${esc(child.runtime)}" aria-label="Show ${esc(child.role)} on the Subagents page"', self.page)
        # The role link is handled before the row's open-session handler.
        self.assertIn("if(roleLink){event.stopPropagation();event.preventDefault();openSubagentRolePage(roleLink.dataset.subagentRoleLink,roleLink.dataset.subagentRoleRuntime);return;}", self.page)

    def test_a_filter_opened_group_can_still_be_closed(self):
        self.assertIn("open=expandedSessionGroups.has(key)||(filtered&&!collapsedSessionGroups.has(key))", self.page)
        self.assertIn("normalizeSessionScope(scope){return scope==='subagents'?'all':", self.page)


class ChildAgentIdentityTests(unittest.TestCase):
    def test_child_row_takes_bounded_nickname_and_role_from_its_one_agent_record(self):
        row = {"_agent_records": [{"parent_id": "p", "label": "Cicero" + "x" * 100, "role": "explorer"}]}
        _attach_child_agent_identity(row)
        self.assertEqual(row["child_agent_label"], ("Cicero" + "x" * 100)[:80])
        self.assertEqual(row["child_agent_role"], "explorer")

    def test_child_row_takes_its_agent_id_and_only_a_known_activity_state(self):
        row = {"_agent_records": [{"parent_id": "p", "id": "a" * 200, "activity_state": "incomplete"}]}
        _attach_child_agent_identity(row)
        self.assertEqual(row["child_agent_id"], "a" * 128)
        self.assertEqual(row["child_agent_state"], "incomplete")
        odd = {"_agent_records": [{"parent_id": "p", "id": "x", "activity_state": "<b>"}]}
        _attach_child_agent_identity(odd)
        self.assertNotIn("child_agent_state", odd)

    def test_existing_role_and_ambiguous_records_are_left_alone(self):
        kept = {"child_agent_role": "review", "_agent_records": [{"parent_id": "p", "role": "worker"}]}
        _attach_child_agent_identity(kept)
        self.assertEqual(kept["child_agent_role"], "review")
        many = {"_agent_records": [{"parent_id": "p", "label": "A"}, {"parent_id": "p", "label": "B"}]}
        _attach_child_agent_identity(many)
        self.assertNotIn("child_agent_id", many)
        _attach_child_agent_identity(many)
        self.assertNotIn("child_agent_label", many)


if __name__ == "__main__":
    unittest.main()
