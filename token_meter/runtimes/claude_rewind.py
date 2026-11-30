"""Rewound Claude Desktop conversations: earlier branches of one desktop chat.

A rewind in the desktop app continues the conversation under a new CLI
session and lists the earlier ones, oldest first, in ``priorCliSessionIds``.
These helpers map those earlier branches to their conversation and load the
branches in order. The current branch loads whole and last, and an earlier
branch keeps only the rows no later branch copied, so copied history counts
once and the live line of the conversation stays contiguous and last.
"""

import json
import os

_ZEROED_CACHE = {}


def index_prior_branches(row, candidate, cli_id, rewound):
    """Record ``row``'s earlier branches in ``rewound`` as {id: (claim, entry)}.

    When two desktop records list the same earlier branch, the most recently
    active record keeps it.
    """
    prior_ids = row.get("priorCliSessionIds")
    claim = (candidate["last_activity_ms"], candidate["metadata_mtime"])
    for rank, prior_id in enumerate(prior_ids if isinstance(prior_ids, list) else ()):
        if not isinstance(prior_id, str) or not prior_id or prior_id == cli_id:
            continue
        previous = rewound.get(prior_id)
        if previous and claim <= previous[0]:
            continue
        # The record's activity belongs to its current branch, so an earlier
        # branch's activity comes from its own trace only.
        rewound[prior_id] = (claim, {
            **candidate,
            "cli_session_id": prior_id,
            "rewound_into": cli_id,
            "rewind_rank": rank,
            "last_activity_ms": 0,
            "metadata_mtime": 0.0,
        })


def add_prior_branches(result, rewound):
    """Add earlier branches; a session current in some desktop record keeps it."""
    for prior_id, (_claim, entry) in rewound.items():
        result.setdefault(prior_id, entry)


def branch_paths(records):
    """Main trace paths of a rewound group: earlier branches oldest first, then current."""
    if not any(record.get("desktop_rewound_into") for record in records):
        return ()
    ordered = sorted(
        records,
        key=lambda record: (
            not record.get("desktop_rewound_into"),
            int(record.get("desktop_rewind_rank") or 0),
            str(record.get("path") or ""),
        ),
    )
    return tuple(dict.fromkeys(
        str(record["path"]) for record in ordered if record.get("path")
    ))


def rewind_fields(records):
    """Private fields for a merged rewound group: branch order and earlier IDs."""
    branches = branch_paths(records)
    if not branches:
        return {}
    return {
        "_branch_paths": branches,
        "_rewound_ids": tuple(sorted(
            str(record["id"]) for record in records
            if record.get("desktop_rewound_into") and record.get("id")
        )),
    }


def branch_ordered_paths(paths, branches, order_paths):
    """Each branch's main trace and its own subagents, branch by branch."""
    remaining = {str(path) for path in paths if path}
    ordered = []
    for branch in branches:
        branch = str(branch)
        prefix = os.path.splitext(branch)[0] + os.sep
        owned = [path for path in remaining if path == branch or path.startswith(prefix)]
        ordered.extend(order_paths(owned, main_path=branch))
        remaining.difference_update(owned)
    return (*ordered, *order_paths(remaining))


def branch_of(path, branches):
    """Index of the branch that owns ``path`` (its main trace or a subagent)."""
    path = str(path)
    for index, branch in enumerate(branches):
        branch = str(branch)
        if path == branch or path.startswith(os.path.splitext(branch)[0] + os.sep):
            return index
    return None


def later_copies(path, branches, row_ids):
    """Row UUIDs and message IDs that a branch after ``path``'s branch copied.

    ``row_ids(paths)`` returns ``(uuids, message_ids, ...)`` for those traces.
    """
    index = branch_of(path, branches)
    if index is None or index + 1 >= len(branches):
        return set(), set()
    found = row_ids(tuple(str(branch) for branch in branches[index + 1:]))
    return found[0], found[1]


def _usage_total(row):
    message = row.get("message") if isinstance(row, dict) else None
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict):
        return 0
    return sum(value for value in usage.values() if isinstance(value, int))


def _zeroed_messages(path):
    """Assistant message IDs in ``path`` whose every row reports zero usage."""
    try:
        stat = os.stat(path)
    except OSError:
        return frozenset()
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = _ZEROED_CACHE.get(path)
    if cached and cached[0] == signature:
        return cached[1]
    paid, seen = set(), set()
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if '"assistant"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                message = row.get("message") if isinstance(row, dict) else None
                if row.get("type") != "assistant" or not isinstance(message, dict):
                    continue
                message_id = message.get("id")
                if message_id:
                    seen.add(str(message_id))
                    if _usage_total(row):
                        paid.add(str(message_id))
    except (OSError, UnicodeDecodeError):
        return frozenset()
    zeroed = frozenset(seen - paid)
    _ZEROED_CACHE[path] = (signature, zeroed)
    return zeroed


def keeps_paid_original(row, path, branches, message_id):
    """True when a later branch copied this paid reply with its usage zeroed.

    The earlier row then stays; merging by message ID keeps its paid usage.
    """
    if not message_id or not _usage_total(row):
        return False
    index = branch_of(path, branches)
    if index is None:
        return False
    return any(
        message_id in _zeroed_messages(str(branch)) for branch in branches[index + 1:]
    )
