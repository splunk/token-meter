"""Bounded, process-local snapshots of public API rows."""

from collections import OrderedDict
import secrets
import threading
import time

from token_meter.web.session_feed import ApiError, encode, PAGE_BYTES


class SnapshotPages:
    def __init__(self, *, ttl=300, capacity=4, max_bytes=32 * 1024 * 1024, clock=time.monotonic):
        self.ttl, self.capacity, self.max_bytes = ttl, capacity, max_bytes
        self.clock = clock
        self.entries = OrderedDict()
        self.lock = threading.RLock()

    def _expire(self):
        for key, value in list(self.entries.items()):
            if value['expires'] <= self.clock():
                del self.entries[key]

    def create(self, binding, revision, rows, metadata):
        with self.lock:
            self._expire()
            for key, item in self.entries.items():
                if item['binding'] == binding and item['revision'] == revision:
                    return key, item
            size = len(encode(rows))
            if size > self.max_bytes:
                raise ApiError(413, 'response_too_large')
            while self.entries and (len(self.entries) >= self.capacity or
                                    sum(v['size'] for v in self.entries.values()) + size > self.max_bytes):
                self.entries.popitem(last=False)
            key = secrets.token_hex(16)
            item = dict(binding=binding, revision=revision, rows=rows, metadata=metadata,
                        size=size, expires=self.clock() + self.ttl)
            self.entries[key] = item
            return key, item

    def read(self, cursor, binding):
        parts = str(cursor).split('.')
        if (len(parts) != 3 or parts[0] != 'ss1' or len(parts[1]) != 32 or
                any(c not in '0123456789abcdef' for c in parts[1]) or not parts[2].isdigit()):
            raise ApiError(400, 'invalid_argument')
        key, offset = parts[1], int(parts[2])
        with self.lock:
            self._expire()
            item = self.entries.get(key)
            if item is None:
                raise ApiError(410, 'cursor_expired')
            if binding != item['binding'] or not 0 <= offset <= len(item['rows']):
                raise ApiError(400, 'invalid_argument')
            self.entries.move_to_end(key)
            return key, item, offset

    def page(self, key, item, offset, limit):
        selected = []
        for row in item['rows'][offset:offset + limit]:
            if len(encode(selected + [row])) > PAGE_BYTES - 8192:
                break
            selected.append(row)
        if not selected and offset < len(item['rows']):
            raise ApiError(413, 'response_too_large')
        stop = offset + len(selected)
        more = stop < len(item['rows'])
        return {'sessions': selected, 'page': {'offset': offset, 'returned': len(selected),
                'total': len(item['rows']), 'truncated': more,
                'next_cursor': f'ss1.{key}.{stop}' if more else None}, **item['metadata']}
