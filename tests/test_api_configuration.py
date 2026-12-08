"""Opt-in API ownership, private configuration and lifecycle contracts."""

import contextlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest import mock

import meter
from tests.meter_support import LocalApiHttpBase

CLIENT_TOKEN = 'c' * 43


def enabled_config(labels=False):
    return {'enabled': True, 'token': CLIENT_TOKEN,
            'labels': {'allow_local_labels': labels}}


class ApiConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'settings.json'

    def test_missing_config_is_disabled_without_creating_files(self):
        from token_meter.app_helpers import api_config
        config, error = api_config.load_api_config(self.path, owner_token='o' * 43)
        self.assertFalse(config['enabled'])
        self.assertFalse(error)
        self.assertFalse(self.path.exists())

    def test_private_idempotent_write_preserves_other_settings(self):
        from token_meter.app_helpers import api_config
        self.path.write_text(json.dumps({'unrelated': {'value': 7}}))
        result = api_config.update(enabled_config(), self.path, owner_token='o' * 43,
                                   lock=meter._settings_file_lock, writer=meter.write_settings_json)
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['changed'])
        self.assertNotIn(CLIENT_TOKEN, json.dumps(result))
        self.assertEqual(json.loads(self.path.read_text())['unrelated'], {'value': 7})
        if os.name != 'nt':
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        before = self.path.stat().st_mtime_ns
        again = api_config.update(enabled_config(), self.path, owner_token='o' * 43,
                                  lock=meter._settings_file_lock, writer=meter.write_settings_json)
        self.assertFalse(again['changed'])
        self.assertEqual(before, self.path.stat().st_mtime_ns)

    def test_invalid_or_owner_token_configuration_fails_closed(self):
        from token_meter.app_helpers import api_config
        for invalid in ({'enabled': True}, {'enabled': 'yes'}, {'enabled': True, 'token': 'o' * 43},
                        {'enabled': True, 'token': CLIENT_TOKEN, 'unexpected': True},
                        {'labels': {'allow_local_labels': 'true'}}):
            with self.subTest(invalid=list(invalid)):
                self.path.write_text(json.dumps({'api_v1': invalid}))
                self.path.chmod(0o600)
                config, error = api_config.load_api_config(self.path, owner_token='o' * 43)
                self.assertFalse(config['enabled'])
                self.assertTrue(error)
                self.assertNotIn(CLIENT_TOKEN, str(error))

    def test_all_later_settings_writes_keep_secret_private_in_temporary_file(self):
        from token_meter.app_helpers import api_config
        seen = []
        real_replace = os.replace
        def replace(source, target):
            seen.append(stat.S_IMODE(os.stat(source).st_mode))
            real_replace(source, target)
        with mock.patch.object(os, 'replace', side_effect=replace):
            meter.write_settings_json(str(self.path), {'api_v1': enabled_config(), 'name': 'Zażółć'})
        self.assertTrue(seen)
        if os.name != 'nt':
            self.assertEqual(seen, [0o600])
        self.assertEqual(json.loads(self.path.read_text())['name'], 'Zażółć')


