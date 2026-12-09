"""API evolution checks accept extensions without weakening existing guarantees."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.contracts import api_v1_compat as compat

ROOT = Path(__file__).resolve().parents[2]


def catalog():
    return {
        'runtime_ids': [],
        'operations': [{'method': 'GET', 'path': '/api/v1/example',
                        'parameters': {'view': {'type': 'string', 'enum': ['rows'], 'default': 'rows'}},
                        'response_datasets': ['example:rows']}],
        'datasets': {'example:rows': {
            'dataset': 'example:rows', 'grain': 'example', 'key': 'id',
            'key_fields': ['runtime', 'id'], 'required_fields': ['id'],
            'schema_version': '1.1', 'dimensions': {'id': {'type': 'string', 'nullable': False}},
            'fields': {'detail': {'$ref': '#/types/detail'}},
        }},
        'types': {'detail': {'type': 'object', 'additionalProperties': False,
                             'properties': {'value': {'type': 'number', 'nullable': False}}}},
        'field_sets': {}, 'measure_sets': {}, 'measure_catalog': {},
    }


def source(root, data, floor=None):
    """A tiny production source tree, not an alternative real catalog builder."""
    package = root / 'token_meter' / 'web'
    package.mkdir(parents=True)
    (root / 'token_meter' / '__init__.py').write_text('')
    (package / '__init__.py').write_text('')
    (package / 'session_feed.py').write_text('MAX_CHANGES=10\nRETENTION_SECONDS=20\n')
    (package / 'read_schema.py').write_text('MEASURES={}\n')
    (package / 'read_contracts.py').write_text('')
    (package / 'read_api.py').write_text(
        'import json\n'
        'def schema_catalog():\n return json.loads(' + repr(json.dumps(data)) + ')\n')
    directory = root / 'tests' / 'contracts'
    directory.mkdir(parents=True)
    (directory / compat.SCHEMA_NAME).write_text(json.dumps(data if floor is None else floor))
    (directory / compat.MEASURES_NAME).write_text('{}')


class ApiV1CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict(os.environ)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop('TOKEN_METER_API_BASE', None)
        self.old = catalog()
        self.new = deepcopy(self.old)

    def findings(self):
        return compat.compare_catalogs(self.old, self.new)

    def test_optional_top_level_and_nested_additions_pass_without_refresh(self):
        self.new['datasets']['example:rows']['fields']['new_field'] = {'type': 'string'}
        self.new['types']['detail']['properties']['extra'] = {'type': 'integer'}
        self.assertEqual(self.findings(), [])

    def test_later_base_protects_an_addition_absent_from_saved_floor(self):
        self.new['types']['detail']['properties']['extra'] = {'type': 'integer'}
        self.assertEqual(self.findings(), [])
        self.assertTrue(compat.compare_catalogs(self.new, self.old))

    def test_removed_renamed_or_changed_fields_fail_with_path(self):
        for edit in ('remove', 'rename', 'type', 'nullable'):
            current = deepcopy(self.new)
            props = current['types']['detail']['properties']
            if edit == 'remove':
                del props['value']
            elif edit == 'rename':
                props['renamed'] = props.pop('value')
            else:
                props['value'][edit] = 'string' if edit == 'type' else True
            with self.subTest(edit=edit):
                self.assertIn('value', '\n'.join(compat.compare_catalogs(self.old, current)))

    def test_response_required_guarantees_and_new_required_fields(self):
        self.new['datasets']['example:rows']['required_fields'] = []
        self.assertTrue(self.findings())
        self.new = deepcopy(self.old)
        row = self.new['datasets']['example:rows']
        row['fields']['extra'] = {'type': 'string'}
        row['required_fields'].append('extra')
        self.assertTrue(self.findings())

    def test_optional_and_nullable_are_independent(self):
        self.new['types']['detail']['properties']['extra'] = {'type': 'string', 'nullable': False}
        self.assertEqual(self.findings(), [])

    def test_response_field_names_are_never_interpreted_as_schema_keywords(self):
        for name in ('nullable', 'required', 'schema_version', 'parameters', '$ref'):
            self.old = catalog()
            self.old['types']['detail']['properties'][name] = {'type': 'string', 'enum': ['a']}
            self.new = deepcopy(self.old)
            with self.subTest(name=name):
                self.assertEqual(self.findings(), [])
                del self.new['types']['detail']['properties'][name]
                self.assertTrue(self.findings())
                self.new = deepcopy(self.old)
                self.new['types']['detail']['properties'][name]['enum'].append('b')
                self.assertTrue(self.findings())

    def test_request_extensions_pass_but_tightening_and_default_changes_fail(self):
        params = self.new['operations'][0]['parameters']
        params['new'] = {'type': 'string'}
        params['view']['enum'].append('summary')
        self.assertEqual(self.findings(), [])
        params['new']['required'] = True
        self.assertTrue(self.findings())
        self.new = deepcopy(self.old)
        self.new['operations'][0]['parameters']['view']['default'] = 'summary'
        self.assertTrue(self.findings())

    def test_response_enum_expansion_is_conservatively_rejected(self):
        self.old['types']['detail']['properties']['value']['enum'] = [1, 2]
        self.new = deepcopy(self.old)
        self.new['types']['detail']['properties']['value']['enum'].append(3)
        self.assertTrue(self.findings())

    def test_identity_and_meaning_changes_fail(self):
        for key, value in [('grain', 'other'), ('key_fields', ['id', 'runtime']),
                           ('key', 'runtime')]:
            self.new = deepcopy(self.old)
            self.new['datasets']['example:rows'][key] = value
            with self.subTest(key=key):
                self.assertTrue(self.findings())

    def test_new_operation_dataset_and_minor_revision_pass(self):
        self.new['operations'].append({'method': 'GET', 'path': '/api/v1/other', 'parameters': {}})
        self.new['datasets']['other:rows'] = deepcopy(self.new['datasets']['example:rows'])
        self.new['datasets']['other:rows']['dataset'] = 'other:rows'
        self.new['datasets']['example:rows']['schema_version'] = '1.10'
        self.assertEqual(self.findings(), [])
        self.old['datasets']['example:rows']['schema_version'] = '1.9'
        self.assertEqual(self.findings(), [])
        self.new['datasets']['example:rows']['schema_version'] = '1.8'
        self.assertTrue(self.findings())

    def test_equivalent_reference_and_inline_declaration_pass(self):
        self.new['datasets']['example:rows']['fields']['detail'] = deepcopy(self.new['types']['detail'])
        self.assertEqual(self.findings(), [])

    def test_invalid_references_and_duplicates_are_catalog_errors(self):
        self.new['types']['detail']['properties']['other'] = {'$ref': '#/types/missing'}
        with self.assertRaisesRegex(ValueError, 'missing'):
            compat.compare_catalogs(self.old, self.new)
        self.new = deepcopy(self.old)
        self.new['operations'].append(deepcopy(self.new['operations'][0]))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            compat.compare_catalogs(self.old, self.new)

    def test_full_measure_meaning_tail_is_protected(self):
        old = {'cost': {'type': 'number', 'meaning': 'A shared prefix that is compacted; original interpretation',
                        'unit': 'USD', 'aggregation': 'sum'}}
        new = deepcopy(old)
        new['cost']['meaning'] = 'A shared prefix that is compacted; changed interpretation'
        self.assertTrue(compat.compare_measures(old, new))
        for key in ('unit', 'aggregation', 'type'):
            new = deepcopy(old)
            new['cost'][key] = 'changed'
            self.assertTrue(compat.compare_measures(old, new))

    def test_measure_sets_allow_additions_but_reject_removal_unknown_or_duplicate(self):
        measure = {'type': 'number', 'unit': 'tokens', 'aggregation': 'sum'}
        self.old['measure_catalog'] = {'x': measure}
        self.old['measure_sets'] = {'core': ['x']}
        self.new = deepcopy(self.old)
        self.new['measure_catalog']['y'] = measure
        self.new['measure_sets']['core'].append('y')
        self.assertEqual(self.findings(), [])
        self.assertTrue(compat.compare_catalogs(self.new, self.old))
        for entries in (['missing'], ['x', 'x']):
            self.new = deepcopy(self.old)
            self.new['measure_sets']['unused'] = entries
            with self.assertRaises(ValueError):
                self.findings()

    def test_record_schema_cycles_fail_cleanly(self):
        for reference in ('#/datasets/example:rows', {'$ref': '#/datasets/example:rows'}):
            self.new = deepcopy(self.old)
            self.new['datasets']['example:rows']['record_schema'] = reference
            with self.assertRaisesRegex(ValueError, 'cyclic'):
                self.findings()

    def test_real_catalog_shared_refinements_are_valid(self):
        current = compat.capture(ROOT)
        self.assertEqual(compat.compare_catalogs(current['catalog'], current['catalog']), [])
        old = current['catalog']
        new = deepcopy(old)
        new['field_sets']['metric_row']['runtime']['nullable'] = False
        self.assertEqual(compat.compare_catalogs(old, new), [])
        new['datasets']['usage:models']['dimensions']['runtime']['nullable'] = True
        self.assertTrue(compat.compare_catalogs(old, new))

    def test_effective_shared_defaults_survive_local_refinements(self):
        self.old['field_sets']['core'] = {'value': {'type': 'string', 'nullable': False}}
        self.old['datasets']['example:rows']['field_set'] = 'core'
        self.old['datasets']['example:rows']['fields']['value'] = {'type': 'string'}
        self.new = deepcopy(self.old)
        self.new['datasets']['example:rows']['fields']['value']['nullable'] = True
        self.assertTrue(self.findings())

    def test_invalid_new_optional_descriptors_are_rejected(self):
        for declaration in ({'type': 7}, {'type': 'nonsense'}, {'type': []},
                            {'type': 'string', 'nullable': 'yes'}):
            self.new = deepcopy(self.old)
            self.new['types']['detail']['properties']['extra'] = declaration
            with self.subTest(declaration=declaration), self.assertRaises(ValueError):
                self.findings()

    def test_descriptor_entrypoints_require_declaration_objects(self):
        for invalid in ('string', 7, None):
            for location in ('type', 'field', 'dimension', 'shared_field', 'measure',
                             'items', 'parameter', 'record_schema'):
                self.new = deepcopy(self.old)
                if location == 'type':
                    self.new['types']['bad'] = invalid
                elif location == 'field':
                    self.new['types']['detail']['properties']['bad'] = invalid
                elif location == 'dimension':
                    self.new['datasets']['example:rows']['dimensions']['bad'] = invalid
                elif location == 'shared_field':
                    self.new['field_sets']['extra'] = {'bad': invalid}
                elif location == 'measure':
                    self.new['measure_catalog']['bad'] = invalid
                elif location == 'items':
                    self.new['types']['extra'] = {'type': 'array', 'items': invalid}
                elif location == 'parameter':
                    self.new['operations'][0]['parameters']['bad'] = invalid
                else:
                    self.new['datasets']['example:rows']['record_schema'] = invalid
                with self.subTest(location=location, invalid=invalid), self.assertRaises(ValueError):
                    self.findings()

    def test_descriptor_containers_and_annotation_kinds_are_checked(self):
        invalid = [
            {'type': 'object', 'properties': []},
            {'type': 'object', 'properties': None},
            {'type': 'object', 'properties': {'x': 'string'}},
            {'type': 'object', 'required': 'value'},
            {'type': 'string', 'enum': 'abc'},
            {'type': 'object', 'additionalProperties': 'yes'},
            {'type': 'string', 'oneOf': {}},
            {'type': 'string', 'format': []},
            {'type': 'integer', 'minimum': 'zero'},
            {'type': 'array', 'minItems': True},
        ]
        for declaration in invalid:
            for location in ('named_type', 'optional_field'):
                self.new = deepcopy(self.old)
                if location == 'named_type':
                    self.new['types']['bad'] = declaration
                else:
                    self.new['types']['detail']['properties']['extra'] = declaration
                with self.subTest(location=location, declaration=declaration), self.assertRaises(ValueError):
                    self.findings()

    def test_boolean_additional_properties_is_valid_but_not_a_named_descriptor(self):
        for value in (True, False, {'type': 'string'}):
            self.new = deepcopy(self.old)
            self.new['types']['extra'] = {'type': 'object', 'additionalProperties': value}
            self.assertEqual(self.findings(), [])
        self.new['types']['bad'] = False
        with self.assertRaises(ValueError):
            self.findings()

    def test_capture_works_on_legacy_source_without_new_builder_or_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / 'token_meter' / 'web'
            package.mkdir(parents=True)
            (root / 'token_meter' / '__init__.py').write_text('')
            (package / '__init__.py').write_text('')
            (package / 'session_feed.py').write_text('MAX_CHANGES=10\nRETENTION_SECONDS=20\n')
            (package / 'read_schema.py').write_text('MEASURES={"x":{"meaning":"complete"}}\n')
            (package / 'read_api.py').write_text(
                'class ReadAPI:\n'
                ' def _resource(self, name, path, query):\n'
                '  return {"runtime_ids": self.health()["runtime_ids"], "limit":self.feed.max_changes}\n')
            result = compat.capture(root)
            self.assertEqual(result, {'catalog': {'runtime_ids': [], 'limit': 10},
                                      'measures': {'x': {'meaning': 'complete'}}})
            self.assertFalse(list(root.rglob('__pycache__')))

    def test_capture_failure_does_not_fall_back_to_candidate_source(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, 'capture'):
                compat.capture(Path(directory))

    def test_ci_base_selection_is_explicit_and_never_hides_partial_api(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*arguments):
                return subprocess.run(['git', '-C', str(root), '-c', 'user.name=Contract test',
                                       '-c', 'user.email=contract@example.invalid', *arguments],
                                      capture_output=True, text=True, check=True).stdout.strip()

            git('init')
            (root / 'README').write_text('before API')
            git('add', 'README')
            git('commit', '-m', 'pre-v1')
            before = git('rev-parse', 'HEAD')
            source(root, self.old)
            git('add', '.')
            git('commit', '-m', 'introduce v1')
            anchor = git('rev-parse', 'HEAD')
            self.assertEqual(compat.previous_ref(root, anchor), anchor)
            self.assertEqual(compat.previous_ref(root, before, introduction=anchor), anchor)
            for invalid in ('', '0' * 40, '--help', 'f' * 40):
                with self.assertRaises(ValueError):
                    compat.previous_ref(root, invalid)
            (root / compat.API_PATHS[0]).unlink()
            git('add', '-u')
            git('commit', '-m', 'partial API deletion')
            with self.assertRaisesRegex(ValueError, 'partial'):
                compat.previous_ref(root, git('rev-parse', 'HEAD'), introduction=anchor)

    def test_saved_floor_cannot_be_weakened_by_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / 'tests' / 'contracts'
            dest.mkdir(parents=True)
            (dest / compat.SCHEMA_NAME).write_text(json.dumps(self.old))
            (dest / compat.MEASURES_NAME).write_text('{}')
            self.new['datasets']['example:rows']['fields'].clear()
            with self.assertRaisesRegex(ValueError, 'detail'):
                compat.refresh(root, {'catalog': self.new, 'measures': {}})
            self.assertEqual(json.loads((dest / compat.SCHEMA_NAME).read_text()), self.old)

    def test_generated_base_protects_addition_even_when_candidate_floor_is_edited(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous, current = root / 'previous', root / 'current'
            self.new['types']['detail']['properties']['extra'] = {'type': 'string'}
            source(previous, self.new, floor=self.old)
            source(current, self.old, floor=self.old)
            self.assertIn('extra', '\n'.join(compat.check_previous(current, previous)))

    def test_generated_base_also_protects_its_saved_floor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous, current = root / 'previous', root / 'current'
            self.new['datasets']['example:rows']['fields'].clear()
            source(previous, self.old)
            source(current, self.old, floor=self.new)
            self.assertIn('detail', '\n'.join(compat.check_previous(current, previous)))

    def test_direct_previous_source_requires_every_established_api_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous, current = root / 'previous', root / 'current'
            source(previous, self.old)
            source(current, self.old)
            for name in compat.API_PATHS:
                path = previous / name
                content = path.read_bytes()
                path.unlink()
                with self.subTest(path=name), mock.patch.object(compat, 'capture') as capture:
                    with self.assertRaisesRegex(ValueError, 'incomplete'):
                        compat.check_previous(current, previous)
                    capture.assert_not_called()
                path.write_bytes(content)

    def test_previous_source_can_lack_only_the_legacy_measure_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous, current = root / 'previous', root / 'current'
            source(previous, self.old)
            source(current, self.old)
            (previous / 'tests' / 'contracts' / compat.MEASURES_NAME).unlink()
            self.assertEqual(compat.check_previous(current, previous), [])

    def test_regeneration_is_deterministic_and_missing_floors_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source(root, self.old)
            current = {'catalog': self.old, 'measures': {}}
            compat.refresh(root, current)
            directory = root / 'tests' / 'contracts'
            once = [(path, path.read_bytes(), path.stat().st_mtime_ns) for path in directory.iterdir()]
            compat.refresh(root, current)
            for path, content, modified in once:
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual(path.stat().st_mtime_ns, modified)
            (directory / compat.MEASURES_NAME).unlink()
            with self.assertRaises(FileNotFoundError):
                compat.refresh(root, current)

    def test_small_regeneration_command_is_offline_and_creates_no_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source(root, self.old)
            scripts = root / 'scripts'
            scripts.mkdir()
            (scripts / 'update-api-v1-contract').write_bytes((ROOT / 'scripts' / 'update-api-v1-contract').read_bytes())
            target = root / 'tests' / 'contracts'
            (target.parent / '__init__.py').write_text('')
            (target / '__init__.py').write_text('')
            (target / 'api_v1_compat.py').write_bytes(Path(compat.__file__).read_bytes())
            for _ in range(2):
                result = subprocess.run([sys.executable, str(scripts / 'update-api-v1-contract')],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(list(root.rglob('__pycache__')))


if __name__ == '__main__':
    unittest.main()
