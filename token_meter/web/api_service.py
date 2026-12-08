"""Optional lifecycle for the API's existing dashboard-publication consumer."""

import contextlib
import secrets
import threading

from token_meter.app_helpers import api_config
from token_meter.web.session_feed import ApiError, FeedWorker


class ApiService:
    def __init__(self, *, settings, feed, api):
        self.settings = settings
        self.get_feed, self.get_api = feed, api
        self.lock = threading.RLock()
        self.worker = None
        self.thread = None
        self.config = api_config.defaults()
        self.error = None
        self._identity = None
        self._failure = None

    def _clear(self):
        api = self.get_api()
        with api.session_pages.lock:
            api.session_pages.entries.clear()
        with api.work_lock:
            api.work_cache.clear()

    def refresh(self):
        with self.lock:
            config, error = self.settings()
            identity = (config['enabled'], config['token'], config['labels']['allow_local_labels'], error)
            if identity == self._identity:
                return
            self._identity = identity
            self.config, self.error = config, error
            self._clear()
            if self.worker is not None and not config['enabled']:
                self._stop()
            if config['enabled'] and self.worker is None:
                self._start()

    def _start(self):
        self.worker = FeedWorker(self.get_feed())
        self._failure = None
        self.thread = threading.Thread(target=self._run, args=(self.worker,), name='api-session-feed', daemon=True)
        try:
            self.thread.start()
        except RuntimeError:
            self.worker, self.thread = None, None
            self._failure = 'source_unavailable'
            self._identity = None

    def _run(self, worker):
        try:
            worker.run()
        except Exception:
            # Keep errors content-free and retry only on a later publication.
            self._failure = 'source_unavailable'

    def _stop(self):
        if self.worker is not None:
            self.worker.stop()
            self.thread.join()
            self.worker.feed.close()
            self.worker, self.thread = None, None
        self._failure = None

    def close(self):
        with self.lock:
            self._stop()
            self._clear()
            self._identity = None
            self.config = api_config.defaults()

    def public_settings(self, *, refresh=True):
        if refresh:
            self.refresh()
        with self.lock:
            result = api_config.public(self.config, self.error)
            result['ready'] = bool(self.worker and self.worker.feed._snapshot is not None and not self._failure)
            if self._failure:
                result.update(state='unavailable', reason=self._failure)
            return result

    def offer(self, rows, sources, unavailable, at):
        with self.lock:
            if self.worker is not None:
                if not self.thread.is_alive():
                    self._start()
                if self.worker is not None:
                    self.worker.offer(rows, sources, unavailable, at)

    @contextlib.contextmanager
    def access(self, candidate):
        self.refresh()
        with self.lock:
            if not self.config['enabled']:
                raise ApiError(404, 'resource_not_found')
            expected = self.config['token']
            if not candidate or not secrets.compare_digest(candidate.encode('utf-8', 'replace'), expected.encode('ascii')):
                raise ApiError(401, 'unauthorized')
            yield self.get_api()
