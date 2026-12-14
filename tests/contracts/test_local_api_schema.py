"""The real API catalog and representative records agree with the checked-in contract."""

import json
import os
from pathlib import Path
import unittest

from tests import test_api_modeling as fixtures
from tests.contracts import api_v1_compat as compat
from token_meter.web import read_api, read_context, read_schema
from token_meter.web.session_feed import encode

SNAPSHOT = Path(__file__).with_name('api_v1_schema.snapshot.json')
ROOT = Path(__file__).resolve().parents[2]


def contract(api):
    # Exercise the running schema builder; exclude only runtime IDs, never a second catalog implementation.
    data = api._resource('schema', '/api/v1/schema', {})
    data['runtime_ids'] = []
    return data


def check_value(test, value, declaration, catalog):
    if value is None:
        test.assertTrue(declaration.get('nullable', True), declaration)
        return
    if '$ref' in declaration:
        target = declaration['$ref'].split('/')[-1]
        declaration = catalog['types'][target]
    kind = declaration.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'boolean': bool,
             'number': (float, int), 'integer': int}
    if kind in types:
        test.assertIsInstance(value, types[kind], declaration)
        if kind in ('number', 'integer'):
            test.assertNotIsInstance(value, bool)
    if 'enum' in declaration:
        test.assertIn(value, declaration['enum'])
    if isinstance(value, dict) and 'properties' in declaration:
        for key, child in value.items():
            test.assertIn(key, declaration['properties'], key)
            check_value(test, child, declaration['properties'][key], catalog)
    if isinstance(value, list) and 'items' in declaration:
        for child in value:
            check_value(test, child, declaration['items'], catalog)


class LocalApiSchemaContractTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ApiModelingTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.catalog = contract(self.fixture.api)

    def test_catalog_preserves_supported_v1_contract(self):
        findings = compat.compare_catalogs(json.loads(SNAPSHOT.read_text()), self.catalog)
        self.assertFalse(findings, '\n'.join(findings) +
                         '\nPreserve v1 behavior; regeneration cannot authorize a break. '
                         'For a compatible support-floor refresh: ' + compat.REGENERATE)

    def test_full_measure_semantics_preserve_supported_meanings(self):
        baseline = json.loads(SNAPSHOT.with_name(compat.MEASURES_NAME).read_text())
        findings = compat.compare_measures(baseline, read_schema.MEASURES)
        self.assertFalse(findings, '\n'.join(findings))

    def test_budget_write_schema_accepts_every_budget_runtime(self):
        from token_meter.app_helpers.common import BUDGET_PROVIDERS
        allowed = read_schema._BUDGET_BODY['properties']['allocations']['propertyNames']['enum']
        # GET returns one allocation per budget runtime; PUT must accept the same keys.
        self.assertEqual(set(allowed), set(BUDGET_PROVIDERS))

    def test_declared_and_emitted_dataset_versions_agree(self):
        versions = {dataset['schema_version'] for dataset in self.catalog['datasets'].values()
                    if 'schema_version' in dataset}
        self.assertEqual(versions, {read_context.DATASET_VERSION})
        response, _ = self.fixture.get('sessions')
        self.assertEqual(response['dataset_version'], read_context.DATASET_VERSION)

    def test_catalog_stays_within_response_budget(self):
        self.assertLess(len(encode(self.catalog)), self.catalog['limits']['max_response_bytes'] - 2048)

    def test_pure_catalog_builder_matches_http_and_returns_fresh_values(self):
        self.assertEqual(read_api.schema_catalog(), self.catalog)
        custom = read_api.schema_catalog(max_changes=12, retention=34, runtime_ids=('codex',))
        self.assertEqual(custom['limits']['session_change_max_entries'], 12)
        self.assertEqual(custom['limits']['session_change_retention_seconds'], 34)
        self.assertEqual(custom['runtime_ids'], ['codex'])
        custom['types'].clear()
        self.assertEqual(read_api.schema_catalog(), self.catalog)

    def test_contract_preserves_generated_ci_base_and_its_saved_floor(self):
        previous = os.environ.get('TOKEN_METER_API_BASE')
        if not previous:
            self.skipTest('Generated-base comparison runs in CI or with TOKEN_METER_API_BASE.')
        findings = compat.check_previous(ROOT, previous)
        self.assertFalse(findings, '\n'.join(findings) +
                         '\nPreserve v1 behavior; refreshing candidate snapshots cannot authorize a break.')

    def test_session_records_follow_declared_nested_types(self):
        result, _ = self.fixture.get('sessions')
        schema = self.catalog['datasets']['sessions:sessions']
        fields = schema['dimensions'] | schema['fields']
        seen = set()
        for row in result['sessions']:
            self.assertFalse(set(schema['required_fields']) - set(row))
            self.assertNotIn(row['session_id'], seen)
            seen.add(row['session_id'])
            for key, value in row.items():
                self.assertIn(key, fields)
                check_value(self, value, fields[key], self.catalog)

    def test_execution_records_follow_declared_nested_types(self):
        sid = self.fixture.feed.snapshot().rows[0]['session_id']
        self.fixture.api.session_state = lambda _: {'executions': [
            {'idx': 1, 'model': 'gpt-5', 'ts': 1700000000, 'cost': 0.2, 'discount_usd': 0.1,
             'tokens': {'input': 20, 'output': 10}, 'active_s': 2, 'wait_s': 1,
             'context': {'tokens': 20, 'window': 100}, 'attempts': 1}]}
        result, _ = self.fixture.get('sessions/' + sid, view='executions')
        schema = self.catalog['datasets']['sessions:executions']
        fields = schema['dimensions'] | schema['fields']
        for row in result['executions']:
            for key, value in row.items():
                self.assertIn(key, fields)
                check_value(self, value, fields[key], self.catalog)

    def test_every_declared_response_dataset_exists(self):
        for operation in self.catalog['operations']:
            for name in operation.get('response_datasets', ()):
                self.assertIn(name, self.catalog['datasets'])
            for names in operation.get('response_by_view', {}).values():
                for name in names:
                    self.assertIn(name, self.catalog['datasets'])

    def test_successful_route_views_resolve_datasets_and_collection_paths(self):
        from token_meter.web import read_api
        from urllib.parse import urlencode
        api = self.fixture.api
        ids = [row['session_id'] for row in self.fixture.feed.snapshot().rows]
        api.git = lambda *_: {'ok': True, 'overall': {}, 'days': [], 'model_rows': [], 'coverage': {}}
        api.goals = lambda params, _: {'ok': True, 'goals': [], 'goal': {'id': 'g'},
                                       'trend': [{'day': '2023-11-14', 'value': 1}]}
        api.compare = lambda values, _: {'sessions': [{'session_id': sid} for sid in values]}
        api.spend_sessions = lambda *_: ({'sessions': []}, 200)
        checkpoint = self.fixture.feed.checkpoint(self.fixture.feed.snapshot().sequence)
        for operation in self.catalog['operations']:
            if operation['method'] != 'GET':
                continue
            path = operation['path'].replace('{session_id}', ids[0])
            if read_api.resource(path) is None:
                continue  # Legacy owner routes are exercised by their existing HTTP tests.
            variants = operation.get('parameters', {}).get('view', {}).get('enum', [None])
            for view in variants:
                params = {'view': view} if view else {}
                if path.endswith('/changes'):
                    params['after'] = checkpoint
                elif path.endswith('/compare'):
                    params['ids'] = ','.join(ids[:2])
                if path.endswith('/spend') and view == 'sessions':
                    params.update(start='2023-11-01', end='2023-11-30')
                status, raw, _ = api.response(path, urlencode(params))
                with self.subTest(path=path, view=view):
                    self.assertEqual(status, 200, raw)
                    result = json.loads(raw)
                    self.assertIn(result['dataset_id'], self.catalog['datasets'])
                    for rowset in result['collections']:
                        self.assertIn(rowset['dataset_id'], self.catalog['datasets'])
                        node = result
                        for part in rowset['path'].split('/')[1:]:
                            node = node[part.replace('~1', '/').replace('~0', '~')]
                    if path.endswith('/changes'):
                        self.assertEqual(result['collections'][0]['path'], '/changes')
                    elif path.endswith('/compare'):
                        self.assertEqual(result['collections'][0]['path'], '/sessions')
        for params, expected in (({}, 'goals:goals'), ({'goal': 'g'}, 'goals:trend')):
            result, _ = self.fixture.get('goals', **params)
            self.assertEqual(result['dataset_id'], expected)

    def test_goal_day_and_hour_rows_require_only_actual_bucket_representation(self):
        for point in ({'day': '2023-11-14', 'value': 1},
                      {'at': '2023-11-14T10:00:00Z', 'value': 2, 'partial': True}):
            self.fixture.api.goals = lambda *_: {'ok': True, 'goal': {'id': 'g'}, 'trend': [point]}
            result, _ = self.fixture.get('goals', goal='g')
            descriptor = self.catalog['datasets']['goals:trend']
            row = result['trend'][0]
            self.assertFalse(set(descriptor['required_fields']) - set(row))
            for key, value in row.items():
                fields = descriptor['dimensions'] | descriptor['fields']
                if key == 'value':
                    continue  # Shared goal measure declaration owns this scalar.
                check_value(self, value, fields[key], self.catalog)
