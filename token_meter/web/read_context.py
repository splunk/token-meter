"""Portable context for each public API row collection."""

import datetime
import hashlib
import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from token_meter.web.session_feed import encode
from token_meter.web import read_projections as public

DATASET_VERSION = '1.1'
POSITION_PARAMETERS = frozenset(('cursor', 'limit', 'after', 'group_by'))


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()[:32]


def time_zone():
    # TZ and /etc/localtime carry a zone key; abbreviations such as CET do not.
    candidates = [os.environ.get('TZ', '').removeprefix(':')]
    local = os.path.realpath('/etc/localtime')
    if '/zoneinfo/' in local:
        candidates.append(local.split('/zoneinfo/', 1)[1])
    for value in candidates:
        if value and (value == 'UTC' or '/' in value):
            try:
                ZoneInfo(value)
                return value
            except (ZoneInfoNotFoundError, ValueError):
                pass
    return None


def selection(name, path, query, payload):
    result = {k: v for k, v in query.items() if k not in POSITION_PARAMETERS}
    defaults = {'usage': 'runtimes', 'models': 'models', 'spend': 'days', 'git': 'summary',
                'work': 'summary', 'subagents': 'roles', 'sessions/{id}': 'summary'}
    if name in defaults:
        result['view'] = payload.get('view') or result.get('view', defaults[name])
    option = {'git': ('range', '7'), 'work': ('period', '6'), 'capabilities': ('type', 'all')}.get(name)
    if option:
        result.setdefault(*option)
    if name in ('sessions', 'sessions/{id}', 'spend', 'work', 'subagents', 'git'):
        result.setdefault('profile', 'default')
    if name in ('usage', 'models') and 'runtime' in result:
        result['runtime'] = result['runtime'].casefold()
    if name == 'sessions/{id}':
        result['session_id'] = path.rsplit('/', 1)[-1]
    for key in ('start', 'end'):
        if key in result:
            if len(result[key]) <= 10:
                result[key] = datetime.date.fromisoformat(result[key]).isoformat()
            elif result[key].endswith('Z'):
                result[key] = datetime.datetime.fromisoformat(result[key][:-1] + '+00:00').isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    return result


def descriptors(name, payload):
    view = payload.get('view')
    primary = {'schema': 'api:schema', 'settings': 'api:settings', 'overview': 'overview:snapshot', 'sessions': 'sessions:sessions',
               'sessions/{id}': 'sessions:' + ('sessions' if view in (None, 'summary') else view), 'sessions/compare': 'sessions:comparison',
               'sessions/changes': 'sessions:changes', 'runtime-status': 'runtime-status:quotas',
               'pricing': 'pricing:models', 'goals': 'goals:trend' if 'trend' in payload else 'goals:goals', 'capabilities': 'capabilities:items', 'work/status': 'work:status'}
    if name in ('usage', 'models', 'spend'):
        actual = view or {'usage': 'runtimes', 'models': 'models', 'spend': 'days'}[name]
        primary[name] = ('spend:sessions' if name == 'spend' and actual == 'sessions' else
                         'usage:' + ('pace_pairs' if actual == 'pace' else actual))
    if name in ('git', 'work', 'subagents'):
        primary[name] = name + ':' + ('models' if name == 'git' and view == 'summary' else view or {
            'git': 'models', 'work': 'summary', 'subagents': 'roles'}[name])
    return primary.get(name, name)


def window(name, selected, payload):
    supplied = payload.pop('_window', None)
    if supplied is not None:
        return supplied
    utc = name.startswith('sessions')
    extent = payload.pop('_observed_extent', None)
    view = selected.get('view')
    grain = ('day' if view in ('days', 'model_days') else 'month' if view == 'months' else
             ('month' if len((extent or {}).get('first_bucket', '')) == 7 else 'day') if view == 'trend' and extent else None)
    return {'start': selected.get('start'), 'end': selected.get('end'), 'end_inclusive': True,
            'time_zone': 'UTC' if utc else time_zone(), 'calendar': 'UTC' if utc else 'local',
            'grain': grain, 'observed_extent': extent}


def context(name, path, query, payload, namespace, collection_path=None, public_id=None):
    selected = selection(name, path, query, payload)
    dataset = descriptors(name, payload)
    snapshot = payload.pop('_source_snapshot_id', None)
    if snapshot is None:
        snapshot = digest({k: v for k, v in payload.items() if k not in ('as_of', 'page')})
    resolved_window = window(name, selected, payload)
    if isinstance(payload.get('window'), dict):
        old_window = payload['window']
        resolved_window.update({key: value for key, value in old_window.items() if value is not None})
        resolved_window['bounds_basis'] = 'source_bucket_extent'
        payload['window'] = resolved_window
    scope_key = public_id('tm_q', dataset, selected) if public_id else digest([dataset, selected])
    public_selection = {key: public.identity(value) for key, value in selected.items()}
    if selected.get('model') and public_id:
        public_selection['model_id'] = public_id('tm_m', selected['model'])
    if selected.get('area'):
        public_selection['area'] = public.label(selected['area']) if selected.get('profile') == 'local_labels' else None
        if public_id:
            public_selection['area_id'] = public_id('tm_w', selected['area'])
    if selected.get('ids'):
        public_selection['ids'] = selected['ids'].split(',')
    result = {'dataset_id': dataset, 'dataset_version': DATASET_VERSION, 'id_namespace': namespace,
              'source_snapshot_id': digest([snapshot, dataset, scope_key, namespace, resolved_window]), 'selection': public_selection,
              'selection_key': scope_key, 'window': resolved_window,
              'update_mode': 'coalesced_upsert_or_delete' if name == 'sessions/changes' else
                             'latest_state_upsert' if name == 'sessions' else 'replaceable_snapshot'}
    record_path = '/' + collection_path if collection_path else ''
    if name == 'sessions/{id}' and not collection_path:
        record_path = '/session'
    elif name == 'runtime-status':
        record_path = '/quota'
    elif name == 'sessions/changes':
        record_path = '/changes'
    elif name == 'sessions/compare':
        record_path = '/sessions'
    result['collections'] = [{'dataset_id': dataset, 'path': record_path}]
    if name == 'work' and collection_path and '/' in collection_path:
        result['collections'] = [{'dataset_id': 'work:' + payload['view'] + '_models', 'path': record_path}]
    if name == 'work' and payload.get('view') in ('summary', 'models'):
        arrays = ('areas', 'work_types', 'outcomes', 'tags') if payload.get('view') == 'summary' else ('scorecard', 'fit', 'pushback_by_model')
        result['collections'] = [{'dataset_id': 'work:' + key, 'path': '/' + key} for key in arrays]
    source_coverage = payload.setdefault('coverage', {})
    source_coverage.setdefault('source_complete', False if source_coverage.get('unavailable_runtimes')
                               or source_coverage.get('source_truncated') else source_coverage.get('complete'))
    source_coverage.setdefault('source_truncated', False)
    return result
