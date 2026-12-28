"""Stable row grains for the versioned analytics API."""

import hashlib
import json
from copy import deepcopy
from token_meter.web import read_contracts

# Each key tuple identifies a row within the resource and selected view.
ROW_KEYS = {
    "sessions:sessions": ("session", ("session_id",)),
    "sessions:executions": ("session_execution", ("session_id", "index")),
    "sessions:tools": ("session_tool", ("session_id", "name")),
    "sessions:subagents": ("session_child_run", ("session_id", "agent_id")),
    "usage:runtimes": ("runtime_usage", ("provider",)),
    "usage:models": ("model_runtime_effort", ("model_id", "runtime", "reasoning_effort")),
    "usage:model_days": ("model_runtime_effort_day", ("model_id", "runtime", "reasoning_effort", "day")),
    "usage:days": ("spend_day", ("day",)),
    "usage:months": ("spend_month", ("month",)),
    "usage:pace_pairs": ("matched_model_pair", ("pair_id",)),
    "spend:sessions": ("session_spend_in_range", ("session_id",)),
    "capabilities:items": ("capability", ("capability_id",)),
    "git:models": ("git_attribution_by_model", ("model_id", "runtime", "reasoning_effort")),
    "git:days": ("git_day", ("day",)),
    "git:repositories": ("git_repository", ("repository_id",)),
    "git:branches": ("git_repository_branch", ("repository_id", "branch_id")),
    "work:sessions": ("work_session_in_period", ("record_key",)),
    "subagents:inventory": ("child_run", ("agent_id",)),
    "subagents:roles": ("subagent_runtime_role", ("runtime", "kind", "role")),
    "subagents:runtimes": ("subagent_runtime", ("runtime",)),
    "subagents:models": ("subagent_runtime_model_kind", ("runtime", "model_id", "kind")),
    "subagents:model_runtimes": ("subagent_model_runtime", ("model_id", "runtime")),
    "subagents:depths": ("subagent_runtime_depth_kind", ("runtime", "depth", "kind")),
    "subagents:kinds": ("subagent_runtime_kind", ("runtime", "kind")),
    "subagents:role_days": ("subagent_role_day", ("record_key",)),
    "subagents:model_days": ("subagent_model_day", ("record_key",)),
    "goals:goals": ("goal", ("id",)),
    "goals:trend": ("goal_bucket", ("at", "day", "date")),
    "pricing:models": ("model_catalog_entry", ("provider", "model_id")),
}
PARENT_KEYS = {
    "session_execution": {"session_id": "sessions.session_id"},
    "session_tool": {"session_id": "sessions.session_id"},
    "session_child_run": {"session_id": "sessions.session_id"},
    "child_run": {"root_session_id": "sessions.session_id"},
    "git_repository_branch": {"repository_id": "git.repositories.repository_id"},
    "work_session_in_period": {"session_id": "sessions.session_id"},
    "session_spend_in_range": {"session_id": "sessions.session_id"},
}
MEASURES = {
    "sessions": {"type": "integer", "unit": "sessions", "aggregation": "sum_disjoint_rows",
                 "meaning": "Disjoint sessions represented by the dataset row."},
    "agents": {"type": "integer", "unit": "child_runs", "aggregation": "sum_disjoint_rows",
               "meaning": "Child runs represented by disjoint aggregate rows."},
    "tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
               "meaning": "Tokens counted over the denominator named in that dataset."},
    "total_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                     "meaning": "Total tokens counted over the denominator named in that dataset."},
    "cost": {"type": "number", "unit": "USD", "aggregation": "sum_disjoint_rows",
             "meaning": "API equivalent or runtime reported spend, using the displayed pricing policy."},
    "total_cost": {"type": "number", "unit": "USD", "aggregation": "sum_disjoint_rows",
                   "meaning": "Total cost using the pricing and discount policy for the dataset."},
    "reported_cost": {"type": "number", "unit": "USD", "aggregation": "sum_disjoint_rows",
                      "meaning": "Cost directly reported by the source runtime."},
    "estimated_cost": {"type": "number", "unit": "USD", "aggregation": "sum_disjoint_rows",
                       "meaning": "Cost estimated from usage and the effective price catalog."},
    "discount_usd": {"type": "number", "unit": "USD", "aggregation": "sum_disjoint_rows",
                     "meaning": "Discount amount applied to the corresponding cost measure."},
    "input_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                     "meaning": "Input tokens counted over the dataset row grain."},
    "output_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                      "meaning": "Output tokens counted over the dataset row grain."},
    "cache_read_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                          "meaning": "Cache-read tokens counted over the dataset row grain."},
    "cache_write_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                           "meaning": "Cache-write tokens counted over the dataset row grain."},
    "reasoning_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                         "meaning": "Reasoning tokens counted over the dataset row grain."},
    "executions": {"type": "integer", "unit": "executions", "aggregation": "sum_disjoint_rows",
                   "meaning": "Observed model executions counted over disjoint dataset rows."},
    "attempts": {"type": "integer", "unit": "attempts", "aggregation": "sum_disjoint_rows",
                 "meaning": "Observed attempts counted over disjoint dataset rows."},
    "retries": {"type": "integer", "unit": "retries", "aggregation": "sum_disjoint_rows",
                "meaning": "Observed retries counted over disjoint dataset rows."},
    "failed_attempts": {"type": "integer", "unit": "attempts", "aggregation": "sum_disjoint_rows",
                        "meaning": "Observed failed attempts counted over disjoint dataset rows."},
    "tool_calls": {"type": "integer", "unit": "calls", "aggregation": "sum_disjoint_rows",
                   "meaning": "Observed tool calls counted over disjoint dataset rows."},
    "calls": {"type": "integer", "unit": "calls", "aggregation": "sum_disjoint_rows",
              "meaning": "Observed calls counted over disjoint dataset rows."},
    "returned_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                        "meaning": "Observed tokens returned by the capability."},
    "definition_tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
                          "meaning": "Estimated definition tokens associated with the capability."},
    "work_time_s": {"type": "number", "unit": "agent_seconds", "aggregation": "sum_disjoint_rows",
                    "meaning": "Child-agent work seconds; parallel child runs can overlap in wall time."},
    "activations": {"type": "integer", "unit": "activations", "aggregation": "sum_disjoint_rows",
                    "meaning": "Observed skill activations. Plugin packs infer use from member activations."},
    "changed_lines": {"type": "integer", "unit": "lines", "aggregation": "sum_disjoint_rows",
                      "meaning": "Added plus deleted lines in observed successful pushes."},
    "median_peak_input_tokens": {"type": "number", "unit": "tokens", "aggregation": "non_additive",
                                 "meaning": "Median peak input context across model execution samples in the row."},
    "median_workload_output_tokens": {"type": "number", "unit": "tokens", "aggregation": "non_additive",
                                      "meaning": "Median output tokens across model execution samples in the row."},
    "median_tool_calls": {"type": "number", "unit": "calls", "aggregation": "non_additive",
                          "meaning": "Median tool calls across model execution samples in the row."},
    "median_model_calls": {"type": "number", "unit": "calls", "aggregation": "non_additive",
                           "meaning": "Median model calls across model execution samples in the row."},
    "median_cache_ratio": {"type": "number", "unit": "ratio", "aggregation": "non_additive",
                           "meaning": "Median cache ratio across model execution samples in the row."},
    "output_tps": {"type": "number", "unit": "tokens/second", "aggregation": "non_additive",
                   "meaning": "Output tokens per second over the source's timed samples."},
    "context_peak": {"type": "integer", "unit": "tokens", "aggregation": "max",
                     "meaning": "Highest observed context size within the row."},
    "output_tps": {"type": "number", "unit": "tokens/second", "aggregation": "non_additive",
                   "meaning": "Output pace over timed samples."},
}


