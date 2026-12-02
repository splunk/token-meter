"""Per-user authentication on the loopback server and Work insights endpoint ownership.

Loopback is shared by every local account. These tests replay the S&TO report's
steps: another account must not read the action token, read dashboard data,
repoint Work insights, or receive request text through an Ollama port it owns.
"""

import http.server
import importlib.util
import io
import json
import os
import socket
import stat
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

import meter
from tests.meter_support import LocalApiHttpBase
from token_meter.app_helpers import local_auth
from token_meter.services import work_insights as W

ROOT = Path(meter.__file__).resolve().parent

DATA_ROUTES = ("/updates/status", "/state", "/menubar", "/work-insights/status", "/notifications",
               "/session?id=x", "/logs", "/agent-access/status", "/capabilities/inventory",
               "/work", "/git-delivery", "/goals", "/spend/logs", "/settings/agent-defaults")


class LoopbackAuthTests(LocalApiHttpBase):
    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(meter, "provider_quota_snapshots", return_value={}),
                        mock.patch.object(meter, "start_work_setup")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_data_routes_refuse_requests_without_the_owner_token(self):
        for path in DATA_ROUTES:
            with self.subTest(path=path):
                status, payload, text = self.request("GET", path, bearer=False)
                self.assertEqual((status, payload), (401, {"ok": False, "error": "Unauthorized."}))
                self.assertNotIn(meter._ACTION_TOKEN, text)

    def test_report_step_one_the_action_token_is_not_handed_out(self):
        status, _payload, text = self.request("GET", "/updates/status", bearer=False, action=True)
        self.assertEqual(status, 401)
        self.assertNotIn(meter._ACTION_TOKEN, text)
        status, payload, _ = self.request("GET", "/updates/status")
        self.assertEqual(status, 200)
        self.assertEqual(payload["actions"]["token"], meter._ACTION_TOKEN)

    def test_report_step_two_work_insights_cannot_be_repointed_with_the_action_token_alone(self):
        change = {"ollama_url": "http://127.0.0.1:1", "enabled": True, "backfill_days": 0}
        for kwargs in ({"bearer": False, "action": True},
                       {"bearer": False, "action": True, "cookie": self.session_cookie("x" * 43)},
                       {"bearer": False, "action": True, "cookie": "tm_session_1=" + "0" * 64}):
            with self.subTest(kwargs=kwargs):
                status, _payload, _ = self.request("POST", "/settings/work-insights", change, **kwargs)
                self.assertEqual(status, 401)
        self.assertFalse(self.settings.exists())
        meter.start_work_setup.assert_not_called()

    def test_owner_session_can_still_change_settings(self):
        status, payload, _ = self.request("POST", "/settings/work-insights", {"rate_per_minute": 20},
                                          bearer=False, action=True, cookie=True)
        self.assertEqual(status, 200, payload)

    def test_dashboard_pages_show_a_locked_page_without_a_session(self):
        for path in ("/", "/sessions/abc", "/performance"):
            with self.subTest(path=path):
                status, _payload, text = self.request("GET", path, bearer=False)
                self.assertEqual(status, 401)
                self.assertIn("Token Meter is locked", text)
                self.assertIn("open-dashboard", text)
                self.assertNotIn(meter._ACTION_TOKEN, text)
                self.assertNotIn(self.token, text)
        self.assertEqual(self.request("HEAD", "/", bearer=False)[0], 401)
        status, _payload, text = self.request("GET", "/", bearer=False, cookie=True)
        self.assertIn(status, (200, 503))
        self.assertNotIn("Token Meter is locked", text)

    def test_health_is_public_but_reduced_to_readiness(self):
        status, payload, _ = self.request("GET", "/health", bearer=False)
        self.assertIn(status, (200, 503))
        self.assertLessEqual(set(payload), set(meter.PUBLIC_HEALTH_FIELDS))
        self.assertIn("ok", payload)
        _status, full, _ = self.request("GET", "/health")
        self.assertIn("source_clients", full)
        status, payload, _ = self.request("GET", "/health?runtime=/nowhere", bearer=False)
        self.assertIs(payload["runtime_matches"], False)

    def test_auth_page_is_public_and_carries_no_secret(self):
        status, _payload, text = self.request("GET", "/auth", bearer=False)
        self.assertEqual(status, 200)
        self.assertIn("X-Token-Meter-Auth", text)
        self.assertIn('history.replaceState(null, \'\', \'/auth\')', text)
        self.assertNotIn(self.token, text)
        self.assertNotIn(meter._ACTION_TOKEN, text)

    def test_auth_exchange_sets_a_strict_http_only_cookie_for_the_right_token_only(self):
        for token in ("", "x" * 43):
            with self.subTest(token=token):
                status, _payload, _ = self.request("POST", "/auth", bearer=False,
                                                   headers={"X-Token-Meter-Auth": token})
                self.assertEqual(status, 401)
                self.assertIsNone(self.last_headers.get("Set-Cookie"))
        status, _payload, _ = self.request("POST", "/auth", bearer=False, origin="https://evil.example",
                                           headers={"X-Token-Meter-Auth": self.token})
        self.assertEqual(status, 403)
        status, payload, _ = self.request("POST", "/auth", bearer=False,
                                          headers={"X-Token-Meter-Auth": self.token})
        self.assertEqual((status, payload), (200, {"ok": True}))
        cookie = self.last_headers.get("Set-Cookie")
        self.assertTrue(cookie.startswith(self.session_cookie() + ";"))
        for attribute in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(attribute, cookie)
        self.assertNotIn(self.token, cookie)
        pair = cookie.split(";", 1)[0]
        self.assertEqual(self.request("GET", "/state", bearer=False, cookie=pair)[0], 200)

    def test_rotating_the_token_signs_browsers_out(self):
        old_cookie = self.session_cookie()
        self.assertEqual(self.request("GET", "/state", bearer=False, cookie=old_cookie)[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/api-token/rotate", raw=b"")[0], 200)
        self.assertEqual(self.request("GET", "/state", bearer=False, cookie=old_cookie)[0], 401)

    def test_cookie_for_another_port_or_malformed_cookie_is_refused(self):
        other = "{}={}".format(local_auth.session_cookie_name(self.port + 1), local_auth.session_value(self.token))
        name = local_auth.session_cookie_name(self.port)
        for cookie in (other, name + "=", name + "=" + "z" * 64, name + "=" + local_auth.session_value(self.token)[:-1]):
            with self.subTest(cookie=cookie):
                self.assertEqual(self.request("GET", "/state", bearer=False, cookie=cookie)[0], 401)

    def test_missing_token_file_locks_everything(self):
        self.token_path.unlink()
        self.assertEqual(self.request("GET", "/state")[0], 401)
        self.assertEqual(self.request("GET", "/state", bearer=False, cookie=True)[0], 401)


class LocalAuthHelperTests(unittest.TestCase):
    def test_safe_next_keeps_redirects_on_this_origin(self):
        for good in ("/", "/#sessions", "/sessions/abc#summary"):
            self.assertEqual(local_auth.safe_next(good), good)
        for bad in ("", "//evil.example", "/\\evil", "https://evil.example", "javascript:alert(1)", "/ x"):
            self.assertEqual(local_auth.safe_next(bad), "/")

    def test_cookie_value_parsing(self):
        header = "a=1; tm_session_8722=abc ; b=2"
        self.assertEqual(local_auth.cookie_value(header, "tm_session_8722"), "abc")
        self.assertEqual(local_auth.cookie_value(header, "missing"), "")
        self.assertEqual(local_auth.session_value(""), "")
        self.assertFalse(local_auth.session_cookie_matches(header, 8722, None))


class _FakeOllama(http.server.BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        _FakeOllama.requests.append(self.path)
        body = json.dumps({"models": [{"name": "token-meter-gemma:latest", "digest": "d"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class OllamaOwnershipTests(unittest.TestCase):
    def setUp(self):
        _FakeOllama.requests = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeOllama)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.url = "http://127.0.0.1:{}".format(self.port)

    def test_endpoint_owned_by_another_account_gets_no_request(self):
        client = W.OllamaClient(self.url, "token-meter-gemma", owner_check=lambda host, port: False)
        with self.assertRaises(W.ClassifierError) as caught:
            client.model_digest()
        self.assertEqual((caught.exception.kind, caught.exception.reason), ("setup", "endpoint_not_owned"))
        self.assertEqual(_FakeOllama.requests, [])

    def test_unknown_owner_is_refused_too(self):
        client = W.OllamaClient(self.url, "token-meter-gemma", owner_check=lambda host, port: None)
        with self.assertRaises(W.ClassifierError) as caught:
            client.model_digest()
        self.assertEqual(caught.exception.reason, "endpoint_not_owned")

    def test_nothing_listening_is_a_transport_failure(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free = probe.getsockname()[1]
        client = W.OllamaClient("http://127.0.0.1:{}".format(free), "m", owner_check=lambda host, port: False)
        with self.assertRaises(W.ClassifierError) as caught:
            client.model_digest()
        self.assertEqual((caught.exception.kind, caught.exception.reason), ("transport", "unreachable"))

    def test_owned_endpoint_proceeds(self):
        client = W.OllamaClient(self.url, "token-meter-gemma", owner_check=lambda host, port: True)
        self.assertEqual(client.model_digest(), "d")
        self.assertEqual(_FakeOllama.requests, ["/api/tags"])

    @unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"), "owner probe platforms")
    def test_real_probe_recognizes_this_process_listener(self):
        self.assertIs(W.listener_owned_by_current_user("127.0.0.1", self.port), True)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free = probe.getsockname()[1]
        self.assertIs(W.listener_owned_by_current_user("127.0.0.1", free), False)

    def test_lsof_output_parsing(self):
        result = mock.Mock(returncode=0, stdout=b"p123\nf5\nn127.0.0.1:11434\n")
        with mock.patch.object(W.subprocess, "run", return_value=result):
            self.assertIs(W._lsof_listener_owned("127.0.0.1", 11434), True)
            self.assertIs(W._lsof_listener_owned("::1", 11434), False)
        with mock.patch.object(W.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=b"")):
            self.assertIs(W._lsof_listener_owned("127.0.0.1", 11434), False)
        with mock.patch.object(W.subprocess, "run", side_effect=OSError):
            self.assertIsNone(W._lsof_listener_owned("127.0.0.1", 11434))
        wildcard = mock.Mock(returncode=0, stdout=b"p1\nn*:11434\n")
        with mock.patch.object(W.subprocess, "run", return_value=wildcard):
            self.assertIs(W._lsof_listener_owned("::1", 11434), True)

    def test_proc_net_address_and_owner_parsing(self):
        self.assertEqual(str(W._proc_address("0100007F")), "127.0.0.1")
        self.assertEqual(str(W._proc_address("00000000000000000000000001000000")), "::1")
        uid = os.getuid() if hasattr(os, "getuid") else 0
        table = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
                 "   0: 0100007F:2CAA 00000000:0000 0A 00000000:00000000 00:00000000 00000000  {}\n")

        def fake_open(uid_value):
            def opener(name, *args, **kwargs):
                if name == "/proc/net/tcp":
                    return mock.mock_open(read_data=table.format(uid_value))()
                raise OSError
            return opener

        with mock.patch.object(W, "open", fake_open(uid), create=True), \
                mock.patch.object(W.os, "getuid", return_value=uid, create=True):
            self.assertIs(W._proc_listener_owned("127.0.0.1", 0x2CAA), True)
            self.assertIs(W._proc_listener_owned("127.0.0.1", 11435), False)
        with mock.patch.object(W, "open", fake_open(uid + 1), create=True), \
                mock.patch.object(W.os, "getuid", return_value=uid, create=True):
            self.assertIs(W._proc_listener_owned("127.0.0.1", 0x2CAA), False)


def _load_tray():
    spec = importlib.util.spec_from_file_location("token_meter_tray_auth", ROOT / "menubar" / "token_meter_tray.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NativeClientAuthTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token = "t" * 43
        self.token_path = os.path.join(self.tmp.name, "api-token")
        with open(self.token_path, "w") as handle:
            handle.write(self.token + "\n")

    def test_linux_tray_sends_bearer_and_signs_the_browser_in(self):
        tray = _load_tray()
        self.assertEqual(tray.auth_headers({"A": "b"}, self.token_path),
                         {"A": "b", "Authorization": "Bearer " + self.token})
        self.assertEqual(tray.auth_headers({}, os.path.join(self.tmp.name, "missing")), {})
        url = tray.signed_in_url("http://127.0.0.1:8722/sessions/a%20b#summary", self.token_path)
        self.assertEqual(url, "http://127.0.0.1:8722/auth#t={}&next=%2Fsessions%2Fa%2520b%23summary".format(self.token))
        self.assertEqual(tray.signed_in_url("https://example.com/", self.token_path), "https://example.com/")

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_linux_tray_launcher_page_is_private_and_removed(self):
        tray = _load_tray()
        directory, page = tray.private_launcher("http://127.0.0.1:8722/auth#t=x")
        self.assertEqual(stat.S_IMODE(os.stat(page).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)
        tray.remove_launcher(directory)
        self.assertFalse(os.path.exists(directory))

    def test_menubar_sends_bearer_on_every_request_and_opens_through_auth(self):
        source = (ROOT / "menubar" / "TokenMeterMenuBar.swift").read_text()
        self.assertIn('"Authorization": tokenMeterAPIToken().map { "Bearer \\($0)" }', source)
        self.assertEqual(source.count("URLRequest(url:"), 1)
        self.assertNotIn("URLRequest(\n", source)
        self.assertIn("/auth#t=", source)
        for name in ("tokenMeterBudgetSettingsURL", "tokenMeterGoalsURL", "tokenMeterUpdateSettingsURL",
                     "tokenMeterWorkSettingsURL"):
            self.assertIn("openTokenMeterDashboard({})".format(name), source)
        self.assertEqual(source.count("NSWorkspace.shared.open("), 2)  # signed-in dashboard, external tokenomics

    def test_windows_tray_and_installers_send_the_token(self):
        tray = (ROOT / "scripts" / "run-tray.ps1").read_text()
        self.assertEqual(tray.count("-Headers (Get-TokenMeterAuthHeaders)"), 2)
        self.assertIn("Start-Process -FilePath (Get-SignedInUrl $Url)", tray)
        for script in ("install", "install-linux"):
            text = (ROOT / "scripts" / script).read_text()
            self.assertIn("curl -fsS -K - --max-time", text)
            self.assertNotIn('-H "Authorization', text)
        self.assertIn('Authorization = "Bearer $ApiToken"', (ROOT / "scripts" / "install-windows.ps1").read_text())

    def test_open_dashboard_rejects_unsafe_targets_and_missing_tokens(self):
        spec = importlib.util.spec_from_loader("open_dashboard", loader=None)
        module = importlib.util.module_from_spec(spec)
        exec(compile((ROOT / "scripts" / "open-dashboard").read_text(), "open-dashboard", "exec"), module.__dict__)
        quiet = mock.patch.object(module.sys, "stderr", io.StringIO())
        quiet.start()
        self.addCleanup(quiet.stop)
        self.assertEqual(module.main(["open-dashboard", "//evil.example"]), 2)
        self.assertEqual(module.main(["open-dashboard", "https://evil.example"]), 2)
        module.TOKEN_PATH = os.path.join(self.tmp.name, "missing")
        self.assertEqual(module.main(["open-dashboard", "#spend"]), 1)
        module.TOKEN_PATH = self.token_path
        opened = []
        with mock.patch.object(module.sys, "platform", "darwin"), \
                mock.patch.object(module, "open_macos", side_effect=opened.append):
            self.assertEqual(module.main(["open-dashboard", "#spend"]), 0)
        self.assertEqual(opened, ["http://127.0.0.1:8722/auth#t={}&next=%2F%23spend".format(self.token)])


if __name__ == "__main__":
    unittest.main()
