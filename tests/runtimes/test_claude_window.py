import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from token_meter.runtimes import claude_context, claude_window
from token_meter.runtimes.claude_window import ClaudeWindowSettings


def _catalog(fetched_at, windows):
    return {"version": 1, "fetchedAt": fetched_at, "catalog": {"config": {"models": [
        {"id": model_id, "runtime": {"max_input_tokens": window}} for model_id, window in windows.items()
    ]}}}


class ClaudeWindowSettingsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.cache = self.home / ".claude" / "cache" / "model-catalog"
        self.cache.mkdir(parents=True)
        self.managed = self.home / "managed-settings.json"

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, path, data):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(data if isinstance(data, str) else json.dumps(data))

    def settings_env(self, env, managed=None):
        self.write(self.home / ".claude" / "settings.json", {"env": env, "apiKeyHelper": "secret-helper"})
        if managed is not None:
            self.write(self.managed, {"env": managed})

    def windows(self, *models, client=None):
        settings = ClaudeWindowSettings(home=str(self.home), managed_path=str(self.managed), ttl_s=0)
        return [settings.window(model, client) for model in models]

    def test_each_surface_uses_its_own_newest_catalog_before_the_built_in_table(self):
        self.write(self.cache / "org-a-cc.json", _catalog(100, {"claude-opus-4-8": 1_000_000, "claude-new-7": 300_000}))
        self.write(self.cache / "org-b-cc.json", _catalog(200, {"claude-opus-4-8": 400_000}))
        self.write(self.cache / "org-a-cc.headless-failed.json", _catalog(999, {"claude-opus-4-8": 1}))
        self.write(self.cache / "org-a-ccd.json", _catalog(150, {"us.anthropic.claude-opus-4-8-v1:0": 500_000}))
        self.assertEqual(self.windows("claude-opus-4-8", "claude-new-7", "claude-sonnet-5"), [400_000, None, 1_000_000])
        self.assertEqual(self.windows("claude-opus-4-8-20260101", client="claude_desktop"), [500_000])

    def test_disabling_1m_context_caps_every_model_at_200k(self):
        self.settings_env({"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1"})
        self.assertEqual(
            self.windows("claude-opus-5-5", "claude-opus-5-5[1m]", "claude-haiku-4-5", "claude-unknown-9", "gateway-coder"),
            [200_000, 200_000, 200_000, 200_000, 200_000],
        )
        self.settings_env({"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1", "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "128000"})
        self.assertEqual(self.windows("gateway-coder", "claude-unknown-9", "claude-sonnet-4-5"),
                         [128_000, None, 200_000])

    def test_extendable_models_stay_at_200k_unless_the_session_runs_1m(self):
        self.write(self.cache / "org-a-cc.json", _catalog(1, {"claude-opus-4-6": 1_000_000, "claude-sonnet-4-6": 1_000_000}))
        self.assertEqual(self.windows("claude-opus-4-6", "claude-sonnet-4-6-20260101", "claude-sonnet-4-6[1m]"),
                         [200_000, 200_000, 1_000_000])
        settings = ClaudeWindowSettings(home=str(self.home), managed_path=str(self.managed), ttl_s=0)
        self.assertEqual(settings.window("claude-opus-4-6", requested_1m=True), 1_000_000)
        self.assertEqual(settings.window("claude-opus-4-6", observed_tokens=200_000), 200_000)
        self.assertEqual(settings.window("claude-opus-4-6", observed_tokens=200_001), 1_000_000)
        self.assertEqual(settings.window("claude-opus-5-5", observed_tokens=2_000_000), 1_000_000)

    def test_max_context_tokens_replaces_the_window_only_with_compaction_off(self):
        self.settings_env({"CLAUDE_CODE_MAX_CONTEXT_TOKENS": "300000"})
        # Claude Code applies it to unrecognized (gateway) models, never to models it knows.
        self.assertEqual(self.windows("claude-opus-5-5", "gateway-coder", "claude-sonnet-4-5-20250929", "claude-unknown-9"),
                         [1_000_000, 300_000, 200_000, None])
        self.settings_env({"CLAUDE_CODE_MAX_CONTEXT_TOKENS": "300000", "DISABLE_COMPACT": "true"})
        self.assertEqual(self.windows("claude-opus-5-5", "claude-haiku-4-5"), [300_000, 300_000])

    def test_managed_settings_win_and_bad_values_are_ignored(self):
        self.settings_env({"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1", "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "lots"},
                          managed={"CLAUDE_CODE_DISABLE_1M_CONTEXT": "0"})
        self.assertEqual(self.windows("claude-opus-5-5", "claude-unknown-9"), [1_000_000, None])

    def test_unknown_and_1m_models_without_settings(self):
        self.assertEqual(self.windows("claude-unknown-9", "claude-unknown-9[1m]", "claude-opus-5-5[2m]", "", None),
                         [None, 1_000_000, 1_000_000, None, None])

    def test_fingerprint_changes_with_the_window_inputs(self):
        settings = ClaudeWindowSettings(home=str(self.home), managed_path=str(self.managed), ttl_s=0)
        before = settings.fingerprint()
        self.assertEqual(before, settings.fingerprint())
        self.settings_env({"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1"})
        self.assertNotEqual(before, settings.fingerprint())

    def test_unreadable_files_fall_back_to_the_built_in_table(self):
        self.write(self.home / ".claude" / "settings.json", "{not json")
        self.write(self.cache / "org-a-cc.json", "[1, 2]")
        self.write(self.cache / "org-b-cc.json", {"fetchedAt": 5, "catalog": {"config": {"models": [
            "bad", {"id": "claude-opus-5-5", "runtime": {"max_input_tokens": True}},
            {"id": "claude-opus-5-5", "runtime": {"max_input_tokens": -1}}]}}})
        self.assertEqual(self.windows("claude-opus-5-5", "claude-haiku-4-5"), [1_000_000, 200_000])

    def test_hostile_files_are_skipped_without_raising(self):
        self.write(self.home / ".claude" / "settings.json", "[" * 200_000)
        self.write(self.cache / "org-a-cc.json", "{" + " " * (claude_window.MAX_SETTINGS_FILE_BYTES + 1) + "}")
        (self.cache / "org-b-cc.json").mkdir()
        os.symlink(self.cache / "org-a-cc.json", self.cache / "org-c-cc.json")
        self.write(self.managed, {"env": {"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1"}})
        self.assertEqual(self.windows("claude-opus-5-5"), [200_000])

    def test_snapshot_keeps_only_window_inputs_and_rereads_after_its_ttl(self):
        self.settings_env({"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1", "ANTHROPIC_API_KEY": "sk-secret"})
        settings = ClaudeWindowSettings(home=str(self.home), managed_path=str(self.managed), ttl_s=3600)
        snapshot = settings.snapshot()
        self.assertNotIn("sk-secret", json.dumps(snapshot))
        self.assertNotIn("secret-helper", json.dumps(snapshot))
        self.assertEqual(set(snapshot), {"disable_1m", "disable_compact", "max_context", "catalogs"})
        self.settings_env({})
        self.assertEqual(settings.window("claude-opus-5-5"), 200_000)
        settings.ttl_s = 0
        self.assertEqual(settings.window("claude-opus-5-5"), 1_000_000)

    def test_main_thread_context_divides_by_the_sessions_client_window(self):
        calls = []
        with mock.patch.object(claude_context, "claude_code_window",
                               side_effect=lambda *args: calls.append(args) or 500_000):
            ctx = claude_context.main_thread_context(
                [{"model": "claude-opus-4-6", "usage": {"input_tokens": 10}, "one_m": True},
                 {"model": "claude-opus-4-6", "usage": {"input_tokens": 30}}], lambda usage: usage, "claude_desktop")
        self.assertEqual((ctx["window"], calls), (500_000, [("claude-opus-4-6", "claude_desktop", False, 30)]))

    def test_a_model_switch_starts_a_new_window_run(self):
        def ctx(*messages):
            rows = [{"model": model, "one_m": one_m, "usage": {"input_tokens": tokens}} for model, one_m, tokens in messages]
            with mock.patch.object(claude_window, "_DEFAULT", ClaudeWindowSettings(
                    home=str(self.home), managed_path=str(self.managed), ttl_s=0)):
                return claude_context.main_thread_context(rows, lambda usage: usage)["window"]
        sonnet, opus = "claude-sonnet-4-6", "claude-opus-5-5"
        self.assertEqual(ctx((opus, True, 400_000), (sonnet, False, 50_000)), 200_000)
        self.assertEqual(ctx((opus, None, 300_000), (sonnet, None, 50_000)), 200_000)
        self.assertEqual(ctx((sonnet, True, 300_000), (sonnet, False, 50_000)), 200_000)
        self.assertEqual(ctx((sonnet, True, 10_000), (sonnet, True, 20_000)), 1_000_000)
        self.assertEqual(ctx((sonnet, None, 250_000), (sonnet, None, 20_000)), 1_000_000)

    def test_summary_and_state_cache_keys_change_with_the_window_inputs(self):
        from token_meter import app
        source = {"provider": "claude", "id": "s", "path": str(self.home / "missing.jsonl")}
        keys = []
        for fingerprint in ("before", "after"):
            with mock.patch.object(app, "claude_window_fingerprint", return_value=fingerprint):
                keys.append((app.summary_cache_signature(source), app.session_state_signature(source)))
        self.assertNotEqual(keys[0][0], keys[1][0])
        self.assertNotEqual(keys[0][1], keys[1][1])
        codex = {**source, "provider": "codex"}
        with mock.patch.object(app, "claude_window_fingerprint", side_effect=AssertionError("not for Codex")):
            app.summary_cache_signature(codex)
            app.session_state_signature(codex)

    def test_the_suite_does_not_read_this_machines_claude_settings(self):
        if "." not in __name__:
            self.skipTest("loaded without its test package, as a one-folder discover does")
        self.assertTrue(claude_window._DEFAULT.home.startswith("/nonexistent/"))


if __name__ == "__main__":
    unittest.main()
