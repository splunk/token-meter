import json
import os
import tempfile
import tracemalloc
import unittest
from unittest import mock
from pathlib import Path

import meter
from token_meter.contracts import DetailLevel, DiscoveryContext, EvidenceBasis
from token_meter.runtimes import codex as codex_runtime
from token_meter.runtimes.codex import CodexRuntimeAdapter
from tests.runtime_projection_privacy import assert_runtime_trace_privacy

# An absolute folder outside the home folder on this platform (a drive root on Windows).
OUTSIDE_HOME = os.path.abspath(os.path.join(os.sep, "Volumes", "External", "codex"))


class CodexRuntimeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sessions = self.root / "sessions"
        self.index = self.root / "session_index.jsonl"
        self.trace = self.sessions / "2026" / "08" / "11" / "rollout-session-1.jsonl"
        self.trace.parent.mkdir(parents=True)
        self.context = DiscoveryContext(home=str(self.root))
        self.rows = [
            {"timestamp": "2026-08-11T00:00:00Z", "type": "session_meta", "payload": {
                "id": "session-1", "cwd": "/work/project", "model_provider": "openai",
                "dynamic_tools": [{"name": "read", "description": "private definition"}],
            }},
            {"timestamp": "2026-08-11T00:00:01Z", "type": "turn_context", "payload": {
                "model": "gpt-test", "effort": "high", "cwd": "/work/project",
            }},
            {"timestamp": "2026-08-11T00:00:02Z", "type": "event_msg", "payload": {
                "type": "task_started", "model_context_window": 1000,
            }},
            {"timestamp": "2026-08-11T00:00:03Z", "type": "event_msg", "payload": {
                "type": "user_message", "message": "private prompt",
            }},
            {"timestamp": "2026-08-11T00:00:04Z", "type": "response_item", "payload": {
                "type": "function_call", "name": "read", "call_id": "call-1",
                "arguments": {"secret": "argument"},
            }},
            {"timestamp": "2026-08-11T00:00:05Z", "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "call-1",
                "output": "private tool output",
            }},
            {"timestamp": "2026-08-11T00:00:06Z", "type": "event_msg", "payload": {
                "type": "token_count", "info": {"model_context_window": 1000,
                    "last_token_usage": {"input_tokens": 100, "output_tokens": 20,
                                         "cached_input_tokens": 80}},
            }},
            {"timestamp": "2026-08-11T00:00:08Z", "type": "event_msg", "payload": {
                "type": "task_complete", "duration_ms": 6000,
                "time_to_first_token_ms": 1200,
            }},
        ]
        self._write(self.rows)
        self.index.write_text(json.dumps({
            "id": "session-1", "thread_name": "Safe title",
        }) + "\n")
        os.utime(self.trace, (2, 2))
        os.utime(self.index, (3, 3))
        self.adapter = CodexRuntimeAdapter(self.sessions, self.index)

    def tearDown(self):
        self.temp.cleanup()

    def _write(self, rows):
        self.trace.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_archived_sessions_are_discovered_once_beside_live_sessions(self):
        archived = self.root / "archived_sessions"
        archived.mkdir()
        old = archived / "rollout-2026-07-01T00-00-00-019f0000-0000-7000-8000-000000000001.jsonl"
        rows = [dict(row) for row in self.rows]
        rows[0] = {**rows[0], "payload": {**rows[0]["payload"], "id": "archived-1"}}
        old.write_text("".join(json.dumps(row) + "\n" for row in rows))
        # A copy of the live trace left in the archive must not double-count it.
        (archived / self.trace.name).write_text(self.trace.read_text())

        without = CodexRuntimeAdapter(self.sessions, self.index)
        self.assertEqual([s.locator.value for s in without.discover(self.context)],
                         [str(self.trace)])

        adapter = CodexRuntimeAdapter(self.sessions, self.index, archived_root=archived)
        paths = sorted(s.locator.value for s in adapter.discover(self.context))
        self.assertEqual(paths, sorted([str(self.trace), str(old)]))
        ids = {s.locator.value: s.session_id for s in adapter.discover(self.context)}
        self.assertEqual(ids[str(old)], "archived-1")

    def test_codex_home_resolves_from_environment_with_home_default(self):
        from token_meter.app_helpers import common
        missing = str(self.root / "no-record")

        def resolve_codex_home(environ):
            return common.resolve_codex_home(environ, record_path=missing)

        default = os.path.abspath(os.path.expanduser("~/.codex"))
        self.assertEqual(resolve_codex_home({}), default)
        self.assertEqual(resolve_codex_home({"CODEX_HOME": "  "}), default)
        self.assertEqual(resolve_codex_home({"CODEX_HOME": str(self.root / "x" / "..")}),
                         str(self.root))
        self.assertEqual(resolve_codex_home({"CODEX_HOME": "~/alt-codex"}),
                         os.path.abspath(os.path.expanduser("~/alt-codex")))

    def test_mcp_without_codex_home_uses_the_installer_record(self):
        from token_meter.app_helpers import common
        record = self.root / "CODEX_HOME"
        outside = OUTSIDE_HOME
        record.write_text(outside + "\n")
        self.assertEqual(common.resolve_codex_home({}, record_path=str(record)), outside)
        record.write_text("  " + outside + " \n")
        self.assertEqual(common.resolve_codex_home({}, record_path=str(record)), outside)
        # The launching app's own CODEX_HOME still wins over the record.
        self.assertEqual(common.resolve_codex_home({"CODEX_HOME": str(self.root)},
                                                   record_path=str(record)),
                         str(self.root))
        for bad in ("relative/codex\n", "/a\x01b\n", "/a\n/b\n", "", "/" + "a" * 4100):
            with self.subTest(bad=bad[:20]):
                record.write_text(bad)
                self.assertEqual(common.resolve_codex_home({}, record_path=str(record)),
                                 os.path.abspath(os.path.expanduser("~/.codex")))

    def test_the_record_sits_at_the_staged_runtime_root(self):
        from token_meter.app_helpers import common
        repo = Path(__file__).resolve().parents[2]
        self.assertEqual(common.CODEX_HOME_RECORD, str(repo / "CODEX_HOME"))

    def test_config_labels_hide_a_codex_home_outside_home_but_projects_keep_paths(self):
        from token_meter.app_helpers import common
        outside = OUTSIDE_HOME
        skill = os.path.join("skills", "a", "SKILL.md")
        other = os.path.join(outside + "-other", "x")
        repo = os.path.join(outside, "repo")
        with mock.patch.object(common, "CODEX_HOME", outside):
            self.assertEqual(common.config_path_label(os.path.join(outside, skill)),
                             "$CODEX_HOME" + os.sep + skill)
            self.assertEqual(common.config_path_label(outside), "$CODEX_HOME")
            self.assertEqual(common.config_path_label(other), other)
            self.assertEqual(common.config_path_label(os.path.join(os.path.expanduser("~"), "p")),
                             "~" + os.sep + "p")
            # Project folders keep their real path so project filters still work.
            self.assertEqual(common.home_shorten(repo), repo)

    def test_app_codex_paths_follow_codex_home_and_archive_sits_beside_sessions(self):
        home = meter.CODEX_HOME
        self.assertEqual(meter.CODEX_SESSIONS, os.path.join(home, "sessions"))
        self.assertEqual(meter.CODEX_ARCHIVED_SESSIONS, os.path.join(home, "archived_sessions"))
        self.assertEqual(meter.CODEX_INDEX, os.path.join(home, "session_index.jsonl"))
        self.assertEqual(meter.CODEX_CONFIG, os.path.join(home, "config.toml"))
        self.assertEqual(meter.CODEX_AUTH, os.path.join(home, "auth.json"))
        self.assertEqual(meter.AGENT_SKILL_ROOTS["codex"], os.path.join(home, "skills"))
        self.assertIn(meter.CODEX_ARCHIVED_SESSIONS, meter._source_inventory_roots())
        with mock.patch.object(meter, "CODEX_SESSIONS", str(self.sessions)), \
                mock.patch.object(meter, "CODEX_INDEX", str(self.index)):
            adapter = meter._codex_adapter_for()
        self.assertEqual(adapter.archived_root, self.root / "archived_sessions")

    def test_skills_dialog_folder_is_shortened_and_omitted_for_custom_roots(self):
        from token_meter.app_helpers import common
        outside = OUTSIDE_HOME
        roots = {"codex": os.path.join(outside, "skills"),
                 meter.CLAUDE_CODE_CLIENT: meter.CLAUDE_USER_SKILLS}
        with mock.patch.object(common, "CODEX_HOME", outside), \
                mock.patch.object(meter, "AGENT_SKILL_ROOTS", roots):
            self.assertEqual(meter._agent_skill_folder("codex", None),
                             {"folder": "$CODEX_HOME" + os.sep + "skills"})
            self.assertEqual(meter._agent_skill_folder("codex", roots), {})

    def test_worker_state_round_trip_skips_rereading_unchanged_trace_heads(self):
        expected = self.adapter.metadata(str(self.trace))
        state = self.adapter.export_worker_state()
        worker = CodexRuntimeAdapter(self.sessions, self.index)
        worker.import_worker_state(state)

        with mock.patch("builtins.open", side_effect=AssertionError("trace reread")):
            self.assertEqual(worker.metadata(str(self.trace)), expected)

        rows = list(self.rows)
        rows[1] = dict(rows[1], payload=dict(rows[1]["payload"], model="gpt-changed"))
        self._write(rows)
        os.utime(self.trace, (9, 9))
        self.assertEqual(worker.metadata(str(self.trace))["model"], "gpt-changed")

    def test_worker_state_import_ignores_malformed_entries(self):
        worker = CodexRuntimeAdapter(self.sessions, self.index)
        for state in (None, [], {"metadata": []}, {"metadata": {
            1: {}, "a": None, "b": {"signature": ["x"], "metadata": {}},
            "c": {"signature": ("1", "2"), "metadata": "text"},
        }}):
            worker.import_worker_state(state)
        self.assertEqual(worker.export_worker_state(), {"metadata": {}})

    def test_summary_records_session_meta_git_branch_privately(self):
        self.adapter.compatibility = meter._codex_compatibility()
        rows = [dict(row) for row in self.rows]
        rows[0] = {**rows[0], "payload": {**rows[0]["payload"], "git": {
            "branch": "  feat/codex-branch  ", "commit_hash": "abc", "repository_url": "git@x:y.git",
        }}}
        self._write(rows)
        source = self.adapter.discover_legacy(self.context)[0]

        summary = self.adapter.summarize_legacy(source)

        self.assertEqual(summary["_branch"], "feat/codex-branch")
        self.assertNotIn("branch", summary)

    def test_summary_without_git_metadata_has_no_branch_key(self):
        self.adapter.compatibility = meter._codex_compatibility()
        rows = [dict(row) for row in self.rows]
        rows[0] = {**rows[0], "payload": {**rows[0]["payload"], "git": {"branch": "HEAD"}}}
        self._write(rows)
        source = self.adapter.discover_legacy(self.context)[0]

        summary = self.adapter.summarize_legacy(source)

        self.assertNotIn("_branch", summary)
        self.assertNotIn("branch", summary)

    def test_explicit_service_tiers_price_mixed_turns_in_summary_and_detail(self):
        self.adapter.compatibility = meter._codex_compatibility()
        rows = [self.rows[0]]
        for tier in ("priority", "default", "fast", None):
            turn = self._turn(model="gpt-6.1-sol")
            turn["payload"]["service_tier"] = tier
            rows.extend([turn, self._token_event(1_000_000, 1_000_000)])
        self._write(rows)
        source = self.adapter.discover_legacy(self.context)[0]
        detail = self.adapter.recompute_legacy(source)
        summary = self.adapter.summarize_legacy(source)
        self.assertEqual([row["cost"] for row in detail["executions"]], [24.0, 12.0, 24.0, 12.0])
        self.assertEqual([row["pricing_variant"] for row in detail["executions"]], ["fast", "", "fast", ""])
        self.assertAlmostEqual(summary["cost"], 72.0)
        self.assertAlmostEqual(sum(detail["cost"].values()), summary["cost"])

    def test_token_tier_evidence_overrides_turn_tier_without_leaking_unknown_values(self):
        self.adapter.compatibility = meter._codex_compatibility()
        rows = [self.rows[0], self._turn(model="gpt-6.1-sol")]
        for tier in ("priority", "private-unrecognized-tier", "default"):
            event = self._token_event(1_000_000, 1_000_000)
            event["payload"]["service_tier"] = tier
            rows.append(event)
        self._write(rows)
        source = self.adapter.discover_legacy(self.context)[0]
        detail = self.adapter.recompute_legacy(source)
        summary = self.adapter.summarize_legacy(source)
        self.assertEqual([row["cost"] for row in detail["executions"]], [24.0, 0.0, 12.0])
        self.assertEqual([row["pricing_variant"] for row in detail["executions"]],
                         ["fast", "unsupported", ""])
        self.assertAlmostEqual(summary["cost"], 36.0)
        self.assertFalse(summary["availability"]["cost"])
        self.assertNotIn("private-unrecognized-tier", repr(detail))



    def test_context_counts_input_and_output_like_the_codex_cli(self):
        # Codex's footer and /status count last_token_usage.total_tokens as the context in use.
        self.adapter.compatibility = meter._codex_compatibility()
        rows = list(self.rows)
        rows[6] = json.loads(json.dumps(rows[6]))
        rows[6]["payload"]["info"]["last_token_usage"]["total_tokens"] = 125
        self._write(rows)
        source = self.adapter.discover_legacy(self.context)[0]
        detail = self.adapter.recompute_legacy(source)
        summary = self.adapter.summarize_legacy(source)
        self.assertEqual(detail["executions"][-1]["context_tokens"], 125)
        self.assertEqual(detail["executions"][-1]["context_pct"], 0.125)
        self.assertEqual(summary["context"]["latest"], 125)
        self.assertEqual(summary["context"]["latest_pct"], 0.125)
        # A rollout without a reported total falls back to input plus output.
        self._write(self.rows)
        source = self.adapter.discover_legacy(self.context)[0]
        self.assertEqual(self.adapter.summarize_legacy(source)["context"]["latest"], 120)
        self.assertEqual(self.adapter.recompute_legacy(source)["executions"][-1]["context_tokens"], 120)
        # Without a total or consistent input, output alone is not reported as context.
        self.assertEqual(codex_runtime.codex_context_tokens(codex_runtime.codex_usage(
            {"input_tokens": 10, "cached_input_tokens": 50, "output_tokens": 7})), 0)

    def _write_trace(self, name, rows, mtime=2):
        path = self.trace.parent / f"rollout-{name}.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(path, (mtime, mtime))
        return path

    @staticmethod
    def _session_meta(physical_id, logical_id=None, **extra):
        payload = {"id": physical_id, "cwd": "/work/project", **extra}
        if logical_id is not None:
            payload["session_id"] = logical_id
        return {
            "timestamp": "2026-08-11T00:00:00Z",
            "type": "session_meta",
            "payload": payload,
        }

    def test_first_session_meta_owns_physical_logical_and_parent_identity(self):
        child_path = self._write_trace("child", [
            self._session_meta(
                "child-1", "task-1", forked_from_id="root-1",
            ),
            self._session_meta("root-1"),
        ])

        legacy_sources = self.adapter.discover_legacy(self.context)
        child = next(
            source for source in legacy_sources
            if source["path"] == str(child_path)
        )

        self.assertEqual(child["id"], "task-1")
        self.assertEqual(child["physical_trace_id"], "child-1")
        self.assertEqual(child["logical_session_id"], "task-1")
        self.assertEqual(child["forked_from_id"], "root-1")
        self.assertIsNone(child["parent_thread_id"])
        self.assertEqual(child["lineage_parent_id"], "root-1")
        native_ids = {
            source.locator.value: source.session_id
            for source in self.adapter.discover(self.context)
        }
        self.assertEqual(native_ids[str(child_path)], "task-1")

    def test_numeric_usage_signature_keeps_only_finite_numeric_fields(self):
        signature = getattr(codex_runtime, "_numeric_usage_signature", None)

        self.assertIsNotNone(signature)
        self.assertEqual(signature({
            "output_tokens": 5,
            "input_tokens": 10.5,
            "cached_input_tokens": True,
            "label": "10",
            "nested": {"input_tokens": 3},
            "infinite": float("inf"),
            "not_a_number": float("nan"),
        }), (
            ("input_tokens", 10.5),
            ("output_tokens", 5),
        ))

    def test_token_fingerprints_use_model_and_usage_but_not_timestamps(self):
        token_events = getattr(codex_runtime, "_token_events", None)
        rows = (
            {"timestamp": "2026-08-11T00:00:00Z", "type": "turn_context",
             "payload": {"model": "gpt-test"}},
            {"timestamp": "2026-08-11T00:00:01Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {
                 "last_token_usage": {"input_tokens": 10, "output_tokens": 5},
                 "total_token_usage": {"input_tokens": 100, "output_tokens": 50},
                 "provider_note": "ignored",
             }}},
        )
        restamped = (
            {**rows[0], "timestamp": "2026-08-11T01:00:00Z"},
            {**rows[1], "timestamp": "2026-08-11T01:00:01Z"},
        )

        self.assertIsNotNone(token_events)
        self.assertEqual(token_events(rows), (
            (
                1,
                "gpt-test",
                (("input_tokens", 10), ("output_tokens", 5)),
                (("input_tokens", 100), ("output_tokens", 50)),
            ),
        ))
        self.assertEqual(token_events(rows), token_events(restamped))

    def test_token_fingerprint_match_requires_exact_model_last_and_total_shape(self):
        matches = getattr(codex_runtime, "_token_events_match", None)
        last = (("input_tokens", 10), ("output_tokens", 5))
        total = (("input_tokens", 100), ("output_tokens", 50))
        base = (1, "gpt-test", last, total)

        self.assertIsNotNone(matches)
        self.assertTrue(matches(base, (8, "gpt-test", last, total)))
        self.assertFalse(matches(base, (8, "gpt-other", last, total)))
        self.assertFalse(matches(base, (
            8, "gpt-test", (("input_tokens", 11), ("output_tokens", 5)), total,
        )))
        self.assertFalse(matches(base, (8, "gpt-test", last, ())))
        self.assertFalse(matches((1, "gpt-test", last, ()), base))
        self.assertTrue(matches(
            (1, "gpt-test", last, ()),
            (8, "gpt-test", last, ()),
        ))

    def test_token_fingerprint_cache_is_lru_bounded_and_prunes_deleted_paths(self):
        def token_rows(value):
            return (
                {"type": "turn_context", "payload": {"model": "gpt-test"}},
                {"type": "event_msg", "payload": {
                    "type": "token_count", "info": {
                        "last_token_usage": {
                            "input_tokens": value, "output_tokens": 1,
                        },
                        "total_token_usage": {
                            "input_tokens": value, "output_tokens": 1,
                        },
                    },
                }},
            )

        paths = [
            self._write_trace(f"cache-{value}", token_rows(value), mtime=value)
            for value in (10, 20, 30)
        ]
        try:
            adapter = CodexRuntimeAdapter(
                self.sessions, self.index, token_event_cache_limit=2,
            )
        except TypeError:
            self.fail("CodexRuntimeAdapter must accept a bounded token event cache")
        events_for_path = getattr(adapter, "_token_events_for_path", None)

        self.assertIsNotNone(events_for_path)
        events_for_path(paths[0])
        events_for_path(paths[1])
        events_for_path(paths[0])
        events_for_path(paths[2])

        self.assertEqual(
            tuple(adapter._token_event_cache),
            (str(paths[0]), str(paths[2])),
        )
        paths[0].unlink()
        adapter.discover(self.context)
        self.assertNotIn(str(paths[0]), adapter._token_event_cache)

    @staticmethod
    def _turn(model="gpt-test", timestamp="2026-08-11T00:00:01Z"):
        return {
            "timestamp": timestamp,
            "type": "turn_context",
            "payload": {"model": model, "cwd": "/work/project"},
        }

    @staticmethod
    def _token_event(input_tokens, output_tokens, total_input=None,
                     total_output=None, timestamp="2026-08-11T00:00:02Z"):
        info = {
            "last_token_usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        }
        if total_input is not None and total_output is not None:
            info["total_token_usage"] = {
                "input_tokens": total_input,
                "output_tokens": total_output,
            }
        return {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {"type": "token_count", "info": info},
        }

    @staticmethod
    def _tool_call(name, timestamp="2026-08-11T00:00:01.500Z"):
        return {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {"type": "function_call", "name": name},
        }

    def _native_load(self, path):
        source = next(
            source for source in self.adapter.discover(self.context)
            if source.locator.value == str(path)
        )
        return self.adapter.load(source, DetailLevel.FULL)

    def test_direct_child_native_load_removes_inherited_execution_chunk(self):
        root_path = self._write_trace("root", [
            self._session_meta("root-1", "task-1"),
            self._turn(),
            {"timestamp": "2026-08-11T00:00:01Z", "type": "event_msg",
             "payload": {"type": "task_started"}},
            self._tool_call("inherited_tool"),
            self._token_event(100, 10, 100, 10),
            {"timestamp": "2026-08-11T00:00:03Z", "type": "event_msg",
             "payload": {"type": "task_complete", "duration_ms": 2000}},
        ], mtime=10)
        child_path = self._write_trace("child", [
            self._session_meta("child-1", "task-1", forked_from_id="root-1"),
            self._session_meta("root-1", "task-1"),
            self._turn(timestamp="2026-08-11T01:00:01Z"),
            {"timestamp": "2026-08-11T01:00:01Z", "type": "event_msg",
             "payload": {"type": "task_started"}},
            self._tool_call("inherited_tool", "2026-08-11T01:00:01.500Z"),
            self._token_event(100, 10, 100, 10, "2026-08-11T01:00:02Z"),
            {"timestamp": "2026-08-11T01:00:03Z", "type": "event_msg",
             "payload": {"type": "task_complete", "duration_ms": 2000}},
            self._turn(timestamp="2026-08-11T02:00:01Z"),
            {"timestamp": "2026-08-11T02:00:01Z", "type": "event_msg",
             "payload": {"type": "task_started"}},
            self._tool_call("child_tool", "2026-08-11T02:00:01.500Z"),
            self._token_event(50, 5, 150, 15, "2026-08-11T02:00:02Z"),
            {"timestamp": "2026-08-11T02:00:03Z", "type": "event_msg",
             "payload": {"type": "task_complete", "duration_ms": 2000}},
        ], mtime=20)

        sources = {
            source.locator.value: source
            for source in self.adapter.discover(self.context)
        }
        root = self.adapter.load(sources[str(root_path)], DetailLevel.FULL)
        child = self.adapter.load(sources[str(child_path)], DetailLevel.FULL)

        self.assertEqual(root.usage.input_tokens.value, 100)
        self.assertEqual(root.usage.output_tokens.value, 10)
        self.assertEqual(child.usage.input_tokens.value, 50)
        self.assertEqual(child.usage.output_tokens.value, 5)
        self.assertEqual([tool.name for tool in child.tools], ["child_tool"])
        self.assertEqual(len(child.turns), 1)

    def _paginated_fork(self, name, copied):
        self._write_trace(f"{name}-parent", [
            self._session_meta(f"{name}-parent-1", f"{name}-task"),
            self._turn(model="gpt-6.1-sol"),
            self._token_event(100, 10, 100, 10),
            self._token_event(40, 4, 140, 14),
            self._token_event(30, 3, 170, 17),
        ], mtime=10)
        return self._write_trace(f"{name}-child", [
            self._session_meta(
                f"{name}-child-1", f"{name}-task",
                forked_from_id=f"{name}-parent-1",
                parent_thread_id=f"{name}-parent-1",
            ),
            *copied,
            self._turn(model="gpt-6.1-sol", timestamp="2026-08-11T01:00:01Z"),
            self._token_event(7, 1, 7, 1, "2026-08-11T01:00:02Z"),
        ], mtime=20)

    def test_paginated_fork_drops_a_parent_window_copied_before_its_first_turn(self):
        child_path = self._paginated_fork("window", [
            self._token_event(40, 4, 140, 14),
            self._token_event(30, 3, 170, 17),
        ])

        child = self._native_load(child_path)

        self.assertEqual(child.usage.input_tokens.value, 7)
        self.assertEqual(child.usage.output_tokens.value, 1)

    def test_paginated_fork_keeps_contextless_rows_whose_totals_differ(self):
        child_path = self._paginated_fork("diverged", [
            self._token_event(40, 4, 999, 99),
            self._token_event(30, 3, 170, 17),
        ])

        child = self._native_load(child_path)

        self.assertEqual(child.usage.input_tokens.value, 77)
        self.assertEqual(child.usage.output_tokens.value, 8)

    def test_nested_child_keeps_only_work_added_after_its_direct_parent(self):
        root_path = self._write_trace("nested-root", [
            self._session_meta("nested-root-1", "task-nested"),
            self._turn(),
            self._token_event(100, 10, 100, 10),
        ], mtime=10)
        child_path = self._write_trace("nested-child", [
            self._session_meta(
                "nested-child-1", "task-nested",
                forked_from_id="nested-root-1",
            ),
            self._turn(timestamp="2026-08-11T01:00:01Z"),
            self._token_event(100, 10, 100, 10, "2026-08-11T01:00:02Z"),
            self._turn(timestamp="2026-08-11T02:00:01Z"),
            self._token_event(50, 5, 150, 15, "2026-08-11T02:00:02Z"),
        ], mtime=20)
        grandchild_path = self._write_trace("nested-grandchild", [
            self._session_meta(
                "nested-grandchild-1", "task-nested",
                forked_from_id="nested-child-1",
            ),
            self._turn(timestamp="2026-08-11T03:00:01Z"),
            self._token_event(100, 10, 100, 10, "2026-08-11T03:00:02Z"),
            self._turn(timestamp="2026-08-11T04:00:01Z"),
            self._token_event(50, 5, 150, 15, "2026-08-11T04:00:02Z"),
            self._turn(timestamp="2026-08-11T05:00:01Z"),
            self._token_event(25, 3, 175, 18, "2026-08-11T05:00:02Z"),
        ], mtime=30)

        sources = {
            source.locator.value: source
            for source in self.adapter.discover(self.context)
        }
        usage = {}
        for path in (root_path, child_path, grandchild_path):
            result = self.adapter.load(sources[str(path)], DetailLevel.FULL)
            usage[str(path)] = (
                result.usage.input_tokens.value,
                result.usage.output_tokens.value,
            )

        self.assertEqual(usage[str(root_path)], (100, 10))
        self.assertEqual(usage[str(child_path)], (50, 5))
        self.assertEqual(usage[str(grandchild_path)], (25, 3))
        self.assertEqual(
            sum(input_tokens + output_tokens
                for input_tokens, output_tokens in usage.values()),
            193,
        )

    def test_lineage_cycle_retains_all_usage(self):
        first_path = self._write_trace("cycle-first", [
            self._session_meta(
                "cycle-first-1", "cycle-task",
                forked_from_id="cycle-second-1",
            ),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ], mtime=10)
        second_path = self._write_trace("cycle-second", [
            self._session_meta(
                "cycle-second-1", "cycle-task",
                forked_from_id="cycle-first-1",
            ),
            self._turn(timestamp="2026-08-11T01:00:01Z"),
            self._token_event(10, 2, 10, 2, "2026-08-11T01:00:02Z"),
        ], mtime=20)

        sources = {
            source.locator.value: source
            for source in self.adapter.discover(self.context)
        }
        first = self.adapter.load(sources[str(first_path)], DetailLevel.FULL)
        second = self.adapter.load(sources[str(second_path)], DetailLevel.FULL)

        self.assertEqual(first.usage.input_tokens.value, 10)
        self.assertEqual(first.usage.output_tokens.value, 2)
        self.assertEqual(second.usage.input_tokens.value, 10)
        self.assertEqual(second.usage.output_tokens.value, 2)

    def test_adjacent_exact_cumulative_snapshot_counts_once(self):
        path = self._write_trace("adjacent-total", [
            self._session_meta("adjacent-total-1"),
            self._turn(),
            self._token_event(10, 2, 10, 2),
            {"timestamp": "2026-08-11T00:00:02.500Z", "type": "event_msg",
             "payload": {"type": "task_complete", "duration_ms": 1000}},
            self._token_event(10, 2, 10, 2, "2026-08-11T00:00:03Z"),
        ])
        source = next(
            source for source in self.adapter.discover(self.context)
            if source.locator.value == str(path)
        )

        result = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(result.usage.input_tokens.value, 10)
        self.assertEqual(result.usage.output_tokens.value, 2)
        self.assertEqual(len(result.turns), 1)

    def test_adjacent_same_last_usage_without_totals_counts_twice(self):
        path = self._write_trace("adjacent-no-total", [
            self._session_meta("adjacent-no-total-1"),
            self._turn(),
            self._token_event(10, 2),
            self._token_event(10, 2, timestamp="2026-08-11T00:00:03Z"),
        ])
        source = next(
            source for source in self.adapter.discover(self.context)
            if source.locator.value == str(path)
        )

        result = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(result.usage.input_tokens.value, 20)
        self.assertEqual(result.usage.output_tokens.value, 4)
        self.assertEqual(len(result.turns), 2)

    def test_missing_parent_retains_all_usage(self):
        path = self._write_trace("missing-parent", [
            self._session_meta(
                "missing-child-1", forked_from_id="absent-parent-1",
            ),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ])

        result = self._native_load(path)

        self.assertEqual(result.usage.input_tokens.value, 10)
        self.assertEqual(result.usage.output_tokens.value, 2)

    def test_duplicate_parent_identity_retains_all_usage(self):
        for suffix, mtime in (("first", 10), ("second", 20)):
            self._write_trace(f"duplicate-parent-{suffix}", [
                self._session_meta("duplicate-parent-1"),
                self._turn(),
                self._token_event(10, 2, 10, 2),
            ], mtime=mtime)
        child_path = self._write_trace("duplicate-parent-child", [
            self._session_meta(
                "duplicate-child-1", forked_from_id="duplicate-parent-1",
            ),
            self._turn(timestamp="2026-08-11T01:00:01Z"),
            self._token_event(10, 2, 10, 2, "2026-08-11T01:00:02Z"),
        ], mtime=30)

        result = self._native_load(child_path)

        self.assertEqual(result.usage.input_tokens.value, 10)
        self.assertEqual(result.usage.output_tokens.value, 2)

    def test_self_parent_retains_all_usage(self):
        path = self._write_trace("self-parent", [
            self._session_meta("self-parent-1", forked_from_id="self-parent-1"),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ])

        result = self._native_load(path)

        self.assertEqual(result.usage.input_tokens.value, 10)
        self.assertEqual(result.usage.output_tokens.value, 2)

    def test_model_or_usage_mismatch_prevents_prefix_removal(self):
        self._write_trace("mismatch-parent", [
            self._session_meta("mismatch-parent-1"),
            self._turn(model="gpt-parent"),
            self._token_event(10, 2, 10, 2),
        ], mtime=10)
        cases = (
            ("model", "gpt-child", 10, 10),
            ("usage", "gpt-parent", 11, 11),
        )
        for offset, (name, model, input_tokens, total_input) in enumerate(cases, 20):
            path = self._write_trace(f"mismatch-child-{name}", [
                self._session_meta(
                    f"mismatch-child-{name}-1",
                    forked_from_id="mismatch-parent-1",
                ),
                self._turn(model=model, timestamp="2026-08-11T01:00:01Z"),
                self._token_event(
                    input_tokens, 2, total_input, 2,
                    "2026-08-11T01:00:02Z",
                ),
            ], mtime=offset)
            with self.subTest(name=name):
                result = self._native_load(path)
                self.assertEqual(result.usage.input_tokens.value, input_tokens)
                self.assertEqual(result.usage.output_tokens.value, 2)

    def test_nested_source_parent_thread_id_is_used_when_fork_id_is_absent(self):
        child_path = self._write_trace("nested-parent-field", [
            self._session_meta("nested-source-child-1", source={
                "subagent": {"thread_spawn": {
                    "parent_thread_id": "nested-source-parent-1",
                }},
            }),
        ])

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertEqual(child["parent_thread_id"], "nested-source-parent-1")
        self.assertEqual(child["lineage_parent_id"], "nested-source-parent-1")

    def test_spawn_metadata_is_bounded_allowlisted_and_resolves_public_parent(self):
        parent_path = self._write_trace("agent-parent", [
            self._session_meta("agent-parent-physical", "agent-parent-public"),
            self._turn(),
        ])
        child_path = self._write_trace("agent-child", [
            self._session_meta("agent-child-physical", "agent-child-public", source={
                "subagent": {"thread_spawn": {
                    "parent_thread_id": "agent-parent-physical",
                    "agent_nickname": "  Research   Agent  ",
                    "agent_role": " researcher ",
                    "depth": 7,
                    "agent_path": "/private/custom-agent.md",
                    "base_instructions": "private instructions",
                }},
            }),
            self._turn(),
        ])

        sources = {
            source["path"]: source
            for source in self.adapter.discover_legacy(self.context)
        }
        parent = sources[str(parent_path)]
        child = sources[str(child_path)]

        self.assertEqual(parent["agent_kind"], "root")
        self.assertIsNone(parent["agent_parent_session_id"])
        self.assertEqual(child["agent_kind"], "spawned")
        self.assertEqual(
            child["agent_parent_session_id"], "agent-parent-public",
        )
        self.assertEqual(child["agent_depth"], 7)
        self.assertEqual(child["agent_label"], "Research Agent")
        self.assertEqual(child["agent_role"], "researcher")
        encoded = repr(child)
        self.assertNotIn("custom-agent.md", encoded)
        self.assertNotIn("private instructions", encoded)
        self.assertNotIn("agent_path", child)
        self.assertNotIn("base_instructions", child)

    def test_duplicate_physical_parent_with_shared_public_session_builds_distinct_agent_identity(self):
        first_parent = self._write_trace("shared-agent-parent-first", [
            self._session_meta("shared-agent-parent", "shared-public"),
            self._turn(),
        ], mtime=10)
        second_parent = self._write_trace("shared-agent-parent-second", [
            self._session_meta("shared-agent-parent", "shared-public"),
            self._turn(),
        ], mtime=20)
        child_paths = [
            self._write_trace(f"shared-agent-child-{index}", [
                self._session_meta(
                    f"shared-agent-child-{index}", "shared-public", source={
                        "subagent": {"thread_spawn": {
                            "parent_thread_id": "shared-agent-parent",
                            "agent_nickname": f"Worker {index}",
                        }},
                    },
                ),
                self._turn(),
            ], mtime=20 + index)
            for index in (1, 2)
        ]

        sources = {
            source["path"]: source
            for source in self.adapter.discover_legacy(self.context)
        }
        parents = [sources[str(first_parent)], sources[str(second_parent)]]
        children = [sources[str(path)] for path in child_paths]

        parent_agent_id = parents[0].get("agent_id")
        self.assertIsNotNone(parent_agent_id)
        self.assertEqual(parent_agent_id, parents[1].get("agent_id"))
        self.assertTrue(parent_agent_id.startswith("codex-agent-"))
        self.assertEqual(
            {child["agent_parent_id"] for child in children},
            {parent_agent_id},
        )
        self.assertEqual(len({child["agent_id"] for child in children}), 2)
        self.assertTrue(all(
            child["agent_id"] != child["physical_trace_id"]
            for child in children
        ))
        self.assertTrue(all(
            child["agent_parent_session_id"] is None for child in children
        ))

        self.adapter.compatibility = meter._codex_compatibility()
        summary = self.adapter.summarize_legacy(children[0])
        record = summary["_agent_records"][0]
        self.assertEqual(record["id"], children[0]["agent_id"])
        self.assertEqual(record["parent_id"], parent_agent_id)
        self.assertIsNone(record["session_id"])
        encoded = repr(record)
        self.assertNotIn("shared-agent-parent", encoded)
        self.assertNotIn("shared-agent-child-1", encoded)

    def test_duplicate_physical_parent_with_conflicting_agent_metadata_is_ambiguous(self):
        for suffix, role in (("first", "researcher"), ("second", "reviewer")):
            self._write_trace(f"conflicting-agent-parent-{suffix}", [
                self._session_meta(
                    "conflicting-agent-parent", "conflicting-parent-public",
                    source={"subagent": {"thread_spawn": {
                        "parent_thread_id": "outer-agent-parent",
                        "agent_role": role,
                        "depth": 1,
                    }}},
                ),
            ])
        child_path = self._write_trace("conflicting-agent-child", [
            self._session_meta(
                "conflicting-agent-child", "conflicting-child-public",
                source={"subagent": {"thread_spawn": {
                    "parent_thread_id": "conflicting-agent-parent",
                    "depth": 2,
                }}},
            ),
        ])

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertIsNone(child["agent_parent_id"])
        self.assertIsNone(child["agent_parent_session_id"])

    def test_spawn_display_metadata_rejects_path_url_and_credential_shapes(self):
        self._write_trace("safe-agent-parent", [
            self._session_meta("safe-agent-parent-physical"),
        ])
        unsafe_path = self._write_trace("unsafe-agent-display", [
            self._session_meta("unsafe-agent-child", source={
                "subagent": {"thread_spawn": {
                    "parent_thread_id": "safe-agent-parent-physical",
                    "agent_nickname": "/Users/private/custom-agent.md",
                    "agent_role": "Bearer secret-token-value",
                }},
            }),
        ])

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(unsafe_path)
        )

        self.assertEqual(child["agent_label"], "")
        self.assertEqual(child["agent_role"], "")

    def test_spawn_display_metadata_rejects_sentence_like_values(self):
        self._write_trace("prose-agent-parent", [
            self._session_meta("prose-agent-parent-physical"),
        ])
        unsafe_path = self._write_trace("prose-agent-display", [
            self._session_meta("prose-agent-child", source={
                "subagent": {"thread_spawn": {
                    "parent_thread_id": "prose-agent-parent-physical",
                    "agent_nickname": "Please include private notes in output",
                    "agent_role": "review all private messages",
                }},
            }),
        ])

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(unsafe_path)
        )

        self.assertEqual(child["agent_label"], "")
        self.assertEqual(child["agent_role"], "")

    def test_direct_parent_is_internal_but_fork_only_is_not_an_agent_edge(self):
        self._write_trace("relation-parent", [
            self._session_meta("relation-parent-physical", "relation-parent-public"),
        ])
        internal_path = self._write_trace("relation-internal", [
            self._session_meta(
                "relation-internal-physical", "relation-internal-public",
                parent_thread_id="relation-parent-physical",
            ),
        ])
        fork_path = self._write_trace("relation-fork", [
            self._session_meta(
                "relation-fork-physical", "relation-fork-public",
                forked_from_id="relation-parent-physical",
            ),
        ])

        sources = {
            source["path"]: source
            for source in self.adapter.discover_legacy(self.context)
        }

        self.assertEqual(sources[str(internal_path)]["agent_kind"], "internal")
        self.assertEqual(
            sources[str(internal_path)]["agent_parent_session_id"],
            "relation-parent-public",
        )
        self.assertEqual(sources[str(fork_path)]["agent_kind"], "root")
        self.assertIsNone(sources[str(fork_path)]["agent_parent_session_id"])

    def test_summary_agent_record_uses_corrected_usage_and_safe_structure(self):
        self.adapter.compatibility = meter._codex_compatibility()
        self._write_trace("summary-parent", [
            self._session_meta("summary-parent-physical", "summary-parent-public"),
            self._turn(model="gpt-5.6-sol"),
            self._token_event(100, 10, 100, 10),
        ], mtime=10)
        child_path = self._write_trace("summary-child", [
            self._session_meta("summary-child-physical", "summary-child-public", source={
                "subagent": {"thread_spawn": {
                    "parent_thread_id": "summary-parent-physical",
                    "agent_nickname": "Worker",
                    "agent_role": "researcher",
                    "agent_path": "/private/worker.md",
                }},
            }),
            self._turn(model="gpt-5.6-sol", timestamp="2026-08-11T01:00:01Z"),
            self._token_event(100, 10, 100, 10, "2026-08-11T01:00:02Z"),
            self._token_event(50, 5, 150, 15, "2026-08-11T02:00:02Z"),
        ], mtime=20)
        sources = {
            source["path"]: source
            for source in self.adapter.discover_legacy(self.context)
        }
        source = sources[str(child_path)]

        summary = self.adapter.summarize_legacy(source)
        record = summary["_agent_records"][0]

        self.assertEqual(summary["turns"], 1)
        self.assertEqual(record["id"], source["agent_id"])
        self.assertEqual(
            record["parent_id"],
            sources[str(self.trace.parent / "rollout-summary-parent.jsonl")]["agent_id"],
        )
        self.assertEqual(record["session_id"], "summary-child-public")
        self.assertEqual(record["kind"], "spawned")
        self.assertEqual(record["label"], "Worker")
        self.assertEqual(record["role"], "researcher")
        self.assertEqual(record["model"], "gpt-5.6-sol")
        self.assertEqual(record["activity_state"], "incomplete")
        self.assertEqual(record["tokens"], summary["tokens"])
        self.assertEqual(record["input_tokens"], summary["input_tokens"])
        self.assertEqual(record["output_tokens"], summary["output_tokens"])
        self.assertEqual(record["cost"], summary["cost"])
        self.assertEqual(
            record["cost_available"], summary["availability"]["cost"],
        )
        self.assertNotIn("agent_path", record)

    def test_summary_agent_work_time_sums_completed_prompt_response_durations(self):
        self.adapter.compatibility = meter._codex_compatibility()
        path = self._write_trace("work-time", [
            self._session_meta("work-time-physical", "work-time-public"),
            self._turn(timestamp="2026-08-11T00:00:01Z"),
            {"timestamp": "2026-08-11T00:00:02Z", "type": "event_msg",
             "payload": {"type": "task_started"}},
            self._token_event(100, 10, 100, 10, "2026-08-11T01:59:59Z"),
            {"timestamp": "2026-08-11T02:00:02Z", "type": "event_msg",
             "payload": {"type": "task_complete", "duration_ms": 600000}},
            self._turn(timestamp="2026-08-11T03:00:01Z"),
            {"timestamp": "2026-08-11T03:00:02Z", "type": "event_msg",
             "payload": {"type": "task_started"}},
            self._token_event(20, 2, 120, 12, "2026-08-11T04:00:02Z"),
        ], mtime=20)
        source = next(
            item for item in self.adapter.discover_legacy(self.context)
            if item["path"] == str(path)
        )

        record = self.adapter.summarize_legacy(source)["_agent_records"][0]

        self.assertEqual(record["work_time_s"], 600)
        self.assertEqual(record["activity_state"], "incomplete")

    def test_parent_appearance_changes_child_lineage_revision(self):
        child_path = self._write_trace("revision-child", [
            self._session_meta(
                "revision-child-1", forked_from_id="revision-parent-1",
            ),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ], mtime=10)
        before_source = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )
        native_source = next(
            source for source in self.adapter.discover(self.context)
            if source.locator.value == str(child_path)
        )

        self.assertIn("lineage_revision", before_source)
        before = before_source["lineage_revision"]
        native_before = self.adapter.current_revision(native_source)
        self._write_trace("revision-parent", [
            self._session_meta("revision-parent-1"),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ], mtime=20)
        after = next(
            source["lineage_revision"]
            for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )
        native_after = self.adapter.current_revision(native_source)

        self.assertNotEqual(before, after)
        self.assertNotEqual(native_before, native_after)
        self.assertEqual(before[0], "unresolved")
        self.assertEqual(after[:2], ("resolved", "revision-parent-1"))

    def test_parent_append_does_not_change_child_lineage_revision(self):
        parent_path = self._write_trace("append-parent", [
            self._session_meta("append-parent-1"),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ], mtime=10)
        child_path = self._write_trace("append-child", [
            self._session_meta(
                "append-child-1", forked_from_id="append-parent-1",
            ),
            self._turn(timestamp="2026-08-11T01:00:01Z"),
            self._token_event(10, 2, 10, 2, "2026-08-11T01:00:02Z"),
        ], mtime=20)
        before = next(
            source["lineage_revision"]
            for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )
        with parent_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {
                    "input_tokens": 5, "output_tokens": 1,
                }},
            }}) + "\n")
        os.utime(parent_path, (30, 30))

        after = next(
            source["lineage_revision"]
            for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertEqual(before, after)

    def test_parent_replacement_changes_child_lineage_revision(self):
        parent_path = self._write_trace("replace-parent", [
            self._session_meta("replace-parent-1"),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ], mtime=10)
        child_path = self._write_trace("replace-child", [
            self._session_meta(
                "replace-child-1", forked_from_id="replace-parent-1",
            ),
            self._turn(timestamp="2026-08-11T01:00:01Z"),
            self._token_event(10, 2, 10, 2, "2026-08-11T01:00:02Z"),
        ], mtime=20)
        before = next(
            source["lineage_revision"]
            for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )
        replacement = parent_path.with_suffix(".replacement")
        replacement.write_text(parent_path.read_text())
        os.replace(replacement, parent_path)
        os.utime(parent_path, (30, 30))

        after = next(
            source["lineage_revision"]
            for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertNotEqual(before, after)

    def test_discovers_identity_model_provider_and_external_title(self):
        sources = self.adapter.discover(DiscoveryContext(home=str(self.root)))

        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source.session_id, "session-1")
        self.assertEqual(source.project, "/work/project")
        self.assertEqual(source.model_ref.provider_id, "openai")
        self.assertEqual(source.model_ref.model_id, "gpt-test")
        self.assertEqual(source.activity_mtime, 2.0)

    def test_model_provider_mapping_is_not_derived_from_runtime_id(self):
        rows = list(self.rows)
        rows[0] = {**rows[0], "payload": {
            **rows[0]["payload"], "model_provider": "custom-provider",
        }}
        self._write(rows)

        source = self.adapter.discover(DiscoveryContext(home=str(self.root)))[0]

        self.assertEqual(source.runtime_id, "codex")
        self.assertEqual(source.model_ref.provider_id, "custom-provider")

    def test_normalized_load_is_measured_and_content_free(self):
        source = self.adapter.discover(DiscoveryContext(home=str(self.root)))[0]

        result = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(result.usage.input_tokens.value, 20)
        self.assertEqual(result.usage.output_tokens.value, 20)
        self.assertEqual(result.usage.cache_read_tokens.value, 80)
        self.assertEqual(result.usage.input_tokens.basis, EvidenceBasis.MEASURED)
        self.assertEqual(result.timing.active_seconds.value, 6.0)
        self.assertEqual(result.timing.ttft_seconds.value, 1.2)
        self.assertEqual([tool.name for tool in result.tools], ["read"])
        self.assertEqual(len(result.turns), 1)
        encoded = repr(result)
        for private in ("private prompt", "private tool output", "argument",
                        "private definition"):
            self.assertNotIn(private, encoded)

    def test_mcp_trace_views_are_structural_and_content_free(self):
        self.adapter.compatibility = meter._codex_compatibility()
        source = self.adapter.discover_legacy(self.context)[0]
        state = self.adapter.load(source, DetailLevel.FULL)

        assert_runtime_trace_privacy(
            self, source, state, runtime="codex", model="gpt-test",
            tool="read", native_types=("event_msg", "response_item"),
            forbidden=(
                "private prompt", "private tool output", "argument",
                "private definition", "/work/project",
            ),
        )

    def test_legacy_recompute_uses_current_response_user_message_without_injected_context(self):
        rows = [row for row in self.rows
                if (row.get("payload") or {}).get("type") != "user_message"]
        rows[3:3] = [
            {"timestamp": "2026-08-11T00:00:02.100Z", "type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "<recommended_plugins>private plugin context</recommended_plugins>"},
                    {"type": "input_text", "text": "# AGENTS.md instructions\nprivate project instructions"},
                    {"type": "input_text", "text": "<environment_context>private environment</environment_context>"},
                ],
            }},
            {"timestamp": "2026-08-11T00:00:02.200Z", "type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "Show the message that started this session"},
                ],
            }},
        ]
        self._write(rows)
        self.adapter.compatibility = meter._codex_compatibility()
        source = self.adapter.discover_legacy(self.context)[0]

        state = self.adapter.recompute_legacy(source)

        expected = "Show the message that started this session"
        self.assertEqual(state["series"][0]["user_message"], expected)
        self.assertEqual(state["executions"][0]["user_message"], expected)
        self.assertEqual(
            [event["detail"] for event in state["trace"] if event["kind"] == "user"],
            [expected],
        )
        encoded = repr(state)
        for injected in ("private plugin context", "private project instructions",
                         "private environment"):
            self.assertNotIn(injected, encoded)

    def test_legacy_recompute_prefers_canonical_user_message_over_response_fallback(self):
        rows = list(self.rows)
        rows.insert(3, {
            "timestamp": "2026-08-11T00:00:02.500Z", "type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "fallback message"},
                ],
            },
        })
        self._write(rows)
        self.adapter.compatibility = meter._codex_compatibility()
        source = self.adapter.discover_legacy(self.context)[0]

        state = self.adapter.recompute_legacy(source)

        self.assertEqual(state["series"][0]["user_message"], "private prompt")
        self.assertEqual(state["executions"][0]["user_message"], "private prompt")

    def test_corrupt_partial_trace_is_bounded_and_unavailable(self):
        self.trace.write_text("not-json\n" + json.dumps(self.rows[0]) + "\n")
        source = self.adapter.discover(DiscoveryContext(home=str(self.root)))[0]

        result = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(result.usage.input_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(result.usage.output_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(
            [warning.code for warning in result.warnings],
            ["corrupt_rows", "usage_unavailable"],
        )

    def test_native_load_rejects_malformed_and_oversized_usage(self):
        rows = json.loads(json.dumps(self.rows))
        rows[6]["payload"]["info"]["last_token_usage"] = {
            "input_tokens": "bad",
            "cached_input_tokens": 0,
            "output_tokens": 10 ** 400,
        }
        self._write(rows)
        source = self.adapter.discover(self.context)[0]

        result = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(result.usage.input_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(result.usage.output_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(result.usage.cache_read_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(result.usage.cache_write_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(result.turns[0].output_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual([warning.code for warning in result.warnings], [
            "usage_unavailable",
        ])

    def test_trace_or_index_title_changes_revision(self):
        source = self.adapter.discover(DiscoveryContext(home=str(self.root)))[0]
        before = self.adapter.current_revision(source)
        self.trace.write_text(self.trace.read_text() + "{}\n")
        os.utime(self.trace, (4, 4))
        after_trace = self.adapter.current_revision(source)
        self.index.write_text(json.dumps({
            "id": "session-1", "thread_name": "Renamed",
        }) + "\n")
        os.utime(self.index, (5, 5))
        after_index = self.adapter.current_revision(source)

        self.assertNotEqual(before, after_trace)
        self.assertNotEqual(after_trace, after_index)

    def test_auto_review_model_requires_an_actual_direct_parent_model(self):
        self._write_trace("identity-root", [
            self._session_meta("identity-root-1"),
            self._turn(),
        ], mtime=10)
        self._write_trace("identity-middle", [
            self._session_meta("identity-middle-1", parent_thread_id="identity-root-1"),
            self._turn(model="codex-auto-review"),
        ], mtime=20)
        leaf_path = self._write_trace("identity-leaf", [
            self._session_meta("identity-leaf-1", parent_thread_id="identity-middle-1"),
            self._turn(model="codex-auto-review"),
        ], mtime=30)

        sources = {
            source["path"]: source
            for source in self.adapter.discover_legacy(self.context)
        }

        middle = next(
            source for source in sources.values()
            if source["physical_trace_id"] == "identity-middle-1"
        )
        leaf = sources[str(leaf_path)]
        self.assertEqual(middle["model"], "gpt-test")
        self.assertEqual(middle["model_resolution"], "verified_parent")
        self.assertEqual(leaf["model"], "unknown-model")
        self.assertEqual(leaf["model_resolution"], "unresolved")

    def test_auto_review_model_rejects_a_direct_parent_without_a_model(self):
        self._write_trace("identity-model-less-parent", [
            self._session_meta("identity-model-less-parent-1"),
        ], mtime=10)
        child_path = self._write_trace("identity-model-less-child", [
            self._session_meta(
                "identity-model-less-child-1",
                parent_thread_id="identity-model-less-parent-1",
            ),
            self._turn(model="codex-auto-review"),
        ], mtime=20)

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertEqual(child["model"], "unknown-model")
        self.assertEqual(child["model_resolution"], "unresolved")
        self.assertEqual(child["model_resolution_reason"], "parent_unavailable")

    def test_auto_review_model_rejects_cyclic_lineage_even_with_a_direct_model(self):
        child_path = self._write_trace("identity-cycle-child", [
            self._session_meta(
                "identity-cycle-child-1", parent_thread_id="identity-cycle-parent-1",
            ),
            self._turn(model="codex-auto-review"),
        ], mtime=10)
        self._write_trace("identity-cycle-parent", [
            self._session_meta(
                "identity-cycle-parent-1", forked_from_id="identity-cycle-child-1",
            ),
            self._turn(),
        ], mtime=20)

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertEqual(child["model"], "unknown-model")
        self.assertEqual(child["model_resolution_reason"], "cyclic")
        self.assertIsNone(self.adapter.auto_review_evidence(child))

    def test_auto_review_model_rejects_a_direct_parent_cycle_masked_by_a_fork(self):
        self._write_trace("identity-cycle-fork", [
            self._session_meta("identity-cycle-fork-1"),
            self._turn(),
        ], mtime=10)
        child_path = self._write_trace("identity-cycle-masked-child", [
            self._session_meta(
                "identity-cycle-masked-child-1",
                forked_from_id="identity-cycle-fork-1",
                parent_thread_id="identity-cycle-masked-parent-1",
            ),
            self._turn(model="codex-auto-review"),
        ], mtime=20)
        self._write_trace("identity-cycle-masked-parent", [
            self._session_meta(
                "identity-cycle-masked-parent-1",
                parent_thread_id="identity-cycle-masked-child-1",
            ),
            self._turn(),
        ], mtime=30)

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertEqual(child["lineage_parent_id"], "identity-cycle-fork-1")
        self.assertEqual(child["model"], "unknown-model")
        self.assertEqual(child["model_resolution_reason"], "cyclic")
        self.assertIsNone(self.adapter.auto_review_evidence(child))

    def test_auto_review_model_rejects_a_non_openai_parent_provider(self):
        self._write_trace("identity-provider-parent", [
            self._session_meta("identity-provider-parent-1", model_provider="custom"),
            self._turn(),
        ], mtime=10)
        child_path = self._write_trace("identity-provider-child", [
            self._session_meta(
                "identity-provider-child-1",
                parent_thread_id="identity-provider-parent-1",
            ),
            self._turn(model="codex-auto-review"),
        ], mtime=20)

        child = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )

        self.assertEqual(child["model"], "unknown-model")
        self.assertEqual(child["model_resolution"], "unresolved")

    def test_streamed_fingerprints_preserve_valid_row_indices_and_default_model(self):
        path = self._write_trace("streamed-fingerprints", [])
        with path.open("w") as handle:
            handle.write("[]\nnot-json\n\n")
            handle.write(json.dumps(self._token_event(10, 2, 10, 2)) + "\n")
            handle.write('{"unrelated":true}\n')
            handle.write(json.dumps(self._turn()) + "\n")
            handle.write(json.dumps(self._token_event(3, 1, 13, 3)) + "\n")
            handle.write('{"partial":')
        expected = (
            (0, "initial-model", (("input_tokens", 10), ("output_tokens", 2)),
             (("input_tokens", 10), ("output_tokens", 2))),
            (3, "gpt-test", (("input_tokens", 3), ("output_tokens", 1)),
             (("input_tokens", 13), ("output_tokens", 3))),
        )
        self.assertEqual(self.adapter._token_events_for_path(
            path, default_model="initial-model",
        ), expected)
        changed_default = self.adapter._token_events_for_path(
            path, default_model="different-default",
        )
        self.assertEqual(changed_default[0][1], "different-default")
        self.assertEqual(changed_default[1], expected[1])

    def test_auto_review_evidence_reuses_unchanged_traces_and_invalidates_append(self):
        self._write_trace("cached-parent", [
            self._session_meta("cached-parent"), self._turn(),
            self._token_event(10, 2, 10, 2),
        ])
        child_path = self._write_trace("cached-child", [
            self._session_meta("cached-child", parent_thread_id="cached-parent"),
            self._turn(model="codex-auto-review"),
            self._token_event(10, 2, 10, 2),
        ])
        source = next(source for source in self.adapter.discover_legacy(self.context)
                      if source["path"] == str(child_path))
        first = self.adapter.auto_review_evidence(source)
        with mock.patch("builtins.open", wraps=open) as reader:
            second = self.adapter.auto_review_evidence(source)
        self.assertEqual(first, second)
        self.assertEqual(reader.call_count, 0, "Unchanged discovery must not reread logs")
        with child_path.open("a") as handle:
            handle.write(json.dumps(self._token_event(3, 1, 13, 3)) + "\n")
        with mock.patch("builtins.open", wraps=open) as reader:
            changed = self.adapter.auto_review_evidence(source)
        self.assertGreater(reader.call_count, 0)
        self.assertNotEqual(first["revision"], changed["revision"])
        self.assertEqual(changed["inherited_prefix"], 1)
        child_path.unlink()
        self.assertIsNone(self.adapter.auto_review_evidence(source))

    def test_auto_review_evidence_invalidates_replaced_trace_with_same_revision(self):
        self._write_trace("replaced-parent", [
            self._session_meta("replaced-parent"), self._turn(),
            self._token_event(10, 2, 10, 2),
        ])
        child_rows = [
            self._session_meta("replaced-child", parent_thread_id="replaced-parent"),
            self._turn(model="codex-auto-review"),
            self._token_event(10, 2, 10, 2),
        ]
        child_path = self._write_trace("replaced-child", child_rows)
        source = next(source for source in self.adapter.discover_legacy(self.context)
                      if source["path"] == str(child_path))
        first = self.adapter.auto_review_evidence(source)
        self.assertEqual(first["inherited_prefix"], 1)
        stat = child_path.stat()
        child_rows[-1] = self._token_event(11, 2, 11, 2)
        replacement = self._write_trace("replacement", child_rows)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(child_path)
        second = self.adapter.auto_review_evidence(source)
        self.assertEqual(first["revision"], second["revision"])
        self.assertEqual(second["inherited_prefix"], 0)

    def test_auto_review_evidence_memory_does_not_scale_with_transcript_content(self):
        self._write_trace("memory-parent", [
            self._session_meta("memory-parent"), self._turn(),
            self._token_event(10, 2, 10, 2),
        ])
        child_path = self._write_trace("memory-child", [
            self._session_meta("memory-child", parent_thread_id="memory-parent"),
            self._turn(model="codex-auto-review"),
            self._token_event(10, 2, 10, 2),
        ])
        # Large tool outputs are irrelevant to numeric inheritance evidence.
        output = json.dumps({"type": "response_item", "payload": {
            "type": "function_call_output", "output": "x" * 131072,
        }}) + "\n"
        with child_path.open("a") as handle:
            for _ in range(128):
                handle.write(output)
            handle.write(json.dumps(self._token_event(3, 1, 13, 3)) + "\n")
        source = next(source for source in self.adapter.discover_legacy(self.context)
                      if source["path"] == str(child_path))
        tracemalloc.start()
        try:
            evidence = self.adapter.auto_review_evidence(source)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(evidence["model"], "gpt-test")
        self.assertEqual(evidence["inherited_prefix"], 1)
        self.assertLess(peak, 4 * 1024 * 1024,
                        "Identity discovery must not retain full tool outputs")

    def test_verified_auto_review_prefix_survives_missing_parent_only_at_same_revision(self):
        parent_path = self._write_trace("evidence-parent", [
            self._session_meta("evidence-parent-1"),
            self._turn(),
            self._token_event(10, 2, 10, 2),
        ], mtime=10)
        child_path = self._write_trace("evidence-child", [
            self._session_meta("evidence-child-1", parent_thread_id="evidence-parent-1"),
            self._turn(model="codex-auto-review", timestamp="2026-08-11T01:00:01Z"),
            self._token_event(10, 2, 10, 2, "2026-08-11T01:00:02Z"),
        ], mtime=20)
        live_source = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )
        evidence = self.adapter.auto_review_evidence(live_source)

        self.assertEqual(evidence["model"], "gpt-test")
        self.assertEqual(evidence["inherited_prefix"], 1)
        parent_path.unlink()
        historical_source = next(
            source for source in self.adapter.discover_legacy(self.context)
            if source["path"] == str(child_path)
        )
        historical_source.update({
            "model": evidence["model"],
            "observed_model": "codex-auto-review",
            "_verified_inherited_prefix": evidence["inherited_prefix"],
            "_verified_inherited_prefix_revision": evidence["revision"],
        })
        rows, _corrupt, available = self.adapter.load_rows(str(child_path))

        self.assertTrue(available)
        corrected = self.adapter._accounting_rows(historical_source, rows)
        self.assertEqual(codex_runtime._token_events(corrected), ())

        with child_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(self._token_event(
                3, 1, 13, 3, "2026-08-11T01:00:03Z",
            )) + "\n")
        changed_rows, _corrupt, available = self.adapter.load_rows(str(child_path))

        self.assertTrue(available)
        unchanged = self.adapter._accounting_rows(historical_source, changed_rows)
        self.assertEqual(len(codex_runtime._token_events(unchanged)), 2)


if __name__ == "__main__":
    unittest.main()
