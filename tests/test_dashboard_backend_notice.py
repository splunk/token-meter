import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HARNESS = r"""
const fs=require('fs'),root=process.argv[1];
const live=fs.readFileSync(root+'/dashboard/js/live.js','utf8');
const part=(s,a,b)=>{const i=s.indexOf(a);if(i<0)throw Error('missing '+a);const j=s.indexOf(b,i);if(j<0)throw Error('missing '+b);return s.slice(i,j);};
let clock=0;let pendingTimers=[];function setTimeout(fn,ms){pendingTimers.push({fn,ms});return pendingTimers.length;}function clearTimeout(){}
async function flushTimers(){await new Promise(r=>process.nextTick(r));for(const t of pendingTimers.splice(0))t.fn();await new Promise(r=>setImmediate(r));}const realNow=Date.now;Date.now=()=>clock;
const nodes={};
function $(id){return nodes[id]||(nodes[id]={id,hidden:true,disabled:false,textContent:''});}
Object.defineProperty(globalThis,'navigator',{value:{platform:'MacIntel'},writable:true,configurable:true});
var softwareUpdateTarget='',SOFTWARE_UPDATE=null,toasts=[],posts=[],healthUp=true,stateReady=true,restartSupported=true,postFails=false,statusRefreshes=0;
function showAppToast(t){toasts.push(t);}
var healthHangs=false;
async function fetch(url){if(url!=='/health')throw Error('unexpected '+url);if(healthHangs)return new Promise(()=>{});if(!healthUp)throw new TypeError('Failed to fetch');return {status:200,json:async()=>({ok:true,state_ready:stateReady})};}
async function refreshSoftwareUpdateStatus(){statusRefreshes++;SOFTWARE_UPDATE={actions:{token:'t',restart:restartSupported}};}
async function postSoftwareUpdate(path){posts.push(path);if(postFails)throw Error('refused');return {ok:true};}
eval(part(live,'// A server that stops answering','async function refreshLiveState(').replace(/^const /gm,'var ').replace(/^let /gm,'var '));
const view=()=>({hidden:$('backend-notice').hidden,title:$('backend-notice-title').textContent,body:$('backend-notice-body').textContent,button:!$('backend-restart').hidden});
async function fail(at,started){clock=at;await noteLiveStateFailure(started);}
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class DashboardBackendNoticeTests(unittest.TestCase):
    def run_js(self, body):
        result = subprocess.run(
            ["node", "-e", HARNESS + "(async()=>{" + body + "})().catch(e=>{console.error(e);process.exit(1);});",
             str(ROOT)], text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_short_outage_shows_nothing(self):
        out = self.run_js("await fail(1000);await fail(5000);noteLiveStateOk();await fail(9000);"
                          "console.log(JSON.stringify(view()));")
        self.assertTrue(out["hidden"])

    def test_reachable_supervised_server_offers_restart_then_recovers(self):
        out = self.run_js(
            "await fail(1000);await fail(9500);const before=view();"
            "await $('backend-restart').onclick();const restarting=view();"
            "noteLiveStateOk();"
            "console.log(JSON.stringify({before,restarting,after:view(),posts,toasts}));")
        self.assertFalse(out["before"]["hidden"])
        self.assertTrue(out["before"]["button"])
        self.assertEqual(out["before"]["title"], "Token Meter stopped loading live data")
        self.assertEqual(out["posts"], ["/server/restart"])
        self.assertEqual(out["restarting"]["title"], "Restarting Token Meter server…")
        self.assertFalse(out["restarting"]["button"])
        self.assertTrue(out["after"]["hidden"])
        self.assertEqual(out["toasts"][0]["title"], "Token Meter server restarted")

    def test_unreachable_server_points_to_menu_bar(self):
        out = self.run_js("healthUp=false;await fail(1000);await fail(9000);console.log(JSON.stringify(view()));")
        self.assertFalse(out["hidden"])
        self.assertFalse(out["button"])
        self.assertEqual(out["title"], "Token Meter server is not responding")
        self.assertIn("choose Restart server", out["body"])

    def test_unsupervised_server_hides_the_restart_button(self):
        out = self.run_js("restartSupported=false;await fail(1000);await fail(9000);console.log(JSON.stringify(view()));")
        self.assertFalse(out["hidden"])
        self.assertFalse(out["button"])

    def test_restart_that_never_returns_says_so(self):
        out = self.run_js(
            "await fail(1000);await fail(9000);await $('backend-restart').onclick();"
            "healthUp=false;await fail(9000+46000);console.log(JSON.stringify(view()));")
        self.assertEqual(out["title"], "Token Meter server did not come back")
        self.assertFalse(out["button"])

    def test_refused_restart_keeps_the_button(self):
        out = self.run_js(
            "postFails=true;await fail(1000);await fail(9000);await $('backend-restart').onclick();"
            "console.log(JSON.stringify({view:view(),disabled:$('backend-restart').disabled,toasts}));")
        self.assertTrue(out["view"]["button"])
        self.assertFalse(out["disabled"])
        self.assertEqual(out["toasts"][0]["title"], "Restart did not start")

    def test_a_cold_start_never_offers_restart(self):
        out = self.run_js("stateReady=false;await fail(1000);await fail(30000);console.log(JSON.stringify(view()));")
        self.assertFalse(out["hidden"])
        self.assertFalse(out["button"])
        self.assertEqual(out["title"], "Token Meter is still starting")

    def test_one_timed_out_poll_of_a_hung_server_raises_the_notice(self):
        out = self.run_js("await fail(21000,1000);console.log(JSON.stringify(view()));")
        self.assertFalse(out["hidden"])
        self.assertTrue(out["button"])

    def test_recovery_after_restart_fetches_the_new_action_token(self):
        out = self.run_js(
            "await fail(1000);await fail(9000);await $('backend-restart').onclick();const before=statusRefreshes;"
            "noteLiveStateOk();console.log(JSON.stringify({delta:statusRefreshes-before}));")
        self.assertEqual(out["delta"], 1)

    def test_a_frozen_server_still_raises_the_notice(self):
        out = self.run_js("healthHangs=true;await fail(1000);const probe=fail(21000,1000);await flushTimers();await probe;"
                          "console.log(JSON.stringify(view()));")
        self.assertFalse(out["hidden"])
        self.assertFalse(out["button"])
        self.assertEqual(out["title"], "Token Meter server is not responding")

    def test_linux_copy_names_the_systemd_unit(self):
        out = self.run_js("navigator.platform='Linux x86_64';healthUp=false;await fail(1000);await fail(9000);"
                          "console.log(JSON.stringify(view()));")
        self.assertIn("systemctl --user restart token-meter-server.service", out["body"])

    def test_software_update_restart_does_not_raise_the_notice(self):
        out = self.run_js("softwareUpdateTarget='abc';await fail(1000);await fail(20000);"
                          "console.log(JSON.stringify(view()));")
        self.assertTrue(out["hidden"])


class DashboardBackendNoticeSourceTests(unittest.TestCase):
    def test_notice_markup_and_state_poll_wiring(self):
        markup = (ROOT / "dashboard/markup/settings.html").read_text()
        live = (ROOT / "dashboard/js/live.js").read_text()
        self.assertIn("id=backend-notice role=alert hidden", markup)
        self.assertIn("id=backend-restart type=button hidden", markup)
        refresh = live[live.index("async function refreshLiveState("):]
        self.assertIn("noteLiveStateOk();", refresh)
        self.assertIn("noteLiveStateFailure(startedAt);", refresh)
        self.assertIn("fetchLiveJson('/state',LIVE_XSESSION.state,'State',LIVE_STATE_TIMEOUT_MS)", refresh)
        self.assertIn("signal:abort?.signal", live)


if __name__ == "__main__":
    unittest.main()