def _register_measures(names, kind, unit, aggregation, meaning):
    for name in names.split():
        MEASURES.setdefault(name, {"type": kind, "unit": unit, "aggregation": aggregation, "meaning": meaning})


_register_measures(
    "logs turns executions total_executions total_sessions reasoning_executions thinking_executions "
    "attempts retries failed_attempts attempt_samples throughput_samples timed_samples tool_free_samples "
    "ttft_samples wait_samples tool_calls samples token_covered_executions io_covered_executions cost_covered_executions "
    "thinking_covered_executions reasoning_unavailable_executions active_days complete_agents incomplete_agents "
    "working_agents",
    "integer", "count", "sum_disjoint_rows", "Observed counts over disjoint rows at the declared dataset grain.",
)
_register_measures(
    "cache_write_5m_tokens cache_write_1h_tokens cache_write_unspecified_tokens cache_covered_input_tokens "
    "reasoning_output_tokens estimated_tokens cost_covered_output_tokens timed_output_tokens tool_free_output_tokens "
    "io_covered_input_tokens io_covered_output_tokens known_input_tokens known_output_tokens "
    "known_cache_read_tokens known_cache_write_tokens known_reasoning_tokens",
    "integer", "tokens", "sum_disjoint_rows", "Observed token count over disjoint rows at the declared dataset grain.",
)
_register_measures(
    "cost_covered_cost", "number", "USD", "sum_disjoint_rows",
    "Cost covered by the source evidence over disjoint rows.",
)
_register_measures(
    "timed_seconds tool_free_seconds ttft_s wait_seconds max_wait_s user_pause_seconds work_time_s "
    "duration_s wall_duration_s avg_s p50_s p95_s max_s total_s",
    "number", "seconds", "sum_disjoint_rows", "Measured or derived duration in seconds over the row grain.",
)
_register_measures(
    "tokens_per_second median_tokens_per_second p95_tokens_per_second output_tps",
    "number", "tokens/second", "non_additive", "Token generation rate over the source's timed samples.",
)
_register_measures(
    "output_per_dollar", "number", "tokens/USD", "non_additive",
    "Output tokens per dollar over the source's covered usage.",
)
_register_measures(
    "cache_read_ratio reasoning_ratio premium_share opus_share timing_coverage",
    "number", "ratio", "non_additive", "Ratio or coverage fraction over the source's measured samples.",
)
_register_measures(
    "avg_ttft_ms", "number", "milliseconds", "non_additive",
    "Average time to first token over the source's timed samples.",
)
_register_measures(
    "cost_covered_agents token_covered_agents attention_agents unresolved_agents",
    "integer", "count", "sum_disjoint_rows", "Observed child-run or parent-session coverage count over disjoint rows.",
)
_register_measures(
    "parent_sessions group_cost_covered_sessions", "integer", "sessions", "sum_disjoint_rows",
    "Parent sessions with covered child-run spend evidence.",
)
_register_measures(
    "known_tokens", "integer", "tokens", "sum_disjoint_rows",
    "Known token count, including rows whose total coverage may be partial.",
)
_register_measures(
    "known_cost unresolved_known_cost covered_group_cost covered_child_cost",
    "number", "USD", "sum_disjoint_rows", "Known spend or covered spend over disjoint child-run rows.",
)
_register_measures(
    "cost_per_agent median_cost p95_cost", "number", "USD/child_run", "non_additive",
    "Per-agent or distribution statistic; do not sum across rows.",
)
_register_measures(
    "agent_spend_share", "number", "ratio", "non_additive",
    "Child-run share of covered group spend.",
)
MEASURES["cost_per_agent"].update(meaning="Non-additive spend per child run.")
MEASURES["median_cost"].update(meaning="Median spend per child run; non-additive.")
MEASURES["p95_cost"].update(meaning="95th percentile spend per child run; non-additive.")
MEASURES["agent_spend_share"].update(unit="ratio", meaning="Child-run share of covered group spend.")
for _measure_name in ("agents", "cost_covered_agents", "token_covered_agents", "attention_agents",
                      "unresolved_agents", "complete_agents", "incomplete_agents", "working_agents"):
    MEASURES[_measure_name].update(unit="child_runs")
