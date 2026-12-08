#!/usr/bin/env python3
"""Collect Token Meter's local API into a JSON Lines stream."""

import argparse
import importlib.util
import json
import os
import re
from pathlib import Path
from datetime import datetime, timezone
import fcntl
import time
import uuid
from urllib.error import HTTPError, URLError
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BASE = "http://127.0.0.1:8722/api/v1/"
RESOURCES = {
    "api_settings": {}, "overview": {}, "usage": {}, "models": {}, "model_days": {"view": "model_days"},
    "spend": {}, "capabilities": {}, "git": {}, "git_days": {"view": "days"},
    "git_repositories": {"view": "repositories"}, "git_branches": {"view": "branches"},
    "work": {}, "subagents": {"view": "inventory"}, "goals": {},
    "budgets": {}, "cost-discounts": {}, "pricing": {}, "runtime-status": {},
}
for _view in ('models', 'right_sizing', 'suggestions', 'trend', 'sessions', 'breakdown', 'rhythm',
              'effort_by_model', 'pushback_trend', 'agent_trend'):
    RESOURCES['work_' + _view] = {'view': _view, 'period': '6'}
RESOURCES['work_status'] = {}
ROUTES = {'api_settings': 'settings', 'model_days': 'models', **{name: 'git' for name in RESOURCES if name.startswith('git_')},
          **{name: 'work' for name in RESOURCES if name.startswith('work_')}, 'work_status': 'work/status'}


SOURCE_CONTEXT_FIELDS = ('id_namespace', 'dataset_id', 'dataset_version', 'source_snapshot_id',
                         'selection_key', 'snapshot_sequence')


def source_context(page):
    return {key: page[key] for key in SOURCE_CONTEXT_FIELDS if key in page}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def listener_owned():
    # Reuse the same checked-in, stdlib-only platform helper as native launchers.
    path = Path(__file__).resolve().parents[1] / 'token_meter/platforms/listener_owner.py'
    try:
        spec = importlib.util.spec_from_file_location('token_meter_example_listener', path)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        return checker.listener_owned_by_current_user('127.0.0.1', 8722)
    except (OSError, ImportError, AttributeError):
        return None


def client(token):
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def get(resource, **params):
        url = BASE + resource + ("?" + urlencode(params) if params else "")
        if listener_owned() is not True:
            raise ValueError('Cannot verify that the Token Meter listener belongs to this user.')
        with opener.open(Request(url, headers={"Authorization": "Bearer " + token}, method="GET"), timeout=30) as response:
            return json.load(response)
    return get


def retry_get(get, resource, **params):
    waited = 0.0
    for attempt in range(3):
        delay = 0.2 * (attempt + 1)
        try:
            return get(resource, **params)
        except HTTPError as error:
            if error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise
            requested = (error.headers or {}).get('Retry-After')
            if requested:
                try:
                    delay = float(requested) if requested.isdigit() else max(
                        0, parsedate_to_datetime(requested).timestamp() - time.time())
                except (ValueError, TypeError, OverflowError):
                    raise error
                if waited + delay > 30:
                    raise error
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(delay)
        waited += delay


def pages(get, resource, params):
    for attempt in range(3):
        result, query, seen = [], dict(params), set()
        try:
            while True:
                page = retry_get(get, resource, **query)
                if result and any(page.get(k) != result[0].get(k) for k in
                                  SOURCE_CONTEXT_FIELDS if result[0].get(k) is not None):
                    raise HTTPError(BASE + resource, 409, 'Snapshot changed', {}, None)
                result.append(page)
                cursor = page.get("page", {}).get("next_cursor")
                if not cursor:
                    return result
                if cursor in seen:
                    raise ValueError("API pagination did not advance")
                seen.add(cursor)
                query["cursor"] = cursor
        except HTTPError as error:
            if error.code not in (409, 410) or attempt == 2:
                raise


