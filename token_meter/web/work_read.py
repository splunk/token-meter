"""Expose existing Work insights through the local HTTP API.

Adapt already-computed Work aggregates into allowlisted views of metrics,
classification labels, stable public identifiers, coverage, and status for
generic API clients. Reuse existing aggregates and projection helpers rather
than introducing a separate calculation or classification pipeline.

Responses exclude raw prompts, assistant replies, reasoning, and tool contents.
HTTP-specific projections live here so the existing MCP tool's behavior and
response contract remain unchanged.
"""

from token_meter.mcp.delivery import work_stats_projection
from token_meter.services import work_setup
from token_meter.web import read_projections as public

SETUP_STATES = (work_setup.IDLE, work_setup.CHECKING, work_setup.INSTALLING, work_setup.STARTING,
                work_setup.DOWNLOADING, work_setup.IMPORTING, work_setup.READY, work_setup.FAILED)

VIEWS = ('summary', 'models', 'right_sizing', 'suggestions', 'trend', 'sessions',
         'breakdown', 'rhythm', 'effort_by_model', 'pushback_trend', 'agent_trend')

PAGED_MODEL_COLLECTIONS = {'breakdown': 'models', 'effort_by_model': 'models',
                           'pushback_trend': 'weekly_by_model', 'agent_trend': 'models'}
PAGED_VIEWS = frozenset(('sessions', 'trend', *PAGED_MODEL_COLLECTIONS))

NUMBERS = frozenset('''spend share requests sessions tasks judged_tasks resolved_tasks resolved_rate cost_per_resolved
 cost_per_task median_requests human_turns agent_turns agent_per_human few_samples rate samples corrections
 labeled_turns spend_usd cost_usd pushes commits changed_lines judged_sessions available tiers_known
 turns_total sessions_total spend_total partial count hour weekday day_period n known unknown unrecorded_spend
 unrecorded_requests recorded_requests recorded_spend total_spend total_requests saving min_samples
 low high delta ci_low ci_high enough significant lower_rate higher_rate lower_samples higher_samples
 confidence complexity_confidence margin p_value reliable spend_share sessions_started guessed_spend_usd
 cost_per_task_usd cost_per_resolved_usd agent_turns_per_human_turn estimated_saving_usd
 cheaper available_spend covered_spend amount value total max min baseline comparison difference
 labeled_spend average median duration_s start_hour median_s p95_s share_pct missing_sessions
 marathon_s long_run big_spend team_children cost_per_request saving_per_request unrecorded_models
 unrecorded_spend_usd unknown_spend unknown_spend_usd recorded_spend_usd
'''.split())
TEXT = frozenset('''key work_type complexity tier effort outcome tag kind flag grain week day bucket period
 band verdict label from_effort to_effort low_effort high_effort name reason measure statistic status basis
 lower higher effort_low effort_high model_family from_runtime to_runtime runtime
'''.split())
STRUCTURES = frozenset('''overall work_type models agent_trend points weekly weekly_by_model weeks cells bands
 filters runtimes rows verdicts unrecorded coverage thresholds items rework pushback best_model worst_model
 right_sizing by_tier by_effort effort flagged efforts complexities by_model outcomes lowest_pushback_for
 highest_pushback_for best_at worst_at recommendations suggestions effort_changes scorecard fit
 pushback_by_model turns work_types areas tags sessions_by_outcome spend_by_area_usd
 cost requests sessions spend_usd requests_by_effort spend_by_effort labels
'''.split())


def project_tree(value, feed, areas, labels=False, model_names=None, trusted=False):
    if isinstance(value, list):
        return [project_tree(v, feed, areas, labels, model_names, trusted) for v in value]
    if not isinstance(value, dict):
        return public.scalar(value) if not isinstance(value, str) else value if trusted else public.identity(value)
    out = {}
    for key, child in value.items():
        if key in ('model', 'from_model', 'to_model'):
            out[key + '_id' if key != 'model' else 'model_id'] = (child if model_names is not None and child in model_names else feed.public_id('tm_m', child)) if child else None
            out[key] = model_names[child] if model_names is not None and child in model_names else public.identity(child)
        elif key == 'area':
            out['area_id'] = feed.public_id('tm_w', child) if child else None
            out[key] = public.label(child) if labels else areas.get(child)
        elif key in NUMBERS:
            out[key] = project_tree(child, feed, areas, labels, model_names, trusted) if isinstance(child, (dict, list)) else public.scalar(child)
        elif key in TEXT:
            out[key] = project_tree(child, feed, areas, labels, model_names, trusted) if isinstance(child, (dict, list)) else public.identity(child)
        elif key in STRUCTURES:
            out[key] = project_tree(child, feed, areas, labels, model_names, trusted)
        elif key in ('single_shot', 'accepted', 'recovered', 'ended_on_pushback', 'unclear', 'pending', 'unjudged'):
            out[key] = public.scalar(child)
        elif key in areas:
            alias = public.label(key) if labels else areas[key]
            if alias:
                out[alias] = public.scalar(child)
        elif trusted:
            out[key] = project_tree(child, feed, areas, labels, model_names, trusted)
    return out


