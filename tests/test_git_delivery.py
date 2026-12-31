import datetime
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import meter
from token_meter.services import git_branches, git_delivery
from tests.dashboard_page import DASHBOARD_PAGE

_DASHBOARD_HELPERS = (
    r"^const f=n=>.*$",
    r"^const compactNumber=n=>.*$",
    r"^const money=n=>.*$",
    r"^const countWord=\(n,one,many=one\+'s'\)=>.*$",
)


def _extract_block(page, opening):
    """Return the balanced-brace source of a dashboard declaration."""
    start = page.index(opening)
    depth = 0
    for index in range(start, len(page)):
        if page[index] in "{[":
            depth += 1
        elif page[index] in "}]":
            depth -= 1
            if depth == 0:
                return page[start:index + 1]
    raise AssertionError("Unbalanced dashboard declaration: {}".format(opening))


def delivery_js(page, names, blocks=(), consts=()):
    """Assemble real dashboard source for a bounded Node behavior check."""
    parts = []
    for pattern in tuple(_DASHBOARD_HELPERS) + tuple(consts):
        match = re.search(pattern, page, re.MULTILINE)
        if match is None:
            raise AssertionError("Missing dashboard helper: {}".format(pattern))
        parts.append(match.group(0))
    for block in blocks:
        parts.append(_extract_block(page, block))
    for name in names:
        parts.append(_extract_block(page, "function {}(".format(name)))
    return "\n".join(parts)


def local_timestamp(day, hour=12):
    value = datetime.datetime.combine(
        datetime.date.fromisoformat(day), datetime.time(hour, 0),
    )
    return int(value.timestamp())


class GitDeliveryLedgerTests(unittest.TestCase):
    def test_salt_written_by_another_process_first_wins_without_error(self):
        # Server, MCP, and parallel test workers can create the ledger at once:
        # another process may store its salt just before this one writes.
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "delivery.sqlite3")
            real_connect = sqlite3.connect

            class RacingConnection:
                def __init__(self, *args, **kwargs):
                    self._connection = real_connect(*args, **kwargs)

                def __getattr__(self, name):
                    return getattr(self._connection, name)

                def __setattr__(self, name, value):
                    if name == "_connection":
                        object.__setattr__(self, name, value)
                    else:
                        setattr(self._connection, name, value)

                def execute(self, sql, *args):
                    if "INTO delivery_metadata" in sql:
                        with real_connect(path) as other:
                            other.execute(
                                "INSERT OR IGNORE INTO delivery_metadata (key, value) "
                                "VALUES ('salt', 'other-process-salt')"
                            )
                    return self._connection.execute(sql, *args)

            with mock.patch.object(git_delivery.sqlite3, "connect", RacingConnection):
                ledger = git_delivery.GitDeliveryLedger(path, "this-process-salt")
            self.assertEqual(ledger.salt, "other-process-salt")
            self.assertEqual(git_delivery.GitDeliveryLedger(path, "later").salt, "other-process-salt")

    def test_ledger_replaces_incompatible_unreleased_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "delivery.sqlite3"
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "CREATE TABLE delivery_observations "
                    "(repo_key TEXT, oid TEXT, pushed_at INTEGER)"
                )
                connection.execute(
                    "INSERT INTO delivery_observations VALUES ('old', 'raw-oid', 1)"
                )

            ledger = meter.GitDeliveryLedger(str(path), "test-salt")
            inserted = ledger.record(
                "repo-key", "object-key", local_timestamp("2026-09-03"), 4, 2,
            )

            self.assertTrue(inserted)
            self.assertEqual(len(ledger.rows()), 1)
            self.assertEqual(ledger.rows()[0]["object_key"], "object-key")

    def test_daily_rows_count_one_commit_per_recorded_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = meter.GitDeliveryLedger(
                str(Path(tmp) / "delivery.sqlite3"), "test-salt",
            )
            for index in range(3):
                ledger.record(
                    "repo-key", f"object-{index}",
                    local_timestamp("2026-09-03"), 10, 5,
                )
            # A duplicate object must not inflate the commit count.
            ledger.record(
                "repo-key", "object-0", local_timestamp("2026-09-03"), 10, 5,
            )
            ledger.record(
                "repo-key", "object-late", local_timestamp("2026-09-04"), 1, 1,
            )

            rows = ledger.daily_rows(["repo-key"], "2026-09-03", "2026-09-04")

        self.assertEqual(
            [(row["day"], row["commits"], row["added"], row["deleted"])
             for row in rows],
            [("2026-09-03", 3, 30, 15), ("2026-09-04", 1, 1, 1)],
        )

    def test_ledger_persists_only_hashed_keys_and_numeric_delivery_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "delivery.sqlite3"
            ledger = meter.GitDeliveryLedger(str(path), "test-salt")

            inserted = ledger.record(
                "repo-key", "object-key", local_timestamp("2026-09-03"), 12, 4,
            )

            self.assertTrue(inserted)
            self.assertEqual(ledger.rows(), [{
                "repo_key": "repo-key",
                "object_key": "object-key",
                "observed_at": local_timestamp("2026-09-03"),
                "day": "2026-09-03",
                "added": 12,
                "deleted": 4,
            }])
            with sqlite3.connect(path) as connection:
                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(delivery_observations)"
                    )
                }
            self.assertEqual(columns, {
                "repo_key", "object_key", "observed_at", "day", "added", "deleted",
            })
            self.assertTrue({"path", "remote", "branch", "email", "message"}.isdisjoint(columns))

    def test_ledger_rejects_invalid_line_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = meter.GitDeliveryLedger(
                str(Path(tmp) / "delivery.sqlite3"), "test-salt",
            )

            for invalid in (-1, 1.2, float("inf"), True):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    ledger.record("repo-key", "object-key", 1, invalid, 0)

    def test_clear_removes_evidence_and_records_a_history_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = meter.GitDeliveryLedger(
                str(Path(tmp) / "delivery.sqlite3"), "test-salt",
            )
            ledger.record("repo-key", "object-key", 100, 4, 1)

            ledger.clear(200)

            self.assertEqual(ledger.rows(), [])
            self.assertEqual(ledger.baseline_at(), 200)

    def test_coalesce_preserves_canonical_conflicts_and_moves_legacy_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = meter.GitDeliveryLedger(
                str(Path(tmp) / "delivery.sqlite3"), "test-salt",
            )
            # Local noon, so the recorded day is stable in every host timezone.
            observed = local_timestamp("2026-09-03")
            ledger.record("legacy", "shared", observed, 8, 2)
            ledger.record("legacy", "legacy-only", observed, 6, 1)
            ledger.record("canonical", "shared", observed, 3, 4)
            ledger.map_project("legacy-project", "legacy")
            ledger.set_repository_coverage("legacy", True, 100, partial=True)
            ledger.set_repository_coverage("canonical", False, 200, partial=False)

            ledger.coalesce_repository("legacy", "canonical")

            self.assertEqual(ledger.rows(), [
                {"repo_key": "canonical", "object_key": "legacy-only", "observed_at": observed,
                 "day": "2026-09-03", "added": 6, "deleted": 1},
                {"repo_key": "canonical", "object_key": "shared", "observed_at": observed,
                 "day": "2026-09-03", "added": 3, "deleted": 4},
            ])
            self.assertEqual(ledger.repo_key_for_project("legacy-project"), "canonical")
            self.assertTrue(ledger.has_seen("canonical", "legacy-only"))
            self.assertTrue(ledger.has_seen("canonical", "shared"))
            self.assertEqual(ledger.repository_coverage("canonical"), {
                "measured": True, "partial": True, "checked_at": 200,
            })


class GitDeliveryScannerTests(unittest.TestCase):
    def test_subprocess_runner_supplies_a_system_path_for_launch_agents(self):
        completed = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch(
            "token_meter.services.git_delivery.subprocess.run",
            return_value=completed,
        ) as run:
            meter.GitDeliveryService._subprocess_runner(
                ["git", "--version"], timeout=1,
            )

        self.assertEqual(run.call_args.kwargs["env"]["PATH"], os.defpath)

    def test_subprocess_runner_hides_windows_console(self):
        completed = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch(
            "token_meter.platforms.registry.sys.platform", "win32",
        ), mock.patch(
            "token_meter.services.git_delivery.subprocess.run",
            return_value=completed,
        ) as run:
            meter.GitDeliveryService._subprocess_runner(
                ["git", "--version"], timeout=1,
            )

        self.assertEqual(
            run.call_args.kwargs.get("creationflags"), 0x08000000,
        )
        self.assertTrue(run.call_args.kwargs.get("close_fds", False))

    def test_last_month_window_is_previous_calendar_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-03-15"), salt="test-salt",
            )
            current, previous = service._windows("last_month")

        D = datetime.date
        self.assertEqual(current, (D(2026, 2, 1), D(2026, 2, 28)))
        self.assertEqual(previous, (D(2026, 1, 1), D(2026, 1, 31)))

    def test_month_window_is_month_to_date_with_equal_elapsed_prior(self):
        D = datetime.date
        for today, current, previous in (
            ("2026-03-15", (D(2026, 3, 1), D(2026, 3, 15)),
             (D(2026, 2, 1), D(2026, 2, 15))),
            # A prior month shorter than the elapsed span stops at its last day.
            ("2026-03-31", (D(2026, 3, 1), D(2026, 3, 31)),
             (D(2026, 2, 1), D(2026, 2, 28))),
            ("2026-01-01", (D(2026, 1, 1), D(2026, 1, 1)),
             (D(2025, 12, 1), D(2025, 12, 1))),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                service = meter.GitDeliveryService(
                    str(Path(tmp) / "delivery.sqlite3"),
                    now=lambda today=today: local_timestamp(today),
                    salt="test-salt",
                )
                self.assertEqual(service._windows("month"), (current, previous))

    def test_scan_limits_generator_candidates_without_losing_limit_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            service._scan_candidate = mock.Mock(
                side_effect=lambda _candidate, _checked_at, remaining: (
                    0, 0, "ready", True, False, remaining,
                )
            )
            candidates = (
                {"root": f"/repo-{index}", "project": f"repo-{index}"}
                for index in range(git_delivery.MAX_REPOSITORIES + 1)
            )

            result = service.scan(candidates)

        self.assertEqual(
            service._scan_candidate.call_count, git_delivery.MAX_REPOSITORIES,
        )
        self.assertEqual(
            result["coverage"]["repositories"], git_delivery.MAX_REPOSITORIES,
        )
        self.assertIn("repository_limit", result["coverage"]["codes"])

    def test_actual_git_push_is_observed_locally_without_network_or_gh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Alice"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "config", "user.email", "alice@example.com",
            ], check=True)
            (repo / "app.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "first"], check=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-M", "main"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "remote", "add", "origin", str(remote),
            ], check=True)
            subprocess.run([
                "git", "-C", str(repo), "push", "-qu", "origin", "main",
            ], check=True)
            service = meter.GitDeliveryService(
                str(root / "delivery.sqlite3"), now=lambda: local_timestamp("2026-09-04"),
                salt="test-salt",
            )

            result = service.scan([{"root": str(repo), "project": "repo · a1b2c3"}])
            repeated = service.scan([{"root": str(repo), "project": "repo · a1b2c3"}])

            self.assertEqual(result["new_added"], 3)
            self.assertEqual(result["new_deleted"], 0)
            self.assertEqual(result["new_changed_lines"], 3)
            self.assertEqual(repeated["new_changed_lines"], 0)
            self.assertEqual(result["coverage"]["measured"], 1)
            self.assertNotIn("gh", json.dumps(result))
            self.assertNotIn(str(repo), json.dumps(result))

    def test_linked_worktree_preserves_the_main_worktree_ledger_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            linked = root / "linked-worktree"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Alice"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "config", "user.email", "alice@example.com",
            ], check=True)
            (repo / "README").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "worktree", "add", "-q", "-b", "linked", str(linked),
            ], check=True)
            service = meter.GitDeliveryService(
                str(root / "delivery.sqlite3"), now=lambda: local_timestamp("2026-09-04"),
                salt="test-salt",
            )

            service.scan([
                {"root": str(repo), "project": "repo · 111111"},
                {"root": str(linked), "project": "linked-worktree · 222222"},
            ])

            main_top = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "--show-toplevel"], text=True,
            ).strip()
            main_key = service.ledger.repo_key_for_project(service._hash(str(repo)))
            linked_key = service.ledger.repo_key_for_project(service._hash(str(linked)))
            self.assertEqual(main_key, service._hash(main_top))
            self.assertEqual(linked_key, main_key)

    def test_privacy_protected_roots_keep_only_installer_indexed_keys_when_git_is_denied(self):
        def denied(_argv, **_kwargs):
            return {"returncode": 128, "stdout": ""}

        with tempfile.TemporaryDirectory() as tmp:
            protected = Path(tmp) / "protected"
            indexed = Path(tmp) / "indexed"
            readable = Path(tmp) / "readable"
            for path in (protected, indexed, readable):
                path.mkdir()
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"), runner=denied,
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            service.ledger.map_project(service._hash(str(indexed)), "canonical-key")
            real_scandir = os.scandir

            def scandir(path):
                if str(path) in (str(protected), str(indexed)):
                    raise PermissionError(1, "Operation not permitted")
                return real_scandir(path)

            with mock.patch("token_meter.services.git_delivery.os.scandir", side_effect=scandir):
                protected_key = service.repository_key(str(protected))
                indexed_key = service.repository_key(str(indexed))
                readable_key = service.repository_key(str(readable))

        self.assertEqual(protected_key, "")
        self.assertEqual(indexed_key, "canonical-key")
        self.assertEqual(readable_key, "")

    def test_repository_roots_are_cached_per_path_until_the_path_disappears(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            linked = root / "linked-worktree"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Alice"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "config", "user.email", "alice@example.com",
            ], check=True)
            (repo / "README").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "worktree", "add", "-q", "-b", "linked", str(linked),
            ], check=True)
            calls = []

            def runner(argv, **kwargs):
                calls.append(tuple(argv[3:]))
                return meter.GitDeliveryService._subprocess_runner(argv, **kwargs)

            service = meter.GitDeliveryService(
                str(root / "delivery.sqlite3"), runner=runner,
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )

            first = service.repository_key(str(linked))
            first_calls = len(calls)
            repeated = service.repository_key(str(linked))
            main_key = service.repository_key(str(repo))

            self.assertTrue(first)
            self.assertGreater(first_calls, 0)
            self.assertEqual(repeated, first)
            self.assertEqual(main_key, first)
            self.assertEqual(len(calls), first_calls + 2)

            subprocess.run([
                "git", "-C", str(repo), "worktree", "remove", "--force", str(linked),
            ], check=True)
            calls.clear()

            self.assertEqual(service.repository_key(str(repo)), main_key)
            self.assertEqual(calls, [])
            self.assertEqual(service.repository_key(str(linked)), "")
            self.assertEqual(calls, [("rev-parse", "--show-toplevel")])

    def test_separate_git_dir_preserves_the_worktree_ledger_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            metadata = root / "metadata" / ".git"
            metadata.parent.mkdir()
            subprocess.run([
                "git", "init", "-q", "--separate-git-dir", str(metadata), str(repo),
            ], check=True)
            subprocess.run([
                "git", "-C", str(repo), "config", "user.email", "alice@example.com",
            ], check=True)
            service = meter.GitDeliveryService(
                str(root / "delivery.sqlite3"), now=lambda: local_timestamp("2026-09-04"),
                salt="test-salt",
            )

            service.scan([{"root": str(repo), "project": "repo · 111111"}])

            top_level = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "--show-toplevel"], text=True,
            ).strip()
            repo_key = service.ledger.repo_key_for_project(service._hash(str(repo)))
            self.assertEqual(repo_key, service._hash(top_level))

    def test_linked_worktree_coalesces_legacy_evidence_without_double_counting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            linked = root / "linked-worktree"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Alice"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "config", "user.email", "alice@example.com",
            ], check=True)
            (repo / "README").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
            subprocess.run([
                "git", "-C", str(repo), "worktree", "add", "-q", "-b", "linked", str(linked),
            ], check=True)
            service = meter.GitDeliveryService(
                str(root / "delivery.sqlite3"), now=lambda: local_timestamp("2026-09-04"),
                salt="test-salt",
            )
            linked_top = subprocess.check_output(
                ["git", "-C", str(linked), "rev-parse", "--show-toplevel"], text=True,
            ).strip()
            main_top = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "--show-toplevel"], text=True,
            ).strip()
            legacy_key = service._hash(linked_top)
            canonical_key = service._hash(main_top)
            object_key = service._hash("seed-object")
            label = "linked-worktree · 111111"
            service.ledger.record(legacy_key, object_key, local_timestamp("2026-09-03"), 6, 2)
            service.ledger.map_project(service._hash(str(linked)), legacy_key)
            service.ledger.set_repository_coverage(
                legacy_key, True, local_timestamp("2026-09-03"),
            )

            service.scan([{"root": str(linked), "project": label}])
            service.ledger.set_repository_coverage(
                canonical_key, True, local_timestamp("2026-09-04"),
            )
            payload = service.query(
                label, "7", [], [label], [{"root": str(linked), "project": label}],
            )

            self.assertEqual(service.ledger.rows(), [{
                "repo_key": canonical_key, "object_key": object_key,
                "observed_at": local_timestamp("2026-09-03"), "day": "2026-09-03",
                "added": 6, "deleted": 2,
            }])
            self.assertFalse(service.ledger.record(
                canonical_key, object_key, local_timestamp("2026-09-03"), 60, 20,
            ))
            self.assertEqual(payload["overall"]["changed_lines"], 8)

    def test_scan_uses_only_local_read_only_git_commands_and_matching_identity(self):
        first_oid = "a" * 40
        second_oid = "b" * 40
        calls = []

        def runner(argv, **_kwargs):
            calls.append(tuple(argv))
            args = tuple(argv[argv.index("-C") + 2:])
            if args == ("rev-parse", "--show-toplevel"):
                return {"returncode": 0, "stdout": "/repo\n"}
            if args == ("rev-parse", "--git-common-dir"):
                return {"returncode": 0, "stdout": ".git\n"}
            if args == ("config", "--get", "user.email"):
                return {"returncode": 0, "stdout": "Alice@Example.com\n"}
            if args[0] == "for-each-ref":
                return {"returncode": 0, "stdout": "refs/remotes/origin/main\n"}
            if args[0:2] == ("reflog", "show"):
                return {"returncode": 0, "stdout": (
                    f"{second_oid}\x00update by push\x00origin/main@{{1788445800}}\n"
                    f"{first_oid}\x00update by push\x00origin/main@{{1788359400}}\n"
                )}
            if args[0] == "rev-list":
                tip = args[-1] if not args[-1].startswith("^") else args[-2]
                return {"returncode": 0, "stdout": f"{tip}\n"}
            if args[0:3] == ("show", "-s", "--format=%ae%x00%P"):
                email = "alice@example.com" if args[-1] == second_oid else "bob@example.com"
                return {"returncode": 0, "stdout": f"{email}\x00{'1' * 40}\n"}
            if args[0:3] == ("show", "--numstat", "--format="):
                return {"returncode": 0, "stdout": "10\t4\tsrc/app.py\n-\t-\tasset.png\n"}
            raise AssertionError(f"Unexpected Git command: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"), runner=runner,
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            result = service.scan([{"root": "/repo", "project": "repo · a1b2c3"}])

        self.assertEqual(result["new_changed_lines"], 14)
        flattened = {word for call in calls for word in call}
        self.assertTrue({"fetch", "pull", "push", "checkout", "switch", "reset", "prune"}.isdisjoint(flattened))
        self.assertNotIn("ls-remote", flattened)
        self.assertNotIn("Alice@Example.com", json.dumps(result))
        self.assertNotIn(second_oid, json.dumps(result))

    def test_missing_repository_or_identity_is_partial_not_measured_zero(self):
        def runner(argv, **_kwargs):
            args = tuple(argv[argv.index("-C") + 2:])
            if args == ("rev-parse", "--show-toplevel"):
                return {"returncode": 0, "stdout": "/repo\n"}
            if args == ("rev-parse", "--git-common-dir"):
                return {"returncode": 0, "stdout": ".git\n"}
            if args == ("config", "--get", "user.email"):
                return {"returncode": 1, "stdout": ""}
            if args == ("config", "--global", "--get", "user.email"):
                return {"returncode": 1, "stdout": ""}
            raise AssertionError(f"Unexpected Git command: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"), runner=runner,
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            result = service.scan([{"root": "/repo", "project": "repo · a1b2c3"}])

        self.assertEqual(result["coverage"]["measured"], 0)
        self.assertEqual(result["coverage"]["partial"], 1)
        self.assertIn("identity_unavailable", result["coverage"]["codes"])

    def test_empty_push_reflog_is_partial_not_measured_zero(self):
        oid = "a" * 40

        def runner(argv, **_kwargs):
            args = tuple(argv[argv.index("-C") + 2:])
            if args == ("rev-parse", "--show-toplevel"):
                return {"returncode": 0, "stdout": "/repo\n"}
            if args == ("rev-parse", "--git-common-dir"):
                return {"returncode": 0, "stdout": ".git\n"}
            if args == ("config", "--get", "user.email"):
                return {"returncode": 0, "stdout": "alice@example.com\n"}
            if args[0] == "for-each-ref":
                return {"returncode": 0, "stdout": "refs/remotes/origin/main\n"}
            if args[0:2] == ("reflog", "show"):
                return {
                    "returncode": 0,
                    "stdout": f"{oid}\x00fetch\x00origin/main@{{100}}\n",
                }
            raise AssertionError(f"Unexpected Git command: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"), runner=runner,
                now=lambda: 200, salt="test-salt",
            )
            result = service.scan([{"root": "/repo", "project": "repo · a1b2c3"}])
            payload = service.query(
                "repo · a1b2c3", "7", [], ["repo · a1b2c3"],
                [{"root": "/repo", "project": "repo · a1b2c3"}],
            )

        self.assertEqual(result["coverage"]["measured"], 0)
        self.assertEqual(result["coverage"]["partial"], 1)
        self.assertIn("no_push_history", result["coverage"]["codes"])
        self.assertFalse(payload["overall"]["availability"]["code_pushed"])

    def test_clear_baselines_old_reflogs_and_only_later_pushes_reappear(self):
        old_oid = "a" * 40
        new_oid = "b" * 40
        clock = [150]
        reflog = [
            f"{old_oid}\x00update by push\x00origin/main@{{100}}",
        ]

        def runner(argv, **_kwargs):
            args = tuple(argv[argv.index("-C") + 2:])
            if args == ("rev-parse", "--show-toplevel"):
                return {"returncode": 0, "stdout": "/repo\n"}
            if args == ("rev-parse", "--git-common-dir"):
                return {"returncode": 0, "stdout": ".git\n"}
            if args == ("config", "--get", "user.email"):
                return {"returncode": 0, "stdout": "alice@example.com\n"}
            if args[0] == "for-each-ref":
                return {"returncode": 0, "stdout": "refs/remotes/origin/main\n"}
            if args[0:2] == ("reflog", "show"):
                return {"returncode": 0, "stdout": "\n".join(reflog) + "\n"}
            if args[0] == "rev-list":
                return {"returncode": 0, "stdout": args[-2 if args[-1].startswith("^") else -1] + "\n"}
            if args[0:3] == ("show", "-s", "--format=%ae%x00%P"):
                return {"returncode": 0, "stdout": "alice@example.com\x00" + "1" * 40 + "\n"}
            if args[0:3] == ("show", "--numstat", "--format="):
                return {"returncode": 0, "stdout": "4\t1\tapp.py\n"}
            raise AssertionError(f"Unexpected Git command: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"), runner=runner,
                now=lambda: clock[0], salt="test-salt",
            )
            candidates = [{"root": "/repo", "project": "repo · a1b2c3"}]
            self.assertEqual(service.scan(candidates)["new_changed_lines"], 5)

            clock[0] = 200
            service.clear()
            self.assertEqual(service.scan(candidates)["new_changed_lines"], 0)
            self.assertEqual(service.ledger.rows(), [])

            reflog.insert(0, f"{new_oid}\x00update by push\x00origin/main@{{300}}")
            clock[0] = 350
            self.assertEqual(service.scan(candidates)["new_changed_lines"], 5)
            self.assertEqual(len(service.ledger.rows()), 1)


