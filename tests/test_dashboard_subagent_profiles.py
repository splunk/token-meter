"""Child-run role, model and effort presentation and the shared summary line."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.dashboard_page import DASHBOARD_PAGE


class SubagentProfileRenderTests(unittest.TestCase):
    def run_node(self, body):
        script = f"""
const fs=require('fs');
const page=fs.readFileSync({json.dumps(str(Path(DASHBOARD_PAGE)))},'utf8');
function extract(name){{let start=page.indexOf(`function ${{name}}(`);if(start<0)throw Error(`missing ${{name}}`);let i=page.indexOf('{{',start),depth=0;for(;i<page.length;i++){{if(page[i]==='{{')depth++;else if(page[i]==='}}'&&--depth===0)return page.slice(start,i+1);}}throw Error(`unclosed ${{name}}`);}}
function line(prefix){{const start=page.indexOf(prefix);if(start<0)throw Error(`missing ${{prefix}}`);return page.slice(start,page.indexOf('\\n',start));}}
{body}
"""
        completed = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    SUBAGENT_PROFILE_HELPERS = (
        "['durationShort','currentSessionModelName','subagentRunMetrics','subagentRollup',"
        "'subagentModelName','subagentModels','subagentProfile','subagentAgoLabel',"
        "'subagentRoleTagHtml','agentSecondaryWithoutRole','subagentTimestampLabel','subagentRowTip','subagentSummaryLine']"
        ".forEach(name=>eval.call(globalThis,extract(name)));"
    )

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_summary_line_counts_roles_with_models_and_efforts(self):
        payload = self.run_node("""
['const f=','const money='].forEach(prefix=>eval.call(globalThis,line(prefix).replace(/^const /,'var ')));
globalThis.countWord=(value,word)=>value===1?word:`${word}s`;
""" + self.SUBAGENT_PROFILE_HELPERS + """
const now=10000,child=(id,extra)=>({id,kind:'spawned',tokens_available:true,cost_available:true,started_at:100,ended_at:160,last_activity_at:9000,...extra});
const rows=[
 {id:'root',kind:'root',role:null,tokens:999999,tokens_available:true,work_time_s:5000,last_activity_at:9990},
 child('a',{role:'Explore',role_source:'builtin',model:'claude-haiku-4-5',models:['claude-haiku-4-5'],effort:'high',tokens:500000,work_time_s:120}),
 child('b',{role:'reviewer',role_source:'custom',model:'claude-opus-4-8',models:['claude-opus-4-8'],effort:null,tokens:679,work_time_s:30,last_activity_at:9880}),
 child('c',{role:'Explore',role_source:'builtin',model:'claude-sonnet-4-5',models:['claude-haiku-4-5','claude-sonnet-4-5'],effort:'high',tokens:200000,work_time_s:30}),
 child('d',{role:null,role_source:'unknown',model:'unknown',models:[],effort:null,tokens:0,work_time_s:0}),
];
process.stdout.write(JSON.stringify({
 line:subagentSummaryLine(rows,{now}),
 partial:subagentSummaryLine(rows.slice(0,2),{now,partial:true}),
 uncovered:subagentSummaryLine([child('e',{role:'x',tokens:null,tokens_available:false,work_time_s:null})],{now}),
 empty:subagentSummaryLine([rows[0]],{now}),
}));
""")
        self.assertEqual(
            payload["line"],
            "4 subagents: Explore ×2 (Haiku 4.5, Sonnet 4.5), reviewer ×1 (Opus 4.8), "
            "unknown ×1 (unknown model) · effort: high ×2, unknown ×2 · "
            "700,679 tokens · 3m work · last run 2m ago",
        )
        self.assertEqual(
            payload["partial"],
            "1+ subagent: Explore ×1 (Haiku 4.5) · effort: high ×1 · "
            "500,000+ tokens · 2m+ work · last run 16m ago",
        )
        self.assertEqual(
            payload["uncovered"],
            "1 subagent: x ×1 (unknown model) · effort: unknown ×1 · "
            "tokens -- · work time -- · last run 16m ago",
        )
        self.assertEqual(payload["empty"], "")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_child_rows_never_show_blank_role_model_or_effort_and_carry_a_tooltip(self):
        payload = self.run_node("""
['const f=','const money='].forEach(prefix=>eval.call(globalThis,line(prefix).replace(/^const /,'var ')));
Object.assign(globalThis,{selectedSubagentId:'',expandedSubagentRoot:'root',esc:value=>String(value),countWord:(value,word)=>value===1?word:`${word}s`,
 agentIdentityPresentation:row=>({primary:row.role||'Agent',secondary:''}),subagentParentPresentation:()=>({title:'Parent run',project:'token-meter'}),subagentTaskText:()=>null});
