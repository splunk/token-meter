"""Token Meter test suite."""

from token_meter.runtimes import claude_window as _claude_window

# Claude windows must not depend on this machine's Claude Code catalog cache or settings.
_claude_window._DEFAULT = _claude_window.ClaudeWindowSettings(
    home="/nonexistent/token-meter-test-home",
    managed_path="/nonexistent/token-meter-test-managed-settings.json",
)
