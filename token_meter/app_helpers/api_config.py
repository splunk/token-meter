"""Validated opt-in API configuration and private settings persistence."""

import contextlib
import json
import os
import re
import secrets
import stat

TOKEN = re.compile(r'^[A-Za-z0-9_-]{32,128}$')


def defaults():
    return {'enabled': False, 'token': '', 'labels': {'allow_local_labels': False}}


def normalize(raw, owner_token=''):
    if not isinstance(raw, dict) or set(raw) - {'enabled', 'token', 'labels'}:
        raise ValueError('Invalid API configuration.')
    result = defaults()
    result.update(raw)
    labels = result['labels']
    if (type(result['enabled']) is not bool or not isinstance(result['token'], str)
            or not isinstance(labels, dict) or set(labels) - {'allow_local_labels'}
            or type(labels.get('allow_local_labels', False)) is not bool):
        raise ValueError('Invalid API configuration.')
    result['labels'] = {'allow_local_labels': labels.get('allow_local_labels', False)}
    token = result['token']
    if token and (not TOKEN.fullmatch(token) or token == owner_token):
        raise ValueError('Use a separate API token of 32–128 URL-safe characters.')
    if result['enabled'] and not token:
        raise ValueError('A dedicated token is required to enable API v1.')
    return result


def load_api_config(path, owner_token=''):
    try:
        with open(path, encoding='utf-8') as stream:
            stored = json.load(stream)
        if not isinstance(stored, dict):
            raise ValueError()
        config = normalize(stored.get('api_v1', {}), owner_token)
        if config['token'] and os.name != 'nt' and stat.S_IMODE(os.stat(path).st_mode) & 0o077:
            return defaults(), 'configuration_permissions'
        return config, None
    except FileNotFoundError:
        return defaults(), None
    except (OSError, ValueError, TypeError, RecursionError):
        return defaults(), 'invalid_configuration'


def public(config, error=None):
    return {'enabled': config['enabled'] and not error, 'token_configured': bool(config['token']),
            'auth': {'type': 'bearer', 'scope': 'read'}, 'labels': dict(config['labels']),
            'default_profile': 'default',
            'allowed_profiles': ['default', 'local_labels'] if config['labels']['allow_local_labels'] else ['default'],
            'state': 'invalid_configuration' if error else 'enabled' if config['enabled'] else 'disabled',
            'reason': error}


def private_write_json(path, settings):
    """Create both the temporary and final UTF-8 settings file owner-only."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temp = os.path.join(directory, '.api-settings-' + secrets.token_hex(12))
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(settings, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)


def update(values, path, *, owner_token='', lock, writer):
    try:
        if not isinstance(values, dict):
            raise ValueError('API settings must be an object.')
        with lock(str(path)):
            try:
                with open(path, encoding='utf-8') as stream:
                    settings = json.load(stream)
            except FileNotFoundError:
                settings = {}
            if not isinstance(settings, dict):
                raise ValueError('Invalid settings file.')
            try:
                current = normalize(settings.get('api_v1', {}), owner_token)
            except ValueError:
                current = None
            merged = dict(current or defaults())
            merged.update(values)
            if 'labels' in values and isinstance(values['labels'], dict):
                merged['labels'] = dict((current or defaults())['labels'], **values['labels'])
            updated = normalize(merged, owner_token)
            changed = updated != current
            if changed:
                settings['api_v1'] = updated
                writer(str(path), settings)
            effective, error = load_api_config(path, owner_token)
            return {'ok': True, 'changed': changed, **public(effective, error)}
    except (OSError, ValueError, TypeError, RecursionError):
        return {'ok': False, 'error': 'API settings are invalid or could not be saved.'}
