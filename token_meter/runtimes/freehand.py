"""Native read-only adapter for Freehand (freehand-ai) session usage evidence.

Freehand keeps one folder per session under ``$FREEHAND_HOME/sessions`` (default
``~/.freehand/sessions``).  Each folder's ``log/journal.jsonl`` records one
``model_call`` row per model request with measured token counts.  The same
journal also carries private prompt, reply, reasoning, and tool text; this
adapter reads only allowlisted numeric fields, timestamps, tool names, and
exit status from it, and only the ``id``/``title``/``project``/``cwd`` keys of
``session.json`` and the ``provider``/``model``/``context_window`` keys of
``config.json``.

Bash commands are inspected in memory only to recognize two structural
facts, keeping validated names and nothing else: an MCP call made through
``freehand mcp call <server> <tool>``, and a skill loaded by reading a
``<skill>/SKILL.md`` path (the rule Claude and Codex use).
"""

import glob
import json
import math
import os
import re
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from token_meter.contracts import (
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
from token_meter.domain.cache_window import CacheRequestTracker
from token_meter.domain.timing import merge_execution_intervals
from token_meter.domain.usage import distribute_reported_cost_counts, format_usd
from token_meter.models.discounts import channel_from_provider_name


CHARS_PER_TOKEN = 4
MAX_JOURNAL_BYTES = 64 * 1024 * 1024
MAX_METADATA_BYTES = 256 * 1024
MAX_ROWS = 50_000
MAX_SOURCES = 2_000
MAX_EXECUTIONS = 5_000
MAX_TOOLS = 5_000
MAX_TOKENS_PER_CALL = 100_000_000
MAX_CONTEXT_WINDOW = 100_000_000
MAX_TITLE_CHARS = 90
FALLBACK_TITLE = "Freehand session"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_SAFE_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,119}$")
_VENDOR_PREFIX_RE = re.compile(r"^[a-z]+(?:-[a-z]+)?\.(?=[a-z])")
_VERSION_SUFFIX_RE = re.compile(r"(?:-v\d+(?::\d+)?|:\d+)$")
_RECOGNIZED_KINDS = frozenset(("user", "model_call", "tool_call", "tool_result"))
# Only an invocation counts: at the start of the command or after a shell
# separator, so a quoted mention in a heredoc or an argument does not.  The
# command is split at separators and each segment is matched only at its
# start, which keeps recognition linear in the bounded command length.
_SHELL_SEPARATOR_RE = re.compile(r"[;&|(\n]")
_MCP_CALL_RE = re.compile(
    r"\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:\S*/)?freehand\s+mcp\s+call\s+([A-Za-z0-9][A-Za-z0-9_.-]{0,63})\s+([A-Za-z0-9][A-Za-z0-9_.-]{0,95})\b"
)
_HEREDOC_RE = re.compile(
    r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n.*?(?:\n[ \t]*\2[ \t]*(?=\n|$)|\Z)",
    re.DOTALL,
)
MAX_COMMAND_CHARS = 16_384
MAX_SKILLS_PER_CALL = 8
_CHANNEL_PREFIXES = ("anthropic.", "us.", "eu.", "apac.", "global.", "jp.", "au.", "ca.")


def default_sessions_root(environ=None):
    """Return Freehand's session root, honoring ``FREEHAND_HOME``."""
    environ = os.environ if environ is None else environ
    home = str(environ.get("FREEHAND_HOME") or "").strip() or "~/.freehand"
    return os.path.abspath(os.path.expanduser(os.path.join(home, "sessions")))


def _file_signature(path):
    try:
        stat = os.stat(path)
        return str(stat.st_mtime_ns), str(stat.st_size)
    except OSError:
        return "0", "0"


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _count(value, limit=MAX_TOKENS_PER_CALL):
    value = _number(value)
    if value is None or value < 0:
        return None
    return int(min(value, limit))


def _timestamp(value):
    value = _number(value)
    if value is None or value <= 0:
        return 0.0
    return value / 1000.0 if value > 10_000_000_000 else value


def _date(seconds):
    return datetime.fromtimestamp(seconds).astimezone() if seconds else None


def _read_json(path):
    try:
        if os.path.getsize(path) > MAX_METADATA_BYTES:
            return {}
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def safe_title(value):
    """Freehand's own session name: its short model-written title or the person's rename.

    Whitespace and control characters collapse to single spaces; the result is
    bounded, and anything that is not a short single-line string is dropped.
    """
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value[:1000]).split())
    if len(text) > MAX_TITLE_CHARS:
        text = text[:MAX_TITLE_CHARS - 1].rstrip() + "…"
    return text


def normalize_model(value):
    """Return a public catalog-style model id from a Freehand model string."""
    model = str(value or "").strip().lower()
    if "/" in model:
        model = model.rsplit("/", 1)[-1]
    while _VENDOR_PREFIX_RE.match(model):
        model = _VENDOR_PREFIX_RE.sub("", model, count=1)
    model = _VERSION_SUFFIX_RE.sub("", model)
    if model.startswith("claude-"):
        model = re.sub(r"(?<=\d)\.(?=\d)", "-", model)
    if not _SAFE_MODEL_RE.fullmatch(model) or model.startswith(("sk-", "key-", "arn")):
        return "unknown-model"
    return model


