"""Typed record definitions extending the compact v1 dataset catalog."""

from copy import deepcopy
from token_meter.web import read_projections as public
from token_meter.services import work_setup


# Presence guarantees are explicit: adding a descriptor must not silently make
# a new response field mandatory. Nullability is an independent declaration.
SESSION_REQUIRED_FIELDS = frozenset("""
    active_seconds active_seconds_basis capabilities client context coverage ended_at
    executions last_activity_at last_activity_basis latest_execution_completed model
    model_ids model_provider models runtime session_id start_basis started_at state
    state_basis subagent throughput updated_at usage usage_basis wait_time
""".split())


def field(kind, *, nullable=True, **extra):
    return {'type': kind, 'nullable': nullable, **extra}


def obj(properties):
    return field('object', properties=properties, additionalProperties=False)


def numbers(names, kind='number'):
    return {name: field(kind) for name in names.split()}


def strings(names):
    return {name: field('string') for name in names.split()}


def definitions():
    boolean = {name: field('boolean') for name in public.AVAILABILITY.split()}
    usage = numbers('total_tokens input_tokens output_tokens', 'integer') | numbers('cost_usd discount_usd') | strings('cost_basis')
    return {
        'availability': obj(boolean),
        'session_usage': obj(usage),
        'session_context': obj(numbers('latest peak window latest_pct') | {'estimated': field('boolean')}),
        'session_throughput': obj(numbers('output_tps avg_ttft_ms throughput_samples timing_coverage') | {'available': field('boolean')}),
        'session_wait': obj(numbers('avg_s total_s max_s samples') | {'available': field('boolean')}),
        'execution_tokens': obj(numbers('input output cache_read cache_write cache_write_5m cache_write_1h cache_write_unspecified fresh_input tool_result total', 'integer')),
        'execution_timing': obj(numbers('active_seconds wait_seconds ttft_seconds start_ts end_ts duration_s')),
        'execution_context': obj(numbers('tokens window percentage')),
        'execution_counts': obj(numbers('tool_calls model_calls errors retries subagents attempts failed_attempts', 'integer')),
        'rate': obj(numbers('rate') | numbers('samples corrections', 'integer') | {'few_samples': field('boolean')}),
    }


