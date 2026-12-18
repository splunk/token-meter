
function selectSession(id,{updateUrl=true,replace=false,show=true,returnScope=sessionScope}={}){
 id=String(id||'').trim();
 if(!id)return Promise.resolve();
 sessionReturnScope=normalizeSessionScope(returnScope);
 if(updateUrl&&history.pushState)history[replace?'replaceState':'pushState']({sessionScope:sessionReturnScope,sessionListBack:!replace&&sessionListBackAvailable(sessionReturnScope)},'',sessionRoute(id));
 sessionRequest++;
 pinned=id;
 if(show)applyHashRoute();
 return refreshSelectedSession({show,notifyOnError:true});
}
function adoptXsession(holder,state){
 if(state?.xsession_unchanged){
  if(holder.snapshot&&state.xsession_revision===holder.revision){state.xsession=holder.snapshot;return state;}
  holder.snapshot=null;holder.revision='';
  return null;
 }
 holder.snapshot=state?.xsession||null;
 holder.revision=holder.snapshot?String(state?.xsession_revision||''):'';
 return state;
}
async function fetchLiveJson(url,holder,label,timeoutMs=0){
 for(let attempt=0;attempt<2;attempt++){
  // A hung server never settles a fetch; abort so the caller sees a failure.
  const abort=timeoutMs&&typeof AbortController==='function'?new AbortController():null;
  const timer=abort?setTimeout(()=>abort.abort(),timeoutMs):0;
  let response;
  try{response=await fetch(url+(url.includes('?')?'&':'?')+'xsession='+encodeURIComponent(holder.revision),{cache:'no-store',signal:abort?.signal});}
  finally{if(timer)clearTimeout(timer);}
  // Signed out (token rotated elsewhere, or the session cookie expired): reload to show the locked page.
  if(response.status===401){location.reload();return new Promise(()=>{});}
  if(!response.ok)throw new Error(`${label} request failed (${response.status}).`);
  const state=adoptXsession(holder,await response.json());
  if(state)return state;
 }
 throw new Error(`${label} request failed.`);
}
async function refreshSelectedSession({show=true,notifyOnError=false}={}){
 const id=pinned,request=sessionRequest;
 if(!id||selectedPollId===id)return null;
 selectedPollId=id;
 try{
  const state=await fetchLiveJson('/session?id='+encodeURIComponent(id)+'&live=1',LIVE_XSESSION.session,'Session');
  if(request!==sessionRequest||pinned!==id)return null;
  if(!state||!stateSessionId(state))throw new Error('Session was not found.');
  CURRENT=state;
  if(show&&currentPanel!=='sessions'&&$('view-session').classList.contains('on')){
   applyHashRoute();
   renderSession(state);
  }
  return state;
 }catch(error){
  if(request!==sessionRequest||pinned!==id)return null;
  if(notifyOnError){
   pinned=null;
   CURRENT=LATEST;
   if(routedSessionId()===id&&history.replaceState)history.replaceState(null,'',`/#${sessionScopeRoute(sessionReturnScope)}`);
   if(show)applyHashRoute();
   showAppToast({title:'Session could not be opened',body:error.message||String(error),kind:'warn',sticky:true});
  }
  return null;
 }finally{
  if(selectedPollId===id)selectedPollId='';
 }
}
function openCurrentSessions({replace=false}={}){
 return openSessionScope('current',{replace});
}
function followLatestSession({updateUrl=true,replace=false,show=true,preservePanel=false}={}){
 sessionRequest++; pinned=null; CURRENT=LATEST;sessionReturnScope='current';
 if(updateUrl&&history.pushState){
  const panel=preservePanel&&PANEL_KEYS.includes(sessionPanel)?sessionPanel:'summary';
  history[replace?'replaceState':'pushState'](null,'',`/#${panel}`);
 }
 if(show){
  applyHashRoute();
  if(LATEST)renderSession(LATEST);
 }
 return LATEST;
}
function goToLatestSession(){followLatestSession();}

