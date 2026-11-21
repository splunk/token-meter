"""Native adapter for Claude Code and Claude Desktop JSONL evidence."""

import bisect
import glob
import hashlib
import json
import math
import os
import re
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from token_meter.contracts import (
    DeletionDisposition,
    DeletionPlan,
    DetailLevel,
    EvidenceBasis,
    EvidenceValue,
    ModelRef,
    NormalizedSession,
    ParseWarning,
    RuntimeDescriptor,
    SessionSource,
    SourceLocator,
    SourceRevision,
    TimingEvidence,
    ToolEvent,
    TurnSummary,
    UsageEvidence,
)
from token_meter.runtimes.claude_rewind import (
    add_prior_branches, branch_ordered_paths, copied_later,
    index_prior_branches, later_copies, prune_zeroed, rewind_fields,
)
from token_meter.runtimes.claude_worktrees import session_branch
from token_meter.domain.cache_window import CacheRequestTracker
from token_meter.domain.usage import latest_model
from token_meter.models.catalog import CLAUDE_CONTEXT_WINDOWS
from token_meter.domain.tools import session_capabilities
from token_meter.domain.usage import normalize_reported_token_count
from token_meter.runtimes.claude_subagent_text import (  # noqa: F401
    claude_child_agent_id,
    subagent_display_title,
    subagent_task_text,
    subagent_task_texts,
)


DEFAULT_MODEL = "claude-sonnet-4-6"
# Matches the Claude desktop app's own claude://resume session check.
DESKTOP_RESUME_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
USAGE_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
MAX_DETAIL_TURNS = 2_000
MAX_TOOL_EVENTS = 2_000
ACTIVITY_TAIL_BYTES = 1024 * 1024
_DESKTOP_METADATA_FIELDS = (
    "cliSessionId", "cwd", "lastActivityAt", "model", "originCwd",
    "priorCliSessionIds", "sessionId", "title", "userSelectedFolders",
)


def _turn_effort(value):
    """A short lowercase effort level such as ``high``, or "" when the turn has none."""
    if not isinstance(value, str):
        return ""
    value = value.strip().lower()
    return value if value.isalpha() and len(value) <= 12 else ""


_SUBAGENT_ROLE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:-]{0,63}$")
_SUBAGENT_META_MAX_BYTES = 64 * 1024


def _subagent_meta(path):
    """Content-free launch facts from a subagent's ``.meta.json`` sidecar.

    Only the agent type (a short definition name), the launch mode, and a
    configured effort are kept; the free-text task description is never read
    into the result.
    """
    path = str(path or "")
    if not path.endswith(".jsonl"):
        return {}
    try:
        with open(path[:-len(".jsonl")] + ".meta.json", "rb") as handle:
            raw = handle.read(_SUBAGENT_META_MAX_BYTES + 1)
        if len(raw) > _SUBAGENT_META_MAX_BYTES:
            return {}
        meta = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(meta, dict):
        return {}
    role = meta.get("agentType")
    role = (
        " ".join(role.split())
        if isinstance(role, str) and _SUBAGENT_ROLE_PATTERN.match(role.strip())
        else ""
    )
    shape = meta.get("requestShape")
    return {
        "role": role,
        "launch": shape if shape in ("background", "foreground") else None,
        "effort": _turn_effort(meta.get("effort")),
    }


def _dominant_effort(messages):
    """The effort most turns of one agent ran at, "" when no turn records one."""
    counts = defaultdict(int)
    for message in messages:
        effort = message.get("effort") or ""
        if effort:
            counts[effort] += 1
    if not counts:
        return ""
    return max(sorted(counts), key=lambda effort: counts[effort])


def _file_signature(path):
    try:
        stat = os.stat(path)
        return (str(stat.st_mtime_ns), str(stat.st_size))
    except OSError:
        return ("0", "0")


def _record_trace_paths(record):
    return tuple(record.get("_trace_paths") or (record.get("path") or "",))


def _fork_lineage_revision(excluded_paths):
    """Identity of the parent traces a fork skips; a split, lost or replaced parent changes it."""
    digest = hashlib.sha256()
    for path in sorted({str(path) for path in excluded_paths if path}):
        digest.update(path.encode("utf-8", "surrogatepass"))
        digest.update(b"\0")
        try:
            digest.update(str(os.stat(path).st_ino).encode("ascii"))
        except OSError:
            pass
        digest.update(b"\0")
    return ("claude-fork-v1", digest.hexdigest())


def _group_lineage_revision(trace_paths, excluded_paths):
    """Cache identity of a session's trace set, so gaining or losing a copy re-summarizes it."""
    digest = hashlib.sha256()
    for path in sorted({str(path) for path in trace_paths if path}):
        digest.update(path.encode("utf-8", "surrogatepass"))
        digest.update(b"\0")
    parts = ("claude-group-v1", digest.hexdigest())
    if excluded_paths:
        parts += _fork_lineage_revision(excluded_paths)
    return parts


def _assistant_message_id(row):
    """A copied assistant turn belongs to its parent even if a copy renamed its row uuid."""
    if not isinstance(row, dict) or row.get("type") != "assistant":
        return None
    message = row.get("message")
    message_id = message.get("id") if isinstance(message, dict) else None
    return str(message_id) if message_id else None


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _timestamp(value):
    if not isinstance(value, str):
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _datetime(value):
    seconds = _timestamp(value) if isinstance(value, str) else float(value or 0)
    return datetime.fromtimestamp(seconds).astimezone() if seconds else None


def _safe_int(value):
    normalized, _ = normalize_reported_token_count(value)
    return normalized


def _normalized_usage(usage):
    usage = usage if isinstance(usage, dict) else {}
    input_tokens, input_reported = normalize_reported_token_count(
        usage.get("input_tokens")
    )
    cache_read, cache_read_reported = normalize_reported_token_count(
        usage.get("cache_read_input_tokens", 0)
    )
    cache_write, cache_write_reported = normalize_reported_token_count(
        usage.get("cache_creation_input_tokens", 0)
    )
    cache_creation = usage.get("cache_creation")
    cache_write_5m = 0
    cache_write_1h = 0
    cache_write_unspecified = 0
    cache_duration_valid = True
    cache_duration_complete = cache_write == 0
    output_count, output_count_reported = normalize_reported_token_count(
        usage.get("output_tokens")
    )
    # Resumed and forked transcripts copy history with the four totals zeroed
    # but the original cache_creation split left in place; the copy is not billed.
    zeroed_copy = (
        all(field in usage for field in USAGE_TOKEN_FIELDS)
        and input_reported and cache_read_reported and cache_write_reported
        and output_count_reported
        and not (input_tokens or cache_read or cache_write or output_count)
    )
    if isinstance(cache_creation, dict) and zeroed_copy:
        cache_duration_complete = True
    elif isinstance(cache_creation, dict):
        cache_write_5m, cache_write_5m_reported = normalize_reported_token_count(
            cache_creation.get("ephemeral_5m_input_tokens")
        )
        cache_write_1h, cache_write_1h_reported = normalize_reported_token_count(
            cache_creation.get("ephemeral_1h_input_tokens")
        )
        cache_duration_valid = (
            cache_write_5m_reported
            and cache_write_1h_reported
            and cache_write_5m + cache_write_1h == cache_write
        )
        for name, value in cache_creation.items():
            if name in (
                "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens",
            ):
                continue
            count, reported = normalize_reported_token_count(value)
            if not reported or count:
                cache_duration_valid = False
        cache_duration_complete = cache_duration_valid
    elif cache_creation is None:
        cache_write_unspecified = cache_write
    else:
        cache_duration_valid = False

    speed = usage.get("speed")
    speed_valid = speed in (None, "", "standard", "fast")
    service_tier = usage.get("service_tier")
    service_tier_valid = service_tier in (None, "", "standard")
    inference_geo = usage.get("inference_geo")
    inference_geo_valid = inference_geo in (
        None, "", "global", "us", "not_available",
    )
    server_tool_use = usage.get("server_tool_use")
    server_tool_valid = server_tool_use is None or isinstance(server_tool_use, dict)
    web_search_requests = 0
    web_fetch_requests = 0
    if isinstance(server_tool_use, dict):
        for name, value in server_tool_use.items():
            count, reported = normalize_reported_token_count(value)
            if not reported or (name not in (
                "web_search_requests", "web_fetch_requests",
            ) and count):
                server_tool_valid = False
            if name == "web_search_requests":
                web_search_requests = count
            elif name == "web_fetch_requests":
                web_fetch_requests = count

    billing_available = (
        cache_duration_valid
        and speed_valid
        and service_tier_valid
        and inference_geo_valid
        and server_tool_valid
    )
    output_tokens, output_reported = normalize_reported_token_count(
        usage.get("output_tokens")
    )
    reasoning_value = (
        usage.get("thinking_tokens")
        if "thinking_tokens" in usage
        else usage.get("reasoning_output_tokens")
    )
    reasoning_tokens, reasoning_reported = normalize_reported_token_count(
        reasoning_value
    )
    input_available = (
        input_reported and cache_read_reported and cache_write_reported
    )
    reasoning_available = (
        output_reported
        and reasoning_reported
        and reasoning_tokens <= output_tokens
    )
    return {
        **usage,
        "input_tokens": input_tokens if input_available else 0,
        "cache_read_input_tokens": cache_read if input_available else 0,
        "cache_creation_input_tokens": cache_write if input_available else 0,
        "cache_creation_5m_input_tokens": (
            cache_write_5m if input_available and cache_duration_valid else 0
        ),
        "cache_creation_1h_input_tokens": (
            cache_write_1h if input_available and cache_duration_valid else 0
        ),
        "cache_creation_unspecified_input_tokens": (
            cache_write_unspecified if input_available and cache_duration_valid else 0
        ),
        "output_tokens": output_tokens if output_reported else 0,
        "input_available": input_available,
        "output_available": output_reported,
        "billing_available": billing_available,
        "billing_complete": billing_available and cache_duration_complete,
        "cache_duration_available": input_available and cache_duration_valid,
        "web_search_requests": web_search_requests if server_tool_valid else 0,
        "web_fetch_requests": web_fetch_requests if server_tool_valid else 0,
        "reasoning_output_tokens": reasoning_tokens if reasoning_available else 0,
        "reasoning_available": reasoning_available,
    }


def _content_block_key(block):
    block_id = block.get("id") or block.get("tool_use_id")
    if block_id:
        return ("id", str(block.get("type") or ""), str(block_id))
    try:
        return ("value", json.dumps(block, sort_keys=True, default=str))
    except (TypeError, ValueError):
        return ("object", id(block))


def _has_thinking_block(content):
    return any(
        isinstance(block, dict)
        and block.get("type") in ("thinking", "redacted_thinking")
        for block in (content or ())
    )


def _with_thinking_observation(usage, content):
    """Keep structural thinking evidence without inventing a token split."""
    return {**usage, "thinking_observed": _has_thinking_block(content)}


def _cost_coverage_complete(usage, priced):
    """Ignore unpriced records that contain no billable usage."""
    if not usage["input_available"] or not usage["output_available"]:
        return False
    if usage.get("billing_available") is False:
        return False
    if priced and usage.get("billing_complete") is not False:
        return True
    return not any(
        usage.get(field, 0)
        for field in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "output_tokens",
        )
    )


