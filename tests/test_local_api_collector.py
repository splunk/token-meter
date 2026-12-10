import json
import os
import stat
import tempfile
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from tools import collect_local_api


class LocalApiCollectorTests(unittest.TestCase):
    def test_optional_sink_receives_records_before_local_checkpoint_is_written(self):
        seen = []

        def get(resource, **params):
            if resource == "sessions":
                return {"sessions": [{"session_id": "tm_s_" + "a" * 40}], "checkpoint": "cp-1",
                        "page": {"next_cursor": None}}
            return {"page": {"next_cursor": None}}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api.jsonl"
            with path.open("a+b") as stream:
                try:
                    collect_local_api.collect(stream, get, on_record=seen.append)
                except TypeError as error:
                    self.fail(f"collector does not offer a generic sink callback: {error}")
            logged = [json.loads(line) for line in path.read_text().splitlines()]

        self.assertTrue(any(row["type"] == "session_checkpoint" for row in seen))
        self.assertEqual([row["type"] for row in logged], [row["type"] for row in seen])

    def test_rejected_checkpoint_is_not_saved_for_the_next_run(self):
        def get(resource, **params):
            if resource == "sessions":
                return {"sessions": [{"session_id": "tm_s_" + "a" * 40}], "checkpoint": "cp-1",
                        "page": {"next_cursor": None}}
            return {"page": {"next_cursor": None}}

        def reject_checkpoint(row):
            if row["type"] == "session_checkpoint":
                raise RuntimeError("sink rejected checkpoint")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api.jsonl"
            with path.open("a+b") as stream:
                try:
                    with self.assertRaisesRegex(RuntimeError, "sink rejected checkpoint"):
                        collect_local_api.collect(stream, get, on_record=reject_checkpoint)
                except TypeError as error:
                    self.fail(f"collector does not support sink checkpoint ordering: {error}")
            rows = [json.loads(line) for line in path.read_text().splitlines()]

        self.assertFalse(any(row["type"] == "session_checkpoint" for row in rows))

    def test_existing_output_log_is_restricted_before_append(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "api.jsonl"
            output.write_text("", encoding="utf-8")
            output.chmod(0o644)
            token_file = Path(directory) / "api-token"
            token_file.write_text("d" * 43, encoding="utf-8")
            token_file.chmod(0o600)
            original_umask = os.umask(0)
            os.umask(original_umask)
            try:
                with patch.object(collect_local_api, "client", return_value=lambda *args, **kwargs: None), \
                        patch.object(collect_local_api, "collect", return_value={}), \
                        patch.object(sys, "argv", ["collect_local_api", "--output", str(output),
                                                     "--token-file", str(token_file)]):
                    collect_local_api.main()
            finally:
                os.umask(original_umask)

            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)

    def test_pagination_requests_each_page_with_its_cursor(self):
        calls = []

        def get(resource, **params):
            calls.append((resource, params))
            if "cursor" not in params:
                return {"items": [1], "page": {"next_cursor": "next-page"}}
            return {"items": [2], "page": {"next_cursor": None}}

        result = collect_local_api.pages(get, "sessions", {"limit": 100})

        self.assertEqual([page["items"] for page in result], [[1], [2]])
        self.assertEqual(calls, [
            ("sessions", {"limit": 100}),
            ("sessions", {"limit": 100, "cursor": "next-page"}),
        ])

    def test_pagination_retries_transient_server_errors(self):
        attempts = 0

        def get(resource, **params):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise HTTPError("http://127.0.0.1", 503, "unavailable", None, None)
            return {"dataset": "overview:snapshot", "page": {"next_cursor": None}}

        with patch.object(time, "sleep"):
            try:
                result = collect_local_api.pages(get, "overview", {})
            except HTTPError:
                result = None

        self.assertEqual(result, [{"dataset": "overview:snapshot", "page": {"next_cursor": None}}])
        self.assertEqual(attempts, 2)

    def test_jsonl_checkpoint_resumes_changes_and_preserves_removals(self):
        session_id = "tm_s_" + "a" * 40
        calls = []

        def bootstrap(resource, **params):
            calls.append((resource, params))
            if resource == "sessions":
                return {"sessions": [{"session_id": session_id}], "checkpoint": "cp-1",
                        "page": {"next_cursor": None}}
            return {"page": {"next_cursor": None}}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api.jsonl"
            with path.open("a+b") as stream:
                self.assertEqual(collect_local_api.collect(stream, bootstrap), {})

            calls.clear()

            def delta(resource, **params):
                calls.append((resource, params))
                if resource == "sessions/changes":
                    return {"changes": [{"operation": "delete", "session_id": session_id,
                                         "feed_generation": "g1", "sequence": 2}],
                            "next_checkpoint": "cp-2", "has_more": False}
                return {"page": {"next_cursor": None}}

            with path.open("a+b") as stream:
                self.assertEqual(collect_local_api.collect(stream, delta), {})

            rows = [json.loads(line) for line in path.read_text().splitlines()]

        self.assertEqual(calls[0], ("sessions/changes", {"after": "cp-1", "limit": 100}))
        self.assertFalse(any(resource == "sessions" for resource, _ in calls))
        changes = [row for row in rows if row.get("type") == "session_change"]
        self.assertEqual(changes[-1]["data"]["operation"], "delete")
        checkpoints = [row for row in rows if row.get("type") == "session_checkpoint"]
        self.assertEqual(checkpoints[-1]["checkpoint"], "cp-2")

    def test_expired_scan_restarts_without_partial_pages(self):
        calls = []
        def get(resource, **params):
            calls.append(params)
            if len(calls) == 1:
                return {'sessions': ['stale'], 'page': {'next_cursor': 'c'}}
            if len(calls) == 2:
                raise HTTPError('http://127.0.0.1', 410, 'expired', {}, None)
            return {'sessions': ['fresh'], 'page': {'next_cursor': None}}
        result = collect_local_api.pages(get, 'sessions', {'limit': 100})
        self.assertEqual([p['sessions'] for p in result], [['fresh']])

    def test_retry_honors_retry_after(self):
        attempts = 0
        def get(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise HTTPError('http://127.0.0.1', 503, 'wait', {'Retry-After': '3'}, None)
            return {'ok': True}
        with patch.object(time, 'sleep') as sleep:
            self.assertEqual(collect_local_api.retry_get(get, 'models'), {'ok': True})
        sleep.assert_called_once_with(3.0)

    def test_expired_checkpoint_rebuilds_inventory_from_a_full_snapshot(self):
        session_id = "tm_s_" + "b" * 40
        calls = []

        def get(resource, **params):
            calls.append((resource, params))
            if resource == "sessions/changes":
                raise HTTPError("http://127.0.0.1", 410, "expired", None, None)
            if resource == "sessions":
                return {"sessions": [{"session_id": session_id}], "checkpoint": "fresh-checkpoint",
                        "page": {"next_cursor": None}}
            return {"page": {"next_cursor": None}}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api.jsonl"
            path.write_text(json.dumps({"type": "session_checkpoint", "checkpoint": "expired"}) + "\n",
                            encoding="utf-8")
            with path.open("a+b") as stream:
                self.assertEqual(collect_local_api.collect(stream, get), {})
            rows = [json.loads(line) for line in path.read_text().splitlines()]

        self.assertEqual(calls[0], ("sessions/changes", {"after": "expired", "limit": 100}))
        snapshots = [row for row in rows if row.get("type") == "session_snapshot"]
        self.assertEqual(snapshots[-1]["data"]["session_id"], session_id)
        checkpoints = [row for row in rows if row.get("type") == "session_checkpoint"]
        self.assertEqual(checkpoints[-1]["mode"], "snapshot")
        self.assertEqual(checkpoints[-1]["checkpoint"], "fresh-checkpoint")

    def test_session_records_and_completions_keep_source_context(self):
        baseline = {'dataset_id': 'sessions:sessions', 'dataset_version': '1.1',
                    'id_namespace': 'generation-a', 'source_snapshot_id': 'source-a',
                    'selection_key': 'scope-a', 'snapshot_sequence': 9}
        changes = {'dataset_id': 'sessions:changes', 'dataset_version': '1.1',
                   'id_namespace': 'generation-a', 'source_snapshot_id': 'source-b',
                   'selection_key': 'scope-b'}
        def get(resource, **params):
            if resource == 'sessions':
                return {**baseline, 'sessions': [{'session_id': 's'}],
                        'checkpoint': 'opaque-cp', 'page': {'next_cursor': None}}
            if resource == 'sessions/changes':
                return {**changes, 'changes': [{'operation': 'delete', 'session_id': 's',
                                              'feed_generation': 'generation-a', 'sequence': 10}],
                        'next_checkpoint': 'opaque-next', 'has_more': False}
            return {'page': {'next_cursor': None}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'api.jsonl'
            with path.open('a+b') as stream:
                collect_local_api.collect(stream, get)
                collect_local_api.collect(stream, get)
            records = [json.loads(line) for line in path.read_text().splitlines()]
        for record in (row for row in records if row['type'] in ('session_snapshot', 'session_checkpoint', 'session_change')):
            context = baseline if record.get('type') == 'session_snapshot' or record.get('mode') == 'snapshot' else changes
            for key, value in context.items():
                self.assertEqual(record.get(key), value, (record['type'], key))


if __name__ == "__main__":
    unittest.main()


class DedicatedApiClientConfigurationTests(unittest.TestCase):
    def test_reads_only_explicit_dedicated_configured_credential(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            token = 'd' * 43
            path.write_text(json.dumps({'api_v1': {'enabled': True, 'token': token}}))
            path.chmod(0o600)
            self.assertEqual(collect_local_api.configured_token(path), token)
            path.write_text(json.dumps({'other': 'owner-token-is-not-a-fallback'}))
            with self.assertRaises(ValueError):
                collect_local_api.configured_token(path)

    def test_disabled_or_unconfigured_api_does_not_supply_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            for config in ({'enabled': False, 'token': 'd' * 43}, {'enabled': True}, {}):
                path.write_text(json.dumps({'api_v1': config}))
                path.chmod(0o600)
                with self.assertRaises(ValueError):
                    collect_local_api.configured_token(path)


class ApiClientListenerOwnershipTests(unittest.TestCase):
    def test_ambiguous_or_other_user_listener_never_receives_bearer(self):
        for owned in (False, None):
            with self.subTest(owned=owned), patch.object(collect_local_api, 'listener_owned', return_value=owned), \
                    patch.object(collect_local_api, 'build_opener') as opener:
                with self.assertRaises(ValueError):
                    collect_local_api.client('d' * 43)('overview')
                opener.return_value.open.assert_not_called()

    def test_verified_listener_precedes_request_creation(self):
        import io
        with patch.object(collect_local_api, 'listener_owned', return_value=True) as check, \
                patch.object(collect_local_api, 'build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value = io.BytesIO(b'{}')
            self.assertEqual(collect_local_api.client('d' * 43)('overview'), {})
            check.assert_called_once_with()
            opener.assert_called_once()


class DedicatedTokenFileTests(unittest.TestCase):
    def test_explicit_token_file_has_the_same_private_valid_credential_requirement(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'token'
            path.write_text('d' * 43)
            path.chmod(0o600)
            self.assertEqual(collect_local_api.dedicated_token_file(path), 'd' * 43)
            if os.name != 'nt':
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    collect_local_api.dedicated_token_file(path)
            path.chmod(0o600)
            path.write_text('invalid')
            with self.assertRaises(ValueError):
                collect_local_api.dedicated_token_file(path)


class ApiClientRequestBoundaryTests(unittest.TestCase):
    def test_replacement_listener_between_pages_never_receives_cached_bearer(self):
        import contextlib
        import io
        opener = unittest.mock.Mock()
        opener.open.side_effect = lambda *args, **kwargs: contextlib.closing(io.BytesIO(b'{}'))
        with patch.object(collect_local_api, 'listener_owned', side_effect=[True, False]) as ownership, \
                patch.object(collect_local_api, 'build_opener', return_value=opener):
            get = collect_local_api.client('d' * 43)
            self.assertEqual(get('sessions'), {})
            with self.assertRaises(ValueError):
                get('sessions', cursor='next-page')
        self.assertEqual(opener.open.call_count, 1)
        self.assertEqual(ownership.call_count, 2)

    def test_replacement_listener_before_retry_never_receives_cached_bearer(self):
        import contextlib
        import io
        from urllib.error import URLError
        opener = unittest.mock.Mock()
        opener.open.side_effect = [URLError('synthetic temporary failure'), contextlib.closing(io.BytesIO(b'{}'))]
        with patch.object(collect_local_api, 'listener_owned', side_effect=[True, False]) as ownership, \
                patch.object(collect_local_api, 'build_opener', return_value=opener), \
                patch.object(collect_local_api.time, 'sleep'):
            get = collect_local_api.client('d' * 43)
            with self.assertRaises(ValueError):
                collect_local_api.retry_get(get, 'sessions')
        self.assertEqual(opener.open.call_count, 1)
        self.assertEqual(ownership.call_count, 2)


class ApiClientMalformedConfigurationTests(unittest.TestCase):
    def test_nonobject_root_and_api_block_have_sanitized_configuration_refusal(self):
        marker = 'private-config-fixture-value'
        shapes = [[], None, marker, True, 7]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            for shape in [*shapes, *({'api_v1': value} for value in shapes)]:
                with self.subTest(shape_type=type(shape).__name__):
                    path.write_text(json.dumps(shape))
                    path.chmod(0o600)
                    with self.assertRaises(ValueError) as error:
                        collect_local_api.configured_token(path)
                    self.assertIn('Enable API v1', str(error.exception))
                    self.assertNotIn(marker, str(error.exception))

    def test_cli_handles_malformed_block_before_client_or_output_creation(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / 'settings.json'
            output = Path(directory) / 'output.jsonl'
            settings.write_text(json.dumps({'api_v1': ['private-config-fixture-value']}))
            settings.chmod(0o600)
            stderr = io.StringIO()
            with patch.object(sys, 'argv', ['client', '--settings-file', str(settings), '--output', str(output)]), \
                    patch.object(collect_local_api, 'client') as client, contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as error:
                    collect_local_api.main()
            self.assertEqual(error.exception.code, 1)
            self.assertIn('Enable API v1', stderr.getvalue())
            self.assertNotIn('private-config-fixture-value', stderr.getvalue())
            self.assertNotIn('Traceback', stderr.getvalue())
            client.assert_not_called()
            self.assertFalse(output.exists())
