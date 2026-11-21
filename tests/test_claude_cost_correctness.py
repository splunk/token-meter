import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import meter
from token_meter.contracts import (
    DeletionDisposition,
    DetailLevel,
    DiscoveryContext,
    EvidenceBasis,
    EvidenceValue,
    ModelRef,
    NormalizedSession,
    PriceQuote,
    SessionSource,
    SourceLocator,
    SourceRevision,
    TimingEvidence,
    UsageEvidence,
)
from token_meter.models.catalog import ANTHROPIC_PRICE
from token_meter.mcp.projections import standardized_trace_projection
from token_meter.mcp.schema import METRICS
from token_meter.projections import projection_bundle
from token_meter.runtimes.claude import (
    ClaudeRuntimeAdapter,
    _normalized_usage,
    subagent_display_title,
    subagent_task_texts,
)
from tests.dashboard_page import DASHBOARD_PAGE


def claude_usage(
    *, input_tokens=0, output_tokens=0, cache_read=0,
    cache_write_5m=0, cache_write_1h=0, **extra
):
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write_5m + cache_write_1h,
        "cache_creation": {
            "ephemeral_5m_input_tokens": cache_write_5m,
            "ephemeral_1h_input_tokens": cache_write_1h,
        },
        **extra,
    }


def assistant(message_id, usage, timestamp="2026-09-07T00:00:00.000Z"):
    return {
        "type": "assistant",
        "timestamp": timestamp,
        "message": {
            "id": message_id,
            "model": "claude-opus-4-8",
            "usage": usage,
            "content": [{"type": "text", "text": "private response"}],
            "stop_reason": "end_turn",
        },
    }


def user_prompt(timestamp):
    return {
        "type": "user",
        "timestamp": timestamp,
        "message": {"content": [{"type": "text", "text": "private prompt"}]},
    }


def turn_duration(duration_ms, timestamp):
    return {
        "type": "system",
        "subtype": "turn_duration",
        "timestamp": timestamp,
        "durationMs": duration_ms,
    }