globalThis.themeFigures='bars';
['groupSubagentSessions','subagentCostHeat','subagentGroupOpen','subagentCategoryLabels','subagentCategoryLabel','subagentGroupHtml'].forEach(name=>eval.call(globalThis,extract(name)));
""" + self.SUBAGENT_PROFILE_HELPERS + """
const base={kind:'spawned',root_session_id:'root',project:'/token-meter',activity_state:'complete',tokens_available:true,cost_available:true,cost:1,attention:[]};
const known={...base,id:'a',role:'Explore',role_source:'builtin',category:'explore',model:'claude-haiku-4-5',models:['claude-haiku-4-5','claude-sonnet-4-5'],effort:'high',tokens:1200,started_at:100,ended_at:160,last_activity_at:9000,work_time_s:40};
const bare={...base,id:'b',role:null,role_source:'unknown',category:'unassigned',model:'unknown',models:[],effort:null,tokens:5,work_time_s:null};
const legacy={...base,id:'c',role:'reviewer',model:'gpt-5',tokens:7};
process.stdout.write(JSON.stringify({
 known:subagentProfile(known),bare:subagentProfile(bare),legacy:subagentProfile(legacy),
 tip:subagentRowTip(known,'Map the render path',9120),bareTip:subagentRowTip(bare,'',9120),
 html:subagentGroupHtml(groupSubagentSessions([known,bare],false,'recent')[0],0,new Map(),false),
}));
""")
        self.assertEqual(payload["known"]["modelLabel"], "mixed: Haiku 4.5, Sonnet 4.5")
        self.assertEqual(payload["known"]["roleSourceLabel"], "built-in")
        self.assertEqual(payload["known"]["effortLabel"], "high effort")
        self.assertEqual(
            (payload["bare"]["role"], payload["bare"]["modelLabel"],
             payload["bare"]["effortLabel"], payload["bare"]["roleSource"]),
            ("unknown", "unknown", "unknown effort", "unknown"),
        )
        # A payload without role_source never guesses built-in or custom.
        self.assertEqual(payload["legacy"]["roleSourceLabel"], "")
        self.assertEqual(payload["legacy"]["modelLabel"], "GPT 5")
        self.assertEqual(payload["tip"].split("\n"), [
            "Map the render path", "Role: Explore (built-in)",
            "Models: claude-haiku-4-5, claude-sonnet-4-5", "Effort: high",
            "Tokens: 1,200", "Duration: 1m", "Work time: 40s", "Last activity: 2m ago",
        ])
        self.assertIn("Role: unknown (not reported)", payload["bareTip"])
        self.assertIn("Model: unknown", payload["bareTip"])
        self.assertIn("Duration: --", payload["bareTip"])
        html = payload["html"]
        # The role is a tag beside the title; its source is the tag's tone and tooltip.
        self.assertIn('<span class="subagentRoleTag chip role-builtin" title="Role: Explore (built-in)">Explore</span>', html)
        self.assertIn('<span class="subagentRoleTag chip role-unknown" title="No role reported">role unknown</span>', html)
        self.assertIn("mixed: Haiku 4.5, Sonnet 4.5", html)
        self.assertIn("<small>No role reported · unknown effort", html)
        # Last run is its own column for subagents and for the session.
        self.assertIn("<span>Subagent</span><span>Model</span><span>Last run</span><span>Status</span>", html)
        self.assertIn('class="subagentChildMetric subagentLastRun"', html)
        self.assertIn("<span>Last run</span>", html)
        self.assertIn("Explore / search · high effort", html)
        self.assertIn('class=subagentSummaryLine', html)
        self.assertIn("2 subagents: Explore ×1 (Haiku 4.5, Sonnet 4.5), unknown ×1 (unknown model)", html)
        self.assertIn('title="Explore\nRole: Explore (built-in)', html)
        self.assertNotIn("model unavailable", html)

    def test_session_tree_and_inspector_use_the_shared_profile_and_summary(self):
        page = Path(DASHBOARD_PAGE).read_text(encoding="utf-8")
        tree = page[page.index("function renderAgentActivity("):page.index("$('agent-activity-tree').addEventListener")]
        self.assertNotIn("subagentSummaryLine(childAgents", tree)
        self.assertIn("subagentRowTip(agent,label)", tree)
        self.assertIn("subagentRoleTagHtml(profile)", tree)
        self.assertIn("profile.effortLabel", tree)
        self.assertNotIn('id=agent-activity-summary', page)
        inspector = page[page.index("function renderSubagentInspector("):page.index("function renderSubagentRoles(")]
        self.assertIn("metric('Role source'", inspector)
        self.assertIn("profile.models.length>1?'Models':'Model'", inspector)


    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_parent_profile_reads_main_session_models_effort_and_last_run(self):
        payload = self.run_node("""
