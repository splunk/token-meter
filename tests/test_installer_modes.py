import json
import os
import plistlib
import signal
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _kill_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_contained(args, *, input=None, capture_output=False, timeout=None, check=False, **kwargs):
    """subprocess.run for installer scripts, in its own process group.

    The installers start background children (the menu-bar check, LaunchAgent and
    systemd steps). subprocess.run kills only the direct child on a timeout, so those
    children could outlive the test's temporary fake launchctl and reach the real one,
    registering a temporary plist in the user's login session. Every run here gets a
    new session, and the whole group is killed when the script returns or times out,
    before the temporary directory goes away.
    """
    if capture_output:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    process = subprocess.Popen(args, start_new_session=True, **kwargs)
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            try:
                stdout, stderr = process.communicate(input, timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                input = None
                # A background child that inherited the output pipes keeps them open after
                # the script exits; stop waiting for it once the script itself is done.
                if process.poll() is not None:
                    _kill_group(process.pid)
                    stdout, stderr = process.communicate()
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    _kill_group(process.pid)
                    stdout, stderr = process.communicate()
                    raise subprocess.TimeoutExpired(process.args, timeout, output=stdout, stderr=stderr)
    finally:
        _kill_group(process.pid)
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, process.args, stdout, stderr)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


@unittest.skipUnless(os.name == "posix", "POSIX shell integration")
class MacMenuBarRunnerTests(unittest.TestCase):
    def test_runner_never_pipes_into_swiftc(self):
        # Under pipefail, a writer piping into a swiftc that exits without reading
        # stdin can die of SIGPIPE and fail a compatible-SDK check at random.
        source = (ROOT / "scripts" / "run-menubar").read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", source)
        self.assertNotRegex(source, r"\|\s*swiftc\b")

    def test_runner_adopts_older_unstamped_binary_when_compiler_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            root = workspace / "runtime"
            (root / "scripts").mkdir(parents=True)
            (root / "menubar").mkdir()
            (root / "scripts" / "run-menubar").write_bytes(
                (ROOT / "scripts" / "run-menubar").read_bytes()
            )
            source = root / "menubar" / "TokenMeterMenuBar.swift"
            info = root / "menubar" / "Info.plist"
            source.write_text("import AppKit\n")
            info.write_text("plist")
            os.utime(source, (1000, 1000))
            os.utime(info, (1000, 1000))
            contents = root / ".build" / "Token Meter Menu Bar.app" / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            (contents / "Info.plist").write_text("plist")
            legacy_bin = contents / "MacOS" / "token-meter-menubar"
            legacy_bin.write_text("#!/bin/sh\necho legacy-menu-launched\n")
            legacy_bin.chmod(0o755)
            fake_bin = workspace / "bin"
            fake_bin.mkdir()
            for name, content in {
                "uname": "#!/bin/sh\necho Darwin\n",
                "swiftc": "#!/bin/sh\necho 'compiler unavailable' >&2\nexit 1\n",
                "xcrun": "#!/bin/sh\necho '/no/installed/SDKs/MacOSX27.0.sdk'\n",
            }.items():
                executable = fake_bin / name
                executable.write_text(content)
                executable.chmod(0o755)
            env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

            checked = run_contained(
                ["bash", str(root / "scripts" / "run-menubar"), "--check"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertTrue((contents / "source.sha256").exists())

            launched = run_contained(
                ["bash", str(root / "scripts" / "run-menubar")],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(launched.returncode, 0, launched.stderr)
            self.assertEqual(launched.stdout.strip(), "legacy-menu-launched")

    def test_runner_reuses_compatible_build_until_source_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            root = workspace / "runtime"
            (root / "scripts").mkdir(parents=True)
            (root / "menubar").mkdir()
            (root / "scripts" / "run-menubar").write_bytes(
                (ROOT / "scripts" / "run-menubar").read_bytes()
            )
            (root / "menubar" / "Info.plist").write_text("plist")
            (root / "menubar" / "TokenMeterMenuBar.swift").write_text("import AppKit\n")
            sdk_dir = workspace / "SDKs"
            (sdk_dir / "MacOSX26.5.sdk").mkdir(parents=True)
            (sdk_dir / "MacOSX27.0.sdk").mkdir()
            fake_bin = workspace / "bin"
            fake_bin.mkdir()
            for name, content in {
                "uname": "#!/bin/sh\necho Darwin\n",
                "xcrun": f"#!/bin/sh\necho '{sdk_dir}/MacOSX27.0.sdk'\n",
                "ditto": "#!/bin/sh\ncp \"$1\" \"$2\"\n",
                "swiftc": """#!/bin/bash
sdk=''
output=''
typecheck=0
while (($#)); do
  case "$1" in
    -sdk) sdk="$2"; shift 2 ;;
    -o) output="$2"; shift 2 ;;
    -typecheck) typecheck=1; shift ;;
    *) shift ;;
  esac
done
[[ "$sdk" == *MacOSX26.5.sdk ]] || {
  echo 'SDK is not supported by the compiler' >&2
  exit 1
}
if (( ! typecheck )); then
  printf '#!/bin/sh\\necho menu-bar-launched\\n' > "$output"
  chmod +x "$output"
fi
""",
            }.items():
                executable = fake_bin / name
                executable.write_text(content)
                executable.chmod(0o755)
            env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
            env.pop("SDKROOT", None)

            result = run_contained(
                ["bash", str(root / "scripts" / "run-menubar")],
                capture_output=True,
                text=True,
                env=env,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "menu-bar-launched")

            (fake_bin / "swiftc").write_text(
                "#!/bin/sh\necho 'compiler no longer works' >&2\nexit 1\n"
            )
            cached = run_contained(
                ["bash", str(root / "scripts" / "run-menubar")],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(cached.returncode, 0, cached.stderr)
            self.assertEqual(cached.stdout.strip(), "menu-bar-launched")

            (root / "menubar" / "TokenMeterMenuBar.swift").write_text(
                "import AppKit\n// changed source\n"
            )
            stale = run_contained(
                ["bash", str(root / "scripts" / "run-menubar"), "--check"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(stale.returncode, 0)


@unittest.skipUnless(os.name == "posix", "POSIX shell integration")
class InstallerOwnershipCheckTests(unittest.TestCase):
    def test_unix_installers_ask_health_whether_they_own_the_server(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("install", "install-linux"):
            script = (root / "scripts" / name).read_text(encoding="utf-8")
            with self.subTest(script=name):
                self.assertIn('ownership_root="$(cd "$INSTALL_ROOT" && pwd -P)"', script)
                self.assertIn('--data-urlencode "runtime=$ownership_root"', script)
                self.assertIn('payload.get("runtime_matches") is not True', script)
                self.assertNotIn("page_path", script)

    def test_unix_ownership_check_rejects_servers_that_do_not_confirm_the_runtime(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("install", "install-linux"):
            script = (root / "scripts" / name).read_text(encoding="utf-8")
            start = script.index('printf \'%s\' "$ownership_json" | python3 -c \'') + len('printf \'%s\' "$ownership_json" | python3 -c \'')
            check = script[start:script.index("\n'\n", start)]
            for answer, owned in (
                ({"ok": True, "runtime_matches": True}, True),
                ({"ok": True, "runtime_matches": False}, False),
                ({"ok": True, "page_path": "/elsewhere/page.html"}, False),
                ("not json", False),
            ):
                with self.subTest(script=name, answer=answer):
                    result = run_contained(
                        [sys.executable, "-I", "-c", check],
                        input=answer if isinstance(answer, str) else json.dumps(answer),
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode == 0, owned, result.stderr)
                    if not owned:
                        self.assertIn("a different server owns port 8722", result.stderr)


@unittest.skipUnless(os.name == "posix", "POSIX shell integration")
class InstallerModeTests(unittest.TestCase):
    def write_executable(self, path, source):
        path.write_text(textwrap.dedent(source).lstrip())
        path.chmod(0o755)

    def argument_environment(self, workspace, platform="TestOS"):
        fake_bin = workspace / "bin"
        fake_bin.mkdir()
        self.write_executable(
            fake_bin / "uname",
            f"""
            #!/usr/bin/env bash
            printf '%s\\n' {platform!r}
            """,
        )
        return {
            **os.environ,
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        }

    def test_installers_expose_backend_only_help_before_platform_checks(self):
        for relative_path in ("scripts/install", "scripts/install-linux"):
            with self.subTest(installer=relative_path), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                result = run_contained(
                    ["bash", str(ROOT / relative_path), "--help"],
                    capture_output=True,
                    text=True,
                    env=self.argument_environment(workspace),
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--backend-only", result.stdout)

    def test_installers_reject_unknown_options_before_platform_checks(self):
        for relative_path in ("scripts/install", "scripts/install-linux"):
            with self.subTest(installer=relative_path), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                result = run_contained(
                    ["bash", str(ROOT / relative_path), "--not-an-install-option"],
                    capture_output=True,
                    text=True,
                    env=self.argument_environment(workspace),
                )

                self.assertEqual(result.returncode, 2)
                self.assertIn("Unknown option: --not-an-install-option", result.stderr)

    def installer_environment(self, workspace, platform):
        fake_bin = workspace / "bin"
        fake_bin.mkdir()
        command_log = workspace / "commands.log"
        install_root = workspace / "runtime"
        home = workspace / "home"
        home.mkdir()
        xdg_config = workspace / "config"
        real_python = run_contained(
            ["bash", "-lc", "command -v python3"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        self.write_executable(
            fake_bin / "uname",
            f"""
            #!/usr/bin/env bash
            printf '%s\\n' {platform!r}
            """,
        )
        self.write_executable(
            fake_bin / "python3",
            f"""
            #!/usr/bin/env bash
            if [[ "$*" == *bootstrap_git_delivery* ]]; then
              printf '{{"ok": true}}\\n'
              exit 0
            fi
            if [[ "$*" == *token_meter_tray.py*" --check"* ]]; then
              exit 0
            fi
            if [[ "$*" == *listener_owner.py* ]]; then
              cat >/dev/null
              exit "${{TEST_SERVER_OWNER_EXIT:-0}}"
            fi
            exec {real_python!r} "$@"
            """,
        )
        self.write_executable(
            fake_bin / "curl",
            """
            #!/usr/bin/env bash
            if [[ "${*: -1}" == */health ]]; then
              owned=false; [[ "$*" == *"runtime=$(cd "$TEST_INSTALL_ROOT" 2>/dev/null && pwd -P)"* ]] && owned=true
              printf '{"ok": true, "state_ready": true, "runtime_matches": %s, "page_path": "%s/page.html"}\n' "$owned" "$TEST_INSTALL_ROOT"
            else
              printf '{"ok": true}\n'
            fi
            """,
        )
        developer_dir = workspace / "developer"
        (developer_dir / "usr" / "bin").mkdir(parents=True)
        self.write_executable(developer_dir / "usr" / "bin" / "swiftc", "#!/bin/sh\nexit 0\n")
        self.write_executable(
            fake_bin / "xcode-select",
            f"""
            #!/usr/bin/env bash
            [[ "${{1:-}}" == "-p" ]] && printf '%s\\n' {str(developer_dir)!r}
            """,
        )
        self.write_executable(
            fake_bin / "ditto",
            """
            #!/usr/bin/env bash
            if [[ -d "$1" ]]; then
              mkdir -p "$2"
              cp -Rp "$1/." "$2/"
            else
              cp -p "$1" "$2"
            fi
            """,
        )
        self.write_executable(
            fake_bin / "swiftc",
            """
            #!/usr/bin/env bash
            while (($#)); do
              if [[ "$1" == "-o" ]]; then
                printf '#!/bin/sh\nexit 0\n' > "$2"
                chmod +x "$2"
                exit 0
              fi
              shift
            done
            exit 0
            """,
        )
        self.write_executable(
            fake_bin / "launchctl",
            """
            #!/usr/bin/env bash
            printf 'launchctl %s\n' "$*" >> "$TEST_COMMAND_LOG"
            if [[ "${1:-}" == "print" ]]; then
              if [[ "$*" == *com.token-meter.menubar* ]]; then
                printf '%s/scripts/run-menubar\n' "$TEST_INSTALL_ROOT"
              else
                printf '%s/meter.py\n' "$TEST_INSTALL_ROOT"
              fi
            fi
            """,
        )
        self.write_executable(
            fake_bin / "systemctl",
            """
            #!/usr/bin/env bash
            printf 'systemctl %s\n' "$*" >> "$TEST_COMMAND_LOG"
            if [[ "$*" == *"show token-meter-server.service"* ]]; then
              printf '%s/systemd/user/token-meter-server.service\n' "$XDG_CONFIG_HOME"
            elif [[ "$*" == *"show token-meter-tray.service"* ]]; then
              printf '%s/systemd/user/token-meter-tray.service\n' "$XDG_CONFIG_HOME"
            fi
            """,
        )
        self.write_executable(
            fake_bin / "journalctl",
            """
            #!/usr/bin/env bash
            printf 'journalctl %s\n' "$*" >> "$TEST_COMMAND_LOG"
            """,
        )
        bash_env = workspace / "bash-env"
        bash_env.write_text(
            "command() {\n"
            "  if [[ \"${1:-}\" == \"-v\" && \"${2:-}\" == \"swiftc\" ]]; then return 1; fi\n"
            "  builtin command \"$@\"\n"
            "}\n"
        )
        return {
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg_config),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "BASH_ENV": str(bash_env),
            "TOKEN_METER_INSTALL_ROOT": str(install_root),
            "TOKEN_METER_SOURCE_ROOT": str(ROOT),
            "TOKEN_METER_READINESS_TIMEOUT_SECONDS": "2",
            "TEST_COMMAND_LOG": str(command_log),
            "TEST_INSTALL_ROOT": str(install_root),
        }, install_root, command_log

    def assert_plain_progress(self, stdout, *, menubar, background_build=True):
        # Captured (non-terminal) output gets plain lines: no spinner frames
        # or carriage returns, but a visible start and finish for each wait.
        self.assertNotIn("\r", stdout)
        self.assertIn(
            "Indexing local agent history (first run can take a few minutes)\u2026\n",
            stdout,
        )
        self.assertRegex(stdout, r"\u2713 Server ready \(\d+s\)\n")
        building = (
            "Finishing the menu bar companion\u2026\n" if background_build
            else "Building the menu bar companion (first build compiles Swift, ~1 min)\u2026\n"
        )
        if menubar:
            self.assertIn(building, stdout)
            self.assertRegex(stdout, r"\u2713 Menu bar companion ready \(\d+s\)\n")
            self.assertLess(stdout.index("Server ready"), stdout.index(building))
        self.assertLess(
            stdout.index("Server ready"), stdout.index("Token Meter installation complete.")
        )

    def run_installer_on_terminal(self, relative_path, env):
        import pty

        primary, secondary = pty.openpty()
        process = None
        try:
            process = subprocess.Popen(
                ["bash", str(ROOT / relative_path)],
                stdin=subprocess.DEVNULL,
                stdout=secondary,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            os.close(secondary)
            secondary = None
            chunks = []
            while True:
                try:
                    chunk = os.read(primary, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            stderr = process.stderr.read().decode()
            process.stderr.close()
            returncode = process.wait(timeout=30)
        finally:
            if process is not None:
                _kill_group(process.pid)
            if secondary is not None:
                os.close(secondary)
            os.close(primary)
        return returncode, b"".join(chunks).decode(), stderr

    def test_installers_draw_and_clear_a_spinner_on_a_terminal(self):
        for platform, relative_path in (("Darwin", "scripts/install"), ("Linux", "scripts/install-linux")):
            with self.subTest(installer=relative_path), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                env, _, _ = self.installer_environment(workspace, platform)
                env.pop("BASH_ENV")
                # Hold readiness back for two polls so at least one frame draws.
                polls = workspace / "polls"
                self.write_executable(
                    workspace / "bin" / "curl",
                    f"""
                    #!/usr/bin/env bash
                    if [[ "${{*: -1}}" == */health ]]; then
                      count=$(( $(cat {str(polls)!r} 2>/dev/null || echo 0) + 1 ))
                      echo "$count" > {str(polls)!r}
                      if (( count < 3 )); then exit 7; fi
                      owned=false; [[ "$*" == *"runtime=$(cd "$TEST_INSTALL_ROOT" 2>/dev/null && pwd -P)"* ]] && owned=true
                      printf '{{"ok": true, "state_ready": true, "runtime_matches": %s, "page_path": "%s/page.html"}}\n' "$owned" "$TEST_INSTALL_ROOT"
                    else
                      printf '{{"ok": true}}\n'
                    fi
                    """,
                )
                env["TOKEN_METER_READINESS_TIMEOUT_SECONDS"] = "20"

                returncode, output, stderr = self.run_installer_on_terminal(relative_path, env)

                self.assertEqual(returncode, 0, stderr)
                self.assertRegex(output, "\r[\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f] Indexing local agent history \\d+s")
                ready = output.index("\u2713 Server ready (")
                # The spinner line is blanked with spaces and the cursor returned
                # to column 0 before the finish line is printed.
                self.assertRegex(output[:ready], r"\r +\r$")
                self.assertIn("Token Meter installation complete.", output)

    def test_installer_timeout_stops_the_progress_ticker_and_keeps_failure_output(self):
        for platform, relative_path in (("Darwin", "scripts/install"), ("Linux", "scripts/install-linux")):
            with self.subTest(installer=relative_path), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                env, _, _ = self.installer_environment(workspace, platform)
                env.pop("BASH_ENV")
                self.write_executable(workspace / "bin" / "curl", "#!/bin/sh\nexit 7\n")
                env["TOKEN_METER_READINESS_TIMEOUT_SECONDS"] = "2"

                # capture_output only returns once every writer, including a
                # leaked background ticker, has closed the pipe.
                result = run_contained(
                    ["bash", str(ROOT / relative_path)],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )

                self.assertEqual(result.returncode, 1)
                self.assertTrue(
                    result.stderr.rstrip().endswith(
                        "Token Meter installation failed: the local server did not finish "
                        "indexing within 2s at http://127.0.0.1:8722/health."
                    ),
                    result.stderr,
                )
                self.assertNotIn("\r", result.stdout)
                self.assertIn("Indexing local agent history", result.stdout)
                self.assertNotIn("Server ready", result.stdout)

    def test_failed_menubar_build_replays_its_output_and_removes_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, _, _ = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            temp_dir = workspace / "tmp"
            temp_dir.mkdir()
            env["TMPDIR"] = str(temp_dir)
            self.write_executable(
                workspace / "bin" / "swiftc",
                """
                #!/usr/bin/env bash
                [[ " $* " == *" -typecheck "* ]] && exit 0
                printf 'COMPILER-STDOUT\\n'
                printf 'COMPILER-STDERR\\n' >&2
                exit 1
                """,
            )

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )

            self.assertEqual(result.returncode, 1, result.stderr)
            failure = "Token Meter installation failed: the native companion cannot build"
            # The compiler's own stdout and stderr are replayed after the spinner
            # line is cleared, and stderr lands before the installer's failure line.
            self.assertIn("COMPILER-STDOUT\n", result.stdout)
            self.assertIn("COMPILER-STDERR", result.stderr)
            self.assertIn(failure, result.stderr)
            self.assertLess(result.stderr.index("COMPILER-STDERR"), result.stderr.index(failure))
            building = result.stdout.index("Finishing the menu bar companion")
            self.assertLess(result.stdout.index("Server ready"), building)
            self.assertLess(building, result.stdout.index("COMPILER-STDOUT"))
            self.assertNotIn("\r", result.stdout)
            self.assertNotIn("Menu bar companion ready", result.stdout)
            self.assertEqual(sorted(temp_dir.glob("token-meter-menubar-check.*")), [])

    def test_menu_bar_builds_while_the_server_indexes(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, _ = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            built = workspace / "built"
            self.write_executable(
                workspace / "bin" / "swiftc",
                f"""
                #!/usr/bin/env bash
                [[ " $* " == *" -typecheck "* ]] && exit 0
                while (($#)); do
                  if [[ "$1" == "-o" ]]; then
                    printf '#!/bin/sh\nexit 0\n' > "$2"
                    chmod +x "$2"
                    touch {str(built)!r}
                    exit 0
                  fi
                  shift
                done
                """,
            )
            # Readiness waits for the compiled companion, so a build that only
            # starts after the server is ready would time out the install.
            self.write_executable(
                workspace / "bin" / "curl",
                f"""
                #!/usr/bin/env bash
                if [[ "${{*: -1}}" == */health ]]; then
                  [[ -e {str(built)!r} ]] || exit 7
                  owned=false; [[ "$*" == *"runtime=$(cd "$TEST_INSTALL_ROOT" 2>/dev/null && pwd -P)"* ]] && owned=true
                  printf '{{"ok": true, "state_ready": true, "runtime_matches": %s, "page_path": "%s/page.html"}}\n' "$owned" "$TEST_INSTALL_ROOT"
                else
                  printf '{{"ok": true}}\n'
                fi
                """,
            )
            env["TOKEN_METER_READINESS_TIMEOUT_SECONDS"] = "20"

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True, text=True, env=env, timeout=60,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_plain_progress(result.stdout, menubar=True)
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "full\n")

    def test_missing_toolchain_never_runs_swiftc_before_the_server_is_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, _ = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            # No developer directory: on a real Mac, swiftc would open Apple's
            # Command Line Tools install dialog.
            self.write_executable(
                workspace / "bin" / "xcode-select",
                "#!/bin/sh\necho 'xcode-select: error: unable to get active developer directory' >&2\nexit 2\n",
            )
            ready = workspace / "server-ready"
            early = workspace / "swiftc-before-ready"
            self.write_executable(
                workspace / "bin" / "swiftc",
                f"""
                #!/usr/bin/env bash
                [[ -e {str(ready)!r} ]] || touch {str(early)!r}
                [[ " $* " == *" -typecheck "* ]] && exit 0
                while (($#)); do
                  if [[ "$1" == "-o" ]]; then
                    printf '#!/bin/sh\nexit 0\n' > "$2"
                    chmod +x "$2"
                    exit 0
                  fi
                  shift
                done
                """,
            )
            self.write_executable(
                workspace / "bin" / "curl",
                f"""
                #!/usr/bin/env bash
                if [[ "${{*: -1}}" == */health ]]; then
                  touch {str(ready)!r}
                  owned=false; [[ "$*" == *"runtime=$(cd "$TEST_INSTALL_ROOT" 2>/dev/null && pwd -P)"* ]] && owned=true
                  printf '{{"ok": true, "state_ready": true, "runtime_matches": %s, "page_path": "%s/page.html"}}\n' "$owned" "$TEST_INSTALL_ROOT"
                else
                  printf '{{"ok": true}}\n'
                fi
                """,
            )

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True, text=True, env=env, timeout=60,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(early.exists(), "swiftc ran before the server was ready")
            self.assert_plain_progress(result.stdout, menubar=True, background_build=False)
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "full\n")

    def test_failed_install_stops_the_background_menu_bar_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, _, _ = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            temp_dir = workspace / "tmp"
            temp_dir.mkdir()
            env["TMPDIR"] = str(temp_dir)
            compiler_pid = workspace / "compiler.pid"
            self.write_executable(
                workspace / "bin" / "swiftc",
                f"""
                #!/usr/bin/env bash
                [[ " $* " == *" -typecheck "* ]] && exit 0
                echo $$ > {str(compiler_pid)!r}
                exec sleep 60
                """,
            )
            # Readiness keeps failing, but not before the compiler is running,
            # so the install always fails while the build is in flight.
            self.write_executable(
                workspace / "bin" / "curl",
                f"""
                #!/usr/bin/env bash
                for _ in $(seq 1 200); do
                  [[ -s {str(compiler_pid)!r} ]] && break
                  sleep 0.05
                done
                exit 7
                """,
            )
            env["TOKEN_METER_READINESS_TIMEOUT_SECONDS"] = "2"

            started = time.monotonic()
            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True, text=True, env=env, timeout=45,
            )

            self.assertEqual(result.returncode, 1)
            self.assertIn("did not finish indexing within 2s", result.stderr)
            self.assertLess(time.monotonic() - started, 30)
            pid = int(compiler_pid.read_text())
            try:
                os.kill(pid, 0)
                alive = True
            except ProcessLookupError:
                alive = False
            if alive:
                os.kill(pid, signal.SIGKILL)
            self.assertFalse(alive, "background compiler outlived the failed install")
            self.assertEqual(sorted(temp_dir.glob("token-meter-menubar-check.*")), [])
    def test_linux_uninstall_stops_the_server_without_a_tray_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            fake_bin = workspace / "bin"
            fake_bin.mkdir()
            config = workspace / "config"
            units = config / "systemd" / "user"
            units.mkdir(parents=True)
            (units / "token-meter-server.service").write_text("[Unit]\n")
            calls = workspace / "systemctl.log"
            # Like systemd, refuse the whole command when any listed unit
            # file is missing (backend-only installs have no tray unit).
            self.write_executable(
                fake_bin / "systemctl",
                f"""
                #!/usr/bin/env bash
                printf '%s\\n' "$*" >> {str(calls)!r}
                for arg in "$@"; do
                  if [[ "$arg" == *.service && ! -e {str(units)!r}/"$arg" ]]; then
                    exit 1
                  fi
                done
                exit 0
                """,
            )
            env = {
                **os.environ,
                "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                "XDG_CONFIG_HOME": str(config),
            }

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "uninstall-systemd-user")],
                capture_output=True, text=True, env=env, timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--user disable --now token-meter-server.service", calls.read_text())
            self.assertFalse((units / "token-meter-server.service").exists())

    def git(self, *arguments, cwd):
        return run_contained(
            ["git", *arguments],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_macos_full_install_rejects_unbuildable_staged_menu_bar(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, command_log = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            self.write_executable(
                workspace / "bin" / "swiftc",
                "#!/bin/sh\necho 'SDK is not supported by the compiler' >&2\nexit 1\n",
            )
            self.write_executable(
                workspace / "bin" / "xcrun",
                "#!/bin/sh\necho '/no/installed/SDKs/MacOSX27.0.sdk'\n",
            )

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True,
                text=True,
                env=env,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("compatible", result.stderr)
            self.assertTrue(install_root.exists())
            if command_log.exists():
                self.assertNotIn("com.token-meter.menubar.plist", command_log.read_text())

    def test_macos_full_install_rejects_failed_native_build_after_sdk_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, _, command_log = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            self.write_executable(
                workspace / "bin" / "swiftc",
                """#!/bin/bash
if [[ "$*" == *-typecheck* ]]; then exit 0; fi
echo 'native source failed to compile' >&2
exit 1
""",
            )

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True,
                text=True,
                env=env,
            )

            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("native source failed to compile", result.stderr)
            if command_log.exists():
                self.assertNotIn("com.token-meter.menubar.plist", command_log.read_text())

    def test_macos_full_install_rejects_native_smoke_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, _, command_log = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            self.write_executable(
                workspace / "bin" / "swiftc",
                """#!/bin/bash
while (($#)); do
  if [[ "$1" == "-o" ]]; then
    printf '#!/bin/sh\necho "native smoke failed" >&2\nexit 1\n' > "$2"
    chmod +x "$2"
    exit 0
  fi
  shift
done
exit 0
""",
            )

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True,
                text=True,
                env=env,
            )

            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("native smoke failed", result.stderr)
            self.assertNotIn(
                f"bootstrap gui/{os.getuid()} "
                + str(Path(env["HOME"]) / "Library" / "LaunchAgents" / "com.token-meter.menubar.plist"),
                command_log.read_text(),
            )

    def test_macos_full_install_adopts_legacy_binary_without_swiftc_after_server_is_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, command_log = self.installer_environment(workspace, "Darwin")
            self.write_executable(
                workspace / "bin" / "swiftc",
                "#!/bin/sh\necho 'compiler unavailable' >&2\nexit 1\n",
            )
            self.write_executable(
                workspace / "bin" / "xcrun",
                "#!/bin/sh\necho '/no/installed/SDKs/MacOSX27.0.sdk'\n",
            )
            contents = install_root / ".build" / "Token Meter Menu Bar.app" / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            source_info = ROOT / "menubar" / "Info.plist"
            contents.joinpath("Info.plist").write_bytes(source_info.read_bytes())
            legacy_bin = contents / "MacOS" / "token-meter-menubar"
            self.write_executable(
                legacy_bin,
                """#!/bin/sh
grep -q 'bootstrap .*com.token-meter.server' "$TEST_COMMAND_LOG" 2>/dev/null || exit 1
exit 0
""",
            )
            source_swift = ROOT / "menubar" / "TokenMeterMenuBar.swift"
            newer = max(source_swift.stat().st_mtime, source_info.stat().st_mtime) + 3600
            os.utime(legacy_bin, (newer, newer))

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True,
                text=True,
                env=env,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((contents / "source.sha256").exists())
            self.assertIn("com.token-meter.menubar.plist", command_log.read_text())

    def feature_and_main_source_checkout(self, workspace, *, advance_main):
        remote = workspace / "upstream.git"
        checkout = workspace / "checkout"
        # A shallow clone of main is enough history and avoids copying the whole repository.
        self.git(
            "clone", "--bare", "--depth", "1", "--branch", "main", ROOT.as_uri(), str(remote),
            cwd=workspace,
        )
        self.git("clone", "--no-local", str(remote), str(checkout), cwd=workspace)
        self.git("config", "user.name", "Token Meter Test", cwd=checkout)
        self.git("config", "user.email", "token-meter-test@example.invalid", cwd=checkout)
        fixture_installer = checkout / "scripts" / "install"
        fixture_installer.write_bytes((ROOT / "scripts" / "install").read_bytes())
        if self.git("status", "--porcelain", cwd=checkout):
            self.git("add", "scripts/install", cwd=checkout)
            self.git("commit", "-m", "test: use candidate installer", cwd=checkout)
            self.git("push", "origin", "main", cwd=checkout)

        self.git("switch", "-c", "feature-install", cwd=checkout)
        (checkout / "installer-feature-marker").write_text("feature\n")
        self.git("add", "installer-feature-marker", cwd=checkout)
        self.git("commit", "-m", "test: feature install", cwd=checkout)
        feature_revision = self.git("rev-parse", "HEAD", cwd=checkout)
        self.git("push", "-u", "origin", "feature-install", cwd=checkout)

        self.git("switch", "main", cwd=checkout)
        if advance_main:
            (checkout / "installer-main-marker").write_text("main\n")
            self.git("add", "installer-main-marker", cwd=checkout)
            self.git("commit", "-m", "test: main install", cwd=checkout)
            self.git("push", "origin", "main", cwd=checkout)
        main_revision = self.git("rev-parse", "HEAD", cwd=checkout)
        self.git("switch", "feature-install", cwd=checkout)
        return checkout, feature_revision, main_revision

    def test_macos_default_install_keeps_the_native_companion(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, command_log = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            launch_agents = Path(env["HOME"]) / "Library" / "LaunchAgents"

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((launch_agents / "com.token-meter.server.plist").is_file())
            self.assertTrue((launch_agents / "com.token-meter.menubar.plist").is_file())
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "full\n")
            self.assert_plain_progress(result.stdout, menubar=True)
            self.assertIn(
                "bootstrap gui/", "\n".join(
                    line for line in command_log.read_text().splitlines()
                    if "com.token-meter.menubar" in line
                ),
            )

    def test_install_refuses_to_send_the_token_to_another_accounts_listener(self):
        for platform in ("Darwin", "Linux"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                env, _install_root, _ = self.installer_environment(workspace, platform)
                env.pop("BASH_ENV", None)
                env["TEST_SERVER_OWNER_EXIT"] = "1"
                script = "install" if platform == "Darwin" else "install-linux"
                result = run_contained(["bash", str(ROOT / "scripts" / script)],
                                       capture_output=True, text=True, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("does not run under this account; the API token was not sent",
                              result.stdout + result.stderr)

    def test_macos_install_waits_for_slow_menubar_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, _ = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            env["TOKEN_METER_READINESS_TIMEOUT_SECONDS"] = "12"
            self.write_executable(
                workspace / "bin" / "curl",
                """#!/usr/bin/env bash
                if [[ "${*: -1}" == */health ]]; then
                  owned=false; [[ "$*" == *"runtime=$(cd "$TEST_INSTALL_ROOT" 2>/dev/null && pwd -P)"* ]] && owned=true
                  printf '{"ok": true, "state_ready": true, "runtime_matches": %s}\n' "$owned"
                else
                  timeout=0
                  while (($#)); do
                    if [[ "$1" == --max-time ]]; then timeout="$2"; shift; fi
                    shift
                  done
                  if (( timeout <= 5 )); then exit 28; fi
                  sleep 6
                  printf '{"ok": true}\n'
                fi
                """,
            )
            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "full\n")

    def test_linux_install_waits_for_slow_menubar_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, _ = self.installer_environment(workspace, "Linux")
            env["TOKEN_METER_READINESS_TIMEOUT_SECONDS"] = "12"
            self.write_executable(
                workspace / "bin" / "curl",
                """#!/usr/bin/env bash
                if [[ "${*: -1}" == */health ]]; then
                  owned=false; [[ "$*" == *"runtime=$(cd "$TEST_INSTALL_ROOT" 2>/dev/null && pwd -P)"* ]] && owned=true
                  printf '{"ok": true, "state_ready": true, "runtime_matches": %s}\n' "$owned"
                else
                  timeout=0
                  while (($#)); do
                    if [[ "$1" == --max-time ]]; then timeout="$2"; shift; fi
                    shift
                  done
                  if (( timeout <= 5 )); then exit 28; fi
                  sleep 6
                  printf '{"ok": true}\n'
                fi
                """,
            )
            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "full\n")

    def test_macos_install_rejects_invalid_menubar_json_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, _ = self.installer_environment(workspace, "Darwin")
            env.pop("BASH_ENV")
            self.write_executable(
                workspace / "bin" / "curl",
                """#!/usr/bin/env bash
                if [[ "${*: -1}" == */health ]]; then
                  owned=false; [[ "$*" == *"runtime=$(cd "$TEST_INSTALL_ROOT" 2>/dev/null && pwd -P)"* ]] && owned=true
                  printf '{"ok": true, "state_ready": true, "runtime_matches": %s}\n' "$owned"
                else
                  printf 'invalid json\n'
                fi
                """,
            )
            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install")],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("menu bar endpoint did not return valid JSON", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse((install_root / "INSTALL_MODE").exists())

    def test_linux_default_install_keeps_the_tray_companion(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, command_log = self.installer_environment(workspace, "Linux")
            env.pop("BASH_ENV")
            systemd_dir = Path(env["XDG_CONFIG_HOME"]) / "systemd" / "user"

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install-linux")],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((systemd_dir / "token-meter-server.service").is_file())
            self.assertTrue((systemd_dir / "token-meter-tray.service").is_file())
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "full\n")
            self.assert_plain_progress(result.stdout, menubar=False)
            self.assertIn(
                "is-active --quiet token-meter-tray.service",
                command_log.read_text(),
            )

    def test_macos_backend_only_install_skips_swift_and_removes_companion_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, command_log = self.installer_environment(workspace, "Darwin")
            launch_agents = Path(env["HOME"]) / "Library" / "LaunchAgents"
            launch_agents.mkdir(parents=True)
            (launch_agents / "com.token-meter.menubar.plist").write_text("old companion")

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install"), "--backend-only"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((launch_agents / "com.token-meter.server.plist").is_file())
            self.assertFalse((launch_agents / "com.token-meter.menubar.plist").exists())
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "backend-only\n")
            self.assertNotIn("bootstrap gui/", "\n".join(
                line for line in command_log.read_text().splitlines()
                if "com.token-meter.menubar" in line
            ))
            self.assertIn("Backend-only installation: native companion skipped.", result.stdout)

    def test_macos_main_install_preserves_and_replaces_a_clean_feature_managed_checkout(self):
        cases = (
            (False, False),
            (True, False),
            (True, True),
        )
        for advance_main, dangling_backup_collision in cases:
            with (
                self.subTest(
                    advance_main=advance_main,
                    dangling_backup_collision=dangling_backup_collision,
                ),
                tempfile.TemporaryDirectory() as tmp,
            ):
                workspace = Path(tmp)
                checkout, feature_revision, main_revision = self.feature_and_main_source_checkout(
                    workspace,
                    advance_main=advance_main,
                )
                env, install_root, _ = self.installer_environment(workspace, "Darwin")
                env.pop("TOKEN_METER_SOURCE_ROOT")

                feature_install = run_contained(
                    ["bash", str(checkout / "scripts" / "install"), "--backend-only"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(feature_install.returncode, 0, feature_install.stderr)

                backup_base = workspace / f"source-diverged-{feature_revision[:12]}"
                if dangling_backup_collision:
                    backup_base.symlink_to(workspace / "missing-backup-target")
                self.git("switch", "main", cwd=checkout)
                main_install = run_contained(
                    ["bash", str(checkout / "scripts" / "install"), "--backend-only"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )

                managed_source = workspace / "source"
                backup_source = Path(
                    f"{backup_base}-2" if dangling_backup_collision else backup_base
                )
                self.assertEqual(main_install.returncode, 0, main_install.stderr)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=managed_source), main_revision)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=backup_source), feature_revision)
                self.assertEqual(
                    (install_root / "SOURCE_CHECKOUT").read_text(),
                    f"{managed_source}\n",
                )
                self.assertIn("Preserved the divergent managed checkout at:", main_install.stdout)
                self.assertIn(str(backup_source), main_install.stdout)
                if dangling_backup_collision:
                    self.assertTrue(backup_base.is_symlink())

    def test_macos_failed_replacement_clone_restores_the_managed_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            checkout, feature_revision, _ = self.feature_and_main_source_checkout(
                workspace,
                advance_main=True,
            )
            env, _, _ = self.installer_environment(workspace, "Darwin")
            env.pop("TOKEN_METER_SOURCE_ROOT")
            feature_install = run_contained(
                ["bash", str(checkout / "scripts" / "install"), "--backend-only"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(feature_install.returncode, 0, feature_install.stderr)

            real_git = run_contained(
                ["bash", "-lc", "command -v git"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.write_executable(
                workspace / "bin" / "git",
                f"""
                #!/usr/bin/env bash
                if [[ "${{1:-}}" == "clone" && "${{*: -1}}" == "$TEST_FAIL_CLONE_TARGET" ]]; then
                  exit 97
                fi
                exec {real_git!r} "$@"
                """,
            )
            managed_source = workspace / "source"
            env["TEST_FAIL_CLONE_TARGET"] = str(managed_source)
            self.git("switch", "main", cwd=checkout)
            main_install = run_contained(
                ["bash", str(checkout / "scripts" / "install"), "--backend-only"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

            self.assertEqual(main_install.returncode, 1)
            self.assertIn("the original checkout was restored", main_install.stderr)
            self.assertEqual(self.git("rev-parse", "HEAD", cwd=managed_source), feature_revision)
            self.assertEqual(list(workspace.glob("source-diverged-*")), [])

    def test_macos_does_not_move_dirty_or_explicit_managed_checkouts(self):
        for checkout_kind in ("dirty-default", "explicit"):
            with self.subTest(checkout_kind=checkout_kind), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                checkout, feature_revision, _ = self.feature_and_main_source_checkout(
                    workspace,
                    advance_main=True,
                )
                env, _, _ = self.installer_environment(workspace, "Darwin")
                if checkout_kind == "explicit":
                    managed_source = workspace / "explicit-source"
                    env["TOKEN_METER_SOURCE_ROOT"] = str(managed_source)
                else:
                    managed_source = workspace / "source"
                    env.pop("TOKEN_METER_SOURCE_ROOT")
                feature_install = run_contained(
                    ["bash", str(checkout / "scripts" / "install"), "--backend-only"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(feature_install.returncode, 0, feature_install.stderr)

                if checkout_kind == "dirty-default":
                    (managed_source / "local-change").write_text("preserve\n")
                self.git("switch", "main", cwd=checkout)
                main_install = run_contained(
                    ["bash", str(checkout / "scripts" / "install"), "--backend-only"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )

                self.assertEqual(main_install.returncode, 1)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=managed_source), feature_revision)
                self.assertEqual(list(workspace.glob(f"{managed_source.name}-diverged-*")), [])
                if checkout_kind == "explicit":
                    self.assertIn("has diverged from the installed source", main_install.stderr)
                else:
                    self.assertIn("has local changes", main_install.stderr)
                    self.assertEqual(
                        (managed_source / "local-change").read_text(),
                        "preserve\n",
                    )

    def test_linux_backend_only_install_skips_tray_check_and_removes_tray_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env, install_root, command_log = self.installer_environment(workspace, "Linux")
            systemd_dir = Path(env["XDG_CONFIG_HOME"]) / "systemd" / "user"
            systemd_dir.mkdir(parents=True)
            (systemd_dir / "token-meter-tray.service").write_text("old companion")

            result = run_contained(
                ["bash", str(ROOT / "scripts" / "install-linux"), "--backend-only"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((systemd_dir / "token-meter-server.service").is_file())
            self.assertFalse((systemd_dir / "token-meter-tray.service").exists())
            self.assertEqual((install_root / "INSTALL_MODE").read_text(), "backend-only\n")
            self.assertNotIn("is-active --quiet token-meter-tray.service", command_log.read_text())
            self.assertIn("Backend-only installation: native companion skipped.", result.stdout)




@unittest.skipUnless(os.name == "posix", "POSIX shell integration")
class MacIndexPythonTests(unittest.TestCase):
    def test_launch_agent_selects_fixed_python_or_keeps_sequential_fallback(self):
        for fixed_available in (True, False):
            with self.subTest(fixed_available=fixed_available), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root = home / "runtime"
                (root / "scripts").mkdir(parents=True)
                (root / "scripts/install-launch-agent").write_bytes(
                    (ROOT / "scripts/install-launch-agent").read_bytes())
                (root / "meter.py").touch()
                # Real host candidates must not affect this isolated machine.
                package = root / "token_meter/services"
                package.mkdir(parents=True)
                if fixed_available:
                    (package / "indexing.py").write_bytes(
                        (ROOT / "token_meter/services/indexing.py").read_bytes())
                else:
                    (package / "indexing.py").write_text(
                        "def process_pool_supported(version): return False\n")
                fixed_probe = (
                    "from token_meter.services import indexing; import sys; "
                    "sys.version_info = (3, 9, 10); exec(sys.argv[1])"
                )
                fixed_command = (f"exec {shlex.quote(sys.executable)} -c "
                                 f'{shlex.quote(fixed_probe)} "$2"')
                old_bin, fixed_bin = home / "old", home / "fixed"
                old_bin.mkdir()
                fixed_bin.mkdir()
                for executable, body in (
                    (old_bin / "python3", "exit 1"),
                    (fixed_bin / "python3", fixed_command if fixed_available else "exit 1"),
                    (old_bin / "launchctl", "exit 0"),
                ):
                    executable.write_text("#!/bin/sh\n" + body + "\n")
                    executable.chmod(0o755)
                result = run_contained(
                    ["/bin/bash", str(root / "scripts/install-launch-agent"), "backend-only"],
                    env={**{k: v for k, v in os.environ.items() if k != "SHELL"},
                         "HOME": str(home),
                         "PATH": f"{old_bin}:{fixed_bin}:/usr/bin:/bin"},
                    cwd=root, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                plist = home / "Library/LaunchAgents/com.token-meter.server.plist"
                expected_bin = fixed_bin if fixed_available else old_bin
                with plist.open("rb") as handle:
                    self.assertEqual(plistlib.load(handle)["ProgramArguments"][0],
                                     str(expected_bin / "python3"))


@unittest.skipUnless(os.name == "posix", "POSIX shell integration")
class CodexHomeServiceEnvironmentTests(unittest.TestCase):
    """The background server must see a custom CODEX_HOME set at install time."""

    CODEX_HOME = "/Users/someone/My Codex & <state> %d \\ \"q\""

    def _stage(self, home, script, fakes):
        root = home / "runtime"
        (root / "scripts").mkdir(parents=True)
        (root / "scripts" / script).write_bytes((ROOT / "scripts" / script).read_bytes())
        (root / "meter.py").touch()
        bin_dir = home / "bin"
        bin_dir.mkdir()
        for name, body in fakes.items():
            path = bin_dir / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        return root, bin_dir

    def _run(self, home, root, bin_dir, script, codex_home, shell=None, extra_env=None,
             mode="backend-only"):
        # Keep the developer's own login shell out of these runs unless a test
        # passes a fake one.
        env = {key: value for key, value in os.environ.items()
               if key not in ("CODEX_HOME", "SHELL")}
        env.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                    "PATH": f"{bin_dir}:/usr/bin:/bin"})
        if codex_home is not None:
            env["CODEX_HOME"] = codex_home
        if shell is not None:
            env["SHELL"] = str(shell)
        env.update(extra_env or {})
        result = run_contained(["/bin/bash", str(root / "scripts" / script), mode],
                               env=env, cwd=root, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def _fake_shell(self, home, body, name="zsh"):
        # Installers call "$SHELL -l -i -c CMD"; a fake shell runs CMD with sh.
        shells = home / "shells"
        shells.mkdir(exist_ok=True)
        path = shells / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)
        return path

    def _recorded(self, home, root, script):
        record = root / "CODEX_HOME"
        recorded = record.read_text() if record.exists() else None
        if script == "install-launch-agent":
            with (home / "Library/LaunchAgents/com.token-meter.server.plist").open("rb") as handle:
                env = plistlib.load(handle).get("EnvironmentVariables")
            service = (env or {}).get("CODEX_HOME")
        else:
            unit = (home / ".config/systemd/user/token-meter-server.service").read_text()
            lines = [l for l in unit.splitlines() if l.startswith("Environment=")]
            service = lines[0][len('Environment="CODEX_HOME='):-1] if lines else None
        return recorded, service

    # The login-shell probe runs through the installer's python3.
    INSTALLERS = (
        ("install-launch-agent", {"python3": f'exec "{sys.executable}" "$@"',
                                  "launchctl": "exit 0"}),
        ("install-systemd-user", {"python3": f'exec "{sys.executable}" "$@"',
                                  "systemctl": "exit 0", "uname": "echo Linux"}),
    )

    def test_installers_read_codex_home_from_the_login_shell_when_unset(self):
        # A background update runs without the user's shell environment; the
        # login shell still knows the folder.
        body = 'echo "welcome banner"; export CODEX_HOME=/from/login/codex; eval "$4"; echo after'
        for script, fakes in self.INSTALLERS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, script, fakes)
                result = self._run(home, root, bin_dir, script, None,
                                   shell=self._fake_shell(home, body))
                self.assertEqual(self._recorded(home, root, script),
                                 ("/from/login/codex\n", "/from/login/codex"))
                self.assertIn("Using CODEX_HOME from your login shell.", result.stdout)

    def test_installers_prefer_the_environment_and_skip_unusable_shells(self):
        for script, fakes in self.INSTALLERS:
            with self.subTest(script=script, case="env wins"), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, script, fakes)
                probed = home / "probed"
                shell = self._fake_shell(home, f'touch "{probed}"; export CODEX_HOME=/other; eval "$4"')
                self._run(home, root, bin_dir, script, "/from/env", shell=shell)
                self.assertEqual(self._recorded(home, root, script), ("/from/env\n", "/from/env"))
                self.assertFalse(probed.exists())
            for case, name, body in (
                ("unknown shell", "nologin", 'export CODEX_HOME=/x; eval "$4"'),
                ("relative value", "zsh", 'export CODEX_HOME=relative/codex; eval "$4"'),
                ("unset in shell", "bash", 'unset CODEX_HOME; eval "$4"'),
                ("multi-line value", "zsh", "export CODEX_HOME='/a\n/b'; eval \"$4\""),
                ("failing shell", "zsh", 'exit 3'),
            ):
                with self.subTest(script=script, case=case), tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp)
                    root, bin_dir = self._stage(home, script, fakes)
                    self._run(home, root, bin_dir, script, None,
                              shell=self._fake_shell(home, body, name))
                    self.assertEqual(self._recorded(home, root, script), (None, None))
                    self.assertEqual((root / "CODEX_HOME_PROBED").exists(),
                                     case != "unknown shell")

    def test_a_hanging_login_shell_does_not_stall_the_install_or_outlive_it(self):
        script, fakes = self.INSTALLERS[0]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root, bin_dir = self._stage(home, script, fakes)
            pid_file = home / "child.pid"
            shell = self._fake_shell(home, f'sleep 60 & echo $! > "{pid_file}"; sleep 60')
            started = time.monotonic()
            self._run(home, root, bin_dir, script, None, shell=shell)
            self.assertLess(time.monotonic() - started, 12)
            self.assertEqual(self._recorded(home, root, script), (None, None))
            self.assertFalse(self._alive(int(pid_file.read_text())))
            # A shell that never answered does not use up the one update-time try.
            self.assertFalse((root / "CODEX_HOME_PROBED").exists())

    def test_the_probe_stops_background_children_and_runs_without_a_terminal(self):
        script, fakes = self.INSTALLERS[0]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root, bin_dir = self._stage(home, script, fakes)
            seen = home / "seen"
            body = (f'sleep 60 & echo $! > "{seen}.pid"; '
                    f'{{ pwd; ps -o tty= -p $$; }} > "{seen}"; '
                    'export CODEX_HOME=/from/login; eval "$4"')
            self._run(home, root, bin_dir, script, None, shell=self._fake_shell(home, body))
            cwd, tty = seen.read_text().splitlines()
            self.assertEqual(Path(cwd).resolve(), root.resolve())
            self.assertIn(tty.strip(), ("?", "??"))
            self.assertFalse(self._alive(int(Path(f"{seen}.pid").read_text())))

    def test_explicitly_empty_codex_home_skips_the_login_shell(self):
        for script, fakes in self.INSTALLERS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, script, fakes)
                shell = self._fake_shell(home, 'export CODEX_HOME=/from/login; eval "$4"')
                self._run(home, root, bin_dir, script, "", shell=shell)
                self.assertEqual(self._recorded(home, root, script), (None, None))

    def test_menubar_step_reuses_the_server_step_answer(self):
        # scripts/install calls the server step, then menubar-only; the second
        # call must write what the first recorded, not ask the shell again.
        for script, fakes in self.INSTALLERS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, script, fakes)
                for runner in ("run-menubar", "run-tray"):
                    (root / "scripts" / runner).write_text("#!/bin/sh\n")
                    (root / "scripts" / runner).chmod(0o755)
                (root / "CODEX_HOME").write_text("/from/server/step\n")
                probed = home / "probed"
                shell = self._fake_shell(home, f'touch "{probed}"; export CODEX_HOME=/other; eval "$4"')
                self._run(home, root, bin_dir, script, None, shell=shell, mode="menubar-only")
                self.assertFalse(probed.exists())
                self.assertEqual(self._recorded(home, root, script),
                                 ("/from/server/step\n", "/from/server/step"))

    def test_updates_keep_the_record_and_ask_the_login_shell_only_once(self):
        # An in-app update runs without CODEX_HOME (on Linux it starts from the
        # user manager's environment), so it keeps the recorded value, and with
        # nothing recorded it asks the shell once rather than on every update.
        updating = {"TOKEN_METER_UPDATING": "1"}
        for script, fakes in self.INSTALLERS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, script, fakes)
                probed = home / "probed"
                shell = self._fake_shell(home, f'touch "{probed}"; unset CODEX_HOME; eval "$4"')
                marker = root / "CODEX_HOME_PROBED"

                (root / "CODEX_HOME").write_text("/kept/codex\n")
                self._run(home, root, bin_dir, script, None, shell=shell, extra_env=updating)
                self.assertEqual(self._recorded(home, root, script), ("/kept/codex\n", "/kept/codex"))
                self.assertFalse(probed.exists())

                (root / "CODEX_HOME").unlink()
                self._run(home, root, bin_dir, script, None, shell=shell, extra_env=updating)
                self.assertTrue(probed.exists())
                self.assertTrue(marker.exists())
                self.assertEqual(self._recorded(home, root, script), (None, None))

                probed.unlink()
                self._run(home, root, bin_dir, script, None, shell=shell, extra_env=updating)
                self.assertFalse(probed.exists())

                # An install the user runs still asks, and a value removed from
                # the shell is cleared.
                (root / "CODEX_HOME").write_text("/stale\n")
                self._run(home, root, bin_dir, script, None, shell=shell)
                self.assertTrue(probed.exists())
                self.assertEqual(self._recorded(home, root, script), (None, None))

    def test_a_failing_python_leaves_the_install_running(self):
        for script, fakes in self.INSTALLERS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, script, {**fakes, "python3": "exit 1"})
                shell = self._fake_shell(home, 'export CODEX_HOME=/from/login; eval "$4"')
                self._run(home, root, bin_dir, script, None, shell=shell)
                self.assertEqual(self._recorded(home, root, script), (None, None))

    @staticmethod
    def _alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                               capture_output=True, text=True).stdout.strip()
        return bool(state) and not state.startswith("Z")

    def test_launch_agent_records_codex_home_only_when_set(self):
        for codex_home in (self.CODEX_HOME, None):
            with self.subTest(codex_home=codex_home), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, "install-launch-agent", {
                    "python3": "exit 1", "launchctl": "exit 0"})
                self._run(home, root, bin_dir, "install-launch-agent", codex_home)
                plist = home / "Library/LaunchAgents/com.token-meter.server.plist"
                with plist.open("rb") as handle:
                    loaded = plistlib.load(handle)
                if codex_home is None:
                    self.assertNotIn("EnvironmentVariables", loaded)
                else:
                    self.assertEqual(loaded["EnvironmentVariables"], {"CODEX_HOME": codex_home})
                self.assertTrue(loaded["RunAtLoad"])

    def test_installers_skip_relative_or_multiline_codex_home_and_expand_tilde(self):
        cases = (("relative/codex", None), ("/a\nExecStartPre=/bin/false", None),
                 ("/a\x01b", None), ("/a\rb", None),
                 ("~/alt-codex", "{home}/alt-codex"))
        for script, fakes in (
            ("install-launch-agent", {"python3": "exit 1", "launchctl": "exit 0"}),
            ("install-systemd-user", {"python3": "exit 0", "systemctl": "exit 0",
                                      "uname": "echo Linux"}),
        ):
            for value, expected in cases:
                with self.subTest(script=script, value=value), tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp)
                    root, bin_dir = self._stage(home, script, fakes)
                    self._run(home, root, bin_dir, script, value)
                    want = expected.format(home=home) if expected else None
                    if script == "install-launch-agent":
                        plist = home / "Library/LaunchAgents/com.token-meter.server.plist"
                        with plist.open("rb") as handle:
                            env = plistlib.load(handle).get("EnvironmentVariables")
                        self.assertEqual(env, {"CODEX_HOME": want} if want else None)
                    else:
                        unit = (home / ".config/systemd/user/token-meter-server.service").read_text()
                        self.assertNotIn("ExecStartPre", unit)
                        lines = [l for l in unit.splitlines() if l.startswith("Environment=")]
                        self.assertEqual(lines, [f'Environment="CODEX_HOME={want}"'] if want else [])

    def test_systemd_unit_records_escaped_codex_home_only_when_set(self):
        for codex_home in (self.CODEX_HOME, None):
            with self.subTest(codex_home=codex_home), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, "install-systemd-user", {
                    "python3": "exit 0", "systemctl": "exit 0", "uname": "echo Linux"})
                self._run(home, root, bin_dir, "install-systemd-user", codex_home)
                unit = (home / ".config/systemd/user/token-meter-server.service").read_text()
                lines = [line for line in unit.splitlines() if line.startswith("Environment=")]
                if codex_home is None:
                    self.assertEqual(lines, [])
                else:
                    self.assertEqual(lines, [
                        'Environment="CODEX_HOME=/Users/someone/My Codex & <state> %%d'
                        ' \\\\ \\"q\\""'])
                self.assertIn("ExecStart=", unit)

    def test_installers_record_codex_home_for_the_mcp_and_clear_a_stale_record(self):
        for script, fakes in (
            ("install-launch-agent", {"python3": "exit 1", "launchctl": "exit 0"}),
            ("install-systemd-user", {"python3": "exit 0", "systemctl": "exit 0",
                                      "uname": "echo Linux"}),
        ):
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                root, bin_dir = self._stage(home, script, fakes)
                record = root / "CODEX_HOME"
                self._run(home, root, bin_dir, script, self.CODEX_HOME)
                self.assertEqual(record.read_text(), self.CODEX_HOME + "\n")
                self._run(home, root, bin_dir, script, "relative/codex")
                self.assertFalse(record.exists())
                record.write_text("/stale\n")
                self._run(home, root, bin_dir, script, None)
                self.assertFalse(record.exists())
                # An unwritable record warns but does not stop the install.
                record.mkdir()
                (record / "keep").touch()
                self._run(home, root, bin_dir, script, self.CODEX_HOME)
                self.assertTrue(record.is_dir())


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(os.name == "posix", "POSIX process groups")
class ContainedRunTests(unittest.TestCase):
    """A script's background children must not outlive the test that started them."""

    def alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        # A killed child can linger as a zombie of init for a moment; treat that as gone.
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(state) and not state.startswith("Z")

    def wait_gone(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self.alive(pid):
            time.sleep(0.05)
        return not self.alive(pid)

    def test_background_children_are_killed_when_the_script_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            result = run_contained(
                ["bash", "-c", f"sleep 30 & echo $! > {shlex.quote(str(pidfile))}; exit 0"],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0)
            self.assertTrue(self.wait_gone(int(pidfile.read_text())))

    def test_background_children_are_killed_on_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            with self.assertRaises(subprocess.TimeoutExpired):
                run_contained(
                    ["bash", "-c", f"sleep 30 & echo $! > {shlex.quote(str(pidfile))}; sleep 30"],
                    capture_output=True, text=True, timeout=1,
                )
            self.assertTrue(self.wait_gone(int(pidfile.read_text())))
