import contextlib
import http.client
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import meter
from tests.meter_support import LocalApiHttpBase
from token_meter.web import read_api
from token_meter.web.session_feed import ApiError, SessionFeed


def observed(id="runtime-id", tokens=10):
    return {
        "id": id, "provider": "codex", "client": "codex", "path": "/private/" + id,
        "title": "private prompt", "mtime": 1700000000, "tokens": tokens,
        "availability": {"tokens": True}, "models": ["gpt-5"], "turns": 1,
    }


class SessionFeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "feed.sqlite3"

    def test_restart_reconciles_and_preserves_checkpoint(self):
        server = SessionFeed(self.path)
        server.reconcile([observed()], now=1700000001)
        first = server.snapshot()
        old = first.rows[0]
        self.assertNotIn("runtime-id", str(old))
        self.assertNotIn("private", str(old))
        checkpoint = server.checkpoint(first.sequence)
        server.close()

        server = SessionFeed(self.path)
        self.addCleanup(server.close)
        server.reconcile([observed(tokens=20)], now=1700000010)
        updated = server.changes(checkpoint, limit=20)
        self.assertEqual([(item["operation"], item["session_id"]) for item in updated["changes"]],
                         [("upsert", old["session_id"])])
        self.assertEqual(updated["changes"][0]["session"]["usage"]["total_tokens"], 20)
        server.reconcile([], now=1700000020)
        deleted = server.changes(updated["next_checkpoint"], limit=20)
        self.assertEqual(deleted["changes"][0]["operation"], "delete")
        self.assertEqual(deleted["changes"][0]["session_id"], old["session_id"])

    def test_unchanged_partial_expiry_and_new_generation(self):
        server = SessionFeed(self.path, max_changes=1, retention=60)
        self.addCleanup(server.close)
        server.reconcile([observed()], now=1700000001)
        first = server.snapshot()
        checkpoint = server.checkpoint(first.sequence)
        server.reconcile([], unavailable=["codex"], now=1700000002)
        self.assertEqual(server.changes(checkpoint, limit=20)["changes"], [])
        self.assertEqual(server.snapshot().rows, first.rows)
        self.assertEqual(server.snapshot().unavailable_runtimes, ("codex",))
        server.reconcile([observed()], now=1700000003)
        self.assertEqual(server.snapshot().sequence, first.sequence)
        server.reconcile([observed(tokens=30), observed("second")], now=1700000004)
        with self.assertRaisesRegex(ApiError, "cursor_expired"):
            server.changes(checkpoint, limit=20)
        latest = server.checkpoint(server.snapshot().sequence)
        server.close()
        self.path.unlink()
        server.reconcile([observed()], now=1700000005)
        with self.assertRaisesRegex(ApiError, "cursor_expired"):
            server.changes(latest, limit=20)

    def test_coalesces_and_pages_without_skipping(self):
        server = SessionFeed(self.path)
        self.addCleanup(server.close)
        server.reconcile([], now=1700000000)
        checkpoint = server.checkpoint(0)
        for now, rows in enumerate([[observed()], [observed(tokens=20), observed("other")]], 1700000001):
            server.reconcile(rows, now=now)
        left = server.changes(checkpoint, limit=1)
        self.assertTrue(left["has_more"])
        self.assertEqual(left["changes"][0]["session"]["usage"]["total_tokens"], 20)
        right = server.changes(left["next_checkpoint"], limit=1)
        self.assertFalse(right["has_more"])
        self.assertNotEqual(left["changes"][0]["session_id"], right["changes"][0]["session_id"])
        with self.assertRaisesRegex(ApiError, "invalid_checkpoint"):
            server.changes(checkpoint[:-1] + ("0" if checkpoint[-1] != "0" else "1"), limit=1)

    def test_physical_forks_have_distinct_ids_and_locked_source_stays_visible(self):
        server = SessionFeed(self.path, confirm_absence=lambda *_: False)
        self.addCleanup(server.close)
        first = dict(observed("shared"), physical_trace_id="parent")
        second = dict(first, path="/private/fork", physical_trace_id="fork")
        server.reconcile([first, second], sources=[first, second], now=1700000005)
        snapshot = server.snapshot()
        self.assertEqual(len(snapshot.rows), 2)
        self.assertNotEqual(snapshot.rows[0]["session_id"], snapshot.rows[1]["session_id"])
        checkpoint = server.checkpoint(snapshot.sequence)
        server.reconcile([first], sources=[first], now=1700000010)
        self.assertEqual(server.changes(checkpoint, limit=20)["changes"], [])
        self.assertEqual(server.snapshot().unavailable_runtimes, ("codex",))

    def test_unconfirmed_absence_schedules_retry(self):
        confirm = mock.Mock(side_effect=[False, True])
        server = SessionFeed(self.path, confirm_absence=confirm)
        self.addCleanup(server.close)
        server.reconcile([observed()], now=1700001000)
        checkpoint = server.checkpoint(server.snapshot().sequence)
        retry_at = server.reconcile([], now=1700001001)
        self.assertEqual(retry_at, 1700001016)
        server.reconcile([], now=retry_at)
        changes = server.changes(checkpoint, limit=20)
        self.assertEqual(changes["changes"][0]["operation"], "delete")
        self.assertTrue(changes["coverage"]["complete"])

    def test_activity_changes_without_trace_changes(self):
        server = SessionFeed(self.path)
        self.addCleanup(server.close)
        row = observed()
        self.assertEqual(server.reconcile([row], now=1700000001), 1700000090)
        self.assertEqual(server.snapshot().rows[0]["state"], "active")
        before = server.checkpoint(server.snapshot().sequence)
        self.assertEqual(server.reconcile([row], now=1700000090), 1700000090 + server.retention)
        self.assertEqual(server.changes(before, limit=20)["changes"][0]["session"]["state"], "inactive_unknown")

    def test_corrupt_store_is_replaced_but_newer_schema_is_preserved(self):
        self.path.write_bytes(b"not a SQLite file")
        server = SessionFeed(self.path)
        self.addCleanup(server.close)
        server.reconcile([], now=1700000000)
        self.assertEqual(len(list(self.path.parent.glob("feed.sqlite3.corrupt-*"))), 1)
        server.close()
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=2")
        with self.assertRaisesRegex(ApiError, "feed_schema_unsupported"):
            server.reconcile([], now=1700000000)
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)


    def test_removal_checks_fresh_runtime_inventory(self):
        server = SessionFeed(self.path)
        self.addCleanup(server.close)
        row = observed()
        server.reconcile([row], now=1700002000)
        missing_id = server.snapshot().rows[0]["session_id"]
        adapter = mock.Mock()
        adapter.discover_legacy.side_effect = [[row], []]
        registry = mock.Mock()
        registry.require.return_value = adapter
        with mock.patch.object(meter, "_local_read_feed", server), \
                mock.patch.object(meter, "_read_api_filesystem_available", return_value=True), \
                mock.patch.object(meter, "runtime_registry", return_value=registry):
            self.assertFalse(meter._read_api_confirm_absence("codex", {missing_id}))
            self.assertTrue(meter._read_api_confirm_absence("codex", {missing_id}))


    def test_hermes_absence_uses_restricted_read_only_database(self):
        from token_meter.runtimes.hermes import HermesRuntimeAdapter

        database = self.path.with_name("hermes.sqlite3")
        with contextlib.closing(sqlite3.connect(database)) as db:
            with db:
                db.execute("CREATE TABLE sessions (id TEXT, last_activity_at REAL)")
                db.execute("INSERT INTO sessions VALUES (' fixture ', 100)")
        adapter = HermesRuntimeAdapter(database)
        server = SessionFeed(self.path)
        self.addCleanup(server.close)
        row = dict(observed("fixture"), provider="hermes")
        server.reconcile([row], now=1700002000)
        sid = server.snapshot().rows[0]["session_id"]
        with mock.patch.object(meter, "_local_read_feed", server), \
                mock.patch.object(meter, "_hermes_native_adapter", return_value=adapter):
            self.assertFalse(meter._read_api_confirm_absence("hermes", {sid}))
            self.assertTrue(meter._read_api_confirm_absence("hermes", {"missing"}))


