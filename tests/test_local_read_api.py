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


    def test_freehand_removal_is_confirmed_against_its_sessions_folder(self):
        import shutil
        fixture = Path(__file__).resolve().parent / "fixtures" / "freehand" / "session-a"
        sessions = self.path.parent / "freehand-sessions"
        shutil.copytree(fixture, sessions / "session-a")
        server = SessionFeed(self.path)
        self.addCleanup(server.close)
        server.reconcile([dict(observed("20261201-090000-a1b2c3"), provider="freehand",
                               client="freehand")], now=1700002000)
        missing_id = server.snapshot().rows[0]["session_id"]
        meter._freehand_native_adapters.clear()
        self.addCleanup(meter._freehand_native_adapters.clear)
        with mock.patch.object(meter, "_local_read_feed", server), \
                mock.patch.object(meter, "FREEHAND_SESSIONS", str(sessions)):
            self.assertTrue(meter._read_api_filesystem_available("freehand"))
            self.assertFalse(meter._read_api_confirm_absence("freehand", {missing_id}))
            shutil.rmtree(sessions / "session-a")
            self.assertTrue(meter._read_api_confirm_absence("freehand", {missing_id}))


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
        import json
        self.client_token = 'c' * 43
        self.settings.write_text(json.dumps({'api_v1': {'enabled': True, 'token': self.client_token,
            'labels': {'allow_local_labels': True}}}))
        self.settings.chmod(0o600)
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

    def request(self, method, path, *args, **kwargs):
        kwargs.setdefault('bearer', self.client_token)
        return super().request(method, path, *args, **kwargs)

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

    def test_unexpected_source_errors_return_sanitized_internal_error(self):
        sid = next(iter(self.feed.snapshot().sources))
        for error_type in (RuntimeError, ValueError, OverflowError):
            with self.subTest(error_type=error_type.__name__):
                self.api.session_state = mock.Mock(side_effect=error_type(
                    "RAW_EXCEPTION_SENTINEL sk-test-1234567890abcdef /private/tmp/TRACE_PATH_SENTINEL.jsonl"
                ))
                status, payload, text = self.request("GET", f"/api/v1/sessions/{sid}")
                self.assertEqual(status, 500)
                self.assertEqual(payload["error"]["code"], "internal_error")
                self.assertEqual(payload["error"]["message"], "Token Meter could not complete this API request.")
                for private_value in ("RAW_EXCEPTION_SENTINEL", "sk-test-1234567890abcdef", "/private/tmp/"):
                    self.assertNotIn(private_value, text)
        schema = self.request("GET", "/api/v1/schema")[1]
        self.assertEqual(schema["errors"]["500"], "internal_error")

    def test_invalid_calendar_dates_remain_client_errors(self):
        for path in (
            "/api/v1/usage?start=2026-02-30",
            "/api/v1/usage?start=2026-02-30T12:00:00Z",
            "/api/v1/goals?goal=goal-1&period_start=2026-02-30",
        ):
            with self.subTest(path=path):
                status, payload, _ = self.request("GET", path)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "invalid_argument")

    def test_model_workload_metrics_are_visible_and_described(self):
        model = self.cross["model_stats"]["models"][0]
        model.update({
            "median_peak_input_tokens": 12000,
            "median_workload_output_tokens": 800,
            "median_tool_calls": 4,
            "median_model_calls": 6,
            "median_cache_ratio": 0.25,
        })
        status, payload, _ = self.request("GET", "/api/v1/models")
        self.assertEqual(status, 200)
        row = payload["rows"][0]
        self.assertEqual(row["median_peak_input_tokens"], 12000)
        self.assertEqual(row["median_workload_output_tokens"], 800)
        self.assertEqual(row["median_tool_calls"], 4)
        self.assertEqual(row["median_model_calls"], 6)
        self.assertEqual(row["median_cache_ratio"], 0.25)

        schema = self.request("GET", "/api/v1/schema")[1]
        self.assertEqual(schema["measure_catalog"]["median_peak_input_tokens"]["aggregation"], "non_additive")
        self.assertEqual(schema["measure_catalog"]["work_time_s"]["unit"], "agent_seconds")
        self.assertEqual(schema["subagent_attention_codes"], [
            "active_cost_concentration", "peer_cost_outlier", "retry_pressure",
        ])

    def test_overview_metrics_match_the_declared_dataset(self):
        measures = {
            "total_cost": 24.0, "discount_usd": 2.0, "reported_cost": 20.0,
            "estimated_cost": 4.0, "total_sessions": 3, "total_executions": 8,
            "total_tokens": 900, "opus_share": 0.25, "premium_share": 0.25,
        }
        self.cross.update(measures)
        self.cross["sessions"] = [{"session_id": "private-session-key"}]
        status, overview, _ = self.request("GET", "/api/v1/overview")
        schema_status, schema, _ = self.request("GET", "/api/v1/schema")
        self.assertEqual((status, schema_status), (200, 200))
        for name, value in measures.items():
            self.assertEqual(overview[name], value)
            self.assertIn(name, schema["datasets"]["overview:snapshot"]["measures"])
        self.assertNotIn("sessions", overview)
        self.assertNotIn("sessions", schema["datasets"]["overview:snapshot"]["measures"])

    def test_schema_publishes_typed_operations_and_dataset_fields(self):
        schema_status, schema, encoded_schema = self.request("GET", "/api/v1/schema")
        self.assertEqual(schema_status, 200)
        self.assertLessEqual(len(encoded_schema.encode()), schema["limits"]["max_response_bytes"])
        operations = {(item["method"], item["path"]): item for item in schema["operations"]}
        expected_operations = {
            ("GET", path) for path in (
                "/api/v1/schema", "/api/v1/overview", "/api/v1/sessions", "/api/v1/sessions/{session_id}",
                "/api/v1/sessions/compare", "/api/v1/sessions/changes", "/api/v1/usage", "/api/v1/models",
                "/api/v1/spend", "/api/v1/capabilities", "/api/v1/git", "/api/v1/work",
                "/api/v1/subagents", "/api/v1/goals", "/api/v1/pricing", "/api/v1/runtime-status",
                "/api/v1/budgets", "/api/v1/cost-discounts", "/api/v1/cost-discounts/resolve",
            )
        } | {
            ("POST", path) for path in (
                "/api/v1/budgets", "/api/v1/cost-discounts", "/api/v1/api-token/rotate",
            )
        }
        self.assertTrue(expected_operations.issubset(operations))
        self.assertTrue(all("project" not in item.get("parameters", {}) for item in schema["operations"]))

        sessions = operations[("GET", "/api/v1/sessions")]
        self.assertEqual(sessions["parameters"]["state"]["enum"], ["active", "inactive_unknown"])
        self.assertNotIn("default", sessions["parameters"]["state"])
        self.assertEqual(sessions["parameters"]["limit"]["maximum"], 100)
        self.assertEqual(sessions["parameters"]["start"]["format"], "date-time")
        self.assertNotIn("project", sessions["parameters"])

        detail = operations[("GET", "/api/v1/sessions/{session_id}")]
        for parameter in ("limit", "cursor"):
            self.assertEqual(detail["parameters"][parameter]["applies_to_views"],
                             ["executions", "tools", "subagents"])

        usage = operations[("GET", "/api/v1/usage")]
        self.assertIn("pace", usage["parameters"]["view"]["enum"])
        self.assertEqual(usage["parameters"]["group_by"]["enum"], ["runtime", "model", "day", "day,model"])
        self.assertIn("usage:models", usage["response_datasets"])
        self.assertIn("usage:pace_pairs", usage["response_datasets"])
        ids_parameter = operations[("GET", "/api/v1/sessions/compare")]["parameters"]["ids"]
        self.assertEqual(ids_parameter["type"], "array")
        self.assertFalse(ids_parameter["explode"])

        model_dataset = schema["datasets"]["usage:models"]
        self.assertEqual(model_dataset["dimensions"]["model_id"]["type"], "string")
        self.assertIn("input_tokens", model_dataset["measures"])
        self.assertEqual(schema["measure_catalog"]["input_tokens"]["unit"], "tokens")
        self.assertEqual(schema["measure_catalog"]["median_cache_ratio"]["aggregation"], "non_additive")
        self.assertEqual(
            schema["datasets"]["subagents:inventory"]["fields"]["tokens_available"]["type"],
            "boolean",
        )
        aggregate = schema["datasets"]["subagents:roles"]
        aggregate_measures = schema["measure_sets"][aggregate["measure_set"]]
        self.assertIn("known_input_tokens", aggregate_measures)
        self.assertIn("complete_agents", aggregate_measures)
        self.assertNotIn("attempts", aggregate_measures)
        self.assertNotIn("work_time_s", aggregate_measures)
        self.assertEqual(aggregate["fields"]["tokens_available"]["type"], "boolean")
        self.assertEqual(aggregate["fields"]["group_cost_coverage"]["type"], "string")
        self.assertEqual(schema["measure_catalog"]["agent_spend_share"]["unit"], "ratio")
        self.assertEqual(schema["measure_catalog"]["cost_per_agent"]["unit"], "USD/child_run")
        self.assertEqual(schema["measure_catalog"]["group_cost_covered_sessions"]["unit"], "sessions")
        self.assertEqual(schema["measure_catalog"]["agents"]["unit"], "child_runs")
        self.assertNotIn("complete_agents", schema["datasets"]["subagents:models"]["fields"])
        self.assertEqual(schema["datasets"]["sessions:changes"]["key_fields"], ["sequence", "feed_generation"])

        budget_body = operations[("POST", "/api/v1/budgets")]["request_body"]["schema"]
        self.assertIn("allocations", budget_body["properties"])
        self.assertEqual(
            budget_body["properties"]["allocations"]["additionalProperties"]["type"],
            "number",
        )
        discount_body = operations[("POST", "/api/v1/cost-discounts")]["request_body"]["schema"]
        self.assertEqual(discount_body["properties"]["ops"]["items"]["oneOf"][0]["properties"]["op"]["const"], "upsert")
        rotate_body = operations[("POST", "/api/v1/api-token/rotate")]["request_body"]
        self.assertFalse(rotate_body["required"])
        self.assertNotIn("schema", rotate_body)

        for operation in schema["operations"]:
            for dataset in operation.get("response_datasets", ()):
                self.assertIn(dataset, schema["datasets"])
            for datasets in operation.get("response_by_view", {}).values():
                for dataset in datasets:
                    self.assertIn(dataset, schema["datasets"])

        overview = schema["datasets"]["overview:snapshot"]
        for measure in ("total_cost", "discount_usd", "reported_cost", "estimated_cost",
                        "total_sessions", "total_executions", "total_tokens", "opus_share", "premium_share"):
            self.assertIn(measure, overview["measures"])
            self.assertIn(measure, schema["measure_catalog"])
        for field in ("availability", "coverage", "provenance", "usage_basis"):
            self.assertIn(field, overview["fields"])

    def test_legacy_get_routes_enforce_operation_query_contracts(self):
        paths = (
            "/api/v1/budgets?ignored=1",
            "/api/v1/cost-discounts?ignored=1",
            "/api/v1/cost-discounts/resolve?price_list=cursor&channel=any&ignored=1",
            "/api/v1/cost-discounts/resolve?price_list=cursor&price_list=openai&channel=any",
            "/api/v1/cost-discounts/resolve?channel=any",
            "/api/v1/budgets?" + "&".join("ignored{}=1".format(index) for index in range(21)),
        )
        for path in paths:
            with self.subTest(path=path):
                status, payload, _ = self.request("GET", path)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "invalid_argument")

        status, payload, _ = self.request(
            "GET", "/api/v1/cost-discounts/resolve?price_list=cursor&channel=any&at=1",
        )
        self.assertEqual(status, 200)
        self.assertIsNone(payload["percent"])

    def test_work_trend_uses_default_page_size(self):
        allocations = [{'month': f'{2020 + i // 12}-{i % 12 + 1:02d}', 'spend_total': i} for i in range(40)]
        with mock.patch.object(self.api, 'work', return_value=({'status': {}, 'insights': {'allocation': allocations}}, 200)):
            status, payload, _ = self.request('GET', '/api/v1/work?view=trend')
        self.assertEqual(status, 200)
        self.assertEqual(payload['page']['returned'], 20)
        self.assertEqual(payload['page']['total'], 40)
        self.assertTrue(payload['page']['next_cursor'])

    def test_subagent_inventory_exposes_dashboard_metrics_safely(self):
        self.cross["agent_usage"] = {
            "inventory_count": 1,
            "inventory_truncated": False,
            "inventory": [{
                "id": "private-agent-id", "root_session_id": "runtime-id",
                "project": "/private/project-name", "runtime": "codex",
                "client": "codex", "kind": "worker", "depth": 1,
                "label": "private agent label", "role": "researcher", "model": "gpt-5",
                "activity_state": "incomplete", "last_activity_at": 1700000000,
                "tokens": 120, "tokens_available": True, "input_tokens": 80,
                "output_tokens": 40, "cache_read_tokens": 10, "cache_write_tokens": 5,
                "reasoning_tokens": 8, "cost": 0.25, "cost_available": True,
                "work_time_s": 12.5, "executions": 3, "attempts": 5,
                "retries": 2, "failed_attempts": 1, "tool_calls": 4,
                "attention": [{"code": "retry_pressure", "explanation": "private text must not leak"}],
            }],
        }
        status, payload, text = self.request("GET", "/api/v1/subagents?view=inventory&profile=local_labels")
        self.assertEqual(status, 200)
        row = payload["items"][0]
        self.assertFalse({
            "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_write_tokens", "reasoning_tokens",
        }.intersection(row))
        self.assertEqual(payload["inventory_count"], 1)
        self.assertFalse(payload["inventory_truncated"])
        self.assertEqual(row["agent_id"], self.feed.opaque_id("tm_a", "codex", "private-agent-id"))
        self.assertEqual(row["root_session_id"], self.feed.opaque_id("tm_s", "codex", "runtime-id"))
        self.assertEqual(row["last_activity_at"], "2023-11-14T22:13:20.000Z")
        self.assertEqual(row["work_time_s"], 12.5)
        self.assertEqual(row["retries"], 2)
        self.assertEqual(row["attention"], [{"code": "retry_pressure"}])
        self.assertEqual(row["project"], "project-name")
        self.assertNotIn("private-agent-id", text)
        self.assertNotIn("private agent label", text)
        self.assertNotIn("private text must not leak", text)
        self.assertNotIn("/private/", text)

    def test_subagent_daily_keys_stay_distinct_without_project_labels(self):
        self.cross["agent_usage"] = {"role_days": [
            {"day": "2026-11-30", "runtime": "codex", "kind": "spawned", "role": "worker",
             "project": "/private/project-one", "agents": 1, "tokens": 10, "cost": 0.1},
            {"day": "2026-11-30", "runtime": "codex", "kind": "spawned", "role": "worker",
             "project": "/private/project-two", "agents": 2, "tokens": 20, "cost": 0.2},
        ]}
        status, payload, text = self.request("GET", "/api/v1/subagents?view=role_days")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["items"]), 2)
        keys = [row["record_key"] for row in payload["items"]]
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all("project" not in row for row in payload["items"]))
        self.assertNotIn("project-one", text)
        self.assertNotIn("project-two", text)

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
        self.assertEqual(detail["executions"][0]["session_id"], sid)
        self.assertTrue(detail["executions"][0]["record_key"])
        self.assertNotIn("private", text)
        self.assertEqual(self.request("GET", f"/api/v1/sessions/{sid}?profile=local_labels")[1]["session"]["project"],
                         "project-name")
        self.assertEqual(self.request("GET", f"/api/v1/sessions/{sid}?profile=local_labels")[1]["session"]["branch"],
                         "feature/fixture")
        self.assertEqual(self.request("GET", "/api/v1/work?view=sessions")[1]["sessions"][0]["session_id"], sid)
        self.assertEqual(self.request("GET", f"/api/v1/sessions/{sid}?limit=1")[0], 400)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers={
            "Authorization": "Bearer " + self.client_token, "If-None-Match": '"' + original["revision"] + '"',
        })
        response = conn.getresponse()
        self.assertEqual((response.status, response.read()), (304, b""))
        self.feed.reconcile([observed(tokens=777)], now=1700000002)
        changes = self.request("GET", "/api/v1/sessions/changes?after=" + page["checkpoint"])[1]
        self.assertTrue(changes["feed_generation"])
        self.assertTrue(all(row["feed_generation"] == changes["feed_generation"] for row in changes["changes"]))
        self.assertEqual(self.request("GET", path + "&cursor=" + cursor)[0], 200)
        self.assertEqual(self.request("GET", path + "&limit=3")[0], 400)

    def test_unfiltered_sessions_include_active_and_inactive_inventory(self):
        active = observed("active")
        active["mtime"] = 1700000200
        inactive = observed("inactive")
        self.feed.reconcile([active, inactive], now=1700000200)

        status, payload, _ = self.request("GET", "/api/v1/sessions")

        self.assertEqual(status, 200)
        self.assertCountEqual([row["state"] for row in payload["sessions"]],
                              ["active", "inactive_unknown"])

    def test_redacted_models_keep_distinct_keys(self):
        sensitive_models = (
            "arn:aws:bedrock:region:123456789012:profile/one",
            "arn:aws:bedrock:region:123456789012:profile/two",
            "tenant-prod-123456789012",
            "azure-subscription-123e4567-e89b-12d3-a456-426614174000",
            "azure_tenant_123456789012",
            "model_123e4567-e89b-12d3-a456-426614174000",
            "azureTenant123456789012",
            "model123e4567-e89b-12d3-a456-426614174000",
        )
        visible_models = ("myproject-manager", "AcmeResource-2")
        models = sensitive_models + visible_models
        self.cross["model_stats"]["models"] = [
            {"model": name, "runtime": "OpenCode", "output_tokens": index}
            for index, name in enumerate(models, 1)
        ]
        status, payload, text = self.request("GET", "/api/v1/models")
        self.assertEqual(status, 200)
        rows = payload["rows"]
        self.assertEqual([row["model"] for row in rows],
                         [None] * len(sensitive_models) + list(visible_models))
        self.assertEqual(len({row["record_key"] for row in rows}), len(models))
        self.assertEqual(len({row["model_id"] for row in rows}), len(models))
        self.assertNotIn("123456789012", text)
        self.assertNotIn("123e4567-e89b-12d3-a456-426614174000", text)
        self.assertNotIn("azure_tenant_123456789012", text)
        self.assertNotIn("model_123e4567-e89b-12d3-a456-426614174000", text)
        self.assertNotIn("azureTenant123456789012", text)
        self.assertNotIn("model123e4567-e89b-12d3-a456-426614174000", text)

    def test_git_and_local_labels_redact_resource_ids(self):
        account_id = "acct-123456789012"
        branch_id = "feature/123e4567-e89b-12d3-a456-426614174000"
        self.api.git = lambda *_: {
            "ok": True, "overall": {}, "coverage": {"measured_repositories": 1},
            "days": [], "model_rows": [],
            "project_rows": [{"project": "/private/" + account_id, "changed_lines": 1}],
            "branches": {"rows": [{"project": "/private/repo", "branch": branch_id}], "available": True},
        }
        status, repositories, text = self.request("GET", "/api/v1/git?view=repositories&profile=local_labels")
        self.assertEqual(status, 200)
        self.assertIsNone(repositories["repositories"][0]["project"])
        status, branches, branch_text = self.request("GET", "/api/v1/git?view=branches&profile=local_labels")
        self.assertEqual(status, 200)
        self.assertIsNone(branches["branches"][0]["branch"])
        self.assertNotIn(account_id, text)
        self.assertNotIn("123456789012", text)
        self.assertNotIn("123e4567-e89b-12d3-a456-426614174000", branch_text)

        self.cross["agent_usage"] = {"inventory": [{
            "id": "private-id", "runtime": "codex", "project": "/private/" + account_id,
        }]}
        status, inventory, local_text = self.request(
            "GET", "/api/v1/subagents?view=inventory&profile=local_labels",
        )
        self.assertEqual(status, 200)
        self.assertIsNone(inventory["items"][0]["project"])
        self.assertNotIn(account_id, local_text)

    def test_subagent_model_views_use_distinct_opaque_model_joins(self):
        model_a = "azure_tenant_123456789012:model-a"
        model_b = "azure_tenant_123456789012:model-b"
        self.cross["agent_usage"] = {
            "models": [
                {"model": model_a, "runtime": "codex", "kind": "worker", "agents": 1},
                {"model": model_b, "runtime": "codex", "kind": "worker", "agents": 2},
            ],
            "model_runtimes": [
                {"model": model_a, "runtime": "codex", "agents": 1},
                {"model": model_b, "runtime": "codex", "agents": 2},
            ],
            "model_days": [
                {"day": "2026-12-01", "model": model_a, "runtime": "codex", "agents": 1},
                {"day": "2026-12-01", "model": model_b, "runtime": "codex", "agents": 2},
            ],
        }
        schema = self.request("GET", "/api/v1/schema")[1]
        for view, path in (
            ("models", "/api/v1/subagents?view=models"),
            ("model_runtimes", "/api/v1/subagents?view=model_runtimes"),
            ("model_days", "/api/v1/subagents?view=model_days"),
        ):
            with self.subTest(view=view):
                status, payload, text = self.request("GET", path)
                self.assertEqual(status, 200)
                rows = payload["items"]
                self.assertEqual(len(rows), 2)
                self.assertEqual(len({row["record_key"] for row in rows}), 2)
                self.assertEqual(len({row["model_id"] for row in rows}), 2)
                self.assertTrue(all(row["model"] is None for row in rows))
                self.assertNotIn("123456789012", text)
                dataset = schema["datasets"]["subagents:" + view]
                self.assertIn("model_id", dataset["dimensions"])
                self.assertIn("model", dataset["dimensions"] | dataset["fields"])

    def test_runtime_status_source_count_schema_matches_payload(self):
        self.api.health = lambda: {"sources": 7, "runtime_ids": ["codex"]}
        status, payload, _ = self.request("GET", "/api/v1/runtime-status")
        self.assertEqual(status, 200)
        self.assertEqual(payload["sources"], 7)
        schema = self.request("GET", "/api/v1/schema")[1]
        fields = next(op["response_fields"] for op in schema["operations"]
                      if op["path"] == "/api/v1/runtime-status")
        self.assertEqual(fields["sources"], {"type": "integer", "nullable": True})

    def test_all_resources_are_served(self):
        for path in ("/schema", "/overview", "/usage", "/models", "/spend", "/capabilities",
                     "/git?view=branches", "/work", "/subagents", "/goals", "/pricing", "/runtime-status"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", "/api/v1" + path)
                self.assertEqual(status, 200, body)
