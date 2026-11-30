"""Rewound Claude Desktop conversations: earlier branches of one desktop chat.

A rewind in the desktop app continues the conversation under a new CLI
session and lists the earlier ones, oldest first, in ``priorCliSessionIds``.
These helpers map those earlier branches to their conversation and load the
branches in order, so copied history counts once.
"""

import os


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
