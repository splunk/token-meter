import contextlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import meter
from token_meter.contracts import DetailLevel, DiscoveryContext, EvidenceBasis
from token_meter.runtimes.cursor import MAX_BUBBLES, CursorRuntimeAdapter
from tests.runtime_projection_privacy import assert_runtime_trace_privacy


class CursorRuntimeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.database = self.root / "state.vscdb"
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.transcript = (
            self.projects / "Users-test-project" / "agent-transcripts" /
            "session-1" / "session-1.jsonl"
        )
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text(json.dumps({"role": "user", "text": "private"}) + "\n")
        os.utime(self.transcript, (2, 2))
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute(
                "CREATE TABLE composerHeaders (composerId TEXT, workspaceId TEXT, "
                "createdAt INTEGER, lastUpdatedAt INTEGER, isArchived INTEGER, "
                "isSubagent INTEGER, checkpointAt INTEGER, value TEXT)"
            )
            conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
            header = {
                "name": "Safe session",
                "workspaceIdentifier": {"uri": {"fsPath": "/work/project"}},
            }
            composer = {
                "modelConfig": {"modelName": "model-1"},
                "contextTokensUsed": 100,
                "contextTokenLimit": 1000,
                "fullConversationHeadersOnly": [
                    {"bubbleId": "user-1"}, {"bubbleId": "assistant-1"},
                ],
            }
            conn.execute(
                "INSERT INTO composerHeaders VALUES (?,?,?,?,0,0,0,?)",
                ("session-1", "workspace", 1000, 3000, json.dumps(header)),
            )
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                "composerData:session-1", json.dumps(composer),
            ))
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                "bubbleId:session-1:user-1",
                json.dumps({"type": 1, "createdAt": 1000, "text": "private prompt"}),
            ))
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                "bubbleId:session-1:assistant-1",
                json.dumps({"type": 2, "createdAt": 3000, "text": "private response",
                            "toolFormerData": {"name": "read", "params": {"secret": 1}}}),
            ))
        self.adapter = CursorRuntimeAdapter(self.projects, self.database, self.logs)

    def tearDown(self):
        self.temp.cleanup()

    def add_second_session(self):
        other = (
            self.projects / "Users-test-other" / "agent-transcripts" /
            "session-2" / "session-2.jsonl"
        )
        other.parent.mkdir(parents=True)
        other.write_text("{}\n")
        os.utime(other, (2, 2))
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute(
                "INSERT INTO composerHeaders VALUES (?,?,?,?,0,0,0,?)",
                ("session-2", "workspace", 1000, 3000, json.dumps({
                    "name": "Other", "workspaceIdentifier": {
                        "uri": {"fsPath": "/work/other"}
                    },
                })),
            )
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                "composerData:session-2", json.dumps({
                    "modelConfig": {"modelName": "model-2"},
                }),
            ))

    def test_discovers_database_enriched_transcript(self):
        sources = self.adapter.discover(DiscoveryContext(home=str(self.root)))

        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source.runtime_id, "cursor")
        self.assertEqual(source.session_id, "session-1")
        self.assertEqual(source.project, "/work/project")
        self.assertEqual(source.model_ref.model_id, "model-1")
        self.assertEqual(source.activity_mtime, 3.0)

    def test_revision_changes_only_when_database_or_transcript_changes(self):
        source = self.adapter.discover(DiscoveryContext(home=str(self.root)))[0]
        before = self.adapter.current_revision(source)
        self.transcript.write_text("{}\n{}\n")
        os.utime(self.transcript, (4, 4))
        after_transcript = self.adapter.current_revision(source)
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("UPDATE composerHeaders SET lastUpdatedAt=5000")
        after_database = self.adapter.current_revision(source)

        self.assertNotEqual(before, after_transcript)
        self.assertNotEqual(after_transcript, after_database)

    def test_database_revision_invalidates_only_the_affected_session(self):
        self.add_second_session()
        before = {
            source.session_id: source.revision
            for source in self.adapter.discover(DiscoveryContext(home=str(self.root)))
        }
        t = os.path.getmtime(self.database)

        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute(
                "UPDATE composerHeaders SET lastUpdatedAt=6000 WHERE composerId=?",
                ("session-1",),
            )
        os.utime(self.database, (t + 1, t + 1))
        after = {
            source.session_id: source.revision
            for source in self.adapter.discover(DiscoveryContext(home=str(self.root)))
        }

        self.assertNotEqual(before["session-1"], after["session-1"])
        self.assertEqual(before["session-2"], after["session-2"])

    def test_request_trace_revision_invalidates_only_the_affected_session(self):
        self.add_second_session()
        before = {
            source.session_id: source.revision
            for source in self.adapter.discover(DiscoveryContext(home=str(self.root)))
        }
        request_log = self.logs / "cursor.requestTraces.log"
        request_log.write_text(
            "2026-08-14T00:00:01Z span_completed name=client.ttft "
            "composerId=session-1 durationMs=100 requestId=r1 traceId=t1 error=false\n"
        )
        future = time.time() + 10
        os.utime(request_log, (future, future))

        after = {
            source.session_id: source.revision
            for source in self.adapter.discover(DiscoveryContext(home=str(self.root)))
        }

        self.assertNotEqual(before["session-1"], after["session-1"])
        self.assertEqual(before["session-2"], after["session-2"])

    def test_normalized_load_is_content_free_and_marks_estimates(self):
        source = self.adapter.discover(DiscoveryContext(home=str(self.root)))[0]
        result = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(result.usage.input_tokens.value, 100)
        self.assertEqual(result.usage.input_tokens.basis, EvidenceBasis.ESTIMATED)
        self.assertGreater(result.usage.output_tokens.value, 0)
        self.assertEqual(result.usage.output_tokens.basis, EvidenceBasis.ESTIMATED)
        self.assertEqual(result.usage.cache_read_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual([tool.name for tool in result.tools], ["read"])
        encoded = repr(result)
        for private in ("private prompt", "private response", "secret"):
            self.assertNotIn(private, encoded)

    def test_mcp_trace_views_are_structural_and_content_free(self):
        self.adapter.compatibility = meter._cursor_compatibility()
        self.adapter.compatibility.update({
            "snapshot": self.adapter.snapshot_legacy,
            "request_spans": self.adapter.request_spans,
        })
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]
        state = self.adapter.load(source, DetailLevel.FULL)

        assert_runtime_trace_privacy(
            self, source, state, runtime="cursor", model="model-1",
            tool="read_file_v2", native_types=("message", "request"),
            forbidden=(
                "private prompt", "private response", "secret",
                "/work/project",
            ),
        )

    def paged_source(self):
        self.adapter.compatibility = meter._cursor_compatibility()
        self.adapter.compatibility.update({
            "snapshot": self.adapter.snapshot_legacy,
            "request_spans": self.adapter.request_spans,
            "recompute": self.adapter.recompute_legacy,
            "work_insights_enabled": lambda: False,
        })
        return self.adapter.discover_legacy(DiscoveryContext(home=str(self.root)))[0]

    def test_paged_headers_recover_dated_spend_once(self):
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            composer = {"fullConversationHeadersOnly": [], "contextTokensUsed": 100,
                        "contextTokenLimit": 1000,
                        "modelConfig": {"modelName": "claude-opus-5-5"}}
            conn.execute("UPDATE cursorDiskKV SET value=? WHERE key='composerData:session-1'",
                         (json.dumps(composer),))
            for suffix, ids in (("000002", ["assistant-1", "user-1"]),
                                ("000001", ["user-1"])):
                conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                    "composerConvHeaders:session-1:" + suffix,
                    json.dumps([{"bubbleId": key} for key in ids])))
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)",
                         ("composerConvHeaders:session-1:000003", "malformed"))
        source = self.paged_source()
        snapshot = self.adapter.snapshot("session-1")
        self.assertEqual([item["type"] for item in snapshot["bubbles"]], [1, 2])
        row = self.adapter.summarize_legacy(source)
        self.assertEqual(row["turns"], 1)
        self.assertGreater(row["cost"], 0)
        self.assertEqual(row["_day_cost"], {
            time.strftime("%Y-%m-%d", time.localtime(3000)): row["cost"]})
        self.assertEqual(row["_model_daily"][0]["executions"], 1)

    def test_paged_fork_verifies_inheritance_before_limiting_history(self):
        shared = [f"shared-{i}" for i in range(MAX_BUBBLES + 3)]
        header = {"subagentInfo": {"forkedFromComposerId": "parent",
                                   "conversationLengthAtSpawn": len(shared)}}
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("UPDATE composerHeaders SET value=?", (json.dumps(header),))
            conn.execute("UPDATE cursorDiskKV SET value='{}' WHERE key='composerData:session-1'")
            for session, ids in (("parent", shared),
                                 ("session-1", shared + ["user-1", "assistant-1"])):
                conn.executemany("INSERT INTO cursorDiskKV VALUES (?,?)", (
                    (f"composerConvHeaders:{session}:{i:06d}", json.dumps([{"bubbleId": key}]))
                    for i, key in enumerate(ids)))
        adapter = CursorRuntimeAdapter(self.projects, self.database, self.logs, max_bubbles=1)
        snapshot = adapter.snapshot("session-1")
        self.assertEqual([b["type"] for b in snapshot["bubbles"]], [1])
        self.assertTrue(snapshot["truncated"])

    def test_unusable_page_preserves_transcript_fallback(self):
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("UPDATE cursorDiskKV SET value='{}' WHERE key='composerData:session-1'")
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                "composerConvHeaders:session-1:000000", json.dumps([{"bubbleId": "unknown"}])))
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                "bubbleId:session-1:unknown", json.dumps({"type": 3})))
        state = self.adapter.recompute_legacy(self.paged_source())
        self.assertIsNotNone(state)
        self.assertEqual(state["turns"], 1)
        self.assertTrue(state["cursor_enrichment"]["transcript_fallback"])

    def test_inline_headers_take_precedence_over_pages(self):
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
                "composerConvHeaders:session-1:000000",
                json.dumps([{"bubbleId": "assistant-1"}])))
        self.assertEqual([b["type"] for b in self.adapter.snapshot("session-1")["bubbles"]],
                         [1, 2])

    def test_partial_database_falls_back_to_transcript_discovery(self):
        partial = self.root / "partial.vscdb"
        with contextlib.closing(sqlite3.connect(partial)) as conn, conn:
            conn.execute("CREATE TABLE unrelated (value TEXT)")
        adapter = CursorRuntimeAdapter(self.projects, partial, self.logs)

        sources = adapter.discover(DiscoveryContext(home=str(self.root)))

        self.assertEqual([source.session_id for source in sources], ["session-1"])

    def test_transcript_only_fallback_explains_unavailable_cost_and_input_in_note(self):
        self.transcript.write_text(
            json.dumps({
                "role": "user",
                "message": {"content": [{"type": "text", "text": "<user_query>hello</user_query>"}]},
            }) + "\n" +
            json.dumps({
                "role": "assistant",
                "message": {"content": [{"type": "text", "text": "done"}]},
            }) + "\n"
        )
        self.database.unlink()
        self.adapter.reset_metadata_cache()
        self.adapter.compatibility = meter._cursor_compatibility()
        self.adapter.compatibility.update({
            "snapshot": self.adapter.snapshot_legacy,
            "request_spans": self.adapter.request_spans,
        })
        source = self.adapter.discover_legacy(
            DiscoveryContext(home=str(self.root)),
        )[0]

        state = self.adapter.load(source, DetailLevel.FULL)

        self.assertTrue(state["cursor_enrichment"]["transcript_fallback"])
        self.assertFalse(state["availability"]["cost"])
        self.assertFalse(state["availability"]["input_tokens"])
        self.assertEqual(
            state["source"]["pricing_note"],
            "Cursor's database was not read, so cost and input are unavailable from the transcript alone.",
        )
        self.assertNotIn(str(self.root), state["source"]["pricing_note"])
        self.assertNotIn("state.vscdb", state["source"]["pricing_note"])

    def test_missing_usage_stays_unavailable_instead_of_measured_zero(self):
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute(
                "UPDATE cursorDiskKV SET value=? WHERE key=?",
                (json.dumps({"modelConfig": {"modelName": "model-1"}}),
                 "composerData:session-1"),
            )
            conn.execute(
                "DELETE FROM cursorDiskKV WHERE key LIKE 'bubbleId:session-1:%'"
            )
        source = self.adapter.discover(DiscoveryContext(home=str(self.root)))[0]

        result = self.adapter.load(source, DetailLevel.FULL)

        self.assertEqual(result.usage.input_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual(result.usage.output_tokens.basis, EvidenceBasis.UNAVAILABLE)
        self.assertEqual([warning.code for warning in result.warnings], [
            "usage_unavailable",
        ])

    def test_connection_is_query_only(self):
        with contextlib.closing(self.adapter.connection()) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM composerHeaders")

    def test_adapter_closes_owned_database_connections(self):
        connection = self.adapter.connection()
        self.addCleanup(connection.close)

        with mock.patch.object(self.adapter, "connection", return_value=connection):
            self.adapter.reset_metadata_cache()
            self.adapter.metadata_index()

        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def _write_agent_host_transcript(self, agent_host_projects, session_id,
                                     project_dir="work-proj", mtime=20.0):
        transcript = (
            agent_host_projects / project_dir / "agent-transcripts" /
            session_id / (session_id + ".jsonl")
        )
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps({"role": "user", "message": {"content": [
                {"type": "text", "text": "<user_query>hi</user_query>"}]}}) + "\n" +
            json.dumps({"role": "assistant", "message": {"content": [
                {"type": "text", "text": "ok"}]}}) + "\n"
        )
        os.utime(transcript, (mtime, mtime))
        return transcript

    def test_agent_host_daemon_projects_are_discovered_and_dedup_by_session_id(self):
        agent_host_projects = self.root / "agent-host" / "projects"
        agent_sessions = self.root / "agent-host" / "sessions"
        agent_sessions.mkdir(parents=True)
        self._write_agent_host_transcript(
            agent_host_projects, "session-host-only", mtime=20.0,
        )
        # Dedup: same session id in both roots keeps the newest mtime entry.
        shared = self._write_agent_host_transcript(
            agent_host_projects, "session-1", mtime=50.0,
        )
        adapter = CursorRuntimeAdapter(
            self.projects, self.database, self.logs,
            extra_projects_roots=(agent_host_projects,),
            agent_host_sessions=agent_sessions,
        )

        sources = adapter.discover(DiscoveryContext(home=str(self.root)))
        by_id = {source.session_id: source for source in sources}

        self.assertIn("session-host-only", by_id)
        self.assertIn("session-1", by_id)
        self.assertEqual(by_id["session-1"].locator.value, str(shared))

    def test_fallback_metadata_recovers_title_project_and_model(self):
        agent_host_projects = self.root / "agent-host" / "projects"
        agent_sessions = self.root / "agent-host" / "sessions"
        chats_root = self.root / "chats"
        ai_db = self.root / "ai-code-tracking.db"
        self._write_agent_host_transcript(
            agent_host_projects, "session-host-only", mtime=20.0,
        )

        agent_sessions.mkdir(parents=True)
        meta_dir = agent_sessions / "session-host-only"
        meta_dir.mkdir()
        (meta_dir / "meta.json").write_text(json.dumps({
            "createdAtMs": 7_000_000,
            "updatedAtMs": 9_000_000,
            "isArchived": False,
            "sessionId": "session-host-only",
            "title": "Recovered title",
            "workspacePaths": ["/work/recovered"],
        }))

        chats_dir = chats_root / "abcd1234abcd1234abcd1234abcd1234" / "session-host-only"
        chats_dir.mkdir(parents=True)
        (chats_dir / "meta.json").write_text(json.dumps({
            "createdAtMs": 7_000_000,
            "updatedAtMs": 9_000_000,
            "cwd": "/work/recovered",
            "hasConversation": True,
            "schemaVersion": 1,
        }))
        store_db = chats_dir / "store.db"
        with contextlib.closing(sqlite3.connect(store_db)) as conn, conn:
            conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
            conn.execute("INSERT INTO meta VALUES (?,?)", (
                "session", json.dumps({
                    "agentId": "agent-1",
                    "createdAt": 7_000_000,
                    "mode": "ask",
                    "name": "Store db title",
                }),
            ))

        with contextlib.closing(sqlite3.connect(ai_db)) as conn, conn:
            conn.execute(
                "CREATE TABLE ai_code_hashes (conversationId TEXT, model TEXT, "
                "createdAt INTEGER)"
            )
            conn.execute(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                ("session-host-only", "claude-opus-5-5", 6_000_000),
            )
            conn.execute(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                ("session-host-only", "composer-2.5", 8_000_000),
            )

        adapter = CursorRuntimeAdapter(
            self.projects, self.database, self.logs,
            extra_projects_roots=(agent_host_projects,),
            agent_host_sessions=agent_sessions,
            chats_root=chats_root,
            ai_tracking_db=str(ai_db),
        )
        sources = adapter.discover(DiscoveryContext(home=str(self.root)))
        by_id = {source.session_id: source for source in sources}
        recovered = by_id["session-host-only"]

        self.assertEqual(recovered.project, "/work/recovered")
        self.assertEqual(recovered.model_ref.model_id, "composer-2.5")
        # updatedAtMs in metadata wins when newer than the trace mtime.
        self.assertEqual(recovered.activity_mtime, 9_000.0)
        # The recovered title round-trips through discover_legacy for downstream UI.
        legacy = adapter.discover_legacy(DiscoveryContext(home=str(self.root)))
        legacy_by_id = {row["id"]: row for row in legacy}
        self.assertEqual(legacy_by_id["session-host-only"]["title"], "Recovered title")

    def test_transcript_only_with_recovered_priced_model_keeps_cost_unavailable(self):
        agent_host_projects = self.root / "agent-host" / "projects"
        agent_sessions = self.root / "agent-host" / "sessions"
        ai_db = self.root / "ai-code-tracking.db"
        self._write_agent_host_transcript(
            agent_host_projects, "session-priced", mtime=20.0,
        )
        agent_sessions.mkdir(parents=True)
        meta_dir = agent_sessions / "session-priced"
        meta_dir.mkdir()
        (meta_dir / "meta.json").write_text(json.dumps({
            "createdAtMs": 3_000_000,
            "updatedAtMs": 20_000,
            "title": "Priced recovery",
            "workspacePaths": ["/work/priced"],
        }))
        with contextlib.closing(sqlite3.connect(ai_db)) as conn, conn:
            conn.execute(
                "CREATE TABLE ai_code_hashes (conversationId TEXT, model TEXT, "
                "createdAt INTEGER)"
            )
            conn.execute(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                ("session-priced", "claude-opus-5-5", 4_000_000),
            )

        adapter = CursorRuntimeAdapter(
            self.projects, self.database, self.logs,
            extra_projects_roots=(agent_host_projects,),
            agent_host_sessions=agent_sessions,
            ai_tracking_db=str(ai_db),
        )
        adapter.compatibility = meter._cursor_compatibility()
        adapter.compatibility.update({
            "snapshot": adapter.snapshot_legacy,
            "request_spans": adapter.request_spans,
        })
        sources = adapter.discover_legacy(DiscoveryContext(home=str(self.root)))
        priced = next(source for source in sources if source["id"] == "session-priced")

        state = adapter.load(priced, DetailLevel.FULL)

        self.assertFalse(state["availability"]["cost"])
        self.assertFalse(state["availability"]["input_tokens"])
        self.assertEqual(
            state["source"]["pricing_note"],
            "Cursor's database was not read, so cost and input are unavailable from the transcript alone.",
        )
        self.assertNotIn("priced with", state["source"]["pricing_note"])
        # Non-zero execution ts propagates to downstream daily aggregation.
        executions = state.get("executions") or []
        self.assertTrue(executions, "transcript-only recompute produced no execution rows")
        self.assertGreater(executions[0].get("ts") or 0, 0)
    def test_fallback_metadata_mtime_invalidates_only_the_affected_session(self):
        agent_host_projects = self.root / "agent-host" / "projects"
        agent_sessions = self.root / "agent-host" / "sessions"
        self._write_agent_host_transcript(
            agent_host_projects, "session-fallback", mtime=20.0,
        )
        meta_dir = agent_sessions / "session-fallback"
        meta_dir.mkdir(parents=True)
        meta_path = meta_dir / "meta.json"
        meta_path.write_text(json.dumps({
            "createdAtMs": 1_000_000, "updatedAtMs": 1_000_000,
            "title": "T1", "workspacePaths": ["/work/one"],
        }))

        adapter = CursorRuntimeAdapter(
            self.projects, self.database, self.logs,
            extra_projects_roots=(agent_host_projects,),
            agent_host_sessions=agent_sessions,
        )
        before = {
            source.session_id: source.revision
            for source in adapter.discover(DiscoveryContext(home=str(self.root)))
        }
        t = os.path.getmtime(meta_path)
        meta_path.write_text(json.dumps({
            "createdAtMs": 1_000_000, "updatedAtMs": 2_500_000,
            "title": "T1 updated", "workspacePaths": ["/work/one"],
        }))
        os.utime(meta_path, (t + 1, t + 1))
        # Force the short-TTL bulk signature cache to expire so the scan
        # picks up the in-place rewrite immediately instead of after 2s.
        adapter._bulk_cache.reset()
        after = {
            source.session_id: source.revision
            for source in adapter.discover(DiscoveryContext(home=str(self.root)))
        }

        self.assertNotEqual(before["session-fallback"], after["session-fallback"])
        self.assertEqual(before["session-1"], after["session-1"])

    def test_ai_tracking_models_are_cached_and_metadata_skips_unchanged_scan(self):
        """Repeat metadata_index calls on a stable fallback set do no SQL or stat work."""
        agent_host_projects = self.root / "agent-host" / "projects"
        agent_sessions = self.root / "agent-host" / "sessions"
        ai_db = self.root / "ai-code-tracking.db"
        self._write_agent_host_transcript(
            agent_host_projects, "session-cache-probe", mtime=20.0,
        )
        meta_dir = agent_sessions / "session-cache-probe"
        meta_dir.mkdir(parents=True)
        (meta_dir / "meta.json").write_text(json.dumps({
            "createdAtMs": 5_000_000, "updatedAtMs": 5_000_000,
            "title": "Cached", "workspacePaths": ["/work/cached"],
        }))
        with contextlib.closing(sqlite3.connect(ai_db)) as conn, conn:
            conn.execute(
                "CREATE TABLE ai_code_hashes (conversationId TEXT, model TEXT, "
                "createdAt INTEGER)"
            )
            conn.execute(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                ("session-cache-probe", "composer-2.5", 6_000_000),
            )

        calls = []
        original = sqlite3.connect
        def tracking_connect(target, *args, **kwargs):
            if str(target).endswith("ai-code-tracking.db?mode=ro"):
                calls.append(target)
            return original(target, *args, **kwargs)

        adapter = CursorRuntimeAdapter(
            self.projects, self.database, self.logs,
            extra_projects_roots=(agent_host_projects,),
            agent_host_sessions=agent_sessions,
            ai_tracking_db=str(ai_db),
        )

        with mock.patch.object(sqlite3, "connect", side_effect=tracking_connect):
            first = adapter.metadata_index()
            second = adapter.metadata_index()
            third = adapter.metadata_index()

        self.assertEqual(first["session-cache-probe"]["model"], "composer-2.5")
        self.assertEqual(second["session-cache-probe"]["model"], "composer-2.5")
        self.assertEqual(third, second)
        self.assertEqual(
            len(calls), 1,
            "ai-code-tracking.db should be opened once across stable scans"
            f", got {len(calls)} opens",
        )

        file_stats = []
        original_stat = os.stat
        def tracking_stat(path, *args, **kwargs):
            text = str(path)
            under_root = text.startswith(str(self.root))
            # state.vscdb stats are cheap (two files) and expected on every
            # metadata_index call; the perf findings are only about the
            # fallback files and the ai-tracking DB.
            if (under_root and "state.vscdb" not in text):
                file_stats.append(path)
            return original_stat(path, *args, **kwargs)

        # Burst four calls after priming the TTL cache and assert no fallback
        # stats or ai-tracking DB stats happen during the burst.
        adapter.metadata_index()
        file_stats.clear()
        with mock.patch.object(os, "stat", side_effect=tracking_stat):
            for _ in range(4):
                adapter.metadata_index()
        self.assertEqual(
            file_stats, [],
            "metadata_index should not stat fallback files or ai-tracking DB"
            " during a burst inside the TTL",
        )

        # After reset, the next call rebuilds signatures and re-opens the DB.
        adapter.reset_metadata_cache()
        with mock.patch.object(sqlite3, "connect", side_effect=tracking_connect):
            adapter.metadata_index()
        self.assertGreaterEqual(len(calls), 2)

    def test_ai_tracking_db_rewrite_after_ttl_without_reset_updates_model(self):
        """Mutating ai-code-tracking.db after the TTL expires updates the model.

        Guards against the sentinel-coupling bug where ``bulk()`` would refresh
        ``ai()``'s freshness timer, pinning ``ai_signature`` at ``()`` for the
        rest of the process and silently defeating ``ai-code-tracking.db``
        invalidation until ``reset_metadata_cache()`` was called by hand.
        """
        agent_host_projects = self.root / "agent-host" / "projects"
        agent_sessions = self.root / "agent-host" / "sessions"
        ai_db = self.root / "ai-code-tracking.db"
        self._write_agent_host_transcript(
            agent_host_projects, "session-ttl-probe", mtime=20.0,
        )
        meta_dir = agent_sessions / "session-ttl-probe"
        meta_dir.mkdir(parents=True)
        (meta_dir / "meta.json").write_text(json.dumps({
            "createdAtMs": 5_000_000, "updatedAtMs": 5_000_000,
            "title": "TTL probe", "workspacePaths": ["/work/ttl"],
        }))
        with contextlib.closing(sqlite3.connect(ai_db)) as conn, conn:
            conn.execute(
                "CREATE TABLE ai_code_hashes (conversationId TEXT, model TEXT, "
                "createdAt INTEGER)"
            )
            conn.execute(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                ("session-ttl-probe", "claude-opus-5-5", 6_000_000),
            )

        adapter = CursorRuntimeAdapter(
            self.projects, self.database, self.logs,
            extra_projects_roots=(agent_host_projects,),
            agent_host_sessions=agent_sessions,
            ai_tracking_db=str(ai_db),
        )
        clock = [100.0]
        adapter._bulk_cache._clock = lambda: clock[0]

        self.assertEqual(
            adapter.metadata_index()["session-ttl-probe"]["model"],
            "claude-opus-5-5",
        )
        self.assertEqual(
            adapter.metadata_index()["session-ttl-probe"]["model"],
            "claude-opus-5-5",
        )

        clock[0] += adapter._bulk_cache.ttl_seconds + 1.0
        t = os.path.getmtime(ai_db)
        with contextlib.closing(sqlite3.connect(ai_db)) as conn, conn:
            conn.execute(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                ("session-ttl-probe", "composer-2.5", 7_000_000),
            )
        os.utime(ai_db, (t + 1, t + 1))

        self.assertEqual(
            adapter.metadata_index()["session-ttl-probe"]["model"],
            "composer-2.5",
            "ai-code-tracking.db updates after the TTL must be picked up"
            " without a reset_metadata_cache() call",
        )

    def test_ai_tracking_models_sql_reduces_to_one_row_per_session(self):
        """The grouped SQL emits at most one row per conversation per table."""
        ai_db = self.root / "ai-code-tracking.db"
        with contextlib.closing(sqlite3.connect(ai_db)) as conn, conn:
            conn.execute(
                "CREATE TABLE ai_code_hashes (conversationId TEXT, model TEXT, "
                "createdAt INTEGER)"
            )
            conn.executemany(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                [("session-many", "claude-opus-5-5", ts) for ts in range(1, 101)]
                + [("session-many", "composer-2.5", ts) for ts in range(100, 201)],
            )
        from token_meter.app_helpers import cursor_fallback_metadata as cfm
        models = cfm.ai_tracking_models(str(ai_db))
        self.assertEqual(models, {"session-many": "composer-2.5"})


