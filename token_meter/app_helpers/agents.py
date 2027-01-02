"""Agent identity and presentation helpers."""

import datetime
import json
import os
import shlex
import time

from token_meter.app_helpers.common import AGENT_CURRENT_MAX_AGE_S, compact_text, fold_child_source, parse_iso
from token_meter.domain.tools import UNDATED_TOOL_CAVEAT


def agent_access_command_display(command):
    command = list(command or [])
    if command:
        command[0] = os.path.basename(command[0])
    return shlex.join(command)


def agent_cli_error_detail(completed):
    raw = str(getattr(completed, "stderr", "") or getattr(completed, "stdout", "") or "")
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return ""
    return compact_text(lines[-1].replace(os.path.expanduser("~"), "~"), 220)


def _agent_access_matches(command, args, env, launcher, runtime):
    try:
        command_match = os.path.realpath(os.path.expanduser(str(command or ""))) == os.path.realpath(launcher)
    except OSError:
        command_match = False
    return bool(command_match and list(args or []) == [] and str((env or {}).get("TOKEN_METER_CALLER") or "") == runtime)


CLAUDE_CODE_CLIENT = "claude_code"


def _agent_skill_part(client):
    client = str(client or "").strip().lower()
    return {"codex": "codex", "claude": CLAUDE_CODE_CLIENT}.get(client)


AGENT_USAGE_WINDOWS = {"today": 1, "7d": 7, "14d": 14}


def agent_as_of():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def _trace_started_at(row, max_lines=40):
    """Epoch of the first dated record in a run's main trace, or None."""
    try:
        with open(str(row.get("path") or ""), encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(max_lines), handle):
                try:
                    started = parse_iso(json.loads(line).get("timestamp"))
                except (ValueError, AttributeError):
                    continue
                if started is not None:
                    return float(started)
    except OSError:
        return None
    return None


def caller_own_source(caller, candidates):
    """The caller's own run, named by its host's session id, when it is still current.

    Claude Code gives each MCP server CLAUDE_CODE_SESSION_ID, so two sessions in
    one project no longer resolve to whichever wrote last. The server keeps that
    id after /clear, when the old run stops and a new one starts, so the id is
    used only until another run in its project begins after its last write.
    Returns None, so the caller falls back to project matching, when there is no
    id, the run is not discovered yet, it is stale, or a newer run superseded it.
    """
    session_id = str((caller or {}).get("session_id") or "").strip()
    if not session_id:
        return None
    own = max((row for row in candidates if row.get("id") == session_id),
              key=lambda row: float(row.get("mtime") or 0), default=None)
    mtime = float((own or {}).get("mtime") or 0)
    if not mtime or time.time() - mtime > AGENT_CURRENT_MAX_AGE_S:
        return None
    project = agent_project_key(own.get("project"))
    for row in candidates:
        if (row is not own and float(row.get("mtime") or 0) > mtime
                and agent_project_key(row.get("project")) == project
                and (_trace_started_at(row) or 0) > mtime):
            return None
    return fold_child_source(own, candidates)


def agent_project_key(value):
    value = str(value or "").strip()
    if not value or value == "No project":
        return ""
    return os.path.normcase(os.path.realpath(os.path.expanduser(value)))


def agent_project_name(value):
    value = str(value or "").strip().rstrip("/\\")
    if not value or value == "No project":
        return "No project"
    return compact_text(value.replace("\\", "/").rsplit("/", 1)[-1], 52)


def agent_usage_day_keys(window, today=None):
    today = today or datetime.date.today()
    day_count = AGENT_USAGE_WINDOWS[window]
    return {
        (today - datetime.timedelta(days=offset)).isoformat()
        for offset in range(day_count)
    }


def agent_usage_tool_categories(session_rows, day_keys, limit=5):
    categories = {}
    total_tokens = 0
    flagged_tokens = 0
    has_undated = has_dated = False
    for session in session_rows or []:
        evidence = session.get("_tool_evidence") or {}
        has_undated |= bool(evidence.get("undated_calls"))
        for day, value in (evidence.get("day_tokens") or {}).items():
            if day in day_keys:
                total_tokens += int(value or 0)
                has_dated = True
        flagged_tokens += sum(
            int(value or 0) for day, value in (evidence.get("day_flagged") or {}).items()
            if day in day_keys
        )
        provider = session.get("provider") or "unknown"
        for tool in evidence.get("tools") or []:
            name = tool.get("name") or "?"
            namespace = tool.get("namespace") or "unknown"
            kind = tool.get("kind") or "tool"
            diagnostic = kind == "mcp" and (
                namespace == "tokenmeter" or str(name).startswith("mcp__tokenmeter__")
            )
            if diagnostic:
                continue
            key = (name, namespace, "" if kind == "mcp" else provider)
            row = categories.setdefault(key, {
                "name": tool.get("display") or name,
                "namespace": namespace, "returned_tokens": 0, "calls": 0,
            })
            daily_rows = tool.get("daily") or []
            if isinstance(daily_rows, dict):
                daily_rows = daily_rows.values()
            for daily in daily_rows:
                if daily.get("day") not in day_keys:
                    continue
                row["returned_tokens"] += int(daily.get("output_tokens") or 0)
                row["calls"] += int(daily.get("calls") or 0)
    ranked = sorted(
        (row for row in categories.values() if row["calls"] or row["returned_tokens"]),
        key=lambda row: (-row["returned_tokens"], -row["calls"], row["name"]),
    )[:limit]
    return (ranked, None if has_undated and not has_dated else total_tokens, flagged_tokens,
            UNDATED_TOOL_CAVEAT if has_undated else "")