class ApiOptInHttpTests(LocalApiHttpBase):
    def enable(self, labels=False):
        self.settings.write_text(json.dumps({'api_v1': enabled_config(labels)}))
        self.settings.chmod(0o600)

    def test_disabled_api_has_no_database_or_worker(self):
        for path in ('/api/v1/schema', '/api/v1/settings', '/api/v1/budgets', '/api/v1/unknown'):
            self.assertEqual(self.request('GET', path)[0], 404, path)
        self.assertFalse((self.tmp / 'session-api-state.sqlite3').exists())
        self.assertIsNone(meter._local_read_service.worker)
        self.assertEqual(self.request('GET', '/settings/api-v1')[0], 200)

    def test_dedicated_token_only_reads_api_and_never_owner_routes(self):
        self.enable()
        status, result, text = self.request('GET', '/api/v1/settings', bearer=CLIENT_TOKEN)
        self.assertEqual(status, 200, text)
        self.assertTrue(result['token_configured'])
        self.assertNotIn(CLIENT_TOKEN, text)
        self.assertNotIn(self.token, text)
        for path in ('/state', '/menubar', '/settings/api-v1'):
            self.assertEqual(self.request('GET', path, bearer=CLIENT_TOKEN)[0], 401, path)
        for path in ('/settings/api-v1', '/api/v1/budgets', '/api/v1/cost-discounts', '/settings/api-token/rotate'):
            self.assertIn(self.request('POST', path, {'enabled': False}, bearer=CLIENT_TOKEN)[0], (401, 403), path)
        self.assertEqual(self.request('GET', '/api/v1/settings')[0], 401)

    def test_owner_can_configure_while_api_off_but_cannot_read_secret_back(self):
        status, result, text = self.request('POST', '/settings/api-v1', enabled_config(),
                                          bearer=False, cookie=True, action=True)
        self.assertEqual(status, 200, text)
        self.assertNotIn(CLIENT_TOKEN, text)
        self.assertTrue(result['changed'])
        self.assertTrue(self.request('GET', '/settings/api-v1')[1]['token_configured'])
        self.assertEqual(self.request('POST', '/settings/api-v1', {'enabled': False}, action=False)[0], 403)

    def test_enabled_compatibility_reads_and_writes_use_separate_credentials(self):
        self.enable()
        with mock.patch.object(meter, 'refresh_cross_session_state', return_value={}):
            status, result, _ = self.request('POST', '/api/v1/budgets', {'thresholds': [50, 100]})
        self.assertEqual(status, 200, result)
        status, result, _ = self.request('GET', '/api/v1/budgets', bearer=CLIENT_TOKEN)
        self.assertEqual(status, 200, result)
        self.assertEqual(result['budgets']['thresholds'], [50, 100])
        self.assertEqual(self.request('GET', '/api/v1/budgets')[0], 401)

    def test_token_rotation_is_independent_of_dashboard_session(self):
        self.enable()
        self.assertEqual(self.request('GET', '/api/v1/settings', bearer=CLIENT_TOKEN)[0], 200)
        self.settings.write_text(json.dumps({'api_v1': dict(enabled_config(), token='n' * 43)}))
        self.assertEqual(self.request('GET', '/api/v1/settings', bearer=CLIENT_TOKEN)[0], 401)
        self.assertEqual(self.request('GET', '/api/v1/settings', bearer='n' * 43)[0], 200)
        self.assertEqual(self.request('GET', '/updates/status', bearer=False, cookie=True)[0], 200)

    def test_disable_stops_service_and_retains_identity_store(self):
        self.enable()
        self.assertEqual(self.request('GET', '/api/v1/schema', bearer=CLIENT_TOKEN)[0], 200)
        worker = meter._local_read_service.worker
        self.assertIsNotNone(worker)
        path = Path(worker.feed.path)
        self.assertTrue(path.exists())
        self.request('POST', '/settings/api-v1', {'enabled': False}, action=True)
        self.assertIsNone(meter._local_read_service.worker)
        self.assertTrue(path.exists())
        self.assertEqual(self.request('GET', '/api/v1/settings', bearer=CLIENT_TOKEN)[0], 404)

    def test_local_labels_require_config_permission_before_any_source_read(self):
        self.enable()
        with mock.patch.object(meter._local_read_api, 'git', side_effect=AssertionError('must not read')):
            status, _, _ = self.request('GET', '/api/v1/git?view=branches&profile=local_labels', bearer=CLIENT_TOKEN)
        self.assertEqual(status, 403)


