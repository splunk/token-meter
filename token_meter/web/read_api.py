"""Versioned read routes over Token Meter's existing web-server evidence."""

import datetime
import hashlib
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from urllib.parse import parse_qs

from token_meter.mcp.contracts import MCPQueryError, bounded_page, normalize_limit, read_cursor
from token_meter.mcp.delivery import (
    git_stats_projection, normalize_git_arguments, normalize_work_arguments,
    work_stats_projection,
)
from token_meter.projections import AGENT_FIELDS, AGENT_TOTAL_FIELDS
from token_meter.web import read_projections as public, read_schema, read_context, work_read, read_contracts
from token_meter.web.read_snapshots import SnapshotPages
from token_meter.web.session_feed import ACTIVE_SECONDS, ApiError, PAGE_BYTES, encode

PREFIX = "/api/v1/"
SCHEMA_BYTES = 128 * 1024
CURSOR_PARAMETER = "cursor"
PARAMETERS = read_schema.read_parameters()
SESSION_ID = re.compile(r"tm_s_[0-9a-f]{40}")
AGENT_ATTENTION_CODES = frozenset((
    "active_cost_concentration", "peer_cost_outlier", "retry_pressure",
))
HTTP_ERRORS = {
    "invalid_argument": "The request contains an invalid parameter.",
    "unauthorized": "Unauthorized.",
    "profile_not_allowed": "Local labels are disabled by the API configuration.",
    "invalid_checkpoint": "The session checkpoint is invalid.",
    "stale_cursor": "The result changed. Restart pagination.",
    "cursor_expired": "The session checkpoint expired. Take a new snapshot.",
    "resource_not_found": "The requested resource could not be found.",
    "session_inventory_loading": "Token Meter is preparing its session inventory.",
    "response_too_large": "The response exceeds the size limit.",
    "source_unavailable": "Token Meter evidence is temporarily unavailable.",
    "feed_schema_unsupported": "This Token Meter version cannot read the session feed state.",
    "internal_error": "Token Meter could not complete this API request.",
}


def resource(path):
    if path == PREFIX + "changes":
        return "sessions/changes"
    if not path.startswith(PREFIX):
        return None
    name = path[len(PREFIX):]
    if name in PARAMETERS and name != "sessions/{id}":
        return name
    if name.startswith("sessions/") and SESSION_ID.fullmatch(name.removeprefix("sessions/")):
        return "sessions/{id}"
    return None


def operation(method, path):
    return read_schema.operation(method, path)


def error_body(code):
    return {"error": {"code": code, "message": HTTP_ERRORS[code], "resync_required": code == "cursor_expired"}}


def _parse_query(raw, allowed):
    if len(raw) > 4096:
        raise ApiError(400, "invalid_argument")
    try:
        values = parse_qs(raw, keep_blank_values=True, max_num_fields=20)
    except ValueError:
        raise ApiError(400, "invalid_argument") from None
    if any(key not in allowed or len(items) != 1 or not items[0] or len(items[0]) > (
        2048 if key == CURSOR_PARAMETER else 256
    ) for key, items in values.items()):
        raise ApiError(400, "invalid_argument")
    return {key: items[0] for key, items in values.items()}


def _query(name, raw):
    result = _parse_query(raw, PARAMETERS[name].split())
    if "profile" in result and result["profile"] not in ("default", "local_labels"):
        raise ApiError(400, "invalid_argument")
    if "limit" in result and not re.fullmatch(r"[1-9][0-9]{0,2}", result["limit"]):
        raise ApiError(400, "invalid_argument")
    return result


def validate_operation_query(method, path, raw):
    """Apply the operation catalog's basic query contract to legacy handlers."""
    declaration = operation(method, path)
    if declaration is None:
        raise ApiError(404, "resource_not_found")
    parameters = declaration.get("parameters", {})
    result = _parse_query(raw, parameters)
    for key, metadata in parameters.items():
        if metadata.get("required") and key not in result:
            raise ApiError(400, "invalid_argument")
        if key in result and "enum" in metadata and result[key] not in metadata["enum"]:
            raise ApiError(400, "invalid_argument")
    return result


def _pick(query, key, default, allowed):
    value = query.get(key, default)
    if value not in allowed:
        raise ApiError(400, "invalid_argument")
    return value


def _time_range(query, day=False):
    bounds = []
    for key in ("start", "end"):
        value = query.get(key)
        if value is None:
            bounds.append(None)
            continue
        if day:
            try:
                bounds.append(datetime.date.fromisoformat(value).isoformat())
            except (ValueError, OverflowError):
                raise ApiError(400, "invalid_argument") from None
            continue
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value):
            raise ApiError(400, "invalid_argument")
        try:
            parsed = datetime.datetime.fromisoformat(value[:-1] + "+00:00")
        except (ValueError, OverflowError):
            raise ApiError(400, "invalid_argument") from None
        bounds.append(public.timestamp(parsed.timestamp()))
    if all(bounds) and bounds[0] > bounds[1]:
        raise ApiError(400, "invalid_argument")
    return bounds


