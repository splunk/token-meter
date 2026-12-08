"""Field allowlists for the local HTTP read API."""

import datetime
import math
import re

from token_meter.domain.aggregates import capabilities_projection
from token_meter.mcp.projections import standardized_trace_projection


def timestamp(value):
    try:
        return datetime.datetime.fromtimestamp(
            value, tz=datetime.timezone.utc,
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


_IDENTITY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@+ ()\[\]-]{0,159}")
_LABEL = re.compile(r"[\w][\w .@/+~·-]{0,159}")
_SECRET_SHAPE = re.compile(r"(?i)(?:\bsk-[\w-]{12,}|\bgh[pousr]_[\w]{12,}|\barn:)")
_RESOURCE_IDENTITY_SHAPE = re.compile(
    r"(?i)(?:\d{12}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|"
    r"(?<![A-Za-z0-9])(?:account|acct|tenant|subscription|project|organization|resource)[-:_=/][A-Za-z0-9_.-]+)"
)
_RESOURCE_LABEL_IDENTITY_SHAPE = re.compile(
    r"(?i)(?:\d{12}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|"
    r"(?<![A-Za-z0-9])(?:account|acct|tenant|subscription|project|organization|resource)[-:_=/]"
    r"(?:\d{4,}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}))"
)


def identity(value):
    return value if isinstance(value, str) and _IDENTITY.fullmatch(value) and not (
        _SECRET_SHAPE.search(value) or _RESOURCE_IDENTITY_SHAPE.search(value)
    ) else None


def label(value):
    return value if isinstance(value, str) and _LABEL.fullmatch(value) and not (
        _SECRET_SHAPE.search(value) or _RESOURCE_LABEL_IDENTITY_SHAPE.search(value)
    ) else None


def scalar(value):
    if value is None or isinstance(value, (bool, int)):
        return value
    return value if isinstance(value, float) and math.isfinite(value) else None


def fields(row, names, convert=scalar):
    row = row if isinstance(row, dict) else {}
    return {key: convert(row[key]) for key in names.split() if key in row}


METRICS = (
    "sessions logs turns executions total_executions total_sessions tokens total_tokens "
    "input_tokens output_tokens cache_read_tokens cache_write_tokens cache_write_5m_tokens "
    "cache_write_1h_tokens cache_write_unspecified_tokens cache_covered_input_tokens "
    "reasoning_tokens reasoning_output_tokens reasoning_executions thinking_executions "
    "attempts retries failed_attempts attempt_samples cost discount_usd cost_covered_cost "
    "total_cost reported_cost estimated_cost estimated_tokens cost_covered_output_tokens "
    "tokens_per_second output_per_dollar cache_read_ratio reasoning_ratio throughput_samples "
    "timed_samples timed_seconds timed_output_tokens tool_free_samples tool_free_seconds "
    "tool_free_output_tokens ttft_samples ttft_s wait_seconds wait_samples max_wait_s "
    "user_pause_seconds work_time_s duration_s wall_duration_s tool_calls samples "
    "avg_s p50_s p95_s median_s median_peak_input_tokens median_workload_output_tokens "
    "median_tool_calls median_model_calls median_cache_ratio max_s median_tokens_per_second p95_tokens_per_second "
    "last_ts premium_share opus_share output_tps avg_ttft_ms timing_coverage "
    "token_covered_executions io_covered_executions io_covered_input_tokens "
    "io_covered_output_tokens cost_covered_executions thinking_covered_executions "
    "reasoning_unavailable_executions active_days total_s available"
)
AVAILABILITY = (
    "tokens input_tokens output_tokens reasoning_tokens cost cache context timing throughput "
    "tool_results attempts io active_time wait_time ttft output_per_dollar code_pushed git commits spend_per_commit partial"
)
COVERAGE = (
    "covered_sessions total_sessions covered_executions total_executions partial complete "
    "estimated_sessions unavailable_sessions reported_sessions measured_sessions"
)