_register_measures(
    "last_ts", "number", "unix_seconds", "non_additive", "Latest source timestamp represented by the row.",
)
_register_measures(
    "available", "boolean", "boolean", "non_additive", "Whether the source reports this evidence as available.",
)
MEASURES.pop("group_cost_coverage", None)


def _parameter(kind="string", *, required=False, **metadata):
    result = {"in": "query", "type": kind, **metadata}
    if required:
        result["required"] = True
    return result


def _paging(default=20):
    return {
        "limit": _parameter("integer", minimum=1, maximum=100, default=default),
        "cursor": _parameter("string", maxLength=2048),
    }


_SESSION_DETAIL_PAGING = {
    "limit": _parameter("integer", minimum=1, maximum=100, default=20,
                        applies_to_views=["executions", "tools", "subagents"]),
    "cursor": _parameter("string", maxLength=2048,
                         applies_to_views=["executions", "tools", "subagents"]),
}


def _params(*groups):
    return {key: value for group in groups for key, value in group.items()}


_PROFILE = {"profile": _parameter("string", enum=["default", "local_labels"], default="default")}
_DATE_START = {"start": _parameter("string", format="date-time", description="UTC RFC 3339 timestamp")}
_DATE_END = {"end": _parameter("string", format="date-time", description="UTC RFC 3339 timestamp")}
_DAY_START = {"start": _parameter("string", format="date", description="Token Meter local-calendar date")}
_DAY_END = {"end": _parameter("string", format="date", description="Token Meter local-calendar date")}


_DISCOUNT_RULE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["price_list", "channel", "percent"],
    "properties": {
        "id": {"type": "string", "readOnly": True},
        "external_id": {"type": "string", "maxLength": 64, "pattern": "^[A-Za-z0-9._:-]+$"},
        "price_list": {"type": "string", "enum": ["anthropic", "openai", "cursor", "kiro", "opencode"]},
        "channel": {"type": "string", "enum": ["direct", "bedrock", "vertex", "azure", "any"]},
        "percent": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 100},
        "start": {"oneOf": [{"type": "string", "format": "date-time"}, {"type": "number"}, {"type": "null"}]},
        "end": {"oneOf": [{"type": "string", "format": "date-time"}, {"type": "number"}, {"type": "null"}]},
        "label": {"type": "string", "maxLength": 60},
    },
}
_DISCOUNT_OP = {
    "oneOf": [
        {"type": "object", "required": ["op", "rule"], "properties": {
            "op": {"const": "upsert"}, "rule": _DISCOUNT_RULE,
        }, "additionalProperties": False},
        {"type": "object", "required": ["op", "id"], "properties": {
            "op": {"const": "delete"}, "id": {"type": "string"},
        }, "additionalProperties": False},
        {"type": "object", "required": ["op", "external_id"], "properties": {
            "op": {"const": "delete"}, "external_id": {"type": "string", "maxLength": 64},
        }, "additionalProperties": False},
        {"type": "object", "required": ["op", "price_list", "channel", "rules"], "properties": {
            "op": {"const": "replace_scope"},
            "price_list": {"type": "string", "enum": ["anthropic", "openai", "cursor", "kiro", "opencode"]},
            "channel": {"type": "string", "enum": ["direct", "bedrock", "vertex", "azure", "any"]},
            "rules": {"type": "array", "maxItems": 64, "items": _DISCOUNT_RULE},
        }, "additionalProperties": False},
        {"type": "object", "required": ["op"], "properties": {
            "op": {"const": "set_runtime_channels"},
            "claude_code": {"type": "string", "enum": ["auto", "direct", "bedrock", "vertex"]},
            "claude_desktop": {"type": "string", "enum": ["auto", "direct", "bedrock", "vertex"]},
        }, "additionalProperties": False},
    ],
}
_BUDGET_BODY = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "expected_revision": {"type": "string"},
        "allocations": {"type": "object", "propertyNames": {"enum": [
            "claude", "codex", "cursor", "opencode", "kiro", "pi", "hermes", "agy", "grok",
            "freehand",
        ]}, "additionalProperties": {"type": "number", "minimum": 0, "maximum": 100000000}},
        "thresholds": {"type": "array", "minItems": 1, "maxItems": 10,
                       "items": {"type": "integer", "minimum": 1, "maximum": 100},
                       "description": "Sorted, unique whole percentages."},
        "native_notifications": {"type": "boolean"},
        "default_session_budget": {"type": "number", "minimum": 0.5, "maximum": 100000000},
    },
}
_DISCOUNT_BODY = {
    "type": "object", "additionalProperties": False,
    "required": ["ops"],
    "properties": {
        "expected_revision": {"type": "string"},
        "ops": {"type": "array", "minItems": 1, "maxItems": 64, "items": _DISCOUNT_OP},
    },
}


