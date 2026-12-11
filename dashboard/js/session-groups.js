// All sessions is the one session list. Each session row carries its subagents,
// collapsed behind a caret, and the subagent filters that used to live on
// Sessions → Subagents. Children come from two sources:
// - separate child session rows (OpenCode child sessions, Codex child threads),
//   whose cost is not in the parent row, so it adds to the group cost;
// - the agent inventory (Claude, Pi), whose children are already in the parent
//   row's cost, so they add detail but no spend.
// A spawned child whose root session is not listed stays its own row with a
// Subagent badge, and the subagent filters match it as its own child.
function isNestedChildRow(row){return Boolean(childRootId(row));}
// Per-render cache of each shown row's children, matched children, and group cost.
let sessionRowGroups=new Map();
function resetSessionRowGroups(){sessionRowGroups=new Map();}
function sessionRowGroup(s){
 const key=sessionRowKey(s);
 if(!sessionRowGroups.has(key)){
  const children=sessionGroupChildren(s),{childIds}=sessionGroupMatch(s,children);
  sessionRowGroups.set(key,{children,childIds,cost:sessionGroupCost(s,children)});
 }
 return sessionRowGroups.get(key);
}
function sessionGroupRenderKey(s){
 const group=sessionRowGroup(s),key=sessionRowKey(s);
 return [expandedSessionGroups.has(key),collapsedSessionGroups.has(key),[...group.childIds],group.children.map(c=>[c.id,c.title,c.role,c.modelLabel,c.effort,c.tokens,c.cost,c.state,c.attention,Math.floor((Date.now()/1000-c.last)/60)])];
}
// The row's headline is the group cost; the parent's own cost reads underneath
// when subagents add to it.
function sessionRowCostHtml(s,rowCost,localEstimate,unresolvedIdentity){
 const group=sessionRowGroup(s),cost=group.cost,children=group.children.length;
 const basis=rowCost?(localEstimate?'local estimate':'cost'):(unresolvedIdentity?'model unconfirmed · billing unavailable':'billing unavailable');
 if(!children||!cost.additive)return `<div class="c mono" title="${esc(`${basis} · ${f(s.turns)} execs${children?` · includes ${f(children)} ${countWord(children,'subagent')}`:''}`)}">${costValueHtml(money(s.cost)+(s.cost_approx?' est':''),rowCost)}</div>`;
 const total=cost.total==null?'--':money(cost.total)+(cost.partial?'+':'')+(s.cost_approx?' est':'');
 return `<div class="c mono" title="${esc(`Session and ${f(children)} ${countWord(children,'subagent')}${cost.partial?' · some cost unavailable, so a lower bound':''}`)}">${costValueHtml(total,cost.total!=null)}</div><div class=sessionOwnCost>${rowCost?`own ${money(s.cost)}`:'own cost unavailable'}</div>`;
}
// Runtimes whose children live inside the parent session row, not in rows of
// their own. Their inventory records are the children.
const IN_ROW_CHILD_RUNTIMES=new Set(['claude','pi']);
let sessionGroupInventoryRef=null,sessionGroupInventory=new Map(),sessionGroupInventoryByAgent=new Map();
function indexSessionGroupInventory(){
 const inventory=LATEST?.xsession?.agent_usage?.inventory;
 if(inventory===sessionGroupInventoryRef)return;
 sessionGroupInventoryRef=inventory;sessionGroupInventory=new Map();sessionGroupInventoryByAgent=new Map();
 (Array.isArray(inventory)?inventory:[]).forEach(row=>{
  const root=String(row?.root_session_id||''),runtime=String(row?.runtime||''),id=String(row?.id||'');
  if(id)sessionGroupInventoryByAgent.set(`${runtime}:${id}`,row);
  if(!root||!IN_ROW_CHILD_RUNTIMES.has(runtime))return;
  if(!sessionGroupInventory.has(root))sessionGroupInventory.set(root,[]);
  sessionGroupInventory.get(root).push(row);
 });
}
function sessionGroupInventoryMap(){indexSessionGroupInventory();return sessionGroupInventory;}
// The inventory record for a child run kept in its own row, if the bounded
// inventory still holds it.
function childAgentInventoryRecord(row){
 const id=String(row?.child_agent_id||'');
 if(!id)return null;
 indexSessionGroupInventory();
 return sessionGroupInventoryByAgent.get(`${String(row.provider||'')}:${id}`)||null;
}
// The inventory holds only the most recent child runs; past that bound, older
// sessions can show fewer subagents than they ran.
function sessionGroupInventoryTruncated(){return Boolean(LATEST?.xsession?.agent_usage?.inventory_truncated);}
function separateChildSignal(child){
 const record=childAgentInventoryRecord(child);
 const state=String(record?.activity_state||child.child_agent_state||'unknown'),attention=Array.isArray(record?.attention)&&record.attention.length>0;
 return {state,attention,issue:state==='incomplete'||attention};
}
// One shape for a child run, whichever source it came from.
function separateChildShape(child,index,parentTitle){
 const role=String(child.child_agent_role||'').trim(),label=String(child.child_agent_label||'').trim(),title=String(child.title||'').trim();
 const models=(child.models||[]).filter(Boolean),effort=String(child.reasoning_effort||'').trim();
 return {
  id:sessionRowKey(child),openKey:sessionRowKey(child),additive:true,runtime:String(child.provider||''),
  title:title&&title!==parentTitle?title:label||role||`Subagent ${index+1}`,
  role,models,modelLabel:models.length?models.map(subagentModelName).join(', '):'unknown',effort,
  tokens:metricAvailable(child,'tokens')?Number(child.tokens||0):null,
  cost:metricAvailable(child,'cost')?Number(child.cost||0):null,costApprox:Boolean(child.cost_approx),
  last:Number(child.last_activity_ts||child.mtime)||0,...separateChildSignal(child),depth:Number(child.child_depth)||1,
 };
}
function sessionGroupChildren(s){
 const parentTitle=String(s?.title||'').trim();
 const separate=childAgentsFor(s);
 if(separate.length)return separate.map((child,index)=>separateChildShape(child,index,parentTitle));
 const rootId=String(s?.id||''),inventory=sessionGroupInventoryMap().get(rootId)||[];
 return inventory.map((row,index)=>{
  const profile=subagentProfile(row),run=subagentRunMetrics(row),task=subagentTaskText(row.root_session_id,row.id),label=String(row.label||'').trim(),role=profile.role==='unknown'?'':profile.role;
  const state=String(row.activity_state||'unknown'),attention=Array.isArray(row.attention)&&row.attention.length>0;
  return {
   id:String(row.id||''),openKey:sessionRowKey(s),additive:false,agentId:String(row.id||''),runtime:String(row.runtime||''),
   title:String(task?.title||'').trim()||label||role||`Subagent ${index+1}`,
   role,models:profile.models,modelLabel:profile.modelLabel,effort:profile.effort==='unknown'?'':profile.effort,
   tokens:run.tokens,cost:run.cost,costApprox:false,last:Number(row.last_activity_at)||0,
   state,issue:state==='incomplete'||attention,attention,depth:Number(row.depth)||1,
  };
 }).sort((a,b)=>(b.cost??-1)-(a.cost??-1)||b.last-a.last);
}
// Group cost: the parent's own cost plus children kept in separate rows. Claude
// children are already inside the parent's cost and add nothing.
function sessionGroupCost(s,children){
 const own=metricAvailable(s,'cost')?Number(s.cost||0):null,childCovered=children.filter(child=>child.cost!=null);
 const childCost=childCovered.reduce((sum,child)=>sum+child.cost,0),added=children.filter(child=>child.additive&&child.cost!=null).reduce((sum,child)=>sum+child.cost,0);
 return {own,childCost,childCovered:childCovered.length,total:own==null&&!added?null:(own||0)+added,partial:own==null||childCovered.length<children.length,additive:children.some(child=>child.additive)};
}
function sessionChildMatches(child,filter=globalSubagentFilter){
 if(filter.role&&child.role!==filter.role)return false;
 if(filter.model&&!child.models.includes(filter.model))return false;
 if(filter.signal==='issue'&&!child.issue)return false;
 if(filter.signal==='incomplete'&&child.state!=='incomplete')return false;
 if(filter.signal==='attention'&&!child.attention)return false;
 return true;
}
// Does a session row pass the subagent filters, and which children matched?
function sessionGroupMatch(s,children,filter=globalSubagentFilter){
 // A spawned child listed on its own row is matched as its own child.
 const self=s?.subagent&&!children.length,runs=self?[separateChildShape(s,0,'')]:children;
 if(filter.presence==='with'&&!runs.length)return {match:false,childIds:new Set()};
 if(filter.presence==='without'&&runs.length)return {match:false,childIds:new Set()};
 if(filter.branch&&String(s.branch||'')!==filter.branch)return {match:false,childIds:new Set()};
 const childFilter=Boolean(filter.role||filter.signal),modelOnParent=filter.model&&(s.models||[]).includes(filter.model);
 const matchedRuns=childFilter||filter.model?runs.filter(child=>sessionChildMatches(child,filter)):[];
 if(self)return {match:!(childFilter||filter.model)||matchedRuns.length>0||Boolean(modelOnParent&&!childFilter),childIds:new Set()};
 const childIds=new Set(matchedRuns.map(child=>child.id));
 if(childFilter&&!childIds.size)return {match:false,childIds};
 if(filter.model&&!modelOnParent&&!childIds.size)return {match:false,childIds};
 return {match:true,childIds};
}
function sessionGroupOptions(rows){
 const roles=new Set(),models=new Set(),branches=new Set();
 (rows||[]).forEach(row=>{
  if(isNestedChildRow(row))return;
  (row.models||[]).forEach(model=>model&&models.add(model));
  if(row.branch)branches.add(String(row.branch));
  (row.subagent&&!childAgentsFor(row).length?[separateChildShape(row,0,'')]:sessionGroupChildren(row)).forEach(child=>{if(child.role)roles.add(child.role);child.models.forEach(model=>model&&models.add(model));});
 });
 const sorted=set=>[...set].sort((a,b)=>a.localeCompare(b,undefined,{sensitivity:'base'}));
 return {roles:sorted(roles),models:sorted(models),branches:sorted(branches)};
}
function paintGlobalSubagentFilters(rows){
 const options=sessionGroupOptions(rows),labels={role:'All roles',model:'All models',branch:'All branches'},lists={role:options.roles,model:options.models,branch:options.branches};
 ['role','model','branch'].forEach(key=>{
  const values=lists[key]||[],current=globalSubagentFilter[key];
  const list=current&&!values.includes(current)?[current,...values]:values;
  setLogSelectOptions($(GLOBAL_SUBAGENT_FILTER_IDS[key]),`<option value="">${labels[key]}</option>`+list.map(value=>`<option value="${esc(value)}">${esc(key==='model'?subagentModelName(value):value)}</option>`).join(''),current);
 });
 ['presence','signal'].forEach(key=>{const element=$(GLOBAL_SUBAGENT_FILTER_IDS[key]);if(element.value!==globalSubagentFilter[key])element.value=globalSubagentFilter[key];});
 const count=Object.values(globalSubagentFilter).filter(Boolean).length;
 setLogText($('g-more-count'),count?`(${count})`:'');
 if($('g-advanced').hidden===globalMoreOpen)$('g-advanced').hidden=!globalMoreOpen;
 setLogAttribute($('g-more'),'aria-expanded',String(globalMoreOpen));
}
function globalSubagentFilterChips(){
 const labels={presence:{with:'With subagents',without:'Without subagents'},signal:{issue:'Subagent issues',incomplete:'Incomplete subagents',attention:'Cost or retry signal'}};
 return Object.entries(globalSubagentFilter).filter(([,value])=>value).map(([key,value])=>[
  `sub-${key}`,
  labels[key]?.[value]||`${{role:'Role',model:'Model',branch:'Branch'}[key]}: ${key==='model'?subagentModelName(value):value}`,
 ]);
}
const SESSION_CHILD_LIMIT=12;
// The caret line under a session title and, when open, one line per child.
function sessionGroupHtml(s,children,matchIds){
 if(!children.length)return '';
 const key=sessionRowKey(s),filtered=matchIds&&matchIds.size>0,open=expandedSessionGroups.has(key)||(filtered&&!collapsedSessionGroups.has(key));
 const cost=sessionGroupCost(s,children),last=Math.max(0,...children.map(child=>child.last));
 // Only a cost or retry signal is flagged. Activity state stays in the Signal
 // filter and the row tooltip: many finished Claude runs read incomplete.
 const signals=children.filter(child=>child.attention).length;
 const summary=[
  `${f(children.length)} ${countWord(children.length,'subagent')}`,
  cost.childCovered?`${money(cost.childCost)}${cost.childCovered<children.length?'+':''}`:'cost unavailable',
  last?`last run ${subagentAgoLabel(last)}`:'',
 ].filter(Boolean).join(' · ');
 const head=`<button class=sessionGroupToggle type=button data-session-group="${esc(key)}" aria-expanded="${open}"><svg viewBox="0 0 16 16" aria-hidden=true><path d="M6 3.5l4.5 4.5L6 12.5"/></svg><span>${esc(summary)}</span>${signals?`<span class="chip tone-warn">${f(signals)} cost or retry ${countWord(signals,'signal')}</span>`:''}</button>`;
 if(!open)return `<div class=sessionGroup>${head}</div>`;
 // Claude task titles load only for an opened group, through the action-token endpoint.
 const agentIds=new Set(children.filter(child=>child.agentId).map(child=>child.agentId));
 if(agentIds.size)ensureSubagentTaskTexts(new Map([[String(s.id||''),agentIds]]),()=>{forceAllSessionRowRefresh=true;if(LATEST&&sessionScope==='all')renderAllSessions(LATEST.xsession);});
 // Long groups stay bounded: matching children first, then the rest up to the cap.
 const ordered=filtered?[...children.filter(child=>matchIds.has(child.id)),...children.filter(child=>!matchIds.has(child.id))]:children;
 const shown=ordered.slice(0,SESSION_CHILD_LIMIT),hidden=ordered.length-shown.length;
 const rows=shown.map(child=>{
  const matched=filtered&&matchIds.has(child.id),dim=filtered&&!matched;
  // A measured $0 is a free-tier price, not missing billing; only unknown cost reads --.
  const costHtml=child.cost==null?'<span class=sessionChildMuted title="Cost unavailable">--</span>':child.cost===0?`<span title="Measured free-tier price">${money(0)}</span>`:costValueHtml(money(child.cost)+(child.costApprox?' est':''),true);
  const signal=child.attention?'<span class=sessionChildSignal aria-hidden=true></span>':'';
  const model=[child.modelLabel,child.effort].filter(Boolean).join(' · ');
  const tip=[child.title,child.role,child.state&&child.state!=='unknown'?child.state:'',child.attention?'cost or retry signal':''].filter(Boolean).join(' · ');
  const openLabel=`Open ${child.title}${child.role&&child.role!==child.title?`, ${child.role}`:''}${child.attention?', cost or retry signal':''}`;
  const open=`data-open-session="${esc(child.openKey)}"${child.agentId?` data-open-agent="${esc(child.agentId)}"`:''}`;
  // The role opens the Subagents page on that role; the rest of the row opens the run.
  const roleLink=child.role?`<button class=sessionChildRoleLink type=button data-subagent-role-link="${esc(child.role)}" data-subagent-role-runtime="${esc(child.runtime)}" aria-label="Show ${esc(child.role)} on the Subagents page" title="Show ${esc(child.role)} on the Subagents page">${esc(child.role)}</button>`:'';
  return `<div class="sessionChild${matched?' matched':''}${dim?' dimmed':''}" ${open} title="${esc(tip)}"><span class=sessionChildName>${signal}<button class="sessionChildOpen sessionChildTitle" type=button ${open} aria-label="${esc(openLabel)}">${esc(child.title)}</button></span><span class=sessionChildCell>${child.role&&child.role!==child.title?roleLink:''}</span><span class=sessionChildCell>${esc(model||'--')}</span><span class="sessionChildCell mono">${child.tokens==null?'--':compactNumber(child.tokens)}</span><span class="sessionChildCell mono">${child.last?esc(subagentAgoLabel(child.last)):'--'}</span><span class="sessionChildCost mono">${costHtml}</span></div>`;
 }).join('');
 const more=hidden>0?`<button class=sessionChildMore type=button data-open-session="${esc(key)}">${f(hidden)} more ${countWord(hidden,'subagent')} · open the session to see all</button>`:'';
 return `<div class="sessionGroup open">${head}<div class=sessionChildren role=group aria-label="Subagents"><div class=sessionChildHeader aria-hidden=true><span>Subagent</span><span>Role</span><span>Model</span><span>Tokens</span><span>Last run</span><span>Cost</span></div>${rows}${more}</div></div>`;
}
// A subagent's role opens the Subagents page on that role: the Roles page has no
// role filter, so the role goes into its "Find a role" search, with the app set
// and all history shown so older runs of the role count.
function openSubagentRolePage(role,runtime){
 subagentFilters={...subagentFilterDefaults,query:String(role||''),runtime:String(runtime||''),window:'all'};
 Object.keys(subagentFilterDefaults).forEach(persistSubagentFilter);
 resetSubagentResultView();
 location.hash='#subagents';
}
function openAllSessionsFiltered(filters={}){
 clearGlobalSubagentFilters();
 Object.entries(filters).forEach(([key,value])=>{if(key in GLOBAL_SUBAGENT_FILTERS)setGlobalSubagentFilter(key,value);});
 // The Roles page counts every run, so the list drops search, project, and
 // time narrowing that would hide some of them.
 globalSearch='';globalProject='';globalTime='all';
 ['tm_global_search','tm_global_project'].forEach(key=>localStorage.removeItem(key));localStorage.setItem('tm_global_time','all');
 $('g-search').value='';$('g-project').value='';$('g-time').value='all';
 if('app' in filters){globalApp=String(filters.app||'');if(globalApp)localStorage.setItem('tm_global_app',globalApp);else localStorage.removeItem('tm_global_app');$('g-app').value=globalApp;}
 globalMoreOpen=globalSubagentFilterActive();
 openSessionScope('all');
}
$('g-more').onclick=()=>{
 globalMoreOpen=!globalMoreOpen;
 $('g-advanced').hidden=!globalMoreOpen;
 $('g-more').setAttribute('aria-expanded',String(globalMoreOpen));
 if(globalMoreOpen)requestAnimationFrame(()=>$('g-advanced').querySelector('select')?.focus());
};
Object.entries(GLOBAL_SUBAGENT_FILTER_IDS).forEach(([key,id])=>$(id).addEventListener('change',event=>{
 setGlobalSubagentFilter(key,event.target.value);
 paintGlobalFilters();
 if(LATEST)renderAllSessions(LATEST.xsession);
}));
