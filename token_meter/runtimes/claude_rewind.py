"""Rewound Claude Desktop conversations: earlier branches of one desktop chat.

A rewind in the desktop app continues the conversation under a new CLI
session and lists the earlier ones, oldest first, in ``priorCliSessionIds``.
These helpers map those earlier branches to their conversation and load the
branches in order. The current branch loads whole and last, and an earlier
branch keeps only the rows no later branch copied, so copied history counts
once and the live line of the conversation stays contiguous and last. A paid
reply whose later copy reports no usage hands its usage to that copy.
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
    claim = _claim(candidate)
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


def _claim(entry):
    return (entry.get("last_activity_ms") or 0, entry.get("metadata_mtime") or 0)


def add_prior_branches(result, rewound):
    """Add earlier branches to the index.

    A session that is current in another chat's record keeps that record. When
    the record that holds it as current is an older copy of the same chat (the
    chat's record in another data root, from before the rewind), the newer
    record that lists it as an earlier branch wins.
    """
    for prior_id, (claim, entry) in rewound.items():
        current = result.get(prior_id)
        if current is None:
            result[prior_id] = entry
        elif (
            current.get("desktop_session_id") == entry.get("desktop_session_id")
            and _claim(current) < claim
        ):
            result[prior_id] = {
                **entry, "displaced_metadata_path": current.get("metadata_path"),
            }


def branch_paths(records, current=""):
    """Main trace paths of a rewound group: earlier branches oldest first,
    then any other copies, then ``current``, the canonical trace."""
    if not any(record.get("desktop_rewound_into") for record in records):
        return ()
    current = str(current or "")
    ordered = sorted(
        records,
        key=lambda record: (
            str(record.get("path") or "") == current,
            not record.get("desktop_rewound_into"),
            int(record.get("desktop_rewind_rank") or 0),
            str(record.get("path") or ""),
        ),
    )
    return tuple(dict.fromkeys(
        str(record["path"]) for record in ordered if record.get("path")
    ))


def rewind_fields(records, current=""):
    """Private fields for a merged rewound group: branch order and earlier IDs."""
    branches = branch_paths(records, current)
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
    """What branches after ``path``'s branch copied: (uuids, message IDs, zeroed IDs).

    ``row_ids(paths)`` returns ``(uuids, message_ids, ...)`` for those traces;
    zeroed IDs are copied replies whose later copy reports no usage.
    """
    index = branch_of(path, branches)
    if index is None or index + 1 >= len(branches):
        return set(), set(), frozenset()
    later = tuple(str(branch) for branch in branches[index + 1:])
    found = row_ids(later)
    zeroed = frozenset().union(*(_zeroed_messages(branch) for branch in later))
    return found[0], found[1], zeroed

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


def copied_later(row, message_id, copied, carried):
    """True when a later branch holds this row; ``copied`` is ``later_copies``.

    A later branch's copy keeps the row, identical or not. Otherwise the row
    may take usage its zeroed copy lost (see ``carry_paid_usage``).
    """
    if copied and (
        str(row.get("uuid") or "") in copied[0] or message_id in copied[1]
    ):
        carry_paid_usage(row, message_id, copied[2], carried)
        return True
    if carried:
        carry_paid_usage(row, message_id, None, carried)
    return False


def carry_paid_usage(row, message_id, zeroed, carried):
    """Move a skipped earlier reply's paid usage onto its zeroed later copy.

    Called for each row: an earlier copied row (``zeroed`` set) records its
    usage; a later row with no usage of its own takes the recorded usage, so
    the reply keeps the current branch's position and owner and is paid once.
    """
    if not message_id:
        return
    message = row.get("message")
    total = _usage_total(row)
    if zeroed is not None:
        previous = carried.get(message_id)
        if total and message_id in zeroed and (
            previous is None
            or _output(message["usage"]) >= _output(previous)
        ):
            carried[message_id] = message["usage"]
    elif not total and message_id in carried:
        row["message"] = {**message, "usage": carried[message_id]}


def _output(usage):
    value = usage.get("output_tokens") if isinstance(usage, dict) else 0
    return value if isinstance(value, int) else 0


def prune_zeroed(live_paths):
    """Forget traces that are no longer discovered."""
    for path in set(_ZEROED_CACHE) - set(live_paths):
        _ZEROED_CACHE.pop(path, None)