class ApiRevocationConcurrencyTests(unittest.TestCase):
    def test_configuration_reads_are_serialized_with_revocation(self):
        from token_meter.web.api_service import ApiService
        import threading
        first_entered, release_first, second_entered = threading.Event(), threading.Event(), threading.Event()
        calls = []
        def settings():
            calls.append(1)
            if len(calls) == 1:
                first_entered.set()
                self.assertTrue(release_first.wait(5))
            else:
                second_entered.set()
            return {'enabled': False, 'token': '', 'labels': {'allow_local_labels': False}}, None
        api = mock.Mock()
        api.session_pages.lock = threading.RLock()
        api.work_lock = threading.RLock()
        service = ApiService(settings=settings, feed=mock.Mock(), api=lambda: api)
        first = threading.Thread(target=service.refresh)
        second = threading.Thread(target=service.refresh)
        first.start()
        self.assertTrue(first_entered.wait(5))
        second.start()
        self.assertFalse(second_entered.wait(0.05))
        release_first.set()
        first.join(5)
        second.join(5)
        self.assertTrue(second_entered.is_set())
        self.assertFalse(first.is_alive() or second.is_alive())

    def test_owner_can_repair_invalid_config_without_losing_other_settings(self):
        from token_meter.app_helpers import api_config
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.write_text(json.dumps({'unrelated': 7, 'api_v1': {'enabled': 'bad'}}))
            result = api_config.update(enabled_config(), path, owner_token='o' * 43,
                                       lock=meter._settings_file_lock, writer=meter.write_settings_json)
            self.assertTrue(result['enabled'], result)
            self.assertEqual(json.loads(path.read_text())['unrelated'], 7)

    @unittest.skipIf(os.name == 'nt', 'POSIX private file modes')
    def test_unchanged_loose_mode_configuration_reports_disabled_effective_state(self):
        from token_meter.app_helpers import api_config
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.write_text(json.dumps({'api_v1': enabled_config()}))
            path.chmod(0o644)
            result = api_config.update(enabled_config(), path, owner_token='o' * 43,
                                       lock=meter._settings_file_lock, writer=meter.write_settings_json)
            self.assertFalse(result['changed'])
            self.assertFalse(result['enabled'])
            self.assertEqual(result['reason'], 'configuration_permissions')


class ApiLabelPolicyHttpTests(LocalApiHttpBase):
    def setUp(self):
        super().setUp()
        from token_meter.web.read_api import ReadAPI
        self.feed = meter._local_read_feed
        self.feed.reconcile([])
        self.api = meter._local_read_api
        self.git_payload = {'ok': True, 'overall': {}, 'project_rows': [{'project': '/tmp/repo', 'commits': 1}],
                            'branches': {'available': True, 'rows': [{'project': '/tmp/repo', 'branch': 'feature/readable', 'commits': 1}]}}
        patcher = mock.patch.object(self.api, 'git', return_value=self.git_payload)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_policy(True)

    def set_policy(self, allowed):
        self.settings.write_text(json.dumps({'api_v1': enabled_config(allowed)}))
        self.settings.chmod(0o600)

    def test_git_default_omits_names_and_opt_in_returns_readable_names_with_same_ids(self):
        status, default, _ = self.request('GET', '/api/v1/git?view=branches', bearer=CLIENT_TOKEN)
        self.assertEqual(status, 200, default)
        status, labeled, _ = self.request('GET', '/api/v1/git?view=branches&profile=local_labels', bearer=CLIENT_TOKEN)
        self.assertEqual(status, 200, labeled)
        self.assertNotIn('branch', default['branches'][0])
        self.assertNotIn('project', default['branches'][0])
        self.assertEqual(labeled['branches'][0]['project'], 'repo')
        self.assertEqual(labeled['branches'][0]['branch'], 'feature/readable')
        self.assertEqual(default['branches'][0]['branch_id'], labeled['branches'][0]['branch_id'])

    def test_revocation_rejects_labeled_cursor_and_reenable_expires_old_pinned_scan(self):
        self.feed.reconcile([{'id': str(i), 'provider': 'codex', 'client': 'codex', 'path': '/tmp/'+str(i),
                              'tokens': 2, 'availability': {'tokens': True}, 'mtime': 1700000000} for i in range(2)])
        _, page, _ = self.request('GET', '/api/v1/sessions?profile=local_labels&limit=1', bearer=CLIENT_TOKEN)
        cursor = page['page']['next_cursor']
        self.assertTrue(cursor)
        self.set_policy(False)
        self.assertEqual(self.request('GET', '/api/v1/sessions?profile=local_labels&limit=1&cursor='+cursor,
                                      bearer=CLIENT_TOKEN)[0], 403)
        self.set_policy(True)
        self.assertEqual(self.request('GET', '/api/v1/sessions?profile=local_labels&limit=1&cursor='+cursor,
                                      bearer=CLIENT_TOKEN)[0], 410)

    def test_configured_token_cannot_log_into_dashboard_or_mutate_owner_compatibility_api(self):
        headers = {meter._local_auth.AUTH_HEADER: CLIENT_TOKEN}
        self.assertEqual(self.request('POST', '/auth', bearer=False, headers=headers)[0], 401)
        self.assertEqual(self.request('POST', '/api/v1/api-token/rotate', bearer=CLIENT_TOKEN)[0], 401)
        self.assertEqual(self.request('POST', '/api/v1/cost-discounts', {'ops': []}, bearer=CLIENT_TOKEN)[0], 401)


