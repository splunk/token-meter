"""Content-free facts about Claude agents: role, launch mode, effort, and own models.

The free-text side (task names and prompts) lives in ``claude_subagent_text``.
"""

import json
import re
from collections import defaultdict


def turn_effort(value):
    """A short lowercase effort level such as ``high``, or "" when the turn has none."""
    if not isinstance(value, str):
        return ""
    value = value.strip().lower()
    return value if value.isalpha() and len(value) <= 12 else ""


_SUBAGENT_ROLE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:-]{0,63}$")
_SUBAGENT_META_MAX_BYTES = 64 * 1024


def subagent_meta(path):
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
        "effort": turn_effort(meta.get("effort")),
    }


def dominant_effort(messages):
    """The effort most turns of one agent ran at, "" when no turn records one."""
    counts = defaultdict(int)
    for message in messages:
        effort = message.get("effort") or ""
        if effort:
            counts[effort] += 1
    if not counts:
        return ""
    return max(sorted(counts), key=lambda effort: counts[effort])


def own_models(messages):
    """``(latest, distinct)`` models one agent's own turns reported, first-seen order.

    A child never inherits the parent's model for display.
    """
    names = [
        name for name in (str(message.get("model") or "") for message in messages)
        if name and name != "<synthetic>"
    ]
    return (names[-1] if names else None), list(dict.fromkeys(names))[:4]


def agent_identity(messages, path, depth, session_model):
    """Role, effort, launch mode, and models for one agent record; depth 0 is the main session."""
    meta = subagent_meta(path) if depth else {}
    latest, models = own_models(messages)
    return {
        "role": meta.get("role") or None,
        "effort": dominant_effort(messages) or meta.get("effort") or None,
        "launch": meta.get("launch"),
        "model": latest if depth else session_model,
        "models": models,
    }