def _ref_runner(tracked=(), recent=(), pushes=None, calls=None, recent_code=0,
                commits=None, tracked_raw=None, failing=(), git_calls=None):
    """Fake read-only Git with separate tracked and recently updated remote refs."""
    pushes = pushes or {}
    commits = commits or {}

    def runner(argv, **_kwargs):
        root = argv[argv.index("-C") + 1]
        args = tuple(argv[argv.index("-C") + 2:])
        if git_calls is not None:
            git_calls.append(args[0])
        if args == ("rev-parse", "--show-toplevel"):
            return {"returncode": 0, "stdout": f"{root}\n"}
        if args == ("rev-parse", "--git-common-dir"):
            return {"returncode": 0, "stdout": ".git\n"}
        if args == ("config", "--get", "user.email"):
            return {"returncode": 0, "stdout": "alice@example.com\n"}
        if args[0] == "for-each-ref" and args[-1] == "refs/heads":
            if tracked_raw is not None:
                return {"returncode": 0, "stdout": tracked_raw}
            return {"returncode": 0, "stdout": "".join(
                f"{ref}\x00{ref}\n" for ref in tracked
            )}
        if args[0] == "for-each-ref" and args[-1] == "refs/remotes":
            if recent_code:
                return {"returncode": recent_code, "stdout": ""}
            return {"returncode": 0, "stdout": "".join(f"{ref}\n" for ref in recent)}
        if args[0:2] == ("reflog", "show"):
            ref = args[-1]
            if calls is not None:
                calls.append((root, ref))
            if ref in failing:
                return {"returncode": 128, "stdout": ""}
            oid = pushes.get((root, ref)) or pushes.get(ref)
            if oid:
                return {"returncode": 0, "stdout": (
                    f"{oid}\x00update by push\x00{ref}@{{150}}\n"
                )}
            return {"returncode": 0, "stdout": f"{'f' * 40}\x00fetch\x00{ref}@{{100}}\n"}
        if args[0] == "rev-list":
            tip = args[-1] if not args[-1].startswith("^") else args[-2]
            return {"returncode": 0, "stdout": "".join(
                f"{oid}\n" for oid in commits.get(tip, (tip,))
            )}
        if args[0:3] == ("show", "-s", "--format=%ae%x00%P"):
            return {"returncode": 0, "stdout": f"alice@example.com\x00{'1' * 40}\n"}
        if args[0:3] == ("show", "--numstat", "--format="):
            return {"returncode": 0, "stdout": "2\t1\tsrc/app.py\n"}
        raise AssertionError(f"Unexpected Git command: {argv}")

    return runner