def enrich(datasets, measures):
    types = definitions()
    session = datasets['sessions:sessions']
    session['dimensions']['session_id']['nullable'] = False
    session['fields'].update(strings('runtime client model model_provider state state_basis last_activity_basis start_basis usage_basis active_seconds_basis project branch repository_id branch_id git_context_basis'))
    session['fields'].update({'models': field('array', items={'type': 'string'}),
                              'model_ids': field('array', items={'type': 'string'}),
                              'latest_execution_completed': field('boolean'),
                              'executions': field('integer'), 'active_seconds': field('number', unit='seconds')})
    for name in ('started_at', 'last_activity_at', 'ended_at', 'updated_at'):
        session['fields'][name] = field('string', format='date-time')
    for name, definition in {'usage': 'session_usage', 'context': 'session_context',
                             'coverage': 'availability', 'throughput': 'session_throughput',
                             'wait_time': 'session_wait'}.items():
        session['fields'][name] = deepcopy(types[definition])
    session['fields']['capabilities'] = obj({key: obj({'loaded': field('integer'), 'used': field('integer'),
        'basis': field('string', enum=['session', 'configured', 'unavailable'])}) for key in ('skills', 'mcp_servers')})
    session['required_fields'] = sorted(SESSION_REQUIRED_FIELDS)
    for key in ('usage', 'context', 'coverage', 'capabilities', 'throughput', 'wait_time', 'models', 'model_ids', 'runtime', 'client', 'state', 'state_basis'):
        session['fields'][key]['nullable'] = key in ('runtime', 'client')
    for dataset in datasets.values():
        dataset['schema_version'] = '1.1'
        dataset['temporal_semantics'] = 'observation'
        if dataset['dataset'].startswith(('sessions:', 'usage:', 'subagents:', 'capabilities:')) or dataset['dataset'] == 'overview:snapshot':
            dataset['temporal_semantics'] = 'cumulative_observation'
        if dataset['dataset'].startswith('git:'):
            dataset['temporal_semantics'] = 'selected_window'
        if dataset['dataset'] in ('usage:days', 'usage:months', 'usage:model_days', 'git:days'):
            dataset['temporal_semantics'] = 'bucket_activity'
        if dataset['dataset'].startswith('work:') or dataset['dataset'] == 'spend:sessions':
            dataset['temporal_semantics'] = 'selected_window'
        dataset['identity_scope'] = ['exporter.deployment_id', 'id_namespace']
        # Requiredness and nullability are independent. Optional dimensions may be absent;
        # only the emitted key is guaranteed outside explicitly described session rows.
        key = dataset.get('key')
        dataset['required_fields'] = sorted(set(dataset.get('required_fields', ())) | ({key} if key and key in dataset['fields'] | dataset['dimensions'] else set()))
        dataset['metric_semantics'] = 'measure_catalog; disjoint rows only; repeated snapshots replace or version'
    # Metric rows retain source-dependent optional measures. Declare every allowed field.
    metric_names = public.METRICS.split()
    for name, dataset in datasets.items():
        if name.startswith(('usage:', 'spend:')) or name in ('overview:snapshot', 'work:sessions'):
            dataset['field_set'] = 'metric_row'
            for key in 'day month model provider runtime reasoning_effort usage_basis throughput_basis duration_basis'.split():
                if key not in dataset['dimensions']:
                    dataset['fields'][key] = field('string', **({'format': 'date'} if key == 'day' else {}))
            dataset['fields'].update({'availability': field('object', **{'$ref': '#/types/availability'}), 'coverage': field('object'),
                                     'provenance': field('object')})
    for dataset in ('sessions:executions', 'sessions:subagents', 'work:sessions', 'subagents:inventory'):
        datasets[dataset]['fields']['model_id'] = field('string')
    datasets['sessions:executions']['fields'].update(numbers('cost_usd discount_usd') | {'timestamp': field('number', unit='unix_seconds')})
    for name in ('tokens', 'timing', 'context', 'counts'):
        datasets['sessions:executions']['fields'][name] = deepcopy(types['execution_' + name])
    capabilities = datasets['capabilities:items']['fields']
    capabilities.update(strings('plugin_id measurement state source_kind last_used'))
    capabilities['member_capability_ids'] = field('array', items={'type': 'string'})
    capabilities['members'] = field('array', items={'type': 'string'})
    for key in 'sessions_used nested_calls advertised_sessions eager_sessions deferred_sessions eager_definition_tokens deferred_definition_tokens unused_eager_definition_tokens scanned_sessions'.split():
        capabilities[key] = field('integer')
    capabilities['unmeasurable'] = field('boolean')
    work = datasets['work:sessions']
    work['dimensions'] = {'record_key': field('string', nullable=False)}
    work['fields'].update(strings('session_id area_id area start last project'))
    work['fields'].update(numbers('match_cost match_requests corrections labeled_turns'))
    work['fields'].update({'area_guess': field('boolean'), 'tags': field('array', items={'type': 'string'})})
    work['required_fields'] = ['record_key']
    work['key_fields'] = ['record_key']
    for dataset in ('git:repositories', 'git:branches'):
        fields = datasets[dataset]['fields']
        fields.update(numbers('added deleted changed_lines commits pushes sessions days_active last_activity first_push last_push spend total_spend spend_per_commit cost covered_cost spend_per_1k comparable_changed_lines'))
        fields.update({'code_pushed': field('boolean'), 'hard': field('boolean'), 'status': field('string')})
    for key in ('at', 'day', 'date'):
        datasets['goals:trend']['dimensions'][key]['nullable'] = True
    datasets['goals:trend']['required_fields'] = ['record_key']
    datasets['sessions:changes']['fields']['session_id']['nullable'] = False
    datasets['sessions:changes']['required_fields'] = ['sequence', 'feed_generation', 'operation', 'session_id', 'updated_at']
    datasets['sessions:changes']['fields']['operation']['enum'] = ['upsert', 'delete']
    return datasets


def field_sets(measures=None):
    measures = measures or {}
    return {'metric_row': {**{key: field(measures.get(key, {}).get('type', 'boolean' if key == 'available' else 'number'))
                              for key in public.METRICS.split()},
                           **strings('day month model provider runtime reasoning_effort usage_basis throughput_basis duration_basis')}}


def envelope_fields():
    return {**strings('dataset_id dataset_version id_namespace source_snapshot_id selection_key update_mode'),
            'as_of': field('string', format='date-time'), 'selection': field('object'),
            'window': obj({'start': field('string'), 'end': field('string'), 'end_inclusive': field('boolean'),
                           'time_zone': field('string'), 'calendar': field('string'), 'grain': field('string'), 'bounds_basis': field('string'),
                           'observed_extent': obj(strings('first_bucket last_bucket'))}),
            'snapshot_sequence': field('integer'), 'source_revision': field('string'),
            'collections': field('array', items={'type': 'object'})}


