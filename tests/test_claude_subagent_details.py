import json
import tempfile
import unittest
from pathlib import Path

import meter
from token_meter.contracts import DiscoveryContext
from token_meter.runtimes.claude import ClaudeRuntimeAdapter
from token_meter.runtimes.claude_subagent_text import subagent_display_title, subagent_task_texts
from tests.test_claude_cost_correctness import assistant, claude_usage


class ClaudeSubagentDetailTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
