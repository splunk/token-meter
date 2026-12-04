"""Runtime inventory checks used when reconciling the local API session feed."""

import contextlib
import os
import sqlite3
import time


def filesystem_available(runtime, scopes):
    """Return whether the bounded discovery roots for a runtime are readable."""
    if runtime not in scopes:
        return False
    deadline = time.monotonic() + 0.25
    visited = 0

    def unreadable(error):
        raise error

    for root, depth in scopes[runtime]:
        if not root:
            continue
        try:
            os.stat(root)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        try:
            for directory, children, _files in os.walk(root, onerror=unreadable):
                visited += 1
                if visited > 4096 or time.monotonic() > deadline:
                    return False
                current_depth = os.path.relpath(directory, root).count(os.sep) + (directory != root)
                if depth is not None and current_depth >= depth:
                    children.clear()
        except OSError:
            return False
    return True


def confirm_absence(runtime, missing_ids, *, filesystem_available, legacy_discover,
                    session_id, opaque_id, opencode_adapter, hermes_adapter):
    """Confirm candidate removals against a fresh, read-only runtime inventory."""
    if runtime not in ("opencode", "hermes"):
        if not filesystem_available(runtime):
            return False
        try:
            sources = legacy_discover(runtime)
            return not any(session_id(source) in missing_ids for source in sources)
        except (KeyError, OSError, sqlite3.Error):
            return False

    adapter = opencode_adapter() if runtime == "opencode" else hermes_adapter()
    try:
        adapter.database_path.stat()
        if runtime == "opencode":
            records = adapter._query_source_records()
            if records is None:
                return False
            ids = (row["id"] for row in records)
        else:
            with contextlib.closing(adapter._connection(timeout=0.1)) as db:
                order = " ORDER BY last_activity_at DESC" if "last_activity_at" in {
                    row[1] for row in db.execute("PRAGMA table_info(sessions)")
                } else " ORDER BY id"
                ids = [row[0] for row in db.execute("SELECT id FROM sessions" + order + " LIMIT 2000")]
        return not any(opaque_id("tm_s", runtime, str(raw_id or "").strip()) in missing_ids
                       for raw_id in ids)
    except FileNotFoundError:
        return True
    except (OSError, sqlite3.Error):
        return False
