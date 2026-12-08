"""Durable, coalesced changes to the local API's session inventory."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from typing import NamedTuple

from token_meter.web.read_projections import session_summary, timestamp


ACTIVE_SECONDS = 90
ABSENCE_RETRY_SECONDS = 15
MAX_CHANGES = 10_000
RETENTION_SECONDS = 30 * 86400
PAGE_BYTES = 60 * 1024
TOKEN_PATTERN = re.compile(r"([a-f0-9]{32})\.([0-9]{1,19})\.([a-f0-9]{32})")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()



class ApiError(ValueError):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


class Snapshot(NamedTuple):
    rows: tuple
    by_id: dict
    sources: dict
    sequence: int
    revision: str
    as_of: float
    unavailable_runtimes: tuple


class SessionFeed:
    def __init__(self, path, *, max_changes=MAX_CHANGES, retention=RETENTION_SECONDS, confirm_absence=None):
        self.path = os.fspath(path)
        self.max_changes = max_changes
        self.retention = retention
        self.confirm_absence = confirm_absence
        self._lock = threading.RLock()
        self._connection = None
        self._snapshot = None
        self._secret = None
        self._generation = None
        self._projection_cache = {}

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            self._snapshot = None
            self._projection_cache.clear()

    def _open(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), mode=0o700, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            mode = os.lstat(self.path).st_mode
            if not stat.S_ISREG(mode):
                raise OSError("Feed state must be a regular file")
            if os.name == "posix" and mode & 0o077:
                os.chmod(self.path, 0o600)
        else:
            os.close(fd)
        connection = sqlite3.connect(self.path, timeout=2, check_same_thread=False)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ApiError(503, "feed_schema_unsupported")
            with connection:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS feed (
                        slot INTEGER PRIMARY KEY CHECK (slot = 1),
                        generation TEXT NOT NULL, secret BLOB NOT NULL,
                        sequence INTEGER NOT NULL, floor INTEGER NOT NULL
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS latest (
                        id TEXT PRIMARY KEY, runtime TEXT NOT NULL, digest TEXT,
                        sequence INTEGER NOT NULL, observed REAL NOT NULL
                    )
                """)
                connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS latest_sequence ON latest(sequence)")
                connection.execute("CREATE INDEX IF NOT EXISTS latest_observed ON latest(observed)")
                connection.execute(
                    "INSERT OR IGNORE INTO feed VALUES (1, ?, ?, 0, 0)",
                    (secrets.token_hex(16), secrets.token_bytes(32)),
                )
                connection.execute("PRAGMA user_version=1")
            self._generation, self._secret = connection.execute(
                "SELECT generation, secret FROM feed WHERE slot=1"
            ).fetchone()
        except BaseException:
            connection.close()
            raise
        return connection

    def _db(self):
        if self._connection is None:
            try:
                self._connection = self._open()
            except sqlite3.DatabaseError as error:
                code = getattr(error, "sqlite_errorcode", 0)
                if (code & 0xff) not in (11, 26) and str(error) not in (
                    "database disk image is malformed", "file is not a database",
                ):
                    raise
                os.replace(self.path, f"{self.path}.corrupt-{secrets.token_hex(8)}")
                self._connection = self._open()
        return self._connection

    def opaque_id(self, namespace, *identity):
        return namespace + "_" + hmac.new(self._secret, encode((namespace, *identity)), hashlib.sha256).hexdigest()[:40]

    def public_id(self, namespace, *identity):
        if self._secret is None:
            self.snapshot()
        return self.opaque_id(namespace, *identity)

    def session_id(self, row, source=None):
        source = source or row
        # Codex can expose the same logical ID on a parent and its fork.
        key = source.get("physical_trace_id") or source.get("id") or row.get("id")
        return self.opaque_id("tm_s", row.get("provider"), key)

    def namespace(self):
        with self._lock:
            self._db()
            return self._generation

    def capture(self):
        with self._lock:
            snapshot = self.snapshot()
            return snapshot, self._generation, self.checkpoint(snapshot.sequence)

    def checkpoint(self, sequence):
        value = f"{self._generation}.{sequence}"
        mac = hmac.new(self._secret, value.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{value}.{mac}"

    def _position(self, token):
        match = TOKEN_PATTERN.fullmatch(token or "")
        if not match:
            raise ApiError(400, "invalid_checkpoint")
        generation, position, _mac = match.groups()
        if generation != self._generation:
            raise ApiError(410, "cursor_expired")
        position = int(position)
        if not hmac.compare_digest(token, self.checkpoint(position)):
            raise ApiError(400, "invalid_checkpoint")
        return position

    def reconcile(self, rows, *, sources=(), unavailable=(), now=None):
        now = time.time() if now is None else now
        unavailable = frozenset(unavailable)
        with self._lock:
            db = self._db()
            with db:
                db.execute("BEGIN IMMEDIATE")
                generation, self._secret, sequence, floor = db.execute(
                    "SELECT generation, secret, sequence, floor FROM feed WHERE slot=1"
                ).fetchone()
                self._generation = generation
                source_paths = {(row.get("provider"), row.get("path")): row for row in sources}
                known = {self.session_id(row)
                         for row in sources if row.get("provider") and row.get("id")}
                projected = {}
                next_expiry = None
                projection_cache = {}
                digests = {}
                source_by_id = {}
                for row in rows:
                    runtime, raw_id = row.get("provider"), row.get("id")
                    if not runtime or not raw_id:
                        continue
                    source = source_paths.get((runtime, row.get("path")))
                    sid = self.session_id(row, source)
                    activity = row.get("last_activity_ts") or row.get("mtime")
                    expiry = activity + ACTIVE_SECONDS if isinstance(activity, (int, float)) else 0
                    active = bool(expiry > now and activity <= now)
                    if active:
                        next_expiry = min(next_expiry or expiry, expiry)
                    cached = self._projection_cache.get(sid)
                    if cached and cached[0] is row and cached[1] == active:
                        cache_entry = cached
                    else:
                        base = session_summary(row, sid, active, model_id=lambda value: self.opaque_id('tm_m', value))
                        cache_entry = (row, active, base, hashlib.sha256(encode(base)).hexdigest())
                    value = dict(cache_entry[2])
                    if sid in projected and (projected[sid]["last_activity_at"] or "") >= (value["last_activity_at"] or ""):
                        continue
                    projected[sid] = value
                    projection_cache[sid] = cache_entry
                    digests[sid] = cache_entry[3]
                    if source:
                        source_by_id[sid] = dict(source, runtime=row.get("runtime") or source.get("runtime"),
                                                 _branch=row.get("_branch") or source.get("_branch"))
                    else:
                        source_by_id[sid] = None

                previous = {row[0]: row[1:] for row in db.execute(
                    "SELECT id, runtime, digest, sequence, observed FROM latest WHERE digest IS NOT NULL"
                )}
                missing = {}
                for sid, (runtime, *_other) in previous.items():
                    if sid not in projected and sid not in known and runtime not in unavailable:
                        missing.setdefault(runtime, set()).add(sid)
                if self.confirm_absence:
                    unconfirmed = {runtime for runtime, ids in missing.items()
                                   if not self.confirm_absence(runtime, ids)}
                    unavailable = unavailable | unconfirmed
                    if unconfirmed:
                        retry_at = now + ABSENCE_RETRY_SECONDS
                        next_expiry = min(next_expiry or retry_at, retry_at)
                writes = []
                for sid, value in projected.items():
                    if value["runtime"] in unavailable and sid in previous:
                        if self._snapshot and sid in self._snapshot.by_id:
                            projected[sid] = self._snapshot.by_id[sid]
                        continue
                    digest = digests[sid]
                    old = previous.get(sid)
                    updated = old[3] if old and digest == old[1] else now
                    if not old or digest != old[1]:
                        sequence += 1
                        writes.append((sid, value["runtime"], digest, sequence, now))
                    value["updated_at"] = timestamp(updated)

                for sid, (runtime, _digest, _sequence, _observed) in previous.items():
                    if sid in projected:
                        continue
                    if runtime in unavailable or sid in known:
                        unavailable = unavailable | {runtime}
                        if self._snapshot and sid in self._snapshot.by_id:
                            projected[sid] = self._snapshot.by_id[sid]
                            source_by_id[sid] = self._snapshot.sources.get(sid)
                        continue
                    sequence += 1
                    writes.append((sid, runtime, None, sequence, now))

                db.executemany("""
                    INSERT INTO latest VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET runtime=excluded.runtime, digest=excluded.digest,
                        sequence=excluded.sequence, observed=excluded.observed
                """, writes)
                old_time = db.execute(
                    "SELECT MAX(sequence) FROM latest WHERE observed <= ?", (now - self.retention,)
                ).fetchone()[0]
                old_count = db.execute(
                    "SELECT sequence FROM latest ORDER BY sequence DESC LIMIT 1 OFFSET ?",
                    (self.max_changes,),
                ).fetchone()
                new_floor = max(floor, old_time or 0, old_count[0] if old_count else 0)
                if writes or new_floor != floor:
                    db.execute("DELETE FROM latest WHERE digest IS NULL AND sequence <= ?", (new_floor,))
                    db.execute("UPDATE feed SET sequence=?, floor=? WHERE slot=1", (sequence, new_floor))
                next_retention = db.execute(
                    "SELECT MIN(observed) FROM latest WHERE sequence > ?", (new_floor,),
                ).fetchone()[0]
                if next_retention is not None:
                    retention_expiry = next_retention + self.retention
                    next_expiry = min(next_expiry or retention_expiry, retention_expiry)

            ordered = tuple(sorted(projected.values(), key=lambda row: row["session_id"]))
            ordered = tuple(sorted(ordered, key=lambda row: row["last_activity_at"] or "", reverse=True))
            revision = f"{generation}.{sequence}." + hashlib.sha256(
                encode([[row["session_id"] for row in ordered], sorted(unavailable)])
            ).hexdigest()[:24]
            self._projection_cache = projection_cache
            self._snapshot = Snapshot(
                ordered, projected, source_by_id, sequence, revision, now, tuple(sorted(unavailable)),
            )
            return next_expiry

    def snapshot(self):
        with self._lock:
            if self._snapshot is None:
                raise ApiError(503, "session_inventory_loading")
            return self._snapshot

    def changes(self, checkpoint, *, limit):
        with self._lock:
            snapshot = self.snapshot()
            position = self._position(checkpoint)
            sequence, floor = self._connection.execute("SELECT sequence, floor FROM feed").fetchone()
            if position < floor:
                raise ApiError(410, "cursor_expired")
            if position > sequence:
                raise ApiError(400, "invalid_checkpoint")
            rows = self._connection.execute(
                "SELECT id, digest, sequence, observed FROM latest WHERE sequence > ? "
                "ORDER BY sequence LIMIT ?", (position, limit + 1),
            ).fetchall()
            changes = []
            size = 1024
            for sid, digest, seq, observed in rows[:limit]:
                session = snapshot.by_id.get(sid)
                if digest is not None and (not session or not session.get("updated_at")):
                    raise ApiError(503, "session_inventory_loading")
                item = {
                    "feed_generation": self._generation, "session_id": sid,
                    "sequence": seq, "updated_at": timestamp(observed),
                    "operation": "upsert" if digest is not None else "delete",
                }
                if digest is not None:
                    item["session"] = session
                size += len(encode(item)) + 1
                if size > PAGE_BYTES:
                    break
                changes.append(item)
                position = seq
            has_more = len(changes) < len(rows)
            return {
                "changes": changes,
                "feed_generation": self._generation,
                "as_of": timestamp(snapshot.as_of),
                "coverage": {"complete": not snapshot.unavailable_runtimes,
                             "unavailable_runtimes": list(snapshot.unavailable_runtimes)},
                "next_checkpoint": self.checkpoint(position if has_more else sequence),
                "has_more": has_more,
            }


class FeedWorker:
    """Consume the newest dashboard publication on the server's background thread."""

    def __init__(self, feed):
        self.feed = feed
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._pending = None
        self._latest_at = 0
        self._stopped = threading.Event()

    def offer(self, rows, sources, unavailable, at):
        with self._lock:
            if at >= self._latest_at:
                self._latest_at = at
                self._pending = (rows, sources, unavailable)
                self._event.set()

    def stop(self):
        self._stopped.set()
        self._event.set()

    def run(self):
        deadline = None
        while not self._stopped.is_set():
            timeout = max(0, deadline - time.time()) if deadline is not None else None
            self._event.wait(timeout)
            if self._stopped.is_set():
                return
            with self._lock:
                pending = self._pending
                self._event.clear()
            rows, sources, unavailable = pending
            try:
                deadline = self.feed.reconcile(rows, sources=sources, unavailable=unavailable)
            except (OSError, sqlite3.Error, ApiError):
                with self._lock:
                    self._event.set()
                raise
