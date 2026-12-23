"""The context window Claude Code divides by, from its own catalog cache and settings.

Claude Code downloads a model catalog per surface into ~/.claude/cache/model-catalog
(`*-cc.json` for the terminal CLI, `*-ccd.json` for the desktop app's Code tab) and checks
it before its built-in catalog. Three settings change the window:

- CLAUDE_CODE_DISABLE_1M_CONTEXT caps every model at 200k.
- CLAUDE_CODE_MAX_CONTEXT_TOKENS replaces the window when DISABLE_COMPACT is also set,
  and names it for a model Claude Code does not recognize.

Settings are read from the `env` block of the user and managed settings files only. A
variable exported in one shell, a project's settings file, managed-settings.d drop-ins,
an MDM profile and server-managed settings are not visible here. Only
the model ids and window numbers from the catalogs and those three keys are read; nothing
else from either file is kept.
"""

import glob
import hashlib
import json
import os
import re
import sys
import threading
import time

from token_meter.models.catalog import (
    CLAUDE_1M_CONTEXT_WINDOW,
    CLAUDE_CONTEXT_WINDOWS,
    CLAUDE_EXTENDABLE_CONTEXT_MODELS,
    claude_window_key,
)

CLAUDE_200K_CONTEXT_WINDOW = 200_000
DESKTOP_CLIENT = "claude_desktop"
WINDOW_SETTINGS_TTL_S = 30.0
# Settings and catalog caches are a few kilobytes; anything far larger is not read.
MAX_SETTINGS_FILE_BYTES = 4 * 1024 * 1024
_TRUE_VALUES = {"1", "true", "yes", "on"}
# A standard Claude model id; Claude Code ignores CLAUDE_CODE_MAX_CONTEXT_TOKENS for models it
# recognizes, so Token Meter applies it only to ids outside these families (gateway models).
_CLAUDE_FAMILY_RE = re.compile(r"^claude-(?:[a-z]+-)?[0-9]")


def managed_settings_path():
    """Claude Code's machine-wide managed settings file for this platform."""

    if sys.platform == "darwin":
        return "/Library/Application Support/ClaudeCode/managed-settings.json"
    if sys.platform.startswith("win"):
        return r"C:\Program Files\ClaudeCode\managed-settings.json"
    return "/etc/claude-code/managed-settings.json"


def _read_json(path):
    """Return a small regular JSON object file as a dict, else None; never raise."""

    try:
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_SETTINGS_FILE_BYTES:
            return None
        with open(path, encoding="utf-8") as handle:
            data = json.loads(handle.read(MAX_SETTINGS_FILE_BYTES + 1))
    except (OSError, ValueError, RecursionError, MemoryError):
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
        self._fingerprint = None

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            if self._snapshot is None or now - self._loaded_at >= self.ttl_s:
                self._snapshot = self._load()
                self._fingerprint = hashlib.sha256(
                    json.dumps(self._snapshot, sort_keys=True).encode()).hexdigest()[:16]
                self._loaded_at = now
            return self._snapshot

    def fingerprint(self):
        """A short digest of the window inputs, so cached summaries notice a change."""

        self.snapshot()
        return self._fingerprint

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

    def window(self, model_id, client=None, requested_1m=False, observed_tokens=0):
        """Return the window Claude Code divides by for one model and client, or None.

        The API reports the bare model id, so a session started on `opus[1m]` is known from
        Claude Code's own `requestedModel` (requested_1m) or from context that exceeded the
        model's 200k standard window (observed_tokens).
        """

        settings = self.snapshot()
        if settings["disable_compact"] and settings["max_context"]:
            return settings["max_context"]
        key, one_m = claude_window_key(model_id)
        if not key and not one_m:
            return None
        one_m = one_m or bool(requested_1m)
        catalog = settings["catalogs"]["desktop" if client == DESKTOP_CLIENT else "cli"]
        built_in = CLAUDE_CONTEXT_WINDOWS.get(key)
        window = catalog.get(key) or built_in
        if window and built_in and key in CLAUDE_EXTENDABLE_CONTEXT_MODELS:
            window = min(window, built_in)
            one_m = one_m or int(observed_tokens or 0) > window
        max_context = settings["max_context"]
        family = bool(_CLAUDE_FAMILY_RE.match(key))
        if settings["disable_1m"]:
            if window:
                return min(window, CLAUDE_200K_CONTEXT_WINDOW)
            # Claude Code gives a recognized model 200k and an unrecognized one the configured
            # window or 200k; a standard id Token Meter does not know is ambiguous if both differ.
            if family and max_context and max_context != CLAUDE_200K_CONTEXT_WINDOW:
                return None
            return max_context if max_context and not family else CLAUDE_200K_CONTEXT_WINDOW
        if one_m:
            return max(window or 0, CLAUDE_1M_CONTEXT_WINDOW)
        if window:
            return window
        # An unrecognized model: Claude Code assumes 1M unless told otherwise; Token Meter
        # shows the configured window for a gateway model, else leaves it unknown.
        return max_context if max_context and not family else None


_DEFAULT = ClaudeWindowSettings()


def claude_code_window(model_id, client=None, requested_1m=False, observed_tokens=0):
    return _DEFAULT.window(model_id, client, requested_1m, observed_tokens)


def claude_window_fingerprint():
    return _DEFAULT.fingerprint()
