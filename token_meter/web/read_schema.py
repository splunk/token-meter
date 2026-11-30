"""Stable row grains for the versioned analytics API."""

import hashlib
import json

# Each key tuple identifies a row within the resource and selected view.
ROW_KEYS = {
    "sessions:sessions": ("session", ("session_id",)),
    "usage:runtimes": ("runtime_usage", ("provider",)),
    "usage:models": ("model_runtime_effort", ("model_id", "runtime", "reasoning_effort")),
    "usage:model_days": ("model_runtime_effort_day", ("model_id", "runtime", "reasoning_effort", "day")),
    "usage:days": ("spend_day", ("day",)),
    "usage:months": ("spend_month", ("month",)),
    "spend:sessions": ("session_spend_in_range", ("session_id",)),
    "capabilities:items": ("capability", ("capability_id",)),
    "git:models": ("git_attribution_by_model", ("model_id", "runtime", "reasoning_effort")),
    "git:days": ("git_day", ("day",)),
    "git:repositories": ("git_repository", ("repository_id",)),
    "git:branches": ("git_repository_branch", ("repository_id", "branch_id")),
    "work:sessions": ("work_session_in_period", ("session_id",)),
    "subagents:inventory": ("child_run", ("agent_id",)),
    "goals:goals": ("goal", ("id",)),
    "goals:trend": ("goal_bucket", ("at", "day", "date")),
    "pricing:models": ("model_catalog_entry", ("provider", "model_id")),
}
PARENT_KEYS = {
    "child_run": {"root_session_id": "sessions.session_id"},
    "git_repository_branch": {"repository_id": "git.repositories.repository_id"},
    "work_session_in_period": {"session_id": "sessions.session_id"},
    "session_spend_in_range": {"session_id": "sessions.session_id"},
}
MEASURES = {
    "tokens": {"type": "integer", "unit": "tokens", "aggregation": "sum_disjoint_rows",
               "meaning": "Tokens counted over the denominator named in that dataset."},
    "cost": {"type": "number", "unit": "USD", "aggregation": "sum_disjoint_rows",
             "meaning": "API equivalent or runtime reported spend, using the displayed pricing policy."},
    "activations": {"type": "integer", "unit": "activations", "aggregation": "sum_disjoint_rows",
                    "meaning": "Observed skill activations. Plugin packs infer use from member activations."},
    "changed_lines": {"type": "integer", "unit": "lines", "aggregation": "sum_disjoint_rows",
                      "meaning": "Added plus deleted lines in observed successful pushes."},
    "context_peak": {"type": "integer", "unit": "tokens", "aggregation": "max",
                     "meaning": "Highest observed context size within the row."},
    "output_tps": {"type": "number", "unit": "tokens/second", "aggregation": "non_additive",
                   "meaning": "Output pace over timed samples."},
}


def row_key_info(name, view):
    name = "usage" if name == "models" else name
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
        values = [row.get(key) for key in keys]
        digest = hashlib.sha256(json.dumps([grain, values], separators=(",", ":")).encode()).hexdigest()[:32]
        result.append(dict(row, record_key=digest if any(value is not None for value in values) else None))
    return result


def datasets():
    result = {name: {
        "dataset": name, "schema_version": "1.0", "grain": grain,
        "key": "session_id" if name == "sessions:sessions" else "record_key",
        "dimensions": {key: {"type": "string", "nullable": key in ("reasoning_effort", "session_id")}
                       for key in keys},
        "parents": PARENT_KEYS.get(grain, {}),
        "update": "replaceable_snapshot" if name != "sessions:sessions" else "latest_state_upsert",
    } for name, (grain, keys) in ROW_KEYS.items()}
    for name in ("usage:models", "usage:model_days", "git:models", "pricing:models"):
        result[name]["dimensions"]["model"] = {"type": "string", "nullable": True,
                                                "meaning": "Sanitized display name. Use model_id for joins."}
    result["sessions:changes"] = {
        "dataset": "sessions:changes", "schema_version": "1.0", "grain": "latest_session_change",
        "key": "sequence", "parents": {"session_id": "sessions.session_id"},
        "update": "coalesced_upsert_or_delete", "position_scope": "feed_generation",
    }
    return result
