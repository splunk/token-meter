"""The context window Claude Code divides by, from its own catalog cache and settings.

Claude Code downloads a model catalog per surface into ~/.claude/cache/model-catalog
(`*-cc.json` for the terminal CLI, `*-ccd.json` for the desktop app's Code tab) and checks
it before its built-in catalog. Three settings change the window:

- CLAUDE_CODE_DISABLE_1M_CONTEXT caps every model at 200k.
- CLAUDE_CODE_MAX_CONTEXT_TOKENS replaces the window when DISABLE_COMPACT is also set,
  and names it for a model Claude Code does not recognize.

Settings are read from the `env` block of the user and managed settings files only. A
variable exported in one shell, or a project's settings file, is not visible here. Only
the model ids and window numbers from the catalogs and those three keys are read; nothing
else from either file is kept.
"""

import glob
import json
import os
import sys
import threading
import time

from token_meter.models.catalog import (
    CLAUDE_1M_CONTEXT_WINDOW,
    CLAUDE_CONTEXT_WINDOWS,
    claude_window_key,
)

CLAUDE_200K_CONTEXT_WINDOW = 200_000
DESKTOP_CLIENT = "claude_desktop"
WINDOW_SETTINGS_TTL_S = 30.0
_TRUE_VALUES = {"1", "true", "yes", "on"}


def managed_settings_path():
    """Claude Code's machine-wide managed settings file for this platform."""

    if sys.platform == "darwin":
        return "/Library/Application Support/ClaudeCode/managed-settings.json"
    if sys.platform.startswith("win"):
        return os.path.join(os.environ.get("PROGRAMDATA") or r"C:\ProgramData", "ClaudeCode", "managed-settings.json")
    return "/etc/claude-code/managed-settings.json"


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _window_env(paths):
    """Return the three window keys from settings `env` blocks, later files winning."""

    merged = {}
    for path in paths:
        env = (_read_json(path) or {}).get("env")
        if not isinstance(env, dict):
            continue
        for key in ("CLAUDE_CODE_DISABLE_1M_CONTEXT", "CLAUDE_CODE_MAX_CONTEXT_TOKENS", "DISABLE_COMPACT"):
            if key in env:
                merged[key] = str(env[key]).strip()
    try:
        max_context = int(merged.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS") or 0)
    except ValueError:
        max_context = 0
    return {
        "disable_1m": merged.get("CLAUDE_CODE_DISABLE_1M_CONTEXT", "").lower() in _TRUE_VALUES,
        "disable_compact": merged.get("DISABLE_COMPACT", "").lower() in _TRUE_VALUES,
        "max_context": max(max_context, 0),
    }


def _catalog_windows(pattern):
    """Return {model key: max_input_tokens} from the newest catalog cache matching pattern."""

    newest, newest_at = None, -1.0
    for path in glob.glob(pattern):
        data = _read_json(path)
        fetched = data.get("fetchedAt") if data else None
        if isinstance(fetched, (int, float)) and fetched > newest_at:
            newest, newest_at = data, float(fetched)
    windows = {}
    catalog = (newest or {}).get("catalog")
    config = catalog.get("config") if isinstance(catalog, dict) else None
    models = config.get("models") if isinstance(config, dict) else None
    for model in models if isinstance(models, list) else ():
        if not isinstance(model, dict):
            continue
        runtime = model.get("runtime")
        window = runtime.get("max_input_tokens") if isinstance(runtime, dict) else None
        key = claude_window_key(model.get("id"))[0]
        if key and isinstance(window, int) and not isinstance(window, bool) and window > 0:
            windows[key] = window
    return windows


class ClaudeWindowSettings:
    """Claude Code's window inputs, reread at most every WINDOW_SETTINGS_TTL_S seconds."""

    def __init__(self, home=None, managed_path=None, ttl_s=WINDOW_SETTINGS_TTL_S):
        self.home = home
        self.managed_path = managed_path
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._loaded_at = None
        self._snapshot = None

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            if self._snapshot is None or now - self._loaded_at >= self.ttl_s:
                self._snapshot = self._load()
                self._loaded_at = now
            return self._snapshot

    def _load(self):
        home = self.home or os.path.expanduser("~")
        cache = os.path.join(home, ".claude", "cache", "model-catalog")
        settings = _window_env([
            os.path.join(home, ".claude", "settings.json"),
            self.managed_path or managed_settings_path(),
        ])
        settings["catalogs"] = {
            "cli": _catalog_windows(os.path.join(cache, "*-cc.json")),
            "desktop": _catalog_windows(os.path.join(cache, "*-ccd.json")),
        }
        return settings

    def window(self, model_id, client=None):
        """Return the window Claude Code divides by for one model and client, or None."""

        settings = self.snapshot()
        if settings["disable_compact"] and settings["max_context"]:
            return settings["max_context"]
        key, one_m = claude_window_key(model_id)
        if not key and not one_m:
            return None
        catalog = settings["catalogs"]["desktop" if client == DESKTOP_CLIENT else "cli"]
        window = catalog.get(key) or CLAUDE_CONTEXT_WINDOWS.get(key)
        if settings["disable_1m"]:
            return min(window, CLAUDE_200K_CONTEXT_WINDOW) if window else (
                settings["max_context"] or CLAUDE_200K_CONTEXT_WINDOW)
        if one_m:
            return max(window or 0, CLAUDE_1M_CONTEXT_WINDOW)
        # An unrecognized model: Claude Code assumes 1M unless told otherwise; Token Meter
        # shows the configured window or leaves it unknown rather than guess.
        return window or settings["max_context"] or None


_DEFAULT = ClaudeWindowSettings()


def claude_code_window(model_id, client=None):
    return _DEFAULT.window(model_id, client)
