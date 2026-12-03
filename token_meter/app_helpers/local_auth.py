"""Per-user authentication for the loopback HTTP server.

Loopback is a host boundary, not a user boundary: every local account can reach
127.0.0.1. Every data route therefore needs the owner's 0600 API token, sent as
a Bearer header by native clients or exchanged once for an HttpOnly cookie by the
browser. Only data-free routes stay public.
"""

import hashlib
import hmac
import re

SESSION_COOKIE_PREFIX = "tm_session_"
SESSION_MAX_AGE_S = 365 * 24 * 3600
AUTH_HEADER = "X-Token-Meter-Auth"
_SESSION_VALUE_RE = re.compile(r"^[0-9a-f]{64}$")
_NEXT_RE = re.compile(r"^/(?![/\\])[^\s\\]{0,600}$")


def session_cookie_name(port):
    """Cookies are not port-scoped, so the name carries the server port."""
    return "{}{}".format(SESSION_COOKIE_PREFIX, int(port))


def session_value(api_token):
    """Browser credential derived from the API token; rotating the token revokes it."""
    if not api_token:
        return ""
    return hmac.new(api_token.encode("ascii"), b"token-meter-dashboard-session-v1",
                    hashlib.sha256).hexdigest()


def cookie_value(cookie_header, name):
    """Return one cookie's value from a Cookie header without trusting its shape."""
    for part in str(cookie_header or "").split(";")[:64]:
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value.strip()
    return ""


def session_cookie_matches(cookie_header, port, api_token):
    candidate = cookie_value(cookie_header, session_cookie_name(port))
    expected = session_value(api_token)
    return bool(expected and _SESSION_VALUE_RE.fullmatch(candidate)
                and hmac.compare_digest(candidate, expected))


def set_cookie_header(port, api_token):
    return "{}={}; Path=/; HttpOnly; SameSite=Strict; Max-Age={}".format(
        session_cookie_name(port), session_value(api_token), SESSION_MAX_AGE_S)


def safe_next(value):
    """Keep sign-in redirects on this origin: a single leading slash, no scheme."""
    value = str(value or "")
    return value if _NEXT_RE.fullmatch(value) else "/"


_PAGE_STYLE = """
    body { font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 40px; max-width: 640px; }
    code { background: #f3f4f6; padding: 2px 5px; border-radius: 4px; }
    @media (prefers-color-scheme: dark) { body { background: #111; color: #eee; } code { background: #222; } }
"""


def locked_page_html():
    """Served instead of the dashboard to a browser without the owner's session."""
    return """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Token Meter is locked</title>
  <style>{style}</style>
</head>
<body>
  <h1>Token Meter is locked</h1>
  <p>This dashboard shows data only to the account that runs Token Meter.</p>
  <p>To sign this browser in, choose <b>Dashboard</b> in the Token Meter menu bar (macOS) or
  <b>Open dashboard</b> in the tray icon (Windows and Linux), or run:</p>
  <ul>
    <li>macOS: <code>~/Library/Application\\ Support/Token\\ Meter/runtime/scripts/open-dashboard</code></li>
    <li>Linux: <code>scripts/open-dashboard</code> in the Token Meter runtime folder</li>
    <li>Windows (PowerShell): <code>py "$env:LOCALAPPDATA\\Token Meter\\runtime\\scripts\\open-dashboard"</code></li>
  </ul>
  <p>Then reload this page or open the link again.</p>
  <p>The browser stays signed in until the API token is rotated.</p>
</body>
</html>
""".format(style=_PAGE_STYLE)


def auth_page_html():
    """Trade the fragment token for the session cookie, then drop it from history."""
    return """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="referrer" content="no-referrer">
  <title>Opening Token Meter</title>
  <style>{style}</style>
</head>
<body>
  <p id="status">Opening Token Meter…</p>
  <script>
  (async () => {{
    const params = new URLSearchParams(location.hash.slice(1));
    const token = params.get('t') || '';
    let next = params.get('next') || '/';
    // Same rules as safe_next(): one leading slash, no whitespace or backslash, same origin.
    try {{
      if (!/^\\/(?![\\/\\\\])[^\\s\\\\]{{0,600}}$/.test(next) || new URL(next, location.origin).origin !== location.origin) next = '/';
    }} catch (error) {{ next = '/'; }}
    history.replaceState(null, '', '/auth');
    const status = document.getElementById('status');
    if (!token) {{ status.textContent = 'This sign-in link has no token. Open Token Meter from the menu bar, a tray icon, or scripts/open-dashboard.'; return; }}
    try {{
      const response = await fetch('/auth', {{method: 'POST', headers: {{'{header}': token}}, credentials: 'same-origin'}});
      if (!response.ok) throw new Error(String(response.status));
      location.replace(next);
    }} catch (error) {{
      status.textContent = 'Token Meter could not sign this browser in. Open it again from the menu bar, a tray icon, or scripts/open-dashboard.';
    }}
  }})();
  </script>
</body>
</html>
""".format(style=_PAGE_STYLE, header=AUTH_HEADER)
