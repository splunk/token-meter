import datetime
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import meter
from token_meter.contracts import DiscoveryContext
from token_meter.domain.aggregates import global_tool_waste
from token_meter.domain.builder_recap import build_builder_recap
from token_meter.mcp.service import MCPQueryService, session_stat_rows
from token_meter.runtimes.cursor import CursorRuntimeAdapter


JAN = "2026-01-15T12:00:00Z"
JAN_TS = datetime.datetime.fromisoformat(JAN.replace("Z", "+00:00")).timestamp()
LOCAL_DAY = datetime.date.fromtimestamp(JAN_TS).isoformat()


class CursorToolDatesTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        projects = root / "agent-host" / "projects"
        sessions = root / "agent-host" / "sessions"
        self.meta = sessions / "date-probe" / "meta.json"
        self.meta.parent.mkdir(parents=True)
        self.trace = projects / "workspace" / "agent-transcripts" / "date-probe" / "date-probe.jsonl"
        self.trace.parent.mkdir(parents=True)
        self.adapter = CursorRuntimeAdapter(
            root / "legacy", root / "missing.db", root / "logs",
            extra_projects_roots=(projects,), agent_host_sessions=sessions,
        )
        self.adapter.compatibility = meter._cursor_compatibility()
        self.adapter.compatibility.update(
            snapshot=self.adapter.snapshot_legacy,
            request_spans=self.adapter.request_spans,
            recompute=self.adapter.recompute_legacy,
        )
        self.context = DiscoveryContext(home=str(root))

    def write_transcript(self, recorded):
        def skill(name):
            return {"type": "tool_use", "name": "Skill", "input": {"skill": name}}

        mixed = {"role": "assistant", "message": {"content": [skill("date-probe")]}}
        if recorded:
            mixed["timestamp"] = JAN
        rows = [
            {"role": "user", "timestamp": JAN, "message": {"content": []}},
            mixed,
            {"role": "assistant", "message": {"content": [skill("date-probe")]}},
            {"role": "assistant", "timestamp": "invalid", "message": {"content": [{
                "type": "tool_use", "name": "mcp-probe-read",
                "input": {"path": "skills/undated-probe/SKILL.md"},
            }]}},
            {"type": "turn_ended", "timestamp": JAN, "status": "success"},
        ]
        self.trace.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(self.trace, (JAN_TS, JAN_TS))

    def load(self, activity):
        self.meta.write_text(json.dumps({
            "sessionId": "date-probe", "title": "Date probe",
            "createdAtMs": int(JAN_TS * 1000), "updatedAtMs": int(activity * 1000),
        }))
        self.adapter._bulk_cache.reset()
        source, = self.adapter.discover_legacy(self.context)
        row = self.adapter.summarize_legacy(source)
        state = self.adapter.recompute_legacy(source)
        return source, row, state

    def test_metadata_only_edit_does_not_rebucket_mixed_tool_or_skill_history(self):
        self.write_transcript(recorded=True)
        original_trace = self.trace.stat()
        for offset in (0, 31):
            with self.subTest(activity_offset=offset):
                activity = JAN_TS + offset * 86400
                source, row, state = self.load(activity)
                self.assertEqual(source["activity_ts"], activity)
                self.assertEqual(state["executions"][0]["ts"], activity)
                self.assertEqual(row["_model_daily"][0]["day"],
                                 datetime.date.fromtimestamp(activity).isoformat())
                self.assertFalse(state["availability"]["cost"])
                self.assertEqual(row["_tool_evidence"]["total_calls"], 3)

                waste = global_tool_waste([row])
                skills = {skill["name"]: skill for skill in waste["skills"]}
                self.assertEqual(skills["date-probe"]["activations"], 2)
                self.assertEqual(skills["date-probe"]["last_used"], LOCAL_DAY)
                self.assertEqual(skills["undated-probe"]["last_used"], "Date unknown")
                tools = {tool["name"].casefold(): tool for tool in waste["inventory_tools"]}
                self.assertEqual(tools["mcp-probe-read"]["last_used"], "Date unknown")
                with mock.patch.multiple(meter, codex_mcp_states=dict, claude_mcp_states=dict,
                                         discovered_skills=lambda _: [], claude_desktop_index=dict):
                    inventory = meter.capability_inventory(waste)
                server = next(item for item in inventory["items"] if item["id"] == "mcp:probe")
                self.assertEqual((server["calls"], server["used"], server["last_used"]),
                                 (1, True, "Date unknown"))
                self.assertEqual(
                    [tool["event_date_basis"] for tool in state["executions"][0]["tools"]],
                    ["recorded", "activity_only", "activity_only"],
                )

                self.assert_reports(source, row, state, recorded=True)
        self.assertEqual(self.trace.stat().st_mtime_ns, original_trace.st_mtime_ns)

    def test_undated_only_is_not_a_measured_dated_zero(self):
        self.write_transcript(recorded=False)
        source, row, state = self.load(JAN_TS)
        self.assertEqual(row["_tool_evidence"]["total_calls"], 3)
        self.assert_reports(source, row, state, recorded=False)

    def test_only_valid_assistant_envelope_timestamps_supply_tool_dates(self):
        cases = [
            (JAN_TS, JAN_TS), (int(JAN_TS * 1000), JAN_TS),
            ("2026-01-15T13:00:00+01:00", JAN_TS), ("2026-01-15", None),
            ("2026-01-15T12:00:00", None), (True, None), (0, None),
            (10 ** 60, None), (float("inf"), None),
        ]
        rows = [
            {"role": "assistant", "timestamp": raw, "message": {"content": [{
                "type": "tool_use", "name": "read_file", "input": {},
            }]}}
            for raw, _ in cases
        ]
        self.trace.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(self.trace, (JAN_TS, JAN_TS))
        _, _, state = self.load(JAN_TS)
        tools = state["executions"][0]["tools"]
        self.assertEqual([tool["event_ts"] for tool in tools], [ts for _, ts in cases])

    def assert_reports(self, source, row, state, *, recorded):
        recap = build_builder_recap([row], None, 30, today=datetime.date(2026, 1, 31))
        tools = next((stat for stat in recap["supporting"] if stat["id"] == "tool_calls"), None)
        self.assertEqual(tools["current"] if tools else None, 1 if recorded else None)
        self.assertEqual(recap["coverage"]["tools"]["undated_calls"], 2 if recorded else 3)
        self.assertIn("without a recorded date", recap["coverage"]["tools"]["caveat"])
        self.assertEqual(
            any(day["recorded_session"] for day in recap["activity_days"]),
            source["activity_ts"] == JAN_TS,
        )
        feb = build_builder_recap([row], None, 30, today=datetime.date(2026, 2, 28))
        self.assertFalse(feb["coverage"]["tools"]["available"])

        stats_rows = session_stat_rows(source, state)
        service = MCPQueryService(
            sources=lambda: [source], summary=lambda _source: row, state=lambda _source: state,
            stat_rows=lambda _source: stats_rows, revision=lambda _source: "revision",
            find_session=None, project_key=None, runtime_descriptors=None,
        )
        lifetime = service.stats(metrics=["tool_calls"], group_by=["day"])
        self.assertEqual(lifetime["totals"]["tool_calls"], 3)
        self.assertEqual(
            {group["dimensions"]["day"]: group["metrics"]["tool_calls"]
             for group in lifetime["groups"]},
            {"2026-01-15": 1, None: 2} if recorded else {None: 3},
        )
        dated = service.stats(metrics=["tool_calls"], start="2026-01-01T00:00:00Z",
                              end="2026-01-31T23:59:59Z")
        self.assertEqual(dated["totals"]["tool_calls"], 1 if recorded else None)
        self.assertIn("without a recorded date", dated["caveat"])
        feb_stats = service.stats(metrics=["tool_calls"], start="2026-02-01T00:00:00Z")
        self.assertIsNone(feb_stats["totals"]["tool_calls"])

        with mock.patch.object(meter, "agent_usage_day_keys", return_value={LOCAL_DAY}), \
                mock.patch.object(meter, "agent_usage_evidence", return_value=(
                    meter.daily_summaries([row], limit=None), [row], [],
                )):
            usage = meter.agent_usage(window="today", focus="tools")
        self.assertEqual(sum(category["calls"] for category in usage["categories"]), int(recorded))
        self.assertIn("without a recorded date", usage["caveat"])
        tool_tokens = next(item["value"] for item in usage["evidence"]
                           if item["label"] == "Trace-observed tool results")
        if not recorded:
            self.assertIn("unavailable", usage["answer"])
            self.assertIsNone(tool_tokens)
        else:
            self.assertTrue(usage["ok"])
            self.assertEqual(tool_tokens, 0)  # Dated calls, no reported return tokens.