class GitDeliveryRemoteRefSelectionTests(unittest.TestCase):
    def service(self, tmp, runner):
        return meter.GitDeliveryService(
            str(Path(tmp) / "delivery.sqlite3"), runner=runner,
            now=lambda: 200, salt="test-salt",
        )

    def test_push_on_a_branch_beyond_256_alphabetical_remote_refs_is_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            repo = root / "repo"
            git = lambda *args: subprocess.run(
                ["git", "-C", str(repo), *args], check=True,
                capture_output=True, text=True,
            )
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            git("config", "user.name", "Alice")
            git("config", "user.email", "alice@example.com")
            (repo / "app.py").write_text("one\n", encoding="utf-8")
            git("add", "app.py")
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-qm", "seed"], check=True,
                env={**os.environ, "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"},
            )
            seed = git("rev-parse", "HEAD").stdout.strip()
            git("remote", "add", "origin", str(remote))
            subprocess.run(
                ["git", "-C", str(repo), "update-ref", "--stdin"], check=True,
                input="".join(
                    f"create refs/remotes/origin/feature-{index:03d} {seed}\n"
                    for index in range(git_delivery.MAX_REMOTE_REFS + 44)
                ),
                text=True,
            )
            git("checkout", "-qb", "zz-agent")
            (repo / "app.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
            git("commit", "-qam", "agent work")
            git("push", "-qu", "origin", "zz-agent")
            service = meter.GitDeliveryService(
                str(root / "delivery.sqlite3"), now=lambda: local_timestamp("2026-09-04"),
                salt="test-salt",
            )

            result = service.scan([{"root": str(repo), "project": "repo · a1b2c3"}])

        self.assertGreater(result["new_changed_lines"], 0)
        self.assertEqual(result["coverage"]["codes"], ["ready"])
        self.assertEqual(result["coverage"]["partial"], 0)

    def test_spare_recent_refs_beyond_the_budget_do_not_mark_coverage_partial(self):
        tracked = ("refs/remotes/origin/agent",)
        recent = tuple(
            f"refs/remotes/origin/other-{index:03d}"
            for index in range(git_delivery.MAX_REMOTE_REFS)
        )
        runner = _ref_runner(tracked=tracked, recent=recent, pushes={tracked[0]: "a" * 40})
        with tempfile.TemporaryDirectory() as tmp:
            result = self.service(tmp, runner).scan([{"root": "/repo", "project": "p"}])

        self.assertEqual(result["new_changed_lines"], 3)
        self.assertEqual(result["coverage"]["codes"], ["ready"])
        self.assertEqual(result["coverage"]["partial"], 0)

    def test_already_counted_pushes_are_not_walked_again(self):
        ref = "refs/remotes/origin/main"
        git_calls = []
        runner = _ref_runner(recent=(ref,), pushes={ref: "a" * 40}, git_calls=git_calls)
        with tempfile.TemporaryDirectory() as tmp:
            service = self.service(tmp, runner)
            first = service.scan([{"root": "/repo", "project": "p"}])
            git_calls.clear()
            second = service.scan([{"root": "/repo", "project": "p"}])

        self.assertEqual(first["new_changed_lines"], 3)
        self.assertEqual(second["new_changed_lines"], 0)
        self.assertEqual(second["coverage"]["codes"], ["ready"])
        self.assertNotIn("rev-list", git_calls)
        self.assertNotIn("show", git_calls)

    def test_commit_that_fails_to_read_is_retried_on_the_next_pass(self):
        ref = "refs/remotes/origin/main"
        middle, tip = "e" * 40, "a" * 40
        base = _ref_runner(recent=(ref,), pushes={ref: tip}, commits={tip: (middle, tip)})
        failures = [1]

        def runner(argv, **kwargs):
            if argv[-1] == middle and "--numstat" in argv and failures[0]:
                failures[0] -= 1
                return {"returncode": 128, "stdout": ""}
            return base(argv, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            service = self.service(tmp, runner)
            first = service.scan([{"root": "/repo", "project": "p"}])
            second = service.scan([{"root": "/repo", "project": "p"}])

        self.assertEqual(first["coverage"]["codes"], ["scan_limited"])
        self.assertEqual(first["new_changed_lines"] + second["new_changed_lines"], 6)
        self.assertEqual(second["coverage"]["codes"], ["ready"])

    def test_unreadable_tracked_branch_is_scan_limited_not_no_push_history(self):
        ref = "refs/remotes/origin/agent"
        runner = _ref_runner(tracked=(ref,), failing=(ref,))
        with tempfile.TemporaryDirectory() as tmp:
            result = self.service(tmp, runner).scan([{"root": "/repo", "project": "p"}])

        self.assertEqual(result["coverage"]["codes"], ["scan_limited"])
        self.assertEqual(result["coverage"]["partial"], 1)

    def test_local_upstreams_and_missing_push_targets_are_ignored(self):
        ref = "refs/remotes/origin/agent"
        calls = []
        runner = _ref_runner(
            tracked_raw=(
                f"{ref}\x00\n"
                "refs/heads/main\x00refs/heads/main\n"
                "\x00\n"
                f"\x00{ref}\n"
            ),
            pushes={ref: "a" * 40}, calls=calls,
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = self.service(tmp, runner).scan([{"root": "/repo", "project": "p"}])

        self.assertEqual([ref_name for _root, ref_name in calls], [ref])
        self.assertEqual(result["new_changed_lines"], 3)
        self.assertEqual(result["coverage"]["codes"], ["ready"])

    def test_recently_updated_branch_without_upstream_is_counted(self):
        oid = "a" * 40
        runner = _ref_runner(
            recent=("refs/remotes/origin/pushed-by-refspec",),
            pushes={"refs/remotes/origin/pushed-by-refspec": oid},
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = self.service(tmp, runner).scan([{"root": "/repo", "project": "p"}])

        self.assertEqual(result["new_changed_lines"], 3)
        self.assertEqual(result["coverage"]["codes"], ["ready"])

    def test_tracked_branches_beyond_the_budget_rotate_until_every_one_is_checked(self):
        tracked = tuple(f"refs/remotes/origin/t-{index:03d}" for index in range(400))
        calls = []
        runner = _ref_runner(tracked=tracked, calls=calls)
        with tempfile.TemporaryDirectory() as tmp:
            service = self.service(tmp, runner)
            passes = []
            for _ in range(3):
                calls.clear()
                result = service.scan([{"root": "/repo", "project": "p"}])
                passes.append(({ref for _root, ref in calls}, result["coverage"]))

        active = set(tracked[:git_delivery.MAX_ACTIVE_REMOTE_REFS])
        for scanned, _coverage in passes:
            self.assertLessEqual(len(scanned), git_delivery.MAX_REMOTE_REFS)
            self.assertTrue(active <= scanned)
        self.assertEqual(set().union(*(scanned for scanned, _ in passes)), set(tracked))
        self.assertEqual(passes[0][1]["codes"], ["scan_limited"])
        self.assertEqual(passes[0][1]["partial"], 1)
        self.assertEqual(passes[2][1]["codes"], ["no_push_history"])

    def test_deferred_push_is_counted_on_a_later_pass(self):
        tracked = tuple(f"refs/remotes/origin/t-{index:03d}" for index in range(300))
        runner = _ref_runner(tracked=tracked, pushes={tracked[-1]: "c" * 40})
        with tempfile.TemporaryDirectory() as tmp:
            service = self.service(tmp, runner)
            first = service.scan([{"root": "/repo", "project": "p"}])
            second = service.scan([{"root": "/repo", "project": "p"}])

        self.assertEqual(first["new_changed_lines"], 0)
        self.assertEqual(first["coverage"]["codes"], ["scan_limited"])
        self.assertEqual(second["new_changed_lines"], 3)
        self.assertEqual(second["coverage"]["codes"], ["ready"])

    def test_recent_ref_query_failure_keeps_tracked_branches_and_marks_partial(self):
        ref = "refs/remotes/origin/agent"
        runner = _ref_runner(tracked=(ref,), pushes={ref: "d" * 40}, recent_code=128)
        with tempfile.TemporaryDirectory() as tmp:
            result = self.service(tmp, runner).scan([{"root": "/repo", "project": "p"}])

        self.assertEqual(result["new_changed_lines"], 3)
        self.assertEqual(result["coverage"]["codes"], ["scan_limited"])
        self.assertEqual(result["coverage"]["partial"], 1)

    def test_already_counted_commits_do_not_consume_the_scan_commit_budget(self):
        ref = "refs/remotes/origin/main"
        first_tip, second_tip = "a" * 40, "b" * 40
        runner = _ref_runner(
            recent=(ref,),
            pushes={("/repo-1", ref): first_tip, ("/repo-2", ref): second_tip},
            commits={first_tip: (first_tip, "e" * 40)},
        )
        candidates = [
            {"root": "/repo-1", "project": "one"},
            {"root": "/repo-2", "project": "two"},
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            git_delivery, "MAX_COMMITS_PER_SCAN", 2,
        ):
            service = self.service(tmp, runner)
            first = service.scan(candidates)
            second = service.scan(candidates)

        self.assertEqual(first["new_changed_lines"], 6)
        self.assertEqual(second["new_changed_lines"], 3)


class GitDeliveryAggregationTests(unittest.TestCase):
    def test_query_exposes_efficiency_drivers_rolling_intensity_and_spend_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            ready_key = service._hash("/ready")
            service.ledger.map_project(service._hash("/ready"), ready_key)
            service.ledger.set_repository_coverage(
                ready_key, True, local_timestamp("2026-09-04"),
            )
            service.ledger.record(
                ready_key, service._hash("current-large"),
                local_timestamp("2026-08-30"), 80, 20,
            )
            service.ledger.record(
                ready_key, service._hash("current-small"),
                local_timestamp("2026-09-03"), 1, 0,
            )
            service.ledger.record(
                ready_key, service._hash("previous"),
                local_timestamp("2026-08-27"), 40, 10,
            )
            candidates = [
                {"root": "/ready", "project": "ready · a1b2c3"},
                {"root": "/unchecked", "project": "unchecked · d4e5f6"},
            ]
            spend_rows = [
                {
                    "project": "ready · a1b2c3", "day": "2026-08-30",
                    "covered_cost": 10.0, "cost_available": True,
                    "efficiency_covered_cost": 10.0,
                    "covered_output_tokens": 1000,
                    "output_available": True,
                    "reasoning_tokens": 200,
                    "reasoning_output_tokens": 1000,
                    "reasoning_available": True,
                },
                {
                    "project": "ready · a1b2c3", "day": "2026-09-03",
                    "covered_cost": 10.0, "cost_available": True,
                    "efficiency_covered_cost": 10.0,
                    "covered_output_tokens": 1000,
                    "output_available": True,
                    "reasoning_tokens": 100,
                    "reasoning_output_tokens": 1000,
                    "reasoning_available": True,
                },
                {
                    "project": "ready · a1b2c3", "day": "2026-08-27",
                    "covered_cost": 10.0, "cost_available": True,
                    "efficiency_covered_cost": 10.0,
                    "covered_output_tokens": 500,
                    "output_available": True,
                    "reasoning_tokens": 50,
                    "reasoning_output_tokens": 500,
                    "reasoning_available": True,
                },
                {
                    "project": "unchecked · d4e5f6", "day": "2026-09-03",
                    "covered_cost": 80.0, "cost_available": True,
                    "efficiency_covered_cost": 80.0,
                    "covered_output_tokens": 8000,
                    "output_available": True,
                    "reasoning_tokens": 800,
                    "reasoning_output_tokens": 8000,
                    "reasoning_available": True,
                },
            ]

            payload = service.query(
                "", "7", spend_rows,
                ["ready · a1b2c3", "unchecked · d4e5f6"], candidates,
            )

        drivers = payload["overall"]["efficiency"]
        self.assertEqual(drivers["output_per_dollar"], 100.0)
        self.assertEqual(drivers["delivery_yield"], 50.5)
        self.assertEqual(drivers["reasoning_ratio"], 0.15)
        self.assertTrue(drivers["availability"]["output_per_dollar"])
        self.assertTrue(drivers["availability"]["delivery_yield"])
        self.assertTrue(drivers["availability"]["reasoning_ratio"])
        self.assertEqual(payload["coverage"]["covered_spend"], 20.0)
        self.assertEqual(payload["coverage"]["available_spend"], 100.0)
        self.assertEqual(payload["coverage"]["spend_coverage"], 0.2)
        self.assertEqual(payload["comparison"]["output_per_dollar_pct"], 100.0)
        self.assertEqual(payload["comparison"]["delivery_yield_pct"], -49.5)
        self.assertEqual(payload["comparison"]["reasoning_ratio_pp"], 5.0)
        small_day = next(row for row in payload["days"] if row["day"] == "2026-09-03")
        self.assertEqual(small_day["spend_per_1k"], 10000.0)
        self.assertAlmostEqual(small_day["rolling_spend_per_1k"], 20000 / 101)
        self.assertEqual(small_day["efficiency"]["output_per_dollar"], 100.0)
        self.assertEqual(small_day["efficiency"]["delivery_yield"], 1.0)
        self.assertEqual(small_day["efficiency"]["reasoning_ratio"], 0.1)

    def test_covered_spend_ratio_remains_available_with_explicit_partial_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            repo_key = service._hash("/repo")
            service.ledger.map_project(service._hash("/repo"), repo_key)
            service.ledger.set_repository_coverage(
                repo_key, True, local_timestamp("2026-09-04"),
            )
            service.ledger.record(
                repo_key, service._hash("change"),
                local_timestamp("2026-09-03"), 7, 3,
            )

            payload = service.query(
                "repo · a1b2c3", "7",
                [
                    {"project": "repo · a1b2c3", "day": "2026-09-03", "covered_cost": 5.0, "cost_available": True},
                    {"project": "repo · a1b2c3", "day": "2026-09-03", "covered_cost": 0.0, "cost_available": False},
                ],
                ["repo · a1b2c3"],
                [{"root": "/repo", "project": "repo · a1b2c3"}],
            )

        self.assertEqual(payload["overall"]["spend_per_1k"], 500.0)
        self.assertTrue(payload["overall"]["availability"]["cost"])
        self.assertTrue(payload["overall"]["availability"]["partial"])

    def _model_service(self, tmp):
        service = meter.GitDeliveryService(
            str(Path(tmp) / "delivery.sqlite3"),
            now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
        )
        for root, lines in (("/alpha", (40, 60)), ("/beta", (100, 0))):
            key = service._hash(root)
            service.ledger.map_project(key, key)
            service.ledger.set_repository_coverage(
                key, True, local_timestamp("2026-09-04"),
            )
            service.ledger.record(
                key, service._hash(root + "-push"),
                local_timestamp("2026-09-02"), *lines,
            )
        candidates = [
            {"root": "/alpha", "project": "alpha · a1"},
            {"root": "/beta", "project": "beta · b2"},
            {"root": "/gamma", "project": "gamma · c3"},
            {"root": "/delta", "project": "delta · d4"},
        ]
        key = service._hash("/delta")
        service.ledger.map_project(key, key)
        service.ledger.set_repository_coverage(
            key, True, local_timestamp("2026-09-04"),
        )
        service.ledger.record(
            key, service._hash("/delta-push"), local_timestamp("2026-09-02"), 30, 0,
        )
        return service, candidates

    def test_query_attributes_pushed_lines_to_models_by_project_spend_share(self):
        def spend(project, day, cost):
            return {"project": project, "day": day, "covered_cost": cost,
                    "cost_available": True}

        def model(project, day, name, effort, cost, runtime="Claude Code"):
            return {"project": project, "day": day, "model": name,
                    "runtime": runtime, "reasoning_effort": effort,
                    "covered_cost": cost}

        with tempfile.TemporaryDirectory() as tmp:
            service, candidates = self._model_service(tmp)
            payload = service.query(
                "", "7",
                [spend("alpha · a1", "2026-09-01", 10.0),
                 spend("beta · b2", "2026-09-03", 2.0),
                 spend("gamma · c3", "2026-09-03", 50.0),
                 spend("delta · d4", "2026-09-03", 3.0)],
                [row["project"] for row in candidates], candidates,
                model_spend_rows=[
                    model("alpha · a1", "2026-09-01", "opus", "high", 6.0),
                    model("alpha · a1", "2026-09-01", "sonnet", "", 4.0),
                    model("beta · b2", "2026-09-03", "sonnet", "", 2.0),
                    model("gamma · c3", "2026-09-03", "opus", "high", 50.0),
                    model("alpha · a1", "2026-08-01", "opus", "high", 99.0),
                ],
            )

        rows = {(row["model"], row["reasoning_effort"]): row
                for row in payload["model_rows"]}
        self.assertEqual(set(rows), {("opus", "high"), ("sonnet", None)})
        opus, sonnet = rows[("opus", "high")], rows[("sonnet", None)]
        self.assertEqual(opus["runtime"], "Claude Code")
        self.assertAlmostEqual(opus["covered_cost"], 6.0)
        self.assertAlmostEqual(opus["attributed_lines"], 60.0)
        self.assertNotIn("lines_per_dollar", opus)
        self.assertEqual(opus["projects"], 1)
        self.assertAlmostEqual(sonnet["covered_cost"], 6.0)
        self.assertAlmostEqual(sonnet["attributed_lines"], 140.0)
        self.assertEqual(sonnet["projects"], 2)
        self.assertEqual(
            [row["model"] for row in payload["model_rows"]], ["opus", "sonnet"],
        )
        coverage = payload["model_coverage"]
        self.assertEqual(coverage["comparable_lines"], 230)
        self.assertAlmostEqual(coverage["attributed_lines"], 200.0)
        self.assertAlmostEqual(coverage["unattributed_lines"], 30.0)
        self.assertTrue(coverage["available"])
        self.assertTrue(coverage["estimate"])

    def test_model_rows_stay_unavailable_without_model_spend(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, candidates = self._model_service(tmp)
            payload = service.query(
                "", "7",
                [{"project": "alpha · a1", "day": "2026-09-01",
                  "covered_cost": 10.0, "cost_available": True}],
                [row["project"] for row in candidates], candidates,
            )

        self.assertEqual(payload["model_rows"], [])
        self.assertFalse(payload["model_coverage"]["available"])
        self.assertEqual(payload["model_coverage"]["attributed_lines"], 0)

    def test_query_returns_comparable_current_and_previous_periods(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            repo_key = service._hash("/repo")
            service.ledger.map_project(service._hash("/repo"), repo_key)
            service.ledger.set_repository_coverage(repo_key, True, local_timestamp("2026-09-04"))
            service.ledger.record(repo_key, service._hash("current"), local_timestamp("2026-09-03"), 80, 20)
            service.ledger.record(repo_key, service._hash("previous"), local_timestamp("2026-08-27"), 40, 10)
            payload = service.query(
                "repo · a1b2c3", "7",
                [
                    {"project": "repo · a1b2c3", "day": "2026-09-03", "covered_cost": 10.0, "cost_available": True},
                    {"project": "repo · a1b2c3", "day": "2026-08-27", "covered_cost": 10.0, "cost_available": True},
                ],
                ["repo · a1b2c3"],
                [{"root": "/repo", "project": "repo · a1b2c3"}],
            )

        self.assertEqual(payload["overall"]["changed_lines"], 100)
        self.assertEqual(payload["overall"]["covered_cost"], 10.0)
        self.assertEqual(payload["overall"]["spend_per_1k"], 100.0)
        self.assertEqual(payload["previous"]["changed_lines"], 50)
        self.assertEqual(payload["comparison"]["code_pushed_pct"], 100.0)
        self.assertEqual(payload["comparison"]["spend_per_1k_pct"], -50.0)
        self.assertEqual(len(payload["days"]), 7)

    def test_query_keeps_unmeasured_code_unavailable_and_sorts_projects_by_spend(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            ready_key = service._hash("/ready")
            service.ledger.map_project(service._hash("/ready"), ready_key)
            service.ledger.set_repository_coverage(ready_key, True, local_timestamp("2026-09-04"))
            service.ledger.record(ready_key, service._hash("ready-change"), local_timestamp("2026-09-03"), 10, 2)
            candidates = [
                {"root": "/ready", "project": "ready · a1b2c3"},
                {"root": "/unchecked", "project": "unchecked · d4e5f6"},
            ]
            payload = service.query(
                "", "7",
                [
                    {"project": "ready · a1b2c3", "day": "2026-09-03", "covered_cost": 2.0, "cost_available": True},
                    {"project": "unchecked · d4e5f6", "day": "2026-09-03", "covered_cost": 8.0, "cost_available": True},
                ],
                ["ready · a1b2c3", "unchecked · d4e5f6"], candidates,
            )

        self.assertEqual(payload["overall"]["changed_lines"], 12)
        self.assertEqual(payload["overall"]["covered_cost"], 2.0)
        self.assertEqual(payload["coverage"]["selected_repositories"], 2)
        self.assertEqual(payload["coverage"]["comparable_repositories"], 1)
        self.assertEqual(payload["project_rows"][0]["project"], "unchecked · d4e5f6")
        self.assertFalse(payload["project_rows"][0]["availability"]["code_pushed"])
        self.assertIsNone(payload["project_rows"][0]["spend_per_1k"])
        self.assertNotIn("/unchecked", json.dumps(payload))

    def test_code_pushed_remains_available_when_covered_spend_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            repo_key = service._hash("/repo")
            service.ledger.map_project(service._hash("/repo"), repo_key)
            service.ledger.set_repository_coverage(repo_key, True, local_timestamp("2026-09-04"))
            service.ledger.record(repo_key, service._hash("change"), local_timestamp("2026-09-03"), 7, 3)

            payload = service.query(
                "repo · a1b2c3", "7", [], ["repo · a1b2c3"],
                [{"root": "/repo", "project": "repo · a1b2c3"}],
            )

        self.assertTrue(payload["overall"]["availability"]["code_pushed"])
        self.assertEqual(payload["overall"]["changed_lines"], 10)
        self.assertFalse(payload["overall"]["availability"]["cost"])
        self.assertIsNone(payload["overall"]["spend_per_1k"])

    def test_all_history_query_reads_only_the_bounded_twelve_month_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"),
                now=lambda: local_timestamp("2026-09-04"), salt="test-salt",
            )
            repo_key = service._hash("/repo")
            service.ledger.map_project(service._hash("/repo"), repo_key)
            service.ledger.set_repository_coverage(
                repo_key, True, local_timestamp("2026-09-04"),
            )
            service.ledger.record(
                repo_key, service._hash("current"),
                local_timestamp("2026-09-03"), 7, 3,
            )
            service.ledger.record(
                repo_key, service._hash("ancient"),
                local_timestamp("2020-01-01"), 1000, 1000,
            )

            with mock.patch.object(
                service.ledger, "daily_rows", wraps=service.ledger.daily_rows,
            ) as daily_rows:
                payload = service.query(
                    "repo · a1b2c3", "all", [], ["repo · a1b2c3"],
                    [{"root": "/repo", "project": "repo · a1b2c3"}],
                )

        self.assertEqual(payload["overall"]["changed_lines"], 10)
        self.assertEqual(len(payload["days"]), git_delivery.MAX_QUERY_DAYS)
        self.assertEqual(daily_rows.call_args.args[1:], ("2025-09-04", "2026-09-04"))


class GitDeliveryApplicationTests(unittest.TestCase):
    def test_install_bootstrap_scans_while_the_invoking_app_has_repository_access(self):
        sources = [{"project": "/Users/alice/Code/private-project"}]
        service = mock.Mock()
        service.scan.return_value = {
            "ok": True, "new_changed_lines": 12, "coverage": {"measured": 1},
        }
        service.project_suffix.return_value = "a1b2c3"
        service.repository_key.return_value = "opaque-repository-key"
        with mock.patch.object(meter, "all_session_sources", return_value=sources), mock.patch.object(
            meter, "git_delivery_service", return_value=service,
        ), mock.patch.object(meter.os.path, "isdir", return_value=True), mock.patch.object(
            meter, "publish_git_delivery_candidates",
        ) as publish_candidates:
            result = meter.bootstrap_git_delivery()

        self.assertEqual(result["new_changed_lines"], 12)
        service.scan.assert_called_once()
        self.assertEqual(
            service.scan.call_args.args[0][0]["root"],
            "/Users/alice/Code/private-project",
        )
        publish_candidates.assert_not_called()

    def test_each_installer_bootstraps_delivery_before_server_start(self):
        contracts = (
            ("install", '"$INSTALL_ROOT/scripts/install-launch-agent" server-only'),
            ("install-linux", '"$INSTALL_ROOT/scripts/install-systemd-user" server-only'),
            ("install-windows.ps1", "& $StartScript -ReadinessTimeoutSeconds"),
        )
        for script, start_marker in contracts:
            with self.subTest(script=script):
                installer = Path(meter._SOURCE_ROOT, "scripts", script).read_text(
                    encoding="utf-8",
                )
                self.assertLess(installer.index("bootstrap_git_delivery"), installer.index(start_marker))

    def test_candidates_skip_missing_non_git_and_linked_worktrees_before_the_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = meter.GitDeliveryService(
                str(Path(tmp) / "delivery.sqlite3"), salt="test-salt",
            )
            root = Path(tmp) / "private-project"
            linked = Path(tmp) / "linked-worktree"
            missing = Path(tmp) / "removed-project"
            non_repository = Path(tmp) / "notes"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Alice"], check=True)
            subprocess.run([
                "git", "-C", str(root), "config", "user.email", "alice@example.com",
            ], check=True)
            (root / "README").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "seed"], check=True)
            subprocess.run([
                "git", "-C", str(root), "worktree", "add", "-q", "-b", "linked", str(linked),
            ], check=True)
            non_repository.mkdir()
            with mock.patch.object(meter, "git_delivery_service", return_value=service):
                candidates = meter.git_delivery_candidates([
                    {"project": str(linked)},
                    {"project": str(missing)},
                    {"project": str(non_repository)},
                    {"project": str(root)},
                ])

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["root"], str(linked))
        self.assertRegex(candidates[0]["project"], r"^linked-worktree · [0-9a-f]{6}$")
        self.assertNotIn(str(Path(tmp)), candidates[0]["project"])
        self.assertTrue(candidates[0]["project"].endswith(service.project_suffix(linked)))
        self.assertFalse(candidates[0]["project"].endswith(
            hashlib.sha256(str(linked).encode("utf-8")).hexdigest()[:6]
        ))
        self.assertEqual(candidates[0]["aliases"][0]["root"], str(root))
        labels, canonical_by_source, _repo_by_label = service._project_repo_mapping(
            [candidates[0]["project"]], candidates,
        )
        self.assertEqual(labels, [candidates[0]["project"]])
        self.assertEqual(
            canonical_by_source[candidates[0]["aliases"][0]["project"]],
            candidates[0]["project"],
        )

    def test_a_repository_is_named_for_its_checkout_not_a_worktree_nested_inside_it(self):
        service = mock.Mock()
        service.repository_key.return_value = "repo-key"
        service.project_suffix.return_value = "abc123"
        sources = [{"project": "/repo/app/.worktrees/feature-x"}, {"project": "/repo/app"},
                   {"project": "/repo/app/.claude/worktrees/other"}]
        with mock.patch.object(meter, "git_delivery_service", return_value=service), \
                mock.patch.object(meter.os.path, "isdir", return_value=True):
            candidates = meter.git_delivery_candidates(sources)

        self.assertEqual(len(candidates), 1)
        self.assertEqual((candidates[0]["root"], candidates[0]["project"]), ("/repo/app", "app · abc123"))
        self.assertEqual([alias["root"] for alias in candidates[0]["aliases"]],
                         ["/repo/app/.worktrees/feature-x", "/repo/app/.claude/worktrees/other"])
        self.assertEqual(candidates[0]["aliases"][0]["project"], "feature-x · abc123")

    def test_renaming_for_the_checkout_never_grows_aliases_past_the_bound(self):
        service = mock.Mock()
        service.repository_key.return_value = "repo-key"
        service.project_suffix.return_value = "abc123"
        sources = [{"project": "/r/a/b/c"}, {"project": "/r/a/b"}, {"project": "/r/a"}]
        with mock.patch.object(meter, "git_delivery_service", return_value=service), \
                mock.patch.object(meter.os.path, "isdir", return_value=True), \
                mock.patch.object(meter, "MAX_QUERY_PROJECTS", 1):
            candidates = meter.git_delivery_candidates(sources)

        self.assertEqual(candidates[0]["root"], "/r/a")
        self.assertEqual([alias["root"] for alias in candidates[0]["aliases"]], ["/r/a/b/c"])

    def test_git_delivery_state_hides_the_unscanned_overflow_project(self):
        candidates = [
            {"root": "/repo-{}".format(index), "project": "repo-{}".format(index)}
            for index in range(git_delivery.MAX_REPOSITORIES + 1)
        ]
        service = mock.Mock()
        service.query.return_value = {"ok": True}
        inventory = {
            "ready": True, "sources": (), "count": 0, "clients": {}, "updated_at": 1,
            "revision": 1, "git_delivery_candidates": tuple(candidates),
            "git_delivery_candidates_revision": 1,
        }
        with mock.patch.dict(meter._xsess, {"data": {}, "internal_rows": []}), mock.patch.object(
            meter, "_SOURCE_INVENTORY", inventory,
        ), mock.patch.object(meter, "git_delivery_service", return_value=service):
            meter.git_delivery_state()

        self.assertEqual(
            service.query.call_args.args[3],
            sorted("repo-{}".format(index) for index in range(git_delivery.MAX_REPOSITORIES)),
        )
        self.assertEqual(
            service.query.call_args.args[4], tuple(candidates[:git_delivery.MAX_REPOSITORIES]),
        )

    def test_git_delivery_state_reuses_scan_owned_candidates_without_discovery(self):
        candidates = [{"root": "/repo", "project": "repo · 111111", "repo_key": "opaque"}]
        service = mock.Mock()
        service.query.return_value = {"ok": True}
        inventory = {
            "ready": True, "sources": (), "count": 0, "clients": {}, "updated_at": 1,
            "revision": 1, "git_delivery_candidates": tuple(candidates),
            "git_delivery_candidates_revision": 1,
        }
        with mock.patch.dict(meter._xsess, {"data": {}, "internal_rows": []}), mock.patch.object(
            meter, "_SOURCE_INVENTORY", inventory,
        ), mock.patch.object(meter, "git_delivery_candidates", return_value=[]) as discover, mock.patch.object(
            meter, "git_delivery_service", return_value=service,
        ):
            meter.git_delivery_state()
            meter.git_delivery_state()

        discover.assert_not_called()
        self.assertEqual(service.query.call_args.args[3], ["repo · 111111"])

    def test_git_delivery_state_adds_branches_only_when_requested(self):
        candidates = [{"root": "/repo", "project": "repo · 111111", "repo_key": "opaque"}]
        service = mock.Mock()
        service.query.side_effect = lambda *args, **kwargs: {"ok": True}
        inventory = {
            "ready": True, "sources": (), "count": 0, "clients": {}, "updated_at": 1,
            "revision": 1, "git_delivery_candidates": tuple(candidates),
            "git_delivery_candidates_revision": 1,
        }
        rows = [{"id": "s", "project": "/repo", "_branch": "feat/x", "_day_cost": {"2026-11-10": 1.0},
                 "last_activity_ts": 2000.0, "wall_duration_s": 500, "runtime": "Codex",
                 "availability": {"cost": True}}]
        with mock.patch.dict(meter._xsess, {"data": {}, "internal_rows": rows}), mock.patch.object(
            meter, "_SOURCE_INVENTORY", inventory,
        ), mock.patch.object(meter, "git_delivery_service", return_value=service), mock.patch.object(
            git_branches, "branch_payload", return_value={"rows": []},
        ) as branch_payload:
            plain = meter.git_delivery_state("", "7")
            with_branches = meter.git_delivery_state("", "7", include_branches=True)
            label = meter.delivery_project_label("/repo")

        self.assertNotIn("branches", plain)
        self.assertEqual(with_branches["branches"], {"rows": []})
        branch_payload.assert_called_once()
        sessions = branch_payload.call_args.args[1]
        self.assertEqual(sessions, [{
            "branch": "feat/x", "project": label, "provider": "Codex",
            "day_cost": {"2026-11-10": 1.0}, "cost_available": True, "child": False,
            "started_at": 1500.0, "last_activity_at": 2000.0,
        }])
        self.assertEqual(branch_payload.call_args.args[2:], (tuple(candidates), "7", ""))

    def test_branch_rollup_failure_leaves_the_rest_of_git_delivery_intact(self):
        candidates = [{"root": "/repo", "project": "repo · 111111", "repo_key": "opaque"}]
        service = mock.Mock()
        service.query.side_effect = lambda *args, **kwargs: {"ok": True, "overall": {"x": 1}}
        inventory = {
            "ready": True, "sources": (), "count": 0, "clients": {}, "updated_at": 1,
            "revision": 1, "git_delivery_candidates": tuple(candidates),
            "git_delivery_candidates_revision": 1,
        }
        stderr = io.StringIO()
        with mock.patch.dict(meter._xsess, {"data": {}, "internal_rows": []}), mock.patch.object(
            meter, "_SOURCE_INVENTORY", inventory,
        ), mock.patch.object(meter, "git_delivery_service", return_value=service), mock.patch.object(
            git_branches, "branch_payload", side_effect=RuntimeError("feat/secret-name /private/path"),
        ), mock.patch("sys.stderr", stderr):
            payload = meter.git_delivery_state("", "7", include_branches=True)
        self.assertEqual(payload, {"ok": True, "overall": {"x": 1}, "branches": None})
        self.assertIn("branch rollup unavailable", stderr.getvalue())
        self.assertNotIn("secret", stderr.getvalue())
        self.assertNotIn("/private/", stderr.getvalue())

    def test_git_delivery_state_uses_an_empty_snapshot_before_the_first_scan(self):
        service = mock.Mock()
        service.query.return_value = {"ok": True}
        inventory = {
            "ready": True, "sources": ({"project": "/repo"},), "count": 1,
            "clients": {}, "updated_at": 1, "revision": 1,
            "git_delivery_candidates": (), "git_delivery_candidates_revision": None,
        }
        with mock.patch.dict(meter._xsess, {"data": {}, "internal_rows": []}), mock.patch.object(
            meter, "_SOURCE_INVENTORY", inventory,
        ), mock.patch.object(meter, "git_delivery_candidates", return_value=[]) as discover, mock.patch.object(
            meter, "git_delivery_service", return_value=service,
        ):
            meter.git_delivery_state()

        discover.assert_not_called()
        self.assertEqual(service.query.call_args.args[3:], ([], ()))

    def test_git_delivery_watcher_publishes_the_scanned_candidate_snapshot(self):
        candidates = [{"root": "/repo", "project": "repo · 111111", "repo_key": "opaque"}]
        inventory = {
            "ready": True, "sources": ({"project": "/repo"},), "count": 1,
            "clients": {}, "updated_at": 1, "revision": 4,
            "git_delivery_source_signature": "snapshot",
            "git_delivery_candidates": (), "git_delivery_candidates_revision": None,
        }
        service = mock.Mock()
        with mock.patch.object(meter, "_SOURCE_INVENTORY", inventory), mock.patch.object(
            meter, "git_delivery_candidates", return_value=candidates,
        ) as discover, mock.patch.object(meter, "git_delivery_service", return_value=service), mock.patch.object(
            meter, "publish_git_delivery_candidates",
        ) as publish_candidates, mock.patch.object(
            meter.time, "monotonic", side_effect=[0.0, 0.0, 0.0],
        ), mock.patch.object(meter.time, "sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                meter.git_delivery_watcher()

        discover.assert_called_once_with(inventory["sources"])
        service.scan.assert_called_once_with(candidates)
        publish_candidates.assert_called_once_with(candidates, 4, "snapshot")

    def test_source_inventory_mtime_refresh_keeps_git_candidates_until_project_roots_change(self):
        candidates = ({"root": "/repo", "project": "repo · 111111", "repo_key": "opaque"},)
        initial = {
            "ready": True, "sources": (), "count": 0, "clients": {}, "updated_at": 0,
            "revision": 0, "git_delivery_candidates": (), "git_delivery_candidates_revision": None,
        }
        wake = mock.Mock()
        with mock.patch.object(meter, "_SOURCE_INVENTORY", initial), mock.patch.object(
            meter, "_git_delivery_wake", wake,
        ):
            meter.publish_source_inventory([{"project": "/repo", "mtime": 1}])
            meter.publish_git_delivery_candidates(candidates)
            wake.reset_mock()
            preserved = meter.publish_source_inventory([{"project": "/repo", "mtime": 2}])
            wake.assert_not_called()
            service = mock.Mock()
            service.query.return_value = {"ok": True}
            with mock.patch.dict(meter._xsess, {"data": {}, "internal_rows": []}), mock.patch.object(
                meter, "git_delivery_candidates", return_value=(),
            ) as discover, mock.patch.object(meter, "git_delivery_service", return_value=service):
                meter.git_delivery_state()
            discover.assert_not_called()
            self.assertEqual(service.query.call_args.args[3], ["repo · 111111"])
            changed = meter.publish_source_inventory([{"project": "/other", "mtime": 2}])

        self.assertEqual(preserved["git_delivery_candidates"], candidates)
        self.assertEqual(
            preserved["git_delivery_candidates_revision"], preserved["revision"],
        )
        self.assertEqual(changed["git_delivery_candidates"], ())
        self.assertIsNone(changed["git_delivery_candidates_revision"])
        self.assertGreater(changed["revision"], preserved["revision"])
        wake.set.assert_called_once_with()

    def test_candidates_keep_later_aliases_for_an_eligible_repository_after_overflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = root / "primary"
            alias = root / "primary-alias"
            others = [root / "repo-{}".format(index) for index in range(
                git_delivery.MAX_REPOSITORIES,
            )]
            for path in [primary, alias, *others]:
                path.mkdir()
            keys = {str(primary): "primary-key", str(alias): "primary-key"}
            keys.update({str(path): "repo-key-{}".format(index) for index, path in enumerate(others)})
            service = mock.Mock()
            service.repository_key.side_effect = lambda path: keys[path]
            service.project_suffix.side_effect = lambda path: "{:06x}".format(
                abs(hash(str(path))) % 0x1000000,
            )
            alias_label = "primary-alias · {:06x}".format(
                abs(hash(str(alias))) % 0x1000000,
            )
            sources = ([{"project": str(primary)}]
                       + [{"project": str(path)} for path in others]
                       + [{"project": str(alias)}])
            with mock.patch.object(meter, "git_delivery_service", return_value=service):
                candidates = meter.git_delivery_candidates(sources)

        self.assertEqual(len(candidates), git_delivery.MAX_REPOSITORIES + 1)
        self.assertEqual(candidates[0]["root"], str(primary))
        self.assertEqual(candidates[0].get("aliases"), [{
            "root": str(alias),
            "project": alias_label,
        }])

    def test_candidates_deduplicate_exact_roots_before_repository_resolution(self):
        service = mock.Mock()
        service.repository_key.side_effect = ["shared", "shared"]
        service.project_suffix.return_value = "111111"
        sources = [
            {"project": "/repo/main"},
            {"project": "/repo/main"},
            {"project": "/repo/linked"},
        ]
        with mock.patch.object(meter, "git_delivery_service", return_value=service), mock.patch.object(
            meter.os.path, "isdir", return_value=True,
        ):
            candidates = meter.git_delivery_candidates(sources)

        self.assertEqual(service.repository_key.call_args_list, [
            mock.call("/repo/main"), mock.call("/repo/linked"),
        ])
        self.assertEqual(candidates[0]["root"], "/repo/main")
        self.assertEqual(candidates[0]["aliases"][0]["root"], "/repo/linked")

    def test_watcher_floors_repeated_wakes_after_a_prompt_ready_scan(self):
        service = mock.Mock()
        service.scan.side_effect = [None, RuntimeError("stop watcher")]
        wake = mock.Mock()
        first_sources = ({"project": "/repo/first"},)
        latest_sources = ({"project": "/repo/latest"},)
        inventory = {
            "ready": True, "sources": first_sources, "revision": 1,
            "git_delivery_source_signature": "first",
        }

        def release_floor(seconds):
            self.assertEqual(seconds, meter.GIT_DELIVERY_INTERVAL_S)
            inventory.update({"sources": latest_sources, "revision": 2,
                              "git_delivery_source_signature": "latest"})

        with mock.patch.object(meter, "_SOURCE_INVENTORY", inventory), mock.patch.object(
            meter, "_git_delivery_wake", wake,
        ), mock.patch.object(
            meter, "git_delivery_candidates", side_effect=[
                [{"root": "/repo/first", "project": "first", "repo_key": "first"}],
                [{"root": "/repo/latest", "project": "latest", "repo_key": "latest"}],
            ],
        ) as candidates, mock.patch.object(meter, "git_delivery_service", return_value=service), mock.patch.object(
            meter, "publish_git_delivery_candidates",
        ), mock.patch.object(
            meter.time, "monotonic", side_effect=[0.0, 0.0, 0.0, 300.0],
        ), mock.patch.object(meter.time, "sleep", side_effect=release_floor) as sleep:
            with self.assertRaisesRegex(RuntimeError, "stop watcher"):
                meter.git_delivery_watcher()

        self.assertEqual(service.scan.call_args_list, [
            mock.call([{"root": "/repo/first", "project": "first", "repo_key": "first"}]),
            mock.call([{"root": "/repo/latest", "project": "latest", "repo_key": "latest"}]),
        ])
        self.assertEqual(candidates.call_args_list, [
            mock.call(first_sources), mock.call(latest_sources),
        ])
        sleep.assert_called_once_with(meter.GIT_DELIVERY_INTERVAL_S)
        wake.wait.assert_not_called()

    def test_ordered_project_roots_invalidate_candidates_when_the_cap_can_change(self):
        roots = ["/repo-{}".format(index) for index in range(git_delivery.MAX_REPOSITORIES + 1)]
        sources = [{"project": root} for root in roots]
        service = mock.Mock()
        service.repository_key.side_effect = lambda root: "key-{}".format(root)
        service.project_suffix.return_value = "111111"
        initial = {
            "ready": True, "sources": (), "count": 0, "clients": {}, "updated_at": 0,
            "revision": 0, "git_delivery_source_signature": "", "git_delivery_candidates": (),
            "git_delivery_candidates_revision": None,
        }
        wake = mock.Mock()
        with mock.patch.object(meter, "_SOURCE_INVENTORY", initial), mock.patch.object(
            meter, "_git_delivery_wake", wake,
        ), mock.patch.object(meter, "git_delivery_service", return_value=service), mock.patch.object(
            meter.os.path, "isdir", return_value=True,
        ):
            first_candidates = meter.git_delivery_candidates(sources)
            meter.publish_source_inventory(sources)
            meter.publish_git_delivery_candidates(first_candidates)
            wake.reset_mock()
            reversed_sources = list(reversed(sources))
            reversed_candidates = meter.git_delivery_candidates(reversed_sources)
            changed = meter.publish_source_inventory(reversed_sources)

        self.assertEqual(first_candidates[0]["root"], roots[0])
        self.assertEqual(reversed_candidates[0]["root"], roots[-1])
        self.assertEqual(changed["git_delivery_candidates"], ())
        wake.set.assert_called_once_with()

    def test_stale_watcher_publish_cannot_clobber_newer_inventory(self):
        initial = {
            "ready": True, "sources": (), "count": 0, "clients": {}, "updated_at": 0,
            "revision": 1, "git_delivery_source_signature": "first", "git_delivery_candidates": (),
            "git_delivery_candidates_revision": None,
        }
        wake = mock.Mock()
        candidates = [{"root": "/repo", "project": "repo", "repo_key": "opaque"}]
        with mock.patch.object(meter, "_SOURCE_INVENTORY", initial), mock.patch.object(
            meter, "_git_delivery_wake", wake,
        ):
            meter.publish_source_inventory([{"project": "/other"}])
            published = meter.publish_git_delivery_candidates(candidates, 1, "first")

        self.assertFalse(published)
        self.assertEqual(meter._SOURCE_INVENTORY["git_delivery_candidates"], ())

    def test_clear_uses_service_baseline_before_waking_the_watcher(self):
        service = mock.Mock()
        wake = mock.Mock()
        with mock.patch.object(meter, "git_delivery_service", return_value=service), mock.patch.object(
            meter, "_git_delivery_wake", wake,
        ):
            result = meter.clear_git_delivery_activity(confirm=True)

        self.assertEqual(result, {"ok": True})
        service.clear.assert_called_once_with()
        wake.set.assert_called_once_with()

    def test_spend_rows_keep_uncovered_cost_explicit(self):
        rows = meter.delivery_spend_rows([
            {"project": "/repo", "availability": {"cost": True},
             "_day_cost": {"2026-09-03": 12.5}, "_model_daily": []},
            {"project": "/repo", "availability": {"cost": False},
             "_day_cost": {"2026-09-03": 0}, "_model_daily": []},
        ])

        label = meter.delivery_project_label("/repo")
        self.assertEqual(rows, [
            {"project": label, "day": "2026-09-03", "covered_cost": 12.5, "cost_available": True},
            {"project": label, "day": "2026-09-03", "covered_cost": 0.0, "cost_available": False},
        ])

    def test_model_spend_rows_scope_cost_by_model_runtime_and_effort(self):
        rows = meter.delivery_model_spend_rows([
            {"project": "/repo", "provider": "codex", "availability": {"cost": True},
             "reasoning_effort": "High", "primary_model": "gpt-5",
             "_model_daily": [
                 {"day": "2026-09-03", "model": "gpt-5", "cost": 3.0},
                 {"day": "2026-09-03", "model": "gpt-5-mini", "cost": 1.0},
                 {"day": "2026-09-03", "model": "gpt-5-mini", "cost": 0},
                 {"day": "2026-09-03", "model": "gpt-5-nano", "cost": 5.0,
                  "availability": {"cost": False}},
             ]},
            {"project": "/repo", "provider": "codex", "availability": {"cost": False},
             "_model_daily": [{"day": "2026-09-03", "model": "gpt-5", "cost": 9.0}]},
        ])

        label = meter.delivery_project_label("/repo")
        self.assertEqual(rows, [
            {"project": label, "day": "2026-09-03", "model": "gpt-5",
             "runtime": "Codex", "reasoning_effort": "high", "covered_cost": 3.0},
            {"project": label, "day": "2026-09-03", "model": "gpt-5-mini",
             "runtime": "Codex", "reasoning_effort": "", "covered_cost": 1.0},
        ])

    def test_spend_rows_project_daily_efficiency_evidence_without_model_identity(self):
        rows = meter.delivery_spend_rows([{
            "project": "/repo",
            "availability": {"cost": True},
            "_day_cost": {"2026-09-03": 12.5},
            "_model_daily": [
                {
                    "day": "2026-09-03", "executions": 3,
                    "cost_covered_executions": 2,
                    "cost_covered_cost": 10.0,
                    "cost_covered_output_tokens": 4000,
                    "reasoning_tokens": 1000,
                    "reasoning_output_tokens": 4000,
                    "reasoning_executions": 2,
                },
                {
                    "day": "2026-09-03", "executions": 1,
                    "cost_covered_executions": 0,
                    "reasoning_unavailable_executions": 1,
                },
            ],
        }])

        self.assertEqual(rows, [{
            "project": meter.delivery_project_label("/repo"),
            "day": "2026-09-03",
            "covered_cost": 12.5,
            "cost_available": True,
            "efficiency_covered_cost": 10.0,
            "covered_output_tokens": 4000,
            "output_available": True,
            "output_partial": True,
            "reasoning_tokens": 1000,
            "reasoning_output_tokens": 4000,
            "reasoning_available": True,
            "reasoning_partial": True,
        }])


class GitDeliveryHttpContractTests(unittest.TestCase):
    def request(self, method, path, body=None, headers=None):
        owner = mock.patch.object(meter.H, "_authenticated", return_value=True)  # auth has its own tests
        owner.start()
        self.addCleanup(owner.stop)
        server = meter.TokenMeterHTTPServer(("127.0.0.1", 0), meter.H)
        server.timeout = 1
        worker = threading.Thread(target=server.handle_request, daemon=True)
        worker.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            connection.close()
            worker.join(timeout=2)
            server.server_close()

    def test_get_delivery_returns_only_bounded_safe_projection(self):
        payload = {
            "ok": True,
            "projects": ["private-project · acfdbe"],
            "days": [],
            "overall": {},
            "previous": {},
            "comparison": {},
            "project_rows": [],
            "coverage": {},
        }
        with mock.patch.object(meter, "git_delivery_state", return_value=payload):
            status, body = self.request("GET", "/git-delivery?range=7")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["projects"], ["private-project · acfdbe"])
        self.assertNotIn("/Users/alice", body)

    def test_get_delivery_requests_the_dashboard_branch_rollup(self):
        with mock.patch.object(meter, "git_delivery_state", return_value={"ok": True}) as state:
            status, _body = self.request("GET", "/git-delivery?range=30&project=p")
        self.assertEqual(status, 200)
        state.assert_called_once_with("p", "30", include_branches=True)

    def test_clear_requires_action_token_and_explicit_confirmation(self):
        body = json.dumps({"confirm": True})
        status, response = self.request(
            "POST", "/git-delivery/clear", body=body,
            headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
        )

        self.assertEqual(status, 403)
        self.assertIn("Invalid action token", response)


class GitDashboardContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = Path(DASHBOARD_PAGE).read_text(encoding="utf-8")

    def test_git_is_a_dedicated_answer_first_page(self):
        git_page = self.page.split("id=view-git", 1)[1].split("id=view-learn", 1)[0]

        for marker in (
            "Pushed code &times; covered spend &middot; ", "Pushed lines", "Spend / 1K",
            "Spend coverage", "Code pushed by day",
            "id=d-daily-chart", "id=d-project-table", "data-delivery-sort",
            ">Projects<",
            "id=d-coverage-bar", "id=d-coverage-percent", "id=d-active-days",
            # One header caveat replaces the repeated table footers.
            'id=d-caveat tabindex=0 aria-description="Local Git only: hashed keys, line counts, and work-type labels; never filenames or message text. Spend is estimated. Few lines make ratios noisy. Not a quality score." data-tip="Local Git only: hashed keys, line counts, and work-type labels; never filenames or message text. Spend is estimated. Few lines make ratios noisy. Not a quality score.">local Git only<',
        ):
            self.assertIn(marker, git_page)
        self.assertNotIn("class=deliveryFoot", git_page)
        self.assertEqual(git_page.count("Not a quality score"), 2)
        self.assertIn("rolling_spend_per_1k", self.page)
        self.assertIn(
            "#view-git .spectrumPageActions .modelControls{grid-template-columns:repeat(2",
            self.page,
        )
        # Commits may appear only as an aggregate count. Commit identity and
        # content stay off the page entirely.
        for commit_detail in (
            "commit message", "commit subject", "commit hash", "commit sha",
            "commit author", "subject", "oid", "author",
        ):
            self.assertNotIn(commit_detail, git_page.lower())
        self.assertNotIn("radial-gradient", git_page)
        self.assertNotIn("Last 12 months", git_page)
        self.assertIn('<div class="modelControls deliveryControls">', git_page)
        self.assertIn(
            ".modelControls.deliveryControls{grid-template-columns:minmax(150px,210px) minmax(130px,160px)}",
            Path(DASHBOARD_PAGE).read_text(encoding="utf-8"),
        )
        git_range = git_page.split('id=d-range aria-label="Git history range">', 1)[1].split("</select>", 1)[0]
        self.assertNotIn("<option value=all>", git_range)
        self.assertIn("<option value=30 selected>30 days</option>", git_range)
        self.assertNotIn("<option value=7 selected>", git_range)
        self.assertIn(
            "<option value=90>90 days</option><option value=month>Month</option>"
            "<option value=last_month>Last month</option></select>",
            git_page,
        )
        for repeated_copy in (
            "Review pushed code, cost intensity, and project coverage.",
            "Period-over-period signal from locally observed successful pushes.",
            "Pushed text lines by day, paired with trailing seven-day cost intensity.",
            "Projects with period activity",
            "Text additions plus deletions observed after successful named-remote pushes.",
        ):
            self.assertNotIn(repeated_copy, git_page)

    def test_git_uses_one_compact_overview_then_trend_and_projects(self):
        git_page = self.page.split("id=view-git", 1)[1].split("id=view-learn", 1)[0]

        for marker in (
            'class="card deliveryOverview"',
            'class=deliveryMetricGrid',
            'class=deliveryCoverageBar',
            'class=deliveryEvidenceStrip',
            '.deliveryOverview{',
            '.deliveryCoverageBar{',
            '.deliveryOverviewHead{min-height:68px',
            '.deliveryChartWrap{position:relative;height:270px',
        ):
            self.assertIn(marker, self.page)
        for removed_structure in (
            'class=deliveryBrief', 'class="card deliveryOutcome"',
            'class="card deliveryEvidence"', 'class=deliveryDrivers',
            'class=deliveryDriverGrid', 'deliveryCoverageRing',
        ):
            self.assertNotIn(removed_structure, git_page)
        self.assertEqual(git_page.count('class="card deliveryOverview"'), 1)
        self.assertLess(git_page.index('class="card deliveryOverview"'), git_page.index('class="card deliveryVisual"'))
        self.assertLess(git_page.index('class="card deliveryVisual"'), git_page.index('class="card deliveryProjects"'))

    def test_git_omits_efficiency_driver_presentation(self):
        git_page = self.page.split("id=view-git", 1)[1].split("id=view-learn", 1)[0]

        for removed_marker in (
            "Efficiency drivers", "class=deliveryDriverStrip",
            "id=d-driver-summary", "id=d-output-dollar", "id=d-delivery-yield",
            "id=d-reasoning-ratio", "class=deliveryDriverValue",
        ):
            self.assertNotIn(removed_marker, git_page)
        for removed_code in (
            ".deliveryDriverStrip{", "function deliveryDriverChange",
            "function deliveryDriverSummary", "$('d-driver-summary')",
        ):
            self.assertNotIn(removed_code, self.page)
        for removed_label in (
            "<span>Output / $</span>", "<span>Push yield</span>",
            "<span>Reasoning</span>",
        ):
            self.assertNotIn(removed_label, git_page)

    def test_git_projects_become_sortable_cards_at_narrow_width(self):
        for marker in (
            ".deliveryMobileSort{display:none}",
            "@media(max-width:700px){.deliveryMobileSort{display:grid",
            ".deliveryTableWrap thead{display:none}",
            ".deliveryTableWrap tbody{display:grid",
            "id=d-mobile-sort",
            'data-label="Spend"',
            "$('d-mobile-sort').addEventListener('change'",
        ):
            self.assertIn(marker, self.page)

    def test_git_overview_exposes_bounded_coverage_and_activity_evidence(self):
        for marker in (
            "coverageBar.style.setProperty('--delivery-coverage'",
            "coverageBar.setAttribute('aria-valuenow'",
            "coverageBar.classList.toggle('partial'",
            "$('d-coverage-percent').textContent",
            "$('d-active-days').textContent",
            "$('d-period-label').textContent",
            "days.filter(row=>(Number(row?.changed_lines)||0)>0).length",
            "No Git projects found",
        ):
            self.assertIn(marker, self.page)

    def test_git_coverage_never_exposes_unavailable_as_zero(self):
        git_page = self.page.split("id=view-git", 1)[1].split("id=view-learn", 1)[0]
        coverage_bar = git_page.split("id=d-coverage-bar", 1)[1].split("><i", 1)[0]
        load_delivery = self.page.split("async function loadDelivery()", 1)[1].split(
            "$('d-project').addEventListener", 1,
        )[0]

        self.assertNotIn("aria-valuenow=0", coverage_bar)
        self.assertIn('aria-valuetext="Spend coverage unavailable"', coverage_bar)
        self.assertIn("coverageBar.removeAttribute('aria-valuenow')", load_delivery)
        self.assertIn(
            "coverageBar.setAttribute('aria-valuetext','Spend coverage unavailable')",
            load_delivery,
        )
        self.assertIn("$('d-coverage-percent').textContent='--'", load_delivery)

    def test_git_chart_inspector_opens_for_data_and_closes_outside(self):
        git_page = self.page.split("id=view-git", 1)[1].split("id=view-learn", 1)[0]
        self.assertIn("function selectDeliveryDay", self.page)
        self.assertIn("function dismissGitChartInspector", self.page)
        self.assertIn("y2=${y} />", self.page)
        self.assertIn("rx=2 />", self.page)
        # Day buttons are rebuilt on every draw; their handlers are delegated once to the hit grid.
        for event in ("pointerover", "focusin", "click"):
            self.assertEqual(self.page.count(f"$('d-chart-hits').addEventListener('{event}',"), 1)
        draw = self.page[self.page.index("function drawDeliveryChart("):self.page.index("const deliveryDayButton=")]
        self.assertNotIn("addEventListener(", draw)
        self.assertIn(
            "if(!target?.closest('#d-chart-wrap')"
            "&&!target?.closest('#d-day-inspector'))"
            "dismissGitChartInspector()",
            self.page,
        )
        self.assertIn(
            "if(event.key==='Escape')dismissGitChartInspector();",
            self.page,
        )
        self.assertIn("deliverySelectedDay=''", self.page)
        self.assertIn("button.setAttribute('aria-pressed','false')", self.page)
        self.assertNotIn("d-daily-chart').addEventListener('pointerleave'", self.page)
        self.assertNotIn("<span>Output / $</span>", git_page)
        self.assertNotIn("<span>Push yield</span>", git_page)
        self.assertNotIn("<span>Reasoning</span>", git_page)

    def test_git_chart_hover_tip_hides_when_pointer_leaves_plot(self):
        hide_tip = "function hideDeliveryChartTip()" + self.page.split(
            "function hideDeliveryChartTip()", 1,
        )[1].split("function selectDeliveryDay", 1)[0]
        binding = re.search(
            r"\$\('d-chart-hits'\)\.addEventListener\('pointerleave',event=>"
            r"\{[^\n]+\}\);",
            self.page,
        ).group(0)
        driver = f"""
const listeners={{}};
const tip={{hidden:false}},inspector={{hidden:false}};
const nodes={{
 'd-chart-tip':tip,
 'd-day-inspector':inspector,
 'd-chart-hits':{{addEventListener(name,handler){{listeners[name]=handler;}}}},
}};
const $=id=>nodes[id];
let deliverySelectedDay='2026-09-01';
{hide_tip}
{binding}
const state=()=>({{tipHidden:tip.hidden,inspectorHidden:inspector.hidden,
 selectedDay:deliverySelectedDay}});
listeners.pointerleave({{pointerType:'mouse'}});const mouse=state();
tip.hidden=false;listeners.pointerleave({{pointerType:'pen'}});const pen=state();
tip.hidden=false;listeners.pointerleave({{pointerType:'touch'}});const touch=state();
console.log(JSON.stringify({{mouse,pen,touch}}));
"""
        result = subprocess.run(
            ["node", "-e", driver], capture_output=True, text=True, check=True,
        )

        self.assertEqual(
            json.loads(result.stdout),
            {
                "mouse": {
                    "tipHidden": True,
                    "inspectorHidden": False,
                    "selectedDay": "2026-09-01",
                },
                "pen": {
                    "tipHidden": True,
                    "inspectorHidden": False,
                    "selectedDay": "2026-09-01",
                },
                "touch": {
                    "tipHidden": False,
                    "inspectorHidden": False,
                    "selectedDay": "2026-09-01",
                },
            },
        )
        self.assertEqual(
            self.page.count(
                "$('d-chart-hits').addEventListener('pointerleave',event=>"
            ),
            1,
        )

    def test_git_is_the_canonical_name_and_delivery_hash_is_compatible(self):
        for marker in (
            "id=tab-git data-label=Git aria-label=Git",
            "title=Git>",
            "<span class=tabLabel>Git</span>",
            "<div class=view id=view-git>",
            "<h1>Git</h1>",
            "{id:'git',label:'Git'",
            "route:'git'",
            "if(h==='delivery')setHashRoute('git',{replace:true,apply:false})",
            "if(h==='git'||h==='delivery')",
            "showTab('git')",
            "openTopLevelRoute('git')",
            "Git evidence history",
        ):
            self.assertIn(marker, self.page)
        for removed in (
            "id=tab-delivery", "data-label=Delivery", "aria-label=Delivery",
            "<span class=tabLabel>Delivery</span>", "<h1>Delivery</h1>",
            "label:'Delivery'", "route:'delivery',directKey:'Digit6'",
        ):
            self.assertNotIn(removed, self.page)

        docs = {
            "README.md": Path(meter._SOURCE_ROOT, "README.md").read_text(encoding="utf-8"),
            "specs/USER_GUIDE.md": Path(meter._SOURCE_ROOT, "specs/USER_GUIDE.md").read_text(encoding="utf-8"),
            "specs/ARCHITECTURE.md": Path(meter._SOURCE_ROOT, "specs/ARCHITECTURE.md").read_text(encoding="utf-8"),
            "specs/SECURITY.md": Path(meter._SOURCE_ROOT, "specs/SECURITY.md").read_text(encoding="utf-8"),
            "specs/AGENTS.md": Path(meter._SOURCE_ROOT, "specs/AGENTS.md").read_text(encoding="utf-8"),
        }
        self.assertIn("### Git", docs["README.md"])
        self.assertIn("### Git", docs["specs/USER_GUIDE.md"])
        expected_order = (
            "Sessions → Spend → Models → Subagents → Efficiency → Work → Git → Learn → Tools → Settings"
        )
        self.assertIn(expected_order, " ".join(docs["specs/ARCHITECTURE.md"].split()))
        self.assertIn(expected_order, " ".join(docs["specs/AGENTS.md"].split()))
        self.assertIn("The Git page is a local-only Git reader", docs["specs/SECURITY.md"])

class GitDeliveryEconomicsContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = Path(DASHBOARD_PAGE).read_text(encoding="utf-8")

    def git_view(self):
        return self.page.split("id=view-git", 1)[1].split("id=view-learn", 1)[0]

    def run_js(self, names, driver, blocks=(), consts=()):
        script = delivery_js(self.page, names, blocks, consts) + driver
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True,
        )
        return json.loads(result.stdout)

    def test_overview_adds_push_yield_and_deleted_share_evidence(self):
        git_page = self.git_view()

        for marker in (
            "id=d-push-yield", "id=d-push-yield-note", ">Push yield<",
            "id=d-rework", ">Deleted share<",
        ):
            self.assertIn(marker, git_page)
        self.assertIn(
            ".deliveryMetricGrid{display:grid;grid-template-columns:minmax(0,1.04fr)",
            self.page,
        )
        self.assertIn("$('d-push-yield').textContent=yieldAvailable", self.page)
        self.assertIn("Waiting for output tokens.", self.page)

    def test_overview_reports_period_commits_without_inventing_a_zero(self):
        git_page = self.git_view()

        for marker in ("id=d-commits", ">Commits<"):
            self.assertIn(marker, git_page)
        self.assertIn(
            "const commitsAvailable=available.code_pushed===true"
            "&&deliveryCommitsMeasured(overall);",
            self.page,
        )
        self.assertIn(
            "$('d-commits').textContent=commitsAvailable?f(overall.commits):'--';",
            self.page,
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_commits_render_on_the_git_day_inspector_and_chart_tooltip(self):
        preamble = """
const nodes={
 'd-chart-tip':{hidden:true,innerHTML:'',style:{}},
 'd-chart-hits':{querySelectorAll(){return [];}},
 'd-day-inspector':{hidden:true},
 'd-day-title':{textContent:''},'d-day-note':{textContent:''},
 'd-day-metrics':{innerHTML:''},'d-day-prev':{disabled:false},'d-day-next':{disabled:false},
};
const $=id=>nodes[id];
const document={activeElement:null};
const esc=value=>String(value);
let deliverySelectedDay='';
const measured={day:'2026-01-01',added:80,deleted:20,covered_cost:2,commits:14,
 changed_lines:100,comparable_changed_lines:100,spend_per_1k:20,rolling_spend_per_1k:20,
 availability:{cost:true,code_pushed:true,spend_per_1k:true,rolling_spend_per_1k:true}};
const unmeasured={...measured,day:'2026-01-02',commits:null};
const deliveryPayload={days:[measured,unmeasured]};
"""
        driver = """
selectDeliveryDay('2026-01-01');
const measuredTip=nodes['d-chart-tip'].innerHTML,measuredMetrics=nodes['d-day-metrics'].innerHTML;
selectDeliveryDay('2026-01-02');
console.log(JSON.stringify({measuredTip,measuredMetrics,
 unmeasuredTip:nodes['d-chart-tip'].innerHTML,
 unmeasuredMetrics:nodes['d-day-metrics'].innerHTML}));
"""
        script = preamble + delivery_js(
            self.page, [
                "deliveryDateLabel", "deliveryCommitsMeasured",
                "renderDeliveryDayInspector", "selectDeliveryDay",
            ],
            consts=(r"^const DELIVERY_CHART_INSET=\{[^\n]*\};$", r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        ) + driver
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True,
        )
        rendered = json.loads(result.stdout)

        self.assertIn("<span>Commits</span><b>14</b>", rendered["measuredTip"])
        self.assertIn("<span>Commits</span><b>14</b>", rendered["measuredMetrics"])
        # A day the ledger never counted must read unavailable, not zero commits.
        self.assertIn("<span>Commits</span><b>--</b>", rendered["unmeasuredTip"])
        self.assertIn(
            "<span>Commits</span><b>--</b>", rendered["unmeasuredMetrics"],
        )
        self.assertNotIn("<span>Commits</span><b>0</b>", rendered["unmeasuredTip"])

    def test_delivery_economics_section_follows_the_daily_chart(self):
        git_page = self.git_view()

        for marker in (
            "class=deliveryInsightSection", ">Delivery economics<", ">Signals<",
            ">Daily shape<", "id=d-signals", "id=d-shape",
        ):
            self.assertIn(marker, git_page)
        # The period and comparable count already lead the overview.
        self.assertNotIn("id=d-insight-range", git_page)
        for removed in (
            ">Cost by pushed lines<", "id=d-map", "class=deliveryMapViewport",
        ):
            self.assertNotIn(removed, git_page)
        for removed in (
            "function drawDeliveryMap", "function deliveryMapPoints",
            "function showDeliveryMapTip", "function hideDeliveryMapTip",
            ".deliveryMapCard", ".deliveryMapSvg", ".deliveryMapPoint",
            "data-delivery-map-day", "$('d-map",
        ):
            self.assertNotIn(removed, self.page)
        self.assertLess(
            git_page.index('class="card deliveryVisual"'),
            git_page.index("class=deliveryInsightSection"),
        )
        self.assertLess(
            git_page.index("class=deliveryInsightSection"),
            git_page.index('class="card deliveryProjects"'),
        )
        self.assertEqual(git_page.count("class=deliveryInsightSection"), 1)
        self.assertIn(
            'aria-description="Conversion, typical days, and outliers. '
            'Statistics only · no quality judgment."',
            git_page,
        )

    def test_git_evidence_explorer_and_linked_day_inspector_are_present(self):
        git_page = self.git_view()

        for marker in (
            "aria-controls=d-evidence-panel", "id=d-evidence-panel hidden",
            "id=d-evidence-spend", "id=d-evidence-freshness",
            "data-delivery-evidence-filter=comparable",
            "id=d-day-inspector hidden", "id=d-day-prev", "id=d-day-next",
            "id=d-day-close", "id=d-evidence-filter",
            ">Evidence<",
        ):
            self.assertIn(marker, git_page)

        self.assertIn(".deliveryChartTip{display:none!important}", self.page)

    def test_signals_card_keeps_a_fixed_scrollable_frame(self):
        card_rule = re.search(
            r"\.deliverySignalCard\{([^}]*)\}", self.page,
        )
        list_rule = re.search(
            r"\.deliverySignalList\{([^}]*)\}", self.page,
        )

        self.assertIsNotNone(card_rule)
        self.assertIsNotNone(list_rule)
        for declaration in (
            "display:flex", "height:360px", "min-height:0",
            "flex-direction:column",
        ):
            self.assertIn(declaration, card_rule.group(1))
        for declaration in (
            "flex:1", "min-height:0", "overflow-y:auto",
            "overscroll-behavior:contain", "scrollbar-gutter:stable",
        ):
            self.assertIn(declaration, list_rule.group(1))

    def test_projects_table_keeps_only_the_primary_delivery_measures(self):
        git_page = self.git_view()
        table = git_page.split("id=d-project-table", 1)[1].split(
            "</table>", 1,
        )[0]

        for label in (">Project<", ">Spend<", ">Pushed lines<", "Spend / 1K"):
            self.assertIn(label, table)
        for removed in (
            ">Evidence<", "Vs previous period",
            "data-delivery-sort=comparison", "colspan=6",
        ):
            self.assertNotIn(removed, table)
        self.assertIn("id=d-evidence-filter", git_page)
        renderer = self.page.split("function renderDeliveryTable", 1)[1].split(
            "function deliveryDateLabel", 1,
        )[0]
        self.assertIn("colspan=4", renderer)
        self.assertNotIn("colspan=6", renderer)
        self.assertNotIn("data-label=\"Evidence\"", renderer)
        self.assertNotIn("data-label=\"Change\"", renderer)
        self.assertNotIn("deliveryEvidenceBadge", self.page)
        self.assertNotIn("if(key==='comparison')", self.page)
        self.assertNotIn("'spend_per_1k','comparison'", self.page)

    def test_git_compact_project_selects_do_not_clip_their_text(self):
        self.assertIn(
            ".deliveryEvidenceFilter select,.deliveryMobileSort select"
            "{padding-top:4px;padding-bottom:4px}",
            self.page,
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_project_evidence_statuses_and_filters_keep_unavailable_distinct(self):
        driver = """
const rows=[
 {project:'both',changed_lines:100,covered_cost:5,availability:{code_pushed:true,cost:true}},
 {project:'spend',changed_lines:0,covered_cost:5,availability:{code_pushed:false,cost:true}},
 {project:'git',changed_lines:100,covered_cost:0,availability:{code_pushed:true,cost:false}},
 {project:'none',changed_lines:0,covered_cost:0,availability:{code_pushed:false,cost:false}},
];
console.log(JSON.stringify({
 statuses:rows.map(row=>deliveryProjectEvidence(row)),
 comparable:deliveryFilteredProjectRows(rows,'comparable').map(row=>row.project),
 spend:deliveryFilteredProjectRows(rows,'spend_only').map(row=>row.project),
 git:deliveryFilteredProjectRows(rows,'git_only').map(row=>row.project),
 unavailable:deliveryFilteredProjectRows(rows,'unavailable').map(row=>row.project),
 all:deliveryFilteredProjectRows(rows,'all').map(row=>row.project),
}));
"""
        payload = self.run_js(
            ["deliveryProjectEvidence", "deliveryFilteredProjectRows"], driver,
            consts=(r"^const DELIVERY_EVIDENCE_FILTERS=\[.*\];$",),
        )

        self.assertEqual(
            [status["key"] for status in payload["statuses"]],
            ["comparable", "spend_only", "git_only", "unavailable"],
        )
        self.assertEqual(
            [status["label"] for status in payload["statuses"]],
            ["Comparable", "Spend only", "Git only", "No period evidence"],
        )
        self.assertEqual(payload["comparable"], ["both"])
        self.assertEqual(payload["spend"], ["spend"])
        self.assertEqual(payload["git"], ["git"])
        self.assertEqual(payload["unavailable"], ["none"])
        self.assertEqual(payload["all"], ["both", "spend", "git", "none"])

    def test_daily_chart_explains_one_pushed_code_measure(self):
        git_page = self.git_view()

        self.assertIn("Code pushed by day", git_page)
        self.assertIn(
            'aria-description="Added + deleted text lines per day. '
            'Select a day for spend."',
            git_page,
        )
        self.assertNotIn(
            "<p>Added + deleted text lines per day. "
            "Select a day for spend.</p>",
            git_page,
        )
        self.assertIn('aria-label="Daily pushed text lines"', git_page)
        for removed_marker in (
            "7-day Spend / 1K", ">Typical day<", ">Spend, no push<",
            "id=d-legend-typical", "id=d-legend-quiet",
        ):
            self.assertNotIn(removed_marker, git_page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_git_evidence_ratio_help_resets_when_refresh_becomes_unavailable(self):
        helper = _extract_block(
            self.page, "function setDeliveryEvidenceRatio(text,detail)",
        )
        driver = """
const ratio={textContent:'',dataset:{},description:'',setAttribute(name,value){
 if(name==='aria-description')this.description=value;
}};
const $=id=>ratio;
""" + helper + """
setDeliveryEvidenceRatio('1 / 20 comparable','1 of 20 projects can compare ratios.');
const loaded={text:ratio.textContent,tip:ratio.dataset.tip,description:ratio.description};
setDeliveryEvidenceRatio(
 'Git evidence unavailable.',
 'Git evidence unavailable. Ratios require overlapping spend and Git evidence.'
);
console.log(JSON.stringify({loaded,unavailable:{
 text:ratio.textContent,tip:ratio.dataset.tip,description:ratio.description
}}));
"""
        result = subprocess.run(
            ["node", "-e", driver], capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout), {
            "loaded": {
                "text": "1 / 20 comparable",
                "tip": "1 of 20 projects can compare ratios.",
                "description": "1 of 20 projects can compare ratios.",
            },
            "unavailable": {
                "text": "Git evidence unavailable.",
                "tip": "Git evidence unavailable. Ratios require overlapping spend and Git evidence.",
                "description": "Git evidence unavailable. Ratios require overlapping spend and Git evidence.",
            },
        })
        self.assertIn("setDeliveryEvidenceRatio(selected?", self.page)
        self.assertIn("setDeliveryEvidenceRatio('Git evidence unavailable.'", self.page)
        self.assertNotIn(
            "$('d-evidence-ratio').textContent='Git evidence unavailable.'",
            self.page,
        )

    def test_model_table_reports_attributed_lines_by_model_as_an_estimate(self):
        git_page = self.git_view()
        self.assertLess(git_page.index("id=d-model-table"), git_page.index("id=d-project-table"))
        table = git_page.split("id=d-model-table", 1)[1].split("</table>", 1)[0]
        for label in (">Model<", ">App<", ">Effort<", ">Spend<", ">Est. lines<"):
            self.assertIn(label, table)
        self.assertNotIn("Lines / $", table)
        self.assertNotIn("lines_per_dollar", self.page)
        self.assertIn(">Code by model</h2>", git_page)
        self.assertIn("id=d-model-note", git_page)
        self.assertIn("split by each model", git_page)
        self.assertIn('aria-description="Estimate. Each project', git_page)
        self.assertIn("renderDeliveryModelTable(payload?.model_rows", self.page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_model_table_renders_spend_and_lines_without_a_rate_column(self):
        result = self.run_js(
            ["deliveryModelSortValue", "sortedDeliveryModelRows", "renderDeliveryModelTable"],
            """
let deliveryModelSort={key:'covered_cost',direction:'asc'};
globalThis.runtimeName=String;
const esc=s=>String(s),modelEffortLabel=row=>row.reasoning_effort||'unavailable';
const nodes={'d-model-note':{textContent:''},'d-model-table':{tbody:{innerHTML:''},querySelector(){return this.tbody},querySelectorAll(){return []}}};
const $=id=>nodes[id];
const rows=[{model:'opus',runtime:'Claude Code',covered_cost:9,attributed_lines:412},{model:'haiku',runtime:'Claude Code',covered_cost:0.4,attributed_lines:18}];
renderDeliveryModelTable(rows,{available:true,comparable_lines:430,attributed_lines:430,truncated:false});
const body=nodes['d-model-table'].tbody.innerHTML,note=nodes['d-model-note'].textContent;
renderDeliveryModelTable([],{available:false,comparable_lines:0,attributed_lines:0});
console.log(JSON.stringify({body,note,cells:(body.match(/<td/g)||[]).length,empty:nodes['d-model-table'].tbody.innerHTML,emptyNote:nodes['d-model-note'].textContent}));
""",
        )
        self.assertEqual(result["note"], "430 / 430 lines attributed")
        self.assertEqual(result["cells"], 10)
        self.assertLess(result["body"].index("haiku"), result["body"].index("opus"))
        self.assertNotIn("/ $", result["body"])
        self.assertNotIn("deliverySpendShare", result["body"])
        self.assertIn("colspan=5", result["empty"])
        self.assertEqual(result["emptyNote"], "No model lines in this period.")

    def test_project_rows_encode_spend_share_and_line_composition(self):
        for marker in (
            "class=deliverySpendShare", "class=deliveryComposition",
            ".deliverySpendShare i{display:block;width:calc(var(--share,0)*1%)",
            "of covered spend in this period",
        ):
            self.assertIn(marker, self.page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_ratio_formatting_never_truncates_a_rounded_whole_number(self):
        payload = self.run_js(
            ["deliveryRatio"],
            "\nconsole.log(JSON.stringify({"
            "low:deliveryRatio(7.1224),trailing:deliveryRatio(7.10),"
            "whole:deliveryRatio(7),rounded:deliveryRatio(99.996),"
            "tens:deliveryRatio(25.077),large:deliveryRatio(1500),"
            "missing:deliveryRatio(null)}));",
        )

        self.assertEqual(payload, {
            "low": "7.12", "trailing": "7.1", "whole": "7", "rounded": "100",
            "tens": "25.1", "large": "1.5K", "missing": "--",
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_daily_series_drop_quiet_days_and_low_volume_ratio_days(self):
        driver = """
const payload={days:[
 {day:'2026-01-01',changed_lines:0,comparable_changed_lines:0,covered_cost:4,spend_per_1k:null,
  availability:{code_pushed:true,cost:true,spend_per_1k:false},
  efficiency:{delivery_yield:null,availability:{delivery_yield:false}}},
 {day:'2026-01-02',changed_lines:10,comparable_changed_lines:10,covered_cost:9,spend_per_1k:900,
  availability:{code_pushed:true,cost:true,spend_per_1k:true},
  efficiency:{delivery_yield:.4,availability:{delivery_yield:true}}},
 {day:'2026-01-03',changed_lines:200,comparable_changed_lines:200,covered_cost:4,spend_per_1k:20,
  availability:{code_pushed:true,cost:true,spend_per_1k:true},
  efficiency:{delivery_yield:8,availability:{delivery_yield:true}}},
 {day:'2026-01-04',changed_lines:600,comparable_changed_lines:600,covered_cost:6,spend_per_1k:10,
  availability:{code_pushed:true,cost:true,spend_per_1k:true},
  efficiency:{delivery_yield:12,availability:{delivery_yield:true}}},
]};
console.log(JSON.stringify({
 intensity:deliveryDaySeries(payload,'spend_per_1k'),
 lines:deliveryDaySeries(payload,'changed_lines'),
 yield:deliveryDaySeries(payload,'delivery_yield'),
 empty:deliveryDistribution([]),
 spread:deliveryDistribution([10,20,30,120]),
}));
"""
        payload = self.run_js(
            [
                "deliveryQuantile", "deliveryDistribution", "deliveryRatioDay",
                "deliveryIntensityDays", "deliveryDaySeries",
            ],
            driver,
            consts=(r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        )

        self.assertEqual(payload["intensity"], [20, 10])
        self.assertEqual(payload["lines"], [10, 200, 600])
        self.assertEqual(payload["yield"], [8, 12])
        self.assertIsNone(payload["empty"])
        self.assertEqual(payload["spread"], {
            "count": 4, "min": 10, "max": 120,
            "p25": 17.5, "median": 25, "p75": 52.5,
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_signal_actions_link_peak_day_project_and_coverage_explorer(self):
        driver = """
const day=(iso,intensity)=>({day:iso,changed_lines:200,comparable_changed_lines:200,
 covered_cost:intensity*.2,spend_per_1k:intensity,
 availability:{code_pushed:true,cost:true,spend_per_1k:true},
 efficiency:{availability:{delivery_yield:false}}});
const payload={
 overall:{added:800,deleted:200,changed_lines:1000,availability:{code_pushed:true},
  efficiency:{availability:{delivery_yield:false}}},
 comparison:{available:false},coverage:{selected_repositories:4,comparable_repositories:2},
 days:[day('2026-01-01',10),day('2026-01-02',20),day('2026-01-03',30),day('2026-01-04',120)],
 project_rows:[
  {project:'alpha · aaaaaa',covered_cost:90,availability:{cost:true}},
  {project:'beta · bbbbbb',covered_cost:10,availability:{cost:true}},
 ],
};
console.log(JSON.stringify(deliverySignals(payload).filter(row=>row.action).map(row=>({
 key:row.key,action:row.action,value:row.value,
}))));
"""
        payload = self.run_js(
            [
                "deliveryPercent", "deliveryRatio", "deliveryMultiple",
                "deliveryQuantile", "deliveryDistribution", "deliveryRatioDay",
                "deliveryIntensityDays", "deliveryDateLabel",
                "deliveryProjectName", "deliverySignals",
            ],
            driver,
            consts=(r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        )

        self.assertEqual(payload, [
            {"key": "peak_day", "action": "day", "value": "2026-01-04"},
            {"key": "concentration", "action": "project", "value": "alpha · aaaaaa"},
            {"key": "coverage", "action": "coverage", "value": ""},
        ])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_peak_day_signal_selects_after_scrolling_the_chart(self):
        driver = """
let handler=null,selected='',deliveryIgnorePointerSelection=false;
const button={dataset:{deliverySignalAction:'day',deliverySignalValue:'2026-01-04'},
 addEventListener:(name,callback)=>{if(name==='click')handler=callback;}};
const list={innerHTML:'',querySelectorAll:()=>[button]};
const chart={scrollIntoView:()=>{selected='2026-01-01';}};
const $=id=>id==='d-signals'?list:id==='d-chart-wrap'?chart:null;
const esc=value=>String(value);
const deliverySignals=()=>[{kind:'warn',title:'Peak day',text:'Open day',
 action:'day',value:'2026-01-04'}];
const selectDeliveryDay=day=>{selected=day;};
const selectDeliveryProject=()=>{};
const setDeliveryEvidencePanel=()=>{};
renderDeliverySignals({});
handler({stopPropagation(){}});
const afterSignal=selected;
selectDeliveryDayFromPointer('2026-01-01');
const afterIncidentalHover=selected;
deliveryIgnorePointerSelection=false;
selectDeliveryDayFromPointer('2026-01-02');
console.log(JSON.stringify({afterSignal,afterIncidentalHover,afterPointerMove:selected}));
"""
        payload = self.run_js(
            ["selectDeliveryDayFromPointer", "renderDeliverySignals"], driver,
        )

        self.assertEqual(payload, {
            "afterSignal": "2026-01-04",
            "afterIncidentalHover": "2026-01-04",
            "afterPointerMove": "2026-01-02",
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_signals_rank_trend_yield_outlier_and_evidence_caveats(self):
        driver = """
const day=(iso,lines,cost,intensity)=>({day:iso,changed_lines:lines,
 comparable_changed_lines:lines,covered_cost:cost,spend_per_1k:intensity,
 availability:{code_pushed:true,cost:true,spend_per_1k:intensity!==null},
 efficiency:{delivery_yield:null,availability:{delivery_yield:false}}});
const payload={
 overall:{added:800,deleted:200,changed_lines:1000,covered_cost:50,spend_per_1k:50,
  availability:{cost:true,code_pushed:true,spend_per_1k:true},
  efficiency:{delivery_yield:6.5,availability:{delivery_yield:true}}},
 comparison:{available:true,code_pushed_pct:120,spend_per_1k_pct:-25,delivery_yield_pct:30},
 coverage:{selected_repositories:4,comparable_repositories:2},
 days:[day('2026-01-01',200,2,10),day('2026-01-02',200,4,20),
  day('2026-01-03',200,6,30),day('2026-01-04',200,24,120),
  day('2026-01-05',10,9,900),day('2026-01-06',0,7,null)],
 project_rows:[],
};
console.log(JSON.stringify(deliverySignals(payload).map(row=>(
 {key:row.key,kind:row.kind,title:row.title,text:row.text}))));
"""
        payload = self.run_js(
            [
                "deliveryPercent", "deliveryRatio", "deliveryMultiple",
                "deliveryQuantile", "deliveryDistribution", "deliveryRatioDay",
                "deliveryIntensityDays", "deliveryDateLabel",
                "deliveryProjectName", "deliverySignals",
            ],
            driver,
            consts=(r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        )

        self.assertEqual([row["key"] for row in payload], [
            "intensity_trend", "push_yield", "peak_day", "quiet_days",
            "coverage",
        ])
        self.assertEqual([row["kind"] for row in payload], [
            "neutral", "neutral", "warn", "neutral", "neutral",
        ])
        self.assertEqual(payload[0]["title"], "Cost intensity fell 25%")
        self.assertEqual(
            payload[1]["title"], "6.5 pushed lines per 1K output tokens",
        )
        self.assertIn("4.8× the typical Spend / 1K", payload[2]["title"])
        # Trend and yield signals carry no text: the overview deltas say it once.
        self.assertEqual(payload[0]["text"], "")
        self.assertEqual(payload[1]["text"], "")
        self.assertEqual(
            payload[3]["title"],
            "1 of 6 days had spend but no pushes",
        )
        self.assertIn("later push", payload[3]["text"])
        self.assertEqual(
            payload[4]["title"],
            "2 of 4 projects have both spend and Git",
        )
        self.assertEqual(
            payload[4]["text"],
            "Ratios use only these; the rest may shift them.",
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_signals_report_coverage_and_concentration_without_a_trend(self):
        driver = """
const payload={
 overall:{added:0,deleted:0,changed_lines:0,covered_cost:0,
  availability:{cost:false,code_pushed:false,spend_per_1k:false},
  efficiency:{availability:{delivery_yield:false}}},
 comparison:{available:false},
 coverage:{selected_repositories:5,comparable_repositories:1},
 days:[],
 project_rows:[
  {project:'alpha · aaaaaa',covered_cost:90,availability:{cost:true}},
  {project:'beta · bbbbbb',covered_cost:10,availability:{cost:true}},
 ],
};
        console.log(JSON.stringify(deliverySignals(payload).map(row=>(
         {key:row.key,kind:row.kind,title:row.title,text:row.text}))));
"""
        payload = self.run_js(
            [
                "deliveryPercent", "deliveryRatio", "deliveryMultiple",
                "deliveryQuantile", "deliveryDistribution", "deliveryRatioDay",
                "deliveryIntensityDays", "deliveryDateLabel",
                "deliveryProjectName", "deliverySignals",
            ],
            driver,
            consts=(r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        )

        self.assertEqual([row["key"] for row in payload], [
            "concentration", "coverage",
        ])
        self.assertEqual(
            payload[0]["title"], "90% of covered spend sits in alpha",
        )
        self.assertEqual(
            payload[1]["title"],
            "1 of 5 projects have both spend and Git",
        )
        self.assertEqual(
            payload[1]["text"],
            "Ratios use only these; the rest may shift them.",
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_git_trends_describe_direction_without_good_or_bad_tones(self):
        driver = """
const esc=value=>String(value);
const higher=percentTrendDelta(12,'prior 7 days'),lower=percentTrendDelta(-8,'prior 7 days');
console.log(JSON.stringify({
 comparison:deliveryComparisonText({available:true,code_pushed_pct:12,spend_per_1k_pct:-8}),
 higher,lower,unavailable:percentTrendDelta(null,'prior 7 days'),
 higherTone:trendTone(higher,''),lowerTone:trendTone(lower,''),
}));
"""
        payload = self.run_js(
            ["deliveryPercent", "deliveryComparisonText", "percentTrendDelta", "trendTone"],
            driver,
        )

        self.assertNotIn("class=good", payload["comparison"])
        self.assertNotIn("deliveryTrendBad", payload["comparison"])
        self.assertEqual(payload["higher"], {"text": "↑ 12.0% vs prior 7 days", "direction": "up"})
        self.assertEqual(payload["lower"], {"text": "↓ 8.0% vs prior 7 days", "direction": "down"})
        self.assertEqual(payload["unavailable"]["direction"], "")
        self.assertEqual(payload["higherTone"], "")
        self.assertEqual(payload["lowerTone"], "")
        for metric in ("code_pushed_pct", "spend_per_1k_pct", "delivery_yield_pct"):
            self.assertRegex(self.page, r"renderTrendDelta\('d-[a-z-]+-change',gitDelta\('" + metric + r"'\),'',")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_chart_selection_survives_the_bubbled_document_click(self):
        preamble = """
const handlers={};
class Element{
 constructor(areas=[]){this.areas=areas;}
 closest(selector){return this.areas.includes(selector)?this:null;}
}
const buttons=[{dataset:{deliveryDay:'2026-01-01'},pressed:'false',
 setAttribute(name,value){if(name==='aria-pressed')this.pressed=value;},scrollIntoView(){}}];
const nodes={
 'd-chart-tip':{hidden:true,innerHTML:'',style:{}},
 'd-chart-hits':{querySelectorAll(selector){
  return selector.includes('[aria-pressed=true]')?buttons.filter(button=>button.pressed==='true'):buttons;
 }},
 'd-day-inspector':{hidden:true},
 'd-day-title':{textContent:''},'d-day-note':{textContent:''},
 'd-day-metrics':{innerHTML:''},'d-day-prev':{disabled:false},'d-day-next':{disabled:false},
};
const $=id=>nodes[id];
const document={activeElement:null,addEventListener:(name,handler)=>{handlers[name]=handler;}};
const esc=value=>String(value);
let deliverySelectedDay='';
const deliveryPayload={days:[{day:'2026-01-01',added:80,deleted:20,covered_cost:2,
 changed_lines:100,comparable_changed_lines:100,spend_per_1k:20,rolling_spend_per_1k:20,
 availability:{cost:true,spend_per_1k:true,rolling_spend_per_1k:true}}]};
"""
        click_start = self.page.index("document.addEventListener('click',event=>{")
        click_end = self.page.index("\n});", click_start) + len("\n});")
        driver = """
selectDeliveryDay('2026-01-01');
handlers.click({target:new Element(['#d-chart-wrap'])});
const afterChart={selected:deliverySelectedDay,pressed:buttons[0].pressed,
 hidden:nodes['d-chart-tip'].hidden,
 inspectorHidden:nodes['d-day-inspector'].hidden,dayTitle:nodes['d-day-title'].textContent};
handlers.click({target:new Element([])});
console.log(JSON.stringify({afterChart,afterOutside:{selected:deliverySelectedDay,
 pressed:buttons[0].pressed,
 hidden:nodes['d-chart-tip'].hidden,inspectorHidden:nodes['d-day-inspector'].hidden}}));
"""
        script = preamble + delivery_js(
            self.page, [
                "deliveryDateLabel", "deliveryCommitsMeasured",
                "renderDeliveryDayInspector",
                "dismissGitChartInspector", "selectDeliveryDay",
            ],
            consts=(r"^const DELIVERY_CHART_INSET=\{[^\n]*\};$", r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        ) + "\n" + self.page[click_start:click_end] + driver
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True,
        )

        self.assertEqual(json.loads(result.stdout), {
            "afterChart": {
                "selected": "2026-01-01", "pressed": "true", "hidden": False,
                "inspectorHidden": False, "dayTitle": "Jan 1",
            },
            "afterOutside": {
                "selected": "", "pressed": "false",
                "hidden": True, "inspectorHidden": True,
            },
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_shape_uses_observed_range_until_five_days_qualify(self):
        driver = """
console.log(JSON.stringify({
 sparse:deliveryShapeRange(deliveryDistribution([10,20,120])),
 stable:deliveryShapeRange(deliveryDistribution([10,20,30,40,50])),
}));
"""
        payload = self.run_js(
            ["deliveryQuantile", "deliveryDistribution", "deliveryShapeRange"],
            driver,
        )

        self.assertEqual(payload["sparse"], {
            "label": "Observed range", "low": 10, "high": 120,
        })
        self.assertEqual(payload["stable"], {
            "label": "Middle half", "low": 20, "high": 40,
        })

    def test_narrow_git_charts_use_scrollable_legible_viewports(self):
        git_page = self.git_view()

        for marker in (
            "class=deliveryChartViewport", "class=deliveryMobileScrollHint",
        ):
            self.assertIn(marker, git_page)
        for marker in (
            ".deliveryChartViewport{",
            ".deliveryChartWrap{min-width:720px}",
            ".deliveryMobileScrollHint{display:none}",
            ".deliveryShapeHeader{display:none}",
            'data-label="${esc(range.label)}"',
        ):
            self.assertIn(marker, self.page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_daily_chart_draws_only_pushed_line_bars(self):
        preamble = """
const nodes={};
const stub=()=>({innerHTML:'',hidden:false,style:{setProperty(){}},
 querySelectorAll:()=>[],classList:{toggle(){},add(){}},setAttribute(){},textContent:''});
const $=id=>(nodes[id]=nodes[id]||stub());
const esc=value=>String(value);
let deliverySelectedDay='';
const deliveryPayload={days:[]};
"""
        driver = """
const day=(iso,lines,cost,intensity)=>({day:iso,added:Math.round(lines*.8),
 deleted:Math.round(lines*.2),changed_lines:lines,comparable_changed_lines:lines,
 covered_cost:cost,spend_per_1k:intensity,rolling_spend_per_1k:intensity,
 availability:{code_pushed:true,cost:true,spend_per_1k:intensity!==null,
  rolling_spend_per_1k:intensity!==null},
 efficiency:{delivery_yield:null,availability:{delivery_yield:false}}});
const earned=[day('2026-01-01',200,2,10),day('2026-01-02',200,4,20),
 day('2026-01-03',200,6,30),day('2026-01-04',200,24,120),day('2026-01-05',0,7,null)];
drawDeliveryChart(earned);
const full=nodes['d-daily-chart'].innerHTML;
const report={
 added:(full.match(/class=added /g)||[]).length,
 deleted:(full.match(/class=deleted /g)||[]).length,
 costLine:/class=costLine /.test(full),
 costArea:/class=costArea /.test(full),
 costDot:/class=costDot /.test(full),
 typical:/class=typical /.test(full),
 quiet:/class=quiet /.test(full),
 spendAxis:full.includes('7-DAY SPEND / 1K LINES'),
 hitTop:nodes['d-chart-hits'].style.top,
};
console.log(JSON.stringify(report));
"""
        script = preamble + delivery_js(
            self.page,
            [
                "deliveryDateLabel",
                "dismissGitChartInspector", "selectDeliveryDay", "drawDeliveryChart",
            ],
            consts=(r"^const DELIVERY_CHART_INSET=\{[^\n]*\};$", r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        ) + driver
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True,
        )

        self.assertEqual(json.loads(result.stdout), {
            "added": 4,
            "deleted": 4,
            "costLine": False,
            "costArea": False,
            "costDot": False,
            "typical": False,
            "quiet": False,
            "spendAxis": False,
            "hitTop": "38px",
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_daily_bars_take_dots_only_when_eight_pixels_on_both_sides(self):
        preamble = """
const nodes={};
const stub=()=>({innerHTML:'',hidden:false,style:{setProperty(){}},
 querySelectorAll:()=>[],classList:{toggle(){},add(){}},setAttribute(){},textContent:''});
const $=id=>(nodes[id]=nodes[id]||stub());
const esc=value=>String(value);
let deliverySelectedDay='';
const deliveryPayload={days:[]};
"""
        driver = """
const day=(iso,lines)=>({day:iso,added:Math.round(lines*.8),deleted:Math.round(lines*.2),changed_lines:lines});
const dots=()=>(nodes['d-daily-chart'].innerHTML.match(/ data-dots /g)||[]).length;
drawDeliveryChart([day('2026-01-01',200),day('2026-01-02',200),day('2026-01-03',200),day('2026-01-04',200),day('2026-01-05',4)]);
const wide=dots(),wideRects=(nodes['d-daily-chart'].innerHTML.match(/<rect /g)||[]).length;
drawDeliveryChart(Array.from({length:90},(_,index)=>day(`2026-01-${String(index%28+1).padStart(2,'0')}`,200)));
console.log(JSON.stringify({wide,wideRects,narrow:dots()}));
"""
        script = preamble + delivery_js(
            self.page, ["deliveryDateLabel", "dismissGitChartInspector", "selectDeliveryDay", "drawDeliveryChart"],
            consts=(r"^const DELIVERY_CHART_INSET=\{[^\n]*\};$", r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        ) + driver
        result = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        # Four 200-line days: both segments are tall and 34px wide. The 4-line day's segments are under 8px tall.
        self.assertEqual(result, {"wide": 8, "wideRects": 10, "narrow": 0})
        self.assertIn(".deliveryChart rect[data-dots]{-webkit-mask:var(--data-mask-up);mask:var(--data-mask-up)}", self.page)
        self.assertIn(".deliveryVisual:has(rect[data-dots]) .deliveryLegend i{", self.page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_day_buttons_share_one_set_of_delegated_handlers(self):
        bindings = "\n".join(re.findall(
            r"^(?:const deliveryDayButton=.*|\$\('d-chart-hits'\)\.addEventListener\('(?:pointerover|focusin|click)',.*)$",
            self.page, re.MULTILINE))
        driver = """
const listeners={},calls=[];
class Element{constructor(day,inside=[]){this.day=day;this.inside=inside;this.dataset={deliveryDay:day};}
 closest(selector){return this.day?this:null;}contains(node){return node===this||this.inside.includes(node);}}
const $=id=>({addEventListener(name,handler){listeners[name]=handler;}});
const selectDeliveryDay=(day,button)=>calls.push(['select',day]);
const selectDeliveryDayFromPointer=(day,button)=>calls.push(['pointer',day]);
""" + bindings + """
const button=new Element('2026-01-02'),blank=new Element('');
listeners.pointerover({target:button,relatedTarget:null});
listeners.pointerover({target:button,relatedTarget:button});
listeners.pointerover({target:blank,relatedTarget:null});
listeners.focusin({target:button});
listeners.click({target:button});
listeners.click({target:blank});
console.log(JSON.stringify({calls,bound:Object.keys(listeners).sort()}));
"""
        result = json.loads(subprocess.run(["node", "-e", driver], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(result["bound"], ["click", "focusin", "pointerover"])
        self.assertEqual(result["calls"], [["pointer", "2026-01-02"], ["select", "2026-01-02"], ["select", "2026-01-02"]])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_an_identical_git_reload_skips_the_render(self):
        driver = """
const $=()=>({style:{setProperty(){}},classList:{add(){}},removeAttribute(){},setAttribute(){},querySelector:()=>({}),textContent:''});
let deliveryRequest=0,deliveryRange='30',deliveryProject='',deliveryLoading=false,deliveryLastLoadedAt=0,deliveryPayload=null,deliveryRetryTimer=0,deliveryLoadRetries=0;
const renders=[],renderGitBranches=()=>{},setDeliveryEvidenceRatio=()=>{},setTimeout=()=>0,clearTimeout=()=>{};
const renderDelivery=payload=>{renders.push(payload.n);deliveryPayload=payload;};
let body='{"n":1,"coverage":{"last_checked":1}}',fail=false;
const fetch=async()=>{if(fail)throw new Error('offline');return {ok:true,json:async()=>JSON.parse(body)};};
""" + _extract_block(self.page, "async function loadDelivery(") + """
(async()=>{
 await loadDelivery();await loadDelivery();const same=renders.length;
 deliveryRange='7';await loadDelivery();const range=renders.length;
 body='{"n":2,"coverage":{"last_checked":1}}';await loadDelivery();const changed=renders.length;
 fail=true;await loadDelivery();fail=false;await loadDelivery();const recovered=renders.length;
 loadDelivery.renderedKey='';await loadDelivery();const cleared=renders.length;
 console.log(JSON.stringify({same,range,changed,recovered,cleared,renders}));
})();
"""
        result = json.loads(subprocess.run(["node", "-e", driver], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(result["same"], 1, "an identical reload repaints nothing")
        self.assertEqual(result["range"], 2, "a new query always repaints")
        self.assertEqual(result["changed"], 3)
        self.assertEqual(result["recovered"], 4, "after an error state the same payload is painted again")
        self.assertEqual(result["cleared"], 5, "clearing Git evidence forgets the last render")
        self.assertIn("deliveryLastLoadedAt=0;loadDelivery.renderedKey='';", self.page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard JavaScript")
    def test_shape_rows_expose_each_measure_with_its_own_day_count(self):
        driver = """
const payload={days:[
 {day:'2026-01-01',changed_lines:200,comparable_changed_lines:200,covered_cost:4,spend_per_1k:20,
  availability:{code_pushed:true,cost:true,spend_per_1k:true},
  efficiency:{delivery_yield:8,availability:{delivery_yield:true}}},
 {day:'2026-01-02',changed_lines:600,comparable_changed_lines:600,covered_cost:6,spend_per_1k:10,
  availability:{code_pushed:true,cost:true,spend_per_1k:true},
  efficiency:{delivery_yield:null,availability:{delivery_yield:false}}},
]};
console.log(JSON.stringify(deliveryShapeRows(payload).map(row=>({
 key:row.key,label:row.label,count:row.distribution?row.distribution.count:null,
 median:row.distribution?row.format(row.distribution.median):null}))));
"""
        payload = self.run_js(
            [
                "deliveryRatio", "deliveryQuantile", "deliveryDistribution",
                "deliveryRatioDay", "deliveryIntensityDays", "deliveryDaySeries",
                "deliveryShapeRows",
            ],
            driver,
            blocks=("const DELIVERY_SHAPE_METRICS=[",),
            consts=(r"^const DELIVERY_MIN_RATIO_LINES=\d+;$",),
        )

        self.assertEqual(payload, [
            {"key": "spend_per_1k", "label": "Spend / 1K", "count": 2,
             "median": "$15.00"},
            {"key": "changed_lines", "label": "Lines / push day", "count": 2,
             "median": "400"},
            {"key": "delivery_yield", "label": "Push yield", "count": 1,
             "median": "8"},
        ])



V1_LEDGER_SCHEMA = (
    "CREATE TABLE delivery_observations (repo_key TEXT NOT NULL, object_key TEXT NOT NULL, "
    "observed_at INTEGER NOT NULL, day TEXT NOT NULL, added INTEGER NOT NULL, deleted INTEGER NOT NULL, "
    "PRIMARY KEY (repo_key, object_key))",
    "CREATE TABLE delivery_seen (repo_key TEXT NOT NULL, object_key TEXT NOT NULL, "
    "PRIMARY KEY (repo_key, object_key))",
    "CREATE TABLE delivery_project_mappings (project_key TEXT PRIMARY KEY, repo_key TEXT NOT NULL)",
    "CREATE TABLE delivery_repository_coverage (repo_key TEXT PRIMARY KEY, measured INTEGER NOT NULL, "
    "partial INTEGER NOT NULL, checked_at INTEGER NOT NULL)",
    "CREATE TABLE delivery_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE delivery_commit_labels (repo_key TEXT NOT NULL, object_key TEXT NOT NULL, "
    "work_type TEXT NOT NULL, confidence REAL NOT NULL, version TEXT NOT NULL, model TEXT NOT NULL, "
    "labeled_at INTEGER NOT NULL, PRIMARY KEY (repo_key, object_key))",
)


class GitBranchLedgerTests(unittest.TestCase):
    def test_schema_one_ledger_migrates_to_two_and_keeps_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "delivery.sqlite3"
            with sqlite3.connect(path) as connection:
                for statement in V1_LEDGER_SCHEMA:
                    connection.execute(statement)
                connection.execute("INSERT INTO delivery_metadata VALUES ('salt', 'v1-salt')")
                connection.execute(
                    "INSERT INTO delivery_observations VALUES ('repo', 'obj', 1, '2026-09-03', 5, 1)")
                connection.execute("INSERT INTO delivery_seen VALUES ('repo', 'obj')")
                connection.execute("PRAGMA user_version = 1")

            ledger = git_delivery.GitDeliveryLedger(str(path))

            self.assertEqual(git_delivery.LEDGER_SCHEMA_VERSION, 2)
            self.assertEqual(ledger.salt, "v1-salt")
            self.assertEqual([row["object_key"] for row in ledger.rows()], ["obj"])
            with sqlite3.connect(path) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
                tables = {row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertTrue({"delivery_branch_pushes", "delivery_branch_commits",
                             "delivery_branch_defaults"} <= tables)
            self.assertEqual(git_branches.branch_evidence(ledger, ["repo"]), {})

    def test_branch_evidence_counts_each_commit_once_per_branch_and_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = git_delivery.GitDeliveryLedger(str(Path(tmp) / "d.sqlite3"), "salt")
            git_branches.record_push(ledger, "repo", "b1", "p1", 100, True, [("c1", 3, 1)])
            git_branches.record_push(ledger, "repo", "b1", "p2", 200, True, [("c1", 3, 1), ("c2", 2, 0)])
            git_branches.record_push(ledger, "repo", "b2", "p1", 150, True, [("c1", 3, 1)])
            evidence = git_branches.branch_evidence(ledger, ["repo"])
            self.assertEqual(evidence[("repo", "b1")], {
                "pushes": 2, "first_push": 100, "last_push": 200, "commits": 2,
                "added": 5, "deleted": 1, "complete": True,
            })
            self.assertEqual(evidence[("repo", "b2")]["commits"], 1)
            self.assertEqual(ledger.rows(), [])  # branch evidence never touches project totals

            ledger.coalesce_repository("repo", "canonical")
            self.assertEqual(set(git_branches.branch_evidence(ledger, ["canonical"])),
                             {("canonical", "b1"), ("canonical", "b2")})
            ledger.clear(1)
            self.assertEqual(git_branches.branch_evidence(ledger, ["canonical"]), {})


class GitBranchScanTests(unittest.TestCase):
    """Real temporary repositories: branch pushes, own commits only, and no ref names on disk."""

    def git(self, *args, email="alice@example.com"):
        env = dict(os.environ, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_EMAIL=email,
                   GIT_AUTHOR_NAME="A", GIT_COMMITTER_NAME="A")
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=env,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name, lines, email="alice@example.com"):
        (self.repo / name).write_text("".join("{}\n".format(i) for i in range(lines)), encoding="utf-8")
        self.git("add", name, email=email)
        self.git("commit", "-qm", "c " + name, email=email)
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote, self.repo, self.ledger_path = root / "remote.git", root / "repo", root / "d.sqlite3"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.git("config", "user.email", "alice@example.com")
        self.git("config", "user.name", "Alice")
        self.commit("base.txt", 3)
        self.git("branch", "-M", "main")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-qu", "origin", "main")
        self.commit("bob.txt", 7, email="bob@example.com")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-qb", "feat/secret-one")
        self.commit("one-a.txt", 2)
        self.git("push", "-qu", "origin", "feat/secret-one")
        self.git("checkout", "-q", "main")
        self.commit("main-two.txt", 4)
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "feat/secret-one")
        self.git("merge", "-q", "--no-edit", "main")
        self.commit("one-b.txt", 1)
        self.git("push", "-q", "origin", "feat/secret-one")
        self.git("push", "-q", "origin", "feat/secret-one:feat/secret-copy")
        self.git("checkout", "-q", "main")
        self.git("checkout", "-qb", "fix/secret-two")
        self.commit("two-bob.txt", 9, email="bob@example.com")
        self.commit("two-a.txt", 5)
        self.git("push", "-qu", "origin", "fix/secret-two")
        self.candidates = [{"root": str(self.repo), "project": "repo · a1b2c3"}]

    def tearDown(self):
        self.tmp.cleanup()

    def service(self, path=None):
        return git_delivery.GitDeliveryService(
            str(path or self.ledger_path), now=lambda: time.time(), salt="branch-salt")

    def evidence(self, service, name):
        repo_key = service.repository_key(str(self.repo))
        key = git_branches.branch_key(service, repo_key, name)
        return git_branches.branch_evidence(service.ledger, [repo_key]).get((repo_key, key))

    def test_branch_pushes_record_only_own_non_merge_commits_off_main(self):
        service = self.service()
        service.scan(self.candidates)

        one = self.evidence(service, "feat/secret-one")
        self.assertEqual((one["pushes"], one["commits"], one["added"], one["deleted"]), (2, 2, 3, 0))
        self.assertTrue(one["complete"])
        copy = self.evidence(service, "feat/secret-copy")
        self.assertEqual((copy["pushes"], copy["commits"], copy["added"]), (1, 2, 3))
        two = self.evidence(service, "fix/secret-two")
        self.assertEqual((two["pushes"], two["commits"], two["added"]), (1, 1, 5))
        self.assertIsNone(self.evidence(service, "main"))

        service.scan(self.candidates)  # idempotent
        self.assertEqual(self.evidence(service, "feat/secret-one")["commits"], 2)
        self.assertEqual(self.evidence(service, "feat/secret-one")["pushes"], 2)

    def manual_scan(self, service, refs, main_history):
        repo_key = service.repository_key(str(self.repo))
        scan = git_branches.BranchScan(service, str(self.repo), repo_key, service._identity("alice@example.com"), refs)
        if main_history is not None:
            scan.observe_ref("refs/remotes/origin/main", main_history)
        tip = self.git("rev-parse", "origin/feat/secret-one")
        scan.push("refs/remotes/origin/feat/secret-one", {"oid": tip, "observed_at": 1_000_000_000}, "")
        git_branches.record_pushes(scan, str(self.repo))

    def test_push_older_than_every_trunk_entry_is_unknown_not_zero(self):
        service = self.service()
        main = self.git("rev-parse", "origin/main")
        self.manual_scan(service, ["refs/remotes/origin/main", "refs/remotes/origin/feat/secret-one"],
                         [{"oid": main, "observed_at": 2_000_000_000}])
        evidence = self.evidence(service, "feat/secret-one")
        self.assertEqual(evidence["pushes"], 1)
        self.assertFalse(evidence["complete"], "a later trunk tip may already contain the branch")
        self.assertEqual(evidence["commits"], 0)

    def test_trunk_that_is_never_a_candidate_is_read_on_demand(self):
        self.git("remote", "set-head", "origin", "main")
        self.git("pack-refs", "--all")
        service = self.service()
        real = service._select_refs
        def without_trunk(repo_key, tracked, recent):
            refs, scanned = real(repo_key, tracked, recent)
            return [ref for ref in refs if not ref.endswith("/main")], scanned
        with mock.patch.object(service, "_select_refs", side_effect=without_trunk):
            service.scan(self.candidates)
        one = self.evidence(service, "feat/secret-one")
        self.assertEqual((one["pushes"], one["commits"], one["added"]), (2, 2, 3))
        self.assertTrue(one["complete"])

    def test_unreadable_trunk_resolves_to_incomplete_within_bounded_passes(self):
        self.git("remote", "set-head", "origin", "main")
        service = self.service()
        real = service._run_git
        def failing(root, args):
            if args[:2] == ("reflog", "show") and args[-1].endswith("/main"):
                return 1, ""
            return real(root, args)
        now = int(time.time()) + 60
        with mock.patch.object(service, "_run_git", side_effect=failing):
            for attempt in range(1, git_branches.MAX_TRUNK_RETRIES + 1):
                repo_key = service.repository_key(str(self.repo))
                scan = git_branches.BranchScan(service, str(self.repo), repo_key,
                                               service._identity("alice@example.com"),
                                               ["refs/remotes/origin/feat/secret-one"])
                scan.push("refs/remotes/origin/feat/secret-one",
                          {"oid": self.git("rev-parse", "origin/feat/secret-one"), "observed_at": now}, "")
                git_branches.record_pushes(scan, str(self.repo))
                evidence = self.evidence(service, "feat/secret-one")
                if attempt < git_branches.MAX_TRUNK_RETRIES:
                    self.assertIsNone(evidence, attempt)
        self.assertEqual((evidence["pushes"], evidence["commits"]), (1, 0))
        self.assertFalse(evidence["complete"], "unknown, never a measured not-pushed or zero")

    def test_project_totals_are_unchanged_by_branch_evidence(self):
        with_branches = self.service()
        with_branches.scan(self.candidates)
        with mock.patch.object(git_branches, "record_pushes", lambda *args, **kwargs: None):
            without = self.service(Path(self.tmp.name) / "plain.sqlite3")
            without.scan(self.candidates)
        self.assertEqual(with_branches.ledger.rows(), without.ledger.rows())
        spend = [{"project": "repo · a1b2c3", "day": datetime.date.today().isoformat(),
                  "cost_available": True, "covered_cost": 2.0}]
        def query(service):
            payload = service.query("", "30", spend, ["repo · a1b2c3"], self.candidates)
            payload.pop("generated_at")
            payload["coverage"].pop("last_checked")  # each service's own scan time
            return payload
        self.assertEqual(query(with_branches), query(without))
        self.assertEqual(sum(row["added"] for row in without.ledger.rows()), 3 + 2 + 4 + 1 + 5)  # own non-merge commits only

    def test_ledger_file_never_contains_a_ref_or_branch_name(self):
        self.git("remote", "set-head", "origin", "main")
        service = self.service()
        service.scan(self.candidates)
        service.ledger.rows()
        data = b"".join(path.read_bytes() for path in Path(self.tmp.name).glob("d.sqlite3*"))
        for forbidden in (b"secret-one", b"secret-copy", b"secret-two", b"feat/", b"fix/",
                          b"refs/", b"origin", b"main"):
            self.assertNotIn(forbidden, data)
        repo_key = service.repository_key(str(self.repo))
        self.assertEqual(git_branches.default_branch_keys(service.ledger, [repo_key]),
                         {repo_key: git_branches.branch_key(service, repo_key, "main")})


if __name__ == "__main__":
    unittest.main()
