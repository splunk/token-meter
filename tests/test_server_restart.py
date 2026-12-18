import tempfile
import unittest
from pathlib import Path
from unittest import mock

import meter
from tests.meter_support import LocalApiHttpBase
from token_meter.platforms.linux import LinuxPlatformServices
from token_meter.platforms.macos import MacOSPlatformServices
from token_meter.platforms.unsupported import UnsupportedPlatformServices
from token_meter.platforms.windows import WindowsPlatformServices


class _Timer:
    created = []

    def __init__(self, delay, fn, args=()):
        self.delay, self.fn, self.args, self.daemon, self.started = delay, fn, args, False, False
        _Timer.created.append(self)

    def start(self):
        self.started = True


class ServerRestartSupportTests(unittest.TestCase):
    def test_only_a_service_managed_server_can_restart_itself(self):
        self.assertTrue(MacOSPlatformServices({"XPC_SERVICE_NAME": "com.token-meter.server"}, "/h")
                        .server_restart_supported())
        self.assertFalse(MacOSPlatformServices({"XPC_SERVICE_NAME": "com.apple.Terminal"}, "/h")
                         .server_restart_supported())
        self.assertFalse(MacOSPlatformServices({}, "/h").server_restart_supported())
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "unit"
            unit.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/token-meter-server.service\n")
            other = Path(tmp) / "other"
            other.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/vte-spawn-1.scope\n")
            linux = LinuxPlatformServices({"INVOCATION_ID": "abc"}, "/h")
            self.assertTrue(linux.server_restart_supported(str(unit)))
            self.assertFalse(linux.server_restart_supported(str(other)))
            self.assertFalse(linux.server_restart_supported(str(Path(tmp) / "missing")))
            self.assertFalse(LinuxPlatformServices({}, "/h").server_restart_supported(str(unit)))
        self.assertFalse(WindowsPlatformServices({}, "C:\\Users\\x").server_restart_supported())
        self.assertFalse(UnsupportedPlatformServices("plan9").server_restart_supported())


class _Platform:
    def __init__(self, supported):
        self.value = supported

    def server_restart_supported(self):
        return self.value


class RequestServerRestartTests(unittest.TestCase):
    def setUp(self):
        _Timer.created = []
        patcher = mock.patch.object(meter._server_restart, "_requested", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_refused_when_nothing_would_relaunch_the_server(self):
        exit_process = mock.Mock()
        result = meter._server_restart.request(_Platform(False), exit_process=exit_process, timer=_Timer)
        self.assertFalse(result["ok"])
        self.assertIn("installer", result["error"])
        self.assertEqual(_Timer.created, [])
        exit_process.assert_not_called()

    def test_schedules_one_non_zero_exit_after_the_response(self):
        exit_process = mock.Mock()
        first = meter._server_restart.request(_Platform(True), exit_process=exit_process, timer=_Timer)
        second = meter._server_restart.request(_Platform(True), exit_process=exit_process, timer=_Timer)
        self.assertEqual(first, {"ok": True, "restarting": True})
        self.assertEqual(second, {"ok": True, "restarting": True})
        self.assertEqual(len(_Timer.created), 1)
        timer = _Timer.created[0]
        self.assertTrue(timer.started and timer.daemon)
        self.assertGreater(timer.delay, 0)
        self.assertIs(timer.fn, exit_process)
        self.assertEqual(timer.args, (meter._server_restart.EXIT_STATUS,))
        self.assertNotEqual(meter._server_restart.EXIT_STATUS, 0)
        exit_process.assert_not_called()

    def test_update_status_reports_restart_support(self):
        with mock.patch.object(meter, "_PLATFORM_SERVICES", _Platform(True)):
            self.assertIs(meter.software_update_status()["actions"]["restart"], True)
        with mock.patch.object(meter, "_PLATFORM_SERVICES", _Platform(False)):
            self.assertIs(meter.software_update_status()["actions"]["restart"], False)

    def test_a_failing_platform_probe_means_unsupported(self):
        class Broken:
            def server_restart_supported(self):
                raise OSError("no")
        self.assertFalse(meter._server_restart.supported(Broken()))


class ServerRestartHttpTests(LocalApiHttpBase):
    def test_restart_requires_the_dashboard_action_token(self):
        with mock.patch.object(meter._server_restart, "request") as restart:
            status, body, _ = self.request("POST", "/server/restart", {})
        self.assertEqual(status, 403)
        restart.assert_not_called()

    def test_restart_accepts_an_action_token_request(self):
        with mock.patch.object(meter._server_restart, "request",
                               return_value={"ok": True, "restarting": True}) as restart:
            status, body, _ = self.request("POST", "/server/restart", {}, action=True)
        self.assertEqual(status, 202)
        self.assertEqual(body, {"ok": True, "restarting": True})
        restart.assert_called_once_with(meter._PLATFORM_SERVICES)

    def test_refused_restart_is_a_conflict(self):
        with mock.patch.object(meter._server_restart, "request",
                               return_value={"ok": False, "error": "no"}):
            status, body, _ = self.request("POST", "/server/restart", {}, action=True)
        self.assertEqual(status, 409)
        self.assertFalse(body["ok"])


class MenubarRestartSourceTests(unittest.TestCase):
    def test_menu_bar_restarts_through_the_launch_agent(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        source = (root / "menubar/TokenMeterServerRestart.swift").read_text()
        menu = (root / "menubar/TokenMeterMenuBar.swift").read_text()
        self.assertIn('addAction("Restart server", #selector(restartServer))', menu)
        self.assertIn('let tokenMeterServerLaunchLabel = "com.token-meter.server"', source)
        self.assertIn('["kickstart", "-k", "gui/\\(getuid())/\\(tokenMeterServerLaunchLabel)"]', source)


if __name__ == "__main__":
    unittest.main()