def status_view(payload):
    settings, status = payload.get('settings') or {}, payload.get('status') or {}
    state = public.identity(status.get('state'))
    enabled = bool(settings.get('enabled', status.get('enabled', False)))
    return {'supported': bool(settings.get('supported', status.get('supported', False))),
            'enabled': enabled, 'paused': state == 'paused',
            'state': state, 'reason': public.identity(status.get('reason')),
            **public.fields(status, 'pending queued eta_s retry_at paused_until model_versions labels error_at'),
            'model': public.identity(status.get('model') or settings.get('model')),
            'labeled_sessions_total': public.scalar(status.get('labels')),
            'pending_requests': public.scalar(status.get('pending'))}


def settings_view(payload, feed, labels=False):
    settings, status = payload.get('settings') or {}, payload.get('status') or {}
    result = {'status': status_view(payload), 'settings': {
        **public.fields(settings, 'supported enabled paused_until pause_on_battery live_notifications backfill_days'),
        **public.fields(settings, 'model', public.identity),
        'rate_per_minute': settings.get('rate_per_minute') if settings.get('rate_per_minute') in ('auto', 5, 10, 20, 40, 60) else None,
        'areas': []}}
    for i, row in enumerate(settings.get('areas') or (), 1):
        name = row.get('name')
        item = {'area_id': feed.public_id('tm_w', name), 'area': 'area_' + str(i)}
        if labels:
            item.update(area=public.label(name), description=public.label(row.get('description')))
        result['settings']['areas'].append(item)
    for key in ('setup', 'model_change'):
        item = status.get(key)
        if key == 'model_change' and isinstance(item, bool):
            result['status'][key] = item
        elif key == 'setup' and isinstance(item, dict):
            result['status'][key] = {
                **public.fields(item, 'done_bytes total_bytes needed_bytes attempts retry_at managed'),
                **public.fields(item, 'ollama_version', public.identity),
                'state': item.get('state') if item.get('state') in SETUP_STATES else None,
                'reason': item.get('reason') if item.get('reason') in ('', *work_setup.REASONS) else None,
                'failed_during': item.get('failed_during') if item.get('failed_during') in SETUP_STATES else None}
    return result


def all_views(payload, period, runtime, feed):
    model_names = {}
    def identities(node):
        if isinstance(node, list):
            return [identities(v) for v in node]
        if not isinstance(node, dict):
            return node
        result = {}
        for key, value in node.items():
            if key in ('model', 'from_model', 'to_model') and isinstance(value, str) and value:
                identity = feed.public_id('tm_m', value)
                model_names[identity] = public.identity(value)
                result[key] = identity
            else:
                result[key] = identities(value)
        return result
    evidence = identities(payload.get('insights') or {})
    areas = {name: 'area_' + str(i) for i, name in enumerate(evidence.get('areas') or (), 1)}
    status = status_view(payload)
    result = {}
    for labels in (False, True):
        for view in VIEWS:
            if view in ('sessions', 'trend'):
                continue
            if view in ('summary', 'models', 'right_sizing', 'suggestions'):
                item = work_stats_projection(evidence, status, period, runtime, view)
                if view == 'summary':
                    item['thresholds'] = project_tree((evidence.get('tags') or {}).get('thresholds') or {}, feed, areas, labels, model_names)
                    item['filters'] = {'runtimes': [public.identity(v) for v in (evidence.get('filters') or {}).get('runtimes') or ()]}
                if view == 'models':
                    for row, original in zip(item.get('scorecard') or (), evidence.get('model_scorecard') or ()):
                        row['judged_sessions'] = public.scalar(original.get('judged_sessions'))
                item = project_tree(item, feed, areas, labels, model_names, trusted=True) | {
                    key: item[key] for key in ('ok', 'schema_version', 'data_scope', 'available', 'caveat', 'period', 'runtime', 'view', 'grain', 'coverage') if key in item}
            else:
                if view == 'pushback_trend':
                    original = {k: (evidence.get('rework') or {}).get(k) for k in ('grain', 'weekly', 'weekly_by_model')}
                elif view == 'agent_trend':
                    breakdown = evidence.get('breakdown') or {}
                    original = {'overall': breakdown.get('agent_trend'),
                                'models': [{k: row.get(k) for k in ('model', 'runtime', 'agent_trend')}
                                           for row in breakdown.get('models') or ()]}
                else:
                    original = evidence.get(view) or {}
                item = {view: project_tree(original, feed, areas, labels, model_names), 'available': True,
                        'coverage': public.fields(evidence.get('coverage'), 'sessions labeled_sessions turns labeled_turns requests labeled_requests')}
            item.update(view=view, period=period, runtime=runtime or None, status=status)
            result[(view, labels)] = item
    return result


def trend_rows(evidence, labels=False):
    areas = [v for v in evidence.get('areas') or () if isinstance(v, str)]
    rows = []
    for row in evidence.get('allocation') or ():
        bucket = public.identity(row.get('month'))
        if not bucket:
            continue
        item = {'bucket': bucket, 'partial': bool(row.get('partial')),
                'requests': public.scalar(row.get('turns_total')), 'sessions_started': public.scalar(row.get('sessions_total')),
                'spend_usd': public.scalar(row.get('spend_total')),
                'spend_by_area_usd': {key: public.scalar(value) for key, value in (row.get('spend') or {}).items() if key in areas},
                'sessions_by_outcome': {key: public.scalar(value) for key, value in (row.get('outcomes') or {}).items()
                    if key in ('single_shot', 'accepted', 'recovered', 'ended_on_pushback', 'unclear', 'pending')}}
        rows.append(item)
    return public.work_labels({'rows': rows}, areas, labels)['rows']