class ReadApiHttpTests(LocalApiHttpBase):
    def setUp(self):
        super().setUp()
        self.feed = SessionFeed(self.tmp / "feed.sqlite3")
        self.addCleanup(self.feed.close)
        source = observed()
        source["project"] = "/private/project-name"
        source["_branch"] = "feature/fixture"
        source["runtime"] = "Codex"
        source["session"] = "raw-work-key"
        self.feed.reconcile([source, observed("second")], sources=[source], now=1700000001)
        self.cross = {
            "generated_at": 1700000001,
            "current_sessions": [],
            "total_cost": 24,
            "availability": {"cost": True},
            "session_actions": {"token": "should-never-leave"},
            "model_stats": {"models": [{"model": "gpt-5", "runtime": "Codex", "input_tokens": 42}]},
            "capabilities": {
                "items": [{"type": "skill", "name": "test-skill", "activations": 3,
                           "setting_path": "/private/config", "enabled": True, "used": True},
                          {"type": "mcp", "name": "sk-secretSecret1234", "calls": 1}],
                "control_groups": [{"control_type": "skill_pack", "plugin_id": "pack@store",
                                    "members": ["test-skill"], "activations": 3, "used": True}],
                "actions": {"token": "should-never-leave"},
            },
        }
        self.api = read_api.ReadAPI(
            self.feed, cross=lambda: self.cross, discovery_failures=list,
            session_state=lambda source: {"timing": {"start_ts": 1700000000},
                                          "executions": [{"model": "providers/project/private/account", "idx": 1}],
                                          "trace": [{"text": "private"}]},
            git=lambda range_key, branches: {"ok": True, "overall": {
                "added": 10, "deleted": 2, "changed_lines": 12,
                "availability": {"code_pushed": True}},
                "coverage": {"measured_repositories": 1}, "days": [],
                "model_rows": [{"model": "arn:aws:bedrock:region:123456789012:profile/private"}]},
            work=lambda *_: ({"status": {"enabled": True}, "insights": {}}, 200),
            work_sessions=lambda _: ({"sessions": [{"session": "raw-work-key", "runtime": "Codex", "turns": 2}]}, 200),
            goals=lambda *_: {"ok": True, "goals": []}, quotas=list,
            health=lambda: {"runtime_ids": ["codex"]}, pricing=lambda: {"models": []},
            compare=lambda ids, _: {"sessions": [{"session_id": sid} for sid in ids]},
        )
        patcher = mock.patch.object(meter, "_local_read_api", self.api)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_same_listener_auth_method_and_privacy(self):
        endpoint = "/api/v1/capabilities"
        self.assertEqual(self.request("GET", endpoint, bearer=False, action=True)[0], 401)
        self.assertEqual(self.request("GET", endpoint, host="example.org")[0], 403)
        self.assertEqual(self.request("GET", endpoint, origin="http://example.org")[0], 403)
        self.assertEqual(self.request("POST", endpoint, body={})[0], 404)
        status, result, text = self.request("GET", endpoint)
        self.assertEqual(status, 200)
        self.assertEqual([(row["type"], row["activations"]) for row in result["items"]],
                         [("skill", 3), ("plugin", 3)])
        self.assertFalse(any(value in text for value in ("private", "sk-secret", "should-never-leave")))
        status, data, _ = self.request("GET", "/api/v1/git")
        self.assertEqual(status, 200)
        self.assertEqual(data["current"]["changed_lines"], 12)
        self.assertIsNone(data["models"][0]["model"])
        self.assertTrue(data["models"][0]["model_id"].startswith("tm_m_"))
        self.assertEqual(self.request("GET", "/api/v1/models")[1]["rows"][0]["input_tokens"], 42)

    def test_snapshot_pages_details_and_conditional_request(self):
        path = "/api/v1/sessions?limit=1"
        status, original, text = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertNotIn("runtime-id", text)
        self.assertNotIn("/private", text)
        self.assertIsNone(original["checkpoint"])
        cursor = original["page"]["next_cursor"]
        page = self.request("GET", path + "&cursor=" + cursor)[1]
        self.assertTrue(page["checkpoint"])
        self.assertEqual(self.request("GET", "/api/v1/sessions/changes?after=" + page["checkpoint"])[1]["changes"], [])
        sid = self.feed.opaque_id("tm_s", "codex", "runtime-id")
        status, detail, text = self.request("GET", f"/api/v1/sessions/{sid}?view=executions")
        self.assertEqual(status, 200)
        self.assertIsNone(detail["executions"][0]["model"])
        self.assertNotIn("private", text)
        self.assertEqual(self.request("GET", f"/api/v1/sessions/{sid}?profile=local_labels")[1]["session"]["project"],
                         "project-name")
        self.assertEqual(self.request("GET", f"/api/v1/sessions/{sid}?profile=local_labels")[1]["session"]["branch"],
                         "feature/fixture")
        self.assertEqual(self.request("GET", "/api/v1/work?view=sessions")[1]["sessions"][0]["session_id"], sid)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers={
            "Authorization": "Bearer " + self.token, "If-None-Match": '"' + original["revision"] + '"',
        })
        response = conn.getresponse()
        self.assertEqual((response.status, response.read()), (304, b""))
        self.feed.reconcile([observed(tokens=777)], now=1700000002)
        self.assertEqual(self.request("GET", path + "&cursor=" + cursor)[0], 409)
        self.assertEqual(self.request("GET", path + "&limit=3")[0], 400)

    def test_redacted_models_keep_distinct_keys(self):
        self.cross["model_stats"]["models"] = [
            {"model": f"arn:aws:bedrock:region:123456789012:profile/{name}",
             "runtime": "OpenCode", "output_tokens": i}
            for i, name in enumerate(("one", "two"), 1)
        ]
        status, payload, text = self.request("GET", "/api/v1/models")
        self.assertEqual(status, 200)
        rows = payload["rows"]
        self.assertEqual([row["model"] for row in rows], [None, None])
        self.assertEqual(len({row["record_key"] for row in rows}), 2)
        self.assertNotIn("123456789012", text)

    def test_all_resources_are_served(self):
        for path in ("/schema", "/overview", "/usage", "/models", "/spend", "/capabilities",
                     "/git?view=branches", "/work", "/subagents", "/goals", "/pricing", "/runtime-status"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", "/api/v1" + path)
                self.assertEqual(status, 200, body)