def collect(stream, get, on_record=None):
    checkpoint = None
    stream.seek(0)
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line:
            break
        if not line.endswith(b"\n"):
            stream.truncate(offset)
            break
        row = json.loads(line)
        if row["type"] == "session_checkpoint":
            checkpoint = row["checkpoint"]

    def emit(records, end=None):
        batch = uuid.uuid4().hex
        observed_at = datetime.now(timezone.utc).isoformat()
        for record in records:
            row = {"batch": batch, "observed_at": observed_at, **record}
            if on_record:
                on_record(row)
            stream.write(json.dumps(row, separators=(",", ":")).encode() + b"\n")
        if end:
            row = {"batch": batch, "observed_at": observed_at, **end}
            if on_record:
                on_record(row)
            stream.write(json.dumps(row, separators=(",", ":")).encode() + b"\n")
        stream.flush()
        os.fsync(stream.fileno())

    if checkpoint:
        try:
            while True:
                page = retry_get(get, "sessions/changes", after=checkpoint, limit=100)
                following = page["next_checkpoint"]
                if page["has_more"] and following == checkpoint:
                    raise ValueError("Change checkpoint did not advance")
                emit(({**source_context(page), "type": "session_change", "data": event} for event in page["changes"]),
                     {**source_context(page), "type": "session_checkpoint", "mode": "changes", "checkpoint": following})
                checkpoint = following
                if not page["has_more"]:
                    break
        except HTTPError as error:
            if error.code != 410:
                raise
            checkpoint = None
    if not checkpoint:
        snapshot = pages(get, "sessions", {"limit": 100})
        checkpoint = snapshot[-1].get("checkpoint")
        if not checkpoint:
            raise ValueError("Session inventory is incomplete; retry after discovery")
        emit(({**source_context(page), "type": "session_snapshot", "data": row}
              for page in snapshot for row in page["sessions"]),
             {**source_context(snapshot[0]), "type": "session_checkpoint", "mode": "snapshot", "checkpoint": checkpoint})

    failures = {}
    for name, params in RESOURCES.items():
        try:
            result = pages(get, ROUTES.get(name, name), params)
        except (HTTPError, URLError, TimeoutError) as error:
            failures[name] = getattr(error, "code", "connection error")
            continue
        emit(({"type": "resource_page", "resource": name, "page": i, "data": page}
              for i, page in enumerate(result, 1)),
             {"type": "resource_complete", "resource": name, "pages": len(result),
              **{key: result[0].get(key) for key in ('dataset_id', 'dataset_version', 'id_namespace',
                                                     'source_snapshot_id', 'selection_key')},
              'coverage': result[0].get('coverage')})
    return failures



def dedicated_token_file(path):
    token = Path(path).read_text().strip()
    if (not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token)
            or (os.name != 'nt' and Path(path).stat().st_mode & 0o077)):
        raise ValueError('Use a valid dedicated token in a private token file.')
    return token


def configured_token(settings_file):
    """Read the dedicated opt-in credential; never use the dashboard owner token."""
    try:
        stored = json.loads(Path(settings_file).read_text())
        if not isinstance(stored, dict) or not isinstance(stored.get('api_v1'), dict):
            raise ValueError()
        config = stored['api_v1']
        token = config.get('token')
        if config.get('enabled') is not True or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
            raise ValueError()
        if os.name != 'nt' and Path(settings_file).stat().st_mode & 0o077:
            raise ValueError()
        return token
    except (KeyError, TypeError, ValueError):
        raise ValueError('Enable API v1 with a dedicated token in private settings before connecting.') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--settings-file", type=Path, default=Path(os.environ.get('TOKEN_METER_SETTINGS', str(Path.home()/'.token-meter/settings.json'))))
    parser.add_argument("--token-file", type=Path, help="Explicit dedicated-token file override; never the dashboard owner token")
    parser.add_argument("--local-labels", action="store_true", help="Request labels where permitted by the API configuration")
    args = parser.parse_args()
    try:
        token = dedicated_token_file(args.token_file) if args.token_file else configured_token(args.settings_file)
        request = client(token)
        def get(resource, **params):
            if args.local_labels and resource in ('git', 'work', 'work/status', 'spend', 'subagents'):
                params['profile'] = 'local_labels'
            return request(resource, **params)
        os.umask(0o077)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        if args.output.suffix != ".jsonl":
            raise ValueError("Use a .jsonl output path")
        with args.output.open("a+b") as stream:
            os.fchmod(stream.fileno(), 0o600)
            fcntl.flock(stream, fcntl.LOCK_EX)
            failures = collect(stream, get)
        print(f"Appended API records to {args.output.resolve()}")
        if failures:
            parser.exit(1, "Could not refresh " + ", ".join(f"{k} ({v})" for k, v in failures.items()) + ". Prior snapshots retained.\n")
    except HTTPError as error:
        parser.exit(1, f"Token Meter returned HTTP {error.code}; completed resources remain saved.\n")
    except (URLError, OSError, ValueError) as error:
        parser.exit(1, f"Collection failed: {error}\n")


if __name__ == "__main__":
    main()
