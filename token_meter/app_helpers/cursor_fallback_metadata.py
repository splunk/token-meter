"""Read-only fallback metadata for Cursor sessions without composerHeaders.

After the agent-host-daemon rebrand Cursor stopped writing composer headers
for new sessions. The adapter still needs a title, project, and model to
label each transcript, so these helpers recover the identity-only metadata
from three sibling sources, all opened strictly read-only:

* ``<agent_host>/sessions/<sid>/meta.json`` — session envelope
* ``<cursor_home>/chats/<hex>/<sid>/meta.json`` and ``store.db`` ``meta`` table
* ``<cursor_home>/ai-tracking/ai-code-tracking.db`` — conversation → model

The helpers never read prompt, response, tool, or blob payloads; the recovered
rows carry only identity, timing, and a boolean ``fallback`` flag so the
runtime adapter can gate pricing and content availability on cost_available.
"""

from __future__ import annotations

import contextlib
import glob
import json
import os
import re
import sqlite3
from pathlib import Path


CURSOR_MODEL_ID_RE = re.compile(r"[a-z0-9][a-z0-9.\-]{0,63}")
CURSOR_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,63}")
_CURSOR_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _env_path(env, default):
    return os.path.abspath(os.path.expanduser(os.environ.get(env) or default))


def default_cursor_paths(cursor_state_db, cursor_request_logs):
    """Return every CURSOR_* path app.py exposes, resolved with env overrides."""
    home = _env_path("CURSOR_HOME", "~/.cursor")
    agent_home = _env_path("CURSOR_AGENT_HOST_HOME", "~/.grok/agent-host-daemon")
    return {
        "CURSOR_HOME": home,
        "CURSOR_PROJECTS": os.path.join(home, "projects"),
        "CURSOR_STATE_DB": _env_path("CURSOR_STATE_DB", cursor_state_db),
        "CURSOR_REQUEST_LOGS": _env_path("CURSOR_REQUEST_LOGS", cursor_request_logs),
        "CURSOR_AGENT_HOST_HOME": agent_home,
        "CURSOR_AGENT_HOST_PROJECTS": os.path.join(agent_home, "projects"),
        "CURSOR_AGENT_HOST_SESSIONS": os.path.join(agent_home, "sessions"),
        "CURSOR_CHATS_ROOT": os.path.join(home, "chats"),
        "CURSOR_AI_TRACKING_DB": os.path.join(home, "ai-tracking", "ai-code-tracking.db"),
    }


_CURSOR_PATH_DEFAULT = object()


def build_cursor_adapter(defaults, cache, adapter_cls, *, max_cached=8,
                          project_resolver, project_decoder, compatibility, path_cache,
                          **selectors):
    """Resolve, cache, and return a :class:`CursorRuntimeAdapter` instance.

    The adapter is keyed by every resolved path, so a scoped test cannot share
    an adapter with the default one.
    """
    r = resolve_cursor_adapter_args(defaults, **selectors)
    key = r["key"]
    adapter = cache.get(key)
    if adapter is None:
        adapter = adapter_cls(
            *r["primary"], project_resolver=project_resolver,
            project_decoder=project_decoder, compatibility=compatibility,
            path_cache=path_cache, extra_projects_roots=r["extras"],
            agent_host_sessions=r["agent_host_sessions"],
            chats_root=r["chats_root"], ai_tracking_db=r["ai_tracking_db"])
        cache[key] = adapter
        if len(cache) > max_cached:
            oldest = next(iter(cache))
            if oldest != key:
                cache.pop(oldest, None)
    return adapter