class CursorHostDirectoryIsolationTests(unittest.TestCase):
    """Guard against real ~/.grok and ~/.cursor directories leaking into tests.

    On a developer machine with a populated
    ``~/.grok/agent-host-daemon/projects``, ``~/.cursor/chats``, and
    ``~/.cursor/ai-tracking/``, Cursor discovery must never pick up those
    sessions when a test has scoped discovery to a tempdir (either by
    overriding a primary path on ``_cursor_adapter_for`` or by mocking
    ``CURSOR_PROJECTS``). The failing report came from Mo's Mac where the
    real agent-host-daemon root held 403 sessions that crossed into
    ``test_cursor_discovery_uses_sqlite_metadata_and_keeps_activity_order_session_specific``.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self._populate_fake_user_cursor_dirs(self.home)

    def _populate_fake_user_cursor_dirs(self, home):
        """Mimic Mo's Mac: populated agent-host, chats, ai-tracking under HOME."""
        agent_host_sessions = home / ".grok" / "agent-host-daemon" / "sessions"
        agent_host_projects = home / ".grok" / "agent-host-daemon" / "projects"
        chats = home / ".cursor" / "chats"
        ai_tracking = home / ".cursor" / "ai-tracking"
        for sid in (
            "agent-host-fake-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "agent-host-fake-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        ):
            d = agent_host_sessions / sid
            d.mkdir(parents=True)
            (d / "meta.json").write_text(json.dumps({
                "createdAtMs": 1_000_000, "updatedAtMs": 1_000_000,
                "title": "leak probe", "workspacePaths": ["/leak"],
            }))
            trace_dir = (agent_host_projects / "Leak-leak" /
                         "agent-transcripts" / sid)
            trace_dir.mkdir(parents=True)
            trace = trace_dir / f"{sid}.jsonl"
            trace.write_text(json.dumps({"role": "user", "text": "leak"}) + "\n")
        bucket = chats / "bucket0000000000000000000000000001"
        session_dir = bucket / "chat-fake-cccccccccccccccccccccccccccccccccccc"
        session_dir.mkdir(parents=True)
        (session_dir / "meta.json").write_text(json.dumps({
            "createdAtMs": 2_000_000, "updatedAtMs": 2_000_000,
            "title": "chat leak probe", "workspacePaths": ["/leak"],
        }))
        ai_tracking.mkdir(parents=True)
        db = ai_tracking / "ai-code-tracking.db"
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "CREATE TABLE ai_code_hashes (conversationId TEXT, model TEXT, "
                "createdAt INTEGER)"
            )
            conn.execute(
                "INSERT INTO ai_code_hashes VALUES (?,?,?)",
                ("chat-fake-cccccccccccccccccccccccccccccccccccc",
                 "composer-2.5", 3_000_000),
            )

    def _populated_module_overrides(self):
        """Point meter module globals at the populated fake HOME above."""
        home = self.home
        return {
            "CURSOR_HOME": str(home / ".cursor"),
            "CURSOR_PROJECTS": str(home / ".cursor" / "projects"),
            "CURSOR_STATE_DB": str(home / ".cursor" / "state.vscdb"),
            "CURSOR_REQUEST_LOGS": str(home / ".cursor" / "logs"),
            "CURSOR_AGENT_HOST_HOME": str(home / ".grok" / "agent-host-daemon"),
            "CURSOR_AGENT_HOST_PROJECTS": str(home / ".grok" / "agent-host-daemon" / "projects"),
            "CURSOR_AGENT_HOST_SESSIONS": str(home / ".grok" / "agent-host-daemon" / "sessions"),
            "CURSOR_CHATS_ROOT": str(home / ".cursor" / "chats"),
            "CURSOR_AI_TRACKING_DB": str(home / ".cursor" / "ai-tracking" / "ai-code-tracking.db"),
        }

    def test_adapter_with_only_projects_root_ignores_module_level_user_dirs(self):
        """Overriding ``projects_root`` on ``_cursor_adapter_for`` scopes secondaries too."""
        tmp_projects = self.root / "tmp-projects"
        tmp_projects.mkdir()
        with contextlib.ExitStack() as stack:
            for name, value in self._populated_module_overrides().items():
                stack.enter_context(mock.patch.object(meter, name, value))
            adapter = meter._cursor_adapter_for(
                projects_root=str(tmp_projects),
                database_path=str(self.root / "tmp-state.vscdb"),
                request_logs=str(self.root / "tmp-logs"),
            )
        self.assertIsNone(adapter._agent_host_sessions)
        self.assertIsNone(adapter._chats_root)
        self.assertEqual(adapter._ai_tracking_db, "")
        # Resolve both sides so a macOS /var -> /private/var symlink doesn't
        # fail the equality check. ``os.path.abspath`` inside the adapter
        # keeps the symlink form; ``Path.resolve()`` walks it. Normalize both.
        self.assertEqual(
            tuple(Path(r).resolve() for r in adapter._projects_roots),
            (tmp_projects.resolve(),),
        )
        rows = adapter.metadata_index()
        leaked = [sid for sid in rows if "fake" in sid]
        self.assertEqual(
            leaked, [],
            "A test that overrode only projects_root picked up real"
            f" ~/.grok or ~/.cursor fallback sessions: {leaked}",
        )

    def test_native_adapter_with_isolated_cursor_paths_helper_blocks_host_leak(self):
        """``isolated_cursor_paths`` zero-out stops fallback discovery leakage."""
        from tests.meter_support import isolated_cursor_paths
        with contextlib.ExitStack() as stack:
            for name, value in self._populated_module_overrides().items():
                stack.enter_context(mock.patch.object(meter, name, value))
            stack.enter_context(isolated_cursor_paths(self.root / "iso"))
            meter._cursor_native_adapters.clear()
            adapter = meter._cursor_native_adapter()
            rows = adapter.metadata_index()
            request_adapter = meter._cursor_adapter_for(
                request_logs=str(self.root / "iso" / "cursor" / "logs"),
            )
        leaked = [sid for sid in rows if "fake" in sid]
        self.assertEqual(
            leaked, [],
            "isolated_cursor_paths must stop fallback metadata from leaking"
            f" real user sessions into discovery: {leaked}",
        )
        self.assertIsNone(request_adapter._agent_host_sessions)
        self.assertIsNone(request_adapter._chats_root)
        self.assertEqual(request_adapter._ai_tracking_db, "")

    def test_native_adapter_without_overrides_still_uses_module_globals(self):
        """Production call with no args keeps reading module-level defaults."""
        marker_sessions = self.root / "prod-sessions"
        marker_chats = self.root / "prod-chats"
        marker_ai = self.root / "prod-ai.db"
        overrides = {
            "CURSOR_PROJECTS": str(self.root / "prod-projects"),
            "CURSOR_STATE_DB": str(self.root / "prod-state.vscdb"),
            "CURSOR_REQUEST_LOGS": str(self.root / "prod-logs"),
            "CURSOR_AGENT_HOST_PROJECTS": str(self.root / "prod-agent-projects"),
            "CURSOR_AGENT_HOST_SESSIONS": str(marker_sessions),
            "CURSOR_CHATS_ROOT": str(marker_chats),
            "CURSOR_AI_TRACKING_DB": str(marker_ai),
        }
        with contextlib.ExitStack() as stack:
            for name, value in overrides.items():
                stack.enter_context(mock.patch.object(meter, name, value))
            meter._cursor_native_adapters.clear()
            adapter = meter._cursor_native_adapter()
        # Normalize both sides for macOS /var -> /private/var symlink.
        def norm(p):
            return Path(str(p)).resolve() if p else p
        self.assertEqual(norm(adapter._agent_host_sessions), norm(marker_sessions))
        self.assertEqual(norm(adapter._chats_root), norm(marker_chats))
        self.assertEqual(norm(adapter._ai_tracking_db), norm(marker_ai))