def model_ref_for(value):
    """Resolve the model's vendor separately from the Freehand runtime identity."""
    model_id = normalize_model(value)
    if model_id.startswith("claude-"):
        provider_id = "anthropic"
    elif model_id.startswith(("gpt-", "o1", "o3", "o4", "codex-")):
        provider_id = "openai"
    else:
        provider_id = "unknown-model-provider"
    return ModelRef(provider_id, model_id)


def _is_bedrock_model(request_model):
    raw = str(request_model or "").strip().lower()
    return raw.startswith(_CHANNEL_PREFIXES) and ".anthropic." in "." + raw


def billing_channel(provider, request_model):
    """Bedrock-style ids (``us.anthropic.…``) are Bedrock; otherwise the provider decides."""
    return "bedrock" if _is_bedrock_model(request_model) else channel_from_provider_name(provider)


def _tool_name(value):
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(value or "tool").strip())
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("_").lower()
    return value[:64] or "tool"


def _tool_category(name):
    name = str(name or "").lower()
    if any(part in name for part in ("bash", "shell", "command", "terminal", "exec")):
        return "shell"
    if any(part in name for part in ("read", "write", "file", "patch", "edit", "directory")):
        return "filesystem"
    if any(part in name for part in ("grep", "search", "find", "glob")):
        return "search"
    if any(part in name for part in ("browser", "web", "url", "fetch")):
        return "browser"
    if name.startswith("mcp") or "mcp" in name:
        return "mcp"
    return "other"