def metric_row(row):
    out = {**fields(row, METRICS), **fields(row, "day month model provider runtime reasoning_effort usage_basis throughput_basis duration_basis", identity)}
    if isinstance(row.get("providers"), list):
        out["providers"] = [item for value in row["providers"]
                            if (item := identity(value))]
    out["availability"] = fields(row.get("availability"), AVAILABILITY)
    for key, available in out["availability"].items():
        if available is False:
            for metric in {
                "tokens": ("tokens", "total_tokens", "input_tokens", "output_tokens"),
                "cache": ("cache_read_tokens", "cache_write_tokens", "cache_covered_input_tokens"),
                "cost": ("cost", "total_cost", "discount_usd", "reported_cost", "estimated_cost"),
            }.get(key, (key,)):
                if metric in out and out[metric] == 0:
                    out[metric] = None
    coverage = row.get("coverage") or {}
    out["coverage"] = {key: fields(coverage[key], COVERAGE) for key in AVAILABILITY.split()
                       if key in coverage}
    out["provenance"] = {
        **fields(row.get("provenance"), COVERAGE + " estimated_cost estimated_tokens"),
        **fields(row.get("provenance"), "usage_basis", identity),
    }
    return out


def session_summary(row, sid, active=False, model_id=None):
    availability = fields(row.get("availability"), AVAILABILITY)
    observed_activity = scalar(row.get("last_activity_ts"))
    activity = timestamp(observed_activity or scalar(row.get("mtime")))
    model = identity(row.get("primary_model"))
    models = [name for value in (row.get("models") or ()) if (name := identity(value))][:24]
    if not model and len(models) == 1:
        model = models[0]
    # The existing terminal flag describes the latest turn or task. A resumable
    # conversation has no guaranteed session end.
    terminal = row.get("terminal") is True
    usage = {}
    for field, source_key, evidence in (
        ("total_tokens", "tokens", "tokens"), ("input_tokens", "input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens", "output_tokens"), ("cost_usd", "cost", "cost"),
        ("discount_usd", "discount_usd", "cost"),
    ):
        usage[field] = scalar(row.get(source_key)) if (
            availability.get(evidence, availability.get("tokens") if evidence.endswith("tokens") else None)
            is True and (not evidence.endswith("tokens") or availability.get("tokens") is not False)
        ) else None
    usage["cost_basis"] = ({
        "claude": "estimated", "codex": "estimated", "grok": "estimated",
    }.get(row.get("provider"), "estimated" if row.get("cost_approx") else "unspecified")
        if usage["cost_usd"] is not None else "unavailable")
    return {
        "session_id": sid, "runtime": identity(row.get("provider")),
        "client": identity(row.get("client")) or identity(row.get("provider")),
        "model": model, "models": models, "model_provider": identity(row.get("model_provider")),
        "model_ids": [model_id(name) for name in list(dict.fromkeys([row.get('primary_model'), *(row.get('models') or ())]))[:24] if name] if model_id else [],
        "state": "active" if active else "inactive_unknown",
        "state_basis": "recent_activity" if active else "source_only",
        "latest_execution_completed": terminal if "terminal" in row else None,
        "last_activity_at": activity,
        "last_activity_basis": "trace" if observed_activity else "source_mtime" if activity else "unavailable",
        "started_at": timestamp(observed_activity - row["wall_duration_s"]) if (
            observed_activity and isinstance(row.get("wall_duration_s"), (int, float))
            and row["wall_duration_s"] > 0
        ) else None,
        "start_basis": "inferred_wall_duration" if (
            observed_activity and isinstance(row.get("wall_duration_s"), (int, float))
            and row["wall_duration_s"] > 0
        ) else "unavailable",
        "ended_at": None,
        "context": fields(row.get("context"), "latest peak window latest_pct estimated"),
        "usage": usage, "coverage": availability,
        "usage_basis": identity(row.get("usage_basis")),
        "executions": scalar(row.get("turns")),
        "throughput": fields(row.get("throughput"), "output_tps avg_ttft_ms available throughput_samples timing_coverage"),
        "wait_time": fields(row.get("wait_time"), "avg_s total_s max_s samples available"),
        "active_seconds": scalar(row.get("duration_s")) if row.get("duration_available") else None,
        "active_seconds_basis": identity(row.get("duration_basis")),
        "capabilities": capabilities_projection(row.get("capabilities")),
        "subagent": bool(row.get("subagent")),
    }