def work_definitions():
    rate = definitions()['rate']
    model = strings('model model_id runtime')
    breakdown = obj(numbers('spend share requests sessions tasks judged_tasks resolved_tasks resolved_rate cost_per_resolved human_turns agent_turns agent_per_human') |
                    strings('key') | {'few_samples': field('boolean'), 'pushback': rate,
                    'outcomes': obj({key: field('integer') for key in ('accepted', 'recovered', 'ended_on_pushback', 'unclear', 'unjudged')}),
                    'best_model': obj(model | numbers('rate samples')), 'worst_model': obj(model | numbers('rate samples'))})
    point = obj(strings('week') | numbers('human_turns agent_turns agent_per_human') | {'few_samples': field('boolean')})
    agent = obj({'grain': field('string', enum=['day', 'week']), 'points': field('array', items=point)})
    effort_cell = obj(strings('effort') | numbers('requests spend cost_per_request') | {'rework': rate})
    return {
        'breakdown': obj({'overall': breakdown, 'work_type': field('array', items=breakdown),
                          'agent_trend': agent, 'models': field('array', items=obj(model | {
                              'overall': breakdown, 'work_type': field('array', items=breakdown), 'agent_trend': agent}))}),
        'rhythm': obj(numbers('sessions') | {'cells': field('array', items=obj(numbers('weekday hour sessions spend'))),
                      'bands': field('array', items=obj(strings('band') | numbers('sessions spend') | {'pushback': rate}))}),
        'effort_by_model': obj(numbers('unrecorded_spend unrecorded_models margin') | {'models': field('array', items=obj(model | numbers('spend') | {
            'efforts': field('array', items={'type': 'string'}),
            'rows': field('array', items=obj(strings('complexity') | {'cells': field('array', items=effort_cell)})),
            'verdicts': field('array', items=obj(strings('kind complexity lower higher') | numbers('lower_rate higher_rate lower_samples higher_samples saving saving_per_request')))}))}),
        'pushback_trend': obj({'grain': field('string', enum=['day', 'week']),
            'weekly': field('array', items=obj(strings('week') | numbers('rate samples corrections') | {'few_samples': field('boolean')})),
            'weekly_by_model': field('array', items=obj(model | {'weeks': field('array', items=obj(strings('week') | numbers('rate samples corrections') | {'few_samples': field('boolean')}))}))}),
        'agent_trend': obj({'overall': agent, 'models': field('array', items=obj(model | {'agent_trend': agent}))}),
    }


def enrich_work(datasets):
    for view, definition in work_definitions().items():
        datasets['work:' + view]['fields'][view] = field('object', **{'$ref': '#/types/work_' + view})
    for name in ('summary', 'models', 'right_sizing', 'suggestions', 'status'):
        datasets['work:' + name]['fields']['status'] = field('object', **{'$ref': '#/types/work_status'})
    summary = datasets['work:summary']['fields']
    summary.update({'areas': field('array', items=obj(strings('area area_id') | numbers('requests sessions_started spend_usd guessed_spend_usd'))),
                    'work_types': field('array', items=obj(strings('work_type') | numbers('tasks spend_usd cost_per_task_usd judged_tasks resolved_tasks resolved_rate cost_per_resolved_usd median_requests') | {'pushback': definitions()['rate']})),
                    'outcomes': field('array', items=obj(strings('outcome') | numbers('sessions spend_usd'))),
                    'tags': field('array', items=obj(strings('tag') | numbers('sessions spend_usd spend_share judged_sessions resolved_rate'))),
                    'turns': obj(numbers('human_turns agent_turns agent_turns_per_human_turn')),
                    'pushback': definitions()['rate'], 'thresholds': obj(numbers('marathon_s long_run big_spend team_children')),
                    'filters': obj({'runtimes': field('array', items={'type': 'string'})})})
    for name in ('models', 'suggestions'):
        for key, descriptor in datasets['work:' + name]['fields'].items():
            if descriptor['type'] == 'array' and 'items' not in descriptor:
                descriptor['items'] = field('object', **{'$ref': '#/types/work_model_metrics'})
    datasets['work:right_sizing']['fields']['right_sizing'] = obj({'tiers_known': field('boolean'),
        'by_tier': field('array', items=obj(strings('complexity tier flag') | numbers('requests sessions spend_usd') | {'pushback': definitions()['rate']})),
        'by_effort': field('array', items=obj(strings('complexity effort flag') | numbers('requests sessions spend_usd') | {'pushback': definitions()['rate']})),
        'flagged': obj(numbers('requests sessions spend_usd labeled_spend_usd spend_share'))})
    datasets['work:status']['fields']['settings'] = obj({**strings('model'),
        **numbers('paused_until backfill_days'), 'rate_per_minute': field(['string', 'integer'], enum=['auto', 5, 10, 20, 40, 60]),
        **{k: field('boolean') for k in 'supported enabled pause_on_battery live_notifications'.split()},
        'areas': field('array', items=obj(strings('area area_id description')))})
    status = datasets['work:status']['fields']['status']
    # Status uses the shared definition with setup/configuration extensions in that definition.
    for parent, array, grain, keys in (
            ('summary', 'areas', 'work_area', ['area_id']),
            ('summary', 'work_types', 'work_type_economics', ['work_type']),
            ('summary', 'outcomes', 'work_outcome', ['outcome']),
            ('summary', 'tags', 'work_tag', ['tag']),
            ('models', 'scorecard', 'work_model_scorecard', ['model_id', 'runtime']),
            ('models', 'fit', 'work_model_work_type_fit', ['model_id', 'runtime', 'work_type']),
            ('models', 'pushback_by_model', 'work_model_pushback', ['model_id', 'runtime'])):
        name = 'work:' + array
        datasets[name] = {'dataset': name, 'schema_version': '1.1', 'grain': grain, 'key': None,
            'key_fields': keys, 'dimensions': {key: field('string', nullable=key == 'runtime') for key in keys},
            'fields': {}, 'record_schema': {'$ref': '#/datasets/work:' + parent + '/fields/' + array + '/items'},
            'update': 'replaceable_snapshot', 'temporal_semantics': 'selected_window'}
    for view, array in (('breakdown', 'models'), ('effort_by_model', 'models'),
                        ('pushback_trend', 'weekly_by_model'), ('agent_trend', 'models')):
        name = 'work:' + view + '_models'
        datasets[name] = {'dataset': name, 'schema_version': '1.1', 'grain': 'work_' + view + '_model',
            'key': None, 'key_fields': ['model_id', 'runtime'],
            'dimensions': {'model_id': field('string', nullable=False), 'runtime': field('string')},
            'fields': {}, 'record_schema': {'$ref': '#/types/work_' + view + '/properties/' + array + '/items'},
            'update': 'replaceable_snapshot', 'temporal_semantics': 'selected_window'}
    return datasets