def _command_text(args):
    """The bounded bash command of one tool call, for in-memory recognition only."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return ""
    command = args.get("command") if isinstance(args, dict) else None
    return command[:MAX_COMMAND_CHARS] if isinstance(command, str) else ""


def _mcp_call(command):
    """``(server, tool)`` of the first ``freehand mcp call`` in a command, else ``None``."""
    if "freehand" not in (command or ""):
        return None
    # Text written through a heredoc is file or script content, not an invocation.
    for segment in _SHELL_SEPARATOR_RE.split(_HEREDOC_RE.sub("<<heredoc", command)):
        if "freehand" in segment:
            match = _MCP_CALL_RE.match(segment)
            if match:
                return match.group(1), match.group(2)
    return None


def configured_capabilities(freehand_home, project=""):
    """Skill and MCP server names Freehand is configured with, by name only.

    Skills: ``<home>/skills`` plus, for a project folder, its ``.agents/skills``
    and ``.freehand/skills``.  MCP servers: the keys of ``mcp_servers`` in
    ``<home>/config.json``; server definitions are never read.
    """
    home = os.path.abspath(os.path.expanduser(str(freehand_home or "~/.freehand")))
    roots = [os.path.join(home, "skills")]
    project = os.path.expanduser(str(project or ""))
    if project and os.path.isabs(project):
        roots += [os.path.join(project, ".agents", "skills"),
                  os.path.join(project, ".freehand", "skills")]
    skills = set()
    for root in roots:
        for path in glob.glob(os.path.join(root, "*", "SKILL.md"))[:256]:
            name = os.path.basename(os.path.dirname(path))
            if _SAFE_ID_RE.fullmatch(name):
                skills.add(name)
    return skills, configured_mcp_servers(home)


def configured_mcp_servers(freehand_home):
    """The keys of ``mcp_servers`` in ``<home>/config.json``; definitions are never read."""
    home = os.path.abspath(os.path.expanduser(str(freehand_home or "~/.freehand")))
    found = _read_json(os.path.join(home, "config.json")).get("mcp_servers")
    if not isinstance(found, dict):
        return frozenset()
    return frozenset(
        str(name) for name, spec in list(found.items())[:256]
        if isinstance(spec, dict) and _SAFE_ID_RE.fullmatch(str(name))
    )


def _read_journal(path, skill_names=None, mcp_servers=()):
    """Yield only allowlisted, content-free facts from a Freehand journal.

    Returns ``(rows, corrupt, available, truncated)``.  Private ``text``,
    ``args``, ``output``, and ``request`` values are never copied.  An MCP
    call is kept only when its server is one of ``mcp_servers``, so free-form
    command text can never become a published tool name.
    """
    rows = []
    corrupt = 0
    try:
        if os.path.getsize(path) > MAX_JOURNAL_BYTES:
            return (), 0, False, True
        with open(path, encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if index >= MAX_ROWS:
                    return tuple(rows), corrupt, True, True
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except (ValueError, RecursionError):
                    corrupt += 1
                    continue
                if not isinstance(raw, dict):
                    corrupt += 1
                    continue
                kind = raw.get("kind")
                if kind not in _RECOGNIZED_KINDS:
                    continue
                row = {"kind": kind, "ts": _timestamp(raw.get("ts")),
                       "turn": _count(raw.get("turn"), 10_000_000) or 0}
                if kind == "model_call":
                    row.update({
                        "model": normalize_model(raw.get("model") or raw.get("request_model")),
                        "request_model": str(raw.get("request_model") or "")[:160],
                        "status": str(raw.get("status") or "")[:32].lower(),
                        "input_tokens": _count(raw.get("input_tokens")),
                        "cached_tokens": _count(raw.get("cached_tokens")),
                        "cache_write_tokens": _count(raw.get("cache_write_tokens")),
                        "output_tokens": _count(raw.get("output_tokens")),
                        "reasoning_tokens": _count(raw.get("reasoning_tokens")),
                        "cost_usd": _number(raw.get("cost_usd")),
                        "latency_s": _number(raw.get("latency_s")),
                        "compaction": raw.get("purpose") == "compaction",
                    })
                elif kind == "tool_call":
                    row["tool"] = _tool_name(raw.get("tool"))
                    command = _command_text(raw.get("args"))
                    call = _mcp_call(command)
                    row["mcp"] = call if call and call[0] in mcp_servers else None
                    run = _HEREDOC_RE.sub("<<heredoc", command)
                    found = skill_names(run) if run and callable(skill_names) else ()
                    row["skills"] = [str(name)[:64] for name in found][:MAX_SKILLS_PER_CALL]
                    del command, run
                elif kind == "tool_result":
                    exit_code = raw.get("exit_code")
                    row.update({
                        "tool": _tool_name(raw.get("tool")),
                        "error": bool(raw.get("killed")) or (
                            isinstance(exit_code, int) and not isinstance(exit_code, bool)
                            and exit_code != 0
                        ),
                        "chars": _count(raw.get("chars")),
                        "duration_s": _number(raw.get("duration_s")),
                    })
                rows.append(row)
    except OSError:
        return (), 0, False, False
    return tuple(rows), corrupt, True, False


def _executions(rows):
    """Fold journal facts into one execution per model call; tools follow their call.

    Returns ``(executions, truncated)``; ``truncated`` is true when model calls
    beyond ``MAX_EXECUTIONS`` were not kept.
    """
    executions = []
    current = None
    turn_starts = {}
    pending_tools = []
    tool_count = 0
    for row in rows:
        kind = row["kind"]
        if kind == "user":
            turn_starts.setdefault(row["turn"], row["ts"])
            continue
        if kind == "model_call":
            if len(executions) >= MAX_EXECUTIONS:
                return executions, True
            input_total = row["input_tokens"]
            cached = row["cached_tokens"] or 0
            written = row["cache_write_tokens"] or 0
            output = row["output_tokens"]
            available = input_total is not None and output is not None
            end = row["ts"]
            latency = row["latency_s"] if row["latency_s"] and row["latency_s"] > 0 else 0.0
            start = end - latency if end and latency else end
            reasoning = row["reasoning_tokens"] or 0
            current = {
                "index": len(executions) + 1,
                "turn": row["turn"],
                "start": start,
                "end": end,
                "latency_s": latency,
                "model": row["model"],
                "request_model": row["request_model"],
                "available": available,
                "fresh_input": max(0, (input_total or 0) - cached - written),
                "cache_read": cached,
                "cache_write": written,
                "context_tokens": input_total or 0,
                "output_tokens": output or 0,
                "reasoning_tokens": min(reasoning, output or 0),
                "recorded_cost": row["cost_usd"] if (row["cost_usd"] or 0) >= 0 else None,
                "compaction": row["compaction"],
                "first_in_turn": not executions or executions[-1]["turn"] != row["turn"],
                "turn_start": turn_starts.get(row["turn"], 0.0),
                "tools": [],
            }
            executions.append(current)
            continue
        if current is None:
            continue
        if kind == "tool_call":
            if tool_count >= MAX_TOOLS:
                continue
            tool_count += 1
            mcp = row.get("mcp")
            if mcp:
                server, leaf = mcp
                identity = {
                    "name": "mcp__{}__{}".format(server, leaf), "category": "mcp",
                    "kind": "mcp", "namespace": server, "display": leaf,
                }
            else:
                identity = {
                    "name": row["tool"], "category": _tool_category(row["tool"]),
                    "kind": "tool", "namespace": _tool_category(row["tool"]),
                    "display": row["tool"].replace("_", " ").title(),
                }
            tool = {
                **identity, "source_tool": row["tool"], "skills": list(row.get("skills") or ()),
                "output_tokens": 0, "result_available": False, "error": False,
                "ts": row["ts"], "duration_s": 0.0,
            }
            current["tools"].append(tool)
            pending_tools.append(tool)
        elif kind == "tool_result":
            match = next((tool for tool in pending_tools if tool["source_tool"] == row["tool"]), None)
            if match is None and pending_tools:
                match = pending_tools[0]
            if match is None:
                continue
            pending_tools.remove(match)
            chars = row["chars"] or 0
            match["output_tokens"] = int(math.ceil(chars / CHARS_PER_TOKEN))
            match["result_available"] = row["chars"] is not None
            match["error"] = row["error"]
            match["duration_s"] = max(0.0, row["duration_s"] or 0.0)
            match["end"] = row["ts"]
    return executions, False


class FreehandRuntimeAdapter:
    """Own Freehand discovery, safe parsing, revisions, and compatibility output."""

    descriptor = RuntimeDescriptor(
        "freehand",
        "Freehand",
        frozenset(("sessions", "models", "tools")),
        "runtime.generic",
        "runtime-neutral",
        None,
    )

    def __init__(self, sessions_root, project_resolver=None, compatibility=None,
                 path_cache=None):
        self.sessions_root = Path(os.path.abspath(os.path.expanduser(str(sessions_root))))
        self.project_resolver = project_resolver or (lambda value: value)
        self.compatibility = dict(compatibility or {})
        self.path_cache = path_cache
        self._metadata_cache = {}
        self._parsed_cache = {}
        # Freehand's home holds `sessions/` and the `config.json` naming its MCP servers.
        self._home_config = str(self.sessions_root.parent / "config.json")
        self._servers_cache = None

    # Discovery -------------------------------------------------------------

    def _glob(self, pattern):
        if self.path_cache is not None:
            return self.path_cache.paths(pattern)
        return tuple(glob.glob(pattern))

    def _metadata(self, session_dir):
        session_path = os.path.join(session_dir, "session.json")
        config_path = os.path.join(session_dir, "config.json")
        signature = (_file_signature(session_path), _file_signature(config_path))
        cached = self._metadata_cache.get(session_dir)
        if cached and cached[0] == signature:
            return dict(cached[1])
        session = _read_json(session_path)
        config = _read_json(config_path)
        session_id = str(session.get("id") or "")
        if not _SAFE_ID_RE.fullmatch(session_id):
            session_id = os.path.basename(session_dir)
        project = session.get("project") or session.get("cwd")
        window = _count(config.get("context_window"), MAX_CONTEXT_WINDOW)
        result = {
            "id": session_id if _SAFE_ID_RE.fullmatch(session_id) else "",
            "title": safe_title(session.get("title")),
            "project": str(project) if isinstance(project, str) and project else "",
            "config_model": str(config.get("model") or "")[:160],
            "config_provider": str(config.get("provider") or "")[:64],
            "context_window": window or None,
        }
        self._metadata_cache[session_dir] = (signature, result)
        if len(self._metadata_cache) > MAX_SOURCES:
            self._metadata_cache.pop(next(iter(self._metadata_cache)), None)
        return dict(result)

    def _legacy_records(self):
        records = []
        pattern = str(self.sessions_root / "*" / "log" / "journal.jsonl")
        for path in self._glob(pattern):
            path = os.path.abspath(path)
            session_dir = os.path.dirname(os.path.dirname(path))
            metadata = self._metadata(session_dir)
            if not metadata["id"]:
                continue
            model = model_ref_for(metadata["config_model"])
            config_path = os.path.join(session_dir, "config.json")
            activity = _mtime(path)
            records.append({
                "provider": "freehand", "client": "freehand", "label": "Freehand",
                "runtime": "Freehand", "id": metadata["id"],
                "session": os.path.basename(session_dir), "path": path,
                "project": self.project_resolver(metadata["project"]) if metadata["project"] else "",
                "mtime": activity,
                "signature_mtime": max(activity, _mtime(config_path), _mtime(self._home_config)),
                "request_revision": "|".join(self._revision(path).parts),
                "title": metadata["title"] or FALLBACK_TITLE, "model": model.model_id, "model_provider": model.provider_id,
                "billing_channel": billing_channel(
                    metadata["config_provider"], metadata["config_model"],
                ),
                "context_window": metadata["context_window"],
                "source_kind": "freehand_journal",
            })
        records.sort(key=lambda row: (-float(row.get("mtime") or 0), row["id"]))
        return tuple(records[:MAX_SOURCES])

    def discover_legacy(self, context):
        del context
        return self._legacy_records()

    def discover(self, context):
        del context
        return tuple(
            SessionSource(
                runtime_id="freehand", client_id="freehand", session_id=record["id"],
                display_label="Freehand", project=record["project"] or None,
                locator=SourceLocator("jsonl", record["path"]),
                activity_mtime=record["mtime"], revision=self._revision(record["path"]),
                model_ref=ModelRef(record["model_provider"], record["model"]),
                account_provider_id=None,
            )
            for record in self._legacy_records()
        )

    def _revision(self, path):
        config_path = os.path.join(os.path.dirname(os.path.dirname(str(path))), "config.json")
        return SourceRevision((
            "freehand-journal", *_file_signature(path), *_file_signature(config_path),
            *_file_signature(self._home_config),
        ))

    def current_revision(self, source):
        path = source.locator.value if isinstance(source, SessionSource) else source.get("path", "")
        return self._revision(path)

    # Parsing and pricing ---------------------------------------------------

    def _mcp_servers(self):
        signature = _file_signature(self._home_config)
        if self._servers_cache is None or self._servers_cache[0] != signature:
            self._servers_cache = (signature, configured_mcp_servers(self.sessions_root.parent))
        return self._servers_cache[1]

    def _parsed(self, path):
        servers = self._mcp_servers()
        signature = (_file_signature(path), servers)
        cached = self._parsed_cache.get(path)
        if cached and cached[0] == signature:
            return cached[1]
        rows, corrupt, available, truncated = _read_journal(
            path, self.compatibility.get("skill_names_from_value"), servers,
        )
        executions, more = _executions(rows)
        truncated = truncated or more
        unmeasured = sum(1 for item in executions if not item["available"])
        parsed = {
            "executions": tuple(executions), "corrupt": corrupt,
            "available": available, "recognized": bool(executions),
            "truncated": truncated, "unmeasured": unmeasured,
            # Session totals are published only when every model call was read and measured.
            "complete": available and not truncated and not unmeasured,
        }
        self._parsed_cache[path] = (signature, parsed)
        if len(self._parsed_cache) > 64:
            self._parsed_cache.pop(next(iter(self._parsed_cache)), None)
        return parsed

    def _price(self, execution, channel):
        """Return ``(breakdown, cost_available, basis)`` for one model call.

        Token Meter's catalog prices Anthropic and OpenAI models (with
        discounts).  Otherwise Freehand's own per-call estimate is used, as a
        labeled and undiscounted estimate.  Freehand records ``null`` rather
        than ``0`` when it cannot price a call, so a recorded ``0`` is a real
        zero.  Without either, cost is unavailable.
        """
        empty = {"input": 0.0, "cache_write": 0.0, "cache_read": 0.0, "output": 0.0}
        if not execution["available"]:
            return empty, False, "unavailable"
        model = model_ref_for(execution["model"])
        at = execution["end"] or execution["start"] or None
        price_for = self.compatibility.get("price_for")
        cost_of = self.compatibility.get("cost_of")
        runtime_provider = {"anthropic": "claude", "openai": "codex"}.get(model.provider_id)
        if runtime_provider and callable(price_for) and callable(cost_of):
            try:
                prices, missing = price_for(model.model_id, runtime_provider, at=at)
                priced = not missing and any(_number(value) for value in prices.values())
                if priced:
                    usage = {
                        "input_tokens": execution["fresh_input"],
                        "output_tokens": execution["output_tokens"],
                        "cache_read_input_tokens": execution["cache_read"],
                        "cache_creation_input_tokens": execution["cache_write"],
                    }
                    if runtime_provider == "claude":
                        # Freehand marks Claude cache breakpoints `ephemeral` with no TTL:
                        # Anthropic's documented default five-minute cache write.
                        usage["cache_creation"] = {
                            "ephemeral_5m_input_tokens": execution["cache_write"],
                            "ephemeral_1h_input_tokens": 0,
                        }
                        usage["server_tool_use"] = {}
                    breakdown = cost_of(usage, model.model_id, runtime_provider, at=at,
                                        channel=channel)
                    total = sum(_number(value) or 0.0 for value in breakdown.values())
                    if math.isfinite(total) and total >= 0:
                        return breakdown, True, "catalog"
            except (TypeError, ValueError, KeyError, OverflowError):
                pass
        recorded = execution["recorded_cost"]
        if recorded is not None:
            split = distribute_reported_cost_counts(
                recorded, execution["fresh_input"],
                max(0, execution["output_tokens"] - execution["reasoning_tokens"]),
                execution["cache_read"], execution["cache_write"],
                execution["reasoning_tokens"],
            )
            breakdown = {
                "input": float(split.get("input", 0.0)),
                "cache_write": float(split.get("cache_write", 0.0)),
                "cache_read": float(split.get("cache_read", 0.0)),
                "output": float(split.get("output", 0.0)) + float(split.get("reasoning", 0.0)),
            }
            return breakdown, True, "freehand_recorded"
        return empty, False, "unavailable"

    @staticmethod
    def _legacy_usage(execution):
        return {
            "input_tokens": execution["fresh_input"],
            "output_tokens": execution["output_tokens"],
            "cache_read_input_tokens": execution["cache_read"],
            "cache_creation_input_tokens": execution["cache_write"],
            "cache_creation_5m_input_tokens": execution["cache_write"],
            "reasoning_output_tokens": execution["reasoning_tokens"],
            "reasoning_available": True,
            "input_available": execution["available"],
            "output_available": execution["available"],
        }

    @staticmethod
    def _total(breakdown):
        return sum(_number(value) or 0.0 for value in dict(breakdown).values())

    # Normalized load -------------------------------------------------------

    @staticmethod
    def _available(value, available, basis=EvidenceBasis.MEASURED):
        return EvidenceValue(value, basis) if available else EvidenceValue.unavailable()

    def load(self, source, detail):
        if isinstance(source, dict):
            return self.recompute_legacy(source)
        if not isinstance(source, SessionSource):
            raise TypeError("native load requires SessionSource")
        if source.runtime_id != self.descriptor.runtime_id:
            raise ValueError("source belongs to another runtime")
        parsed = self._parsed(source.locator.value)
        executions = [item for item in parsed["executions"] if item["available"]]
        available = bool(parsed["complete"] and executions)
        metadata = self._metadata(os.path.dirname(os.path.dirname(source.locator.value)))
        configured = billing_channel(metadata["config_provider"], metadata["config_model"])
        costs = [self._price(item, self._call_channel(configured, item)) for item in executions]
        cost_available = available and all(item[1] for item in costs)
        intervals = self._intervals(executions)
        duration = merge_execution_intervals(intervals)
        tools = tuple(
            ToolEvent(tool["name"], tool["category"], "error" if tool["error"] else "success")
            for item in executions for tool in item["tools"]
        )[:MAX_TOOLS]
        warning_codes = []
        if parsed["corrupt"]:
            warning_codes.append("corrupt_rows")
        if not available:
            warning_codes.append("usage_unavailable")
        if parsed["truncated"]:
            warning_codes.append("history_truncated")
        if parsed["unmeasured"]:
            warning_codes.append("unmeasured_calls")
        messages = {
            "corrupt_rows": "Malformed Freehand journal rows were ignored.",
            "usage_unavailable": "Freehand token evidence was unavailable or partial.",
            "history_truncated": "Freehand history exceeded the read limit.",
            "unmeasured_calls": "Some Freehand model calls had no token counts.",
        }
        started = min((item["start"] for item in executions if item["start"]), default=0)
        ended = max((item["end"] for item in executions if item["end"]), default=0)
        return NormalizedSession(
            source=source, started_at=_date(started), ended_at=_date(ended),
            usage=UsageEvidence(
                self._available(sum(item["fresh_input"] for item in executions), available),
                self._available(sum(item["output_tokens"] for item in executions), available),
                self._available(sum(item["cache_read"] for item in executions), available),
                self._available(sum(item["cache_write"] for item in executions), available),
                self._available(
                    sum(self._total(item[0]) for item in costs), cost_available,
                    EvidenceBasis.ESTIMATED,
                ),
            ),
            timing=TimingEvidence(
                self._available(duration, bool(intervals)),
                self._available(duration, bool(intervals)),
                EvidenceValue.unavailable(),
            ),
            tools=tools,
            turns=tuple(
                TurnSummary(
                    item["index"], _date(item["start"]), _date(item["end"]),
                    EvidenceValue(item["output_tokens"], EvidenceBasis.MEASURED),
                ) for item in executions
            ) if detail is DetailLevel.FULL else (),
            pricing_basis=None,
            capabilities=self.descriptor.capabilities,
            warnings=tuple(ParseWarning(code, messages[code]) for code in warning_codes),
            detail=detail,
        )

    @staticmethod
    def _intervals(executions):
        intervals = []
        for item in executions:
            if item["start"] and item["end"] >= item["start"]:
                intervals.append((item["start"], item["end"]))
            for tool in item["tools"]:
                end = tool.get("end") or 0
                if end and tool["duration_s"]:
                    intervals.append((end - tool["duration_s"], end))
        return intervals

    # Legacy dictionary projections ----------------------------------------

    def _require_compatibility(self):
        if not self.compatibility:
            raise RuntimeError("legacy compatibility projection is unavailable")
        return self.compatibility

    def _legacy_executions(self, source):
        """Measured calls plus whether they are the whole session (not a bounded prefix)."""
        parsed = self._parsed(source.get("path") or "")
        rows = [item for item in parsed["executions"] if item["available"]]
        return rows, parsed["complete"]

    @staticmethod
    def _call_channel(configured, execution):
        """A Bedrock-style request id is Bedrock; any other call bills through the configured provider."""
        return "bedrock" if _is_bedrock_model(execution["request_model"]) else configured

    def _channel(self, source, execution):
        return self._call_channel(str(source.get("billing_channel") or "unknown"), execution)

    @staticmethod
    def _wait_sample(item):
        """One measured model-call wait; bounded by ``MAX_EXECUTIONS`` per session."""
        return {
            "provider": "freehand", "model": item["model"],
            "day": time.strftime("%Y-%m-%d", time.localtime(item["end"])),
            "ts": item["end"], "start_ts": item["start"],
            "duration_s": item["latency_s"], "tool_calls": len(item["tools"]),
            "output_tokens": item["output_tokens"],
            "context_tokens": item["context_tokens"], "model_calls": 1,
            "timing_basis": "measured",
        }

    def _context(self, source, tokens):
        window = _count(source.get("context_window"), MAX_CONTEXT_WINDOW) or 0
        pct = (tokens / window) if window else None
        return window, pct

    def recompute_legacy(self, source):
        compat = self._require_compatibility()
        rows, complete = self._legacy_executions(source)
        if not rows:
            return None
        tot = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
        cost = {"input": 0.0, "cache_write": 0.0, "cache_read": 0.0, "output": 0.0}
        model_tok = defaultdict(int)
        model_cost = defaultdict(float)
        series, executions, trace, wait_samples = [], [], [], []
        all_cost_available = True
        reasoning_total = 0
        for item in rows:
            breakdown, cost_available, basis = self._price(item, self._channel(source, item))
            all_cost_available = all_cost_available and cost_available
            execution_cost = self._total(breakdown)
            model = item["model"]
            tools = [{
                "id": "{}:{}".format(item["index"], position), "call_id": "",
                "name": tool["name"], "display": tool["display"],
                "namespace": tool["namespace"], "kind": tool["kind"], "args_chars": 0,
                "output_chars": tool["output_tokens"] * CHARS_PER_TOKEN,
                "output_tokens": tool["output_tokens"],
                "result_available": tool["result_available"],
                "error": tool["error"], "skills": list(tool["skills"]),
            } for position, tool in enumerate(item["tools"], 1)]
            window, pct = self._context(source, item["context_tokens"])
            total_tokens = (item["fresh_input"] + item["cache_read"] + item["cache_write"]
                            + item["output_tokens"])
            availability = compat["metric_availability"](
                "freehand", cost=cost_available, throughput=False,
                context=bool(window), timing=bool(item["latency_s"]),
                tool_results=any(tool["result_available"] for tool in tools),
            )
            series.append({
                "i": item["index"], "in": item["context_tokens"],
                "out": item["output_tokens"], "cost": execution_cost,
                "fresh_input": item["fresh_input"],
                "cache": item["cache_read"] + item["cache_write"],
                "cache_read": item["cache_read"], "cache_write": item["cache_write"],
                "think": bool(item["reasoning_tokens"]), "tools": len(tools),
                "side": item["compaction"], "reasoning": item["reasoning_tokens"],
                "reasoning_ms": 0, "context_pct": pct,
                "context_tokens": item["context_tokens"], "user_message": "",
                "user_input": "", "availability": availability,
            })
            stamp = item["end"] or item["start"] or 0
            executions.append({
                "id": "{}:{}".format(source["id"], item["index"]),
                "idx": item["index"], "ts": stamp,
                "time": time.strftime("%H:%M", time.localtime(stamp)),
                "model": model,
                "tokens": {
                    "input": item["context_tokens"], "output": item["output_tokens"],
                    "reasoning": item["reasoning_tokens"],
                    "retrieval": sum(tool["output_tokens"] for tool in tools),
                    "fresh_input": item["fresh_input"],
                    "cache": item["cache_read"] + item["cache_write"],
                    "cache_read": item["cache_read"], "cache_write": item["cache_write"],
                    "total": total_tokens,
                },
                "cost": execution_cost,
                "discount_usd": float(getattr(breakdown, "discount_usd", 0.0) or 0.0),
                "cost_breakdown": dict(breakdown), "cost_basis": basis, "tools": tools,
                "tool_count": len(tools), "model_calls": 1,
                "reasoning_tokens": item["reasoning_tokens"], "reasoning_duration_ms": 0,
                "context_tokens": item["context_tokens"], "context_window": window,
                "context_pct": pct,
                "duration_ms": item["latency_s"] * 1000 if item["latency_s"] else None,
                "wait_duration_ms": item["latency_s"] * 1000 if item["latency_s"] else None,
                "summary": "Request {}: {} tools · {}".format(
                    item["index"], len(tools),
                    "{} est".format(format_usd(execution_cost))
                    if cost_available else "cost unavailable",
                ),
                "user_message": "", "user_input": "", "availability": availability,
            })
            if item["first_in_turn"]:
                trace.append(compat["trace_event"](
                    item["turn_start"] or item["start"], "user", "User input",
                    "Content excluded", item["index"], severity="start", model=model,
                    native_type="user", native_subtype="user_message",
                ))
            for tool in tools:
                trace.append(compat["trace_event"](
                    item["end"], "tool_call", tool["display"], "Payload excluded",
                    item["index"], tool=tool["name"], severity="tool", model=model,
                    native_type="tool_call", native_subtype="tool_call",
                ))
            trace.append(compat["trace_event"](
                item["end"], "complete", "Request complete", "", item["index"],
                severity="good", model=model,
                cost=execution_cost if cost_available else None,
                native_type="assistant", native_subtype="model_call",
            ))
            tot["input"] += item["fresh_input"]
            tot["cache_read"] += item["cache_read"]
            tot["cache_write"] += item["cache_write"]
            tot["output"] += item["output_tokens"]
            reasoning_total += item["reasoning_tokens"]
            for key in cost:
                cost[key] += float(dict(breakdown).get(key, 0.0) or 0.0)
            model_tok[model] += total_tokens
            model_cost[model] += execution_cost
            if item["latency_s"]:
                wait_samples.append(self._wait_sample(item))
        if not complete:
            # A bounded prefix is not the session: publish no totals rather than a short count.
            all_cost_available = False
            tot = {key: 0 for key in tot}
            cost = {key: 0.0 for key in cost}
            reasoning_total = 0
            model_tok, model_cost = defaultdict(int), defaultdict(float)
        total_tokens = sum(tot.values())
        total_cost = sum(cost.values())
        tool_data = compat["tool_summary"](executions)
        primary_model = max(model_tok, key=model_tok.get) if model_tok else source.get("model")
        analyses = compat["analysis_block"](
            tot, total_cost, reasoning_total, sum(1 for item in rows if item["reasoning_tokens"]),
            0.0, model_tok, model_cost, tool_data, 0.0, 0, len(executions),
        )
        intervals = self._intervals(rows)
        active = merge_execution_intervals(intervals)
        availability = compat["metric_availability"](
            "freehand", cost=all_cost_available, throughput=False,
            tokens=complete, input_tokens=complete, output_tokens=complete, cache=complete,
            context=bool(_count(source.get("context_window"), MAX_CONTEXT_WINDOW)),
            timing=bool(intervals),
            tool_results=any(tool.get("result_available")
                             for execution in executions for tool in execution["tools"]),
        )
        biggest = max(
            ({"cost": execution["cost"], "idx": execution["idx"]} for execution in executions),
            key=lambda row: row["cost"], default=None,
        ) if all_cost_available else None
        source = dict(source)
        source["context_latest"] = executions[-1]["context_tokens"] if executions else 0
        # The shared cache-savings quote does not price the `freehand` runtime, so a
        # computed saving would be a false zero; report savings as unavailable instead.
        source["cache_savings_available"] = False
        state = compat["build_state"](
            source, tot, cost, total_tokens, total_cost, series, executions, trace,
            {"reasoning": reasoning_total, "output": tot["output"],
             "retrieval": tool_data["total_output_tokens"], "coordination": 0},
            analyses, [], min((item["start"] for item in rows if item["start"]), default=0),
            max((item["end"] for item in rows if item["end"]), default=0),
            0, biggest, 0, True, primary_model,
            "Freehand-measured tokens; Token Meter list-price estimate when the model is "
            "priced, otherwise Freehand's own recorded estimate." if complete else
            "This Freehand journal exceeded the read limit or has unmeasured calls, so "
            "session totals are unavailable.",
            {"duration_s": active, "available": bool(intervals),
             "reported_executions": len(executions), "observed_executions": len(intervals),
             "execution_count": len(executions), "basis": "measured"},
            wait_samples, availability=availability,
        )
        state["throughput"] = {"available": False}
        state["token_estimate"] = False
        return state

    def summarize_legacy(self, source, unused=None):
        del unused
        compat = self._require_compatibility()
        rows, complete = self._legacy_executions(source)
        model_cost = defaultdict(float)
        model_tok = defaultdict(int)
        model_stats = {}
        model_daily = {}
        day_cost = defaultdict(float)
        tool_calls = []
        total_cost = 0.0
        total_discount = 0.0
        input_tokens = 0
        output_tokens = 0
        all_cost_available = bool(rows) and complete
        intervals = self._intervals(rows)
        models = set()
        cache_tracker = None
        for item in rows:
            channel = self._channel(source, item)
            model_ref = model_ref_for(item["model"])
            claude = model_ref.provider_id == "anthropic"
            if cache_tracker is None:
                cache_tracker = CacheRequestTracker(
                    "claude" if claude else None,
                    discount_price_list="anthropic" if claude else None,
                    discount_channel=channel,
                )
            usage = self._legacy_usage(item)
            cache_tracker.observe(
                item["end"], item["model"], usage, start_ts=item["start"] or None,
                pricing_provider="claude" if claude else None,
            )
            breakdown, cost_available, _basis = self._price(item, channel)
            value = self._total(breakdown)
            discount = float(getattr(breakdown, "discount_usd", 0.0) or 0.0)
            all_cost_available = all_cost_available and cost_available
            prompt = item["fresh_input"] + item["cache_read"] + item["cache_write"]
            models.add(item["model"])
            if complete:
                input_tokens += prompt
                output_tokens += item["output_tokens"]
                total_cost += value
                total_discount += discount
                model_cost[item["model"]] += value
                model_tok[item["model"]] += prompt + item["output_tokens"]
                compat["add_model_summary"](
                    model_stats, item["model"], usage, value,
                    cost_available=cost_available, discount=discount,
                )
                compat["add_model_daily"](
                    model_daily, item["model"], usage, value, item["end"] or item["start"],
                    cost_available=cost_available, discount=discount,
                )
                stamp = item["end"] or item["start"]
                if stamp:
                    day_cost[time.strftime("%Y-%m-%d", time.localtime(stamp))] += value
            for tool in item["tools"]:
                tool_calls.append({
                    "name": tool["name"], "display": tool["display"],
                    "namespace": tool["namespace"], "kind": tool["kind"],
                    "output_tokens": tool["output_tokens"], "error": tool["error"],
                    "ts": tool.get("end") or tool.get("ts") or item["end"],
                    "skills": list(tool["skills"]),
                })
        if cache_tracker is None:
            cache_tracker = CacheRequestTracker()
        window = _count(source.get("context_window"), MAX_CONTEXT_WINDOW)
        availability = compat["metric_availability"](
            "freehand", cost=all_cost_available, tokens=bool(rows) and complete,
            input_tokens=bool(rows) and complete, output_tokens=bool(rows) and complete,
            cache=bool(rows) and complete,
            throughput=False, context=bool(window and rows), timing=bool(intervals),
            tool_results=any(tool["result_available"] for item in rows for tool in item["tools"]),
        )
        for stats in (*model_stats.values(), *model_daily.values()):
            stats["availability"] = compat["metric_availability"](
                "freehand",
                cost=int(stats.get("cost_covered_executions") or 0) > 0,
                throughput=False, context=False, timing=False, tool_results=False,
            )
        active = merge_execution_intervals(intervals)
        first_ts = min((item["start"] for item in rows if item["start"]), default=0)
        last_ts = max((item["end"] for item in rows if item["end"]), default=0)
        row = compat["summary_row"](
            source, source.get("title"), total_cost, input_tokens + output_tokens,
            len(rows), models, first_ts, last_ts, model_cost, model_tok, day_cost,
            True, {"duration_s": active, "available": bool(intervals), "basis": "measured"},
            input_tokens, output_tokens, model_stats, list(model_daily.values()), [],
            [self._wait_sample(item) for item in rows if item["latency_s"] and item["end"]]
            if complete else [],
            availability, discount_usd=total_discount, cache_request=cache_tracker.facts(),
        )
        row["primary_model"] = max(model_tok, key=model_tok.get) if model_tok else source.get("model")
        latest = rows[-1]["context_tokens"] if rows else 0
        row["context"] = {
            "latest": latest, "window": window or None,
            "latest_pct": (latest / window) if window else None,
            "estimated": False,
        }
        row["_context_samples"] = []
        row["terminal"] = False
        row["token_estimate"] = False
        row["_tool_evidence"] = compat["summarize_tool_evidence"](tool_calls)
        return row

    def deletion_plan(self, source):
        del source
        return DeletionPlan.deny(
            "Freehand owns its session folders; Token Meter keeps them read-only."
        )


class FreehandRuntimeAdapterProxy:
    descriptor = FreehandRuntimeAdapter.descriptor

    def __init__(self, adapter_factory):
        self._adapter_factory = adapter_factory

    def _adapter(self):
        adapter = self._adapter_factory()
        if getattr(adapter, "load", None) is None or getattr(adapter, "discover", None) is None:
            raise TypeError("adapter factory returned an invalid Freehand adapter")
        return adapter

    def discover(self, context):
        return self._adapter().discover(context)

    def discover_legacy(self, context):
        return self._adapter().discover_legacy(context)

    def current_revision(self, source):
        return self._adapter().current_revision(source)

    def load(self, source, detail):
        return self._adapter().load(source, detail)

    def summarize_legacy(self, source, unused=None):
        return self._adapter().summarize_legacy(source, unused)

    def deletion_plan(self, source):
        return self._adapter().deletion_plan(source)