def _zero_usage_synthetic_marker(model, usage):
    """Claude Code records locally generated messages as `<synthetic>`.

    They are not model executions, so counting them misreports the session's
    model identity, collapses latest context to zero, and inflates the execution
    count. Ignore only the exact marker with complete, valid zero-token evidence
    so malformed, incomplete, or token-bearing records still fail closed.
    """
    if str(model or "") != "<synthetic>" or not isinstance(usage, dict):
        return False
    for field in USAGE_TOKEN_FIELDS:
        if field not in usage:
            return False
        count, reported = normalize_reported_token_count(usage.get(field))
        if not reported or count != 0:
            return False
    return True


def _is_subagent_owner(path):
    return bool(path) and Path(str(path)).parent.name == "subagents"


def _main_thread_latest_model(owned_messages, fallback=None):
    """The model the main thread used last; subagent requests are not a model switch."""
    pairs = [
        (message.get("ts"), message.get("model")) for message in owned_messages
        if message.get("usage") and not message.get("side")
        and not _zero_usage_synthetic_marker(message.get("model"), message.get("usage"))
        and not _is_subagent_owner(message.get("_owner_path"))
    ]
    return latest_model(pairs, fallback)


def _main_thread_turns(owned_messages):
    """Main-thread priced turns; subagent turns are not the session's own."""
    return [m for m in owned_messages if m.get("usage") and not m.get("side")
            and not _is_subagent_owner(m.get("_owner_path"))
            and not _zero_usage_synthetic_marker(m.get("model"), m.get("usage"))]


def _without_zero_usage_synthetic_markers(rows):
    return tuple(
        row for row in rows
        if not (
            row.get("type") == "assistant"
            and isinstance(row.get("message"), dict)
            and _zero_usage_synthetic_marker(
                row["message"].get("model"), row["message"].get("usage"),
            )
        )
    )


def _billing_channel(compat, source, rows):
    """The session's billing channel from Settings or request-id shape only."""
    resolver = compat.get("claude_session_channel")
    return resolver(source, rows) if callable(resolver) else "unknown"


def _compact(value, limit=90):
    value = " ".join(str(value or "").split())
    return value[:limit - 1] + "…" if len(value) > limit else value


def _loaded_capabilities(objs):
    """Return ever-loaded skill and MCP-server names; None when unrecorded."""
    skills = servers = None
    for obj in objs or ():
        attachment = obj.get("attachment") if obj.get("type") == "attachment" else None
        if not isinstance(attachment, dict):
            continue
        kind = attachment.get("type")
        if kind == "skill_listing":
            skills = skills if skills is not None else set()
            skills.update(
                name for name in attachment.get("names") or () if isinstance(name, str)
            )
        elif kind == "deferred_tools_delta":
            servers = servers if servers is not None else set()
            for name in attachment.get("addedNames") or ():
                parts = name.split("__") if isinstance(name, str) else ()
                if len(parts) > 2 and parts[0] == "mcp" and parts[1]:
                    servers.add(parts[1])
        elif kind == "mcp_instructions_delta":
            servers = servers if servers is not None else set()
            servers.update(
                name for name in attachment.get("addedNames") or () if isinstance(name, str)
            )
    return skills, servers


