"""Local-display-only task text for Claude child runs.

Everything here reads free text (a subagent's launch name and description and
its opening prompt). It is served to the local dashboard on request only and
must never enter summaries, caches, aggregates, the MCP interface, the menu
bar, or telemetry.
"""

import glob
import hashlib
import json
import os
from pathlib import Path


_SUBAGENT_META_MAX_BYTES = 64 * 1024
def claude_child_agent_id(source_id, path):
    """The opaque id of one child trace, stable for its root session and path."""
    digest = hashlib.sha256(
        ("claude-agent-v1\0{}\0{}".format(
            source_id or "", path,
        )).encode("utf-8", "surrogatepass")
    ).hexdigest()[:24]
    return "claude-agent:" + digest


_SUBAGENT_PROMPT_MAX_CHARS = 4000
_SUBAGENT_PROMPT_SCAN_LINES = 40
_SUBAGENT_PROMPT_SCAN_BYTES = 512 * 1024
_SUBAGENT_TITLE_MAX_CHARS = 160


def _single_line(value, limit):
    return " ".join(str(value or "").split())[:limit]


def _first_prompt_text(path):
    """The opening user prompt of one subagent trace, or "" when none is found."""
    try:
        with open(path, "rb") as handle:
            budget = _SUBAGENT_PROMPT_SCAN_BYTES
            for _ in range(_SUBAGENT_PROMPT_SCAN_LINES):
                line = handle.readline(budget)
                if not line:
                    break
                budget -= len(line)
                try:
                    row = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(row, dict) or row.get("type") != "user":
                    continue
                if row.get("isMeta"):
                    continue
                content = (row.get("message") or {}).get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    text = "\n".join(
                        block.get("text") or "" for block in content
                        if isinstance(block, dict) and block.get("type") == "text"
                    )
                    if text.strip():
                        return text
                if budget <= 0:
                    break
    except OSError:
        return ""
    return ""


def _prompt_first_line(prompt):
    """The first prose line of a prompt, skipping markup lines such as ``<tag>``."""
    for line in str(prompt or "").splitlines():
        line = line.strip().lstrip("#>*- ").strip()
        if line and not line.startswith("<"):
            return _single_line(line, _SUBAGENT_TITLE_MAX_CHARS)
    return ""


def subagent_display_title(name, description, prompt_line):
    """Pick the most specific short title for a child run.

    The launch description is written to summarize the task, so it wins when it
    has at least three words. Otherwise the candidate with the most words wins,
    preferring name, then description, then the prompt's first line on ties.
    """
    description = _single_line(description, _SUBAGENT_TITLE_MAX_CHARS)
    if len(description.split()) >= 3:
        return description
    candidates = [
        _single_line(name, _SUBAGENT_TITLE_MAX_CHARS), description,
        _single_line(prompt_line, _SUBAGENT_TITLE_MAX_CHARS),
    ]
    best = ""
    for candidate in candidates:
        if len(candidate.split()) > len(best.split()):
            best = candidate
    return best


def subagent_task_text(path):
    """Local-display-only task text for one subagent trace.

    This reads free text (the launch name and description from the
    ``.meta.json`` sidecar and the opening prompt). It is served only to the
    local dashboard on request and must never enter summaries, caches,
    aggregates, the MCP interface, the menu bar, or telemetry.
    """
    path = str(path or "")
    meta = {}
    if path.endswith(".jsonl"):
        try:
            with open(path[:-len(".jsonl")] + ".meta.json", "rb") as handle:
                raw = handle.read(_SUBAGENT_META_MAX_BYTES + 1)
            if len(raw) <= _SUBAGENT_META_MAX_BYTES:
                loaded = json.loads(raw.decode("utf-8"))
                meta = loaded if isinstance(loaded, dict) else {}
        except (OSError, UnicodeDecodeError, ValueError):
            meta = {}
    name = meta.get("name") if isinstance(meta.get("name"), str) else ""
    description = (
        meta.get("description")
        if isinstance(meta.get("description"), str) else ""
    )
    prompt = _first_prompt_text(path)
    prompt_line = _prompt_first_line(prompt)
    return {
        "title": subagent_display_title(name, description, prompt_line),
        "name": _single_line(name, _SUBAGENT_TITLE_MAX_CHARS),
        "description": " ".join(description.split())[:1000],
        "prompt": prompt.strip()[:_SUBAGENT_PROMPT_MAX_CHARS],
        "prompt_truncated": len(prompt.strip()) > _SUBAGENT_PROMPT_MAX_CHARS,
    }


def subagent_task_texts(source, max_agents=100):
    """Task text keyed by child agent id for one Claude root session."""
    if not isinstance(source, dict) or source.get("provider") != "claude":
        return {}
    main_path = str(source.get("path") or "")
    if not main_path.endswith(".jsonl"):
        return {}
    # Children of this root always live under its own ``<session>/subagents``.
    paths = glob.glob(
        os.path.join(
            glob.escape(os.path.splitext(main_path)[0]), "subagents", "**",
            "*.jsonl",
        ),
        recursive=True,
    )
    result = {}
    for path in sorted(str(path) for path in paths):
        if Path(path).parent.name != "subagents":
            continue
        if len(result) >= max_agents:
            break
        text = subagent_task_text(path)
        if text["title"] or text["prompt"]:
            result[claude_child_agent_id(source.get("id"), path)] = text
    return result
