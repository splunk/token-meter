"""Development-only compatibility checks for the custom API catalog.

This is deliberately not a general JSON Schema solver. Unknown changed
constraints fail conservatively. Response clients tolerate newly declared
optional members; producer conformance remains a separate, stricter check.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SCHEMA_NAME = 'api_v1_schema.snapshot.json'
MEASURES_NAME = 'api_v1_measures.snapshot.json'
REGENERATE = 'python3 scripts/update-api-v1-contract'
INTRODUCTION_REF = 'e382d5b7b833ffb4f362ad719caf239bf2750884'
API_PATHS = ('token_meter/web/read_api.py', 'token_meter/web/read_schema.py',
             'token_meter/web/read_contracts.py', 'tests/contracts/' + SCHEMA_NAME)
REGISTRIES = ('datasets', 'types', 'field_sets', 'measure_sets', 'measure_catalog')

# Run this candidate-owned bootstrap in an isolated interpreter. Only production
# modules from the explicitly selected source tree may supply declarations.
CAPTURE = """
import json, pathlib, sys
from types import SimpleNamespace
sys.dont_write_bytecode = True
root = pathlib.Path(sys.argv[1]).resolve()
if not (root / 'token_meter/web/read_api.py').is_file():
    raise ValueError('selected source has no API implementation')
sys.path.insert(0, str(root))
from token_meter.web import read_api, read_schema, session_feed
if hasattr(read_api, 'schema_catalog'):
    catalog = read_api.schema_catalog()
else:
    context = SimpleNamespace(
        feed=SimpleNamespace(max_changes=session_feed.MAX_CHANGES,
                             retention=session_feed.RETENTION_SECONDS),
        health=lambda: {'runtime_ids': []})
    catalog = read_api.ReadAPI._resource(context, 'schema', '/api/v1/schema', {})
catalog['runtime_ids'] = []
print(json.dumps({'catalog': catalog, 'measures': read_schema.MEASURES},
                 allow_nan=False, sort_keys=True))