let statePollBusy=false;
const LIVE_STATE_POLL_MS=1000;
const SELECTED_SESSION_POLL_MS=2000;
const LOW_POWER_STATE_POLL_MS=5000;
const LOW_POWER_SELECTED_SESSION_POLL_MS=6000;
const HIDDEN_STATE_POLL_MS=60000;
const AMBIENT_BLUR_PAUSE_MS=30000;
const LIVE_POLLS={state:()=>refreshLiveState(),session:()=>refreshSelectedSession({show:true})};
const livePollTimers={state:0,session:0};
function livePollDelay(kind){
 if(kind==='state'&&document.hidden)return HIDDEN_STATE_POLL_MS;
 if(kind==='state')return lowPowerActive?LOW_POWER_STATE_POLL_MS:LIVE_STATE_POLL_MS;
 return lowPowerActive?LOW_POWER_SELECTED_SESSION_POLL_MS:SELECTED_SESSION_POLL_MS;
}
// A hidden tab stops the selected-session poll and checks state once a minute, which keeps
// browser budget alerts arriving; showing it again refreshes at once and restarts the timers.
function scheduleLivePoll(kind){
 clearTimeout(livePollTimers[kind]);livePollTimers[kind]=0;
 if(document.hidden&&kind!=='state')return;
 livePollTimers[kind]=setTimeout(()=>{livePollTimers[kind]=0;LIVE_POLLS[kind]();scheduleLivePoll(kind);},livePollDelay(kind));
}
function restartLivePolls(){scheduleLivePoll('state');scheduleLivePoll('session');}
function syncAmbientMotion(){
 const root=document.documentElement;
 root.classList.toggle('lowPower',lowPowerActive);
 root.classList.toggle('ambientPaused',ambientMotionStopped()||themeMotionField);
 syncActivePageSignalEffects();
 syncAmbientClock();
}
function applyPowerState(power){
 LOW_POWER=power&&typeof power==='object'?power:null;
 renderPowerSettings(LOW_POWER);
 const active=LOW_POWER?.active===true;
 if(active===lowPowerActive)return;
 lowPowerActive=active;
 syncAmbientMotion();
 restartLivePolls();
}
// Ambient motion pauses once the window has been in the background for a while; focus resumes it.
let ambientBlurTimer=0;
function pauseAmbientMotionSoon(){
 clearTimeout(ambientBlurTimer);
 ambientBlurTimer=setTimeout(()=>{ambientMotionIdle=true;syncAmbientMotion();},AMBIENT_BLUR_PAUSE_MS);
}
function resumeAmbientMotion(){
 clearTimeout(ambientBlurTimer);ambientBlurTimer=0;
 if(ambientMotionIdle){ambientMotionIdle=false;syncAmbientMotion();}
}
// Deep links into Settings: a card can still be hidden (Work insights wait for the server to say they are
// supported) or move down as cards above it fill in, so the scroll waits for it and settles once.
function scrollToSettingsCard(id){
 pendingSettingsScroll={id,since:Date.now(),until:Date.now()+60000,top:null,stable:0,timer:0};
 requestAnimationFrame(trySettingsScroll);
}
function trySettingsScroll(){
 const pending=pendingSettingsScroll;
 if(!pending)return;
 pending.timer=0;
 if(Date.now()>pending.until||!$('view-settings').classList.contains('on')){pendingSettingsScroll=null;return;}
 const card=$(pending.id);
 if(!card||card.hidden||!card.getClientRects().length)return; // shown later: applyWorkSupport retries
 const top=card.getBoundingClientRect().top;
 if(pending.top!==null&&Math.abs(top-pending.top)<4){
  if(++pending.stable>=2){pendingSettingsScroll=null;return;} // still for two checks in a row: settled
 }else{
  pending.stable=0;card.scrollIntoView({block:'start'});
 }
 pending.top=card.getBoundingClientRect().top;
 pending.timer=setTimeout(trySettingsScroll,600);
}
// The reader takes over once they scroll or click themselves; the keypress or click that opened the link doesn't count.
const SETTINGS_SCROLL_KEYS=['ArrowUp','ArrowDown','PageUp','PageDown','Home','End',' '];
['wheel','touchstart','mousedown','keydown'].forEach(type=>window.addEventListener(type,event=>{
 const pending=pendingSettingsScroll;
 if(!pending||Date.now()-pending.since<300)return;
 if(type==='keydown'&&!SETTINGS_SCROLL_KEYS.includes(event.key))return;
 clearTimeout(pending.timer);pendingSettingsScroll=null;
},{passive:true}));
function applyWorkSupport(supported){
 if(typeof supported!=='boolean'||supported===workSupported)return;
 workSupported=supported;
 $('tab-work').hidden=!supported;$('work-insights-settings').hidden=!supported;$('d-type-card').hidden=!supported;
 if(supported&&pendingSettingsScroll&&!pendingSettingsScroll.timer)requestAnimationFrame(trySettingsScroll);
 if(!supported&&/^#?(work|sessions-all\?work=)/.test(location.hash.replace(/^#/,'')))location.hash='sessions';
}
function applyLiveState(state){
 RUNTIME_CATALOG=state?.runtime_catalog||RUNTIME_CATALOG;
 defaultSessionBudget=Number(state?.xsession?.budgets?.default_session_budget||10);
 adoptFreshDiscounts(state);LATEST=state;
 applyWorkSupport(state?.work_insights_supported);
 renderMenubarSettings(state?.menubar_settings);
 applyPowerState(state?.power);
 renderCurrentSessions(LATEST);
 const sessionSurfaceActive=$('view-session').classList.contains('on');
 if(!pinned&&sessionSurfaceActive&&currentPanel!=='sessions')renderSession(LATEST);
 if(sessionSurfaceActive&&currentPanel==='sessions'&&sessionScope==='all'){
  const inventoryStale=!allSessionInventory||allSessionInventoryAt!==Number(LATEST.xsession?.generated_at||0);
  if(inventoryStale)loadAllSessions();
  else renderAllSessions(LATEST.xsession);
 }
 if(sessionSurfaceActive&&currentPanel==='sessions'&&sessionScope==='branches'){
  const inventoryStale=!allSessionInventory||allSessionInventoryAt!==Number(LATEST.xsession?.generated_at||0);
  if(inventoryStale)loadAllSessions();
 }
 if(sessionSurfaceActive&&currentPanel==='sessions'&&sessionScope==='current'&&branchUiReady)ensureBranchInventory(LATEST.xsession?.current_sessions);
 if(sessionSurfaceActive&&currentPanel==='sessions'&&sessionScope==='compare'&&compareIds.length&&!compareLoading&&Date.now()-compareLoadedAt>15000)loadComparison({force:true});
 if($('view-subagents').classList.contains('on')){
  const inventoryStale=!allSessionInventory||allSessionInventoryAt!==Number(LATEST.xsession?.generated_at||0);
  renderSubagentExplorer(LATEST.xsession?.agent_usage);
  if(inventoryStale)loadAllSessions();
 }
	 if($('view-models').classList.contains('on'))renderActiveModelStats();
	 if($('view-daily').classList.contains('on'))renderSpendView(LATEST.xsession);
 if($('view-capabilities').classList.contains('on'))renderCapabilities(LATEST.xsession?.capabilities);
	 if($('view-efficiency').classList.contains('on'))renderActiveEfficiency();
	 if(['view-daily','view-efficiency','view-git','view-work'].some(id=>$(id).classList.contains('on'))&&Date.now()-goalsLoadedAt>30000)loadGoals(true);
	 if($('view-git').classList.contains('on')&&!deliveryLoading&&Date.now()-deliveryLastLoadedAt>60000)loadDelivery();
	 if($('view-work').classList.contains('on')&&!workLoading&&Date.now()-workLastLoadedAt>15000)loadWork();
	 if($('view-settings').classList.contains('on'))renderSettings(LATEST.xsession);
 if($('view-learn').classList.contains('on'))renderLearn(LATEST);
 if($('welcome-dialog').open)renderWelcome(LATEST);
 maybeAutoShowWelcome();
}
// A server that stops answering /state used to leave every view blank with
// no explanation. After a short grace period, say so and offer a restart.
const BACKEND_DOWN_AFTER_MS=8000,BACKEND_RESTART_WAIT_MS=45000,LIVE_STATE_TIMEOUT_MS=20000;
let backendFailingSince=0,backendCheckBusy=false,backendRestartAt=0,backendReachable=false,backendWarming=false;
const BACKEND_PROBE_TIMEOUT_MS=5000;
// A frozen server leaves every request pending; never wait on it longer than this.
function withinBackendProbe(promise){
 let timer=0;
 return Promise.race([promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error('Token Meter did not answer.')),BACKEND_PROBE_TIMEOUT_MS);})]).finally(()=>clearTimeout(timer));
}
function backendUpdateInProgress(){return Boolean(softwareUpdateTarget||SOFTWARE_UPDATE?.updating);}
function renderBackendNotice(){
 const notice=$('backend-notice'),button=$('backend-restart');
 const restarting=backendRestartAt&&Date.now()-backendRestartAt<BACKEND_RESTART_WAIT_MS;
 const canRestart=backendReachable&&!backendWarming&&SOFTWARE_UPDATE?.actions?.restart===true&&!backendRestartAt;
 const platform=navigator.platform||'';
 const menubarHint=/Mac/.test(platform)
  ?'Open the Token Meter menu in the menu bar and choose Restart server, or run ./scripts/install from your Token Meter folder.'
  :/Linux/.test(platform)
  ?'Run systemctl --user restart token-meter-server.service, or run the installer again from your Token Meter folder.'
  :'Run the Token Meter installer again from your Token Meter folder to restart it.';
 let title,body;
 if(backendWarming&&!backendRestartAt){title='Token Meter is still starting';body='It is reading your agent history. Live data appears when it finishes.';}
 else if(restarting){title='Restarting Token Meter server…';body='The dashboard reconnects on its own when the server is back.';}
 else if(backendRestartAt){title='Token Meter server did not come back';body=menubarHint;}
 else if(backendReachable){title='Token Meter stopped loading live data';body=canRestart?'The server is running but not returning data. Restarting it usually fixes this.':menubarHint;}
 else{title='Token Meter server is not responding';body=menubarHint;}
 $('backend-notice-title').textContent=title;
 $('backend-notice-body').textContent=body;
 button.hidden=!canRestart;button.disabled=false;
 notice.hidden=false;
}
function noteLiveStateOk(){
 backendFailingSince=0;
 if($('backend-notice').hidden)return;
 $('backend-notice').hidden=true;
 if(backendRestartAt){
  showAppToast({title:'Token Meter server restarted',body:'Live data is loading again.',kind:'good'});
  // The new server process issues a new action token for update and settings controls.
  refreshSoftwareUpdateStatus();
 }
 backendRestartAt=0;
}
async function noteLiveStateFailure(startedAt=Date.now()){
 const now=Date.now();
 // Date the outage from when the failed request began, so one timed-out poll counts in full.
 if(!backendFailingSince)backendFailingSince=Math.min(startedAt,now);
 if(now-backendFailingSince<BACKEND_DOWN_AFTER_MS||backendCheckBusy||backendUpdateInProgress())return;
 backendCheckBusy=true;
 try{
  let reachable=false,warming=false;
  try{
   const response=await withinBackendProbe(fetch('/health',{cache:'no-store'}));
   reachable=response.status>0;
   // Before its first state is built, a slow /state is a cold start, not a stuck server.
   try{warming=(await withinBackendProbe(response.json()))?.state_ready===false;}catch(error){}
  }catch(error){}
  // A running server reports whether its service manager can relaunch it.
  if(reachable)await withinBackendProbe(refreshSoftwareUpdateStatus()).catch(()=>{});
  backendReachable=reachable;backendWarming=reachable&&warming;
  if(!backendUpdateInProgress()&&backendFailingSince)renderBackendNotice();
 }finally{backendCheckBusy=false;}
}
$('backend-restart').onclick=async()=>{
 const button=$('backend-restart');
 button.disabled=true;button.textContent='Restarting…';
 try{
  await postSoftwareUpdate('/server/restart');
  backendRestartAt=Date.now();
  renderBackendNotice();
 }catch(error){
  showAppToast({title:'Restart did not start',body:error.message||String(error),kind:'warn',sticky:true});
  button.disabled=false;
 }finally{button.textContent='Restart server';}
};
async function refreshLiveState(){
 if(statePollBusy)return;
 statePollBusy=true;
 const startedAt=Date.now();
 try{
  applyLiveState(await fetchLiveJson('/state',LIVE_XSESSION.state,'State',LIVE_STATE_TIMEOUT_MS));
  noteLiveStateOk();
 }catch(error){
  noteLiveStateFailure(startedAt);
  if($('view-capabilities').classList.contains('on')){
   if(capabilityLastGoodAt)setCapabilityAvailability('stale');
   else setCapabilityAvailability('unavailable');
  }
 }
 finally{statePollBusy=false;}
}
restartLivePolls();
setInterval(()=>{if(!document.hidden)refreshSoftwareUpdateStatus();},60000);
setInterval(()=>{if(!document.hidden)tickCacheRings();},1000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){backendFailingSince=0;refreshLiveState();refreshSelectedSession({show:true});tickCacheRings();}restartLivePolls();});
window.addEventListener('blur',pauseAmbientMotionSoon);
window.addEventListener('focus',resumeAmbientMotion);
if(!document.hasFocus())pauseAmbientMotionSoon();
readThemeMotion();
syncAmbientMotion();
refreshLiveState();
refreshSoftwareUpdateStatus();
