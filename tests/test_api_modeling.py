"""Behavioral contracts for portable API records; no live process or user data."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from token_meter.web.read_api import ReadAPI
from token_meter.web.session_feed import SessionFeed


class ApiModelingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.feed = SessionFeed(Path(directory.name) / 'feed.sqlite3')
        self.addCleanup(self.feed.close)
        self.rows = [dict(id=str(i), provider='codex', runtime='Codex', client='codex',
                          path='/fixture/' + str(i), models=['gpt-5'], tokens=10,
                          mtime=1700000000, availability={'tokens': True}) for i in range(3)]
        self.feed.reconcile(self.rows, sources=self.rows, now=1700000001)
        self.cross = {'generated_at': 1700000001, 'pricing_revision': 'p_test',
                      'model_stats': {'models': [{'model': 'gpt-5', 'runtime': 'Codex',
                                                 'daily': [{'day': '2023-11-14', 'cost': 1.0}]}]},
                      'capabilities': {'items': [{'id': 'skill:codex:s', 'name': 's', 'runtime': 'codex',
                                                 'type': 'skill', 'plugin_id': 'p', 'used': True}],
                                       'control_groups': [{'control_type': 'skill_pack', 'plugin_id': 'p',
                                                           'runtime': 'codex', 'members': ['s'], 'member_ids': ['skill:codex:s']}]}}
        self.work_payload = {'settings': {'supported': True, 'enabled': True, 'areas': []},
                             'status': {'state': 'running', 'labels': 10, 'pending': 1},
                             'insights': {'areas': [], 'grain': 'day', 'months': ['2023-11-14'],
                                          'breakdown': {'overall': {'requests': 2}, 'work_type': []},
                                          'rhythm': {'available': True, 'cells': []}}}
        self.api = ReadAPI(self.feed, cross=lambda: self.cross, discovery_failures=list,
                           session_state=lambda _: {'executions': []}, git=lambda *_: {},
                           work=lambda *_: (self.work_payload, 200),
                           work_sessions=lambda _: ({'sessions': [], 'total': 70, 'spend': 10,
                                                     'truncated': True}, 200),
                           goals=lambda *_: {'goals': []}, quotas=list,
                           health=lambda: {'runtime_ids': ['codex']}, pricing=lambda: {'models': []},
                           compare=lambda *_: {})

    def get(self, route, **query):
        status, raw, headers = self.api.response('/api/v1/' + route, urlencode(query))
        self.assertEqual(status, 200, raw)
        return json.loads(raw), headers

    def test_model_days_have_namespace_selection_and_dataset_identity(self):
        first, _ = self.get('models', view='model_days', limit=1)
        self.assertEqual(first.get('dataset_id'), 'usage:model_days')
        self.assertTrue(first.get('id_namespace'))
        self.assertEqual(first['update_mode'], 'replaceable_snapshot')
        self.assertEqual(first['selection']['view'], 'model_days')
        second, _ = self.get('models', view='model_days', limit=100)
        self.assertEqual(first['selection_key'], second['selection_key'])
        self.assertEqual(first['source_snapshot_id'], second['source_snapshot_id'])
        self.assertNotIn('deployment_id', first)

    def test_inventory_scan_survives_updates_and_preserves_baseline(self):
        first, _ = self.get('sessions', limit=1)
        self.feed.reconcile([dict(row, tokens=30) for row in self.rows], sources=self.rows, now=1700000010)
        second, _ = self.get('sessions', limit=1, cursor=first['page']['next_cursor'])
        self.assertEqual(second['sessions'][0]['usage']['total_tokens'], 10)
        self.assertEqual(first['source_snapshot_id'], second['source_snapshot_id'])
        third, _ = self.get('sessions', limit=1, cursor=second['page']['next_cursor'])
        self.assertTrue(third['checkpoint'])
        self.assertEqual(len(self.feed.changes(third['checkpoint'], limit=100)['changes']), 3)

    def test_session_model_ids_match_aggregate_model_ids(self):
        sessions, _ = self.get('sessions')
        models, _ = self.get('models')
        self.assertEqual(sessions['sessions'][0]['model_ids'], [models['rows'][0]['model_id']])

    def test_plugin_members_have_joinable_capability_ids(self):
        result, _ = self.get('capabilities')
        plugin = next(row for row in result['items'] if row['type'] == 'plugin')
        skill = next(row for row in result['items'] if row['type'] == 'skill')
        self.assertEqual(plugin['member_capability_ids'], [skill['capability_id']])

    def test_work_status_uses_real_dashboard_status_shape(self):
        work, _ = self.get('work')
        self.assertTrue(work['status']['supported'])
        self.assertTrue(work['status']['enabled'])
        self.assertIsNotNone(work['as_of'])

    def test_work_views_reuse_aggregate_and_expose_breakdown(self):
        with patch.object(self.api, 'work', wraps=self.api.work) as build:
            self.get('work')
            breakdown, _ = self.get('work', view='breakdown')
            self.assertEqual(breakdown['breakdown']['overall']['requests'], 2)
            self.assertEqual(build.call_count, 1)

    def test_work_drilldown_discloses_source_truncation(self):
        work, _ = self.get('work', view='sessions')
        self.assertEqual(work['source_limit'], 50)
        self.assertEqual(work['total'], 70)
        self.assertTrue(work['coverage']['source_truncated'])

    def test_schema_describes_emitted_session_fields_and_nesting(self):
        schema, _ = self.get('schema')
        dataset = schema['datasets']['sessions:sessions']
        session, _ = self.get('sessions')
        declared = set(dataset['fields']) | set(dataset['dimensions'])
        self.assertFalse(set(session['sessions'][0]) - declared)
        self.assertFalse(dataset['dimensions']['session_id']['nullable'])
        self.assertIn('properties', dataset['fields']['usage'])
        self.assertEqual(schema['polling']['recommended_interval_seconds'], 30)

    def test_redacted_session_models_stay_distinct_and_match_changes(self):
        names = ['arn:aws:bedrock:region:123456789012:profile/' + ('x' * 140) + tail for tail in ('a', 'b')]
        rows = [dict(row, models=[names[i % 2]]) for i, row in enumerate(self.rows)]
        checkpoint = self.feed.checkpoint(self.feed.snapshot().sequence)
        self.feed.reconcile(rows, sources=rows, now=1700000010)
        sessions, _ = self.get('sessions')
        ids = {row['model_ids'][0] for row in sessions['sessions']}
        self.assertEqual(ids, {self.feed.public_id('tm_m', model) for model in names})
        changes = self.feed.changes(checkpoint, limit=100)
        self.assertEqual({row['session']['model_ids'][0] for row in changes['changes']}, ids)

    def test_long_work_model_ids_match_usage_without_collapsing(self):
        name = 'arn:aws:bedrock:region:123456789012:profile/' + 'x' * 180
        self.work_payload['insights']['model_scorecard'] = [{'model': name, 'runtime': 'Codex', 'tasks': 1}]
        result, _ = self.get('work', view='models')
        self.assertEqual(result['scorecard'][0]['model_id'], self.feed.public_id('tm_m', name))
        self.assertIsNone(result['scorecard'][0]['model'])

    def test_expired_inventory_scan_requires_restart_and_query_binding(self):
        first, _ = self.get('sessions', limit=1)
        cursor = first['page']['next_cursor']
        status, _, _ = self.api.response('/api/v1/sessions', urlencode({'cursor': cursor, 'limit': 2}))
        self.assertEqual(status, 400)
        for entry in self.api.session_pages.entries.values():
            entry['expires'] = 0
        status, _, _ = self.api.response('/api/v1/sessions', urlencode({'cursor': cursor, 'limit': 1}))
        self.assertEqual(status, 410)
        status, raw, _ = self.api.response('/api/v1/sessions', 'limit=1', 'W/"' + first['revision'] + '"')
        self.assertEqual(status, 200)
        self.assertNotEqual(json.loads(raw)['scan_id'], first['scan_id'])

    def test_full_work_source_export_keeps_distinct_unmatched_forks(self):
        from token_meter.domain.work import find_sessions
        rows = [dict(id='shared', path='/private/fork-' + str(i), project='p', provider='codex', runtime='Codex',
                     start='2023-11-14 10:00', cost=1.0, model_stats=[{'model': 'gpt-5', 'cost': 1}],
                     _day_cost={'2023-11-14': 1}, _work_turn_days=['2023-11-14']) for i in range(70)]
        data = find_sessions(rows, {}, lambda _: '', [{'name': 'A'}], lambda *_: 1, {},
                             months='30d', today='2023-11-14', limit=None,
                             record_key_for=lambda value: self.feed.public_id('tm_wr', value))
        self.assertEqual(len(data['sessions']), 70)
        self.api.work_sessions = lambda _: (data, 200)
        exported = []
        query = {'view': 'sessions', 'limit': 100}
        while True:
            result, _ = self.get('work', **query)
            exported.extend(result['sessions'])
            if not result['page']['next_cursor']:
                break
            query['cursor'] = result['page']['next_cursor']
        self.assertEqual(len({r['record_key'] for r in exported}), 70)
        self.assertTrue(all(r['session_id'] is None for r in exported))
        self.assertFalse(result['coverage']['source_truncated'])
        self.assertIsNone(result['source_limit'])
        self.assertNotIn('/private', json.dumps(exported))

    def test_work_label_profile_does_not_leak_into_default_cache(self):
        self.work_payload['insights'].update(areas=['Sensitive area'], allocation=[{
            'month': '2023-11-14', 'spend': {'Sensitive area': 2}, 'spend_total': 2}])
        local, _ = self.get('work', view='trend', profile='local_labels')
        default, _ = self.get('work', view='trend')
        self.assertIn('Sensitive area', json.dumps(local))
        self.assertNotIn('Sensitive area', json.dumps(default))

    def test_work_status_keeps_numeric_pacing_and_model_change(self):
        self.work_payload['settings']['rate_per_minute'] = 20
        self.work_payload['status']['model_change'] = True
        result, _ = self.get('work/status')
        self.assertEqual(result['settings']['rate_per_minute'], 20)
        self.assertIs(result['status']['model_change'], True)

    def test_selection_does_not_echo_private_model_or_area_filters(self):
        raw_model = 'arn:aws:bedrock:region:123456789012:profile/private'
        self.cross['model_stats']['models'][0]['model'] = raw_model
        result, _ = self.get('models', model=raw_model)
        self.assertNotIn('123456789012', json.dumps(result))
        self.assertEqual(result['selection']['model_id'], self.feed.public_id('tm_m', raw_model))
        work, _ = self.get('work', view='sessions', area='Sensitive taxonomy')
        self.assertNotIn('Sensitive taxonomy', json.dumps(work))

    def test_changes_feed_rejects_ignored_cursor(self):
        checkpoint = self.feed.checkpoint(self.feed.snapshot().sequence)
        status, _, _ = self.api.response('/api/v1/sessions/changes', urlencode({'after': checkpoint, 'cursor': 'x'}))
        self.assertEqual(status, 400)

    def test_replacement_namespace_invalidates_aggregate_etag(self):
        self.cross['spend'] = {'days': [{'day': '2023-11-14', 'cost': 1.0}]}
        first, headers = self.get('spend')
        status, _, _ = self.api.response('/api/v1/spend', '', headers['ETag'])
        self.assertEqual(status, 304)
        replacement = SessionFeed(self.feed.path + '.replacement')
        self.addCleanup(replacement.close)
        replacement.reconcile(self.rows, sources=self.rows, now=1700000001)
        self.api.feed = replacement
        status, raw, _ = self.api.response('/api/v1/spend', '', headers['ETag'])
        self.assertEqual(status, 200)
        self.assertNotEqual(json.loads(raw)['id_namespace'], first['id_namespace'])

    def test_work_rejects_session_only_area_and_ignored_cursor(self):
        for view in ('summary', 'models', 'breakdown', 'rhythm', 'effort_by_model', 'pushback_trend', 'agent_trend'):
            for query in ({'view': view, 'area_id': 'tm_w_fake'}, {'view': view, 'cursor': 'garbage'}):
                status, _, _ = self.api.response('/api/v1/work', urlencode(query))
                self.assertEqual(status, 400, query)

    def test_work_ambiguous_logical_forks_are_not_linked_to_last_session(self):
        forks = [dict(self.rows[0], id='shared', physical_trace_id='fork-' + str(i),
                      path='/fixture/fork-' + str(i)) for i in range(2)]
        self.feed.reconcile(forks, sources=forks, now=1700000010)
        self.assertEqual(len(self.feed.snapshot().rows), 2)
        self.api.work_sessions = lambda _: ({'sessions': [
            {'session': 'shared', 'runtime': 'Codex', '_record_key': self.feed.public_id('tm_wr', str(i))}
            for i in range(2)]}, 200)
        result, _ = self.get('work', view='sessions')
        self.assertTrue(all(row['session_id'] is None for row in result['sessions']))
        self.assertEqual(len({row['record_key'] for row in result['sessions']}), 2)

    def test_work_setup_keeps_real_progress_and_safe_failure_stage(self):
        self.work_payload['status']['setup'] = {
            'state': 'failed', 'reason': 'network', 'done_bytes': 123, 'total_bytes': 456,
            'needed_bytes': 789, 'attempts': 2, 'failed_during': 'downloading_model',
            'managed': True, 'ollama_version': '0.34.4', 'detail': '/private/error token'}
        result, _ = self.get('work/status')
        setup = result['status']['setup']
        for key in ('done_bytes', 'total_bytes', 'needed_bytes', 'attempts', 'failed_during'):
            self.assertEqual(setup[key], self.work_payload['status']['setup'][key])
        self.assertNotIn('detail', setup)
        self.assertNotIn('/private', json.dumps(result))

    def test_real_work_breakdown_preserves_unjudged_tasks(self):
        from token_meter.domain.work import build_work_insights
        rows = [dict(id='a', runtime='Codex', provider='codex', cost=1,
                     start='2023-11-14 10:00', _day_cost={'2023-11-14': 1},
                     _work_turn_days=['2023-11-14'], model_stats=[{'model': 'gpt-5', 'cost': 1}])]
        insights = build_work_insights(rows, {'a': {'work_type': 'debug'}},
                                      lambda key: key.split('\0')[0], [{'name': 'A'}],
                                      lambda *_: 1, months='30d', today='2023-11-14')
        self.assertGreater(insights['breakdown']['overall']['outcomes']['unjudged'], 0)
        self.work_payload['insights'] = insights
        result, _ = self.get('work', view='breakdown')
        self.assertEqual(result['breakdown']['overall']['outcomes'], insights['breakdown']['overall']['outcomes'])

    def test_large_breakdown_model_rows_are_paged_without_loss(self):
        import datetime
        from token_meter.domain.work import _breakdown
        from token_meter.web.session_feed import PAGE_BYTES, encode
        requests, tasks = [], []
        work_types = ('feature', 'debug', 'refactor', 'test', 'review', 'plan', 'explore', 'ops', 'docs', 'other')
        for model in range(8):
            for work_type in work_types:
                for week in range(23):
                    session = object()
                    day = (datetime.date(2026, 7, 6) + datetime.timedelta(weeks=week)).isoformat()
                    requests.append({'model': 'model-' + str(model), 'runtime': 'Codex', 'work_type': work_type,
                                     'day': day, 'session': session, 'cost': 1.0 + model * .3 + week * .1 + len(work_type) * .05,
                                     'model_calls': week % 7 + 1, 'next_labeled': True, 'next_pushback': week % 7 == 0})
                    tasks.append({'model': 'model-' + str(model), 'runtime': 'Codex', 'work_type': work_type,
                                  'session': session, 'cost': requests[-1]['cost'],
                                  'outcome': 'ended_on_pushback' if week % 7 == 0 else 'accepted'})
        self.work_payload['insights'] = {'breakdown': _breakdown(requests, tasks), 'grain': 'month',
                                         'months': ['2026-07', '2026-08', '2026-09', '2026-10', '2026-11', '2026-12']}
        from token_meter.web.work_read import all_views
        unpaged = all_views(self.work_payload, '6', '', self.feed)[('breakdown', False)]
        self.assertGreater(len(encode(unpaged)), PAGE_BYTES)
        found, snapshots = [], set()
        query = {'view': 'breakdown', 'limit': 100}
        while True:
            result, _ = self.get('work', **query)
            self.assertLessEqual(len(encode(result)), PAGE_BYTES)
            self.assertEqual(result['collections'][0]['path'], '/breakdown/models')
            found.extend(row['model_id'] for row in result['breakdown']['models'])
            snapshots.add(result['source_snapshot_id'])
            if result['page']['next_cursor'] is None:
                break
            query['cursor'] = result['page']['next_cursor']
        self.assertEqual(len(found), 8)
        self.assertEqual(len(set(found)), 8)
        self.assertEqual(len(snapshots), 1)

    def test_each_paged_work_model_collection_keeps_one_source_snapshot(self):
        models = [{'model': 'model-' + str(i), 'runtime': 'Codex', 'overall': {}, 'work_type': [],
                   'agent_trend': {'grain': 'week', 'points': []}, 'efforts': [], 'rows': [], 'verdicts': [],
                   'weeks': []} for i in range(2)]
        self.work_payload['insights'].update(
            breakdown={'overall': {}, 'work_type': [], 'models': models, 'agent_trend': {}},
            effort_by_model={'models': models}, rework={'weekly_by_model': models})
        catalog, _ = self.get('schema')
        operation = next(op for op in catalog['operations'] if op['path'] == '/api/v1/work')
        for view, key in (('breakdown', 'models'), ('effort_by_model', 'models'),
                          ('pushback_trend', 'weekly_by_model'), ('agent_trend', 'models')):
            query = {'view': view, 'limit': 1}
            found, snapshots = [], set()
            while True:
                result, _ = self.get('work', **query)
                descriptor = result['collections'][0]
                self.assertEqual(descriptor['path'], '/' + view + '/' + key)
                self.assertEqual(descriptor['dataset_id'], 'work:' + view + '_models')
                self.assertIn(descriptor['dataset_id'], catalog['datasets'])
                self.assertIn(view, operation['parameters']['cursor']['applies_to_views'])
                snapshots.add(result['source_snapshot_id'])
                found.extend(row['model_id'] for row in result[view][key])
                if not result['page']['next_cursor']:
                    break
                query['cursor'] = result['page']['next_cursor']
            self.assertEqual(len(set(found)), 2)
            self.assertEqual(len(snapshots), 1)