class ClaudeCostCalculationTests(unittest.TestCase):
    def test_sonnet_5_5_us_inference_uses_published_multiplier(self):
        usage = claude_usage(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read=1_000_000,
            cache_write_5m=1_000_000,
            cache_write_1h=1_000_000,
            inference_geo="us",
        )
        self.assertTrue(meter.claude_billing_supported(usage, "claude-sonnet-5-5"))
        cost = meter.cost_of(usage, "claude-sonnet-5-5", "claude")
        for component, value in {
            "input": 2.2,
            "cache_write": 7.15,
            "cache_read": 0.22,
            "output": 11.0,
            "server_tools": 0.0,
        }.items():
            self.assertAlmostEqual(cost[component], value)

    def test_haiku_5_5_uses_published_rate_cards_split_at_100k_prompt(self):
        price, unavailable = meter.price_for("claude-haiku-5-5", "claude")
        self.assertFalse(unavailable)
        self.assertEqual(price, {
            "input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01,
        })
        cases = (
            (50_000, {
                "input": 0.005, "cache_write": 0.001625,
                "cache_read": 0.0004, "output": 0.5,
            }),
            (50_001, {
                "input": 0.0250005, "cache_write": 0.008125,
                "cache_read": 0.002, "output": 2.5,
            }),
        )
        for input_tokens, expected in cases:
            with self.subTest(prompt_tokens=input_tokens + 50_000):
                usage = claude_usage(
                    input_tokens=input_tokens,
                    output_tokens=1_000_000,
                    cache_read=40_000,
                    cache_write_5m=5_000,
                    cache_write_1h=5_000,
                    inference_geo="global",
                )
                self.assertTrue(
                    meter.claude_billing_supported(usage, "claude-haiku-5-5")
                )
                cost = meter.cost_of(usage, "claude-haiku-5-5", "claude")
                for component, value in expected.items():
                    self.assertAlmostEqual(cost[component], value)

    def test_opus_5_5_fast_us_pricing_uses_published_multipliers(self):
        cost = meter.cost_of(
            claude_usage(
                input_tokens=1_000_000,
                output_tokens=1_000_000,
                cache_read=1_000_000,
                cache_write_5m=1_000_000,
                cache_write_1h=1_000_000,
                speed="fast",
                inference_geo="us",
            ),
            "claude-opus-5-5",
            "claude",
        )

        expected = {
            "input": 8.8,
            "cache_write": 28.6,
            "cache_read": 0.44,
            "output": 44.0,
            "server_tools": 0.0,
        }
        for component, value in expected.items():
            self.assertAlmostEqual(cost[component], value)

    def test_fable_and_mythos_5_2_fast_us_pricing_uses_published_multipliers(self):
        # Fast $16/$80 (2x), then US-only inference 1.1x; 1h writes are 2x input.
        expected = {
            "input": 17.6,
            "cache_write": 57.2,
            "cache_read": 0.44,
            "output": 88.0,
            "server_tools": 0.0,
        }
        for model in ("claude-fable-5-2", "claude-mythos-5-2"):
            with self.subTest(model=model):
                cost = meter.cost_of(
                    claude_usage(
                        input_tokens=1_000_000,
                        output_tokens=1_000_000,
                        cache_read=1_000_000,
                        cache_write_5m=1_000_000,
                        cache_write_1h=1_000_000,
                        speed="fast",
                        inference_geo="us",
                    ),
                    model,
                    "claude",
                )
                for component, value in expected.items():
                    self.assertAlmostEqual(cost[component], value)

    def test_fable_5_2_standard_pricing_and_dated_snapshot(self):
        usage = claude_usage(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read=1_000_000,
            cache_write_5m=1_000_000,
            cache_write_1h=1_000_000,
        )
        expected = {"input": 8.0, "cache_write": 26.0, "cache_read": 0.2, "output": 40.0}
        for model in ("claude-fable-5-2", "claude-fable-5-2-20261110"):
            with self.subTest(model=model):
                cost = meter.cost_of(usage, model, "claude")
                for component, value in expected.items():
                    self.assertAlmostEqual(cost[component], value)

    def test_five_minute_and_one_hour_cache_writes_use_distinct_rates(self):
        cost = meter.cost_of(
            claude_usage(
                cache_write_5m=1_000_000,
                cache_write_1h=1_000_000,
            ),
            "claude-opus-4-8",
            "claude",
        )

        self.assertEqual(cost["cache_write"], 16.25)
        self.assertEqual(sum(cost.values()), 16.25)

    def test_one_hour_opus_cache_write_golden_cost_is_ten_dollars(self):
        cost = meter.cost_of(
            claude_usage(cache_write_1h=1_000_000),
            "claude-opus-4-8",
            "claude",
        )

        self.assertEqual(cost["cache_write"], 10.0)

    def test_fast_mode_us_geography_and_web_search_are_all_applied(self):
        cost = meter.cost_of(
            claude_usage(
                input_tokens=1_000_000,
                output_tokens=1_000_000,
                cache_read=1_000_000,
                cache_write_5m=1_000_000,
                cache_write_1h=1_000_000,
                speed="fast",
                service_tier="standard",
                inference_geo="us",
                server_tool_use={
                    "web_search_requests": 2,
                    "web_fetch_requests": 3,
                },
            ),
            "claude-opus-4-8",
            "claude",
        )

        expected = {
            "input": 11.0,
            "cache_write": 35.75,
            "cache_read": 1.1,
            "output": 55.0,
            "server_tools": 0.02,
        }
        for component, value in expected.items():
            self.assertAlmostEqual(cost[component], value)

    def test_model_specific_geography_and_fast_mode_rules_fail_closed(self):
        explicit_global = claude_usage(
            input_tokens=1_000_000,
            inference_geo="global",
        )
        opus_46_fast = claude_usage(input_tokens=1_000_000, speed="fast")
        unsupported_geo = claude_usage(
            input_tokens=1_000_000,
            inference_geo="us",
        )
        unsupported_fast = claude_usage(
            input_tokens=1_000_000,
            speed="fast",
        )

        self.assertTrue(_normalized_usage(explicit_global)["billing_available"])
        self.assertEqual(
            meter.cost_of(
                explicit_global, "claude-opus-4-8", "claude",
            )["input"],
            5.0,
        )
        self.assertEqual(
            meter.cost_of(
                opus_46_fast, "claude-opus-4-6", "claude",
            )["input"],
            5.0,
        )
        self.assertEqual(
            sum(meter.cost_of(
                unsupported_geo, "claude-haiku-4-5", "claude",
            ).values()),
            0.0,
        )
        self.assertEqual(
            sum(meter.cost_of(
                unsupported_fast, "claude-opus-4-7", "claude",
            ).values()),
            0.0,
        )

    def test_not_available_geography_uses_standard_rates(self):
        usage = claude_usage(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            inference_geo="not_available",
        )

        normalized = _normalized_usage(usage)
        cost = meter.cost_of(usage, "claude-opus-4-8", "claude")

        self.assertTrue(normalized["billing_available"])
        self.assertEqual(cost["input"], 5.0)
        self.assertEqual(cost["output"], 25.0)

    def test_not_available_geography_uses_standard_rates_on_older_models(self):
        usage = claude_usage(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            inference_geo="not_available",
        )

        normalized = _normalized_usage(usage)
        cost = meter.cost_of(usage, "claude-haiku-4-5", "claude")

        self.assertTrue(normalized["billing_available"])
        self.assertEqual(cost["input"], 1.0)
        self.assertEqual(cost["output"], 5.0)

    def test_not_available_geography_keeps_session_cost_covered(self):
        source = {
            "provider": "claude", "client": "claude_code",
            "label": "Claude Code", "id": "not-available-geo",
            "session": "not-available-geo.jsonl", "path": "/private/not-read",
            "project": "private", "mtime": 1, "title": None, "model": None,
        }
        record = assistant(
            "not-available-geo",
            claude_usage(
                input_tokens=1_000_000,
                output_tokens=1_000_000,
                inference_geo="not_available",
            ),
        )

        summary = meter.claude_summary(source, [record])

        self.assertEqual(summary["cost"], 30.0)
        self.assertTrue(summary["availability"]["cost"])
        self.assertFalse(summary["cost_approx"])

    def test_unsupported_model_billing_dimension_is_unavailable_in_summary(self):
        source = {
            "provider": "claude", "client": "claude_code",
            "label": "Claude Code", "id": "unsupported-geo",
            "session": "unsupported-geo.jsonl", "path": "/private/not-read",
            "project": "private", "mtime": 1, "title": None, "model": None,
        }
        record = assistant(
            "unsupported-geo",
            claude_usage(input_tokens=1_000_000, inference_geo="us"),
        )
        record["message"]["model"] = "claude-haiku-4-5"

        summary = meter.claude_summary(source, [record])

        self.assertEqual(summary["cost"], 0)
        self.assertFalse(summary["availability"]["cost"])
        self.assertTrue(summary["cost_approx"])

    def test_dashboard_cost_breakdown_displays_server_tool_charge(self):
        dashboard = Path(DASHBOARD_PAGE).read_text()

        self.assertIn("cost.server_tools", dashboard)
        self.assertIn("$0.01 / request", dashboard)

    def test_inconsistent_cache_detail_and_unknown_dimensions_are_unpriceable(self):
        inconsistent = claude_usage(cache_write_5m=10, cache_write_1h=5)
        inconsistent["cache_creation_input_tokens"] = 99
        unsupported = claude_usage(speed="turbo")
        unknown_geo = claude_usage(inference_geo="mars")

        self.assertFalse(_normalized_usage(inconsistent)["billing_available"])
        self.assertFalse(_normalized_usage(unsupported)["billing_available"])
        self.assertFalse(_normalized_usage(unknown_geo)["billing_available"])
        self.assertEqual(sum(meter.cost_of(
            inconsistent, "claude-opus-4-8", "claude",
        ).values()), 0.0)
        self.assertEqual(sum(meter.cost_of(
            unsupported, "claude-opus-4-8", "claude",
        ).values()), 0.0)
        self.assertEqual(sum(meter.cost_of(
            unknown_geo, "claude-opus-4-8", "claude",
        ).values()), 0.0)

    def test_zeroed_copy_with_stale_cache_split_is_free_and_keeps_cost_covered(self):
        copied = claude_usage(cache_write_5m=953_342)
        copied["cache_creation_input_tokens"] = 0
        source = {
            "provider": "claude", "client": "claude_code",
            "label": "Claude Code", "id": "zeroed-copy",
            "session": "zeroed-copy.jsonl", "path": "/private/not-read",
            "project": "private", "mtime": 1, "title": None, "model": None,
        }

        normalized = _normalized_usage(copied)
        summary = meter.claude_summary(source, [
            assistant("copied-from-deleted-parent", copied),
            assistant(
                "own", claude_usage(input_tokens=1_000_000),
                "2026-09-07T00:00:01.000Z",
            ),
        ])

        self.assertTrue(normalized["billing_available"])
        self.assertEqual(normalized["cache_creation_5m_input_tokens"], 0)
        self.assertEqual(sum(meter.cost_of(
            copied, "claude-opus-4-8", "claude",
        ).values()), 0.0)
        self.assertEqual(summary["cost"], 5.0)
        self.assertTrue(summary["availability"]["cost"])
        self.assertFalse(summary["cost_approx"])

    def test_zero_cache_total_beside_billed_tokens_still_fails_closed(self):
        for field in ("output_tokens", "cache_read_input_tokens"):
            with self.subTest(field=field):
                usage = claude_usage(cache_write_5m=500)
                usage["cache_creation_input_tokens"] = 0
                usage[field] = 10

                self.assertFalse(_normalized_usage(usage)["billing_available"])

    def test_zero_cache_split_row_missing_a_total_still_fails_closed(self):
        for field in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            with self.subTest(field=field):
                usage = claude_usage(cache_write_5m=500)
                usage["cache_creation_input_tokens"] = 0
                del usage[field]

                self.assertFalse(_normalized_usage(usage)["billing_available"])

    def test_aggregate_only_cache_write_remains_a_labeled_compatibility_estimate(self):
        normalized = _normalized_usage({
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 1_000_000,
        })
        cost = meter.cost_of(normalized, "claude-opus-4-8", "claude")

        self.assertTrue(normalized["billing_available"])
        self.assertFalse(normalized["billing_complete"])
        self.assertEqual(normalized["cache_creation_unspecified_input_tokens"], 1_000_000)
        self.assertEqual(cost["cache_write"], 6.25)

    def test_effective_input_rate_drives_one_hour_cache_write(self):
        quote = PriceQuote(
            ModelRef("anthropic", "claude-opus-4-8"),
            4.0, 20.0, 0.4, 5.0, EvidenceBasis.ESTIMATED,
            "claude-opus-4-8",
        )
        with mock.patch.object(
            meter, "_resolved_price_quote", return_value=(quote, False),
        ):
            cost = meter.cost_of(
                claude_usage(cache_write_1h=1_000_000),
                "claude-opus-4-8",
                "claude",
            )

        self.assertEqual(cost["cache_write"], 8.0)

    def test_incomplete_and_invalid_billing_evidence_fail_closed_in_summary(self):
        source = {
            "provider": "claude", "client": "claude_code",
            "label": "Claude Code", "id": "cost-coverage",
            "session": "cost-coverage.jsonl", "path": "/private/not-read",
            "project": "private", "mtime": 1, "title": None, "model": None,
        }
        aggregate_only = assistant("aggregate", {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 1_000_000,
        })
        inconsistent_usage = claude_usage(cache_write_5m=10, cache_write_1h=5)
        inconsistent_usage["cache_creation_input_tokens"] = 99

        compatibility = meter.claude_summary(source, [aggregate_only])
        invalid = meter.claude_summary(
            source, [assistant("invalid", inconsistent_usage)],
        )

        self.assertGreater(compatibility["cost"], 0)
        self.assertFalse(compatibility["availability"]["cost"])
        self.assertTrue(compatibility["cost_approx"])
        self.assertEqual(invalid["cost"], 0)
        self.assertFalse(invalid["availability"]["cost"])
        self.assertTrue(invalid["cost_approx"])

    def test_catalog_contains_current_published_claude_rows(self):
        expected = {
            "claude-mythos-5": (10.0, 50.0, 12.5, 1.0),
            "claude-opus-4-7": (5.0, 25.0, 6.25, 0.5),
            "claude-opus-4-6": (5.0, 25.0, 6.25, 0.5),
            "claude-opus-4-5": (5.0, 25.0, 6.25, 0.5),
            "claude-sonnet-4-5": (3.0, 15.0, 3.75, 0.3),
            "claude-haiku-3-5": (0.8, 4.0, 1.0, 0.08),
        }
        for model, rates in expected.items():
            with self.subTest(model=model):
                price = ANTHROPIC_PRICE[model]
                self.assertEqual(
                    (price["input"], price["output"],
                     price["cache_write"], price["cache_read"]),
                    rates,
                )


class ClaudeGroupedDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.main = self.projects / "-work" / "parent.jsonl"
        self.main.parent.mkdir(parents=True)
        self.main.write_text(json.dumps(assistant(
            "shared", claude_usage(input_tokens=10, output_tokens=1),
        )) + "\n")
        self.nested = (
            self.main.with_suffix("") / "subagents" / "agent-one.jsonl"
        )
        self.nested.parent.mkdir(parents=True)
        self.nested.write_text("".join((
            json.dumps(assistant(
                "shared", claude_usage(input_tokens=10, output_tokens=1),
            )) + "\n",
            json.dumps(assistant(
                "unique", claude_usage(input_tokens=20, output_tokens=2),
                "2026-09-07T00:00:01.000Z",
            )) + "\n",
        )))
        self.adapter = ClaudeRuntimeAdapter(self.projects)

    def tearDown(self):
        self.temp.cleanup()

    def test_nested_subagent_usage_is_grouped_and_deduplicated(self):
        legacy = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )
        native = self.adapter.discover(
            DiscoveryContext(home=str(self.root)),
        )

        self.assertEqual(len(legacy), 1)
        self.assertEqual(set(legacy[0]["_trace_paths"]), {
            str(self.main), str(self.nested),
        })
        self.assertEqual(native[0].locator.kind, "claude-jsonl-group")
        self.assertEqual(
            self.adapter.deletion_plan(native[0]).disposition,
            DeletionDisposition.DENY,
        )
        loaded = self.adapter.load(native[0], DetailLevel.FULL)
        self.assertEqual(loaded.usage.input_tokens.value, 30)
        self.assertEqual(loaded.usage.output_tokens.value, 3)
        self.assertEqual(len(loaded.turns), 2)

    def test_nested_subagent_summary_reconciles_private_component_ownership(self):
        self.adapter.compatibility = meter._claude_compatibility()
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        summary = self.adapter.summarize_legacy(source)
        records = summary["_agent_records"]
        root, child = records

        self.assertEqual(root["id"], source["id"])
        self.assertEqual(root["kind"], "root")
        self.assertIsNone(root["parent_id"])
        self.assertEqual(root["depth"], 0)
        self.assertEqual(root["tokens"], 11)
        self.assertEqual(child["kind"], "spawned")
        self.assertEqual(child["parent_id"], root["id"])
        self.assertEqual(child["depth"], 1)
        self.assertEqual(child["tokens"], 22)
        self.assertEqual(child["label"], "")
        self.assertIsNone(child["role"])
        self.assertIsNone(child["session_id"])
        self.assertEqual(sum(row["tokens"] for row in records), summary["tokens"])
        self.assertAlmostEqual(
            sum(row["cost"] for row in records), summary["cost"], places=12,
        )
        encoded = repr(records)
        self.assertNotIn(str(self.nested), encoded)
        self.assertNotIn("agent-one", encoded)
        self.assertNotIn("private response", encoded)

    def test_nested_subagent_reports_role_effort_and_launch_from_meta(self):
        self.adapter.compatibility = meter._claude_compatibility()
        rows = [
            assistant("shared", claude_usage(input_tokens=10, output_tokens=1)),
            assistant(
                "unique", claude_usage(input_tokens=20, output_tokens=2),
                "2026-09-07T00:00:01.000Z",
            ),
            assistant(
                "third", claude_usage(input_tokens=5, output_tokens=1),
                "2026-09-07T00:00:02.000Z",
            ),
        ]
        rows[1]["perTurnEffort"] = "High"
        rows[2]["perTurnEffort"] = "high"
        self.nested.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.nested.with_suffix(".meta.json").write_text(json.dumps({
            "agentType": "reviewer",
            "description": "private task description",
            "requestShape": "background",
            "spawnDepth": 1,
        }))
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        records = self.adapter.summarize_legacy(source)["_agent_records"]
        root, child = records

        self.assertIsNone(root["role"])
        self.assertIsNone(root["launch"])
        self.assertEqual(child["role"], "reviewer")
        self.assertEqual(child["effort"], "high")
        self.assertEqual(child["launch"], "background")
        self.assertNotIn("private task description", repr(records))

    def test_main_session_effort_comes_from_main_thread_turns_only(self):
        self.adapter.compatibility = meter._claude_compatibility()
        main_rows = [
            assistant("m1", claude_usage(input_tokens=10, output_tokens=1)),
            assistant("m2", claude_usage(input_tokens=10, output_tokens=1), "2026-09-07T00:00:01.000Z"),
        ]
        main_rows[0]["perTurnEffort"] = "Low"
        main_rows[1]["perTurnEffort"] = "low"
        self.main.write_text("".join(json.dumps(row) + "\n" for row in main_rows))
        child_rows = [
            assistant(f"c{i}", claude_usage(input_tokens=5, output_tokens=1), f"2026-09-07T00:00:0{i + 2}.000Z")
            for i in range(3)
        ]
        for row in child_rows:
            row["perTurnEffort"] = "high"
            row["message"]["model"] = "claude-haiku-4-5"
        self.nested.write_text("".join(json.dumps(row) + "\n" for row in child_rows))
        source = self.adapter.discover_legacy(DiscoveryContext(home=str(self.root)))[0]

        summary = self.adapter.summarize_legacy(source)

        self.assertEqual(summary["reasoning_effort"], "low")
        self.assertEqual(summary["main_models"], ["claude-opus-4-8"])

    def test_nested_subagent_model_comes_from_its_own_turns(self):
        self.adapter.compatibility = meter._claude_compatibility()
        parent = assistant("parent", claude_usage(input_tokens=10, output_tokens=1))
        parent["message"]["model"] = "claude-opus-4-8"
        self.main.write_text(json.dumps(parent) + "\n")
        rows = [
            assistant("a", claude_usage(input_tokens=20, output_tokens=2)),
            assistant(
                "b", claude_usage(input_tokens=5, output_tokens=1),
                "2026-09-07T00:00:01.000Z",
            ),
            assistant(
                "c", claude_usage(input_tokens=7, output_tokens=3),
                "2026-09-07T00:00:02.000Z",
            ),
        ]
        rows[0]["message"]["model"] = "claude-haiku-4-5"
        rows[1]["message"]["model"] = "claude-sonnet-4-5"
        rows[2]["message"]["model"] = "claude-haiku-4-5"
        self.nested.write_text("".join(json.dumps(row) + "\n" for row in rows))
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        root, child = self.adapter.summarize_legacy(source)["_agent_records"]

        self.assertEqual(root["models"], ["claude-opus-4-8"])
        self.assertEqual(child["model"], "claude-haiku-4-5")
        self.assertEqual(
            child["models"], ["claude-haiku-4-5", "claude-sonnet-4-5"],
        )

    def test_nested_subagent_meta_rejects_prose_roles_and_unknown_launch(self):
        self.adapter.compatibility = meter._claude_compatibility()
        self.nested.with_suffix(".meta.json").write_text(json.dumps({
            "agentType": "Find every place the token is read, then explain it",
            "requestShape": "sideways",
        }))
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        child = self.adapter.summarize_legacy(source)["_agent_records"][1]

        self.assertIsNone(child["role"])
        self.assertIsNone(child["launch"])
        self.assertIsNone(child["effort"])

    def test_subagent_task_text_is_keyed_by_record_id_and_kept_out_of_summaries(self):
        self.adapter.compatibility = meter._claude_compatibility()
        prompt_row = {
            "type": "user",
            "message": {"role": "user", "content": (
                "<planning-item-pack id=\"x\">\n"
                "Check the pricing tables for drift\nThen report back."
            )},
        }
        self.nested.write_text(
            json.dumps(prompt_row) + "\n" + self.nested.read_text(),
        )
        self.nested.with_suffix(".meta.json").write_text(json.dumps({
            "agentType": "reviewer",
            "description": "Audit pricing table drift",
        }))
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]
        summary = self.adapter.summarize_legacy(source)
        child = summary["_agent_records"][1]

        texts = subagent_task_texts(source)

        self.assertEqual(set(texts), {child["id"]})
        text = texts[child["id"]]
        self.assertEqual(text["title"], "Audit pricing table drift")
        self.assertEqual(text["description"], "Audit pricing table drift")
        self.assertTrue(text["prompt"].startswith("<planning-item-pack"))
        self.assertFalse(text["prompt_truncated"])
        # Free text is served on request only; summaries never carry it.
        self.assertNotIn("Audit pricing", repr(summary))
        self.assertNotIn("pricing tables for drift", repr(summary))
        self.assertEqual(subagent_task_texts({"provider": "codex"}), {})
        self.assertEqual(subagent_task_texts(None), {})

    def test_subagent_display_title_picks_the_more_specific_text(self):
        # A launch description of three or more words wins.
        self.assertEqual(subagent_display_title(
            "", "Find subagent rendering code", "You are inside the app, view: X",
        ), "Find subagent rendering code")
        # A terse description loses to a prompt line that says more.
        self.assertEqual(subagent_display_title(
            "", "Research", "Compare OTLP exporters for the agent gateway",
        ), "Compare OTLP exporters for the agent gateway")
        # The name wins ties and fills in when nothing else is known.
        self.assertEqual(
            subagent_display_title("pricing-auditor", "", ""), "pricing-auditor",
        )
        self.assertEqual(subagent_display_title("", "", ""), "")
        # Titles are one bounded line.
        long_title = subagent_display_title("", "word " * 100, "")
        self.assertLessEqual(len(long_title), 160)
        self.assertNotIn("\n", long_title)

    def test_nested_components_report_completed_work_time_not_wall_lifespan(self):
        self.adapter.compatibility = meter._claude_compatibility()
        self.main.write_text("".join((
            json.dumps(user_prompt("2026-09-07T00:00:00.000Z")) + "\n",
            json.dumps(assistant(
                "root-work", claude_usage(input_tokens=10, output_tokens=1),
                "2026-09-07T02:00:00.000Z",
            )) + "\n",
            json.dumps(turn_duration(
                600000, "2026-09-07T02:00:00.000Z",
            )) + "\n",
            json.dumps(user_prompt("2026-09-07T02:30:00.000Z")) + "\n",
        )))
        self.nested.write_text("".join((
            json.dumps(user_prompt("2026-09-07T03:00:00.000Z")) + "\n",
            json.dumps(assistant(
                "child-work", claude_usage(input_tokens=20, output_tokens=2),
                "2026-09-07T04:00:00.000Z",
            )) + "\n",
            json.dumps(turn_duration(
                120000, "2026-09-07T04:00:00.000Z",
            )) + "\n",
        )))
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        root, child = self.adapter.summarize_legacy(source)["_agent_records"]

        self.assertEqual(root["work_time_s"], 600)
        self.assertEqual(child["work_time_s"], 120)

    def test_stale_nonterminal_components_are_incomplete(self):
        self.adapter.compatibility = meter._claude_compatibility()
        for path in (self.main, self.nested):
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            for row in rows:
                row["message"]["stop_reason"] = None
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        with mock.patch("token_meter.runtimes.claude.time.time", return_value=2_000_000_000):
            records = self.adapter.summarize_legacy(source)["_agent_records"]

        self.assertEqual(
            {record["activity_state"] for record in records}, {"incomplete"},
        )

    def test_message_update_improves_usage_without_changing_first_owner(self):
        self.adapter.compatibility = meter._claude_compatibility()
        self.nested.write_text("".join((
            json.dumps(assistant(
                "shared", claude_usage(input_tokens=30, output_tokens=3),
                "2026-09-07T00:00:01.000Z",
            )) + "\n",
            json.dumps(assistant(
                "unique", claude_usage(input_tokens=20, output_tokens=2),
                "2026-09-07T00:00:02.000Z",
            )) + "\n",
        )))
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        summary = self.adapter.summarize_legacy(source)
        root, child = summary["_agent_records"]

        self.assertEqual(root["tokens"], 33)
        self.assertEqual(child["tokens"], 22)
        self.assertEqual(summary["tokens"], 55)

    def test_nested_component_hierarchy_uses_opaque_ids_and_distinct_idless_rows(self):
        self.adapter.compatibility = meter._claude_compatibility()
        grandchild = (
            self.nested.with_suffix("") / "subagents" / "agent-two.jsonl"
        )
        grandchild.parent.mkdir(parents=True)
        idless = assistant(
            None, claude_usage(input_tokens=3, output_tokens=4),
            "2026-09-07T00:00:03.000Z",
        )
        grandchild.write_text(json.dumps(idless) + "\n")
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        summary = self.adapter.summarize_legacy(source)
        root, child, nested = summary["_agent_records"]

        self.assertEqual(nested["parent_id"], child["id"])
        self.assertEqual(nested["depth"], 2)
        self.assertEqual(nested["tokens"], 7)
        self.assertNotIn("agent-two", nested["id"])
        self.assertNotIn("subagents", nested["id"])
        self.assertEqual(summary["tokens"], 40)

    def test_copied_and_symlinked_transcripts_merge_by_logical_message_id(self):
        copied = self.main.parent / "copied.jsonl"
        alias = self.main.parent / "alias.jsonl"
        copied.write_text(self.main.read_text())
        alias.symlink_to(self.main)

        sources = self.adapter.discover(
            DiscoveryContext(home=str(self.root)),
        )

        self.assertEqual(len(sources), 1)
        loaded = self.adapter.load(sources[0], DetailLevel.SUMMARY)
        self.assertEqual(loaded.usage.input_tokens.value, 30)
        self.assertEqual(loaded.usage.output_tokens.value, 3)

    def test_distinct_idless_rows_remain_distinct_across_grouped_traces(self):
        self.main.write_text(json.dumps(assistant(
            None, claude_usage(input_tokens=10, output_tokens=1),
        )) + "\n")
        self.nested.write_text(json.dumps(assistant(
            None,
            claude_usage(input_tokens=20, output_tokens=2),
            "2026-09-07T00:00:01.000Z",
        )) + "\n")

        source = self.adapter.discover(
            DiscoveryContext(home=str(self.root)),
        )[0]
        loaded = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(loaded.usage.input_tokens.value, 30)
        self.assertEqual(loaded.usage.output_tokens.value, 3)
        self.assertEqual(len(loaded.turns), 2)

    def test_group_revision_changes_when_nested_trace_changes(self):
        source = self.adapter.discover(
            DiscoveryContext(home=str(self.root)),
        )[0]
        before = self.adapter.current_revision(source)
        self.nested.write_text(self.nested.read_text() + "{}\n")
        os.utime(self.nested, None)

        after = self.adapter.current_revision(source)

        self.assertNotEqual(before, after)

    def test_unsupported_billing_dimension_keeps_measured_duration_evidence(self):
        self.main.write_text(json.dumps(assistant(
            "duration-with-unknown-price",
            claude_usage(cache_write_5m=10, cache_write_1h=20, speed="turbo"),
        )) + "\n")
        self.nested.unlink()
        source = self.adapter.discover(
            DiscoveryContext(home=str(self.root)),
        )[0]

        loaded = self.adapter.load(source, DetailLevel.SUMMARY)

        self.assertEqual(loaded.usage.cache_write_5m_tokens.value, 10)
        self.assertEqual(
            loaded.usage.cache_write_5m_tokens.basis, EvidenceBasis.MEASURED,
        )
        self.assertEqual(loaded.usage.cache_write_1h_tokens.value, 20)
        self.assertEqual(
            loaded.usage.cache_write_1h_tokens.basis, EvidenceBasis.MEASURED,
        )

    def test_local_agent_session_collects_sibling_and_nested_transcripts(self):
        desktop = self.root / "Claude-3p"
        metadata = (
            desktop / "local-agent-mode-sessions" / "account" / "org" /
            "local_desktop.json"
        )
        owned = metadata.with_suffix("") / ".claude" / "projects" / "session"
        main = owned / "cli-main.jsonl"
        sibling = owned / "cli-sibling.jsonl"
        nested = owned / "cli-main" / "subagents" / "agent-two.jsonl"
        nested.parent.mkdir(parents=True)
        main.write_text(json.dumps(assistant(
            "main", claude_usage(input_tokens=1, output_tokens=1),
        )) + "\n")
        sibling.write_text(json.dumps(assistant(
            "sibling", claude_usage(input_tokens=2, output_tokens=2),
        )) + "\n")
        nested.write_text(json.dumps(assistant(
            "nested", claude_usage(input_tokens=3, output_tokens=3),
        )) + "\n")
        metadata.parent.mkdir(parents=True, exist_ok=True)
        metadata.write_text(json.dumps({
            "sessionId": "desktop",
            "cliSessionId": "cli-main",
            "title": "Local agent",
            "lastActivityAt": 1,
        }))
        adapter = ClaudeRuntimeAdapter(self.root / "empty", [desktop])

        source = adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]
        native = adapter.discover(
            DiscoveryContext(home=str(self.root)),
        )[0]

        self.assertEqual(set(source["_trace_paths"]), {
            str(main), str(sibling), str(nested),
        })
        self.assertEqual(adapter.load(
            native, DetailLevel.SUMMARY,
        ).usage.input_tokens.value, 6)

    def test_duration_counts_flow_through_legacy_aggregates_mcp_and_menubar(self):
        self.main.write_text(json.dumps(assistant(
            "duration",
            claude_usage(
                input_tokens=1,
                output_tokens=2,
                cache_write_5m=10,
                cache_write_1h=20,
            ),
        )) + "\n")
        self.nested.unlink()
        self.adapter.compatibility = meter._claude_compatibility()
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        state = self.adapter.recompute_legacy(source)
        summary = self.adapter.summarize_legacy(source)
        model = meter.aggregate_model_stats([summary])["models"][0]
        daily = meter.daily_summaries([summary])[0]
        monthly = meter.monthly_summaries([summary])[0]
        trace = standardized_trace_projection(
            source, state, ("session", "executions"), None, (),
        )
        with mock.patch.object(
            meter, "cached_session_sources", return_value=([source], True),
        ), mock.patch.object(
            meter, "cached_session_state", return_value=state,
        ), mock.patch.object(meter, "STATE", state), mock.patch.object(
            meter, "_xsess", {"data": {}},
        ):
            menubar = meter.menubar_state(source["id"])

        self.assertEqual(state["tokens"]["cache_write_5m"], 10)
        self.assertEqual(state["tokens"]["cache_write_1h"], 20)
        self.assertEqual(state["total_tokens"], 33)
        self.assertEqual(state["executions"][0]["tokens"]["cache_write_1h"], 20)
        self.assertEqual(summary["model_stats"][0]["cache_write_5m_tokens"], 10)
        self.assertEqual(summary["_model_daily"][0]["cache_write_1h_tokens"], 20)
        self.assertEqual(model["cache_write_5m_tokens"], 10)
        self.assertEqual(model["daily"][0]["cache_write_1h_tokens"], 20)
        self.assertEqual(daily["cache_write_5m_tokens"], 10)
        self.assertEqual(monthly["cache_write_1h_tokens"], 20)
        self.assertEqual(menubar["cache"]["write_5m"], 10)
        self.assertEqual(menubar["cache"]["write_1h"], 20)
        self.assertEqual(trace["executions"][0]["tokens"]["cache_write_1h"], 20)
        self.assertIn("cache_write_5m_tokens", METRICS)
        self.assertIn("cache_write_1h_tokens", METRICS)