""" + self.SUBAGENT_PROFILE_HELPERS + """
eval.call(globalThis,extract('subagentParentProfile'));
process.stdout.write(JSON.stringify({
 known:subagentParentProfile({main_models:['claude-opus-4-8','claude-sonnet-4-5'],latest_model:'claude-sonnet-4-5',primary_model:'claude-haiku-4-5',model_stats:[{model:'claude-opus-4-8'},{model:'claude-haiku-4-5'}],reasoning_effort:'High',last_activity_ts:500}),
 missing:subagentParentProfile(undefined),
 latestOnly:subagentParentProfile({latest_model:'claude-opus-4-8',primary_model:'claude-haiku-4-5'}),
}));
""")
        # A subagent's model (Haiku, only in model_stats) is not a main-session model.
        self.assertEqual(payload["known"]["modelNames"], ["Opus 4.8", "Sonnet 4.5"])
        self.assertEqual(payload["known"]["modelLabel"], "Opus 4.8, Sonnet 4.5")
        self.assertEqual(payload["latestOnly"]["modelNames"], ["Opus 4.8"])
        self.assertEqual(payload["latestOnly"]["modelNames"], ["Opus 4.8"])
        self.assertEqual(payload["known"]["effortLabel"], "high effort")
        self.assertEqual(payload["known"]["lastActivity"], 500)
        self.assertEqual(
            (payload["missing"]["modelLabel"], payload["missing"]["effortLabel"], payload["missing"]["lastActivity"]),
            ("model unknown", "effort unknown", None),
        )

    def test_explorer_hides_the_inspector_until_a_subagent_is_selected(self):
        page = Path(DASHBOARD_PAGE).read_text(encoding="utf-8")
        inspector = page[page.index("function renderSubagentInspector("):page.index("function renderSubagentRoles(")]
        self.assertIn("classList.toggle('noDetail',!row)", inspector)
        self.assertIn("inspector.hidden=!row", inspector)
        self.assertNotIn("Select a child agent", page)
        self.assertIn(".subagentWorkspace.noDetail{grid-template-columns:1fr}", page.replace(".subagentWorkspace.roleView,", ""))
        group = page[page.index("function subagentGroupHtml("):page.index("function renderSubagentInspector(")]
        self.assertIn("subagentMainTag", group)
        self.assertNotIn("Spawned runs", page)

    def test_child_rows_are_tinted_and_shifted_without_a_second_line(self):
        page = Path(DASHBOARD_PAGE).read_text(encoding="utf-8")
        tree = page[page.index("function renderAgentActivity("):page.index("$('agent-activity-tree').addEventListener")]
        # Only child runs get the nested class; the main session row stays a top-level row.
        self.assertIn("agent.kind==='root'?'':' agentChildRow'", tree)
        css = (Path(__file__).resolve().parents[1] / "dashboard" / "styles" / "sessions-subagents.css").read_text(encoding="utf-8")
        rules = {}
        for line in css.splitlines():
            if "{" in line:
                rules.setdefault(line.split("{", 1)[0], line)  # first (base) rule per selector
        # Child rows draw no vertical line of their own: no pseudo-element rails and no inset edges.
        for pseudo in (".agentChildRow:before", ".agentChildRow:after", ".subagentChildRow:before", ".subagentChildRow:after"):
            self.assertNotIn(pseudo, rules)
        for selector in (".subagentChildHeader", ".subagentChildRow", ".subagentChildRow.selected",
                         ".subagentChildRow.attention", ".subagentChildRow.attention.selected"):
            self.assertNotIn("box-shadow:inset", rules[selector])
        for selector in (".agentChildRow.selected", ".agentChildRow.attention", ".agentChildRow.selected.attention"):
            self.assertIn("box-shadow:none", rules[selector])
        # The only line is the parent's: an open group carries it down its full height.
        self.assertIn("box-shadow:inset 2px 0 var(--accent)", rules[".subagentSessionGroup[open]"])
        self.assertNotIn("box-shadow", rules[".subagentSessionGroup[open]>summary"])
        # Sessions -> Subagents: header and rows shift right together, so the columns stay aligned.
        for selector, padding in ((".subagentChildHeader", "padding:6px 14px 6px 20px"), (".subagentChildRow", "padding:8px 14px 8px 20px")):
            self.assertIn("margin-left:20px", rules[selector])
            self.assertIn(padding, rules[selector])
        self.assertIn("width:calc(100% - 20px)", rules[".subagentChildRow"])
        self.assertIn("background:color-mix(in srgb,var(--panel3) 94%,var(--fg))", rules[".subagentChildRow"])
        # Secondary text reads at --dim on the lighter child shade (AA in every theme).
        self.assertIn("color:var(--dim)", rules[".subagentChildIdentity small"])
        self.assertIn("color:var(--dim)", rules[".agentChildRow .agentIdentity small"])
        # Selected and attention children change tint rather than adding an edge.
        self.assertIn("rgb(var(--signal-rgb)/.16)", rules[".subagentChildRow.selected"])
        self.assertIn("rgb(var(--orange-rgb)/.08)", rules[".subagentChildRow.attention"])
        # Session page: rows keep the parent grid; the tint starts where the shifted text begins.
        self.assertEqual(rules[".agentChildRow"], ".agentChildRow{background:linear-gradient(90deg,transparent calc(var(--agent-depth)*20px - 10px),color-mix(in srgb,var(--panel3) 94%,var(--fg)) 0)}")
        self.assertIn("padding-left:calc(var(--agent-depth)*20px)", rules[".agentIdentity"])

if __name__ == "__main__":
    unittest.main()