def session_detail(source, state, summary, view, model_id=None):
    sections = ("session", "context", "coverage")
    if view in ("executions", "tools"):
        sections += (view,)
    detail = standardized_trace_projection(source, state, sections=sections)
    header = detail.pop("session")
    session = dict(summary)
    if started_at := timestamp(header.get("started_at")):
        session.update(started_at=started_at, start_basis="trace")
    # A tool name is an identifier, never arbitrary arguments or result text.
    tool_fields = "calls errors output_tokens returned_tokens result_tokens"
    if view == "tools":
        detail["tools"] = [{**fields(item, tool_fields), **fields(item, "name category namespace kind", identity)}
                           for item in detail.get("tools") or () if identity(item.get("name"))]
    raw_models = {r.get('idx'): r.get('model') for r in state.get('executions') or () if isinstance(r, dict)}
    for row in detail.get("executions", ()):
        raw_model = raw_models.get(row.get('index'))
        row['model_id'] = model_id(raw_model) if model_id and raw_model else None
        row["model"] = identity(row.get("model"))
    detail["session"] = session
    return detail


def capability_rows(payload):
    rows = []
    skills_by_pack = {}
    names = ("enabled configured used calls activations sessions_used nested_calls "
             "returned_tokens advertised_sessions eager_sessions deferred_sessions "
             "definition_tokens eager_definition_tokens deferred_definition_tokens "
             "unused_eager_definition_tokens scanned_sessions unmeasurable")
    for row in payload.get("items") or ():
        if row.get("type") not in ("tool", "mcp", "skill") or not identity(row.get("name")):
            continue
        item = {**fields(row, names), **fields(row, "type name runtime measurement state source_kind plugin_id last_used", identity)}
        item["measurement_basis"] = "observed" if row.get("used") else identity(row.get("measurement"))
        item["capability_id"] = row.get("id")
        rows.append(item)
        if item["type"] == "skill" and item.get("plugin_id"):
            skills_by_pack.setdefault((item.get("runtime"), item["plugin_id"]), []).append(item)
    for row in payload.get("control_groups") or ():
        if row.get("control_type") != "skill_pack":
            continue
        name = identity(row.get("plugin_id") or row.get("name"))
        if not name:
            continue
        runtime = identity(row.get("runtime"))
        skills_by_pack.pop((runtime, name), None)
        item = {**fields(row, names), "runtime": runtime,
                "capability_id": f"plugin:{runtime}:{name}", "name": name, "type": "plugin",
                "measurement_basis": "member_skill_activation",
                "members": [name for value in (row.get("members") or ())[:50]
                            if (name := identity(value))]}
        rows.append(item)
    for (runtime, name), members in sorted(skills_by_pack.items(), key=lambda pair: str(pair[0])):
        rows.append({
            "capability_id": f"plugin:{runtime}:{name}", "name": name, "runtime": runtime, "type": "plugin",
            "enabled": any(row.get("enabled") is True for row in members),
            "configured": any(row.get("configured") is True for row in members),
            "used": any(row.get("used") is True for row in members),
            "activations": sum(row.get("activations") or 0 for row in members),
            "measurement_basis": "member_skill_activation",
            "members": sorted({row["name"] for row in members})[:50],
        })
    return rows