class ClaudeForkedSessionTests(unittest.TestCase):
    """A fork copies its parent's history, then both sessions keep going."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.parent = self.projects / "-work" / "parent.jsonl"
        self.fork = self.projects / "-work" / "fork.jsonl"
        self.parent.parent.mkdir(parents=True)
        self.adapter = ClaudeRuntimeAdapter(self.projects)
        self.adapter.compatibility = meter._claude_compatibility()

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def line(row, session_id=None):
        if session_id:
            row = {**row, "sessionId": session_id}
        return json.dumps(row) + "\n"

    def write_fork(self, tag_sessions=True):
        parent_id = "parent" if tag_sessions else None
        fork_id = "fork" if tag_sessions else None
        prefix = (
            self.line(user_prompt("2026-09-07T00:00:00.000Z"), parent_id)
            + self.line(assistant(
                "p1", claude_usage(input_tokens=10, output_tokens=1),
                "2026-09-07T00:00:01.000Z",
            ), parent_id)
        )
        self.parent.write_text(prefix + self.line(assistant(
            "p2", claude_usage(input_tokens=20, output_tokens=2),
            "2026-09-07T00:01:00.000Z",
        ), parent_id))
        self.fork.write_text(
            prefix
            + self.line(user_prompt("2026-09-07T00:02:00.000Z"), fork_id)
            + self.line(assistant(
                "f1", claude_usage(input_tokens=40, output_tokens=4),
                "2026-09-07T00:02:01.000Z",
            ), fork_id)
        )

    def sources(self):
        native = {
            source.session_id: source
            for source in self.adapter.discover(DiscoveryContext(home=str(self.root)))
        }
        legacy = {
            record["id"]: record
            for record in self.adapter.discover_legacy(
                DiscoveryContext(home=str(self.root)),
            )
        }
        return native, legacy

    def test_diverged_fork_and_parent_stay_separate_sessions(self):
        self.write_fork()

        native, legacy = self.sources()

        self.assertEqual(set(native), {"parent", "fork"})
        self.assertEqual(set(legacy), {"parent", "fork"})
        self.assertEqual(legacy["parent"]["_trace_paths"], (str(self.parent),))
        self.assertEqual(legacy["fork"]["_trace_paths"], (str(self.fork),))

    def write_desktop_rewind(self, prior=("parent",), last_activity=2):
        desktop = self.root / "desktop"
        metadata = desktop / "claude-code-sessions" / "account" / "local_rewound.json"
        metadata.parent.mkdir(parents=True)
        metadata.write_text(json.dumps({
            "sessionId": "local_rewound",
            "cliSessionId": "fork",
            "priorCliSessionIds": list(prior),
            "title": "Rewound chat",
            "lastActivityAt": last_activity,
        }))
        self.adapter = ClaudeRuntimeAdapter(self.projects, [desktop])
        self.adapter.compatibility = meter._claude_compatibility()

    def test_desktop_rewind_branches_are_one_desktop_session(self):
        self.write_fork()
        self.write_desktop_rewind()

        native, legacy = self.sources()

        self.assertEqual(set(native), {"fork"})
        self.assertEqual(set(legacy), {"fork"})
        record = legacy["fork"]
        self.assertEqual(record["client"], "claude_desktop")
        self.assertEqual(record["label"], "Claude Desktop")
        self.assertEqual(record["title"], "Rewound chat")
        self.assertEqual(
            set(record["_trace_paths"]), {str(self.parent), str(self.fork)},
        )
        # Shared prefix once, plus each branch's own request: 10 + 20 + 40.
        self.assertEqual(self.adapter.load(
            native["fork"], DetailLevel.SUMMARY,
        ).usage.input_tokens.value, 70)
        self.assertEqual(self.adapter.summarize_legacy(record)["tokens"], 77)

    def write_realistic_rewind(self):
        """Desktop copies the prefix into the new branch, rewriting sessionId."""
        def row(value, uuid, session_id):
            return self.line({**value, "uuid": uuid}, session_id)

        prefix = (
            ("u1", user_prompt("2026-09-07T00:00:00.000Z")),
            ("a1", assistant(
                "p1", claude_usage(input_tokens=10, output_tokens=1),
                "2026-09-07T00:00:01.000Z",
            )),
            ("d1", turn_duration(5000, "2026-09-07T00:00:05.000Z")),
        )
        self.parent.write_text(
            "".join(row(value, uuid, "parent") for uuid, value in prefix)
            + row(user_prompt("2026-09-07T00:01:00.000Z"), "u2", "parent")
            + row(assistant(
                "p2", claude_usage(input_tokens=20, output_tokens=2),
                "2026-09-07T00:01:01.000Z",
            ), "a2", "parent")
            + row(turn_duration(7000, "2026-09-07T00:01:07.000Z"), "d2", "parent")
        )
        self.fork.write_text(
            "".join(row(value, uuid, "fork") for uuid, value in prefix)
            + row(user_prompt("2026-09-07T00:02:00.000Z"), "u3", "fork")
            + row(assistant(
                "f1", claude_usage(input_tokens=40, output_tokens=4),
                "2026-09-07T00:02:01.000Z",
            ), "a3", "fork")
            + row(turn_duration(11000, "2026-09-07T00:02:11.000Z"), "d3", "fork")
        )

    def test_desktop_rewind_keeps_the_current_line_last_and_counts_once(self):
        self.write_realistic_rewind()
        self.write_desktop_rewind()
        native, legacy = self.sources()
        record = legacy["fork"]

        state = self.adapter.recompute_legacy(record)
        session = self.adapter.load(native["fork"], DetailLevel.FULL)
        summary = self.adapter.summarize_legacy(record)

        self.assertEqual(set(native), {"fork"})
        # The abandoned turn first, then the current branch whole.
        self.assertEqual(
            [execution["tokens"]["input"] for execution in state["executions"]],
            [20, 10, 40],
        )
        self.assertEqual(state["total_tokens"], 77)
        self.assertEqual(summary["tokens"], 77)
        self.assertEqual(summary["context"]["latest"], 40)
        self.assertEqual(len(session.turns), 3)
        self.assertEqual(session.usage.input_tokens.value, 70)
        rows, _corrupt, _available = self.adapter.load_owned_rows(
            record["_trace_paths"], main_path=record["path"],
            branches=record["_branch_paths"],
        )
        self.assertEqual(
            [row.get("uuid") for row, _owner in rows],
            ["u2", "a2", "d2", "u1", "a1", "d1", "u3", "a3", "d3"],
        )
        self.assertEqual(
            {owner for row, owner in rows if row.get("uuid") in ("u1", "a1", "d1")},
            {str(self.fork)},
        )

    def test_desktop_rewind_without_a_new_reply_reports_the_current_line(self):
        self.write_realistic_rewind()
        # Rewound, edited prompt sent, no reply yet on the current branch.
        lines = self.fork.read_text().splitlines(keepends=True)
        self.fork.write_text("".join(lines[:4]))
        self.write_desktop_rewind()
        _native, legacy = self.sources()

        summary = self.adapter.summarize_legacy(legacy["fork"])
        state = self.adapter.recompute_legacy(legacy["fork"])

        self.assertEqual(summary["context"]["latest"], 10)
        self.assertEqual(state["executions"][-1]["tokens"]["input"], 10)
        self.assertEqual(summary["tokens"], 33)

    def zero_fork_copy(self, keep_lines=None):
        zeroed = []
        for line in self.fork.read_text().splitlines(keepends=True)[:keep_lines]:
            row = json.loads(line)
            if row.get("uuid") == "a1":
                row["message"]["usage"] = claude_usage()
                line = json.dumps(row) + "\n"
            zeroed.append(line)
        self.fork.write_text("".join(zeroed))

    def test_desktop_rewind_keeps_a_paid_reply_its_copy_zeroed(self):
        self.write_realistic_rewind()
        self.zero_fork_copy()
        self.write_desktop_rewind()
        native, legacy = self.sources()

        summary = self.adapter.summarize_legacy(legacy["fork"])
        state = self.adapter.recompute_legacy(legacy["fork"])

        self.assertEqual(summary["tokens"], 77)
        self.assertEqual(self.adapter.load(
            native["fork"], DetailLevel.SUMMARY,
        ).usage.input_tokens.value, 70)
        self.assertEqual(
            [execution["tokens"]["input"] for execution in state["executions"]],
            [20, 10, 40],
        )

    def test_zeroed_copy_without_a_new_reply_reports_the_current_line(self):
        self.write_realistic_rewind()
        self.zero_fork_copy(keep_lines=4)
        self.write_desktop_rewind()
        native, legacy = self.sources()

        summary = self.adapter.summarize_legacy(legacy["fork"])
        state = self.adapter.recompute_legacy(legacy["fork"])
        session = self.adapter.load(native["fork"], DetailLevel.FULL)

        self.assertEqual(summary["tokens"], 33)
        self.assertEqual(summary["context"]["latest"], 10)
        self.assertEqual(state["executions"][-1]["tokens"]["input"], 10)
        self.assertEqual(session.usage.input_tokens.value, 30)

    def test_desktop_rewind_puts_the_canonical_trace_last(self):
        self.write_realistic_rewind()
        moved = self.projects / "-a-new" / "fork.jsonl"
        moved.parent.mkdir()
        moved.write_text(self.fork.read_text() + self.line({
            **assistant(
                "f2", claude_usage(input_tokens=80, output_tokens=8),
                "2026-09-07T00:03:01.000Z",
            ),
            "uuid": "a4",
        }, "fork"))
        lines = self.fork.read_text().splitlines(keepends=True)
        self.fork.write_text("".join(lines[:4]))
        self.write_desktop_rewind()
        _native, legacy = self.sources()
        record = legacy["fork"]

        summary = self.adapter.summarize_legacy(record)

        self.assertEqual(record["_branch_paths"][-1], record["path"])
        self.assertEqual(summary["context"]["latest"], 80)

    def test_an_earlier_branch_id_finds_the_merged_session(self):
        self.write_realistic_rewind()
        self.write_desktop_rewind()
        _native, legacy = self.sources()

        found = meter.find_session("parent", sources=[legacy["fork"]])

        self.assertIs(found, legacy["fork"])

    def test_desktop_rewind_keeps_earlier_branch_subagents_and_skills(self):
        self.write_realistic_rewind()
        listing = self.line({
            "type": "attachment", "uuid": "k1",
            "timestamp": "2026-09-07T00:00:00.500Z",
            "attachment": {"type": "skill_listing", "names": ["pdf", "docx"]},
        }, "parent")
        self.parent.write_text(listing + self.parent.read_text())
        self.fork.write_text(listing.replace('"parent"', '"fork"') + self.fork.read_text())
        child = self.parent.with_suffix("") / "subagents" / "agent-one.jsonl"
        child.parent.mkdir(parents=True)
        child.write_text(self.line(assistant(
            "s1", claude_usage(input_tokens=300, output_tokens=3),
            "2026-09-07T00:01:02.000Z",
        ), "parent"))
        self.write_desktop_rewind()
        _native, legacy = self.sources()

        summary = self.adapter.summarize_legacy(legacy["fork"])
        root, spawned = summary["_agent_records"]

        self.assertEqual((root["depth"], root["tokens"]), (0, 77))
        self.assertEqual((spawned["depth"], spawned["tokens"]), (1, 303))
        self.assertEqual(spawned["parent_id"], root["id"])
        self.assertEqual(summary["tokens"], 380)
        self.assertEqual(summary["capabilities"]["skills"]["loaded"], 2)

    def test_desktop_rewind_branch_order_follows_prior_ids(self):
        self.write_realistic_rewind()
        older = self.projects / "-work" / "older.jsonl"
        older.write_text(self.line({
            **assistant(
                "o1", claude_usage(input_tokens=100, output_tokens=0),
                "2026-09-06T00:00:00.000Z",
            ),
            "uuid": "o1",
        }, "older"))
        self.write_desktop_rewind(prior=("older", "parent"))

        _native, legacy = self.sources()

        self.assertEqual(legacy["fork"]["_branch_paths"], (
            str(older), str(self.parent), str(self.fork),
        ))

    def test_rewound_branch_without_its_current_trace_keeps_its_own_activity(self):
        self.write_realistic_rewind()
        # The record's activity is the current branch's, far after the old one.
        self.write_desktop_rewind(last_activity=1_900_000_000_000)
        self.fork.unlink()

        _native, legacy = self.sources()

        self.assertEqual(set(legacy), {"parent"})
        self.assertEqual(legacy["parent"]["client"], "claude_desktop")
        # 2026-09-07T00:01:07Z, the old branch's own last row.
        self.assertEqual(legacy["parent"]["mtime"], 1_788_739_267)

    def test_rewound_branches_are_not_counted_as_desktop_agent_sessions(self):
        from token_meter import app

        index = {
            "current": {"source_kind": "agent", "metadata_mtime": 1},
            "earlier": {"source_kind": "agent", "rewound_into": "current"},
        }
        with mock.patch.object(
            app, "claude_desktop_index", return_value=index,
        ), mock.patch.object(
            app, "claude_local_agent_sources",
            side_effect=lambda rows: list(rows.values()),
        ):
            desktop = app.capability_inventory({})["claude_desktop"]

        self.assertEqual(desktop["local_agent_sessions"], 1)
        self.assertEqual(desktop["traceable_agent_sessions"], 1)

    def test_desktop_rewind_keeps_the_current_id_when_the_old_branch_is_newer(self):
        self.write_fork()
        self.write_desktop_rewind()
        os.utime(self.fork, (1_000_000, 1_000_000))

        native, legacy = self.sources()

        self.assertEqual(set(native), {"fork"})
        self.assertEqual(legacy["fork"]["path"], str(self.fork))

    def test_a_stale_copy_of_the_same_chat_does_not_keep_an_earlier_branch(self):
        self.write_realistic_rewind()
        self.write_desktop_rewind(last_activity=1_796_000_000_000)
        # Another data root still holds the chat's record from before the rewind.
        stale = (
            self.root / "desktop" / "claude-code-sessions" / "older-root" /
            "local_rewound.json"
        )
        stale.parent.mkdir(parents=True)
        stale.write_text(json.dumps({
            "sessionId": "local_rewound",
            "cliSessionId": "parent",
            "title": "Rewound chat",
            "lastActivityAt": 1_794_000_000_000,
        }))

        native, legacy = self.sources()

        self.assertEqual(set(native), {"fork"})
        self.assertEqual(set(legacy), {"fork"})
        self.assertEqual(
            legacy["fork"]["_branch_paths"], (str(self.parent), str(self.fork)),
        )

    def test_a_newer_record_of_the_same_chat_keeps_its_current_branch(self):
        self.write_realistic_rewind()
        self.write_desktop_rewind(last_activity=1_794_000_000_000)
        # The other copy was used more recently and still holds this branch.
        other = (
            self.root / "desktop" / "claude-code-sessions" / "older-root" /
            "local_rewound.json"
        )
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({
            "sessionId": "local_rewound",
            "cliSessionId": "parent",
            "title": "Rewound chat",
            "lastActivityAt": 1_796_000_000_000,
        }))

        native, legacy = self.sources()

        self.assertEqual(set(native), {"parent", "fork"})
        self.assertFalse(legacy["parent"].get("_branch_paths"))

    def test_a_moved_agent_branch_is_found_under_its_stale_record(self):
        def write_agent(root, account, current, prior, activity, rows):
            metadata = (
                root / "local-agent-mode-sessions" / account / "org" /
                "local_chat.json"
            )
            trace = (
                metadata.with_suffix("") / ".claude" / "projects" / "work" /
                "{}.jsonl".format(current)
            )
            trace.parent.mkdir(parents=True)
            trace.write_text("".join(rows))
            metadata.write_text(json.dumps({
                "sessionId": "local_chat",
                "cliSessionId": current,
                "priorCliSessionIds": prior,
                "title": "Agent chat",
                "lastActivityAt": activity,
            }))

        def row(message_id, tokens, uuid, session_id):
            return self.line({
                **assistant(
                    message_id, claude_usage(input_tokens=tokens, output_tokens=0),
                    "2026-09-07T00:0{}:00.000Z".format(tokens // 10),
                ),
                "uuid": uuid,
            }, session_id)

        stale, current = self.root / "stale", self.root / "current"
        write_agent(stale, "a", "parent", [], 1_794_000_000_000, [
            row("p1", 10, "a1", "parent"), row("p2", 20, "a2", "parent"),
        ])
        write_agent(current, "b", "fork", ["parent"], 1_796_000_000_000, [
            row("p1", 10, "a1", "fork"), row("f1", 40, "a3", "fork"),
        ])
        adapter = ClaudeRuntimeAdapter(self.root / "empty", [current, stale])
        adapter.compatibility = meter._claude_compatibility()

        native = {
            source.session_id: source
            for source in adapter.discover(DiscoveryContext(home=str(self.root)))
        }

        self.assertEqual(set(native), {"fork"})
        self.assertEqual(adapter.load(
            native["fork"], DetailLevel.SUMMARY,
        ).usage.input_tokens.value, 70)

        # Before the current branch writes a trace, the moved branch stands
        # alone under the newer record, whose file its revision follows.
        next(current.rglob("fork.jsonl")).unlink()
        native = {
            source.session_id: source
            for source in adapter.discover(DiscoveryContext(home=str(self.root)))
        }
        self.assertEqual(set(native), {"parent"})
        self.assertEqual(
            adapter.current_revision(native["parent"]), native["parent"].revision,
        )

    def test_desktop_rewind_ignores_a_prior_id_that_is_another_current_session(self):
        self.write_fork()
        self.write_desktop_rewind()
        other = self.root / "desktop" / "claude-code-sessions" / "account" / "local_parent.json"
        other.write_text(json.dumps({
            "sessionId": "local_parent",
            "cliSessionId": "parent",
            "title": "Parent chat",
            "lastActivityAt": 1,
        }))

        native, legacy = self.sources()

        self.assertEqual(set(native), {"parent", "fork"})
        self.assertEqual(legacy["parent"]["title"], "Parent chat")

    def test_copied_prefix_is_counted_once_under_the_parent(self):
        self.write_fork()
        native, legacy = self.sources()

        parent = self.adapter.load(native["parent"], DetailLevel.FULL)
        fork = self.adapter.load(native["fork"], DetailLevel.FULL)
        self.assertEqual(parent.usage.input_tokens.value, 30)
        self.assertEqual(fork.usage.input_tokens.value, 40)
        self.assertEqual(len(parent.turns), 2)
        self.assertEqual(len(fork.turns), 1)

        parent_summary = self.adapter.summarize_legacy(legacy["parent"])
        fork_summary = self.adapter.summarize_legacy(legacy["fork"])
        self.assertEqual(parent_summary["tokens"], 33)
        self.assertEqual(fork_summary["tokens"], 44)
        self.assertEqual(
            self.adapter.recompute_legacy(legacy["fork"])["total_tokens"], 44,
        )

    def test_prefix_is_counted_once_without_session_id_evidence(self):
        self.write_fork(tag_sessions=False)
        native, _legacy = self.sources()

        totals = [
            self.adapter.load(source, DetailLevel.SUMMARY).usage.input_tokens.value
            for source in native.values()
        ]

        self.assertEqual(len(native), 2)
        self.assertEqual(sum(totals), 70)

    def test_prefix_copied_with_rewritten_session_ids_is_counted_once(self):
        def row(value, uuid, session_id):
            return self.line({**value, "uuid": uuid}, session_id)

        prompt = user_prompt("2026-09-07T00:00:00.000Z")
        shared = assistant(
            "p1", claude_usage(input_tokens=10, output_tokens=1),
            "2026-09-07T00:00:01.000Z",
        )
        self.parent.write_text(
            row(prompt, "u1", "parent") + row(shared, "u2", "parent")
            + row(assistant(
                "p2", claude_usage(input_tokens=20, output_tokens=2),
                "2026-09-07T00:01:00.000Z",
            ), "u3", "parent")
        )
        self.fork.write_text(
            row(prompt, "u1", "fork") + row(shared, "u2", "fork")
            + row(assistant(
                "f1", claude_usage(input_tokens=40, output_tokens=4),
                "2026-09-07T00:02:01.000Z",
            ), "u4", "fork")
        )
        native, _legacy = self.sources()

        totals = {
            session_id: self.adapter.load(
                source, DetailLevel.SUMMARY,
            ).usage.input_tokens.value
            for session_id, source in native.items()
        }

        self.assertEqual(totals, {"parent": 30, "fork": 40})

    def test_mixed_copy_evidence_cannot_drop_shared_history(self):
        def row(value, uuid, session_id):
            return self.line({**value, "uuid": uuid}, session_id)

        shared = assistant(
            "m1", claude_usage(input_tokens=10, output_tokens=0),
        )
        own = lambda message_id, tokens: assistant(
            message_id, claude_usage(input_tokens=tokens, output_tokens=0),
            "2026-09-07T00:05:00.000Z",
        )
        work = self.projects / "-work"
        # Created B, C, A: creation order disagrees with sessionId evidence.
        (work / "B.jsonl").write_text(
            row(shared, "u1", "A") + row(own("b1", 1000), "ub", "B")
        )
        (work / "C.jsonl").write_text(
            row(shared, "u1", "C") + row(own("c1", 10000), "uc", "C")
        )
        (work / "A.jsonl").write_text(
            row(shared, "u1", "A") + row(own("a1", 100), "ua", "A")
        )
        native, _legacy = self.sources()

        total = sum(
            self.adapter.load(source, DetailLevel.SUMMARY).usage.input_tokens.value
            for source in native.values()
        )

        self.assertEqual(set(native), {"A", "B", "C"})
        self.assertEqual(total, 11110)

    def test_mixed_copy_formats_keep_each_parents_own_turns(self):
        def row(value, uuid, session_id):
            return self.line({**value, "uuid": uuid}, session_id)

        own = lambda message_id, tokens, minute: assistant(
            message_id, claude_usage(input_tokens=tokens, output_tokens=0),
            f"2026-09-07T00:0{minute}:00.000Z",
        )
        first = assistant("r1", claude_usage(input_tokens=1, output_tokens=0))
        work = self.projects / "-work"
        # R, then P copies R keeping R's sessionId, then F copies P rewriting it.
        # Each parent continues before its fork does, so hosts without file
        # creation times order them the same way.
        (work / "R.jsonl").write_text(
            row(first, "u1", "R") + row(own("r2", 1000, 2), "ur2", "R")
        )
        (work / "P.jsonl").write_text(
            row(first, "u1", "R") + row(own("p1", 10, 1), "up1", "P")
            + row(own("p2", 10000, 3), "up2", "P")
        )
        (work / "F.jsonl").write_text(
            row(first, "u1", "F") + row(own("p1", 10, 1), "up1", "F")
            + row(own("f1", 100, 4), "uf1", "F")
        )
        native, _legacy = self.sources()

        totals = {
            session_id: self.adapter.load(
                source, DetailLevel.SUMMARY,
            ).usage.input_tokens.value
            for session_id, source in native.items()
        }

        self.assertEqual(totals, {"R": 1001, "P": 10010, "F": 100})

    def test_idle_parent_forked_twice_stays_its_own_session(self):
        work = self.projects / "-work"
        shared = self.line({**assistant(
            "m1", claude_usage(input_tokens=1, output_tokens=0),
        ), "uuid": "u1"}, "P")

        def fork(name, message_id, tokens):
            (work / f"{name}.jsonl").write_text(shared + self.line({**assistant(
                message_id, claude_usage(input_tokens=tokens, output_tokens=0),
                "2026-09-07T00:05:00.000Z",
            ), "uuid": f"u-{name}"}, name))

        def totals():
            native, _legacy = self.sources()
            return {
                session_id: self.adapter.load(
                    source, DetailLevel.SUMMARY,
                ).usage.input_tokens.value
                for session_id, source in native.items()
            }

        (work / "P.jsonl").write_text(shared)
        fork("F2", "b", 100)
        fork("F1", "a", 10)
        self.assertEqual(totals(), {"P": 1, "F1": 10, "F2": 100})

        fork("F0", "c", 1000)
        self.assertEqual(totals(), {"P": 1, "F0": 1000, "F1": 10, "F2": 100})

    def test_copies_with_zeroed_usage_never_own_the_billed_history(self):
        work = self.projects / "-work"

        def row(message_id, uuid, session_id, tokens):
            return self.line({**assistant(
                message_id, claude_usage(input_tokens=tokens, output_tokens=0),
                "2026-09-07T00:05:00.000Z",
            ), "uuid": uuid}, session_id)

        # C and F both copied O's first turn with its usage zeroed; C stayed idle.
        (work / "C.jsonl").write_text(row("m1", "u1", "C", 0))
        (work / "F.jsonl").write_text(row("m1", "u1", "F", 0) + row("f1", "uf", "F", 10))
        (work / "O.jsonl").write_text(row("m1", "u1", "O", 100) + row("o2", "uo", "O", 1000))
        native, _legacy = self.sources()

        totals = {
            session_id: self.adapter.load(
                source, DetailLevel.SUMMARY,
            ).usage.input_tokens.value
            for session_id, source in native.items()
        }

        self.assertEqual(sorted(totals.values()), [10, 1100])
        self.assertEqual(totals["F"], 10)

    def test_zeroed_fork_created_first_does_not_own_the_billed_history(self):
        work = self.projects / "-work"

        def row(message_id, uuid, session_id, tokens):
            return self.line({**assistant(
                message_id, claude_usage(input_tokens=tokens, output_tokens=0),
                "2026-09-07T00:05:00.000Z",
            ), "uuid": uuid}, session_id)

        # F is older on disk, but its copy of m1 zeroed the usage O still bills.
        (work / "F.jsonl").write_text(row("m1", "u1", "F", 0) + row("f1", "uf", "F", 10))
        (work / "O.jsonl").write_text(row("m1", "u1", "O", 100) + row("o2", "uo", "O", 1000))
        native, _legacy = self.sources()

        totals = {
            session_id: self.adapter.load(
                source, DetailLevel.SUMMARY,
            ).usage.input_tokens.value
            for session_id, source in native.items()
        }

        self.assertEqual(totals, {"O": 1100, "F": 10})

    def test_copied_turns_with_renamed_row_uuids_are_counted_once(self):
        work = self.projects / "-work"

        def row(message_id, uuid, session_id, tokens, minute):
            return self.line({**assistant(
                message_id, claude_usage(input_tokens=tokens, output_tokens=0),
                f"2026-09-07T00:0{minute}:00.000Z",
            ), "uuid": uuid}, session_id)

        # P continues before F does, so hosts without file creation times agree.
        (work / "P.jsonl").write_text(
            row("m1", "u1", "P", 100, 0) + row("p2", "up", "P", 1000, 1)
        )
        (work / "F.jsonl").write_text(
            row("m1", "u1-copy", "F", 100, 0) + row("f1", "uf", "F", 10, 2)
        )
        native, _legacy = self.sources()

        totals = {
            session_id: self.adapter.load(
                source, DetailLevel.SUMMARY,
            ).usage.input_tokens.value
            for session_id, source in native.items()
        }

        self.assertEqual(totals, {"P": 1100, "F": 10})

    def test_zeroed_copy_with_renamed_uuids_does_not_own_the_billed_history(self):
        work = self.projects / "-work"

        def row(message_id, uuid, session_id, tokens):
            return self.line({**assistant(
                message_id, claude_usage(input_tokens=tokens, output_tokens=0),
                "2026-09-07T00:05:00.000Z",
            ), "uuid": uuid}, session_id)

        (work / "F.jsonl").write_text(row("m1", "u1-copy", "F", 0) + row("f1", "uf", "F", 10))
        (work / "O.jsonl").write_text(row("m1", "u1", "O", 100) + row("o2", "uo", "O", 1000))
        native, _legacy = self.sources()

        totals = {
            session_id: self.adapter.load(
                source, DetailLevel.SUMMARY,
            ).usage.input_tokens.value
            for session_id, source in native.items()
        }

        self.assertEqual(totals, {"O": 1100, "F": 10})

    def test_parent_gaining_a_fork_refreshes_its_cached_summary(self):
        self.write_fork()
        self.fork.unlink()
        os.utime(self.parent, (1, 1))
        _native, alone = self.sources()
        before = meter.source_revision_signature(alone["parent"])

        self.write_fork()
        os.utime(self.parent, (1, 1))
        os.utime(self.fork, (2, 2))
        _native, forked = self.sources()

        self.assertTrue(forked["parent"].get("_work_lineage"))
        self.assertNotEqual(before, meter.source_revision_signature(forked["parent"]))

    def test_split_changes_the_native_revision_and_parent_signature(self):
        self.write_fork()
        lines = self.fork.read_text().splitlines(True)
        self.fork.write_text("".join(lines[:2]))
        os.utime(self.fork, (1, 1))
        native, merged = self.sources()
        self.assertEqual(set(merged), {"parent"})
        parent_before = meter.source_revision_signature(merged["parent"])
        native_before = native["parent"].revision

        self.fork.write_text("".join(lines))
        os.utime(self.fork, (2, 2))
        native, split = self.sources()

        self.assertNotEqual(parent_before, meter.source_revision_signature(split["parent"]))
        self.assertNotEqual(native_before, native["parent"].revision)
        fork_revision = native["fork"].revision
        self.assertEqual(self.adapter.current_revision(native["fork"]), fork_revision)

        self.parent.unlink()
        native, _orphaned = self.sources()
        self.assertNotEqual(fork_revision, native["fork"].revision)

    def test_fork_detail_tags_use_the_fork_work_identity(self):
        from token_meter import app as tm_app
        from token_meter.domain.work import work_identity

        self.write_fork()
        _native, legacy = self.sources()
        summary = self.adapter.summarize_legacy(legacy["fork"])
        public_source = {"id": "fork", "path": str(self.fork)}
        entry = {"work_type": "debug", "corrections": 0, "correction_labels": 0}

        class Service:
            def session_key(self, identity):
                return identity

            def snapshot(self):
                return {work_identity(summary): entry}

            def session_requests(self, identity, count):
                return []

        with mock.patch.object(tm_app, "work_insights_settings", return_value={
            "enabled": True, "areas": [],
        }), mock.patch.object(tm_app, "work_insights_service", return_value=Service()), \
                mock.patch.dict(tm_app._summary_cache, {
                    str(self.fork): {"signature": None, "row": summary},
                }):
            tags = tm_app.work_session_tags(public_source)

        self.assertIsNotNone(tags)

    def test_split_and_lost_parent_change_the_fork_cache_signature(self):
        self.write_fork()
        lines = self.parent.read_text().splitlines(True)
        self.parent.write_text("".join(lines[:2]))
        os.utime(self.parent, (1, 1))
        _native, merged = self.sources()
        self.assertEqual(set(merged), {"fork"})
        before_split = meter.source_revision_signature(merged["fork"])

        self.parent.write_text("".join(lines))
        os.utime(self.parent, (2, 2))
        _native, split = self.sources()
        after_split = meter.source_revision_signature(split["fork"])

        self.parent.unlink()
        native, orphaned = self.sources()
        after_loss = meter.source_revision_signature(orphaned["fork"])

        self.assertNotEqual(before_split, after_split)
        self.assertNotEqual(after_split, after_loss)
        self.assertEqual(native["fork"].locator.kind, "jsonl")
        self.assertEqual(
            self.adapter.load(native["fork"], DetailLevel.SUMMARY)
            .usage.input_tokens.value,
            50,
        )

    def test_fork_has_its_own_work_identity(self):
        from token_meter.domain.work import work_identity

        self.write_fork()
        _native, legacy = self.sources()
        summary = self.adapter.summarize_legacy(legacy["fork"])

        plain = lambda name, path: work_identity({"id": name, "path": str(path)})
        alone = self.projects / "-work" / "alone.jsonl"
        alone.write_text(self.line(assistant(
            "solo", claude_usage(input_tokens=1, output_tokens=1),
        )))
        _native, legacy = self.sources()
        fork_identity = work_identity(legacy["fork"])

        self.assertEqual(fork_identity, work_identity(summary))
        self.assertNotEqual(fork_identity, plain("fork", self.fork))
        self.assertNotEqual(work_identity(legacy["parent"]), plain("parent", self.parent))
        self.assertEqual(work_identity(legacy["alone"]), plain("alone", alone))

        self.parent.unlink()
        _native, orphaned = self.sources()
        # Its turns now include the history it used to skip: a fresh identity,
        # neither the fork's nor whatever the plain identity held while merged.
        self.assertNotEqual(work_identity(orphaned["fork"]), fork_identity)
        self.assertEqual(work_identity(orphaned["fork"]), plain("fork", self.fork))

    def test_fork_remains_deletable_as_its_own_trace(self):
        self.write_fork()
        native, _legacy = self.sources()

        plan = self.adapter.deletion_plan(native["fork"])

        self.assertEqual(plan.disposition, DeletionDisposition.TRASH)
        self.assertEqual(
            [(target.kind, target.value) for target in plan.targets],
            [("jsonl", str(self.fork))],
        )

    def test_fork_with_no_new_turns_still_merges_as_a_copy(self):
        self.write_fork()
        self.fork.write_text("".join(self.parent.read_text().splitlines(True)[:2]))

        native, _legacy = self.sources()

        self.assertEqual(len(native), 1)


class ClaudeDiscoveryCacheTests(unittest.TestCase):
    COUNT = 600

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.traces = []
        for index in range(self.COUNT):
            trace = self.projects / f"-work-project-{index % 50}" / f"session-{index}.jsonl"
            trace.parent.mkdir(parents=True, exist_ok=True)
            rows = [{"type": "user", "timestamp": "2026-08-11T00:00:00Z",
                     "cwd": "/work/project", "message": {"content": "prompt"}}]
            rows.extend(assistant(
                f"msg-{index}-{turn}", claude_usage(input_tokens=1, output_tokens=1),
            ) for turn in range(3))
            trace.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.traces.append(trace)
        self.adapter = ClaudeRuntimeAdapter(self.projects, [self.root / "Claude"])
        self.loads = []
        original = self.adapter.load_rows

        def counting_load_rows(paths):
            self.loads.append(tuple(paths))
            return original(paths)

        self.adapter.load_rows = counting_load_rows

    def tearDown(self):
        self.temp.cleanup()

    def discover(self):
        self.loads.clear()
        return self.adapter.discover_legacy(DiscoveryContext(home=str(self.root)))

    def test_unchanged_transcripts_are_not_reread_beyond_the_old_cache_limit(self):
        cold = self.discover()
        self.assertEqual(len(self.loads), self.COUNT)

        warm = self.discover()

        self.assertEqual(self.loads, [])
        self.assertEqual(
            [record["path"] for record in warm], [record["path"] for record in cold],
        )

    def test_only_a_changed_transcript_is_reread(self):
        self.discover()
        changed = self.traces[7]
        with changed.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(assistant(
                "msg-new", claude_usage(input_tokens=1, output_tokens=1),
            )) + "\n")

        self.discover()

        self.assertEqual(self.loads, [(str(changed),)])

    def test_deleted_transcripts_leave_both_caches(self):
        self.discover()
        for trace in self.traces:
            self.adapter.trace_activity(str(trace))
        self.assertEqual(len(self.adapter._activity_cache), self.COUNT)
        for trace in self.traces[:100]:
            trace.unlink()

        self.discover()

        live = {str(trace) for trace in self.traces[100:]}
        self.assertEqual(len(self.adapter._message_id_cache), self.COUNT - 100)
        self.assertEqual(set(self.adapter._activity_cache), live)


class ClaudeDurationProjectionTests(unittest.TestCase):
    def test_duration_counts_are_allowlisted_without_source_locator(self):
        measured = lambda value: EvidenceValue(value, EvidenceBasis.MEASURED)
        session = NormalizedSession(
            source=SessionSource(
                runtime_id="claude",
                client_id="claude_code",
                session_id="safe-id",
                display_label="Claude Code",
                project="/private/project",
                locator=SourceLocator("claude-jsonl-group", "/private/trace"),
                activity_mtime=1,
                revision=SourceRevision(("private-revision",)),
                model_ref=ModelRef("anthropic", "claude-opus-4-8"),
            ),
            started_at=None,
            ended_at=None,
            usage=UsageEvidence(
                input_tokens=measured(0),
                output_tokens=measured(0),
                cache_read_tokens=measured(0),
                cache_write_tokens=measured(15),
                cost_usd=EvidenceValue.unavailable(),
                cache_write_5m_tokens=measured(10),
                cache_write_1h_tokens=measured(5),
                cache_write_unspecified_tokens=measured(0),
            ),
            timing=TimingEvidence.unavailable(),
            tools=(),
            turns=(),
            pricing_basis=None,
            capabilities=frozenset(),
            warnings=(),
            detail=DetailLevel.SUMMARY,
        )

        bundle = projection_bundle(session, {})

        self.assertEqual(bundle["session"]["usage"]["cache_creation_5m_input_tokens"], 10)
        self.assertEqual(bundle["session"]["usage"]["cache_creation_1h_input_tokens"], 5)
        self.assertEqual(bundle["mcp"]["usage"]["cache_write_5m_tokens"], 10)
        self.assertEqual(bundle["mcp"]["usage"]["cache_write_1h_tokens"], 5)
        self.assertNotIn("/private", json.dumps(bundle))


class ClaudeContextWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.trace = self.projects / "-work" / "session.jsonl"
        self.trace.parent.mkdir(parents=True)
        self.adapter = ClaudeRuntimeAdapter(self.projects)
        self.adapter.compatibility = meter._claude_compatibility()

    def tearDown(self):
        self.temp.cleanup()

    def executions_for(self, model):
        message = assistant("m1", claude_usage(
            input_tokens=100_000, cache_read=50_000, output_tokens=1,
        ))
        message["message"]["model"] = model
        self.trace.write_text(json.dumps(message) + "\n")
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]
        state = self.adapter.recompute_legacy(source)
        return state["executions"][0], state["series"][0]

    def test_documented_claude_model_reports_context_percentage(self):
        execution, chart_row = self.executions_for("claude-opus-5-5")

        self.assertEqual(execution["context_window"], 1_000_000)
        self.assertAlmostEqual(execution["context_pct"], 0.15)
        self.assertAlmostEqual(chart_row["context_pct"], 0.15)

    def test_undocumented_claude_model_keeps_context_unavailable(self):
        execution, chart_row = self.executions_for("claude-opus-4-8")

        self.assertIsNone(execution["context_window"])
        self.assertIsNone(execution["context_pct"])
        self.assertIsNone(chart_row["context_pct"])


if __name__ == "__main__":
    unittest.main()