def all_types():
    work = work_definitions()
    shared = {
        'work_model_metrics': model_metric_schema(),
        'work_breakdown_row': work['breakdown']['properties']['overall'],
        'work_agent_series': work['agent_trend']['properties']['overall'],
        'work_status': obj({'supported': field('boolean'), 'enabled': field('boolean'),
            'paused': field('boolean'), **strings('state reason model'),
            **numbers('pending queued eta_s retry_at paused_until model_versions labels error_at labeled_sessions_total pending_requests'),
            'model_change': field('boolean'),
            'setup': obj({**{key: field('integer', unit='bytes') for key in ('done_bytes', 'total_bytes', 'needed_bytes')},
                          'attempts': field('integer'), 'retry_at': field('number', unit='unix_seconds'),
                          'managed': field('boolean'), 'ollama_version': field('string'),
                          'state': field('string', enum=[work_setup.IDLE, work_setup.CHECKING, work_setup.INSTALLING,
                              work_setup.STARTING, work_setup.DOWNLOADING, work_setup.IMPORTING, work_setup.READY, work_setup.FAILED]),
                          'failed_during': field('string', enum=[work_setup.IDLE, work_setup.CHECKING, work_setup.INSTALLING,
                              work_setup.STARTING, work_setup.DOWNLOADING, work_setup.IMPORTING, work_setup.READY, work_setup.FAILED]),
                          'reason': field('string', enum=['', *work_setup.REASONS])})}),
    }
    types = definitions() | shared | {'work_' + name: schema for name, schema in work.items()}
    return {key: compact(value, types, root=True) for key, value in types.items()}


def compact(value, types, root=False):
    if isinstance(value, dict):
        if not root:
            name = next((key for key, item in types.items() if item == value), None)
            if name:
                return field(value.get('type', 'object'), **{'$ref': '#/types/' + name})
        return {key: compact(child, types) for key, child in value.items()}
    if isinstance(value, list):
        return [compact(child, types) for child in value]
    return value


def model_metric_schema():
    return {'type': 'object', 'properties': {
                    **strings('model model_id runtime work_type tier kind complexity from_model from_model_id to_model to_model_id from_runtime to_runtime'),
                    **numbers('tasks sessions spend_usd cost_per_task_usd judged_tasks judged_sessions resolved_rate cost_per_resolved_usd estimated_saving_usd'),
                    'pushback': definitions()['rate'], 'lowest_pushback': field('boolean'),
                    'from_models': field('array', items=obj(strings('model model_id runtime'))),
                    'to_models': field('array', items=obj(strings('model model_id runtime'))),
                    **strings('effort tier lower_effort higher_effort'),
                    **numbers('threshold_turns cost_ratio_long_to_short long_cost_per_turn_usd short_cost_per_turn_usd from_resolved_rate to_resolved_rate from_output_usd_per_mtok to_output_usd_per_mtok from_cost_per_resolved_usd to_cost_per_resolved_usd from_pushback_rate to_pushback_rate lower_pushback_rate higher_pushback_rate lower_samples higher_samples saving_per_request_usd'),
                    'untested_on_harder_work': field('boolean'),
                    'lowest_pushback_for': field('array', items={'type': 'string'}),
                    'highest_pushback_for': field('array', items={'type': 'string'})}}