def git_breakdown(row, *, branch=False, labels=False):
    data = {
        **fields(row, "added deleted changed_lines commits pushes sessions days_active last_activity "
                      "first_push last_push spend total_spend spend_per_commit cost covered_cost "
                      "spend_per_1k comparable_changed_lines code_pushed hard"),
        **fields(row, "status", identity),
        "availability": fields(row.get("availability"), AVAILABILITY),
    }
    availability = data["availability"]
    if availability.get("git" if branch else "code_pushed") is False:
        for key in ("added", "deleted", "changed_lines", "commits", "pushes"):
            if key in data:
                data[key] = None
    if availability.get("cost") is False:
        for key in ("spend", "total_spend", "cost", "covered_cost"):
            if key in data:
                data[key] = None
    if labels:
        # Git rows originate from local repositories. Publish the concise
        # basename shown elsewhere in the UI, never the source filesystem path.
        data["project"] = git_project_label(row.get("project"))
        if branch:
            data["branch"] = label(row.get("branch"))
    return data


def goal(row):
    return {
        **fields(row, "target budget_reference legacy_direction"),
        **fields(row, "id metric start end ended_at period comparison status", identity),
        "scope": fields(row.get("scope"), "kind", identity),
        "measurement": {
            **fields(row.get("measurement"), "value complete estimated observations active"),
            **fields(row.get("measurement"), "confidence", identity),
        },
        "progress": fields(row.get("progress"), "value ratio fraction percent target current baseline delta available"),
    }


def quota(row):
    return {
        **fields(row, "fetched_at stale"),
        **fields(row, "provider status", identity),
        "windows": [{**fields(item, "used_percent remaining_percent reset_at window_seconds limit remaining"),
                     **fields(item, "kind label", identity)} for item in (row.get("windows") or ())[:8]],
    }


def project_label(value):
    name = str(value or "").rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1]
    return label(name)


def git_project_label(value):
    """Return a readable Git repository basename without its opaque discriminator."""
    name = project_label(value)
    if name:
        name = re.sub(r"\s+·\s+[0-9a-f]{6}$", "", name)
    return label(name)


def work_labels(payload, areas, labels):
    aliases = {value: label(value) if labels else f"area_{index}"
               for index, value in enumerate(areas, 1) if isinstance(value, str)}

    def replace(node):
        if isinstance(node, list):
            return [replace(item) for item in node]
        if isinstance(node, dict):
            result = {}
            for key, value in node.items():
                if key == "area":
                    result[key] = aliases.get(value)
                elif key == "spend_by_area_usd":
                    result[key] = {alias: amount for name, amount in value.items()
                                   if (alias := aliases.get(name))}
                elif key in ("model", "runtime", "from_model", "to_model", "from_runtime", "to_runtime"):
                    result[key] = identity(value)
                else:
                    result[key] = replace(value)
            return result
        return node

    return replace(payload)


def goal_point(row):
    return {**fields(row, "value partial estimated samples complete"),
            **fields(row, "day date at through", identity)}


def reflection(row):
    row = row or {}
    checkin = row.get("checkin") or {}
    return {
        **fields(row, "available change"),
        **fields(row, "current_start", identity),
        "checkin": {**fields(checkin, "outcome next_step", identity),
                    "changes": [name for name in (checkin.get("changes") or ())
                                if name in ("model", "reasoning", "context", "none")]} if checkin else None,
    }


def comparison(payload):
    rows = []
    for row in payload.get("sessions") or ():
        item = metric_row(row)
        item.update(fields(row, "fresh_input_tokens output_tps wait_avg_s wait_total_s tool_errors "
                                "tools_unique reasoning_share cache_hit_ratio cache_saved context_peak "
                                "context_window tokens_per_turn cost_per_turn subagent_turns cost_approx trace_truncated"))
        item["session_id"] = row["key"]
        item["series"] = [fields(point, "i cost tokens") for point in row.get("series") or ()]
        item["top_tools"] = [{**fields(tool, "calls"), "name": identity(tool.get("name"))}
                             for tool in row.get("top_tools") or () if identity(tool.get("name"))]
        rows.append(item)
    return {"sessions": rows, "best": payload.get("best") or {}}