class CursorEnvVarOverridesTests(unittest.TestCase):
    """S5: ``CURSOR_HOME`` and companions override default cursor paths only when set."""

    PROBE = (
        "import json, os, sys\n"
        "sys.path.insert(0, os.getcwd())\n"
        "import token_meter.app as app\n"
        "print(json.dumps({\n"
        "    'CURSOR_HOME': app.CURSOR_HOME,\n"
        "    'CURSOR_PROJECTS': app.CURSOR_PROJECTS,\n"
        "    'CURSOR_STATE_DB': app.CURSOR_STATE_DB,\n"
        "    'CURSOR_REQUEST_LOGS': app.CURSOR_REQUEST_LOGS,\n"
        "    'CURSOR_AGENT_HOST_HOME': app.CURSOR_AGENT_HOST_HOME,\n"
        "    'CURSOR_AGENT_HOST_PROJECTS': app.CURSOR_AGENT_HOST_PROJECTS,\n"
        "    'CURSOR_AGENT_HOST_SESSIONS': app.CURSOR_AGENT_HOST_SESSIONS,\n"
        "    'CURSOR_CHATS_ROOT': app.CURSOR_CHATS_ROOT,\n"
        "    'CURSOR_AI_TRACKING_DB': app.CURSOR_AI_TRACKING_DB,\n"
        "}))\n"
    )

    def _probe(self, overrides=None):
        import subprocess
        import sys as sysmod
        env = {
            key: value for key, value in os.environ.items()
            if key not in (
                "CURSOR_HOME", "CURSOR_STATE_DB", "CURSOR_REQUEST_LOGS",
                "CURSOR_AGENT_HOST_HOME",
            )
        }
        if overrides:
            env.update(overrides)
        result = subprocess.run(
            [sysmod.executable, "-c", self.PROBE],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env, check=True, capture_output=True, text=True, timeout=30,
        )
        return json.loads(result.stdout)

    def test_defaults_match_platform_paths_when_env_unset(self):
        probe = self._probe()
        self.assertEqual(probe["CURSOR_HOME"], os.path.expanduser("~/.cursor"))
        self.assertEqual(probe["CURSOR_PROJECTS"], os.path.expanduser("~/.cursor/projects"))
        self.assertEqual(
            probe["CURSOR_AGENT_HOST_HOME"],
            os.path.expanduser("~/.grok/agent-host-daemon"),
        )
        self.assertEqual(
            probe["CURSOR_AGENT_HOST_PROJECTS"],
            os.path.expanduser("~/.grok/agent-host-daemon/projects"),
        )
        self.assertEqual(
            probe["CURSOR_AGENT_HOST_SESSIONS"],
            os.path.expanduser("~/.grok/agent-host-daemon/sessions"),
        )
        self.assertEqual(
            probe["CURSOR_CHATS_ROOT"], os.path.expanduser("~/.cursor/chats"),
        )
        self.assertEqual(
            probe["CURSOR_AI_TRACKING_DB"],
            os.path.expanduser("~/.cursor/ai-tracking/ai-code-tracking.db"),
        )
        # ``CURSOR_STATE_DB`` and ``CURSOR_REQUEST_LOGS`` fall through to the
        # platform defaults when the env vars are unset.
        from token_meter.platforms.registry import platform_services
        defaults = platform_services().resolve_paths()
        self.assertEqual(
            probe["CURSOR_STATE_DB"],
            os.path.abspath(os.path.expanduser(defaults.cursor_state_db)),
        )
        self.assertEqual(
            probe["CURSOR_REQUEST_LOGS"],
            os.path.abspath(os.path.expanduser(defaults.cursor_request_logs)),
        )

    def test_env_vars_override_cursor_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            cursor_home = os.path.join(tmp, "alt-cursor")
            agent_host = os.path.join(tmp, "alt-agent")
            state_db = os.path.join(tmp, "state.vscdb")
            logs = os.path.join(tmp, "logs")
            probe = self._probe({
                "CURSOR_HOME": cursor_home,
                "CURSOR_STATE_DB": state_db,
                "CURSOR_REQUEST_LOGS": logs,
                "CURSOR_AGENT_HOST_HOME": agent_host,
            })
            self.assertEqual(probe["CURSOR_HOME"], cursor_home)
            self.assertEqual(probe["CURSOR_PROJECTS"], os.path.join(cursor_home, "projects"))
            self.assertEqual(probe["CURSOR_STATE_DB"], state_db)
            self.assertEqual(probe["CURSOR_REQUEST_LOGS"], logs)
            self.assertEqual(probe["CURSOR_AGENT_HOST_HOME"], agent_host)
            self.assertEqual(
                probe["CURSOR_AGENT_HOST_PROJECTS"],
                os.path.join(agent_host, "projects"),
            )
            self.assertEqual(
                probe["CURSOR_AGENT_HOST_SESSIONS"],
                os.path.join(agent_host, "sessions"),
            )
            self.assertEqual(
                probe["CURSOR_CHATS_ROOT"], os.path.join(cursor_home, "chats"),
            )
            self.assertEqual(
                probe["CURSOR_AI_TRACKING_DB"],
                os.path.join(cursor_home, "ai-tracking", "ai-code-tracking.db"),
            )


if __name__ == "__main__":
    unittest.main()