def _in_window(value, start, end):
    return (not start and not end) or bool(value and (not start or value >= start) and (not end or value <= end))


def _revision(value):
    return hashlib.sha256(encode(value)).hexdigest()[:32]


def _page(name, rows, query, revision=None, max_bytes=PAGE_BYTES - 8192):
    limit = normalize_limit(query.get("limit"), 20, 100)
    binding = [name, {key: value for key, value in query.items() if key != CURSOR_PARAMETER}]
    revision = revision or _revision(rows)
    offset = read_cursor(query["cursor"], binding, revision) if CURSOR_PARAMETER in query else 0
    return bounded_page(rows, offset=offset, limit=limit, query=binding, revision=revision, max_bytes=max_bytes)


def _collection(name, rows, query, key="items", revision=None, view=None):
    schema_name = "sessions" if name.startswith("sessions/") else name
    model = read_schema.row_key_info(schema_name, view or query.get("view") or key)
    if model and name != "sessions":
        rows = read_schema.add_keys(rows, model)
    page = _page(name, rows, query, revision)
    dates = sorted(str(r.get('day') or r.get('month') or r.get('bucket')) for r in rows
                   if r.get('day') or r.get('month') or r.get('bucket'))
    result = {key: page.pop("items"), "page": page,
              "_observed_extent": {'first_bucket': dates[0], 'last_bucket': dates[-1]} if dates else None,
              "_source_snapshot_id": _revision(rows), "_collection_path": key}
    if model:
        result["grain"] = model[0]
    return result