class ClaudeRuntimeAdapter:
    """Own Claude discovery, logical-message deduplication, and projections."""

    descriptor = RuntimeDescriptor(
        "claude",
        "Claude",
        frozenset(("sessions", "models", "tools", "quota")),
        "runtime.claude",
        "runtime-claude",
        "anthropic",
    )

    def __init__(self, projects_root, desktop_data_roots=(), project_resolver=None,
                 project_decoder=None, compatibility=None, path_cache=None,
                 default_model=DEFAULT_MODEL,
                 max_detail_turns=MAX_DETAIL_TURNS,
                 max_tool_events=MAX_TOOL_EVENTS):
        self.projects_root = Path(os.path.abspath(os.path.expanduser(str(projects_root))))
        self.desktop_data_roots = tuple(
            Path(os.path.abspath(os.path.expanduser(str(path))))
            for path in desktop_data_roots
        )
        self.project_resolver = project_resolver or (lambda value: value)
        self.project_decoder = project_decoder or (lambda value: value.strip("-").replace("-", "/"))
        self.compatibility = dict(compatibility or {})
        self.path_cache = path_cache
        self.default_model = str(default_model or DEFAULT_MODEL)
        self.max_detail_turns = max(1, int(max_detail_turns))
        self.max_tool_events = max(1, int(max_tool_events))
        self._cwd_cache = {}
        self._activity_cache = {}
        self._message_id_cache = {}
        self._excluded_rows_cache = {}
        self._desktop_metadata_cache = {}
        # Optional ``callable(jobs) -> [(key, signature, lineage)]`` that computes
        # missing lineage elsewhere (a worker pool) before the sequential pass.
        self.lineage_prefetch = None

    def _glob(self, pattern, recursive=False):
        if self.path_cache is not None:
            return self.path_cache.paths(pattern, recursive=recursive)
        return tuple(glob.glob(pattern, recursive=recursive))

    def desktop_metadata_paths(self, root=None):
        if root:
            return tuple(
                path for path in self._glob(
                    os.path.join(str(root), "**", "local_*.json"),
                    recursive=True,
                )
                if "skills-plugin" not in Path(path).parts
            )
        paths = []
        for data_root in self.desktop_data_roots:
            for session_dir in ("claude-code-sessions", "local-agent-mode-sessions"):
                session_root = data_root / session_dir
                paths.extend(self._glob(str(session_root / "local_*.json")))
                for branch in self._glob(str(session_root / "*")):
                    if (os.path.basename(branch) == "skills-plugin"
                            or not os.path.isdir(branch)):
                        continue
                    paths.extend(self._glob(
                        os.path.join(branch, "**", "local_*.json"),
                        recursive=True,
                    ))
        return tuple(paths)

    def _desktop_metadata(self, path):
        """Parse one metadata file, reusing the last parse while its signature holds."""
        signature = _file_signature(path)
        cached = self._desktop_metadata_cache.get(path)
        if cached is not None and cached[0] == signature:
            return cached[1]
        try:
            with open(path, encoding="utf-8") as handle:
                row = json.load(handle)
        except OSError:
            # A locked or briefly unreadable file keeps its mtime and size, so
            # caching the failure would hide the session until the file changes.
            return None
        except (ValueError, json.JSONDecodeError):
            row = None
        if isinstance(row, dict):
            # Retain only what the index reads; the rest of the file can carry
            # MCP configuration and permission state.
            row = {key: row[key] for key in _DESKTOP_METADATA_FIELDS if key in row}
        self._desktop_metadata_cache[path] = (signature, row)
        return row

    def desktop_index(self, root=None):
        result = {}
        rewound = {}
        paths = self.desktop_metadata_paths(root)
        if root is None:
            live_paths = set(paths)
            for path in tuple(self._desktop_metadata_cache):
                if path not in live_paths:
                    self._desktop_metadata_cache.pop(path, None)
        for path in paths:
            row = self._desktop_metadata(path)
            if not isinstance(row, dict) or not row.get("cliSessionId"):
                continue
            cli_id = str(row["cliSessionId"])
            title = _compact(row.get("title"), 90)
            if title.lower() in ("untitled", "untitled session"):
                title = ""
            source_kind = (
                "agent" if "{}local-agent-mode-sessions{}".format(os.sep, os.sep) in path
                else "project"
            )
            origin_cwd = row.get("originCwd") or ""
            selected = row.get("userSelectedFolders") or []
            selected_cwd = next(
                (folder for folder in selected
                 if isinstance(folder, str) and folder.strip()), "",
            ) if isinstance(selected, list) else ""
            raw_cwd = origin_cwd or selected_cwd or row.get("cwd") or ""
            no_project = bool(
                source_kind == "agent" and not origin_cwd and not selected_cwd and
                os.path.basename(raw_cwd) == "outputs"
            )
            candidate = {
                "client": "claude_desktop",
                "label": "Claude Desktop",
                "desktop_session_id": row.get("sessionId") or
                                      os.path.basename(path).rsplit(".", 1)[0],
                "cli_session_id": cli_id,
                "cwd": raw_cwd,
                "project": "No project" if no_project else self.project_resolver(raw_cwd),
                "source_kind": source_kind,
                "title": title or None,
                "model": row.get("model"),
                "metadata_path": path,
                "metadata_mtime": _mtime(path),
                "last_activity_ms": _safe_int(row.get("lastActivityAt")),
            }
            previous = result.get(cli_id)
            if not previous or (
                candidate["last_activity_ms"], candidate["metadata_mtime"]
            ) > (previous["last_activity_ms"], previous["metadata_mtime"]):
                result[cli_id] = candidate
            index_prior_branches(row, candidate, cli_id, rewound)
        add_prior_branches(result, rewound)
        return result

    def trace_cwd(self, path, max_lines=120):
        signature = _file_signature(path)
        key = (str(path), int(max_lines))
        cached = self._cwd_cache.get(key)
        if cached and cached["signature"] == signature:
            return cached["cwd"]
        cwd = ""
        try:
            with open(path, encoding="utf-8") as handle:
                for index, line in enumerate(handle):
                    if index >= max_lines:
                        break
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    candidate = row.get("cwd") if isinstance(row, dict) else None
                    if isinstance(candidate, str) and candidate.strip():
                        cwd = candidate.strip()
                        break
        except OSError:
            pass
        self._cwd_cache[key] = {"signature": signature, "cwd": cwd}
        return cwd

    def trace_activity(self, path):
        path = str(path)
        signature = _file_signature(path)
        cached = self._activity_cache.get(path)
        if cached and cached["signature"] == signature:
            return cached["activity"]
        latest = 0.0
        try:
            size = os.path.getsize(path)
            start = max(0, size - ACTIVITY_TAIL_BYTES)
            with open(path, "rb") as handle:
                handle.seek(start)
                tail = handle.read(ACTIVITY_TAIL_BYTES)
            if start:
                _partial, separator, tail = tail.partition(b"\n")
                if not separator:
                    tail = b""
            for line in tail.splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if isinstance(row, dict):
                    latest = max(latest, _timestamp(row.get("timestamp")))
        except OSError:
            latest = 0.0
        self._activity_cache[path] = {
            "signature": signature,
            "activity": latest,
        }
        return latest

    def desktop_activity(self, path, desktop):
        reported = float(desktop.get("last_activity_ms") or 0)
        if reported >= 100_000_000_000:
            reported /= 1000.0
        return max(self.trace_activity(path), reported)

    def trace_group_activity(self, paths, desktop=None):
        activity = max((self.trace_activity(path) for path in paths), default=0.0)
        if desktop:
            reported = float(desktop.get("last_activity_ms") or 0)
            if reported >= 100_000_000_000:
                reported /= 1000.0
            activity = max(activity, reported)
        return activity

    def _nested_trace_paths(self, main_path):
        main_path = str(main_path)
        nested = self._glob(
            os.path.join(
                os.path.splitext(main_path)[0], "subagents", "**", "*.jsonl",
            ),
            recursive=True,
        )
        return tuple(sorted({main_path, *(str(path) for path in nested)}))

    def _local_agent_trace_paths(self, main_path):
        main_path = Path(main_path)
        owner_root = None
        for parent in main_path.parents:
            if parent.name == ".claude":
                owner_root = parent.parent
                break
        if owner_root is None:
            return (str(main_path),)
        paths = self._glob(
            str(owner_root / ".claude" / "projects" / "**" / "*.jsonl"),
            recursive=True,
        )
        return tuple(sorted({str(path) for path in paths})) or (str(main_path),)

    @staticmethod
    def _source_revision(paths, metadata_path="", title="", excluded_paths=()):
        digest = hashlib.sha256()
        for path in sorted({str(path) for path in paths if path}):
            digest.update(path.encode("utf-8", "surrogatepass"))
            digest.update(b"\0")
            for part in _file_signature(path):
                digest.update(part.encode("ascii", "replace"))
                digest.update(b"\0")
        return SourceRevision((
            "claude-trace-group-v1",
            digest.hexdigest(),
            *_file_signature(metadata_path or ""),
            str(title or ""),
            *(_fork_lineage_revision(excluded_paths) if excluded_paths else ()),
        ))

    @staticmethod
    def _locator_paths(locator, field="paths"):
        if locator.kind not in ("claude-jsonl-group", "claude-jsonl-fork"):
            return (locator.value,) if field == "paths" else ()
        try:
            paths = json.loads(locator.value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return ()
        if locator.kind == "claude-jsonl-fork":
            paths = paths.get(field) if isinstance(paths, dict) else None
        elif field != "paths":
            return ()
        if not isinstance(paths, list):
            return ()
        return tuple(str(path) for path in paths if isinstance(path, str) and path)

    def _glob_literal_name(self, directory_pattern, name, expansions):
        """Match ``glob(directory_pattern/name)`` with one shared directory expansion.

        A literal final component makes glob test ``lexists`` in every expanded
        directory, so sharing the expansion keeps its results and order.
        """
        if glob.has_magic(name) or os.sep in name or (os.altsep and os.altsep in name):
            return self._glob(os.path.join(directory_pattern, name))
        directories = expansions.get(directory_pattern)
        if directories is None:
            # Uncached, so one shared listing is never staler than the
            # per-agent globs it replaces.
            directories = tuple(glob.glob(directory_pattern))
            expansions[directory_pattern] = directories
        return tuple(
            path for path in (
                os.path.join(directory, name) for directory in directories
            )
            if os.path.lexists(path)
        )

    def local_agent_sources(self, desktop_index):
        sources = []
        sibling_expansions = {}
        for desktop in desktop_index.values():
            if desktop.get("source_kind") != "agent":
                continue
            trace_name = "{}.jsonl".format(desktop.get("cli_session_id"))
            # A branch moved off a stale record may still keep its trace there.
            for metadata_path in (desktop.get("metadata_path") or "", *(
                (desktop["displaced_metadata_path"],)
                if desktop.get("displaced_metadata_path") else ()
            )):
                session_root = metadata_path.rsplit(".json", 1)[0]
                paths = self._glob(os.path.join(
                    session_root, ".claude", "projects", "*", trace_name,
                ))
                if not paths:
                    # Sibling sessions share one parent; expanding it per agent is
                    # quadratic in the number of local agent sessions.
                    paths = self._glob_literal_name(
                        os.path.join(
                            os.path.dirname(metadata_path), "*", ".claude",
                            "projects", "*",
                        ),
                        trace_name,
                        sibling_expansions,
                    )
                if paths:
                    break
            for path in paths:
                trace_paths = self._local_agent_trace_paths(path)
                sources.append({
                    "provider": "claude",
                    "client": "claude_desktop",
                    "label": "Claude Desktop",
                    "id": desktop.get("cli_session_id"),
                    "desktop_session_id": desktop.get("desktop_session_id"),
                    "desktop_rewound_into": desktop.get("rewound_into"),
                    "desktop_rewind_rank": desktop.get("rewind_rank"),
                    "session": os.path.basename(path),
                    "path": path,
                    "metadata_path": desktop.get("metadata_path") or metadata_path,
                    "project": desktop.get("project") or "No project",
                    "mtime": self.trace_group_activity(trace_paths, desktop),
                    "signature_mtime": max(
                        max((_mtime(item) for item in trace_paths), default=0.0),
                        float(desktop.get("metadata_mtime") or 0),
                    ),
                    "title": desktop.get("title"),
                    "model": desktop.get("model"),
                    "desktop_source_kind": "agent",
                    "_trace_paths": trace_paths,
                })
        return sources

    def _record_lineage(self, record):
        """Return a record's message IDs, their first timestamps, and row session IDs."""
        paths = _record_trace_paths(record)
        cache_key = tuple(sorted(str(path) for path in paths if path))
        signature = tuple(_file_signature(path) for path in cache_key)
        cached = self._message_id_cache.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        rows, _corrupt, _available = self.load_rows(paths)
        message_ts = {}
        for message in self.logical_messages(rows):
            if message.get("id"):
                message_ts.setdefault(str(message["id"]), float(message.get("ts") or 0))
        row_sessions = frozenset(
            str(row["sessionId"]) for row in rows
            if isinstance(row, dict) and row.get("sessionId")
        )
        # Some copies zero the usage of rows they copied (keeping or renaming
        # the row uuid); the trace that still bills a row or message is the
        # original. Keys are row uuids and assistant message IDs.
        paid, unpaid = set(), set()
        for row in rows:
            message = row.get("message") if isinstance(row, dict) else None
            if row.get("type") != "assistant" or not isinstance(message, dict):
                continue
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            billed = any(_safe_int(usage.get(key)) for key in (
                "input_tokens", "output_tokens",
                "cache_read_input_tokens", "cache_creation_input_tokens",
            ))
            keys = (paid if billed else unpaid)
            if row.get("uuid"):
                keys.add("uuid:" + str(row["uuid"]))
            if message.get("id"):
                keys.add("message:" + str(message["id"]))
        # A message billed by any of its rows here is not a zeroed copy.
        unpaid -= {key for key in paid if key.startswith("message:")}
        lineage = (
            frozenset(message_ts), row_sessions, message_ts,
            frozenset(paid), frozenset(unpaid),
        )
        self._message_id_cache[cache_key] = (signature, lineage)
        return lineage

    def _prefetch_lineage(self, records):
        """Fill missing lineage through ``lineage_prefetch``; misses fall back to the sequential pass."""
        if self.lineage_prefetch is None:
            return
        jobs, seen = [], set()
        for record in records:
            paths = _record_trace_paths(record)
            key = tuple(sorted(str(path) for path in paths if path))
            if key in seen:
                continue
            seen.add(key)
            # Taken before the parse: a trace that changes meanwhile is read again next time.
            signature = tuple(_file_signature(path) for path in key)
            cached = self._message_id_cache.get(key)
            if cached is not None and cached[0] == signature:
                continue
            jobs.append((key, signature, tuple(str(path) for path in paths)))
        if not jobs:
            return
        try:
            results = self.lineage_prefetch(jobs) or ()
        except Exception:
            return
        expected = {key: signature for key, signature, _paths in jobs}
        for key, signature, lineage in results:
            if (expected.get(key) == signature and isinstance(lineage, tuple)
                    and len(lineage) == 5):
                self._message_id_cache[key] = (signature, lineage)

    @staticmethod
    def _fork_ranks(records, forks, ids, sessions, members, first_own, exclusive,
                    paid, unpaid):
        """Order fork groups oldest first; a lower rank owns shared history.

        A pair's own evidence wins, strongest first: a copy that zeroed the
        usage of rows its partner still bills comes after that partner; a group
        whose messages are a strict subset of a partner's is its parent; a
        fork's copied rows may keep its parent's sessionId, so a group whose
        rows name a partner (and not vice versa) comes after it. Creation time,
        then the first message a group added itself, then path order
        everything else and break evidence cycles.
        """
        partners = {}
        for left, right in forks:
            partners.setdefault(left, set()).add(right)
            partners.setdefault(right, set()).add(left)
        record_ids = {
            root: {str(records[i].get("id") or "") for i in members[root]} - {""}
            for root in partners
        }

        def base_key(root):
            paths = [str(records[i].get("path") or "") for i in members[root]]
            born = []
            for path in paths:
                try:
                    born.append(float(os.stat(path).st_birthtime))
                except (OSError, AttributeError):
                    continue
            return (
                min(born) if born else float("inf"),
                first_own.get(root, float("inf")),
                min(paths),
            )

        keys = {root: base_key(root) for root in partners}
        before = {root: set() for root in partners}
        for left, right in forks:
            left_zeroed = bool(unpaid[left] & paid[right])
            right_zeroed = bool(unpaid[right] & paid[left])
            if left_zeroed != right_zeroed:
                (before[left] if left_zeroed else before[right]).add(
                    right if left_zeroed else left
                )
                continue
            if left not in exclusive and ids[left] < ids[right]:
                before[right].add(left)
                continue
            if right not in exclusive and ids[right] < ids[left]:
                before[left].add(right)
                continue
            left_named = bool(record_ids[left] & sessions[right])
            right_named = bool(record_ids[right] & sessions[left])
            if left_named and not right_named:
                before[right].add(left)
            elif right_named and not left_named:
                before[left].add(right)
        ranks = {}
        remaining = set(partners)
        while remaining:
            ready = [root for root in remaining if not (before[root] & remaining)]
            # An evidence cycle has no ready group; the oldest one breaks it.
            root = min(ready or remaining, key=keys.__getitem__)
            ranks[root] = len(ranks)
            remaining.discard(root)
        return ranks

    def _canonical_records(self, records):
        """Merge copies of one session; keep diverged forks apart.

        Records sharing a session ID, or whose message IDs are a subset of
        another's (a copy, alias, or resumed transcript), are one session.
        Records that share messages but each add their own are a fork and its
        parent: the fork skips rows copied verbatim from the parent's traces,
        so the shared history is counted once, under the parent.
        """
        records = list(records)
        # Caches hold one entry per live transcript; a size cap would thrash
        # because discovery visits every transcript in the same order.
        live_keys = {
            tuple(sorted(str(path) for path in _record_trace_paths(record) if path))
            for record in records
        }
        live_paths = {path for key in live_keys for path in key}
        for key in set(self._message_id_cache) - live_keys:
            self._message_id_cache.pop(key, None)
        for path in set(self._activity_cache) - live_paths:
            self._activity_cache.pop(path, None)
        for path in set(self._excluded_rows_cache) - live_paths:
            self._excluded_rows_cache.pop(path, None)
        prune_zeroed(live_paths)
        parents = list(range(len(records)))

        def find(index):
            while parents[index] != index:
                parents[index] = parents[parents[index]]
                index = parents[index]
            return index

        def union(left, right):
            left = find(left)
            right = find(right)
            if left != right:
                parents[right] = left

        self._prefetch_lineage(records)
        lineage = [self._record_lineage(record) for record in records]
        session_owner = {}
        message_holders = {}
        for index, record in enumerate(records):
            session_id = str(record.get("id") or "")
            if session_id:
                previous = session_owner.setdefault(session_id, index)
                union(index, previous)
            for message_id in lineage[index][0]:
                message_holders.setdefault(message_id, []).append(index)
        for index, record in enumerate(records):
            # Rewound desktop branches belong to the conversation they became.
            current = str(record.get("desktop_rewound_into") or "")
            if current in session_owner:
                union(session_owner[current], index)
        # A parent forked N times repeats one holder set per shared message.
        overlapping = {
            (left, right)
            for holders in {tuple(h) for h in message_holders.values() if len(h) > 1}
            for position, left in enumerate(holders)
            for right in holders[position + 1:]
        }

        group_ids, group_path, group_paid, group_unpaid = {}, {}, {}, {}
        for index, (message_ids, _sessions, _ts, paid, unpaid) in enumerate(lineage):
            root = find(index)
            group_ids[root] = group_ids.get(root, frozenset()) | message_ids
            group_paid[root] = group_paid.get(root, frozenset()) | paid
            group_unpaid[root] = group_unpaid.get(root, frozenset()) | unpaid
            path = str(records[index].get("path") or "")
            group_path[root] = min(group_path.get(root, path), path)

        def merge(left, right):
            union(left, right)
            root = find(left)
            other = right if root == left else left
            for table in (group_ids, group_paid, group_unpaid):
                table[root] = table[root] | table.pop(other)
            group_path[root] = min(group_path[root], group_path.pop(other))
            if other in exclusive:
                exclusive.discard(other)
                exclusive.add(root)

        # A copy merges into the session that contains it only when every
        # session containing it is one chain (copies, resumes), or when its
        # zeroed usage marks exactly one of them as its original. A parent
        # copied into two diverged forks stays its own session and owns their
        # prefix. A group holding a message no other record holds is no copy.
        exclusive = {
            find(holders[0])
            for holders in message_holders.values() if len(holders) == 1
        }

        changed = True
        while changed:
            changed = False
            neighbours = {}
            for left, right in overlapping:
                left, right = find(left), find(right)
                if left != right:
                    neighbours.setdefault(left, set()).add(right)
                    neighbours.setdefault(right, set()).add(left)
            for root in sorted(neighbours, key=group_path.__getitem__):
                if find(root) != root or root in exclusive:
                    continue
                supersets = sorted(
                    {
                        other for other in (find(item) for item in neighbours[root])
                        if other != root and group_ids[root] <= group_ids[other]
                    },
                    key=lambda other: (len(group_ids[other]), group_path[other]),
                )
                if not supersets:
                    continue
                if all(
                    group_ids[smaller] <= group_ids[larger]
                    for smaller, larger in zip(supersets, supersets[1:])
                ):
                    merge(root, supersets[0])
                    changed = True
                    continue
                originals = [
                    other for other in supersets
                    if group_unpaid[root] & group_paid[other]
                ]
                if len(originals) == 1:
                    merge(root, originals[0])
                    changed = True
        forks = {
            (min(left, right), max(left, right))
            for left, right in (
                (find(left), find(right)) for left, right in overlapping
            )
            if left != right
        }
        ids, sessions, members = {}, {}, {}
        for index, (message_ids, row_sessions, _ts, _paid, _unpaid) in enumerate(lineage):
            root = find(index)
            ids[root] = ids.get(root, frozenset()) | message_ids
            sessions[root] = sessions.get(root, frozenset()) | row_sessions
            members.setdefault(root, []).append(index)
        first_own, exclusive = {}, set()
        for message_id, holders in message_holders.items():
            roots = {find(index) for index in holders}
            if len(roots) != 1:
                continue
            root = roots.pop()
            exclusive.add(root)
            ts = min(lineage[index][2].get(message_id) or 0 for index in holders)
            if ts and ts < first_own.get(root, float("inf")):
                first_own[root] = ts
        ranks = self._fork_ranks(
            records, forks, ids, sessions, members, first_own, exclusive,
            group_paid, group_unpaid,
        )
        prefix_owners = {}
        for left, right in forks:
            owner, child = (left, right) if ranks[left] < ranks[right] else (right, left)
            prefix_owners.setdefault(child, set()).add(owner)

        groups = {}
        order = []
        for index, record in enumerate(records):
            key = find(index)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(record)

        result = []
        group_paths = {}
        for group_id in order:
            candidates = groups[group_id]

            def rank(record):
                try:
                    activity = float(record.get("mtime") or 0)
                except (TypeError, ValueError, OverflowError):
                    activity = 0.0
                try:
                    signature = float(record.get("signature_mtime") or 0)
                except (TypeError, ValueError, OverflowError):
                    signature = 0.0
                return (
                    record.get("desktop_source_kind") != "agent",
                    bool(record.get("desktop_rewound_into")),
                    -activity,
                    -signature,
                    str(record.get("path") or ""),
                )

            ranked = sorted(candidates, key=rank)
            canonical = dict(ranked[0])
            session_id = str(canonical.get("id") or "")
            key = (
                "claude:{}".format(session_id)
                if session_id
                else "claude-path:{}".format(canonical.get("path") or group_id)
            )
            for candidate in ranked[1:]:
                for field in (
                    "client", "label", "desktop_session_id", "desktop_resume_id",
                    "metadata_path",
                    "project", "title", "model",
                ):
                    if not canonical.get(field) and candidate.get(field):
                        canonical[field] = candidate[field]
            canonical["_aggregation_key"] = key
            canonical["_aggregation_canonical"] = True
            canonical["mtime"] = max(
                float(candidate.get("mtime") or 0) for candidate in candidates
            )
            canonical["signature_mtime"] = max(
                float(candidate.get("signature_mtime") or 0)
                for candidate in candidates
            )
            physical_paths = tuple(sorted({
                str(path)
                for candidate in candidates
                for path in (
                    candidate.get("_trace_paths")
                    or ((candidate.get("path"),) if candidate.get("path") else ())
                )
                if path
            }))
            canonical["_trace_paths"] = physical_paths
            canonical.update(rewind_fields(candidates, canonical.get("path")))
            if len(physical_paths) > 1:
                canonical["_duplicate_paths"] = physical_paths
            group_paths[group_id] = physical_paths
            result.append(canonical)
        owners = {owner for found in prefix_owners.values() for owner in found}
        for group_id, canonical in zip(order, result):
            excluded = sorted({
                path
                for owner in prefix_owners.get(group_id, ())
                for path in group_paths[owner]
            } - set(group_paths[group_id]))
            if excluded:
                canonical["_excluded_trace_paths"] = tuple(excluded)
            main_paths = sorted({
                str(record.get("path") or "") for record in groups[group_id]
            })
            if excluded or len(main_paths) > 1 or group_id in owners:
                # Work labels are stored by turn ordinal; any change in which
                # transcripts make up this session must start a fresh identity.
                digest = hashlib.sha256()
                for part in (*main_paths, "\0owner" if group_id in owners else "",
                             "\0exclude", *excluded):
                    digest.update(part.encode("utf-8", "surrogatepass"))
                    digest.update(b"\0")
                canonical["_work_lineage"] = "lineage-" + digest.hexdigest()[:24]
            if excluded or len(group_paths[group_id]) > 1:
                canonical["lineage_revision"] = _group_lineage_revision(
                    group_paths[group_id], excluded,
                )
            if canonical.get("_work_lineage"):
                # The cached summary row carries the Work identity, so a parent
                # that just gained a fork must be summarized again.
                canonical["lineage_revision"] = (
                    *(canonical.get("lineage_revision") or ()),
                    "claude-work-v1", canonical["_work_lineage"],
                )
        return tuple(result)

    def _legacy_records(self):
        records = []
        desktop_index = self.desktop_index()
        known_paths = set()
        for path in self._glob(str(self.projects_root / "*" / "*.jsonl")):
            session_id = os.path.basename(path).rsplit(".", 1)[0]
            project_raw = os.path.basename(os.path.dirname(path))
            desktop = desktop_index.get(session_id) or {}
            trace_cwd = self.trace_cwd(path)
            client = desktop.get("client") or "claude_code"
            project = (
                desktop.get("project") or self.project_resolver(trace_cwd) or
                self.project_decoder(project_raw)
            )
            trace_paths = self._nested_trace_paths(path)
            records.append({
                "provider": "claude",
                "client": client,
                "label": desktop.get("label") or "Claude Code",
                "id": session_id,
                "desktop_session_id": desktop.get("desktop_session_id"),
                "desktop_rewound_into": desktop.get("rewound_into"),
                "desktop_rewind_rank": desktop.get("rewind_rank"),
                "desktop_resume_id": (
                    session_id if DESKTOP_RESUME_ID_RE.fullmatch(session_id) else None
                ),
                "session": os.path.basename(path),
                "path": path,
                "metadata_path": desktop.get("metadata_path"),
                "project": project,
                "mtime": (
                    self.trace_group_activity(trace_paths, desktop)
                    if client == "claude_desktop" else max(
                        (_mtime(item) for item in trace_paths), default=0.0,
                    )
                ),
                "signature_mtime": max(
                    max((_mtime(item) for item in trace_paths), default=0.0),
                    float(desktop.get("metadata_mtime") or 0),
                ),
                "title": desktop.get("title"),
                "model": desktop.get("model"),
                "_trace_paths": trace_paths,
            })
            known_paths.add(path)
        for source in self.local_agent_sources(desktop_index):
            if source["path"] not in known_paths:
                records.append(source)
                known_paths.add(source["path"])
        return self._canonical_records(records)

    def discover(self, context):
        del context
        sources = []
        for record in self._legacy_records():
            trace_paths = tuple(record.get("_trace_paths") or (record["path"],))
            excluded = tuple(record.get("_excluded_trace_paths") or ())
            branches = tuple(record.get("_branch_paths") or ())
            if branches:
                locator = SourceLocator(
                    "claude-jsonl-fork",
                    json.dumps(
                        {"paths": trace_paths, "exclude": excluded,
                         "branches": branches},
                        separators=(",", ":"),
                    ),
                )
            elif excluded:
                locator = SourceLocator(
                    "claude-jsonl-fork",
                    json.dumps(
                        {"paths": trace_paths, "exclude": excluded},
                        separators=(",", ":"),
                    ),
                )
            elif len(trace_paths) > 1:
                locator = SourceLocator(
                    "claude-jsonl-group",
                    json.dumps(trace_paths, separators=(",", ":")),
                )
            else:
                locator = SourceLocator("jsonl", trace_paths[0])
            sources.append(SessionSource(
                runtime_id="claude",
                client_id=record["client"],
                session_id=record["id"],
                display_label=record["label"],
                project=record["project"],
                locator=locator,
                activity_mtime=record["mtime"],
                revision=self._source_revision(
                    trace_paths,
                    record.get("metadata_path") or "",
                    record.get("title") or "",
                    excluded,
                ),
                model_ref=(
                    ModelRef("anthropic", record["model"])
                    if record.get("model") else None
                ),
                account_provider_id="anthropic",
            ))
        return tuple(sources)

    def discover_legacy(self, context):
        del context
        return self._legacy_records()

    def current_revision(self, source):
        paths = (
            self._locator_paths(source.locator)
            if isinstance(source, SessionSource)
            else tuple(source.get("_trace_paths") or (source.get("path", ""),))
        )
        session_id = source.session_id if isinstance(source, SessionSource) else source.get("id", "")
        desktop = self.desktop_index().get(str(session_id)) or {}
        title = desktop.get("title") or (
            "" if isinstance(source, SessionSource) else source.get("title") or ""
        )
        metadata_path = desktop.get("metadata_path") or (
            "" if isinstance(source, SessionSource) else source.get("metadata_path") or ""
        )
        excluded = (
            self._locator_paths(source.locator, "exclude")
            if isinstance(source, SessionSource)
            else tuple(source.get("_excluded_trace_paths") or ())
        )
        return self._source_revision(paths, metadata_path, title, excluded)

    @staticmethod
    def _ordered_trace_paths(paths, main_path=""):
        main_path = str(main_path or "")

        def rank(path):
            path = str(path)
            depth = sum(1 for part in Path(path).parts if part == "subagents")
            return (0 if path == main_path else 1, depth, path)

        return tuple(sorted({str(path) for path in paths if path}, key=rank))

    @staticmethod
    def _row_digest(line):
        return hashlib.sha256(
            line.rstrip("\r\n").encode("utf-8", "surrogatepass")
        ).digest()

    def _excluded_rows(self, paths):
        """Row UUIDs, assistant message IDs, and exact digests of UUID-less rows in ``paths``."""
        uuids, messages, digests = set(), set(), set()
        for item in paths:
            signature = _file_signature(item)
            cached = self._excluded_rows_cache.get(item)
            if cached is None or cached[0] != signature:
                file_uuids, file_messages, file_digests = set(), set(), set()
                complete = True
                try:
                    with open(item, encoding="utf-8") as handle:
                        for line in handle:
                            if not line.strip():
                                continue
                            try:
                                row = json.loads(line)
                            except (TypeError, ValueError, json.JSONDecodeError):
                                row = None
                            uuid = row.get("uuid") if isinstance(row, dict) else None
                            if uuid:
                                file_uuids.add(str(uuid))
                            else:
                                file_digests.add(self._row_digest(line))
                            message_id = _assistant_message_id(row)
                            if message_id:
                                file_messages.add(message_id)
                except (OSError, UnicodeDecodeError):
                    complete = False
                cached = (
                    signature, frozenset(file_uuids), frozenset(file_digests),
                    frozenset(file_messages),
                )
                if complete:
                    self._excluded_rows_cache[item] = cached
            uuids.update(cached[1])
            digests.update(cached[2])
            messages.update(cached[3])
        return uuids, messages, digests

    def load_owned_rows(self, path, main_path="", excluded_paths=(), branches=()):
        """Load exact-deduplicated rows while retaining private trace ownership.

        Rows copied from ``excluded_paths`` (a fork parent's traces) are
        skipped, so history copied into a fork is not counted twice. Copies
        keep each row's ``uuid`` but may rewrite ``sessionId``. ``branches``
        lists a rewound desktop conversation's main traces oldest first; see
        ``claude_rewind``.
        """
        paths = (
            tuple(path)
            if isinstance(path, (tuple, list))
            else (path,)
        )
        if branches:
            paths = branch_ordered_paths(paths, branches, self._ordered_trace_paths)
        else:
            paths = self._ordered_trace_paths(paths, main_path=main_path)
        rows = []
        corrupt = 0
        available = False
        excluded_uuids, excluded_messages, seen_rows = self._excluded_rows(
            str(item) for item in (excluded_paths or ()) if item
        )
        carried = {}
        for item in paths:
            copied = later_copies(item, branches, self._excluded_rows) if branches else ()
            try:
                with open(item, encoding="utf-8") as handle:
                    available = True
                    for line in handle:
                        if not line.strip():
                            continue
                        row_digest = self._row_digest(line)
                        if row_digest in seen_rows:
                            continue
                        try:
                            row = json.loads(line)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            seen_rows.add(row_digest)
                            corrupt += 1
                            continue
                        if isinstance(row, dict) and (copied or carried) and copied_later(
                            row, _assistant_message_id(row), copied, carried,
                        ):
                            continue
                        seen_rows.add(row_digest)
                        if (excluded_uuids or excluded_messages) and isinstance(row, dict) and (
                            str(row.get("uuid") or "") in excluded_uuids
                            or _assistant_message_id(row) in excluded_messages
                        ):
                            continue
                        if isinstance(row, dict):
                            rows.append((row, str(item)))
                        else:
                            corrupt += 1
            except OSError:
                if len(paths) == 1:
                    return (), 0, False
                else:
                    continue
        return tuple(rows), corrupt, available

    def load_rows(self, path, excluded_paths=(), branches=()):
        rows, corrupt, available = self.load_owned_rows(
            path, excluded_paths=excluded_paths, branches=branches,
        )
        return tuple(row for row, _owner in rows), corrupt, available

    @staticmethod
    def _logical_messages(rows, timestamp_parser, include_owner):
        by_id = {}
        order = []
        block_keys = {}
        for entry in rows:
            if (
                isinstance(entry, tuple) and len(entry) == 2
                and isinstance(entry[0], dict)
            ):
                row, owner = entry
            else:
                row, owner = entry, None
            if not isinstance(row, dict):
                continue
            if (
                row.get("type") == "assistant"
                and isinstance(row.get("message"), dict)
                and _zero_usage_synthetic_marker(
                    row["message"].get("model"),
                    row["message"].get("usage"),
                )
            ):
                continue
            if row.get("type") != "assistant":
                continue
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            message_id = message.get("id") or row.get("uuid")
            logical_key = (
                message_id
                if message_id is not None
                else ("idless-row", len(order))
            )
            logical = by_id.get(logical_key)
            if logical is None:
                logical = {
                    "id": message_id,
                    "model": message.get("model") or "unknown-model",
                    "usage": message.get("usage") or {},
                    "stop_reason": message.get("stop_reason"),
                    "ts": timestamp_parser(row.get("timestamp")) or 0,
                    "last_ts": timestamp_parser(row.get("timestamp")) or 0,
                    "side": bool(row.get("isSidechain")),
                    # Claude Code records a turn's reasoning effort as perTurnEffort (older builds: effort)
                    # when the app offers the setting; unset stays unknown.
                    "effort": _turn_effort(row.get("perTurnEffort") or row.get("effort")),
                    "content": [],
                    "_owner_path": owner,
                }
                by_id[logical_key] = logical
                order.append(logical_key)
            content = message.get("content")
            if isinstance(content, list):
                # Merged transcript copies repeat the same blocks under one message id.
                seen = block_keys.setdefault(logical_key, set())
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    key = _content_block_key(block)
                    if key in seen:
                        continue
                    seen.add(key)
                    logical["content"].append(block)
            usage = message.get("usage") or {}
            output_tokens = _safe_int(usage.get("output_tokens"))
            current_output_tokens = _safe_int(
                logical["usage"].get("output_tokens")
            )
            if output_tokens > current_output_tokens:
                logical["usage"] = usage or logical["usage"]
            elif output_tokens == current_output_tokens and usage:
                logical["usage"] = {**logical["usage"], **usage}
            if message.get("stop_reason"):
                logical["stop_reason"] = message["stop_reason"]
            logical["last_ts"] = max(
                float(logical.get("last_ts") or 0),
                timestamp_parser(row.get("timestamp")) or 0,
            )
        messages = tuple(by_id[logical_key] for logical_key in order)
        if include_owner:
            return messages
        return tuple({
            key: value for key, value in message.items()
            if key != "_owner_path"
        } for message in messages)

    def logical_messages(self, rows, timestamp_parser=None):
        timestamp_parser = timestamp_parser or _timestamp
        return self._logical_messages(rows, timestamp_parser, False)

    def owned_logical_messages(self, rows, timestamp_parser=None):
        timestamp_parser = timestamp_parser or _timestamp
        return self._logical_messages(rows, timestamp_parser, True)

    @staticmethod
    def _component_parent_path(path, known_paths):
        path = Path(path)
        if path.parent.name != "subagents":
            return None
        candidate = str(path.parent.parent) + ".jsonl"
        return candidate if candidate in known_paths else None

    def _component_layout(self, source, owned_messages):
        """Return private path relationships and their canonical messages."""
        main_path = str(source.get("path") or "")
        paths = self._ordered_trace_paths(
            source.get("_trace_paths") or (main_path,), main_path=main_path,
        )
        known_paths = set(paths)
        # Earlier rewound branches are the same main thread as the current one.
        main_paths = {main_path, *(source.get("_branch_paths") or ())}
        resolved = {main_path: (None, 0)}
        pending = [path for path in paths if path not in main_paths]
        while pending:
            progressed = False
            for path in tuple(pending):
                parent = self._component_parent_path(path, known_paths)
                parent = main_path if parent in main_paths else parent
                if parent not in resolved:
                    continue
                resolved[path] = (parent, resolved[parent][1] + 1)
                pending.remove(path)
                progressed = True
            if not progressed:
                break

        messages_by_path = defaultdict(list)
        for message in owned_messages:
            owner = str(message.get("_owner_path") or "")
            messages_by_path[owner if owner in resolved else main_path].append(message)
        required = {main_path}
        for path in messages_by_path:
            current = path
            while current in resolved and current not in required:
                required.add(current)
                current = resolved[current][0]

        def agent_id(path):
            if path == main_path:
                return str(source.get("id") or "")
            return claude_child_agent_id(source.get("id"), path)

        layout = []
        for path in sorted(required, key=lambda item: (resolved[item][1], item)):
            parent_path, depth = resolved[path]
            layout.append({
                "id": agent_id(path),
                "parent_id": agent_id(parent_path) if parent_path else None,
                "depth": depth,
                "path": path,
                "messages": tuple(messages_by_path.get(path) or ()),
            })
        return tuple(layout)

    def _legacy_agent_records(
        self, source, owned_messages, owned_rows, summary, compat,
        billing_channel="unknown",
    ):
        add_model_summary = compat["add_model_summary"]
        claude_billing_supported = compat["claude_billing_supported"]
        cost_of = compat["cost_of"]
        price_for = compat["price_for"]
        usage_tokens = compat["usage_tokens"]
        claude_wait_samples = compat["claude_wait_samples"]
        rows_by_path = defaultdict(list)
        main_path = str(source.get("path") or "")
        main_paths = set(source.get("_branch_paths") or ())
        for row, owner_path in owned_rows:
            owner_path = str(owner_path or main_path)
            rows_by_path[main_path if owner_path in main_paths else owner_path].append(row)
        records = []
        for component in self._component_layout(source, owned_messages):
            messages = component["messages"]
            meta = (
                _subagent_meta(component["path"]) if component["depth"] else {}
            )
            work_samples = claude_wait_samples(
                tuple(rows_by_path.get(component["path"]) or ()),
            )
            component_cost = 0.0
            component_tokens = 0
            component_input = 0
            component_output = 0
            component_model_stats = {}
            input_complete = True
            output_complete = True
            price_complete = True
            first_ts = last_ts = None
            model = source.get("model") or "unknown-model"
            # Models this agent's own turns reported, first-seen order; a child
            # never inherits the parent's model for display.
            own_models = []
            own_latest = None
            for message in messages:
                usage = _with_thinking_observation(
                    _normalized_usage(message.get("usage")),
                    message.get("content"),
                )
                if not usage:
                    continue
                input_complete = input_complete and usage["input_available"]
                output_complete = output_complete and usage["output_available"]
                model = message.get("model") or model
                own_model = str(message.get("model") or "")
                if own_model and own_model != "<synthetic>":
                    own_latest = own_model
                    if own_model not in own_models:
                        own_models.append(own_model)
                _, missing = price_for(model, "claude", at=message.get("ts"))
                priced = (
                    not missing
                    and usage["input_available"]
                    and usage["output_available"]
                    and usage["billing_available"]
                    and claude_billing_supported(
                        usage, model, at=message.get("ts"),
                    )
                )
                price_complete = price_complete and _cost_coverage_complete(
                    usage, priced,
                )
                cost = sum(
                    cost_of(
                        usage, model, "claude", at=message.get("ts"),
                        channel=billing_channel,
                    ).values()
                ) if priced else 0.0
                component_cost += cost
                component_tokens += usage_tokens(usage)
                input_count, output_count = add_model_summary(
                    component_model_stats, model, usage, cost,
                    cost_available=priced,
                )
                component_input += input_count
                component_output += output_count
                timestamp = float(message.get("ts") or 0)
                if timestamp:
                    first_ts = (
                        timestamp if first_ts is None else min(first_ts, timestamp)
                    )
                message_last = float(message.get("last_ts") or timestamp or 0)
                if message_last:
                    last_ts = (
                        message_last if last_ts is None else max(last_ts, message_last)
                    )

            cache_read = sum(
                int(item.get("cache_read_tokens") or 0)
                for item in component_model_stats.values()
            )
            cache_write = sum(
                int(item.get("cache_write_tokens") or 0)
                for item in component_model_stats.values()
            )
            reasoning = sum(
                int(item.get("reasoning_tokens") or 0)
                for item in component_model_stats.values()
            )
            terminal = bool(
                messages and messages[-1].get("stop_reason") == "end_turn"
            )
            last_activity = last_ts or (
                float(source.get("mtime") or 0) if component["depth"] == 0 else None
            )
            activity_state = (
                "complete" if terminal
                else "working" if last_activity and time.time() - last_activity <= 90
                else "incomplete"
            )
            has_component_evidence = bool(messages)
            tokens_available = (
                input_complete and output_complete
                if has_component_evidence else True
            )
            cost_available = price_complete if has_component_evidence else True
            tool_calls = sum(
                1 for message in messages
                for block in message.get("content") or ()
                if isinstance(block, dict)
                and block.get("type") in ("tool_use", "server_tool_use")
            )
            records.append({
                "id": component["id"],
                "parent_id": component["parent_id"],
                "session_id": (
                    source.get("id") if component["depth"] == 0 else None
                ),
                "runtime": "claude",
                "client": source.get("label") or "Claude",
                "kind": "root" if component["depth"] == 0 else "spawned",
                "depth": component["depth"],
                "label": "",
                "role": meta.get("role") or None,
                "effort": _dominant_effort(messages) or meta.get("effort") or None,
                "launch": meta.get("launch"),
                "model": (
                    model if component["depth"] == 0
                    else own_latest
                ),
                "models": own_models[:4],
                "started_at": first_ts,
                "ended_at": last_ts if terminal else None,
                "last_activity_at": last_activity,
                "activity_state": activity_state,
                "input_tokens": component_input,
                "output_tokens": component_output,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
                "reasoning_tokens": reasoning,
                "tokens": component_tokens,
                "tokens_available": tokens_available,
                "cost": component_cost,
                "cost_available": cost_available,
                "executions": len(messages),
                "attempts": len(messages),
                "retries": 0,
                "failed_attempts": 0,
                "tool_calls": tool_calls,
                "work_time_s": (
                    sum(
                        float(sample.get("duration_s") or 0)
                        for sample in work_samples
                    ) if work_samples else None
                ),
            })

        reconciled = (
            sum(record["tokens"] for record in records)
            == int(summary.get("tokens") or 0)
            and sum(record["input_tokens"] for record in records)
            == int(summary.get("input_tokens") or 0)
            and sum(record["output_tokens"] for record in records)
            == int(summary.get("output_tokens") or 0)
            and math.isclose(
                sum(record["cost"] for record in records),
                float(summary.get("cost") or 0),
                rel_tol=1e-12,
                abs_tol=1e-12,
            )
        )
        return tuple(records) if reconciled else ()

    @staticmethod
    def _evidence(value, available):
        return (EvidenceValue(value, EvidenceBasis.MEASURED)
                if available else EvidenceValue.unavailable())

    def load(self, source, detail):
        if isinstance(source, dict):
            return self.recompute_legacy(source)
        if not isinstance(source, SessionSource):
            raise TypeError("native load requires SessionSource")
        if source.runtime_id != "claude":
            raise ValueError("source belongs to another runtime")
        rows, corrupt, available = self.load_rows(
            self._locator_paths(source.locator),
            excluded_paths=self._locator_paths(source.locator, "exclude"),
            branches=self._locator_paths(source.locator, "branches"),
        )
        if not available:
            return self._empty(source, detail, ("source_unavailable",))
        rows = _without_zero_usage_synthetic_markers(rows)
        messages = self.logical_messages(rows)
        usage_seen = False
        input_complete = True
        output_complete = True
        counts = {
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
            "cache_write_5m": 0, "cache_write_1h": 0,
            "cache_write_unspecified": 0,
        }
        duration_available = True
        turns = []
        tools = []
        for message in messages:
            raw_usage = message.get("usage") or {}
            if raw_usage:
                usage_seen = True
                usage = _normalized_usage(raw_usage)
                input_complete = input_complete and usage["input_available"]
                output_complete = output_complete and usage["output_available"]
                duration_available = (
                    duration_available and usage["cache_duration_available"]
                )
                counts["input"] += usage["input_tokens"]
                counts["output"] += usage["output_tokens"]
                counts["cache_read"] += usage["cache_read_input_tokens"]
                counts["cache_write"] += usage["cache_creation_input_tokens"]
                counts["cache_write_5m"] += usage["cache_creation_5m_input_tokens"]
                counts["cache_write_1h"] += usage["cache_creation_1h_input_tokens"]
                counts["cache_write_unspecified"] += usage[
                    "cache_creation_unspecified_input_tokens"
                ]
                if len(turns) < self.max_detail_turns:
                    turns.append(TurnSummary(
                        len(turns) + 1,
                        _datetime(message.get("ts")),
                        _datetime(message.get("last_ts")),
                        self._evidence(
                            usage["output_tokens"], usage["output_available"]
                        ),
                    ))
            for block in message.get("content") or ():
                if (block.get("type") == "tool_use" and block.get("name") and
                        len(tools) < self.max_tool_events):
                    tools.append(ToolEvent(str(block["name"]), "tool"))
        durations = []
        for row in rows:
            if row.get("type") != "system" or row.get("subtype") != "turn_duration":
                continue
            value = row.get("durationMs")
            if not isinstance(value, bool) and isinstance(value, (int, float)):
                value = float(value)
                if math.isfinite(value) and value >= 0:
                    durations.append(value / 1000.0)
        timestamps = [_timestamp(row.get("timestamp")) for row in rows]
        timestamps = [value for value in timestamps if value]
        warning_codes = []
        if corrupt:
            warning_codes.append("corrupt_rows")
        input_available = usage_seen and input_complete
        output_available = usage_seen and output_complete
        if not input_available or not output_available:
            warning_codes.append("usage_unavailable")
        if len(turns) >= self.max_detail_turns or len(tools) >= self.max_tool_events:
            warning_codes.append("history_truncated")
        messages_by_code = {
            "corrupt_rows": "Malformed Claude rows were ignored.",
            "usage_unavailable": "Claude token evidence was unavailable.",
            "history_truncated": "Detailed Claude history was bounded.",
        }
        return NormalizedSession(
            source=source,
            started_at=_datetime(min(timestamps)) if timestamps else None,
            ended_at=_datetime(max(timestamps)) if timestamps else None,
            usage=UsageEvidence(
                self._evidence(counts["input"], input_available),
                self._evidence(counts["output"], output_available),
                self._evidence(counts["cache_read"], input_available),
                self._evidence(counts["cache_write"], input_available),
                EvidenceValue.unavailable(),
                cache_write_5m_tokens=self._evidence(
                    counts["cache_write_5m"], input_available and duration_available,
                ),
                cache_write_1h_tokens=self._evidence(
                    counts["cache_write_1h"], input_available and duration_available,
                ),
                cache_write_unspecified_tokens=self._evidence(
                    counts["cache_write_unspecified"],
                    input_available and duration_available,
                ),
            ),
            timing=TimingEvidence(
                self._evidence(sum(durations), bool(durations)),
                self._evidence(sum(durations), bool(durations)),
                EvidenceValue.unavailable(),
            ),
            tools=tuple(tools),
            turns=tuple(turns) if detail is DetailLevel.FULL else (),
            pricing_basis=None,
            capabilities=self.descriptor.capabilities,
            warnings=tuple(
                ParseWarning(code, messages_by_code[code]) for code in warning_codes
            ),
            detail=detail,
        )

    def _empty(self, source, detail, warning_codes):
        return NormalizedSession(
            source, None, None, UsageEvidence.unavailable(), TimingEvidence.unavailable(),
            (), (), None, self.descriptor.capabilities,
            tuple(ParseWarning(code, "Claude evidence was unavailable.")
                  for code in warning_codes), detail,
        )

    def _require_compatibility(self):
        if not self.compatibility:
            raise RuntimeError("legacy compatibility projection is unavailable")
        return self.compatibility

    def recompute_legacy(self, source):
        compat = self._require_compatibility()
        CHARS_PER_TOKEN = compat["chars_per_token"]
        analysis_block = compat["analysis_block"]
        build_insights = compat["build_insights"]
        build_state = compat["build_state"]
        claude_performance_samples = compat["claude_performance_samples"]
        claude_tool_results = compat["claude_tool_results"]
        claude_user_events = compat["claude_user_events"]
        claude_wait_samples = compat["claude_wait_samples"]
        cost_of = compat["cost_of"]
        claude_billing_supported = compat["claude_billing_supported"]
        execution_timing = compat["execution_timing"]
        metric_availability = compat["metric_availability"]
        parse_iso = compat["parse_iso"]
        performance_summary = compat["performance_summary"]
        price_for = compat["price_for"]
        skill_names_from_value = compat["skill_names_from_value"]
        tool_identity = compat["tool_identity"]
        tool_summary = compat["tool_summary"]
        trace_event = compat["trace_event"]
        usage_tokens = compat["usage_tokens"]
        user_prompt_preview = compat["user_prompt_preview"]
        paths = source.get("_trace_paths") or (source["path"],)
        owned_rows, _corrupt, _available = self.load_owned_rows(
            paths, excluded_paths=source.get("_excluded_trace_paths") or (),
            branches=source.get("_branch_paths") or (),
        )
        objs = tuple(row for row, _owner in owned_rows)
        if not objs:
            return None
        objs = _without_zero_usage_synthetic_markers(objs)
        billing_channel = _billing_channel(compat, source, objs)
        main_path = str(source.get("path") or "")
        source = dict(source)
        source["discount_channel"] = billing_channel
        main_paths = {main_path, *(source.get("_branch_paths") or ())}
        source["_loaded_skills"], source["_loaded_mcp_servers"] = _loaded_capabilities(
            row for row, owner in owned_rows if not main_path or owner in main_paths
        )
    
        msgs = self.logical_messages(objs, timestamp_parser=parse_iso)
        user_events = claude_user_events(objs)
        user_event_idx = 0
        pending_user_texts = []
        result_chars, result_ts, result_errors = claude_tool_results(objs)
        tool_name_by_id = {}
        for rec in msgs:
            for block in rec["content"]:
                if block.get("type") == "tool_use":
                    tool_name_by_id[block.get("id")] = block.get("name") or "?"
    
        tot = {
            "input": 0, "cache_write": 0, "cache_read": 0, "output": 0,
            "cache_write_5m": 0, "cache_write_1h": 0,
            "cache_write_unspecified": 0,
        }
        cost = {
            "input": 0.0, "cache_write": 0.0, "cache_read": 0.0,
            "output": 0.0, "server_tools": 0.0,
        }
        first_ts = last_ts = None
        biggest = None
        series, executions, trace = [], [], []
        think_turns = think_out = routine_out = think_cost = 0
        completed = 0
        model_tok, model_cost = defaultdict(int), defaultdict(float)
        side_cost = side_turns = 0
        approx_cost = False
        price_complete = True
        input_complete = True
        output_complete = True
    
        for rec in msgs:
            usage = _with_thinking_observation(
                _normalized_usage(rec["usage"]), rec["content"]
            )
            if not usage:
                continue
            input_complete = input_complete and usage["input_available"]
            output_complete = output_complete and usage["output_available"]
            idx = len(series) + 1
            model = rec["model"]
            ts = rec["ts"]
            if ts:
                first_ts = ts if first_ts is None else min(first_ts, ts)
                last_ts = ts if last_ts is None else max(last_ts, ts)
                while user_event_idx < len(user_events) and user_events[user_event_idx]["ts"] <= ts:
                    pending_user_texts.append(user_events[user_event_idx]["text"])
                    user_event_idx += 1
            user_input = user_prompt_preview(pending_user_texts)
            pending_user_texts = []
    
            _, approx = price_for(model, "claude", at=ts)
            cost_available = (
                not approx
                and usage["input_available"]
                and usage["output_available"]
                and usage["billing_available"]
                and claude_billing_supported(usage, model, at=ts)
            )
            coverage_complete = _cost_coverage_complete(usage, cost_available)
            c = cost_of(usage, model, "claude", at=ts, channel=billing_channel) if cost_available else {
                "input": 0.0, "cache_write": 0.0,
                "cache_read": 0.0, "output": 0.0, "server_tools": 0.0,
            }
            approx_cost = approx_cost or not coverage_complete
            price_complete = price_complete and coverage_complete
            tc = sum(c.values())
            for key in cost:
                cost[key] += c[key]
    
            in_tok = (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
                      + usage.get("cache_creation_input_tokens", 0))
            out_tok = usage.get("output_tokens", 0)
            total = usage_tokens(usage)
            tot["input"] += usage.get("input_tokens", 0)
            tot["cache_write"] += usage.get("cache_creation_input_tokens", 0)
            tot["cache_write_5m"] += usage.get(
                "cache_creation_5m_input_tokens", 0
            )
            tot["cache_write_1h"] += usage.get(
                "cache_creation_1h_input_tokens", 0
            )
            tot["cache_write_unspecified"] += usage.get(
                "cache_creation_unspecified_input_tokens", 0
            )
            tot["cache_read"] += usage.get("cache_read_input_tokens", 0)
            tot["output"] += out_tok
            model_tok[model] += total
            model_cost[model] += tc

            has_think = _has_thinking_block(rec["content"])
            reasoning_available = (
                usage.get("reasoning_available") is True
                and usage.get("output_available") is True
            )
            reasoning_tokens = (
                int(usage.get("reasoning_output_tokens") or 0)
                if reasoning_available else 0
            )
            tool_blocks = [b for b in rec["content"] if b.get("type") == "tool_use"]
            tools = []
            for block in tool_blocks:
                ident = tool_identity(block.get("name") or "?")
                tid = block.get("id")
                out_chars = result_chars.get(tid, 0)
                tool = {
                    **ident,
                    "id": tid,
                    "call_id": tid,
                    "args_chars": len(json.dumps(block.get("input", ""))),
                    "output_chars": out_chars,
                    "output_tokens": out_chars // CHARS_PER_TOKEN,
                    "error": bool(result_errors.get(tid)),
                    "skills": skill_names_from_value(block.get("input"), block.get("name")),
                }
                tools.append(tool)
    
            if reasoning_available:
                think_turns += 1
                think_out += reasoning_tokens
                reasoning_cost = (
                    c["output"] * reasoning_tokens / out_tok if out_tok else 0.0
                )
                think_cost += reasoning_cost
                trace.append(trace_event(ts, "reasoning", "Reasoning", f"thinking turn #{idx}", idx,
                                         tokens=reasoning_tokens, cost=reasoning_cost,
                                         severity="reasoning", model=model,
                                         output_tokens=reasoning_tokens,
                                         native_type="assistant",
                                         native_subtype="reasoning"))
            routine_out += max(0, out_tok - reasoning_tokens)
            if rec["stop_reason"] == "end_turn":
                completed += 1
            if rec["side"]:
                side_cost += tc
                side_turns += 1
                trace.append(trace_event(ts, "coordination", "Subagent turn", f"execution #{idx}", idx,
                                         tokens=out_tok, cost=tc, severity="coordination",
                                         model=model, output_tokens=out_tok,
                                         native_type="assistant",
                                         native_subtype="agent_message"))
    
            cache_tokens = usage.get("cache_read_input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
            fresh_input_tokens = usage.get("input_tokens", 0)
            cache_read_tokens = usage.get("cache_read_input_tokens", 0)
            cache_write_tokens = usage.get("cache_creation_input_tokens", 0)
            trace.append(trace_event(
                ts, "message", "Assistant turn",
                f"{out_tok:,} out / {in_tok:,} in",
                idx, tokens=total, cost=tc, severity="usage",
                model=model, input_tokens=in_tok, output_tokens=out_tok,
                cache_tokens=cache_tokens, context_tokens=in_tok,
                fresh_input_tokens=fresh_input_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                tool_count=len(tools), reasoning_tokens=reasoning_tokens,
                native_type="assistant", native_subtype="agent_message",
            ))
            for tool in tools:
                trace.append(trace_event(ts, "tool_call", tool["display"], tool["namespace"], idx,
                                         tool=tool["name"], severity="tool",
                                         model=model, args_chars=tool["args_chars"],
                                         native_type="assistant",
                                         native_subtype="tool_call"))
                if tool["output_tokens"]:
                    trace.append(trace_event(result_ts.get(tool["id"]) or ts, "tool_result", tool["display"],
                                             f"~{tool['output_tokens']:,} returned tokens", idx,
                                             tool=tool["name"], tokens=tool["output_tokens"],
                                             severity="warn" if tool.get("error") else "retrieval",
                                             model=model, output_chars=tool["output_chars"],
                                             retrieval_tokens=tool["output_tokens"], error=tool.get("error"),
                                             native_type="user",
                                             native_subtype="tool_result"))
    
            context_window = CLAUDE_CONTEXT_WINDOWS.get(str(model or "").lower())
            context_pct = (in_tok / context_window) if context_window else None
            series.append({
                "i": idx,
                "in": in_tok,
                "context_pct": context_pct,
                "out": out_tok,
                "cost": round(tc, 4),
                "fresh_input": fresh_input_tokens,
                "cache": cache_tokens,
                "cache_read": cache_read_tokens,
                "cache_write": cache_write_tokens,
                "cache_write_5m": usage.get(
                    "cache_creation_5m_input_tokens", 0
                ),
                "cache_write_1h": usage.get(
                    "cache_creation_1h_input_tokens", 0
                ),
                "cache_write_unspecified": usage.get(
                    "cache_creation_unspecified_input_tokens", 0
                ),
                "think": has_think,
                "tools": len(tools),
                "side": rec["side"],
                "reasoning": reasoning_tokens,
                "user_message": user_input,
                "user_input": user_input,
            })
            executions.append({
                "id": rec["id"],
                "idx": idx,
                "ts": ts or 0,
                "time": time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "",
                "model": model,
                "tokens": {"input": in_tok, "output": out_tok, "reasoning": reasoning_tokens,
                           "retrieval": sum(t["output_tokens"] for t in tools), "fresh_input": fresh_input_tokens,
                           "cache": cache_tokens, "cache_read": cache_read_tokens, "cache_write": cache_write_tokens,
                           "cache_write_5m": usage.get(
                               "cache_creation_5m_input_tokens", 0
                           ),
                           "cache_write_1h": usage.get(
                               "cache_creation_1h_input_tokens", 0
                           ),
                           "cache_write_unspecified": usage.get(
                               "cache_creation_unspecified_input_tokens", 0
                           ),
                           "total": total},
                "cost": round(tc, 6),
                "discount_usd": round(float(getattr(c, "discount_usd", 0.0)), 6),
                "pricing_channel": billing_channel,
                "cost_breakdown": {k: round(v, 6) for k, v in c.items()},
                "tools": tools,
                "tool_count": len(tools),
                "reasoning_tokens": reasoning_tokens,
                "context_tokens": in_tok,
                "context_window": context_window,
                "context_pct": context_pct,
                "duration_ms": None,
                "summary": f"Turn {idx}: {out_tok:,} out / {in_tok:,} in",
                "user_message": user_input,
                "user_input": user_input,
            })
            if biggest is None or tc > biggest["cost"]:
                biggest = {"cost": tc, "idx": idx}
    
        tool_data = tool_summary(executions)
        retrieval_tokens = tool_data["total_output_tokens"]
        total_tokens = sum(
            tot[key] for key in ("input", "cache_write", "cache_read", "output")
        )
        total_cost = sum(cost.values())
        elapsed = (last_ts - first_ts) if (first_ts and last_ts) else 0
        minutes = max(elapsed / 60.0, 1e-9)
        cache_in = tot["cache_read"] + tot["cache_write"]
        cache_ratio = (tot["cache_read"] / cache_in) if cache_in else 0.0
        idle = (time.time() - last_ts) if last_ts else 1e9
        side_out = sum(s["out"] for s in series if s["side"])
        semantic = {
            "reasoning": think_out,
            "output": max(0, routine_out),
            "retrieval": retrieval_tokens,
            "coordination": side_out,
        }
        primary_model = max(model_tok, key=model_tok.get) if model_tok else "unknown-model"
        analyses = analysis_block(tot, total_cost, think_out, think_turns, think_cost, model_tok, model_cost,
                                  tool_data, side_cost, side_turns, completed)
        insights = build_insights(tot, cost, total_cost, cache_ratio, biggest, len(series), analyses,
                                  "claude", primary_model, approx_cost, executions)
    
        wait_samples = claude_wait_samples(objs)
        has_executions = bool(executions)
        state = build_state(source, tot, cost, total_tokens, total_cost, series, executions, trace, semantic,
                            analyses, insights, first_ts, last_ts, idle, biggest, side_turns, approx_cost,
                            primary_model, "exact Claude API-rate estimate", execution_timing("claude", objs),
                            wait_samples, availability=metric_availability(
                                "claude", cost=has_executions and price_complete,
                                tokens=(has_executions and input_complete
                                        and output_complete),
                                input_tokens=has_executions and input_complete,
                                output_tokens=has_executions and output_complete,
                                cache=has_executions and input_complete,
                            ))
        state["throughput"] = performance_summary(claude_performance_samples(objs), tot["output"])
        state["latest_model"] = _main_thread_latest_model(
            self.owned_logical_messages(owned_rows, timestamp_parser=parse_iso),
            state.get("latest_model"),
        )
        return state

    def summarize_legacy(self, source, objs=None):
        compat = self._require_compatibility()
        owned_rows = None
        if objs is None:
            owned_rows, _corrupt, _available = self.load_owned_rows(
                source.get("_trace_paths") or (source.get("path") or "",),
                main_path=source.get("path") or "",
                excluded_paths=source.get("_excluded_trace_paths") or (),
                branches=source.get("_branch_paths") or (),
            )
            objs = tuple(row for row, _owner in owned_rows)
        objs = _without_zero_usage_synthetic_markers(objs)
        billing_channel = _billing_channel(compat, source, objs)
        CURRENT_SESSION_CONTEXT_SAMPLES = compat["context_sample_limit"]
        add_model_daily = compat["add_model_daily"]
        add_model_summary = compat["add_model_summary"]
        attach_provider_work_requests = compat["attach_provider_work_requests"]
        claude_work_actions = compat["claude_work_actions"]
        work_on = compat["work_insights_enabled"]()
        claude_human_text = compat["claude_human_text"]
        claude_performance_samples = compat["claude_performance_samples"]
        claude_tool_call_evidence = compat["claude_tool_call_evidence"]
        claude_wait_samples = compat["claude_wait_samples"]
        compact_text = compat["compact_text"]
        cost_of = compat["cost_of"]
        claude_billing_supported = compat["claude_billing_supported"]
        execution_timing = compat["execution_timing"]
        metric_availability = compat["metric_availability"]
        parse_iso = compat["parse_iso"]
        price_for = compat["price_for"]
        summarize_tool_evidence = compat["summarize_tool_evidence"]
        summary_row = compat["summary_row"]
        usage_tokens = compat["usage_tokens"]
        if owned_rows is None:
            owned_rows = tuple(
                (obj, str(source.get("path") or "")) for obj in objs
            )
        owned_msgs = self.owned_logical_messages(
            owned_rows, timestamp_parser=parse_iso,
        )
        msgs = tuple({
            key: value for key, value in message.items()
            if key != "_owner_path"
        } for message in owned_msgs)
        cost = 0.0
        tokens = 0
        work_events = []
        first_ts = last_ts = None
        models = set()
        model_cost, model_tok = defaultdict(float), defaultdict(int)
        model_stats = {}
        model_daily = {}
        input_tokens = output_tokens = 0
        day_cost = defaultdict(float)
        approx = False
        price_complete = True
        latest_context = 0
        context_samples = []
        primary_model = source.get("model") or "unknown-model"
        input_complete = True
        output_complete = True
        cache_tracker = CacheRequestTracker(
            "claude", discount_price_list="anthropic", discount_channel=billing_channel,
        )
        # Anthropic times the cache from the request start: the user or tool-result row before a reply.
        request_starts = sorted(
            ts for ts in (
                parse_iso(obj.get("timestamp"))
                for obj, owner in owned_rows
                if obj.get("type") == "user" and not obj.get("isSidechain")
                and not _is_subagent_owner(owner)
            ) if ts
        )
        for index, rec in enumerate(msgs):
            usage = _with_thinking_observation(
                _normalized_usage(rec["usage"]), rec["content"]
            )
            if not usage:
                continue
            # Subagent requests use their own prefix; they never refresh the main thread's cache.
            # Older builds wrote subagent rows inline, marked isSidechain.
            if not rec.get("side") and not _is_subagent_owner(owned_msgs[index].get("_owner_path")):
                position = bisect.bisect_right(request_starts, rec["ts"]) - 1
                cache_tracker.observe(
                    rec.get("last_ts") or rec["ts"], rec["model"], usage,
                    start_ts=request_starts[position] if position >= 0 else rec["ts"],
                )
            input_complete = input_complete and usage["input_available"]
            output_complete = output_complete and usage["output_available"]
            primary_model = rec["model"] or primary_model
            latest_context = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
            )
            context_samples.append(latest_context)
            _, missing = price_for(rec["model"], "claude", at=rec["ts"])
            cost_available = (
                not missing
                and usage["input_available"]
                and usage["output_available"]
                and usage["billing_available"]
                and claude_billing_supported(usage, rec["model"], at=rec["ts"])
            )
            coverage_complete = _cost_coverage_complete(usage, cost_available)
            priced = cost_of(usage, rec["model"], "claude", at=rec["ts"],
                             channel=billing_channel) if cost_available else None
            c = sum(priced.values()) if priced is not None else 0.0
            discount = float(getattr(priced, "discount_usd", 0.0))
            approx = approx or not coverage_complete
            price_complete = price_complete and coverage_complete
            toks = usage_tokens(usage)
            cost += c
            if work_on:
                work_events.append((rec["ts"], c, rec["model"], rec.get("effort") or ""))
            tokens += toks
            models.add(rec["model"].replace("claude-", ""))
            model_cost[rec["model"]] += c
            model_tok[rec["model"]] += toks
            input_count, output_count = add_model_summary(
                model_stats, rec["model"], usage, c,
                cost_available=cost_available, discount=discount,
            )
            add_model_daily(
                model_daily, rec["model"], usage, c, rec["ts"],
                cost_available=cost_available, discount=discount,
            )
            input_tokens += input_count
            output_tokens += output_count
            if rec["ts"]:
                first_ts = rec["ts"] if first_ts is None else min(first_ts, rec["ts"])
                last_ts = rec["ts"] if last_ts is None else max(last_ts, rec["ts"])
                day = time.strftime("%Y-%m-%d", time.localtime(rec["ts"]))
                day_cost[day] += c

        for stats in (*model_stats.values(), *model_daily.values()):
            stats["availability"] = metric_availability(
                "claude",
                cost=int(stats.get("cost_covered_executions") or 0) > 0,
                tokens=(stats.get("input_evidence") is True
                        or stats.get("output_evidence") is True),
                input_tokens=stats.get("input_evidence") is True,
                output_tokens=stats.get("output_evidence") is True,
                cache=stats.get("input_evidence") is True,
            )

        custom_title = ai_title = ""
        for obj in objs:
            record_type = obj.get("type")
            if record_type == "custom-title":
                value = _compact(obj.get("customTitle"))
                if value:
                    custom_title = value
            elif record_type == "ai-title":
                value = _compact(obj.get("aiTitle"))
                if value:
                    ai_title = value
        declared_title = source.get("title") or custom_title or ai_title

        title = declared_title or None
        if not title:
            for obj in objs:
                txt = claude_human_text(obj)
                if txt and txt.strip():
                    title = compact_text(txt.strip(), 60)
                    break

        performance = claude_performance_samples(objs)
        wait_samples = claude_wait_samples(objs)
        has_messages = bool(msgs)
        row = summary_row(source, title, cost, tokens, len(msgs), models, first_ts, last_ts, model_cost, model_tok, day_cost, approx,
                          execution_timing("claude", objs), input_tokens, output_tokens, model_stats,
                          list(model_daily.values()), performance, wait_samples,
                          availability=metric_availability(
                              "claude", cost=has_messages and price_complete,
                              tokens=(has_messages and input_complete
                                      and output_complete),
                              input_tokens=has_messages and input_complete,
                              output_tokens=has_messages and output_complete,
                              cache=has_messages and input_complete,
                          ),
                          session_name=declared_title,
                          cache_request=cache_tracker.facts())
        row["primary_model"] = primary_model
        row["latest_model"] = _main_thread_latest_model(
            owned_msgs, latest_model(((rec["ts"], rec["model"]) for rec in msgs), primary_model),
        )
        main_turns = _main_thread_turns(owned_msgs)
        row["main_models"] = list(dict.fromkeys(m["model"] for m in main_turns if m.get("model")))[:4]
        row["reasoning_effort"] = row.get("reasoning_effort") or _dominant_effort(main_turns)
        main_trace = str(source.get("path") or "")
        branch = session_branch(
            obj for obj, owner in owned_rows
            if (not main_trace or owner == main_trace) and obj.get("isSidechain") is not True
        )
        if branch:
            row["_branch"] = branch  # Dashboard-only: /logs projects it; "_" keeps it off every other surface.
        row["context"] = {
            "latest": latest_context,
            "window": None,
            "latest_pct": None,
            "estimated": False,
        }
        row["_context_samples"] = context_samples[-CURRENT_SESSION_CONTEXT_SAMPLES:]
        row["terminal"] = bool(msgs and msgs[-1].get("stop_reason") == "end_turn")
        attach_provider_work_requests(
            row, "claude", objs, default_model=source.get("model") or "unknown-model",
            events=work_events, actions=claude_work_actions(msgs) if work_on else (),
        )
        row["_tool_evidence"] = summarize_tool_evidence(claude_tool_call_evidence(objs, msgs))
        main_path = str(source.get("path") or "")
        main_paths = {main_path, *(source.get("_branch_paths") or ())}
        loaded_skills, loaded_servers = _loaded_capabilities(
            obj for obj, owner in owned_rows if not main_path or owner in main_paths
        )
        row["capabilities"] = session_capabilities(
            row["_tool_evidence"], loaded_skills, loaded_servers,
        )
        agent_records = self._legacy_agent_records(
            source, owned_msgs, owned_rows, row, compat,
            billing_channel=billing_channel,
        )
        if agent_records:
            row["_agent_records"] = list(agent_records)
        else:
            row["_agent_breakdown_reason"] = "attribution_unreconciled"
        if source.get("_work_lineage"):
            row["_work_lineage"] = source["_work_lineage"]
        return row

    def deletion_plan(self, source):
        if isinstance(source, SessionSource) and source.locator.kind == "jsonl":
            return DeletionPlan(
                DeletionDisposition.TRASH,
                "Move this Claude session trace to Trash.",
                (source.locator,),
            )
        if isinstance(source, SessionSource) and source.locator.kind == "claude-jsonl-fork":
            owned = self._locator_paths(source.locator)
            if len(owned) == 1:
                return DeletionPlan(
                    DeletionDisposition.TRASH,
                    "Move this Claude session trace to Trash.",
                    (SourceLocator("jsonl", owned[0]),),
                )
        return DeletionPlan.deny("Claude deletion requires one owned session trace.")


class ClaudeRuntimeAdapterProxy:
    descriptor = ClaudeRuntimeAdapter.descriptor

    def __init__(self, adapter_factory):
        self._adapter_factory = adapter_factory

    def _adapter(self):
        adapter = self._adapter_factory()
        if getattr(adapter, "load", None) is None or getattr(adapter, "discover", None) is None:
            raise TypeError("adapter factory returned an invalid Claude adapter")
        return adapter

    def discover(self, context):
        return self._adapter().discover(context)

    def discover_legacy(self, context):
        return self._adapter().discover_legacy(context)

    def current_revision(self, source):
        return self._adapter().current_revision(source)

    def load(self, source, detail):
        return self._adapter().load(source, detail)

    def summarize_legacy(self, source, objs=None):
        return self._adapter().summarize_legacy(source, objs)

    def deletion_plan(self, source):
        return self._adapter().deletion_plan(source)