"""


def previous_ref(root, reference, introduction=INTRODUCTION_REF):
    """Resolve CI's exact base; only a completely pre-v1 base uses the anchor."""
    def git(*arguments):
        result = subprocess.run(['git', '-C', str(root), *arguments], capture_output=True,
                                text=True, timeout=30, check=False)
        if result.returncode:
            raise ValueError('API base unavailable; supply local history for the exact commit.')
        return result.stdout.strip()

    if not isinstance(reference, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', reference) or not reference.strip('0'):
        raise ValueError('API base must be an explicit nonzero commit SHA.')
    selected = git('rev-parse', '--verify', '--end-of-options', reference + '^{commit}')
    present = git('ls-tree', '-r', '--name-only', selected, '--', *API_PATHS).splitlines()
    if not present:
        selected = git('rev-parse', '--verify', '--end-of-options', introduction + '^{commit}')
        present = git('ls-tree', '-r', '--name-only', selected, '--', *API_PATHS).splitlines()
    if set(present) != set(API_PATHS):
        raise ValueError('API base has partial v1 implementation; refusing an introduction fallback.')
    return selected


def capture(root):
    """Capture declarations without a feed, server, configuration or test fixture."""
    result = subprocess.run(
        [sys.executable, '-I', '-B', '-c', CAPTURE, str(Path(root).resolve())],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise ValueError('API contract capture failed: ' + result.stderr[-2000:])
    try:
        return json.loads(result.stdout)
    except (TypeError, ValueError) as error:
        raise ValueError('API contract capture returned invalid JSON') from error


def _pointer(catalog, pointer):
    if not isinstance(pointer, str) or not pointer.startswith('#/'):
        raise ValueError('invalid catalog reference: ' + repr(pointer))
    node = catalog
    try:
        for part in pointer[2:].split('/'):
            part = part.replace('~1', '/').replace('~0', '~')
            node = node[int(part)] if isinstance(node, list) else node[part]
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ValueError('unresolved catalog reference: ' + pointer) from error
    if not isinstance(node, dict):
        raise ValueError('catalog reference is not a declaration: ' + pointer)
    return node


def _resolve(catalog, declaration, trail=()):
    if not isinstance(declaration, dict) or '$ref' not in declaration:
        return declaration
    reference = declaration['$ref']
    if reference in trail:
        raise ValueError('cyclic catalog reference: ' + reference)
    target = _resolve(catalog, _pointer(catalog, reference), trail + (reference,))
    return _refine(target, {key: value for key, value in declaration.items() if key != '$ref'})


def _members(values):
    # JSON encoding distinguishes booleans and numbers, unlike Python sets.
    encoded = [json.dumps(value, sort_keys=True, allow_nan=False) for value in values]
    if len(set(encoded)) != len(encoded):
        raise ValueError('duplicate member in catalog list')
    return set(encoded)


def _row_names(catalog, declaration):
    if 'dataset' in declaration:
        return set(_effective_row(catalog, declaration)['properties'])
    names = set(declaration.get('properties', {}))
    for key in ('dimensions', 'fields'):
        names.update(declaration.get(key, {}))
    if 'field_set' in declaration:
        try:
            names.update(catalog['field_sets'][declaration['field_set']])
        except KeyError as error:
            raise ValueError('unresolved field_set: ' + declaration['field_set']) from error
    return names


def _refine(defaults, local):
    result = {**defaults, **local}
    if 'properties' in defaults and 'properties' in local:
        result['properties'] = dict(defaults['properties'])
        for name, child in local['properties'].items():
            result['properties'][name] = _refine(defaults['properties'].get(name, {}), child)
    return result


def _effective_row(catalog, dataset):
    """Compose shared defaults, then dataset dimensions and direct fields."""
    record = dataset.get('record_schema', {})
    record = _pointer(catalog, record) if isinstance(record, str) else record
    row = dict(_resolve(catalog, record))
    fields = dict(row.get('properties', {}))
    measures = dataset.get('measures', catalog['measure_sets'].get(dataset.get('measure_set'), ()))
    layers = [{name: catalog['measure_catalog'][name] for name in measures}]
    if 'field_set' in dataset:
        try:
            layers.append(catalog['field_sets'][dataset['field_set']])
        except KeyError as error:
            raise ValueError('unresolved field_set: ' + dataset['field_set']) from error
    layers.extend(dataset.get(key, {}) for key in ('dimensions', 'fields'))
    for layer in layers:
        for name, declaration in layer.items():
            fields[name] = _refine(_resolve(catalog, fields.get(name, {})),
                                   _resolve(catalog, declaration))
    row.update(type='object', properties=fields,
               required=sorted(set(row.get('required', ())) | set(dataset.get('required_fields', ()))))
    return row


def _role(parent, key):
    """Distinguish schema annotations from arbitrary response member names."""
    if parent.startswith('map:'):
        return {'map:datasets': 'dataset', 'map:field_sets': 'map:fields',
                'map:measure_sets': 'measure_members', 'map:views': 'fixed_members',
                'map:parameters': 'parameter',
                'map:response_fields': 'response_shorthand'}.get(parent, 'descriptor')
    if parent == 'catalog':
        if key in REGISTRIES:
            return 'map:' + key
        return {'operations': 'operations', 'response_envelope': 'descriptor'}.get(key, 'metadata')
    if parent == 'operation':
        return {'parameters': 'map:parameters', 'path_parameters': 'map:parameters',
                'request_body': 'request_body', 'response_fields': 'map:response_fields',
                'response_by_view': 'map:views', 'response_datasets': 'dataset_members'}.get(key, 'metadata')
    if parent == 'request_body' and key == 'schema':
        return 'descriptor'
    if parent == 'dataset':
        return {'dimensions': 'map:fields', 'fields': 'map:fields',
                'record_schema': 'descriptor', 'measures': 'measure_members',
                'required_fields': 'fixed_members'}.get(key, 'metadata')
    if parent in ('descriptor', 'parameter'):
        if parent == 'parameter' and key == 'required':
            return 'metadata'
        return {'properties': 'map:fields', 'items': 'descriptor',
                'additionalProperties': 'additional_schema', 'propertyNames': 'descriptor',
                'enum': 'enum', 'oneOf': 'schemas', 'anyOf': 'schemas',
                'allOf': 'schemas', 'required': 'fixed_members'}.get(key, 'metadata')
    return 'metadata'


def _shape(node, role):
    """Validate supported catalog containers/annotations, not general JSON Schema."""
    # runtime-status's established response_fields uses primitive type shorthand.
    if role == 'response_shorthand':
        if isinstance(node, str) and node in ('object', 'array', 'string', 'number', 'integer', 'boolean', 'null'):
            return 'metadata'
        role = 'descriptor'
    if role == 'additional_schema':
        if isinstance(node, bool):
            return 'metadata'
        role = 'descriptor'
    if role.startswith('map:') or role in ('catalog', 'dataset', 'operation', 'request_body', 'descriptor', 'parameter'):
        if not isinstance(node, dict):
            raise ValueError(role + ' declaration must be an object')
        if any(not isinstance(name, str) for name in node):
            raise ValueError(role + ' member names must be strings')
    if role in ('operations', 'schemas', 'enum', 'fixed_members', 'measure_members', 'dataset_members'):
        if not isinstance(node, list):
            raise ValueError(role + ' declaration must be an array')
        if role.endswith('_members') and any(not isinstance(name, str) for name in node):
            raise ValueError(role + ' entries must be strings')
    if role in ('descriptor', 'parameter', 'request_body'):
        boolean_required = role in ('parameter', 'request_body')
        if 'required' in node:
            required = node['required']
            if boolean_required and not isinstance(required, bool):
                raise ValueError(role + ' required must be a boolean')
            if not boolean_required and (not isinstance(required, list) or any(not isinstance(name, str) for name in required)):
                raise ValueError('descriptor required must be an array of member names')
        for key in ('nullable', 'readOnly', 'writeOnly', 'uniqueItems'):
            if key in node and not isinstance(node[key], bool):
                raise ValueError(key + ' must be a boolean')
        for key in ('format', 'pattern', 'description', 'unit', 'aggregation', 'meaning',
                    'enum_source', 'in', 'style'):
            if key in node and not isinstance(node[key], str):
                raise ValueError(key + ' must be a string')
        for key in ('minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf'):
            if key in node and (not isinstance(node[key], (int, float)) or isinstance(node[key], bool)):
                raise ValueError(key + ' must be a number')
        for key in ('minItems', 'maxItems', 'minLength', 'maxLength', 'minProperties', 'maxProperties', 'max_bytes'):
            if key in node and (not isinstance(node[key], int) or isinstance(node[key], bool) or node[key] < 0):
                raise ValueError(key + ' must be a nonnegative integer')
    if role == 'dataset':
        for key in ('dataset', 'grain', 'key', 'field_set', 'measure_set', 'schema_version',
                    'update', 'temporal_semantics', 'metric_semantics', 'position_scope'):
            if key in node and not isinstance(node[key], str) and not (key == 'key' and node[key] is None):
                raise ValueError('dataset ' + key + ' must be a string')
        for key in ('key_fields', 'identity_scope'):
            if key in node and (not isinstance(node[key], list) or any(not isinstance(name, str) for name in node[key])):
                raise ValueError('dataset ' + key + ' must be an array of names')
    return role


def validate_catalog(catalog):
    """Reject malformed references/identities before judging compatibility."""
    if not isinstance(catalog, dict):
        raise ValueError('catalog must be an object')
    for key in REGISTRIES:
        if not isinstance(catalog.get(key), dict):
            raise ValueError('catalog ' + key + ' must be an object')
    _operations(catalog.get('operations'))

    def visit(node, trail=(), role='catalog'):
        role = _shape(node, role)
        if isinstance(node, list):
            if role in ('enum', 'fixed_members', 'measure_members', 'dataset_members'):
                _members(node)
            for child in node:
                visit(child, trail, 'operation' if role == 'operations' else
                      'descriptor' if role == 'schemas' else 'metadata')
        elif isinstance(node, dict):
            if role in ('descriptor', 'parameter'):
                kind = node.get('type')
                allowed = {'object', 'array', 'string', 'number', 'integer', 'boolean', 'null'}
                if 'type' in node and not isinstance(kind, (str, list)):
                    raise ValueError('declaration type must be a string or array')
                if isinstance(kind, str) and kind not in allowed:
                    raise ValueError('unsupported declaration type: ' + kind)
                if isinstance(kind, list) and (not kind or any(not isinstance(value, str) or value not in allowed for value in kind)):
                    raise ValueError('invalid declaration type list')
                if 'nullable' in node and not isinstance(node['nullable'], bool):
                    raise ValueError('nullable must be a boolean')
                required = node.get('required')
                if isinstance(required, list) and 'properties' in node and set(required) - set(node['properties']):
                    raise ValueError('required contains undeclared properties')
                if '$ref' in node:
                    reference = node['$ref']
                    if reference in trail:
                        raise ValueError('cyclic catalog reference: ' + reference)
                    target = _pointer(catalog, reference)
                    visit(target, trail + (reference,), 'dataset' if 'dataset' in target else 'descriptor')
            if role == 'dataset' and 'record_schema' in node:
                record = node['record_schema']
                if isinstance(record, str):
                    if record in trail:
                        raise ValueError('cyclic catalog reference: ' + record)
                    target = _pointer(catalog, record)
                    visit(target, trail + (record,), 'dataset' if 'dataset' in target else 'descriptor')
                else:
                    visit(record, trail, 'descriptor')
            for key, child in node.items():
                if not (role in ('descriptor', 'parameter') and key == '$ref') and not (role == 'dataset' and key == 'record_schema'):
                    visit(child, trail, _role(role, key))

    visit(catalog)
    for name, measures in catalog['measure_sets'].items():
        if not isinstance(measures, list):
            raise ValueError('measure_set must be an array: ' + name)
        _members(measures)
        if set(measures) - set(catalog['measure_catalog']):
            raise ValueError('unresolved measure in measure_set: ' + name)
    for name, dataset in catalog['datasets'].items():
        if dataset.get('dataset') != name:
            raise ValueError('dataset identity mismatch: ' + name)
        if dataset.get('measure_set') not in (None, *catalog['measure_sets']):
            raise ValueError('unresolved measure_set: ' + name)
        measures = dataset.get('measures', catalog['measure_sets'].get(dataset.get('measure_set'), []))
        if set(measures) - set(catalog['measure_catalog']):
            raise ValueError('unresolved measure: ' + name)
        names = _row_names(catalog, dataset)
        if set(dataset.get('required_fields', ())) - names:
            raise ValueError('required_fields contains undeclared fields: ' + name)
    for operation in catalog['operations']:
        rows = list(operation.get('response_datasets', ()))
        for names in operation.get('response_by_view', {}).values():
            rows.extend(names)
        if set(rows) - set(catalog['datasets']):
            raise ValueError('unresolved operation response dataset')


def _operations(operations):
    if not isinstance(operations, list):
        raise ValueError('catalog operations must be an array')
    result = {}
    for operation in operations:
        if not isinstance(operation, dict) or not all(isinstance(operation.get(k), str) for k in ('method', 'path')):
            raise ValueError('operation requires method and path')
        identity = operation['method'] + ' ' + operation['path']
        if identity in result:
            raise ValueError('duplicate operation: ' + identity)
        result[identity] = operation
    return result


def _minor_version(before, after):
    if not isinstance(before, str) or not isinstance(after, str):
        return False
    if not re.fullmatch(r'[0-9]+\.[0-9]+', before) or not re.fullmatch(r'[0-9]+\.[0-9]+', after):
        return False
    left = tuple(map(int, before.split('.')))
    right = tuple(map(int, after.split('.')))
    return left[0] == right[0] and left <= right


def compare_catalogs(baseline, candidate):
    """Return deterministic incompatibilities for clients reading known fields."""
    validate_catalog(baseline)
    validate_catalog(candidate)
    findings = []

    def fail(path, reason):
        findings.append('.'.join(path) + ': ' + reason)

    def compare(old, new, path=(), request=False, role='catalog'):
        if role == 'parameter' or (role in ('additional_schema', 'response_shorthand') and isinstance(old, dict)):
            role = 'descriptor'
        if role == 'descriptor':
            old = _resolve(baseline, old)
            new = _resolve(candidate, new)
        if type(old) is not type(new):
            fail(path, repr(old) + ' -> ' + repr(new))
            return
        if isinstance(old, dict):
            keys = set(old) | set(new)
            if role == 'descriptor' and 'nullable' in keys:
                before, after = old.get('nullable', True), new.get('nullable', True)
                if (request and before and not after) or (not request and not before and after):
                    fail(path + ('nullable',), repr(before) + ' -> ' + repr(after))
                keys.remove('nullable')
            if role in ('descriptor', 'request_body') and (isinstance(old.get('required'), bool) or isinstance(new.get('required'), bool)):
                before, after = old.get('required', False), new.get('required', False)
                if not isinstance(before, bool) or not isinstance(after, bool):
                    fail(path + ('required',), 'required declaration changed kind')
                elif before != after and (not request or after):
                    fail(path + ('required',), repr(before) + ' -> ' + repr(after))
                keys.discard('required')
            for required in (('required_fields',) if role == 'dataset' else
                             ('required',) if role == 'descriptor' else ()):
                if isinstance(old.get(required, []), list) and isinstance(new.get(required, []), list):
                    before, after = set(old.get(required, ())), set(new.get(required, ()))
                    removed, added = before - after, after - before
                    invalid = added if request else removed
                    if not request:
                        invalid |= added - _row_names(baseline, old)
                    if invalid:
                        fail(path + (required,), 'presence guarantee changed: ' + repr(sorted(invalid)))
                    keys.discard(required)
            extensible = role.startswith('map:')
            for key in sorted(keys):
                child_path = path + (key,)
                child_request = request or (role == 'operation' and key in ('parameters', 'path_parameters', 'request_body'))
                if key not in new:
                    fail(child_path, 'removed')
                elif key not in old:
                    if not extensible:
                        fail(child_path, 'unsupported new constraint or metadata')
                    elif child_request and isinstance(new[key], dict) and new[key].get('required', False):
                        fail(child_path, 'new required input')
                elif role == 'dataset' and key == 'schema_version':
                    if not _minor_version(old[key], new[key]):
                        fail(child_path, repr(old[key]) + ' -> ' + repr(new[key]))
                elif role == 'catalog' and key == 'operations':
                    left, right = _operations(old[key]), _operations(new[key])
                    for identity in sorted(left):
                        if identity not in right:
                            fail(child_path + (identity,), 'removed')
                        else:
                            compare(left[identity], right[identity], child_path + (identity,), role='operation')
                else:
                    compare(old[key], new[key], child_path, child_request, _role(role, key))
        elif isinstance(old, list):
            if role in ('enum', 'fixed_members', 'measure_members', 'dataset_members'):
                left, right = _members(old), _members(new)
                if role == 'enum' and request:
                    compatible = left <= right
                elif role in ('measure_members', 'dataset_members'):
                    compatible = left <= right
                else:
                    compatible = left == right
                if not compatible:
                    fail(path, repr(old) + ' -> ' + repr(new))
            elif old != new:
                fail(path, repr(old) + ' -> ' + repr(new))
        elif old != new:
            fail(path, repr(old) + ' -> ' + repr(new))

    compare(baseline, candidate)
    for name in sorted(set(baseline['datasets']) & set(candidate['datasets'])):
        compare(_effective_row(baseline, baseline['datasets'][name]),
                _effective_row(candidate, candidate['datasets'][name]),
                ('datasets', name, 'effective_row'), role='descriptor')
    return sorted(set(findings))


def compare_measures(baseline, candidate):
    """Full measure annotations are semantic; new measures are additive."""
    return [f'measures.{name}: removed or changed {baseline[name]!r} -> {candidate.get(name)!r}'
            for name in sorted(baseline) if baseline[name] != candidate.get(name)]


def saved(root):
    directory = Path(root) / 'tests' / 'contracts'
    return {'catalog': json.loads((directory / SCHEMA_NAME).read_text(encoding='utf-8')),
            'measures': json.loads((directory / MEASURES_NAME).read_text(encoding='utf-8'))}


def compatible(baseline, candidate):
    return compare_catalogs(baseline['catalog'], candidate['catalog']) + compare_measures(baseline['measures'], candidate['measures'])


def check_previous(root, previous):
    """An independent source baseline prevents edited snapshots blessing a break."""
    missing = [name for name in API_PATHS if not (Path(previous) / name).is_file()]
    if missing:
        raise ValueError('Previous API source is incomplete; missing: ' + ', '.join(missing))
    current = capture(root)
    findings = compatible(capture(previous), current)
    previous_dir = Path(previous) / 'tests' / 'contracts'
    current_floor = saved(root)
    findings += compare_catalogs(json.loads((previous_dir / SCHEMA_NAME).read_text(encoding='utf-8')),
                                current_floor['catalog'])
    if (previous_dir / MEASURES_NAME).exists():
        findings += compare_measures(json.loads((previous_dir / MEASURES_NAME).read_text(encoding='utf-8')),
                                    current_floor['measures'])
    return sorted(set(findings))


def refresh(root, current=None):
    """Advance existing floors only after their supported declarations still pass."""
    current = capture(root) if current is None else current
    findings = compatible(saved(root), current)
    previous = os.environ.get('TOKEN_METER_API_BASE')
    if previous:
        findings += check_previous(root, previous)
    if findings:
        raise ValueError('\n'.join(findings) + '\nRegeneration cannot authorize breaking v1 changes.')
    directory = Path(root) / 'tests' / 'contracts'
    outputs = [(directory / SCHEMA_NAME, current['catalog']),
               (directory / MEASURES_NAME, current['measures'])]
    # Prepare every byte string before modifying a file. Each replacement is atomic;
    # an interrupted pair is safely repaired by repeating the guarded command.
    outputs = [(path, json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n')
               for path, data in outputs]
    for path, text in outputs:
        if path.read_text(encoding='utf-8') == text:
            continue
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix='.' + path.name)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(text)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