class ReadAPI:
    def __init__(self, feed, *, cross, discovery_failures, session_state, git, work,
                 work_sessions, goals, quotas, health, pricing, compare, spend_sessions=lambda *_: ({}, 503), work_status=None, work_revision=lambda: None, git_context=lambda _: None):
        self.feed = feed
        self.cross = cross
        self.discovery_failures = discovery_failures
        self.session_state = session_state
        self.git = git
        self.work = work
        self.work_sessions = work_sessions
        self.goals = goals
        self.quotas = quotas
        self.health = health
        self.pricing = pricing
        self.compare = compare
        self.spend_sessions = spend_sessions
        self.work_status = work_status
        self.work_revision = work_revision
        self.git_context = git_context
        self.settings = lambda: {'enabled': False, 'token_configured': False, 'labels': {'allow_local_labels': False}, 'default_profile': 'default', 'allowed_profiles': ['default']}
        self.session_pages = SnapshotPages()
        self.work_cache = OrderedDict()
        self.work_lock = threading.RLock()

    def response(self, path, raw_query, known_etag=""):
        name = resource(path)
        try:
            query = _query(name, raw_query)
            payload = self._resource(name, path, query)
            coverage = payload.setdefault('coverage', {})
            coverage.setdefault('source_truncated', False)
            coverage.setdefault('source_complete', False if coverage.get('source_truncated') or coverage.get('unavailable_runtimes') else coverage.get('complete'))
            row_path = payload.pop('_collection_path', None)
            source_id = payload.get('_source_snapshot_id')
            if source_id is not None:
                payload['_source_snapshot_id'] = _revision([source_id, {k: v for k, v in payload.items()
                    if k not in ((row_path or '').split('/')[0], 'as_of', 'page', '_source_snapshot_id', 'checkpoint')}])
            metadata = read_context.context(name, path, query, payload, payload.get('id_namespace') or self.feed.namespace(), row_path, self.feed.public_id)
            as_of = payload.pop("as_of", None)
            revision = _revision([name, {k: v for k, v in query.items() if k != CURSOR_PARAMETER}, payload, metadata])
            tag = f'"{revision}"'
            headers = {}
            if name not in ("schema", "sessions/changes"):
                headers["ETag"] = "W/" + tag
                known = {value.strip().removeprefix("W/") for value in known_etag.split(",")}
                if tag in known or "*" in known:
                    return 304, b"", headers
            body = encode({"api_version": "1.0", "data_scope": name, "dataset": name, "as_of": as_of,
                           "revision": revision, "coverage": {}, **metadata, **payload})
            max_response_bytes = SCHEMA_BYTES if name == "schema" else PAGE_BYTES
            if len(body) > max_response_bytes:
                raise ApiError(413, "response_too_large")
            return 200, body, headers
        except MCPQueryError as error:
            if error.code == "stale_cursor":
                status, code = 409, "stale_cursor"
            elif error.code == "response_too_large":
                status, code = 413, "response_too_large"
            else:
                status, code = 400, "invalid_argument"
        except ApiError as error:
            status, code = error.status, error.code
        except (OSError, sqlite3.Error):
            status, code = 503, "source_unavailable"
        except Exception:
            status, code = 500, "internal_error"
        return status, encode(error_body(code)), {"Retry-After": "3"} if status == 503 else {}

    def _resource(self, name, path, query):
        if name == 'settings':
            return {**self.settings(), 'limits': {
                'default_page_items': 20, 'max_page_items': 100, 'max_page_response_bytes': PAGE_BYTES,
                'schema_max_response_bytes': SCHEMA_BYTES,
                'session_snapshot_ttl_seconds': self.session_pages.ttl,
                'session_snapshot_capacity': self.session_pages.capacity,
                'session_snapshot_max_bytes': self.session_pages.max_bytes,
                'session_change_max_entries': self.feed.max_changes,
                'session_change_retention_seconds': self.feed.retention},
                'polling': {'recommended_interval_seconds': 30}}
        if name == "schema":
            return {"limits": {"max_page_items": 100, "max_response_bytes": SCHEMA_BYTES,
                               "max_page_response_bytes": PAGE_BYTES,
                               "session_change_max_entries": self.feed.max_changes,
                               "session_change_retention_seconds": self.feed.retention},
                    "polling": {"recommended_interval_seconds": 30},
                    "operations": read_schema.operation_catalog(),
                    "profiles": ["default", "local_labels"],
                    "datasets": read_schema.datasets(),
                    "measure_catalog": read_schema.measure_catalog(),
                    "field_sets": read_contracts.field_sets(read_schema.measure_catalog()),
                    "types": read_contracts.all_types(),
                    "measure_sets": read_schema.measure_sets(),
                    "response_envelope": {"type": "object", "required": [
                        "api_version", "data_scope", "dataset", "revision", "coverage",
                    ], "properties": {
                        "api_version": {"type": "string", "const": "1.0"},
                        "data_scope": {"type": "string"}, "dataset": {"type": "string"},
                        "as_of": {"type": ["string", "null"], "format": "date-time"},
                        "revision": {"type": "string"}, "coverage": {"type": "object"},
                        "grain": {"type": "string"}, "page": {"type": "object"},
                        **read_contracts.envelope_fields(),
                    }},
                    "errors": {
                        "400": ["invalid_argument", "invalid_checkpoint"], "401": "unauthorized", "403": ["forbidden_origin", "profile_not_allowed"],
                        "404": "resource_not_found", "409": "stale_cursor", "410": "cursor_expired",
                        "413": "response_too_large", "500": "internal_error",
                        "503": ["source_unavailable", "session_inventory_loading", "feed_schema_unsupported"],
                    },
                    "time": {"timestamps": "RFC 3339 UTC", "day_buckets": "Token Meter local calendar"},
                    "coverage_semantics": {"missing": "not measured", "partial": "some evidence is unavailable",
                                           "estimated": "derived approximation", "truncated": "bounded source history"},
                    "session_states": ["active", "inactive_unknown"],
                    "derived_measures": {
                        "efficiency": {
                            "output_per_dollar": {
                                "unit": "output_tokens/USD", "aggregation": "ratio_of_sums",
                                "numerator": "cost_covered_output_tokens",
                                "denominator": "cost_covered_cost",
                                "requires": ["availability.output_tokens", "availability.cost",
                                             "cost_covered_executions > 0", "cost_covered_cost > 0"],
                            },
                            "reasoning_ratio": {
                                "unit": "ratio", "aggregation": "ratio_of_sums",
                                "numerator": "reasoning_tokens", "denominator": "reasoning_output_tokens",
                                "requires": ["availability.reasoning_tokens", "reasoning_output_tokens > 0"],
                            },
                            "context_load": {
                                "unit": "input_tokens/output_token", "aggregation": "ratio_of_sums",
                                "numerator": "io_covered_input_tokens",
                                "denominator": "io_covered_output_tokens",
                                "requires": ["io_covered_executions > 0", "io_covered_output_tokens > 0"],
                            },
                            "cache_hit_ratio": {
                                "unit": "ratio", "aggregation": "ratio_of_sums",
                                "numerator": "cache_read_tokens",
                                "denominator": "cache_covered_input_tokens",
                                "requires": ["availability.cache", "cache_covered_input_tokens > 0"],
                            },
                        },
                    },
                    "subagent_attention_codes": sorted(AGENT_ATTENTION_CODES),
                    "session_active_seconds": ACTIVE_SECONDS,
                    "runtime_ids": self.health().get("runtime_ids", [])}
        if name == "work/status":
            payload = self.work_status() if self.work_status else self.work('6', '', '')[0]
            return {'as_of': public.timestamp(time.time()),
                    **work_read.settings_view(payload, self.feed, query.get('profile') == 'local_labels')}
        if name == "sessions/changes":
            if "after" not in query:
                raise ApiError(400, "invalid_argument")
            return self.feed.changes(query["after"], limit=normalize_limit(query.get("limit"), 20, 100))
        if name.startswith("sessions"):
            return self._sessions(name, path, query)
        if name == "runtime-status":
            health = self.health()
            return {
                **public.fields(health, "page_ready state_ready inventory_ready sources port pricing_recalculating"),
                **public.fields(health, "pricing_revision", public.identity),
                "runtime_ids": health["runtime_ids"],
                "coverage": {"unavailable_runtimes": self.discovery_failures()},
                "quota": [public.quota(row) for row in self.quotas()],
            }

        cross = self.cross()
        if cross is None:
            raise ApiError(503, "source_unavailable")
        if name == "overview":
            result = public.metric_row(cross)
            result.pop("sessions", None)
            result["providers"] = [public.metric_row(row) for row in (cross.get("providers") or ())[:32]]
            result["current_session_count"] = len(cross.get("current_sessions") or ())
            result["pricing_revision"] = public.identity(cross.get("pricing_revision"))
        elif name in ("usage", "models", "spend"):
            result = self._usage(name, cross, query)
        elif name == "capabilities":
            result = self._capabilities(cross.get("capabilities") or {}, query)
        elif name == "git":
            result = self._git(query)
        elif name == "work":
            result = self._work(query)
        elif name == "subagents":
            result = self._subagents(cross.get("agent_usage") or {}, query)
        elif name == "goals":
            result = self._goals(cross, query)
        else:
            pricing = self.pricing()
            rows = [{"model_id": self._model_id(row.get("model")),
                     **public.fields(row, "builtin overridden custom active effective_from periods"),
                     **public.fields(row, "provider model source", public.identity),
                     "prices": public.fields(row.get("prices"), "input output cache_read cache_write cache_write_5m cache_write_1h")}
                    for row in pricing.get("models") or ()]
            result = {"currency": "USD", "unit": "per 1M tokens",
                      **_collection(name, rows, query, "models")}
        if result.get('as_of') is None:
            result['as_of'] = public.timestamp(cross.get('generated_at'))
        result.setdefault('pricing_revision', public.identity(cross.get('pricing_revision')))
        result.setdefault("coverage", {})
        result["coverage"] = {**result["coverage"], "unavailable_runtimes": self.discovery_failures()}
        return result

    def _sessions(self, name, path, query):
        if name == 'sessions':
            start, end = _time_range(query)
            _pick(query, 'state', 'active', ('active', 'inactive_unknown'))
            binding = {k: v for k, v in query.items() if k != CURSOR_PARAMETER}
            binding.setdefault('limit', '20')
            binding.setdefault('profile', 'default')
            if query.get(CURSOR_PARAMETER):
                key, item, offset = self.session_pages.read(query['cursor'], binding)
            else:
                snapshot, namespace, checkpoint = self.feed.capture()
                rows = [self._session_labels(row, snapshot, query) for row in snapshot.rows
                        if all(row.get(k) == query[k] for k in ('runtime', 'client', 'state') if k in query)
                        and ('model' not in query or query['model'] in row['models'] or row['model'] == query['model'])
                        and _in_window(row['last_activity_at'], start, end)]
                full = not set(query).difference(('cursor', 'limit', 'profile')) and query.get('profile', 'default') == 'default'
                metadata = {'as_of': public.timestamp(snapshot.as_of), 'id_namespace': namespace,
                            'snapshot_sequence': snapshot.sequence, 'grain': 'session',
                            '_source_snapshot_id': snapshot.revision,
                            'coverage': {'complete': not snapshot.unavailable_runtimes,
                                         'unavailable_runtimes': list(snapshot.unavailable_runtimes)},
                            'checkpoint': checkpoint if full and not snapshot.unavailable_runtimes else None,
                            '_collection_path': 'sessions'}
                key, item = self.session_pages.create(binding, snapshot.revision + _revision(rows), rows, metadata)
                offset = 0
            result = self.session_pages.page(key, item, offset, normalize_limit(query.get('limit'), 20, 100))
            if result['page']['next_cursor']:
                result['checkpoint'] = None
            # Include scan identity in the response hash so expired scans cannot return304 with dead cursors.
            result['scan_id'] = key
            return result
        snapshot = self.feed.snapshot()
        result = {'as_of': public.timestamp(snapshot.as_of),
                  'coverage': {'complete': not snapshot.unavailable_runtimes,
                               'unavailable_runtimes': list(snapshot.unavailable_runtimes)}}
        if name == "sessions/compare":
            ids = query.get("ids", "").split(",")
            if not 2 <= len(ids) <= 4 or len(set(ids)) != len(ids) or not all(map(SESSION_ID.fullmatch, ids)):
                raise ApiError(400, "invalid_argument")
            sources = [snapshot.sources.get(sid) for sid in ids]
            if not all(sources):
                raise ApiError(404, "resource_not_found")
            result.update(self.compare(ids, sources))
            return result

        sid = path.rsplit("/", 1)[-1]
        summary = snapshot.by_id.get(sid)
        if summary is None:
            raise ApiError(404, "resource_not_found")
        source = snapshot.sources.get(sid)
        view = _pick(query, "view", "summary", ("summary", "executions", "tools", "subagents"))
        result["view"] = view
        result["session"] = self._session_labels(summary, snapshot, query)
        linked = self.git_context(source) if source else None
        repository = linked.get('repository') if linked else None
        branch = linked.get('branch') if linked else None
        result['session'] = dict(result['session'],
            repository_id=self.feed.public_id('tm_r', repository) if repository else None,
            branch_id=self.feed.public_id('tm_b', repository, branch) if repository and branch else None,
            git_context_basis='mapped_trace_branch' if repository else 'unavailable')
        if not source or source.get("unavailable"):
            raise ApiError(503, "source_unavailable")
        if view == "summary" and ("limit" in query or CURSOR_PARAMETER in query):
            raise ApiError(400, "invalid_argument")
        # A detail request is the only place that reads detailed state for one session.
        state = self.session_state(source)
        if not state:
            raise ApiError(503, "source_unavailable")
        projected = public.session_detail(source, state, result["session"], view, self._model_id)
        result["session"] = projected["session"]
        result["context"] = projected.get("context")
        result["detail_coverage"] = projected.get("coverage")
        if view != "summary":
            rows = projected.get(view, []) if view != "subagents" else [
                self._child(row) for row in ((state.get("agent_group") or {}).get("agents") or ())
            ]
            rows = [dict(row, session_id=sid) for row in rows]
            result.update(_collection(f"sessions/{sid}/{view}", rows, query, view))
        return result

    def _session_labels(self, row, snapshot, query):
        row = dict(row)
        if query.get("profile") != "local_labels":
            return row
        source = snapshot.sources.get(row["session_id"]) or {}
        return dict(row, project=public.project_label(source.get("project")),
                    branch=public.label(source.get("branch") or source.get("_branch")))

    def _child(self, row):
        raw_id = row.get("id")
        parent_id = row.get("parent_id")
        runtime = row.get("runtime")
        return {
            **public.fields(row, " ".join(AGENT_FIELDS[9:])),
            **public.fields(row, "runtime client kind role model activity_state attention_level", public.identity),
            'model_id': self._model_id(row.get('model')),
            "agent_id": self.feed.opaque_id("tm_a", runtime, raw_id) if raw_id else None,
            "parent_agent_id": self.feed.opaque_id("tm_a", runtime, parent_id) if parent_id else None,
        }

    def _model_id(self, raw_model):
        return self.feed.public_id("tm_m", raw_model) if raw_model else None

    def _usage(self, name, cross, query):
        views = {
            "usage": ("runtimes", "models", "model_days", "days", "months", "pace"),
            "models": ("models", "model_days", "pace"),
            "spend": ("days", "months", "sessions"),
        }
        group_view = {"runtime": "runtimes", "model": "models", "day,model": "model_days", "day": "days", "month": "months"}
        grouping = query.get("group_by")
        if grouping and (grouping not in group_view or "view" in query):
            raise ApiError(400, "invalid_argument")
        view = _pick(query, "view", group_view[grouping] if grouping else views[name][0], views[name])
        start, end = _time_range(query, day=True)
        if view == "pace":
            if start or end or "model" in query or "runtime" in query:
                raise ApiError(400, "invalid_argument")
            stats = cross.get("model_stats") or {}
            pace = stats.get("matched_pace") or {}
            windows = pace.get("windows") or {}
            window = query.get("window", "all")
            if "window" in query and window not in windows:
                raise ApiError(400, "invalid_argument")
            by_id = {row["id"]: public.fields(row, "model runtime reasoning_effort", public.identity)
                     for row in stats.get("models") or () if row.get("id") and public.identity(row.get("model"))}
            pairs = [{
                "left": by_id[row["a_id"]], "right": by_id[row["b_id"]],
                "pair_id": self.feed.public_id("tm_p", row["a_id"], row["b_id"]),
                **public.fields(row, "available a_samples b_samples matched_pairs coverage pace_ratio ci_low ci_high"),
            } for row in windows.get(window, ()) if row.get("a_id") in by_id and row.get("b_id") in by_id]
            return {"view": view, "window": window, **public.fields(pace, "min_pairs min_coverage"),
                    **_collection(name, pairs, query, "pairs")}
        if "window" in query:
            raise ApiError(400, "invalid_argument")
        if view == "sessions":
            if not start or not end:
                raise ApiError(400, "invalid_argument")
            data, status = self.spend_sessions(start, end, cross)
            if status != 200:
                raise ApiError(status, "source_unavailable")
            snapshot = self.feed.snapshot()
            by_source = {(source.get("provider"), source.get("session") or source.get("id")): sid
                         for sid, source in snapshot.sources.items() if source}
            rows = []
            for row in data.get("sessions") or ():
                entry = public.metric_row(row)
                entry["session_id"] = by_source.get((row.get("provider"), row.get("session") or row.get("id")))
                if query.get("profile") == "local_labels":
                    entry["project"] = public.project_label(row.get("project"))
                if entry["session_id"] in snapshot.by_id:
                    rows.append(entry)
            return {"view": view, **_collection(name, rows, query, "sessions")}
        if (start or end) and view not in ("days", "model_days"):
            raise ApiError(400, "invalid_argument")
        if view in ("models", "model_days"):
            raw = (cross.get("model_stats") or {}).get("models") or ()
            raw = [
                row for row in raw if ("model" not in query or row.get("model") == query["model"])
                and ("runtime" not in query or query["runtime"].casefold() in {
                    (row.get("runtime") or "").casefold(),
                    *(item.casefold() for item in row.get("providers") or ()),
                })
            ]
            if view == "model_days":
                raw = [dict(day, model=row.get("model"), runtime=row.get("runtime"),
                            reasoning_effort=row.get("reasoning_effort"))
                       for row in raw for day in row.get("daily") or ()
                       if _in_window(day.get("day"), start, end)]
        else:
            if "model" in query or ("runtime" in query and view != "runtimes"):
                raise ApiError(400, "invalid_argument")
            raw = {
                "runtimes": cross.get("providers"),
                "days": (cross.get("spend") or {}).get("days"),
                "months": cross.get("monthly"),
            }[view] or ()
            if view == "days":
                raw = [row for row in raw if _in_window(row.get("day"), start, end)]
            elif view == "runtimes" and "runtime" in query:
                raw = [row for row in raw if (row.get("provider") or "").casefold() == query["runtime"].casefold()]
        rows = [public.metric_row(row) for row in raw]
        if view in ("models", "model_days"):
            for row, source in zip(rows, raw):
                row["model_id"] = self._model_id(source.get("model"))
        if view in ("days", "months"):
            for row, source in zip(rows, raw):
                row["providers"] = [public.metric_row(item) for item in (source.get("providers") or ())[:32]]
        return {"view": view, **_collection(name, rows, query, "rows", view=view)}

    def _capabilities(self, payload, query):
        kind = _pick(query, "type", "all", ("all", "tool", "mcp", "skill", "plugin"))
        rows = [row for row in public.capability_rows(payload) if (
            (kind == "all" or row["type"] == kind) and
            ("runtime" not in query or query["runtime"] in (row.get("runtime") or "").split(" + "))
        )]
        for row in rows:
            source_id = row.pop("capability_id") or [row["type"], row.get("runtime"), row["name"]]
            row["capability_id"] = self.feed.public_id("tm_c", source_id)
        by_plugin = {(row.get('runtime'), row.get('plugin_id') or row.get('name')): row.get('member_ids') or []
                     for row in payload.get('control_groups') or () if row.get('control_type') == 'skill_pack'}
        for row in rows:
            if row.get('type') == 'plugin':
                row['member_capability_ids'] = [self.feed.public_id('tm_c', raw)
                    for raw in by_plugin.get((row.get('runtime'), row.get('name')), ())]
        summary = payload.get("summary") or {}
        totals = {key: public.fields(summary.get(key), "available enabled used historically_used observed utilization")
                  for key in ("tools", "skills", "mcps")}
        return {"totals": totals, **_collection("capabilities", rows, query)}

    def _git(self, query):
        view = _pick(query, "view", "summary", ("summary", "days", "repositories", "branches", "models"))
        range_key, _, _ = normalize_git_arguments(query.get("range"))
        original = self.git(range_key, view == "branches")
        result = git_stats_projection(original, range_key, "summary", now=None)
        result["as_of"] = public.timestamp(original.get("generated_at"))
        if view == "days":
            all_days = []
            continuation = None
            while True:
                complete = git_stats_projection(original, range_key, 'days', cursor=continuation, limit=100)
                all_days.extend(complete['days'])
                continuation = complete['page']['next_cursor']
                if not continuation:
                    break
            # Use the established daily projection with a cursor that binds this API view.
            result = git_stats_projection(original, range_key, "days", cursor=query.get("cursor"),
                                          limit=normalize_limit(query.get("limit"), 20, 100), now=result["as_of"])
            model = read_schema.row_key_info("git", "days")
            result["days"] = read_schema.add_keys(result["days"], model)
            result["grain"] = model[0]
            result['_source_snapshot_id'] = _revision(all_days)
            result['_collection_path'] = 'days'
            dates = [r['day'] for r in all_days]
            result['_observed_extent'] = {'first_bucket': dates[0], 'last_bucket': dates[-1]} if dates else None
        elif view == "repositories":
            rows = [dict(public.git_breakdown(row, labels=query.get('profile') == 'local_labels'),
                         repository_id=self.feed.public_id("tm_r", row.get("project")))
                    for row in original.get("project_rows") or ()]
            result.update(_collection("git", rows, query, "repositories"))
        elif view == "branches":
            branches = original.get("branches") or {}
            rows = [dict(public.git_breakdown(row, branch=True, labels=query.get('profile') == 'local_labels'),
                         repository_id=self.feed.public_id("tm_r", row.get("project")),
                         branch_id=self.feed.public_id("tm_b", row.get("project"), row.get("branch")))
                    for row in branches.get("rows") or ()]
            result.update(_collection("git", rows, query, "branches"))
            result["branch_coverage"] = public.fields(branches, "available total_rows truncated period_spend")
        if view in ("models", "summary"):
            models = [dict(row, model_id=self._model_id(row.get("model")),
                           model=public.identity(row.get("model")), runtime=public.identity(row.get("runtime")))
                      for row in result.pop("models")]
            result.update(_collection("git", models, query, "models"))
        elif view != "days":
            result.pop("models", None)
        result['coverage']['source_truncated'] = bool((original.get('model_coverage') or {}).get('truncated') or
                                                       (result.get('branch_coverage') or {}).get('truncated'))
        result["view"] = view
        return result

    def _work(self, query):
        labels = query.get('profile') == 'local_labels'
        filters = {'month', 'start_month', 'outcome', 'tag', 'work_type', 'complexity', 'tier', 'effort', 'model', 'model_runtime', 'area', 'area_id'}
        view = _pick(query, 'view', 'summary', work_read.VIEWS)
        if view == 'sessions':
            if query.get('area_id'):
                context = self.work_status() if self.work_status else self.work(query.get('period', '6'), '', '')[0]
                from token_meter.domain.work import UNCLEAR, UNLABELED
                names = [r.get('name') for r in (context.get('settings') or {}).get('areas') or ()] + [UNCLEAR, *UNLABELED]
                matches = [name for name in names if name and self.feed.public_id('tm_w', name) == query['area_id']]
                if len(matches) != 1 or 'area' in query:
                    raise ApiError(400, 'invalid_argument')
                query = dict(query, area=matches[0])
            payload, status = self.work_sessions({k: [v] for k, v in query.items() if k in filters | {'runtime'}} |
                                                {'months': [query.get('period', '6')]})
            if status != 200:
                raise ApiError(status, 'resource_not_found' if status == 404 else 'invalid_argument')
            snapshot = self.feed.snapshot()
            keymap = {}
            for sid, source in snapshot.sources.items():
                if source:
                    identity = (source.get('runtime') or source.get('label'), source.get('session') or source.get('id'))
                    keymap.setdefault(identity, []).append(sid)
            rows = []
            for row in payload.get('sessions') or ():
                candidates = keymap.get((row.get('runtime'), row.get('session') or row.get('id')), ())
                sid = candidates[0] if len(candidates) == 1 else None
                item = {**public.metric_row(row),
                        **public.fields(row, 'outcome work_type tier effort complexity', public.identity),
                        **public.fields(row, 'match_cost match_requests corrections labeled_turns area_guess'),
                        'session_id': sid, 'model_id': self._model_id(row.get('model')),
                        'area_id': self.feed.public_id('tm_w', row.get('area')) if row.get('area') else None,
                        'start': public.identity(row.get('start')), 'last': public.identity(row.get('last')),
                        'tags': [v for v in row.get('tags') or () if v in ('marathon', 'long_thread', 'big_spend', 'team', 'overkill', 'underpowered', 'rescued', 'stuck', 'one_shot')],
                        '_stable_key': self.feed.public_id('tm_wr', row.get('_record_key') or row.get('runtime'), row.get('session') or row.get('id'))}
                if labels:
                    item.update(area=public.label(row.get('area')), project=public.project_label(row.get('project')))
                rows.append(item)
            truncated = bool(payload.get('truncated'))
            return {'view': view, 'period': query.get('period', '6'),
                    'total': payload.get('total'), 'spend': payload.get('spend'), 'source_limit': payload.get('source_limit', 50),
                    'truncated': truncated, 'coverage': {'source_truncated': truncated},
                    **_collection('work', rows, query, 'sessions')}
        if set(query) & filters or (CURSOR_PARAMETER in query and view not in work_read.PAGED_VIEWS):
            raise ApiError(400, 'invalid_argument')
        period, runtime, _, limit = normalize_work_arguments(query.get('period'), query.get('runtime'),
                                                            'trend' if view == 'trend' else 'summary',
                                                            query.get('cursor') if view == 'trend' else None,
                                                            query.get('limit') or '20')
        if runtime and public.identity(runtime) is None:
            raise ApiError(400, 'invalid_argument')
        key = (period, runtime, _revision([self.work_revision(), (self.cross() or {}).get('generated_at'), (self.cross() or {}).get('pricing_revision')]))
        with self.work_lock:
            cached = self.work_cache.get(key)
            if cached is None or cached['expires'] <= time.monotonic():
                payload, status = self.work(period, runtime, '')
                if status == 404:
                    return {'available': False, 'reason': 'work_unavailable', 'view': view}
                if status != 200:
                    raise ApiError(status, 'invalid_argument')
                projected = work_read.all_views(payload, period, runtime, self.feed)
                evidence = payload.get('insights') or {}
                for local_labels in (False, True):
                    projected[('trend', local_labels)] = {'view': 'trend', 'period': period, 'runtime': runtime or None,
                        'status': work_read.status_view(payload), 'coverage': public.fields(evidence.get('coverage'),
                            'sessions labeled_sessions turns labeled_turns requests labeled_requests'),
                        'trend': work_read.trend_rows(evidence, local_labels), 'grain': evidence.get('grain')}
                periods = evidence.get('months') or []
                selected_window = {'start': None, 'end': None, 'end_inclusive': True,
                                   'time_zone': read_context.time_zone(), 'calendar': 'local',
                                   'grain': evidence.get('grain'), 'bounds_basis': 'selected_buckets'}
                if periods:
                    first, last = str(periods[0]), str(periods[-1])
                    selected_window['start'] = first + '-01' if len(first) == 7 else first
                    if len(last) == 7:
                        month = datetime.date.fromisoformat(last + '-01')
                        following = (month.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
                        selected_window['end'] = min(datetime.date.today(), following - datetime.timedelta(days=1)).isoformat()
                    else:
                        selected_window['end'] = last
                for projected_view in projected.values():
                    projected_view['_window'] = selected_window
                    projected_view.setdefault('coverage', {})['history_bounded'] = period == '0'
                cached = {'views': projected, 'as_of': public.timestamp(time.time()),
                          'source_id': _revision(list(projected.values())),
                          'expires': time.monotonic() + 30}
                if len(encode(list(projected.values()))) > 8 * 1024 * 1024:
                    raise ApiError(413, 'response_too_large')
                while len(self.work_cache) >= 4:
                    self.work_cache.popitem(last=False)
                self.work_cache[key] = cached
            if view == 'trend':
                result = dict(cached['views'].get(('trend', labels)) or cached['views'].get(('trend', not labels)))
                rows = result.pop('trend', [])
                result.pop('page', None)
                result.update(_collection('work', rows, query, 'trend'))
            else:
                result = dict(cached['views'][(view, labels)])
            if view in work_read.PAGED_MODEL_COLLECTIONS:
                list_key = work_read.PAGED_MODEL_COLLECTIONS[view]
                section = dict(result.get(view) or {})
                rows = section.get(list_key) or []
                retained = dict(result, **{view: {key: value for key, value in section.items() if key != list_key}})
                page = _page('work', rows, query, cached['source_id'],
                             max_bytes=PAGE_BYTES - len(encode(retained)) - 4096)
                section[list_key] = page.pop('items')
                result.update({view: section, 'page': page, '_collection_path': view + '/' + list_key})
            result.update(as_of=cached['as_of'], source_revision=cached['source_id'], _source_snapshot_id=cached['source_id'])
            return result

    def _subagents(self, usage, query):
        view = _pick(query, "view", "roles", ("roles", "runtimes", "models", "model_runtimes", "depths", "kinds", "inventory", "role_days", "model_days"))
        labels = query.get("profile") == "local_labels"
        snapshot = self.feed.snapshot() if view == "inventory" else None
        roots = {(source.get("provider"), source.get("id")): sid
                 for sid, source in snapshot.sources.items() if source} if snapshot else {}
        rows = []
        for row in usage.get(view) or ():
            if "runtime" in query and row.get("runtime") != query["runtime"]:
                continue
            if view == "inventory":
                item = {
                    **public.fields(row, "depth tokens tokens_available cost cost_available executions "
                                    "attempts retries failed_attempts tool_calls work_time_s"),
                    **public.fields(row, "runtime client kind role model activity_state", public.identity),
                }
                item["model_id"] = self._model_id(row.get("model"))
                item["last_activity_at"] = public.timestamp(row.get("last_activity_at"))
                item["attention"] = [
                    {"code": code} for reason in (row.get("attention") or ())[:8]
                    if isinstance(reason, dict) and (code := public.identity(reason.get("code"))) in AGENT_ATTENTION_CODES
                ]
                item["agent_id"] = self.feed.public_id("tm_a", row.get("runtime"), row["id"]) if row.get("id") else None
                root = row.get("root_session_id")
                item["root_session_id"] = roots.get((row.get("runtime"), root))
            else:
                item = {
                    **public.fields(row, " ".join(AGENT_TOTAL_FIELDS) +
                                    " complete_agents incomplete_agents working_agents depth cost tokens"),
                    **public.fields(row, "day model runtime client kind role activity_state", public.identity),
                }
                if view in ("models", "model_runtimes", "model_days"):
                    item["model_id"] = self._model_id(row.get("model"))
            if labels and view in ("inventory", "role_days", "model_days"):
                item["project"] = public.project_label(row.get("project"))
            if view in ("role_days", "model_days"):
                # Multiple local projects can share the visible grain. Keep the
                # row key unique without disclosing a project dimension or path.
                item["_stable_key"] = self.feed.public_id(
                    "tm_sg", view, row.get("day"), row.get("runtime"), row.get("kind"),
                    row.get("role"), row.get("model"), row.get("project"),
                )
            rows.append(item)
        result = {"view": view, "totals": public.fields(usage.get("totals"), " ".join(AGENT_TOTAL_FIELDS)),
                  **_collection("subagents", rows, query, view=view)}
        if view == "inventory":
            result["coverage"] = {"source_truncated": bool(usage.get("inventory_truncated"))}
            result["inventory_count"] = public.scalar(usage.get("inventory_count"))
            result["inventory_truncated"] = bool(usage.get("inventory_truncated"))
        return result

    def _goals(self, cross, query):
        if "period_start" in query:
            if "goal" not in query:
                raise ApiError(400, "invalid_argument")
            try:
                datetime.date.fromisoformat(query["period_start"])
            except (ValueError, OverflowError):
                raise ApiError(400, "invalid_argument") from None
        result = self.goals({key: value for key, value in query.items() if key in ("goal", "period_start")}, cross)
        if not result.get("ok"):
            raise ApiError(404, "resource_not_found")
        if "goal" not in query:
            return _collection("goals", [public.goal(row) for row in result.get("goals") or ()], query, "goals")
        return {"goal": public.goal(result.get("goal") or {}),
                **public.fields(result, "trend_grain", public.identity),
                "reflection": public.reflection(result.get("reflection")),
                **_collection("goals", [public.goal_point(row) for row in result.get("trend") or ()], query, "trend")}
