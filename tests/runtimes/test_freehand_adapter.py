import json
import os
import shutil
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
)
from token_meter.runtimes.freehand import (
    FreehandRuntimeAdapter,
    billing_channel,
    configured_capabilities,
    default_sessions_root,
    model_ref_for,
    normalize_model,
)
from tests.runtime_projection_privacy import assert_runtime_trace_privacy


FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "freehand"
PRIVATE = (
    "PRIVATE_USER_PROMPT", "PRIVATE_REASONING", "PRIVATE_ASSISTANT_REPLY",
    "PRIVATE_COMMAND", "PRIVATE_DESCRIPTION", "PRIVATE_TOOL_OUTPUT",
    "PRIVATE_GATEWAY", "PRIVATE_KEY_ENV",
)


class FreehandRuntimeAdapterTests(unittest.TestCase):
    def install_fixture(self, root, name="session-a"):
        target = root / "sessions" / name
        shutil.copytree(FIXTURE_ROOT / "session-a", target)
        return target

    def adapter(self, root, compatibility=None):
        return FreehandRuntimeAdapter(
            root / "sessions",
            project_resolver=lambda value: value.replace("/fixture", "~"),
            compatibility=compatibility if compatibility is not None else meter._freehand_compatibility(),
        )

    def assert_private_free(self, value):
        encoded = json.dumps(value, default=repr) if not isinstance(value, str) else value
        for private in PRIVATE:
            self.assertNotIn(private, encoded)

    def test_model_ids_and_channels_normalize_without_private_text(self):
        self.assertEqual(normalize_model("us.anthropic.claude-opus-5-5"), "claude-opus-5-5")
        self.assertEqual(normalize_model("anthropic/claude-sonnet-4.5"), "claude-sonnet-4-5")
        self.assertEqual(
            normalize_model("anthropic.claude-haiku-4-5-20251001-v1:0"),
            "claude-haiku-4-5-20251001",
        )
        self.assertEqual(normalize_model("gpt-5.1-codex"), "gpt-5.1-codex")
        self.assertEqual(normalize_model("https://host/model"), "model")
        self.assertEqual(normalize_model("sk-secret"), "unknown-model")
        self.assertEqual(normalize_model(""), "unknown-model")
        self.assertEqual(model_ref_for("gpt-5.1").provider_id, "openai")
        self.assertEqual(model_ref_for("mystery").provider_id, "unknown-model-provider")
        self.assertEqual(billing_channel("anthropic", "us.anthropic.claude-opus-5-5"), "bedrock")
        self.assertEqual(billing_channel("anthropic", "claude-opus-5-5"), "direct")
        self.assertEqual(billing_channel("openrouter", "anthropic/claude-opus-5-5"), "other")

    def test_sessions_root_honors_freehand_home(self):
        self.assertEqual(
            default_sessions_root({"FREEHAND_HOME": "/tmp/fh-home"}),
            os.path.abspath("/tmp/fh-home/sessions"),
        )
        self.assertTrue(default_sessions_root({}).endswith(os.path.join(".freehand", "sessions")))

    def test_discovers_session_with_runtime_and_model_provider_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_fixture(root)
            adapter = self.adapter(root)
            sources = adapter.discover(DiscoveryContext(str(root)))
            legacy = adapter.discover_legacy(DiscoveryContext(str(root)))

        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source.runtime_id, "freehand")
        self.assertEqual(source.session_id, "20261201-090000-a1b2c3")
        self.assertEqual(source.project, "~/projects/demo")
        self.assertEqual(source.model_ref.provider_id, "anthropic")
        self.assertEqual(source.model_ref.model_id, "claude-opus-5-5")
        self.assertNotEqual(source.runtime_id, source.model_ref.provider_id)
        self.assertEqual(legacy[0]["billing_channel"], "bedrock")
        self.assertEqual(legacy[0]["title"], "Fixture demo session")
        self.assert_private_free(legacy)

    def test_title_is_freehands_own_bounded_name_with_a_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            adapter = self.adapter(root)
            first = adapter.discover_legacy(DiscoveryContext(str(root)))[0]["title"]
            metadata = json.loads((target / "session.json").read_text())
            metadata["title"] = "Renamed\n\tby  the person " + "x" * 200
            (target / "session.json").write_text(json.dumps(metadata))
            renamed = adapter.discover_legacy(DiscoveryContext(str(root)))[0]["title"]
            metadata.pop("title")
            (target / "session.json").write_text(json.dumps(metadata))
            untitled = adapter.discover_legacy(DiscoveryContext(str(root)))[0]["title"]

        self.assertEqual(first, "Fixture demo session")
        self.assertTrue(renamed.startswith("Renamed by the person x"))
        self.assertLessEqual(len(renamed), 90)
        self.assertTrue(renamed.endswith("…"))
        self.assertEqual(untitled, "Freehand session")

    def test_session_without_safe_identity_falls_back_to_folder_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root, "20261202-101010-ffffff")
            (target / "session.json").write_text(json.dumps({"id": "../../escape"}))
            sources = self.adapter(root).discover(DiscoveryContext(str(root)))

        self.assertEqual(sources[0].session_id, "20261202-101010-ffffff")
        self.assertIsNone(sources[0].project)

    def test_revision_changes_when_the_journal_grows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            adapter = self.adapter(root)
            source = adapter.discover(DiscoveryContext(str(root)))[0]
            before = adapter.current_revision(source)
            with open(target / "log" / "journal.jsonl", "a") as handle:
                handle.write(json.dumps({"ts": 1796112200.0, "turn": 3, "kind": "user"}) + "\n")
            after = adapter.current_revision(source)

        self.assertNotEqual(before, after)

    def test_normalized_load_is_measured_bounded_and_content_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_fixture(root)
            adapter = self.adapter(root)
            source = adapter.discover(DiscoveryContext(str(root)))[0]
            session = adapter.load(source, DetailLevel.FULL)

        usage = session.usage
        self.assertEqual(usage.input_tokens.basis, EvidenceBasis.MEASURED)
        # Freehand input includes cache reads and writes; fresh input excludes both.
        self.assertEqual(usage.input_tokens.value, (1000 - 900) + (1500 - 900 - 500) + 200)
        self.assertEqual(usage.cache_read_tokens.value, 900)
        self.assertEqual(usage.cache_write_tokens.value, 1400)
        self.assertEqual(usage.output_tokens.value, 150)
        self.assertEqual(usage.cost_usd.basis, EvidenceBasis.ESTIMATED)
        self.assertGreater(usage.cost_usd.value, 0)
        self.assertEqual(
            [(tool.name, tool.category, tool.status) for tool in session.tools],
            [("bash", "shell", "success"), ("bash", "shell", "error")],
        )
        self.assertEqual(len(session.turns), 3)
        self.assertEqual(session.timing.active_seconds.basis, EvidenceBasis.MEASURED)
        self.assertFalse(session.warnings)
        self.assert_private_free(repr(session))

    def test_catalog_prices_claude_calls_as_five_minute_cache_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_fixture(root)
            adapter = self.adapter(root)
            source = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
            state = adapter.recompute_legacy(source)

        first = state["executions"][0]
        expected = meter.cost_of({
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 900,
            "cache_creation": {"ephemeral_5m_input_tokens": 900, "ephemeral_1h_input_tokens": 0},
            "server_tool_use": {},
        }, "claude-opus-5-5", "claude", at=1796112004.0, channel="bedrock")
        self.assertAlmostEqual(first["cost"], sum(expected.values()))
        self.assertEqual(first["cost_basis"], "catalog")
        self.assertEqual(first["tokens"]["cache_write"], 900)
        self.assertEqual(first["context_window"], 1000000)
        # Context share is a 0-1 fraction, as in the Claude and Codex adapters.
        self.assertAlmostEqual(first["context_pct"], 1000 / 1000000)
        # An unpriced model keeps Freehand's own recorded estimate, labeled as such.
        third = state["executions"][2]
        self.assertEqual(third["cost_basis"], "freehand_recorded")
        self.assertAlmostEqual(third["cost"], 0.005)
        self.assertTrue(state["availability"]["cost"])
        self.assertFalse(state["token_estimate"])

    def install_direct_fixture(self, root):
        """The fixture session, billed straight through Anthropic with plain model ids."""
        target = self.install_fixture(root)
        for name in ("config.json", "log/journal.jsonl"):
            path = target / name
            path.write_text(path.read_text().replace("us.anthropic.claude-opus-5-5", "claude-opus-5-5"))
        return target

    def priced_through_adapter(self, root, settings, rules):
        settings.write_text(json.dumps({"cost_discounts": {"version": 1, "rules": rules}}))
        meter._reset_cost_discount_cache()
        adapter = self.adapter(root)
        native = adapter.load(adapter.discover(DiscoveryContext(str(root)))[0], DetailLevel.SUMMARY)
        legacy = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
        state = adapter.recompute_legacy(legacy)
        return native.usage.cost_usd.value, state["executions"][0]["cost"], legacy["billing_channel"]

    def test_plain_model_ids_bill_through_the_configured_direct_channel(self):
        rule = {"id": "d_direct10", "price_list": "anthropic", "channel": "direct",
                "percent": 10, "start": None, "end": None}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_direct_fixture(root)
            settings = root / "settings.json"
            meter._reset_cost_discount_cache()
            self.addCleanup(meter._reset_cost_discount_cache)
            with mock.patch.object(meter, "TOKEN_METER_SETTINGS", str(settings)):
                list_native, list_call, channel = self.priced_through_adapter(root, settings, [])
                native, call, _ = self.priced_through_adapter(root, settings, [rule])

        self.assertEqual(channel, "direct")
        self.assertGreater(list_call, 0)
        self.assertAlmostEqual(call, list_call * 0.9)
        # The unpriced mystery-model call keeps its recorded cost undiscounted.
        self.assertAlmostEqual(list_native - native, (list_native - 0.005) * 0.1)

    def test_unpriced_call_without_recorded_cost_is_unavailable_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            (target / "log" / "journal.jsonl").write_text(json.dumps({
                "ts": 1796112105.0, "turn": 1, "kind": "model_call", "model": "mystery-model-1",
                "input_tokens": 200, "cached_tokens": 0, "cache_write_tokens": 0,
                "output_tokens": 20, "reasoning_tokens": 0, "cost_usd": None, "latency_s": 2.0,
            }) + "\n")
            adapter = self.adapter(root)
            native = adapter.discover(DiscoveryContext(str(root)))[0]
            session = adapter.load(native, DetailLevel.SUMMARY)
            legacy = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
            row = adapter.summarize_legacy(legacy)

        self.assertEqual(session.usage.cost_usd.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(session.usage.output_tokens.value, 20)
        self.assertFalse(row["availability"]["cost"])

    def test_recorded_zero_cost_is_a_real_zero(self):
        # Freehand writes null, not 0, when it cannot price a call; 0 comes from real pricing.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            (target / "log" / "journal.jsonl").write_text(json.dumps({
                "ts": 1796112105.0, "turn": 1, "kind": "model_call", "model": "local-model-1",
                "input_tokens": 200, "cached_tokens": 0, "cache_write_tokens": 0,
                "output_tokens": 20, "reasoning_tokens": 0, "cost_usd": 0.0, "latency_s": 2.0,
            }) + "\n")
            adapter = self.adapter(root)
            session = adapter.load(adapter.discover(DiscoveryContext(str(root)))[0], DetailLevel.SUMMARY)
            row = adapter.summarize_legacy(adapter.discover_legacy(DiscoveryContext(str(root)))[0])

        self.assertEqual(session.usage.cost_usd.basis, EvidenceBasis.ESTIMATED)
        self.assertEqual(session.usage.cost_usd.value, 0)
        self.assertTrue(row["availability"]["cost"])

    def test_corrupt_partial_journal_fails_bounded_without_measured_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            (target / "log" / "journal.jsonl").write_text(
                '{broken\n[]\n{"kind": "user", "ts": 1796112000, "text": "PRIVATE_USER_PROMPT"}\n'
            )
            adapter = self.adapter(root)
            source = adapter.discover(DiscoveryContext(str(root)))[0]
            session = adapter.load(source, DetailLevel.SUMMARY)
            legacy = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
            state = adapter.recompute_legacy(legacy)

        self.assertEqual(session.usage.input_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(session.usage.output_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(session.usage.cost_usd.basis, EvidenceBasis.UNAVAILABLE)
        codes = {warning.code for warning in session.warnings}
        self.assertIn("corrupt_rows", codes)
        self.assertIn("usage_unavailable", codes)
        self.assertIsNone(state)

    def test_deeply_nested_json_is_corrupt_input_not_a_crash(self):
        nested = "[" * 200_000 + "]" * 200_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            (target / "session.json").write_text(nested)
            journal = target / "log" / "journal.jsonl"
            journal.write_text(nested + "\n" + journal.read_text())
            adapter = self.adapter(root)
            native = adapter.discover(DiscoveryContext(str(root)))
            legacy = adapter.discover_legacy(DiscoveryContext(str(root)))
            session = adapter.load(native[0], DetailLevel.SUMMARY)
            row = adapter.summarize_legacy(legacy[0])

        self.assertEqual(len(native), 1)
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["title"], "Freehand session")
        self.assertIn("corrupt_rows", {warning.code for warning in session.warnings})
        self.assertEqual(session.usage.output_tokens.value, 50 + 80 + 20)
        self.assertEqual(row["tokens"], 1000 + 50 + 1500 + 80 + 200 + 20)

    def assert_totals_unavailable(self, root, warning):
        adapter = self.adapter(root)
        native = adapter.load(adapter.discover(DiscoveryContext(str(root)))[0], DetailLevel.SUMMARY)
        legacy = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
        state = adapter.recompute_legacy(legacy)
        row = adapter.summarize_legacy(legacy)

        self.assertIn(warning, {item.code for item in native.warnings})
        for value in (native.usage.input_tokens, native.usage.output_tokens, native.usage.cost_usd):
            self.assertEqual(value.basis, EvidenceBasis.UNAVAILABLE)
        for key in ("cost", "tokens", "input_tokens", "output_tokens", "cache"):
            self.assertFalse(row["availability"][key], key)
            self.assertFalse(state["availability"][key], key)
        self.assertEqual((row["cost"], row["tokens"]), (0, 0))
        self.assertEqual(row["model_stats"], [])
        self.assertEqual(row["_wait_samples"], [])
        self.assertEqual(state["total_cost"], 0)
        # Bounded detail stays visible for the calls that were read.
        self.assertTrue(state["executions"])

    def test_history_beyond_the_call_limit_publishes_no_partial_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_fixture(root)
            with mock.patch("token_meter.runtimes.freehand.MAX_EXECUTIONS", 2):
                self.assert_totals_unavailable(root, "history_truncated")

    def test_call_without_token_counts_makes_totals_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            journal = target / "log" / "journal.jsonl"
            with journal.open("a") as handle:
                handle.write(json.dumps({
                    "ts": 1796112200.0, "turn": 3, "kind": "model_call",
                    "model": "claude-opus-5-5", "cost_usd": None,
                }) + "\n")
            self.assert_totals_unavailable(root, "unmeasured_calls")

    def test_mcp_trace_views_are_structural_and_content_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_fixture(root)
            adapter = self.adapter(root)
            source = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
            state = adapter.load(source, DetailLevel.FULL)

            assert_runtime_trace_privacy(
                self, source, state, runtime="freehand",
                model="claude-opus-5-5", tool="bash",
                native_types=("user", "tool_call", "assistant"),
                forbidden=PRIVATE + (str(root),),
            )

    def test_legacy_state_and_summary_use_the_registered_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_fixture(root)
            meter._freehand_native_adapters.clear()
            try:
                with mock.patch.object(meter, "FREEHAND_SESSIONS", str(root / "sessions")):
                    source = meter.freehand_session_sources()[0]
                    state = meter.recompute(source)
                    summary = meter.session_summary(source)
            finally:
                meter._freehand_native_adapters.clear()

        self.assertEqual(state["provider"], "freehand")
        self.assertEqual(state["primary_model"], "claude-opus-5-5")
        # Cache reads are measured, but savings are unavailable rather than a false zero.
        self.assertEqual(state["cache"]["read"], 900)
        self.assertFalse(state["cache"]["savings_available"])
        self.assertIsNone(state["cache"]["saved"])
        self.assertEqual(summary["provider"], "freehand")
        self.assertEqual(summary["tokens"], 1000 + 50 + 1500 + 80 + 200 + 20)
        self.assertEqual(summary["turns"], 3)
        self.assertTrue(summary["availability"]["cost"])
        self.assertTrue(summary["availability"]["cache"])
        self.assertEqual(summary["context"]["window"], 1000000)
        self.assertAlmostEqual(summary["context"]["latest_pct"], 200 / 1000000)
        stats = {item["model"]: item for item in summary["model_stats"]}
        self.assertEqual(stats["claude-opus-5-5"]["cache_write_tokens"], 1400)
        self.assertEqual(stats["claude-opus-5-5"]["cache_read_tokens"], 900)
        self.assertIn("mystery-model-1", stats)
        # Measured request latency reaches Models and Daily wait time.
        self.assertEqual([sample["duration_s"] for sample in summary["_wait_samples"]], [4.0, 3.5, 2.0])
        self.assertEqual({sample["model"] for sample in summary["_wait_samples"]},
                         {"claude-opus-5-5", "mystery-model-1"})
        self.assertTrue(all(sample["day"] for sample in summary["_wait_samples"]))
        # The latest request's model has no documented cache window.
        self.assertIsNone(summary["_cache_window"])
        self.assert_private_free({"state": state, "summary": summary})

    def test_claude_session_reports_its_recorded_five_minute_cache_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            journal = target / "log" / "journal.jsonl"
            journal.write_text("".join(journal.read_text().splitlines(True)[:8]))
            meter._freehand_native_adapters.clear()
            try:
                with mock.patch.object(meter, "FREEHAND_SESSIONS", str(root / "sessions")):
                    summary = meter.session_summary(meter.freehand_session_sources()[0])
            finally:
                meter._freehand_native_adapters.clear()

        window = summary["_cache_window"]
        self.assertTrue(window["cache_reported"])
        self.assertEqual(window["window_s"], 300)
        self.assertGreater(window["prefix_tokens"], 0)

    def write_capability_journal(self, target):
        rows = [
            {"ts": 1796112000.0, "turn": 0, "kind": "user", "text": "PRIVATE_USER_PROMPT"},
            {"ts": 1796112004.0, "turn": 1, "kind": "model_call", "model": "claude-opus-5-5",
             "request_model": "us.anthropic.claude-opus-5-5", "input_tokens": 1000,
             "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 50,
             "reasoning_tokens": 0, "cost_usd": 0.01, "latency_s": 2.0},
            # Freehand stores tool arguments as a JSON string.
            {"ts": 1796112005.0, "turn": 1, "kind": "tool_call", "tool": "bash", "args": json.dumps({
                "command": "cat ~/.freehand/skills/demo-skill/SKILL.md && echo PRIVATE_COMMAND",
                "description": "PRIVATE_DESCRIPTION"})},
            {"ts": 1796112006.0, "turn": 1, "kind": "tool_result", "tool": "bash", "chars": 80,
             "duration_s": 0.2, "exit_code": 0, "output": "PRIVATE_TOOL_OUTPUT"},
            {"ts": 1796112007.0, "turn": 1, "kind": "tool_call", "tool": "bash", "args": json.dumps({
                "command": "freehand mcp call github get_pr '{\"PRIVATE_MCP_ARG\": 1}'"})},
            {"ts": 1796112008.0, "turn": 1, "kind": "tool_result", "tool": "bash", "chars": 400,
             "duration_s": 1.0, "exit_code": 0, "output": "PRIVATE_TOOL_OUTPUT"},
            # A heredoc writes text; a SKILL.md path inside it is not a skill load.
            {"ts": 1796112008.5, "turn": 1, "kind": "tool_call", "tool": "bash", "args": json.dumps({
                "command": "cat > notes.md <<'EOF'\nsee ~/.freehand/skills/other-skill/SKILL.md\nEOF"})},
            {"ts": 1796112008.7, "turn": 1, "kind": "tool_result", "tool": "bash", "chars": 0,
             "duration_s": 0.1, "exit_code": 0, "output": ""},
            # Listing a server's tools is discovery, not use.
            {"ts": 1796112009.0, "turn": 1, "kind": "tool_call", "tool": "bash", "args": json.dumps({
                "command": "freehand mcp tools atlassian"})},
            {"ts": 1796112009.5, "turn": 1, "kind": "tool_result", "tool": "bash", "chars": 40,
             "duration_s": 0.1, "exit_code": 0, "output": "PRIVATE_TOOL_OUTPUT"},
        ]
        (target / "log" / "journal.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    @staticmethod
    def configure_mcp_servers(root, *names):
        (root / "config.json").write_text(json.dumps({"mcp_servers": {
            name: {"command": "PRIVATE_COMMAND"} for name in names
        }}))

    def test_mcp_calls_and_skill_loads_are_recognized_by_name_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            self.configure_mcp_servers(root, "github")
            self.write_capability_journal(target)
            adapter = self.adapter(root)
            legacy = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
            state = adapter.recompute_legacy(legacy)
            row = adapter.summarize_legacy(legacy)
            native = adapter.load(adapter.discover(DiscoveryContext(str(root)))[0], DetailLevel.FULL)

        tools = state["executions"][0]["tools"]
        self.assertEqual([(tool["name"], tool["kind"], tool["namespace"]) for tool in tools], [
            ("bash", "tool", "shell"), ("mcp__github__get_pr", "mcp", "github"),
            ("bash", "tool", "shell"), ("bash", "tool", "shell"),
        ])
        self.assertEqual(tools[2]["skills"], [])
        self.assertEqual(tools[0]["skills"], ["demo-skill"])
        self.assertEqual(tools[1]["output_tokens"], 100)
        self.assertEqual(native.tools[1].category, "mcp")
        self.assertEqual(state["tools"]["skills"], [{"name": "demo-skill", "activations": 1}])
        evidence = row["_tool_evidence"]
        self.assertEqual([item["name"] for item in evidence["skills"]], ["demo-skill"])
        capabilities = meter._domain_session_capabilities(evidence)
        self.assertEqual(capabilities["skills"]["used"], 1)
        self.assertEqual(capabilities["mcp_servers"]["used"], 1)
        self.assert_private_free({"state": state, "row": row, "native": repr(native)})
        self.assertNotIn("PRIVATE_MCP_ARG", json.dumps({"state": state, "row": row}, default=repr))

    def test_mcp_call_counts_only_for_a_configured_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            self.configure_mcp_servers(root, "github")
            commands = ["freehand mcp call srv sk_live_PRIVATE", "freehand mcp call github get_pr"]
            rows = [{"ts": 1796112004.0, "turn": 1, "kind": "model_call", "model": "claude-opus-5-5",
                     "input_tokens": 10, "output_tokens": 5}]
            rows += [{"ts": 1796112005.0, "turn": 1, "kind": "tool_call", "tool": "bash",
                      "args": json.dumps({"command": command})} for command in commands]
            (target / "log" / "journal.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
            adapter = self.adapter(root)
            legacy = adapter.discover_legacy(DiscoveryContext(str(root)))[0]
            before = adapter.current_revision(legacy)
            names = [tool["name"] for tool in adapter.recompute_legacy(legacy)["executions"][0]["tools"]]
            row = adapter.summarize_legacy(legacy)
            self.configure_mcp_servers(root, "github", "srv")
            os.utime(root / "config.json", ns=(1, 1))
            after = adapter.current_revision(legacy)
            refreshed = [tool["name"] for tool in adapter.recompute_legacy(legacy)["executions"][0]["tools"]]

        self.assertEqual(names, ["bash", "mcp__github__get_pr"])
        self.assertNotIn("sk_live_PRIVATE", json.dumps(row, default=repr))
        # Configuring the server is a new revision, and its calls then count.
        self.assertNotEqual(before, after)
        self.assertEqual(refreshed, ["mcp__srv__sk_live_PRIVATE", "mcp__github__get_pr"])

    def test_tool_limit_spans_the_whole_session(self):
        from token_meter.runtimes.freehand import _executions
        call = {"kind": "model_call", "ts": 1.0, "turn": 1, "model": "m", "request_model": "",
                "input_tokens": 1, "cached_tokens": 0, "cache_write_tokens": 0,
                "output_tokens": 1, "reasoning_tokens": 0, "cost_usd": None,
                "latency_s": 0, "compaction": False}
        tool = {"kind": "tool_call", "ts": 1.0, "turn": 1, "tool": "bash", "mcp": None, "skills": []}
        with mock.patch("token_meter.runtimes.freehand.MAX_TOOLS", 3):
            executions, truncated = _executions([call, tool, tool, call, tool, tool])
        self.assertEqual([len(item["tools"]) for item in executions], [2, 1])
        self.assertFalse(truncated)

    def test_mcp_recognition_stays_correct_on_separator_dense_commands(self):
        from token_meter.runtimes.freehand import MAX_COMMAND_CHARS, _mcp_call
        dense = (";freehand" * 2000)[:MAX_COMMAND_CHARS - 40]
        self.assertIsNone(_mcp_call(dense))
        self.assertEqual(_mcp_call(dense + ";freehand mcp call github get_pr"), ("github", "get_pr"))
        self.assertIsNone(_mcp_call("|A=" * 5000))

    def test_only_an_invoked_mcp_call_counts(self):
        from token_meter.runtimes.freehand import _mcp_call
        self.assertEqual(_mcp_call("freehand mcp call github get_pr '{}'"), ("github", "get_pr"))
        self.assertEqual(_mcp_call("cd x && freehand mcp call jira search"), ("jira", "search"))
        self.assertEqual(_mcp_call("R=$(~/.local/bin/freehand mcp call miro boards)"), ("miro", "boards"))
        self.assertEqual(_mcp_call("FOO=1 freehand mcp call a b | jq ."), ("a", "b"))
        self.assertIsNone(_mcp_call('python3 - <<EOF\nx = "freehand mcp call github get_pr"\nEOF'))
        self.assertIsNone(_mcp_call("grep 'freehand mcp call' notes.txt"))
        self.assertIsNone(_mcp_call("freehand mcp tools github"))
        self.assertIsNone(_mcp_call(
            "python3 - <<'EOF'\nrun('cd x && freehand mcp call jira search')\nEOF"
        ))
        self.assertEqual(_mcp_call(
            "cat > f <<EOF\nfreehand mcp call x y\nEOF\nfreehand mcp call github get_pr"
        ), ("github", "get_pr"))

    def test_configured_capabilities_name_skills_and_mcp_servers_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            project = Path(tmp) / "project"
            for skill_dir in (home / "skills" / "mine", project / ".agents" / "skills" / "repo-skill",
                              project / ".freehand" / "skills" / "local-skill"):
                skill_dir.mkdir(parents=True)
                (skill_dir / "SKILL.md").write_text("---\nname: x\n---\nPRIVATE_SKILL_BODY\n")
            (home / "config.json").write_text(json.dumps({"mcp_servers": {
                "github": {"command": "npx", "env": {"TOKEN": "PRIVATE_TOKEN"}},
                "../bad": {"command": "x"}, "not-a-server": "PRIVATE_VALUE",
            }}))
            skills, servers = configured_capabilities(home, str(project))
            home_only, _ = configured_capabilities(home, "")

        self.assertEqual(skills, {"mine", "repo-skill", "local-skill"})
        self.assertEqual(home_only, {"mine"})
        self.assertEqual(servers, {"github"})

    def test_live_summary_reports_freehand_capabilities(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.install_fixture(root)
            self.write_capability_journal(target)
            (root / "skills" / "demo-skill").mkdir(parents=True)
            (root / "skills" / "demo-skill" / "SKILL.md").write_text("x")
            (root / "config.json").write_text(json.dumps({"mcp_servers": {
                "github": {"command": "x"}, "atlassian": {"command": "y"}}}))
            meter._freehand_native_adapters.clear()
            meter._configured_capability_cache.clear()
            try:
                with mock.patch.object(meter, "FREEHAND_SESSIONS", str(root / "sessions")):
                    summary = meter.session_summary(meter.freehand_session_sources()[0])
            finally:
                meter._freehand_native_adapters.clear()
                meter._configured_capability_cache.clear()

        self.assertEqual(summary["capabilities"]["skills"],
                         {"loaded": 1, "used": 1, "basis": "configured"})
        self.assertEqual(summary["capabilities"]["mcp_servers"],
                         {"loaded": 2, "used": 1, "basis": "configured"})

    def test_freehand_sessions_are_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.install_fixture(root)
            adapter = self.adapter(root)
            source = adapter.discover(DiscoveryContext(str(root)))[0]
            plan = adapter.deletion_plan(source)

        self.assertEqual(plan.disposition, DeletionDisposition.DENY)
        self.assertIn("freehand", meter.session_action_capability()["read_only_providers"])
        self.assertIn("freehand", meter.BUDGET_PROVIDERS)


if __name__ == "__main__":
    unittest.main()