def resolve_cursor_adapter_args(defaults, projects_root=None, database_path=None,
                                 request_logs=None,
                                 extra_projects_roots=_CURSOR_PATH_DEFAULT,
                                 agent_host_sessions=_CURSOR_PATH_DEFAULT,
                                 chats_root=_CURSOR_PATH_DEFAULT,
                                 ai_tracking_db=_CURSOR_PATH_DEFAULT):
    """Resolve a cache key and ctor args for :class:`CursorRuntimeAdapter`.

    ``defaults`` is anything ``getattr`` works on (a module or namespace) and
    carries the module-level ``CURSOR_*`` fallbacks. Scoping any primary path
    nulls the secondary defaults so they do not fall through to the user's
    real ``~/.grok`` or ``~/.cursor`` directories.
    """
    scoped = any(x is not None for x in (projects_root, database_path, request_logs))
    _d = lambda v, k: (None if scoped else getattr(defaults, k)) if v is _CURSOR_PATH_DEFAULT else v
    extras_in = _d(extra_projects_roots, "CURSOR_AGENT_HOST_PROJECTS")
    if extras_in is not None and not isinstance(extras_in, (list, tuple)):
        extras_in = (extras_in,)
    _abs = lambda v: os.path.abspath(os.path.expanduser(str(v))) if v else ""
    primary = tuple(_abs(p) for p in (
        projects_root or defaults.CURSOR_PROJECTS,
        database_path or defaults.CURSOR_STATE_DB,
        request_logs or defaults.CURSOR_REQUEST_LOGS))
    extras = tuple(_abs(r) for r in (extras_in or ()) if str(r or "").strip())
    secondary = tuple(_abs(v) for v in (
        _d(agent_host_sessions, "CURSOR_AGENT_HOST_SESSIONS"),
        _d(chats_root, "CURSOR_CHATS_ROOT"),
        _d(ai_tracking_db, "CURSOR_AI_TRACKING_DB")))
    return {
        "key": primary + (extras,) + secondary, "primary": primary, "extras": extras,
        "agent_host_sessions": secondary[0] or None,
        "chats_root": secondary[1] or None,
        "ai_tracking_db": secondary[2] or None,
    }

_FALLBACK_ROW_TEMPLATE = {
    "parent_id": "",
    "role": "",
    "workspace_id": "",
    "created_at": 0,
    "updated_at": 0,
    "checkpoint_at": 0,
    "archived": False,
    "is_subagent": False,
    "title": "",
    "project": "",
    "model": "unknown",
    "fallback": True,
}


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _compact(value, limit=90):
    text = str(value or "").strip()
    return text[:limit]