# This catalog is also the source for read_api's query allowlist. `route_name`
# is internal dispatcher metadata and is omitted from the public schema response.
OPERATIONS = [
    {"method": "GET", "path": "/api/v1/settings", "route_name": "settings", "auth": "dedicated_read_bearer",
     "parameters": {}, "response_datasets": ["api:settings"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/schema", "route_name": "schema", "auth": "dedicated_read_bearer",
     "parameters": {}, "response_datasets": ["api:schema"], "conditional": "none"},
    {"method": "GET", "path": "/api/v1/overview", "route_name": "overview", "auth": "dedicated_read_bearer",
     "parameters": {}, "response_datasets": ["overview:snapshot"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/sessions", "route_name": "sessions", "auth": "dedicated_read_bearer",
     "parameters": _params({"runtime": _parameter(), "client": _parameter(), "model": _parameter(),
                             "state": _parameter(enum=["active", "inactive_unknown"])},
                            _DATE_START, _DATE_END, _PROFILE, _paging()),
     "response_datasets": ["sessions:sessions"], "conditional": "etag", "update": "snapshot"},
    {"method": "GET", "path": "/api/v1/sessions/{session_id}", "route_name": "sessions/{id}", "auth": "dedicated_read_bearer",
     "path_parameters": {"session_id": {"type": "string", "required": True, "pattern": "^tm_s_[0-9a-f]{40}$"}},
     "parameters": _params({"view": _parameter(enum=["summary", "executions", "tools", "subagents"], default="summary")},
                            _PROFILE, _SESSION_DETAIL_PAGING),
     "response_by_view": {"summary": ["sessions:sessions"], "executions": ["sessions:executions"],
                           "tools": ["sessions:tools"], "subagents": ["sessions:subagents"]},
     "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/sessions/compare", "route_name": "sessions/compare", "auth": "dedicated_read_bearer",
     "parameters": {"ids": _parameter("array", required=True, items={"type": "string"},
                                       minItems=2, maxItems=4, style="form", explode=False,
                                       description="Comma-separated opaque session IDs.")},
     "response_datasets": ["sessions:comparison"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/sessions/changes", "route_name": "sessions/changes", "auth": "dedicated_read_bearer",
     "parameters": _params({"after": _parameter(required=True, maxLength=256)}, {"limit": _paging()["limit"]}),
     "response_datasets": ["sessions:changes"], "conditional": "checkpoint", "update": "coalesced_change_feed"},
    {"method": "GET", "path": "/api/v1/changes", "route_name": "sessions/changes", "auth": "dedicated_read_bearer",
     "parameters": _params({"after": _parameter(required=True, maxLength=256)}, {"limit": _paging()["limit"]}),
     "response_datasets": ["sessions:changes"], "conditional": "checkpoint", "deprecated_alias": True},
    {"method": "GET", "path": "/api/v1/usage", "route_name": "usage", "auth": "dedicated_read_bearer",
     "parameters": _params({"view": _parameter(enum=["runtimes", "models", "model_days", "days", "months", "pace"]),
                             "group_by": _parameter(enum=["runtime", "model", "day", "day,model"]),
                             "model": _parameter(), "runtime": _parameter(),
                             "window": _parameter(enum_source="usage.pace.windows")},
                            _DAY_START, _DAY_END, _paging()),
     "response_datasets": ["usage:runtimes", "usage:models", "usage:model_days", "usage:days", "usage:months",
                           "usage:pace_pairs"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/models", "route_name": "models", "auth": "dedicated_read_bearer",
     "parameters": _params({"view": _parameter(enum=["models", "model_days", "pace"], default="models"), "model": _parameter(),
                             "runtime": _parameter(), "window": _parameter(enum_source="usage.pace.windows")},
                            _DAY_START, _DAY_END, _paging()),
     "response_datasets": ["usage:models", "usage:model_days", "usage:pace_pairs"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/spend", "route_name": "spend", "auth": "dedicated_read_bearer",
     "parameters": _params({"view": _parameter(enum=["days", "months", "sessions"])}, _DAY_START, _DAY_END,
                            _PROFILE, _paging()),
     "response_datasets": ["usage:days", "usage:months", "spend:sessions"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/capabilities", "route_name": "capabilities", "auth": "dedicated_read_bearer",
     "parameters": _params({"type": _parameter(enum=["all", "tool", "mcp", "skill", "plugin"], default="all"),
                             "runtime": _parameter()}, _paging()),
     "response_datasets": ["capabilities:items"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/git", "route_name": "git", "auth": "dedicated_read_bearer",
     "parameters": _params({"range": _parameter(enum=["today", "yesterday", "7", "30", "90", "month", "last_month", "all"], default="7"),
                             "view": _parameter(enum=["summary", "days", "repositories", "branches", "models"], default="summary")},
                            _PROFILE, _paging()),
     "response_datasets": ["git:models", "git:days", "git:repositories", "git:branches"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/work", "route_name": "work", "auth": "dedicated_read_bearer",
     "parameters": _params({"period": _parameter(enum=["1d", "7d", "30d", "90d", "month", "3", "6", "12", "0"], default="6"),
                             "runtime": _parameter(),
                             "view": _parameter(enum=["summary", "models", "right_sizing", "suggestions", "trend", "sessions", "breakdown", "rhythm", "effort_by_model", "pushback_trend", "agent_trend"], default="summary"),
                             "month": _parameter(), "start_month": _parameter(), "area": _parameter(), "area_id": _parameter(),
                             "outcome": _parameter(enum=["single_shot", "accepted", "recovered", "ended_on_pushback", "unclear", "pending"]),
                             "tag": _parameter(enum=["marathon", "long_thread", "big_spend", "team", "overkill", "underpowered", "rescued", "stuck", "one_shot"]),
                             "work_type": _parameter(enum=["feature", "debug", "refactor", "test", "review", "plan", "explore", "ops", "docs", "other", "unclear"]),
                             "complexity": _parameter(enum=["routine", "everyday", "complex"]),
                             "tier": _parameter(enum=["light", "standard", "premium"]),
                             "effort": _parameter(enum=["default", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]),
                             "model": _parameter(), "model_runtime": _parameter()},
                            _PROFILE, _paging()),
     "response_datasets": ["work:summary", "work:models", "work:right_sizing", "work:suggestions", "work:trend", "work:sessions"],
     "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/subagents", "route_name": "subagents", "auth": "dedicated_read_bearer",
     "parameters": _params({"view": _parameter(enum=["roles", "runtimes", "models", "model_runtimes", "depths", "kinds", "inventory", "role_days", "model_days"], default="roles"),
                             "runtime": _parameter()}, _PROFILE, _paging()),
     "response_datasets": ["subagents:roles", "subagents:runtimes", "subagents:models", "subagents:model_runtimes",
                           "subagents:depths", "subagents:kinds", "subagents:inventory", "subagents:role_days", "subagents:model_days"],
     "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/goals", "route_name": "goals", "auth": "dedicated_read_bearer",
     "parameters": _params({"goal": _parameter(), "period_start": _parameter(format="date")}, _paging()),
     "response_datasets": ["goals:goals", "goals:trend"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/pricing", "route_name": "pricing", "auth": "dedicated_read_bearer",
     "parameters": _paging(), "response_datasets": ["pricing:models"], "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/runtime-status", "route_name": "runtime-status", "auth": "dedicated_read_bearer",
     "parameters": {}, "response_datasets": ["runtime-status:quotas"],
     "response_fields": {"page_ready": "boolean", "state_ready": "boolean", "inventory_ready": "boolean",
                         "sources": {"type": "integer", "nullable": True}, "port": "integer",
                         "pricing_recalculating": "boolean",
                         "pricing_revision": "string", "runtime_ids": "array", "coverage": "object"},
     "conditional": "etag"},
    {"method": "GET", "path": "/api/v1/budgets", "auth": "dedicated_read_bearer", "parameters": {},
     "response_datasets": ["budgets:settings", "budgets:month"], "conditional": "none"},
    {"method": "POST", "path": "/api/v1/budgets", "auth": "owner_bearer_or_owner_session_action", "parameters": {},
     "request_body": {"required": True, "content_type": "application/json", "max_bytes": 8192, "schema": _BUDGET_BODY},
     "response_datasets": ["budgets:settings"], "conditional": "none"},
    {"method": "GET", "path": "/api/v1/cost-discounts", "auth": "dedicated_read_bearer", "parameters": {},
     "response_datasets": ["cost-discounts:rules"], "conditional": "none"},
    {"method": "POST", "path": "/api/v1/cost-discounts", "auth": "owner_bearer_or_owner_session_action", "parameters": {},
     "request_body": {"required": True, "content_type": "application/json", "max_bytes": 8192, "schema": _DISCOUNT_BODY},
     "response_datasets": ["cost-discounts:rules"], "conditional": "none"},
    {"method": "GET", "path": "/api/v1/cost-discounts/resolve", "auth": "dedicated_read_bearer",
     "parameters": {"price_list": _parameter(required=True, enum=["anthropic", "openai", "cursor", "kiro", "opencode"]),
                    "channel": _parameter(required=True, enum=["direct", "bedrock", "vertex", "azure", "any", "unknown"]),
                    "at": _parameter(format="date-time", description="RFC 3339 timestamp or Unix seconds.")},
     "response_datasets": ["cost-discounts:resolution"], "conditional": "none"},
    {"method": "POST", "path": "/api/v1/api-token/rotate", "auth": "owner_bearer_or_owner_session_action", "parameters": {},
     "request_body": {"required": False, "max_bytes": 8192,
                      "description": "No request body is required or interpreted."},
     "response_datasets": ["api:token_rotation"], "conditional": "none"},
]


_EXTRA_DATASETS = {
    "api:settings": ("api_settings_snapshot", None, {"enabled": "boolean", "ready": "boolean", "token_configured": "boolean", "auth": "object",
        "labels": "object", "default_profile": "string", "allowed_profiles": "array", "state": "string", "reason": "string",
        "limits": "object", "polling": "object"}),
    "api:schema": ("schema_catalog", None, {"operations": "array", "datasets": "object", "measure_catalog": "object", "measure_sets": "object"}),
    "overview:snapshot": ("overview_snapshot", None, {"current_session_count": "integer", "providers": "array", "pricing_revision": "string",
                                                        "availability": "object", "coverage": "object", "provenance": "object", "usage_basis": "string"}),
    "sessions:comparison": ("session_comparison", "session_id", {"session_id": "string", "series": "array", "top_tools": "array"}),
    "work:summary": ("work_summary", None, {"coverage": "object", "status": "object", "caveat": "string"}),
    "work:models": ("work_model_summary", None, {"pushback_by_model": "array", "scorecard": "array", "fit": "array"}),
    "work:right_sizing": ("work_right_sizing", None, {"by_tier": "array", "by_effort": "array", "flagged": "object"}),
    "work:suggestions": ("work_suggestions", None, {"suggestions": "array", "effort_changes": "array"}),
    "work:trend": ("work_bucket", "bucket", {"bucket": "string", "requests": "integer", "sessions_started": "integer", "spend_usd": "number"}),
    "runtime-status:quotas": ("provider_quota_snapshot", "provider", {"provider": "string", "status": "string", "fetched_at": "number", "stale": "boolean", "windows": "array"}),
    "budgets:settings": ("budget_settings_snapshot", None, {"revision": "string", "budgets": "object", "runtimes": "array", "limits": "object"}),
    "budgets:month": ("budget_month_snapshot", "month", {"month": "string", "spent": "number", "list_spent": "number", "coverage_partial": "boolean"}),
    "cost-discounts:rules": ("discount_schedule_snapshot", "id", {"id": "string", "price_list": "string", "channel": "string", "percent": "number", "start": "number", "end": "number"}),
    "cost-discounts:resolution": ("discount_resolution", None, {"price_list": "string", "channel": "string", "at": "number", "percent": "number", "rule_id": "string"}),
    "api:token_rotation": ("token_rotation_result", None, {"ok": "boolean"}),
}


def read_parameters():
    """Dispatcher query allowlist derived from the public operation catalog."""
    return {item["route_name"]: " ".join(item["parameters"])
            for item in OPERATIONS if item.get("route_name")}


def operation(method, path):
    """Return a declared operation for a concrete method/path pair, if present."""
    return next((item for item in OPERATIONS
                 if item["method"] == str(method).upper() and item["path"] == path), None)


def operation_catalog():
    """Public typed API operation metadata, without dispatcher-only names."""
    return [{key: deepcopy(value) for key, value in item.items() if key != "route_name"}
            for item in OPERATIONS]


def measure_sets():
    """Shared measure-name groups used by datasets with the same row contract."""
    return deepcopy(MEASURE_SETS)


def measure_catalog(max_meaning=16):
    """Compact measure definitions while retaining their type and aggregation semantics."""
    result = {}
    for key, value in MEASURES.items():
        item = dict(value, nullable=True)
        meaning = item.get("meaning", "")
        if key not in ("tokens", "total_tokens", "cost", "work_time_s", "output_tps",
                       "median_peak_input_tokens", "median_workload_output_tokens",
                       "median_tool_calls", "median_model_calls", "median_cache_ratio",
                       "known_tokens", "known_cost", "input_tokens", "output_tokens",
                       "known_input_tokens", "known_output_tokens", "known_cache_read_tokens",
                       "known_cache_write_tokens", "known_reasoning_tokens", "cost_per_agent",
                       "median_cost", "p95_cost", "agent_spend_share", "output_per_dollar",
                       "covered_group_cost", "covered_child_cost", "group_cost_covered_sessions",
                       "unresolved_known_cost") and len(meaning) > max_meaning:
            shortened = meaning[:max_meaning - 1].rsplit(" ", 1)[0]
            item["meaning"] = shortened.rstrip(".;,") + "..."
        result[key] = item
    return result


def row_key_info(name, view):
    name = "usage" if name == "models" else name
    if name.startswith("sessions/"):
        name = "sessions"
    if name == "spend" and view in ("days", "months"):
        name = "usage"
    if name == "git" and view == "summary":
        view = "models"
    return ROW_KEYS.get(f"{name}:{view}")


def add_keys(rows, model):
    if not model:
        return rows
    grain, keys = model
    result = []
    for row in rows:
        values = ([row["_stable_key"]] if row.get("_stable_key") else
                  [row.get(key) for key in keys])
        digest = hashlib.sha256(json.dumps([grain, values], separators=(",", ":")).encode()).hexdigest()[:32]
        item = dict(row)
        item.pop("_stable_key", None)
        item["record_key"] = digest if any(value is not None for value in values) else None
        result.append(item)
    return result


def datasets():
    result = {}
    for name, (grain, keys) in ROW_KEYS.items():
        dimension_keys = DATASET_DIMENSIONS.get(name, keys)
        dimensions = {key: {"type": _dimension_type(key), "nullable": key in ("reasoning_effort", "model_id")}
                      for key in dimension_keys}
        fields = {}
        key_field = "session_id" if name == "sessions:sessions" else "record_key"
        if key_field == "record_key":
            fields[key_field] = {"type": "string", "nullable": False,
                                 "meaning": "Opaque deterministic key derived from the declared natural key fields."}
        for key, kind in DATASET_ATTRIBUTES.get(name, {}).items():
            if key not in dimensions:
                fields.setdefault(key, {"type": kind, "nullable": True})
        if name in ("usage:models", "usage:model_days", "git:models", "pricing:models",
                    "subagents:models", "subagents:model_runtimes", "subagents:model_days"):
            dimensions["model"] = {"type": "string", "nullable": True,
                                    "meaning": "Sanitized display name. Use model_id for joins."}
        dataset = {
            "dataset": name, "schema_version": "1.0", "grain": grain,
            "key": key_field, "key_fields": list(keys), "dimensions": dimensions, "fields": fields,
            "update": "latest_state_upsert" if name == "sessions:sessions" else "replaceable_snapshot",
        }
        measure_set = DATASET_MEASURE_SETS.get(name)
        if measure_set:
            dataset["measure_set"] = measure_set
        else:
            dataset["measures"] = list(DATASET_MEASURES.get(name, ()))
        if PARENT_KEYS.get(grain):
            dataset["parents"] = PARENT_KEYS[grain]
        result[name] = dataset
    for name, (grain, key, field_types) in _EXTRA_DATASETS.items():
        fields = {field: {"type": kind, "nullable": True}
                  for field, kind in field_types.items()}
        if key:
            fields[key] = {"type": _dimension_type(key), "nullable": False}
        result[name] = {
            "dataset": name, "schema_version": "1.0", "grain": grain,
            "key": key, "key_fields": [key] if key else [], "dimensions": {}, "fields": fields,
            "update": "replaceable_snapshot",
        }
    result["sessions:changes"] = {
        "dataset": "sessions:changes", "schema_version": "1.0", "grain": "latest_session_change",
        "key": "sequence + feed_generation", "parents": {"session_id": "sessions.session_id"},
        "key_fields": ["sequence", "feed_generation"],
        "dimensions": {"sequence": {"type": "integer", "nullable": False},
                       "feed_generation": {"type": "string", "nullable": False}},
        "fields": {"sequence": {"type": "integer", "nullable": False},
                   "feed_generation": {"type": "string", "nullable": False},
                   "operation": {"type": "string", "nullable": False},
                   "session_id": {"type": "string", "nullable": False},
                   "updated_at": {"type": "string", "nullable": False},
                   "session": {"type": "object", "nullable": True}},
        "update": "coalesced_upsert_or_delete", "position_scope": "feed_generation",
    }
    result["overview:snapshot"]["measures"] = list(DATASET_MEASURES["overview:snapshot"])
    return read_contracts.enrich_work(read_contracts.enrich(result, MEASURES))


def _dimension_type(key):
    if key in ("index", "depth"):
        return "integer"
    return "string"


DATASET_MEASURES = {
    "overview:snapshot": ("total_cost", "discount_usd", "reported_cost", "estimated_cost",
                           "total_sessions", "total_executions", "total_tokens", "opus_share", "premium_share"),
    "usage:runtimes": ("sessions", "tokens", "total_tokens", "input_tokens", "output_tokens",
                       "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "cost", "total_cost",
                       "reported_cost", "estimated_cost", "executions", "attempts", "retries", "failed_attempts",
                       "tool_calls", "work_time_s", "output_tps"),
    "usage:models": ("sessions", "tokens", "total_tokens", "input_tokens", "output_tokens",
                     "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "cost", "total_cost",
                     "reported_cost", "estimated_cost", "executions", "attempts", "retries", "failed_attempts",
                     "tool_calls", "work_time_s", "output_tps", "median_peak_input_tokens",
                     "median_workload_output_tokens", "median_tool_calls", "median_model_calls", "median_cache_ratio",
                     "reasoning_output_tokens", "reasoning_executions", "reasoning_unavailable_executions",
                     "thinking_executions", "thinking_covered_executions", "token_covered_executions",
                     "io_covered_executions", "io_covered_input_tokens", "io_covered_output_tokens",
                     "cost_covered_executions", "cost_covered_output_tokens", "cost_covered_cost",
                     "cache_covered_input_tokens"),
    "usage:model_days": ("tokens", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                         "reasoning_tokens", "cost", "discount_usd", "executions", "output_tps",
                         "reasoning_output_tokens", "reasoning_executions", "reasoning_unavailable_executions",
                         "thinking_executions", "thinking_covered_executions", "token_covered_executions",
                         "io_covered_executions", "io_covered_input_tokens", "io_covered_output_tokens",
                         "cost_covered_executions", "cost_covered_output_tokens", "cost_covered_cost",
                         "cache_covered_input_tokens"),
    "usage:days": ("sessions", "tokens", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                   "reasoning_tokens", "cost", "total_cost", "discount_usd", "executions"),
    "usage:months": ("sessions", "tokens", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                     "reasoning_tokens", "cost", "total_cost", "discount_usd", "executions"),
    "spend:sessions": ("tokens", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                       "reasoning_tokens", "cost", "total_cost", "discount_usd", "executions"),
    "capabilities:items": ("activations", "calls", "returned_tokens", "definition_tokens"),
    "git:models": ("changed_lines", "cost", "executions", "tokens", "output_tokens"),
    "git:days": ("changed_lines", "cost", "executions", "tokens", "output_tokens"),
    "git:repositories": ("changed_lines", "cost", "executions", "tokens", "output_tokens"),
    "git:branches": ("changed_lines", "cost", "executions", "tokens", "output_tokens"),
    "work:sessions": ("cost", "tokens", "executions"),
    "subagents:inventory": ("tokens", "cost", "executions", "attempts", "retries", "failed_attempts", "tool_calls", "work_time_s"),
}

MEASURE_SETS = {
    "subagent_aggregate": [
        "agents", "tokens", "known_tokens", "cost", "known_cost", "cost_covered_agents",
        "token_covered_agents", "input_tokens", "known_input_tokens", "output_tokens", "known_output_tokens",
        "cache_read_tokens", "known_cache_read_tokens", "cache_write_tokens", "known_cache_write_tokens",
        "reasoning_tokens", "known_reasoning_tokens", "executions", "cost_per_agent", "median_cost", "p95_cost",
        "output_per_dollar", "parent_sessions", "covered_group_cost", "covered_child_cost",
        "group_cost_covered_sessions", "agent_spend_share", "attention_agents", "unresolved_agents",
        "unresolved_known_cost", "complete_agents", "incomplete_agents", "working_agents",
    ],
}
DATASET_MEASURE_SETS = {
    "subagents:roles": "subagent_aggregate", "subagents:runtimes": "subagent_aggregate",
    "subagents:models": "subagent_aggregate", "subagents:model_runtimes": "subagent_aggregate",
    "subagents:depths": "subagent_aggregate", "subagents:kinds": "subagent_aggregate",
    "subagents:role_days": "subagent_aggregate", "subagents:model_days": "subagent_aggregate",
}

DATASET_ATTRIBUTES = {
    "sessions:sessions": {"state": "string", "state_basis": "string", "last_activity_at": "string",
                           "started_at": "string", "ended_at": "string", "usage": "object", "context": "object",
                           "coverage": "object", "capabilities": "object", "subagent": "boolean"},
    "sessions:executions": {"session_id": "string", "index": "integer", "model": "string", "tokens": "object",
                             "timing": "object", "context": "object", "counts": "object", "status": "string"},
    "sessions:tools": {"session_id": "string", "name": "string", "namespace": "string", "category": "string",
                        "calls": "integer", "errors": "integer", "output_tokens": "integer"},
    "sessions:subagents": {"session_id": "string", "agent_id": "string", "runtime": "string", "client": "string",
                            "kind": "string", "role": "string", "model": "string", "activity_state": "string"},
    "usage:runtimes": {"availability": "object", "coverage": "object", "provenance": "object"},
    "usage:models": {"availability": "object", "coverage": "object", "provenance": "object"},
    "usage:model_days": {"availability": "object", "coverage": "object", "provenance": "object"},
    "usage:days": {"availability": "object", "coverage": "object", "provenance": "object", "providers": "array"},
    "usage:months": {"availability": "object", "coverage": "object", "provenance": "object", "providers": "array"},
    "spend:sessions": {"availability": "object", "coverage": "object", "provenance": "object", "runtime": "string", "model": "string"},
    "capabilities:items": {"type": "string", "name": "string", "runtime": "string", "enabled": "boolean",
                            "configured": "boolean", "used": "boolean", "measurement_basis": "string", "members": "array"},
    "git:models": {"availability": "object", "model": "string", "runtime": "string"},
    "git:days": {"availability": "object", "coverage": "object"},
    "git:repositories": {"availability": "object", "project": "string"},
    "git:branches": {"availability": "object", "project": "string", "branch": "string"},
    "work:sessions": {"outcome": "string", "work_type": "string", "tier": "string", "effort": "string", "complexity": "string"},
    "usage:pace_pairs": {"pair_id": "string", "left": "object", "right": "object", "available": "boolean",
                          "a_samples": "integer", "b_samples": "integer", "matched_pairs": "integer",
                          "coverage": "number", "pace_ratio": "number", "ci_low": "number", "ci_high": "number"},
    "subagents:inventory": {"tokens_available": "boolean", "cost_available": "boolean", "runtime": "string", "client": "string",
                             "kind": "string", "role": "string", "model": "string", "activity_state": "string",
                             "last_activity_at": "string", "root_session_id": "string", "attention": "array"},
    "subagents:roles": {"complete_agents": "integer", "incomplete_agents": "integer", "working_agents": "integer", "attention_agents": "integer"},
    "subagents:runtimes": {},
    "subagents:models": {"kind": "string", "model": "string"},
    "subagents:model_runtimes": {
        "complete_agents": "integer", "incomplete_agents": "integer",
        "working_agents": "integer", "model": "string",
    },
    "subagents:depths": {"kind": "string"},
    "subagents:kinds": {},
    "subagents:role_days": {"day": "string", "runtime": "string", "kind": "string", "role": "string", "project": "string",
                             "complete_agents": "integer", "incomplete_agents": "integer", "working_agents": "integer", "attention_agents": "integer"},
    "subagents:model_days": {"day": "string", "model": "string", "runtime": "string", "project": "string"},
    "goals:goals": {"metric": "string", "status": "string", "scope": "object", "measurement": "object", "progress": "object"},
    "goals:trend": {"day": "string", "date": "string", "at": "string", "partial": "boolean", "estimated": "boolean"},
    "pricing:models": {"provider": "string", "model": "string", "prices": "object", "source": "string", "active": "boolean"},
}

for _dataset_name in DATASET_MEASURE_SETS:
    DATASET_ATTRIBUTES.setdefault(_dataset_name, {}).update({
        "tokens_available": "boolean",
        "cost_available": "boolean",
        "group_cost_coverage": "string",
    })

DATASET_DIMENSIONS = {
    "subagents:role_days": ("day", "runtime", "kind", "role"),
    "subagents:model_days": ("day", "model_id", "runtime"),
}


OPERATIONS.append({"method": "GET", "path": "/api/v1/work/status", "route_name": "work/status", "auth": "dedicated_read_bearer",
                   "parameters": _PROFILE, "response_datasets": ["work:status"], "conditional": "etag"})

for _view in ('breakdown', 'rhythm', 'effort_by_model', 'pushback_trend', 'agent_trend', 'status'):
    _EXTRA_DATASETS['work:' + _view] = ('work_' + _view, None, {_view: 'object'})

for _operation in OPERATIONS:
    if _operation.get('route_name') == 'work':
        _operation['response_datasets'] += ['work:' + view for view in
            ('breakdown', 'rhythm', 'effort_by_model', 'pushback_trend', 'agent_trend')]
        for _name, _parameter_info in _operation['parameters'].items():
            if _name in ('month', 'start_month', 'area', 'area_id', 'outcome', 'tag', 'work_type', 'complexity', 'tier', 'effort', 'model', 'model_runtime'):
                _parameter_info['applies_to_views'] = ['sessions']

for _operation in OPERATIONS:
    if _operation.get('route_name') == 'work':
        _operation['parameters']['cursor']['applies_to_views'] = [
            'sessions', 'trend', 'breakdown', 'effort_by_model', 'pushback_trend', 'agent_trend']