class ApiStartupTests(LocalApiHttpBase):
    def test_main_does_not_start_feed_or_open_database_when_config_is_missing(self):
        import io
        with mock.patch.object(meter, 'serve_local') as serve, \
                mock.patch.object(meter, 'refresh_installed_agent_skills'), \
                mock.patch.object(meter, '_matched_pace_persist', False), \
                mock.patch.object(meter, '_notification_persist', False), \
                mock.patch.object(meter, '_parallel_index_enabled', False), \
                contextlib.redirect_stdout(io.StringIO()):
            meter.main()
        self.assertIsNone(meter._local_read_service.worker)
        self.assertFalse(self.feed_path.exists())
        self.assertEqual(len(serve.call_args.kwargs['background']), 4)

    def test_disable_and_reenable_preserve_namespace_without_retaining_scan_pages(self):
        self.settings.write_text(json.dumps({'api_v1': enabled_config()}))
        self.settings.chmod(0o600)
        _, initial, _ = self.request('GET', '/api/v1/schema', bearer=CLIENT_TOKEN)
        self.assertTrue(initial['id_namespace'])
        self.request('POST', '/settings/api-v1', {'enabled': False}, action=True)
        self.assertIsNone(meter._local_read_service.worker)
        self.request('POST', '/settings/api-v1', {'enabled': True}, action=True)
        _, restored, _ = self.request('GET', '/api/v1/schema', bearer=CLIENT_TOKEN)
        self.assertEqual(initial['id_namespace'], restored['id_namespace'])


class ApiResponseLockTests(unittest.TestCase):
    def test_a_slow_response_does_not_block_disabling_the_service(self):
        import threading
        from urllib.parse import urlparse
        from token_meter.web.api_http import ApiHttpMixin
        from token_meter.web.api_service import ApiService
        from token_meter.web import read_api
        config = [enabled_config()]
        sent, release, disabled = threading.Event(), threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            feed = meter.SessionFeed(Path(directory) / 'feed.sqlite3')
            api = mock.Mock()
            api.session_pages.lock = threading.RLock()
            api.work_lock = threading.RLock()
            service = ApiService(settings=lambda: (config[0], None), feed=lambda: feed, api=lambda: api)
            self.addCleanup(service.close)
            class Handler(ApiHttpMixin):
                headers = {'Authorization': 'Bearer ' + CLIENT_TOKEN}
                _api_app = mock.Mock(_local_read_service=service, _read_api=read_api)
                def _api_origin_allowed(self):
                    return True
                def _api_get_response(self, parsed):
                    return 200, b'{}', {}
                def _send_api_result(self, response):
                    sent.set()
                    release.wait(5)
            request = threading.Thread(target=lambda: Handler()._api_get(urlparse('/api/v1/settings')))
            request.start()
            self.assertTrue(sent.wait(5))
            config[0] = {'enabled': False, 'token': '', 'labels': {'allow_local_labels': False}}
            revocation = threading.Thread(target=lambda: (service.refresh(), disabled.set()))
            revocation.start()
            try:
                self.assertTrue(disabled.wait(2), 'socket delivery must not retain the policy lock')
            finally:
                release.set()
                request.join(5)
                revocation.join(5)


class ApiWorkerFailureTests(unittest.TestCase):
    def test_thread_start_failure_does_not_break_owner_service_or_leak_details(self):
        import threading
        from token_meter.web.api_service import ApiService
        api = mock.Mock()
        api.session_pages.lock = threading.RLock()
        api.work_lock = threading.RLock()
        service = ApiService(settings=lambda: (enabled_config(), None), feed=mock.Mock(), api=lambda: api)
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('private-start-detail')):
            service.refresh()
            status = service.public_settings()
        self.assertFalse(status['ready'])
        self.assertEqual(status['state'], 'unavailable')
        self.assertNotIn('private-start-detail', json.dumps(status))
        self.assertIsNone(service.worker)
        service.close()