def _read_json_object(path):
    """Load one JSON object from a fallback metadata file; empty on failure."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


_MAX_STORE_DB_VALUE_BYTES = 256 * 1024


def _decode_store_db_value(raw):
    """Decode a Cursor ``store.db`` meta value that may be JSON or hex JSON.

    Hex decoding is capped at 256 KiB so a pathological ``meta`` blob cannot
    cost a full hex + UTF-8 round trip before the subsequent ``json.loads``
    rejects it.
    """
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, bytes):
        if len(raw) > _MAX_STORE_DB_VALUE_BYTES:
            return None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = bytes.fromhex(raw.decode("ascii", "ignore")).decode("utf-8")
            except (UnicodeDecodeError, ValueError):
                return None
    elif isinstance(raw, str):
        if len(raw) > _MAX_STORE_DB_VALUE_BYTES:
            return None
        text = raw.strip()
        if text and _CURSOR_HEX_RE.fullmatch(text) and len(text) % 2 == 0:
            try:
                text = bytes.fromhex(text).decode("utf-8")
            except (UnicodeDecodeError, ValueError):
                pass
    else:
        return None
    try:
        return json.loads(text)
    except (ValueError, json.JSONDecodeError):
        return None


def fallback_metadata_paths(agent_host_sessions, chats_root, path_glob=None):
    """List concrete fallback metadata files for a stable cache signature.

    ``path_glob`` lets a caller pass a short-lived glob cache (for example
    ``BoundedPathCache.paths``) so this routine runs at most once per TTL
    across all adapter callers that share the same cache.
    """
    if path_glob is None:
        path_glob = glob.glob
    paths = []
    if agent_host_sessions and os.path.isdir(str(agent_host_sessions)):
        paths.extend(path_glob(str(Path(agent_host_sessions) / "*" / "meta.json")))
    if chats_root and os.path.isdir(str(chats_root)):
        paths.extend(path_glob(str(Path(chats_root) / "*" / "*" / "meta.json")))
        paths.extend(path_glob(str(Path(chats_root) / "*" / "*" / "store.db")))
    return sorted(paths)


def _row_for(rows, session_id):
    row = rows.get(session_id)
    if row is None:
        row = dict(_FALLBACK_ROW_TEMPLATE)
        rows[session_id] = row
    return row


def _ingest_session_meta(rows, path):
    directory = os.path.dirname(path)
    session_id = os.path.basename(directory)
    if not CURSOR_SESSION_ID_RE.fullmatch(session_id):
        return
    data = _read_json_object(path)
    if not data:
        return
    row = _row_for(rows, session_id)
    row["created_at"] = row["created_at"] or _safe_int(data.get("createdAtMs"))
    row["updated_at"] = row["updated_at"] or _safe_int(data.get("updatedAtMs"))
    if not row["archived"] and bool(data.get("isArchived")):
        row["archived"] = True
    if not row["title"]:
        title_value = data.get("title") or data.get("name")
        if isinstance(title_value, str):
            row["title"] = _compact(title_value)
    if not row["project"]:
        workspace_paths = data.get("workspacePaths")
        if isinstance(workspace_paths, list):
            for value in workspace_paths:
                if isinstance(value, str) and value.strip():
                    row["project"] = value.strip()
                    break
        cwd = data.get("cwd")
        if not row["project"] and isinstance(cwd, str) and cwd.strip():
            row["project"] = cwd.strip()


def _read_store_db_meta(path):
    """Decode one Cursor chat ``store.db`` ``meta`` table (JSON or hex JSON)."""
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
    except (OSError, ValueError):
        return {}
    result = {}
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as connection:
            connection.execute("PRAGMA query_only = ON")
            try:
                rows = connection.execute("SELECT key, value FROM meta").fetchall()
            except sqlite3.Error:
                return result
    except (OSError, sqlite3.Error):
        return result
    for _key, raw in rows or ():
        decoded = _decode_store_db_value(raw)
        if not isinstance(decoded, dict):
            continue
        if not result.get("name"):
            for field in ("name", "title"):
                value = decoded.get(field)
                if isinstance(value, str) and value.strip():
                    result["name"] = value.strip()
                    break
        if not result.get("created_at"):
            for field in ("createdAtMs", "createdAt"):
                value = decoded.get(field)
                if isinstance(value, (int, float)) and value > 0:
                    result["created_at"] = int(value)
                    break
        if not result.get("mode") and isinstance(decoded.get("mode"), str):
            result["mode"] = decoded["mode"].strip()
        if not result.get("agent_id") and isinstance(decoded.get("agentId"), str):
            result["agent_id"] = decoded["agentId"].strip()
    return result


def _ingest_store_db(rows, path):
    directory = os.path.dirname(path)
    session_id = os.path.basename(directory)
    if not CURSOR_SESSION_ID_RE.fullmatch(session_id):
        return
    recovered = _read_store_db_meta(path)
    if not recovered:
        return
    row = _row_for(rows, session_id)
    if not row["title"] and recovered.get("name"):
        row["title"] = _compact(recovered["name"])
    if not row["created_at"]:
        row["created_at"] = _safe_int(recovered.get("created_at"))


def fallback_bulk_signature(agent_host_sessions, chats_root, file_signature):
    """Collect per-file fingerprints for the fallback metadata roots.

    One ``os.scandir`` per root plus one ``stat`` per candidate meta.json or
    store.db inside, so an in-place rewrite of a session's meta.json still
    changes the signature. This replaces the old ``glob`` + per-path
    ``getmtime`` loop with ``scandir``-driven iteration, which readdir-batches
    the directory walk and skips directories that don't hold the files we
    care about.

    ``file_signature`` is passed in so the adapter's cached ``(st_mtime_ns,
    st_size)`` helper is reused and tests can observe the exact per-file
    stats that drive invalidation.
    """
    parts = []
    if agent_host_sessions:
        entries = []
        try:
            with os.scandir(str(agent_host_sessions)) as sessions:
                for session in sessions:
                    try:
                        if not session.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    meta = os.path.join(session.path, "meta.json")
                    sig = file_signature(meta)
                    if sig == ("0", "0"):
                        continue
                    entries.append((session.name, "meta.json", sig[0], sig[1]))
        except OSError:
            pass
        entries.sort()
        parts.append(("sessions", tuple(entries)))
    if chats_root:
        entries = []
        try:
            with os.scandir(str(chats_root)) as buckets:
                for bucket in buckets:
                    try:
                        if not bucket.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    try:
                        with os.scandir(bucket.path) as sessions:
                            for session in sessions:
                                try:
                                    if not session.is_dir(follow_symlinks=False):
                                        continue
                                except OSError:
                                    continue
                                for name in ("meta.json", "store.db"):
                                    sig = file_signature(
                                        os.path.join(session.path, name),
                                    )
                                    if sig == ("0", "0"):
                                        continue
                                    entries.append(
                                        (bucket.name, session.name, name,
                                         sig[0], sig[1]),
                                    )
                    except OSError:
                        continue
        except OSError:
            pass
        entries.sort()
        parts.append(("chats", tuple(entries)))
    return tuple(parts)


def chat_session_dir_index(chats_root):
    """Build a ``{session_id: chat_session_dir}`` index under ``chats_root``."""
    index = {}
    if not chats_root:
        return index
    try:
        with os.scandir(str(chats_root)) as buckets:
            for bucket in buckets:
                try:
                    if not bucket.is_dir(follow_symlinks=False):
                        continue
                    with os.scandir(bucket.path) as sessions:
                        for entry in sessions:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                            name = entry.name
                            if CURSOR_SESSION_ID_RE.fullmatch(name):
                                index.setdefault(name, entry.path)
                except OSError:
                    continue
    except OSError:
        pass
    return index


def ai_tracking_models(ai_tracking_db):
    """Map Cursor conversation IDs to the latest observed model id, read-only.

    SQLite reduces each of ``ai_code_hashes``, ``tracked_file_content`` and
    ``ai_deleted_files`` with ``MAX(createdAt) GROUP BY conversationId`` so a
    multi-table merge over tens of thousands of rows never materializes a
    full Python-side result set; only one (conversationId, model, createdAt)
    tuple per session reaches Python. We then pick the newest createdAt
    across the three tables so a model change made in a later table wins.
    """
    if not ai_tracking_db or not os.path.exists(ai_tracking_db):
        return {}
    try:
        uri = Path(ai_tracking_db).resolve().as_uri() + "?mode=ro"
    except (OSError, ValueError):
        return {}
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as connection:
            connection.execute("PRAGMA query_only = ON")
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
            except sqlite3.Error:
                return {}
            latest = {}
            for table in ("ai_code_hashes", "tracked_file_content", "ai_deleted_files"):
                if table not in tables:
                    continue
                try:
                    cursor_rows = connection.execute(
                        "SELECT conversationId, model, MAX(createdAt) FROM "
                        + table +
                        " WHERE conversationId IS NOT NULL AND model IS NOT NULL"
                        " GROUP BY conversationId"
                    ).fetchall()
                except sqlite3.Error:
                    continue
                for conversation_id, model, created_at in cursor_rows:
                    session_id = str(conversation_id or "")
                    if not CURSOR_SESSION_ID_RE.fullmatch(session_id):
                        continue
                    model_value = str(model or "").strip().lower()
                    if (not model_value
                            or not CURSOR_MODEL_ID_RE.fullmatch(model_value)):
                        continue
                    try:
                        ts = float(created_at or 0)
                    except (TypeError, ValueError, OverflowError):
                        ts = 0.0
                    previous = latest.get(session_id)
                    if previous is None or ts >= previous[0]:
                        latest[session_id] = (ts, model_value)
    except (OSError, sqlite3.Error):
        return {}
    return {session_id: info[1] for session_id, info in latest.items()}


def fallback_metadata_index(agent_host_sessions, chats_root, ai_tracking_db,
                            paths=None, path_glob=None, ai_models=None):
    """Recover identity-only metadata for sessions missing composerHeaders.

    Agent-host-daemon sessions, Cursor chats folders, and the AI code tracking
    database are opened read-only. Prompt, response, tool payload, and blob
    content are never read; the recovered row carries only identity and
    timing metadata.

    ``ai_models`` lets the caller inject a pre-computed conversation->model
    map (typically cached by signature) so this routine never re-runs the
    ``ai-code-tracking.db`` reduction when nothing changed.
    """
    rows = {}
    if paths is None:
        paths = fallback_metadata_paths(
            agent_host_sessions, chats_root, path_glob=path_glob,
        )
    for path in paths:
        if path.endswith(os.sep + "meta.json") or path.endswith("/meta.json"):
            _ingest_session_meta(rows, path)
        elif path.endswith(os.sep + "store.db") or path.endswith("/store.db"):
            _ingest_store_db(rows, path)
    if ai_models is None:
        ai_models = ai_tracking_models(ai_tracking_db)
    for session_id, model in ai_models.items():
        row = rows.get(session_id)
        if row and (not row.get("model") or row["model"] == "unknown"):
            row["model"] = model
    return rows


def session_fallback_revision(session_id, agent_host_sessions, chat_dir,
                              ai_tracking_db, file_signature):
    """Return a stable revision digest of fallback metadata for one session.

    An all-``("0","0")`` signature means no fallback files exist for that
    session; the empty string collapses that into "nothing to invalidate on"
    for downstream consumers.
    """
    session_id = str(session_id or "")
    if not session_id or not CURSOR_SESSION_ID_RE.fullmatch(session_id):
        return ""
    candidates = []
    if agent_host_sessions:
        candidates.append(str(Path(agent_host_sessions) / session_id / "meta.json"))
    if chat_dir:
        candidates.append(os.path.join(chat_dir, "meta.json"))
        candidates.append(os.path.join(chat_dir, "store.db"))
    if ai_tracking_db:
        candidates.append(ai_tracking_db)
        candidates.append(ai_tracking_db + "-wal")
    if not candidates:
        return ""
    signatures = [file_signature(path) for path in candidates]
    if all(signature == ("0", "0") for signature in signatures):
        return ""
    import hashlib
    return hashlib.sha256(
        repr(sorted(signatures)).encode("utf-8", errors="replace")
    ).hexdigest()


class CursorFallbackCache:
    """Short-TTL cache for the fallback bulk + ai-tracking signatures.

    Dashboard refresh, menubar tick, and MCP summaries call ``metadata_index``
    and ``_session_fallback_revision`` many times within one polling window.
    Each signature gets its own freshness timer so recomputing one never
    silently refreshes the other: ``bulk()`` must not extend ``ai()``'s TTL
    (or vice versa), or in-session ``ai-code-tracking.db`` writes would be
    hidden until the next ``reset_metadata_cache()`` call.
    """

    def __init__(self, ttl_seconds=2.0, clock=None):
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._bulk = None
        self._bulk_computed_at = 0.0
        self._ai = None
        self._ai_computed_at = 0.0

    def _now(self):
        if self._clock is not None:
            return float(self._clock())
        import time
        return time.monotonic()

    def bulk(self, agent_host_sessions, chats_root, file_signature):
        now = self._now()
        if (self._bulk is not None
                and 0 <= now - self._bulk_computed_at < self.ttl_seconds):
            return self._bulk
        self._bulk = fallback_bulk_signature(
            agent_host_sessions, chats_root, file_signature,
        )
        self._bulk_computed_at = now
        return self._bulk

    def ai(self, ai_tracking_db, file_signature):
        now = self._now()
        if (self._ai is not None
                and 0 <= now - self._ai_computed_at < self.ttl_seconds):
            return self._ai
        if not ai_tracking_db:
            signature = ()
        else:
            signature = (
                file_signature(ai_tracking_db),
                file_signature(ai_tracking_db + "-wal"),
            )
        self._ai = signature
        self._ai_computed_at = now
        return self._ai

    def reset(self):
        self._bulk = None
        self._bulk_computed_at = 0.0
        self._ai = None
        self._ai_computed_at = 0.0
