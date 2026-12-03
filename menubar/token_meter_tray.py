#!/usr/bin/env python3
"""Linux StatusNotifier/AppIndicator companion for Token Meter."""
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

BASE_URL = os.environ.get("TOKEN_METER_URL", "http://127.0.0.1:8722").rstrip("/")
STATE_URL = BASE_URL + "/menubar"
TOKENOMICS_URL = "https://www.splunk.com/en_us/products/tokenomics.html"
API_TOKEN_PATH = os.path.expanduser(os.environ.get("TOKEN_METER_API_TOKEN", "~/.token-meter/api-token"))
_API_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_OWNER_MODULE = None


def read_api_token(path=None):
    """The owner's 0600 API token; the server answers data requests only with it."""
    try:
        with open(path or API_TOKEN_PATH, encoding="ascii") as handle:
            token = handle.read(256).strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token if _API_TOKEN_RE.fullmatch(token) else None


def server_listener_owned():
    """True only when the listener on Token Meter's port runs under this account.

    Loopback ports are shared by every local account; the token is never sent to
    a listener another account started.
    """
    global _OWNER_MODULE
    parts = urlsplit(BASE_URL)
    if parts.hostname not in ("127.0.0.1", "localhost") or not parts.port:
        return False
    if _OWNER_MODULE is None:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "token_meter", "platforms", "listener_owner.py")
        try:
            spec = importlib.util.spec_from_file_location("token_meter_listener_owner", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except (OSError, ImportError, AttributeError):
            return False
        _OWNER_MODULE = module
    return _OWNER_MODULE.listener_owned_by_current_user("127.0.0.1", parts.port) is True


def verified_token(path=None, owner_check=None):
    token = read_api_token(path)
    if token and (owner_check or server_listener_owned)():
        return token
    return None


def auth_headers(headers=None, path=None, owner_check=None):
    merged = dict(headers or {})
    token = verified_token(path, owner_check)
    if token:
        merged["Authorization"] = "Bearer " + token
    return merged


def signed_in_url(url, path=None, owner_check=None):
    """The /auth link that trades the token for the browser's session cookie."""
    parts = urlsplit(url)
    if parts.hostname not in ("127.0.0.1", "localhost"):
        return url
    token = verified_token(path, owner_check)
    if not token:
        return url
    target = (parts.path or "/") + (("#" + parts.fragment) if parts.fragment else "")
    return f"{parts.scheme}://{parts.netloc}/auth#t={token}&next={quote(target, safe='')}"


def private_launcher(url, home=None):
    """A 0600 redirect page in a private directory, so the token never appears in argv.

    The directory sits directly in the home folder, not /tmp or a dot-folder, because
    snap and Flatpak browsers cannot read the host /tmp or hidden home folders.
    """
    base = home or os.path.expanduser("~")
    try:
        directory = tempfile.mkdtemp(prefix="token-meter-open-", dir=base)
    except OSError:
        directory = tempfile.mkdtemp(prefix="token-meter-open-")
    page = os.path.join(directory, "open.html")
    descriptor = os.open(page, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write('<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
                     "<script>location.replace(" + json.dumps(url) + ")</script>")
    return directory, page


def sweep_stale_launchers(home=None, max_age=300.0):
    """Remove sign-in pages a previous tray left behind when it quit before cleanup."""
    base = home or os.path.expanduser("~")
    try:
        names = os.listdir(base)
    except OSError:
        return
    for name in names:
        directory = os.path.join(base, name)
        if not name.startswith("token-meter-open-") or os.path.islink(directory):
            continue
        try:
            if os.stat(directory).st_uid == os.getuid() and time.time() - os.stat(directory).st_mtime > max_age:
                remove_launcher(directory)
        except OSError:
            continue


def remove_launcher(directory):
    for name in ("open.html",):
        try:
            os.unlink(os.path.join(directory, name))
        except OSError:
            pass
    try:
        os.rmdir(directory)
    except OSError:
        pass
CONFIG_HOME = os.path.expanduser(os.environ.get("XDG_CONFIG_HOME", "~/.config"))
STATE_PATH = os.path.join(CONFIG_HOME, "token-meter", "tray.json")
MAX_RECENT_SESSIONS = 10
MAX_PROVIDERS = 5
MAX_PROVIDER_WINDOWS = 4
MENU_TABS = (
    ("run", "Run"),
    ("overview", "All"),
    ("claude", "Claude"),
    ("codex", "Codex"),
    ("cursor", "Cursor"),
)
TITLE_METRICS = (
    ("cost", "Cost"),
    ("speed", "Output speed"),
    ("context", "Context"),
    ("model", "Model"),
    ("limits", "Limits"),
    ("today_spend", "Today spend"),
)
DEFAULT_TITLE_METRICS = ("cost", "speed", "today_spend")
STATUS_DISPLAY_MODES = (
    ("automatic", "Automatic"),
    ("text", "Cost + speed text"),
    ("icon", "Icon only"),
)
QUOTA_THRESHOLDS = (80, 90, 95)
DEFAULT_STATE = {
    "pinned_session": None,
    "selected_tab": "run",
    "title_metrics": list(DEFAULT_TITLE_METRICS),
    "status_display_mode": "automatic",
}
NOTIFICATION_CONSUMER = "token-meter-tray"
MAX_NOTIFICATIONS_PER_POLL = 5
# Claims run on the GTK main loop; keep a stalled server from freezing the menu.
NOTIFICATION_POST_TIMEOUT_S = 2
# Notification decisions moved to the server; these keys are read once to migrate and then dropped.
LEGACY_NOTIFICATION_KEYS = (
    "quota_alerts_enabled", "quota_alert_threshold", "quota_notification_states",
    "budget_notification_states", "budget_exceeded_notification_months",
    "quota_observation_established",
)


def normalize_status_display_mode(value):
    if isinstance(value, str) and value in {mode for mode, _label in STATUS_DISPLAY_MODES}:
        return value
    return "automatic"


def desktop_is_kde(value):
    return "kde" in {part.strip().lower() for part in str(value or "").split(":")}


def status_display_label(title, mode):
    # AppIndicator has no reliable screen-width signal; Automatic preserves
    # the existing Linux text label, while Icon only explicitly hides it.
    return "" if normalize_status_display_mode(mode) == "icon" else str(title or "")


def metric_available(availability, metric):
    if not isinstance(availability, dict) or metric not in availability:
        return True
    return bool(availability.get(metric))


def atomic_write_json(path, payload):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def money(value):
    value = float(value or 0)
    if abs(value) >= 1:
        return f"${value:.2f}"
    return f"${value:.3f}"


def cache_countdown_label(window, now=None):
    if not isinstance(window, dict) or window.get("basis") not in ("recorded", "documented"):
        return "Cache timer: unavailable"
    try:
        anchor, duration = float(window["anchor_ts"]), float(window["window_s"])
        if not math.isfinite(anchor) or not math.isfinite(duration) or anchor <= 0 or duration <= 0:
            raise ValueError
        maximum = window.get("max_window_s")
        maximum = float(maximum) if maximum is not None else None
        if maximum is not None and (not math.isfinite(maximum) or maximum < duration):
            maximum = None
    except (KeyError, TypeError, ValueError):
        return "Cache timer: unavailable"
    elapsed = max(0, (time.time() if now is None else now) - anchor)
    left = duration - elapsed
    estimated = window["basis"] == "documented"
    if left > 0:
        seconds = math.ceil(left)
        clock = f"{(seconds + 30) // 60}m" if seconds >= 600 else f"{seconds // 60}:{seconds % 60:02d}"
        status = f"{'about ' if estimated else ''}{clock} left"
    elif maximum is None or maximum > elapsed or (estimated and maximum > duration):
        status = "may have expired"
    else:
        status = "likely expired" if estimated else "expired"
    delta = window.get("cold_cost_delta")
    if isinstance(delta, (int, float)) and not isinstance(delta, bool) and math.isfinite(delta) and delta >= 0:
        cost = f"estimated extra cold cost {money(delta)}"
    else:
        cost = "cold cost unavailable"
    return f"Cache timer: {status} · {cost}"


GOAL_METRIC_LABELS = {
    "tokens": "Tokens",
    "spend": "Spend", "output_per_dollar": "Output/$", "cost_per_1k_lines": "$/1K lines",
    "context_load": "Context", "reasoning_ratio": "Reasoning", "frontier_share": "Frontier",
}
GOAL_STATUS_LABELS = {
    "on_track": "On track", "at_risk": "At risk", "met": "Met", "missed": "Missed",
    "no_result": "No result", "ended": "Ended",
}


def goal_value(metric, value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "--"
    if metric == "spend":
        return money(value)
    if metric == "tokens":
        return compact_number(value)
    if metric == "output_per_dollar":
        return f"{value / 1000:.1f}K" if value >= 1000 else f"{value:.0f}"
    if metric == "cost_per_1k_lines":
        return money(value)
    if metric == "context_load":
        return f"{value:.2f}x"
    return f"{value:.1f}%"


def goal_menu_title(goal):
    """Same compact numeric label as the macOS companion; no titles or project names."""
    metric = str(goal.get("metric") or "")
    kind = goal.get("scope_kind")
    agent = str(goal.get("agent") or "Agent")
    try:
        count = min(32, max(0, int(goal.get("model_count") or 0)))
    except (ValueError, TypeError, OverflowError):
        count = 0
    scope = ("OpenCode" if agent == "opencode" else agent.capitalize()) if kind == "agent" else (
        str(goal.get("model") or "Model")[:60] if kind == "model" else
        f"{count} models" if kind == "models" and count else "Models" if kind == "models" else "All")
    sign = "≤" if goal.get("comparison") != "at_least" else "≥"
    status = GOAL_STATUS_LABELS.get(goal.get("status"), "No result")
    return (f"{scope} {GOAL_METRIC_LABELS.get(metric, metric)}: {goal_value(metric, goal.get('value'))} / "
            f"{sign}{goal_value(metric, goal.get('target'))} · {status}")


def compact_scaled(value, suffix):
    if value >= 100:
        pattern = "%.0f"
    elif value >= 10:
        pattern = "%.1f"
    else:
        pattern = "%.2f"
    number = pattern % value
    while "." in number and number.endswith("0"):
        number = number[:-1]
    if number.endswith("."):
        number = number[:-1]
    return number + suffix


def compact_number(value):
    value = int(value or 0)
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    if magnitude >= 1_000_000_000:
        return sign + compact_scaled(magnitude / 1_000_000_000, "B")
    if magnitude >= 1_000_000:
        return sign + compact_scaled(magnitude / 1_000_000, "M")
    if magnitude >= 1_000:
        return sign + compact_scaled(magnitude / 1_000, "k")
    return f"{value:,}"


def format_token_rate(value):
    value = float(value or 0)
    if value >= 100:
        return f"{value:.0f}"
    if value >= 10:
        return f"{value:.1f}"
    return f"{value:.2f}"


def format_compact_duration(seconds):
    seconds = max(0, int(seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    remaining_minutes = minutes % 60
    if hours < 48:
        return f"{hours}h" + (f" {remaining_minutes}m" if remaining_minutes else "")
    days = hours // 24
    remaining_hours = hours % 24
    return f"{days}d" + (f" {remaining_hours}h" if remaining_hours else "")


def percentage(value):
    if value is None:
        return "--"
    return f"{float(value):.0f}%"


def reset_label(reset_at):
    if not reset_at:
        return "reset time unavailable"
    remaining = max(0, int(float(reset_at) - time.time()))
    if remaining <= 0:
        return "reset pending"
    return f"resets in {format_compact_duration(remaining)}"


def provider_name(provider, catalog=None):
    value = str(provider or "unknown-runtime")
    catalog = catalog if isinstance(catalog, dict) else {}
    presentation = catalog.get(value) or catalog.get("unknown-runtime") or {}
    fallback = value.replace("-", " ").replace("_", " ").title()
    return str(presentation.get("label") or fallback or "Unknown Runtime")


def session_identifier(session):
    name = str(session.get("name") or "").strip()
    if name:
        return name
    project = str(session.get("project") or "").strip()
    if project:
        return os.path.basename(os.path.expanduser(project))
    session_id = str(session.get("id") or "")
    return session_id[:12]


def session_menu_title(session, catalog=None):
    provider = str(session.get("provider") or "unknown-runtime")
    catalog = catalog if isinstance(catalog, dict) else {}
    label = (
        provider_name(provider, catalog)
        if provider in catalog else
        str(session.get("label") or provider_name(provider, catalog))
    )
    return f"{label} · {session_identifier(session)}"


def parse_monthly_budget(payload):
    if not isinstance(payload, dict):
        return None
    configured = bool(payload.get("configured"))
    settings = payload.get("settings") if isinstance(payload.get("settings"), dict) else {}
    thresholds = [
        int(value)
        for value in (settings.get("thresholds") or [])
        if isinstance(value, (int, float))
    ]
    if not thresholds:
        thresholds = [80, 90, 100]
    scopes = []
    for row in payload.get("runtimes") or []:
        if not isinstance(row, dict):
            continue
        allocation = float(row.get("allocation") or 0)
        provider = row.get("provider")
        if not provider:
            continue
        percent = (
            float(row.get("percent") or 0) * 100
            if allocation > 0 else 0
        )
        scopes.append({
            "id": str(provider),
            "label": str(row.get("label") or str(provider).title()),
            "spend": float(row.get("spend") or 0),
            "budget": allocation,
            "percent": percent,
        })
    if configured:
        scopes.insert(0, {
            "id": "overall",
            "label": "Overall",
            "spend": float(payload.get("spend") or 0),
            "budget": float(payload.get("budget") or 0),
            "percent": float(payload.get("percent") or 0) * 100,
        })
    return {
        "month": str(payload.get("month") or ""),
        "configured": configured,
        "spend": float(payload.get("spend") or 0),
        "budget": float(payload.get("budget") or 0),
        "percent": float(payload.get("percent") or 0) * 100,
        "lower_bound": bool(payload.get("lower_bound")),
        "native_notifications": True if settings.get("native_notifications") is None
        else bool(settings.get("native_notifications")),
        "thresholds": thresholds,
        "scopes": scopes,
    }


def budget_exceeded_scopes(budget):
    if not budget:
        return []
    return [
        scope for scope in budget.get("scopes") or []
        if scope.get("id") != "overall" and float(scope.get("percent") or 0) >= 100
    ]


def budget_any_exceeded(budget):
    if not budget or not budget.get("configured"):
        return False
    if float(budget.get("percent") or 0) >= 100:
        return True
    return bool(budget_exceeded_scopes(budget))


def budget_compact_label(budget):
    if not budget or not budget.get("configured"):
        return "Budget not set"
    runtime = budget_exceeded_scopes(budget)
    if runtime:
        scope = runtime[0]
        return f"⚠︎ {scope['label']} · {int(round(scope['percent']))}%"
    if float(budget.get("percent") or 0) >= 100:
        return f"⚠︎ Overall · {int(round(budget['percent']))}%"
    prefix = "≥" if budget.get("lower_bound") else ""
    return f"{prefix}{int(round(budget['percent']))}% budget"


def budget_tooltip(budget):
    if not budget or not budget.get("configured"):
        return "Monthly budget is not configured."
    prefix = "At least " if budget.get("lower_bound") else ""
    lines = [
        f"{prefix}{money(budget['spend'])} of {money(budget['budget'])} "
        f"recorded for {budget['month']}."
    ]
    for scope in budget_exceeded_scopes(budget):
        lines.append(
            f"{scope['label']}: {money(scope['spend'])} of {money(scope['budget'])} "
            f"({int(round(scope['percent']))}%)."
        )
    return "\n".join(lines)


def provider_is_fresh(provider):
    if not isinstance(provider, dict):
        return False
    return provider.get("status") == "ok" and not provider.get("stale")


def highest_quota_window(provider):
    windows = provider.get("windows") or []
    best = None
    for window in windows:
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if used is None:
            continue
        if best is None or float(used) > float(best.get("used_percent") or 0):
            best = window
    return best


def most_constrained_quota(providers):
    best = None
    for provider in providers or []:
        if not provider_is_fresh(provider):
            continue
        for window in provider.get("windows") or []:
            if not isinstance(window, dict) or window.get("used_percent") is None:
                continue
            candidate = (provider, window)
            if best is None or float(window["used_percent"]) > float(best[1]["used_percent"]):
                best = candidate
    return best


def window_compact_kind(window):
    kind = str((window or {}).get("kind") or "extra")
    if kind == "session":
        return "session"
    if kind == "weekly":
        return "weekly"
    if kind == "monthly":
        return "monthly"
    return str((window or {}).get("label") or "quota").lower()


def limits_status_title(providers):
    constrained = most_constrained_quota(providers)
    if not constrained:
        return None
    provider, window = constrained
    label = provider.get("label") or str(provider.get("id") or "Provider").title()
    return f"{label} {percentage(window.get('used_percent'))} · {window_compact_kind(window)}"


def snapshot_labels(state):
    availability = state.get("availability") or {}
    source = state.get("source") or {}
    context = state.get("context") or {}
    cache = state.get("cache") or {}
    throughput = state.get("throughput") or {}
    live_throughput = state.get("live_throughput") or {}
    cost_available = metric_available(availability, "cost")
    tokens_available = metric_available(availability, "tokens")
    cache_available = metric_available(availability, "cache")
    throughput_available = metric_available(availability, "throughput")
    selected_throughput = (
        live_throughput
        if throughput_available and live_throughput.get("available")
        else throughput
    )
    today_spend = state.get("today_spend") or {}
    today_spend_available = bool(today_spend.get("available"))
    estimated_cost = bool(state.get("cost_approx") or source.get("approximate_cost"))
    estimated_tokens = bool(source.get("token_estimate"))
    context_pct = context.get("latest_pct")
    cost_label = (
        f"{money(state.get('total_cost'))}{' est' if estimated_cost else ''}"
        if cost_available else "--"
    )
    if context_pct is None:
        context_label = "--% ctx"
    else:
        pct = float(context_pct)
        if pct <= 1:
            pct *= 100
        context_label = f"{int(round(pct))}% ctx"
    if throughput_available and selected_throughput.get("available") and selected_throughput.get("output_tps"):
        output_speed_label = (
            f"{format_token_rate(selected_throughput['output_tps'])} tok/s"
            f"{' est' if estimated_tokens else ''}"
        )
    else:
        output_speed_label = "-- tok/s"
    if cache_available and int(cache.get("total") or 0) > 0:
        share = int(round(float(cache.get("input_share") or 0) * 100))
        cache_label = f"{share}% input cached - {compact_number(cache.get('total'))}"
    elif cache_available:
        cache_label = "no cache yet"
    else:
        cache_label = "unavailable"
    tokens_label = (
        f"{compact_number(state.get('total_tokens'))}{' est' if estimated_tokens else ''}"
        if tokens_available else "--"
    )
    today_spend_label = (
        f"${float(today_spend.get('total_cost') or 0):.0f}"
        f"{' est' if today_spend.get('estimated') else ''}"
        if today_spend_available else "--"
    )
    menu_bar_context_label = "--%"
    if context_pct is not None:
        pct = float(context_pct)
        if pct <= 1:
            pct *= 100
        menu_bar_context_label = f"{int(round(pct))}%"
    return {
        "model": str(state.get("model") or source.get("model") or "unknown"),
        "cost_label": cost_label,
        "menu_bar_cost_label": (
            f"${float(state.get('total_cost') or 0):.0f}"
            if cost_available else "--"
        ),
        "context_label": context_label,
        "menu_bar_context_label": menu_bar_context_label,
        "output_speed_label": output_speed_label,
        "menu_bar_output_speed_label": (
            f"{float(selected_throughput['output_tps']):.0f} tok/s"
            if throughput_available and selected_throughput.get("available") and selected_throughput.get("output_tps")
            else "-- tok/s"
        ),
        "cache_label": cache_label,
        "tokens_label": tokens_label,
        "today_spend_label": today_spend_label,
        "estimated_cost": estimated_cost,
        "estimated_tokens": estimated_tokens,
        "cost_available": cost_available,
        "tokens_available": tokens_available,
        "cache_available": cache_available,
        "throughput_available": throughput_available,
        "today_spend_available": today_spend_available,
        "last_turn_cost": money(state.get("last_turn_cost")) if cost_available else "--",
        "turns": int(state.get("turns") or 0),
        "context_tokens": compact_number(context.get("latest")),
        "context_window": compact_number(context.get("window")),
        "pricing_note": str(source.get("pricing_note") or ""),
        "provider_label": str(source.get("label") or state.get("provider") or "Current session"),
        "project_label": str(source.get("project") or "Current session"),
    }


def idle_label(state, pinned):
    if state.get("ended"):
        base = "pinned log"
    else:
        idle_seconds = int(state.get("idle_s") or 0)
        if idle_seconds < 60:
            base = f"live - {idle_seconds}s idle"
        else:
            base = f"live - {idle_seconds // 60}m idle"
    return f"pinned · {base}" if pinned else base


def run_header_title(state):
    source = state.get("source") or {}
    label = str(source.get("label") or state.get("provider") or "Token Meter")
    project = str(source.get("project") or state.get("project") or "").strip()
    if not project:
        return label
    return f"{label} - {os.path.basename(os.path.expanduser(project))}"


def tray_status_title(state, title_metrics, providers, budget, offline=False):
    if offline:
        return "TM off"
    labels = snapshot_labels(state)
    parts = []
    for metric in TITLE_METRICS:
        key = metric[0]
        if key not in title_metrics:
            continue
        if key == "cost":
            parts.append(labels["menu_bar_cost_label"])
        elif key == "speed":
            parts.append(labels["menu_bar_output_speed_label"])
        elif key == "context":
            parts.append(labels["menu_bar_context_label"])
        elif key == "model":
            parts.append(labels["model"])
        elif key == "limits":
            limits = limits_status_title(providers)
            if limits:
                parts.append(limits)
        elif key == "today_spend":
            parts.append(labels["today_spend_label"])
    base = " · ".join(parts) if parts else "TM"
    if budget_any_exceeded(budget):
        return f"⚠︎ {base}"
    return base


def tray_status_tooltip(state, title_metrics, providers, budget, offline=False):
    if offline:
        return "Token Meter · Server offline"
    labels = snapshot_labels(state)
    today_spend = state.get("today_spend") or {}
    today_spend_value = (
        f"{money(today_spend.get('total_cost'))}"
        f"{' est' if today_spend.get('estimated') else ''}"
        if today_spend.get("available") else "--"
    )
    descriptions = {
        "cost": ("Current session cost", labels["cost_label"]),
        "speed": ("Output speed", labels["output_speed_label"]),
        "context": ("Current session context", labels["context_label"]),
        "model": ("Current session model", labels["model"]),
        "today_spend": ("Today's spend across sessions", today_spend_value),
    }
    parts = []
    for metric, _label in TITLE_METRICS:
        if metric not in title_metrics:
            continue
        if metric == "limits":
            limits = limits_status_title(providers)
            if limits:
                parts.append(f"Provider limits: {limits}")
            continue
        description, value = descriptions[metric]
        parts.append(f"{description}: {value}")
    if not parts:
        parts.append("Token Meter")
    if budget_any_exceeded(budget):
        parts.insert(0, "Monthly budget exceeded")
    return "\n".join(parts)


def parse_notification_feed(value):
    """Read the server's v1 notification feed; anything else means no notifications."""
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        return None
    prefs = value.get("prefs") if isinstance(value.get("prefs"), dict) else {}
    actions = value.get("actions") if isinstance(value.get("actions"), dict) else {}
    threshold = prefs.get("quota_threshold")
    events = []
    for row in value.get("events") or []:
        if not isinstance(row, dict):
            continue
        if not all(isinstance(row.get(key), str) and row.get(key) for key in ("id", "title", "body")):
            continue
        created = row.get("created_at")
        events.append({
            "id": row["id"], "title": row["title"], "body": row["body"],
            "link": row.get("link") if isinstance(row.get("link"), str) else "",
            "created_at": float(created) if isinstance(created, (int, float)) else 0.0,
            "claimable": row.get("claimable") is True,
        })
    return {
        "events": events,
        "prefs_source": str(prefs.get("source") or "default"),
        "quota_alerts": prefs.get("quota_alerts") is not False,
        "quota_threshold": threshold if threshold in QUOTA_THRESHOLDS else 80,
        "token": str(actions.get("token") or ""),
    }


def deliverable_notifications(feed):
    """Claimable events, oldest first, a few per poll so a backlog never floods the desktop."""
    if not feed:
        return []
    pending = sorted((e for e in feed["events"] if e["claimable"]), key=lambda e: e["created_at"])
    return pending[:MAX_NOTIFICATIONS_PER_POLL]


def post_json(path, body, token):
    """POST to the local server with the action token; returns (ok, response object)."""
    data = json.dumps(body).encode("utf-8")
    request = Request(BASE_URL + path, data=data, method="POST", headers=auth_headers({
        "Content-Type": "application/json", "X-Token-Meter-Action": token,
    }))
    try:
        with urlopen(request, timeout=NOTIFICATION_POST_TIMEOUT_S) as response:
            payload = json.load(response)
            return 200 <= response.status < 300, payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, URLError):
        return False, {}


def notification_session_url(link):
    if not isinstance(link, str) or not link.startswith("/sessions/"):
        return None
    session = link[len("/sessions/"):]
    if (not session or len(session) > 240 or session in (".", "..")
            or session != session.strip() or any(ord(c) < 32 or c in "/\\?#%" for c in session)):
        return None
    return BASE_URL + "/sessions/" + quote(session, safe="")


def _deliver_notification(title, body, link, opener):
    url = notification_session_url(link)
    if url:
        try:
            result = subprocess.run(["notify-send", "--action=open=Open session", "--", title, body],
                                    capture_output=True, text=True, timeout=120, check=False)
            if result.returncode == 0:
                if result.stdout.strip() == "open":
                    opener(url)
                return
        except subprocess.TimeoutExpired:
            return  # The notification was sent; waiting for a click timed out.
        except OSError:
            pass
    try:
        subprocess.Popen(
            ["notify-send", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def deliver_notification(title, body, link="", opener=None):
    if os.environ.get("TOKEN_METER_TRAY_SMOKE") == "1":
        return
    thread = threading.Thread(target=_deliver_notification, args=(title, body, link, opener), daemon=True)
    thread.start()


def dashboard_url(panel, pinned_session=None, include_pinned_session=True):
    if include_pinned_session and pinned_session:
        return f"{BASE_URL}/sessions/{quote(pinned_session, safe='')}#{panel.lstrip('#')}"
    return f"{BASE_URL}/#{panel.lstrip('#')}"


GTK_AVAILABLE = False
try:
    import gi
    gi.require_version("Gtk", "3.0")
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator
    except (ValueError, ImportError):
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3 as AppIndicator
    from gi.repository import Gio, GLib, Gtk
    GTK_AVAILABLE = True
except (ImportError, ValueError):
    AppIndicator = None
    Gio = GLib = Gtk = None


_SNI_XML = """<node><interface name="org.kde.StatusNotifierItem">
<method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
<property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/><property name="IconPixmap" type="a(iiay)" access="read"/>
<property name="AttentionIconName" type="s" access="read"/><property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
<property name="OverlayIconName" type="s" access="read"/><property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
<property name="ToolTip" type="(sa(iiay)ss)" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
<property name="Menu" type="o" access="read"/><property name="XAyatanaLabel" type="s" access="read"/>
<property name="XAyatanaLabelGuide" type="s" access="read"/>
<signal name="NewTitle"/><signal name="NewToolTip"/><signal name="XAyatanaNewLabel"><arg type="s"/><arg type="s"/></signal>
</interface></node>"""


class TooltipIndicator:
    """StatusNotifier facade that adds ToolTip while reusing Ayatana's menu."""
    path = "/org/token_meter/StatusNotifierItem"
    interface = "org.kde.StatusNotifierItem"
    menu_path = "/org/ayatana/NotificationItem/token_meter/Menu"

    def __init__(self, indicator):
        self.indicator = indicator
        self.title, self.label, self.guide = "Token Meter", "", ""
        self.connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        node = Gio.DBusNodeInfo.new_for_xml(_SNI_XML)
        self.registration = self.connection.register_object(
            self.path, node.interfaces[0], self._method, self._property, None)
        self.watch = Gio.bus_watch_name_on_connection(
            self.connection, "org.kde.StatusNotifierWatcher", Gio.BusNameWatcherFlags.NONE,
            self._watcher_appeared, self._watcher_vanished)

    def _watcher_appeared(self, connection, _name, _owner):
        try:
            connection.call_sync("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self.path,)), None, Gio.DBusCallFlags.NONE, 3000, None)
            self.indicator.set_status(AppIndicator.IndicatorStatus.PASSIVE)
        except GLib.Error:
            self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)

    def _watcher_vanished(self, *_args):
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)

    def _method(self, _connection, _sender, _path, _interface, _method, _params, invocation):
        invocation.return_value(None)

    def _property(self, _connection, _sender, _path, _interface, name):
        properties = {
            "Category": ("s", "ApplicationStatus"), "Id": ("s", "token-meter"),
            "Title": ("s", "Token Meter"), "Status": ("s", "Active"),
            "IconName": ("s", "utilities-system-monitor"), "AttentionIconName": ("s", ""),
            "OverlayIconName": ("s", ""), "IconPixmap": ("a(iiay)", []),
            "AttentionIconPixmap": ("a(iiay)", []), "OverlayIconPixmap": ("a(iiay)", []),
            "ToolTip": ("(sa(iiay)ss)", ("utilities-system-monitor", [], "Token Meter", self.title)),
            "ItemIsMenu": ("b", True), "Menu": ("o", self.menu_path),
            "XAyatanaLabel": ("s", self.label), "XAyatanaLabelGuide": ("s", self.guide),
        }
        signature, value = properties[name]
        return GLib.Variant(signature, value)

    def _signal(self, name, value=None):
        self.connection.emit_signal(None, self.path, self.interface, name, value)

    def set_title(self, title):
        self.title = title
        self.indicator.set_title(title)
        self._signal("NewToolTip")

    def set_label(self, label, guide):
        self.label, self.guide = label, guide
        self.indicator.set_label(label, guide)
        self._signal("XAyatanaNewLabel", GLib.Variant("(ss)", (label, guide)))


class DesktopNotifications:
    """Deliver session actions over the desktop notification protocol."""
    name = "org.freedesktop.Notifications"
    path = "/org/freedesktop/Notifications"

    def __init__(self):
        self.connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.actions = {}
        self.generation = 0
        for signal, callback in (("ActionInvoked", self._action), ("NotificationClosed", self._closed)):
            self.connection.signal_subscribe(self.name, self.name, signal, self.path, None,
                                             Gio.DBusSignalFlags.NONE, callback)
        self.connection.signal_subscribe("org.freedesktop.DBus", "org.freedesktop.DBus",
            "NameOwnerChanged", "/org/freedesktop/DBus", self.name,
            Gio.DBusSignalFlags.NONE, self._owner_changed)

    def _owner_changed(self, _connection, _sender, _path, _interface, _signal, params):
        _name, old_owner, _new_owner = params.unpack()
        if old_owner:
            self.generation += 1
            self.actions.clear()

    def _action(self, _connection, _sender, _path, _interface, _signal, params):
        notification_id, action = params.unpack()
        if action == "open":
            target = self.actions.pop(notification_id, None)
            if target:
                target[1](target[0])

    def _closed(self, _connection, _sender, _path, _interface, _signal, params):
        notification_id, _reason = params.unpack()
        self.actions.pop(notification_id, None)

    def show(self, title, body, link, opener):
        if os.environ.get("TOKEN_METER_TRAY_SMOKE") == "1":
            return
        url = notification_session_url(link)
        if not url or not opener:
            deliver_notification(title, body)
            return
        self.connection.call(self.name, self.path, self.name, "GetCapabilities", None,
            GLib.VariantType.new("(as)"), Gio.DBusCallFlags.NONE, 3000, None,
            self._capabilities, (title, body, url, opener, self.generation))

    def _capabilities(self, connection, result, context):
        title, body, url, opener, generation = context
        if generation != self.generation:
            return
        try:
            capabilities = connection.call_finish(result).unpack()[0]
        except GLib.Error:
            deliver_notification(title, body)
            return
        actions = ["open", "Open session"] if "actions" in capabilities else []
        params = GLib.Variant("(susssasa{sv}i)",
                              ("Token Meter", 0, "", title, body, actions, {}, -1))
        connection.call(self.name, self.path, self.name, "Notify", params,
            GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 3000, None,
            self._notified, (title, body, (url, opener) if actions else None, generation))

    def _notified(self, connection, result, context):
        title, body, target, generation = context
        if generation != self.generation:
            return
        try:
            notification_id = connection.call_finish(result).unpack()[0]
        except GLib.Error as exc:
            if Gio.DBusError.is_remote_error(exc):
                deliver_notification(title, body)
            # A timed-out call may already have displayed the notification;
            # do not risk showing a duplicate.
            return
        if target:
            if len(self.actions) >= 128:
                self.actions.pop(next(iter(self.actions)))
            self.actions[notification_id] = target


def gtk_requirements_message():
    return (
        "Token Meter's Linux tray needs GTK 3, PyGObject, and Ayatana AppIndicator.\n"
        "Debian/Ubuntu: sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1\n"
        "Fedora: sudo dnf install python3-gobject libayatana-appindicator-gtk3\n"
        "Arch: sudo pacman -S python-gobject libayatana-appindicator"
    )


class TokenMeterTray:
    """Grouped GTK menu built once and updated in place."""

    def __init__(self):
        self.settings = self.load_state()
        self.pinned_session = self.settings.get("pinned_session")
        self.selected_tab = self.settings.get("selected_tab") or "run"
        self.title_metrics = set(self.settings.get("title_metrics") or DEFAULT_TITLE_METRICS)
        self.status_display_mode = normalize_status_display_mode(
            self.settings.get("status_display_mode")
        )
        self.notification_feed = None
        self.legacy_notification_prefs_handled = False
        self.snapshot = {}
        self.monthly_budget = None
        self.goals = {}
        self.provider_quotas = []
        self.error = "Waiting for Token Meter"
        self.menu_open = False
        self.pending_refresh = False
        try:
            self.desktop_notifications = DesktopNotifications()
        except (GLib.Error, TypeError, AttributeError):
            self.desktop_notifications = None
        self.indicator = AppIndicator.Indicator.new(
            "token-meter", "utilities-system-monitor",
            AppIndicator.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.indicator.set_title("Token Meter")
        self.menu = Gtk.Menu()
        self.menu.connect("show", self._on_menu_show)
        self.menu.connect("hide", self._on_menu_hide)
        self.connection_item = self._metric_item("")
        self.tab_separator = Gtk.SeparatorMenuItem()
        self.view_item, self.view_menu = self._submenu_item("View")
        self.tab_items = {}
        tab_group = None
        for tab_id, tab_label in MENU_TABS:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(tab_group, tab_label)
            tab_group = item
            item.token_meter_tab = tab_id
            item.connect("toggled", self._on_tab_toggled)
            self.tab_items[tab_id] = item
            self.view_menu.append(item)
        self.run_header = self._metric_item("")
        self.run_items = {
            key: self._metric_item("")
            for key in (
                "model", "cost", "context", "output_speed", "tokens",
                "cache", "cache_timer", "last_execution", "monthly_budget",
            )
        }
        self.sessions_separator = Gtk.SeparatorMenuItem()
        self.sessions_item, self.sessions_menu = self._submenu_item("Recent sessions")
        self.follow_latest_item = self._action_item(
            "Follow Latest", lambda *_: self.set_pinned(None),
        )
        self.sessions_menu.append(self.follow_latest_item)
        self.session_items = []
        for _ in range(MAX_RECENT_SESSIONS):
            item = Gtk.MenuItem(label="")
            item.token_meter_session_id = None
            item.connect("activate", self._on_session_activate)
            self.session_items.append(item)
            self.sessions_menu.append(item)
        self.overview_separator = Gtk.SeparatorMenuItem()
        self.overview_items = {
            "signal": self._metric_item(""),
            "footer": self._metric_item(""),
        }
        self.overview_provider_items = [self._metric_item("") for _ in range(MAX_PROVIDERS)]
        self.provider_detail_separator = Gtk.SeparatorMenuItem()
        self.provider_detail_items = {
            "header": self._metric_item(""),
            "empty": self._metric_item(""),
            "coverage": self._metric_item(""),
            "footer": self._metric_item(""),
        }
        self.provider_detail_windows = []
        for _ in range(MAX_PROVIDER_WINDOWS):
            self.provider_detail_windows.append({
                "separator": Gtk.SeparatorMenuItem(),
                "quota": self._metric_item(""),
                "reset": self._metric_item(""),
                "pace": self._metric_item(""),
            })
        self.actions_separator = Gtk.SeparatorMenuItem()
        self.action_items = {
            "Open Dashboard": self._action_item(
                "Open Dashboard", lambda *_: self.open_dashboard(),
            ),
            "Open Spend": self._action_item(
                "Open Spend",
                lambda *_: self.open_url("#spend", include_pinned_session=False),
            ),
            "Open Budget Settings": self._action_item(
                "Open Budget Settings",
                lambda *_: self.open_url("#settings-budgets", include_pinned_session=False),
            ),
            "Open Tools": self._action_item(
                "Open Tools",
                lambda *_: self.open_url("#capabilities", include_pinned_session=False),
            ),
        }
        self.budgets_item, self.budgets_menu = self._submenu_item("Budgets")
        self.budget_empty_item = self._metric_item("")
        self.budget_overall_item = self._action_item(
            "", lambda *_: self.open_url("#settings-budgets", include_pinned_session=False),
        )
        self.budget_separator = Gtk.SeparatorMenuItem()
        self.budget_scope_items = [
            self._action_item(
                "", lambda *_: self.open_url("#settings-budgets", include_pinned_session=False),
            )
            for _ in range(MAX_PROVIDERS)
        ]
        self.budgets_menu.append(self.budget_empty_item)
        self.budgets_menu.append(self.budget_overall_item)
        self.budgets_menu.append(self.budget_separator)
        for item in self.budget_scope_items:
            self.budgets_menu.append(item)
        self.goals_item, self.goals_menu = self._submenu_item("Goals")
        self.goal_empty_item = self._metric_item("Goals are loading")
        self.goal_rows = [
            self._action_item("", lambda *_: self.open_url("#efficiency-goals", include_pinned_session=False))
            for _ in range(4)
        ]
        self.goal_open_item = self._action_item(
            "Open goals", lambda *_: self.open_url("#efficiency-goals", include_pinned_session=False),
        )
        self.goals_menu.append(self.goal_empty_item)
        for item in self.goal_rows:
            self.goals_menu.append(item)
        self.goals_menu.append(Gtk.SeparatorMenuItem())
        self.goals_menu.append(self.goal_open_item)
        self.settings_item, self.settings_menu = self._submenu_item("Settings")
        self.open_settings_item = self._action_item(
            "Open Settings",
            lambda *_: self.open_url("#settings", include_pinned_session=False),
        )
        self.settings_menu.append(self.open_settings_item)
        self.model_prices_item = self._action_item(
            "Model Prices",
            lambda *_: self.open_url("#model-pricing", include_pinned_session=False),
        )
        self.settings_menu.append(self.model_prices_item)
        self.settings_menu.append(Gtk.SeparatorMenuItem())
        self.title_metrics_item, self.title_metrics_menu = self._submenu_item("Menu bar title")
        self.title_metric_items = {}
        for metric_id, metric_label in TITLE_METRICS:
            item = Gtk.CheckMenuItem(label=metric_label)
            item.token_meter_metric = metric_id
            item.connect("toggled", self._on_title_metric_toggled)
            self.title_metric_items[metric_id] = item
            self.title_metrics_menu.append(item)
        self.title_metrics_item.set_submenu(self.title_metrics_menu)
        self.settings_menu.append(self.title_metrics_item)
        self.display_mode_item, self.display_mode_menu = self._submenu_item("Menu bar display")
        self.display_mode_items = {}
        display_mode_group = None
        for mode, label in STATUS_DISPLAY_MODES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(display_mode_group, label)
            display_mode_group = item
            item.token_meter_status_display_mode = mode
            item.connect("toggled", self._on_display_mode_toggled)
            self.display_mode_items[mode] = item
            self.display_mode_menu.append(item)
        self.display_mode_item.set_submenu(self.display_mode_menu)
        self.settings_menu.append(self.display_mode_item)
        self.quota_alerts_item = Gtk.CheckMenuItem(label="Quota notifications")
        self.quota_alerts_item.connect("toggled", self._on_quota_alerts_toggled)
        self.settings_menu.append(self.quota_alerts_item)
        self.threshold_item, self.threshold_menu = self._submenu_item("Warn at")
        self.threshold_items = {}
        threshold_group = None
        for threshold in QUOTA_THRESHOLDS:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(threshold_group, f"{threshold}%")
            threshold_group = item
            item.token_meter_threshold = threshold
            item.connect("toggled", self._on_threshold_toggled)
            self.threshold_items[threshold] = item
            self.threshold_menu.append(item)
        self.threshold_item.set_submenu(self.threshold_menu)
        self.settings_menu.append(self.threshold_item)
        self.enterprise_item = self._action_item(
            "Get Enterprise Tokenomics",
            lambda *_: self.open_external_url(TOKENOMICS_URL),
        )
        self.quit_separator = Gtk.SeparatorMenuItem()
        self.quit_item = self._action_item("Quit Token Meter Tray", lambda *_: Gtk.main_quit())
        self._assemble_menu()
        self.indicator.set_menu(self.menu)
        if (AppIndicator.__name__.endswith("AyatanaAppIndicator3")
                and desktop_is_kde(os.environ.get("XDG_CURRENT_DESKTOP"))):
            try:
                self.indicator = TooltipIndicator(self.indicator)
            except (GLib.Error, TypeError, AttributeError) as exc:
                print(f"Token Meter could not enable tray tooltips: {exc}", file=sys.stderr)
        self._poll_scheduled()
        GLib.timeout_add_seconds(1, self._tick_cache_timer)

    def _tick_cache_timer(self):
        if self.menu_open and not self.error and self.selected_tab == "run":
            self._set_item_label(self.run_items["cache_timer"],
                                 cache_countdown_label(self.snapshot.get("cache_window")))
        return True

    def _poll_scheduled(self):
        self.poll()
        power = self.snapshot.get("power")
        interval = 10 if isinstance(power, dict) and power.get("active") is True else 2
        GLib.timeout_add_seconds(interval, self._poll_scheduled)
        return False

    def _submenu_item(self, label):
        item = Gtk.MenuItem(label=label)
        item.set_reserve_indicator(True)
        submenu = Gtk.Menu()
        item.set_submenu(submenu)
        return item, submenu

    def _metric_item(self, label):
        row = Gtk.MenuItem(label=label)
        row.set_sensitive(False)
        return row

    def _action_item(self, label, callback):
        row = Gtk.MenuItem(label=label)
        row.connect("activate", callback)
        return row

    def _assemble_menu(self):
        self.menu.append(self.connection_item)
        self.menu.append(self.tab_separator)
        self.menu.append(self.view_item)
        self.menu.append(self.run_header)
        for key in self.run_items:
            self.menu.append(self.run_items[key])
        self.menu.append(self.sessions_separator)
        self.menu.append(self.sessions_item)
        self.menu.append(self.overview_separator)
        self.menu.append(self.overview_items["signal"])
        for item in self.overview_provider_items:
            self.menu.append(item)
        self.menu.append(self.overview_items["footer"])
        self.menu.append(self.provider_detail_separator)
        self.menu.append(self.provider_detail_items["header"])
        self.menu.append(self.provider_detail_items["empty"])
        for window in self.provider_detail_windows:
            self.menu.append(window["separator"])
            self.menu.append(window["quota"])
            self.menu.append(window["reset"])
            self.menu.append(window["pace"])
        self.menu.append(self.provider_detail_items["coverage"])
        self.menu.append(self.provider_detail_items["footer"])
        self.menu.append(self.budgets_item)
        self.menu.append(self.goals_item)
        self.menu.append(self.actions_separator)
        for item in self.action_items.values():
            self.menu.append(item)
        self.menu.append(self.settings_item)
        self.menu.append(self.enterprise_item)
        self.menu.append(self.quit_separator)
        self.menu.append(self.quit_item)
        self.menu.show_all()

    @staticmethod
    def _set_visible(widget, visible):
        if visible:
            widget.show()
        else:
            widget.hide()

    def _on_menu_show(self, _menu):
        self.menu_open = True

    def _on_menu_hide(self, _menu):
        self.menu_open = False
        if self.pending_refresh:
            self.pending_refresh = False
            GLib.idle_add(self._apply_menu_content)

    def load_state(self):
        try:
            with open(STATE_PATH, encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError):
            value = {}
        if not isinstance(value, dict):
            value = {}
        merged = dict(DEFAULT_STATE)
        merged.update(value)
        if not merged.get("title_metrics"):
            merged["title_metrics"] = list(DEFAULT_TITLE_METRICS)
        migrated = "today_spend_title_preference" not in value
        if migrated:
            merged["title_metrics"] = list(dict.fromkeys([
                *merged["title_metrics"], "today_spend",
            ]))
            merged["today_spend_title_preference"] = True
        merged["status_display_mode"] = normalize_status_display_mode(
            merged.get("status_display_mode")
        )
        display_mode_migrated = value.get("status_display_mode") != merged["status_display_mode"]
        if migrated or display_mode_migrated:
            persisted = dict(value)
            if migrated:
                persisted["title_metrics"] = merged["title_metrics"]
                persisted["today_spend_title_preference"] = True
            persisted["status_display_mode"] = merged["status_display_mode"]
            try:
                atomic_write_json(STATE_PATH, persisted)
            except OSError as exc:
                print(f"Token Meter could not migrate tray state: {exc}", file=sys.stderr)
        return merged

    def save_state(self):
        payload = {
            "pinned_session": self.pinned_session,
            "selected_tab": self.selected_tab,
            "title_metrics": [key for key, _ in TITLE_METRICS if key in self.title_metrics],
            "status_display_mode": self.status_display_mode,
            "today_spend_title_preference": "today_spend" in self.title_metrics,
        }
        if not self.legacy_notification_prefs_handled:
            # Keep unmigrated quota preferences until the server has taken them.
            for key in ("quota_alerts_enabled", "quota_alert_threshold"):
                if key in self.settings:
                    payload[key] = self.settings[key]
        try:
            atomic_write_json(STATE_PATH, payload)
            for key in LEGACY_NOTIFICATION_KEYS:
                if key not in payload:
                    self.settings.pop(key, None)
            self.settings.update(payload)
        except OSError as exc:
            print(f"Token Meter could not save tray state: {exc}", file=sys.stderr)

    def fetch(self):
        url = STATE_URL
        if self.pinned_session:
            url += "?session=" + quote(str(self.pinned_session), safe="")
        request = Request(url, headers=auth_headers({"Cache-Control": "no-cache", "Pragma": "no-cache"}))
        with urlopen(request, timeout=5) as response:
            if response.status != 200:
                raise URLError(f"HTTP {response.status}")
            return json.load(response)

    def poll(self):
        try:
            payload = self.fetch()
            if not isinstance(payload, dict):
                raise ValueError("unreadable response")
            if (payload.get("selection") or {}).get("missing"):
                self.pinned_session = None
                self.save_state()
            self.snapshot = payload
            self.provider_quotas = payload.get("provider_quotas") or []
            self.monthly_budget = parse_monthly_budget(payload.get("budget"))
            self.goals = payload.get("goals") if isinstance(payload.get("goals"), dict) else {}
            self.error = ""
            self._handle_notifications(parse_notification_feed(payload.get("notifications")))
        except (OSError, ValueError, URLError) as exc:
            self.snapshot = {}
            self.provider_quotas = []
            self.monthly_budget = None
            self.goals = {}
            self.error = str(exc)
        self.update_tray_label()
        self.refresh_menu_content()
        return True

    @property
    def quota_alerts_enabled(self):
        return (self.notification_feed or {}).get("quota_alerts", True)

    @property
    def quota_alert_threshold(self):
        return (self.notification_feed or {}).get("quota_threshold", 80)

    def _handle_notifications(self, feed):
        if feed is None:
            return
        self.notification_feed = feed
        self._migrate_legacy_notification_prefs(feed)
        if not feed["token"]:
            return
        for event in deliverable_notifications(feed):
            ok, result = post_json(
                "/notifications/claim",
                {"id": event["id"], "consumer": NOTIFICATION_CONSUMER},
                feed["token"],
            )
            if not ok:
                break
            if result.get("claimed") is True:
                opener = lambda url: GLib.idle_add(self.open_dashboard_address, url)
                desktop = getattr(self, "desktop_notifications", None)
                if desktop:
                    desktop.show(event["title"], event["body"], event["link"], opener)
                else:
                    deliver_notification(event["title"], event["body"], event["link"], opener)

    def _migrate_legacy_notification_prefs(self, feed):
        """Hand locally kept quota preferences to the server once, then drop every legacy key."""
        if self.legacy_notification_prefs_handled:
            return
        local = {key: self.settings[key] for key in ("quota_alerts_enabled", "quota_alert_threshold")
                 if key in self.settings}
        if feed["prefs_source"] == "default" and local:
            if not feed["token"]:
                return
            threshold = local.get("quota_alert_threshold")
            ok, _ = post_json("/settings/notifications", {
                "quota_alerts": local.get("quota_alerts_enabled", True) is not False,
                "quota_threshold": threshold if threshold in QUOTA_THRESHOLDS else 80,
                "migrate": True,
            }, feed["token"])
            if not ok:
                return
        self.legacy_notification_prefs_handled = True
        if any(key in self.settings for key in LEGACY_NOTIFICATION_KEYS):
            self.save_state()

    def _save_quota_alert_prefs(self, enabled, threshold):
        feed = self.notification_feed
        if feed and feed["token"]:
            ok, _ = post_json("/settings/notifications",
                              {"quota_alerts": enabled, "quota_threshold": threshold}, feed["token"])
            if ok:
                feed.update(quota_alerts=enabled, quota_threshold=threshold, prefs_source="saved")
        self.refresh_menu_content()

    def update_tray_label(self):
        if self.error:
            state = {}
            providers = []
            budget = None
            title = tray_status_title(state, self.title_metrics, providers, budget, offline=True)
            tooltip = tray_status_tooltip(state, self.title_metrics, providers, budget, offline=True)
            label = "TM off"
        else:
            state = self.snapshot
            providers = self.provider_quotas
            budget = self.monthly_budget
            title = tray_status_title(state, self.title_metrics, providers, budget)
            tooltip = tray_status_tooltip(state, self.title_metrics, providers, budget)
            label = title
        self.indicator.set_label(
            status_display_label(label, self.status_display_mode),
            "⚠︎ $999.99 · 999 tok/s · 100% ctx",
        )
        self.indicator.set_title(tooltip)

    def open_url(self, path="", include_pinned_session=True):
        url = dashboard_url(path, self.pinned_session, include_pinned_session)
        self.open_dashboard_address(url)

    def open_dashboard_address(self, url):
        signed_in = signed_in_url(url)
        if signed_in == url:
            self.open_external_url(url)
            return
        try:
            directory, page = private_launcher(signed_in)
        except OSError as exc:
            print(f"Token Meter could not prepare the dashboard link: {exc}", file=sys.stderr)
            self.open_external_url(url)
            return
        self.open_external_url("file://" + quote(page))
        cleanup = threading.Timer(120.0, remove_launcher, (directory,))
        cleanup.daemon = True
        cleanup.start()

    def open_external_url(self, url):
        try:
            subprocess.Popen(
                ["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            print(f"Token Meter could not open {url}: {exc}", file=sys.stderr)

    def open_dashboard(self):
        if self.pinned_session:
            self.open_url("#summary")
        else:
            self.open_url("#sessions", include_pinned_session=False)

    def set_pinned(self, session_id):
        self.pinned_session = session_id
        self.save_state()
        self.menu_open = False
        self.pending_refresh = False
        self.poll()

    def set_selected_tab(self, tab_id):
        if tab_id not in dict(MENU_TABS):
            return
        self.selected_tab = tab_id
        self.save_state()
        self.refresh_menu_content()

    def _on_tab_toggled(self, item):
        if not item.get_active():
            return
        tab_id = getattr(item, "token_meter_tab", None)
        if tab_id:
            self.set_selected_tab(tab_id)

    def _on_title_metric_toggled(self, item):
        metric = getattr(item, "token_meter_metric", None)
        if not metric:
            return
        if item.get_active():
            self.title_metrics.add(metric)
        else:
            self.title_metrics.discard(metric)
        self.settings["today_spend_title_preference"] = "today_spend" in self.title_metrics
        self.save_state()
        self.update_tray_label()
        self.refresh_menu_content()

    def _on_display_mode_toggled(self, item):
        if not item.get_active():
            return
        mode = getattr(item, "token_meter_status_display_mode", None)
        if mode not in {available for available, _label in STATUS_DISPLAY_MODES}:
            return
        self.status_display_mode = mode
        self.save_state()
        self.update_tray_label()
        self.refresh_menu_content()

    def _on_quota_alerts_toggled(self, item):
        if item.get_active() != self.quota_alerts_enabled:
            self._save_quota_alert_prefs(item.get_active(), self.quota_alert_threshold)

    def _on_threshold_toggled(self, item):
        if not item.get_active():
            return
        threshold = getattr(item, "token_meter_threshold", None)
        if threshold in QUOTA_THRESHOLDS and threshold != self.quota_alert_threshold:
            self._save_quota_alert_prefs(self.quota_alerts_enabled, threshold)

    def _on_session_activate(self, item):
        session_id = getattr(item, "token_meter_session_id", None)
        if session_id:
            self.set_pinned(session_id)

    def _set_item_label(self, item, label):
        item.set_label(label)

    def refresh_menu_content(self):
        if self.menu_open:
            self.pending_refresh = True
            return
        self._apply_menu_content()

    def _hide_run_section(self):
        self._set_visible(self.run_header, False)
        for item in self.run_items.values():
            self._set_visible(item, False)
        self._set_visible(self.sessions_separator, False)
        self._set_visible(self.sessions_item, False)

    def _hide_overview_section(self):
        self._set_visible(self.overview_separator, False)
        self._set_visible(self.overview_items["signal"], False)
        for item in self.overview_provider_items:
            self._set_visible(item, False)
        self._set_visible(self.overview_items["footer"], False)

    def _hide_provider_detail_section(self):
        self._set_visible(self.provider_detail_separator, False)
        self._set_visible(self.provider_detail_items["header"], False)
        self._set_visible(self.provider_detail_items["empty"], False)
        self._set_visible(self.provider_detail_items["coverage"], False)
        self._set_visible(self.provider_detail_items["footer"], False)
        for window in self.provider_detail_windows:
            for key in window:
                self._set_visible(window[key], False)

    def _apply_budget_menu(self):
        budget = self.monthly_budget
        has_budget = isinstance(budget, dict)
        self._set_visible(self.budget_empty_item, not has_budget)
        self._set_visible(self.budget_overall_item, has_budget)
        self._set_visible(self.budget_separator, False)
        for item in self.budget_scope_items:
            self._set_visible(item, False)
        if not has_budget:
            self._set_item_label(self.budget_empty_item, "Budget data unavailable")
            return
        if budget.get("configured"):
            overall = (
                f"Overall · {money(budget.get('spend'))} of {money(budget.get('budget'))} · "
                f"{int(round(float(budget.get('percent') or 0)))}% used"
            )
        else:
            overall = "Overall · Not set"
        self._set_item_label(self.budget_overall_item, overall)
        scopes = [scope for scope in budget.get("scopes") or [] if scope.get("id") != "overall"]
        self._set_visible(self.budget_separator, bool(scopes))
        for index, scope in enumerate(scopes):
            if index >= len(self.budget_scope_items):
                item = self._action_item(
                    "", lambda *_: self.open_url("#settings-budgets", include_pinned_session=False),
                )
                self.budget_scope_items.append(item)
                self.budgets_menu.append(item)
            item = self.budget_scope_items[index]
            allocation = float(scope.get("budget") or 0)
            label = str(scope.get("label") or scope.get("id") or "Runtime")
            if allocation > 0:
                value = (
                    f"{label} · {money(scope.get('spend'))} of {money(allocation)} · "
                    f"{int(round(float(scope.get('percent') or 0)))}% used"
                )
            else:
                value = f"{label} · Not set"
            self._set_item_label(item, value)
            self._set_visible(item, True)

    def _apply_goals_menu(self):
        goals = self.goals or {}
        items = [goal for goal in (goals.get("items") or [])[:3] if isinstance(goal, dict)]
        extra = int(goals.get("additional_count") or 0)
        empty = "Goals are loading" if goals.get("ready") is not True else "No current goals" if not items else ""
        self._set_visible(self.goal_empty_item, bool(empty))
        self._set_item_label(self.goal_empty_item, empty)
        labels = [goal_menu_title(goal) for goal in items] + ([f"+{extra} more"] if extra > 0 else [])
        for index, row in enumerate(self.goal_rows):
            self._set_visible(row, index < len(labels))
            if index < len(labels):
                self._set_item_label(row, labels[index])
        self._set_item_label(self.goal_open_item, "Open goals" if items else "Set a goal")

    def _apply_menu_content(self):
        for tab_id, item in self.tab_items.items():
            item.set_active(tab_id == self.selected_tab)
        self.quota_alerts_item.set_active(self.quota_alerts_enabled)
        for threshold, item in self.threshold_items.items():
            item.set_active(threshold == self.quota_alert_threshold)
        for metric_id, item in self.title_metric_items.items():
            item.set_active(metric_id in self.title_metrics)
        for mode, item in self.display_mode_items.items():
            item.set_active(mode == self.status_display_mode)

        if self.error:
            self._set_visible(self.connection_item, True)
            self._set_item_label(self.connection_item, f"Connection:  {self.error}")
            self._hide_run_section()
            self._hide_overview_section()
            self._hide_provider_detail_section()
            self._set_visible(self.budgets_item, False)
            self._set_visible(self.goals_item, False)
            self._set_visible(self.tab_separator, False)
            self._set_visible(self.view_item, False)
            return False

        self._set_visible(self.connection_item, False)
        self._set_visible(self.tab_separator, True)
        self._set_visible(self.view_item, True)
        self._hide_run_section()
        self._hide_overview_section()
        self._hide_provider_detail_section()
        self._set_visible(self.budgets_item, True)
        self._apply_budget_menu()
        self._set_visible(self.goals_item, True)
        self._apply_goals_menu()

        if self.selected_tab == "run":
            self._apply_run_tab()
        elif self.selected_tab == "overview":
            self._apply_overview_tab()
        else:
            self._apply_provider_tab(self.selected_tab)
        return False

    def _apply_run_tab(self):
        state = self.snapshot
        labels = snapshot_labels(state)
        self._set_visible(self.run_header, True)
        self._set_item_label(self.run_header, f"Run:  {run_header_title(state)} · {idle_label(state, bool(self.pinned_session))}")
        run_rows = {
            "model": f"Model:  {labels['model']}",
            "cost": f"Cost:  {labels['cost_label']}",
            "context": (
                f"Context:  {labels['context_label']} · "
                f"{labels['context_tokens']} / {labels['context_window']}"
            ),
            "output_speed": f"Output speed:  {labels['output_speed_label']}",
            "tokens": f"Tokens:  {labels['tokens_label']} · {labels['turns']} execs",
            "cache": f"Cache:  {labels['cache_label']}",
            "cache_timer": cache_countdown_label(state.get("cache_window")),
            "last_execution": (
                f"Last execution:  {labels['last_turn_cost']}"
                f"{' est' if labels['estimated_cost'] else ''}"
            ),
            "monthly_budget": f"Monthly budget:  {budget_compact_label(self.monthly_budget)}",
        }
        for key, label in run_rows.items():
            self._set_visible(self.run_items[key], True)
            self._set_item_label(self.run_items[key], label)

        sessions = state.get("recent_sessions") or []
        show_sessions = bool(sessions)
        self._set_visible(self.sessions_separator, show_sessions)
        self._set_visible(self.sessions_item, show_sessions)
        self._set_visible(self.follow_latest_item, show_sessions)
        for index, item in enumerate(self.session_items):
            if not show_sessions or index >= len(sessions[:MAX_RECENT_SESSIONS]):
                item.token_meter_session_id = None
                self._set_visible(item, False)
                continue
            session = sessions[index]
            session_id = str(session.get("id") or "")
            if not session_id:
                item.token_meter_session_id = None
                self._set_visible(item, False)
                continue
            marker = "✓ " if session_id == self.pinned_session else ""
            self._set_item_label(
                item,
                f"{marker}{session_menu_title(session, state.get('runtime_catalog'))}",
            )
            item.token_meter_session_id = session_id
            self._set_visible(item, True)

    def _apply_overview_tab(self):
        providers = self.provider_quotas
        self._set_visible(self.overview_separator, True)
        constrained = most_constrained_quota(providers)
        if constrained:
            provider, window = constrained
            label = provider.get("label") or str(provider.get("id") or "Provider").title()
            self._set_visible(self.overview_items["signal"], True)
            self._set_item_label(
                self.overview_items["signal"],
                "Most constrained:  "
                f"{label} · {window.get('label') or 'Quota'} · "
                f"{percentage(window.get('used_percent'))} used",
            )
        elif providers and all(row.get("status") != "loading" for row in providers):
            self._set_visible(self.overview_items["signal"], True)
            self._set_item_label(
                self.overview_items["signal"],
                "Provider limits:  No fresh provider-reported quota is available.",
            )
        ranked = sorted(
            providers,
            key=lambda row: (
                float((highest_quota_window(row) or {}).get("used_percent") or -1)
                if provider_is_fresh(row) else -1,
                str(row.get("label") or row.get("id") or ""),
            ),
            reverse=True,
        )
        for index, item in enumerate(self.overview_provider_items):
            if index >= len(ranked[:MAX_PROVIDERS]):
                self._set_visible(item, False)
                continue
            provider = ranked[index]
            window = highest_quota_window(provider)
            label = provider.get("label") or str(provider.get("id") or "Provider").title()
            if window:
                suffix = ""
                if provider.get("stale"):
                    suffix = " · stale"
                elif provider.get("status") == "error":
                    suffix = " · last good"
                value = f"{percentage(window.get('used_percent'))} · {window.get('label') or 'Quota'}{suffix}"
            else:
                value = "loading…" if provider.get("status") == "loading" else "unavailable"
            self._set_item_label(item, f"{label}:  {value}")
            self._set_visible(item, True)
        if not providers:
            self._set_visible(self.overview_items["signal"], True)
            self._set_item_label(
                self.overview_items["signal"],
                "Provider limits:  Loading provider quotas.",
            )
        self._set_visible(self.overview_items["footer"], bool(providers))
        if providers:
            self._set_item_label(
                self.overview_items["footer"],
                "Only provider-reported limits are shown · refreshes every minute",
            )

    def _apply_provider_tab(self, provider_id):
        provider = next(
            (row for row in self.provider_quotas if str(row.get("id") or "") == provider_id),
            None,
        )
        self._set_visible(self.provider_detail_separator, True)
        if not provider:
            self._set_visible(self.provider_detail_items["header"], True)
            self._set_item_label(
                self.provider_detail_items["header"],
                f"{provider_id.title()}:  Loading provider quotas.",
            )
            return
        label = provider.get("label") or provider_id.title()
        plan = str(provider.get("plan") or "").strip()
        status = provider.get("status") or "unavailable"
        age_seconds = provider.get("age_seconds")
        if provider.get("stale"):
            freshness = f"Stale · {format_compact_duration(age_seconds)} old" if age_seconds else "Stale"
        elif age_seconds is None:
            freshness = "Loading" if status == "loading" else "Not refreshed"
        elif int(age_seconds) < 10:
            freshness = "Updated now"
        else:
            freshness = f"Updated {format_compact_duration(age_seconds)} ago"
        subtitle = " · ".join(part for part in (plan or None, freshness) if part)
        self._set_visible(self.provider_detail_items["header"], True)
        self._set_item_label(self.provider_detail_items["header"], f"{label}:  {subtitle}")
        windows = provider.get("windows") or []
        self._set_visible(self.provider_detail_items["empty"], not windows)
        if not windows:
            message = provider.get("error") or "No provider-reported quota window is available."
            self._set_item_label(self.provider_detail_items["empty"], f"Quota unavailable:  {message}")
        stale = bool(provider.get("stale") or provider.get("status") == "error")
        for index, window in enumerate(self.provider_detail_windows):
            if index >= len(windows[:MAX_PROVIDER_WINDOWS]):
                for key in window:
                    self._set_visible(window[key], False)
                continue
            data = windows[index]
            pace = data.get("pace") or {}
            suffix = " · stale" if stale else ""
            self._set_visible(window["separator"], True)
            self._set_visible(window["quota"], True)
            self._set_item_label(
                window["quota"],
                f"{data.get('label') or 'Quota'}:  {percentage(data.get('used_percent'))}{suffix}",
            )
            self._set_visible(window["reset"], True)
            self._set_item_label(window["reset"], f"Reset:  {reset_label(data.get('reset_at'))}")
            show_pace = bool(pace.get("summary"))
            self._set_visible(window["pace"], show_pace)
            if show_pace:
                self._set_item_label(window["pace"], f"Pace:  {pace['summary']}")
        coverage = provider.get("coverage_note")
        self._set_visible(self.provider_detail_items["coverage"], bool(coverage))
        if coverage:
            self._set_item_label(self.provider_detail_items["coverage"], f"Coverage:  {coverage}")
        provenance = "Provider-reported" if provider.get("provenance") == "provider_reported" else "Unavailable"
        source = provider.get("source") or "Provider account"
        footer = f"{provenance} · {source} · {freshness}"
        if provider.get("status") == "error" and windows:
            footer = "Last refresh failed · showing last good values · " + footer
        self._set_visible(self.provider_detail_items["footer"], True)
        self._set_item_label(self.provider_detail_items["footer"], footer)


def run_smoke():
    request = Request(STATE_URL, headers=auth_headers({"Cache-Control": "no-cache", "Pragma": "no-cache"}))
    with urlopen(request, timeout=5) as response:
        payload = json.load(response)
    feed = parse_notification_feed(payload.get("notifications"))
    labels = snapshot_labels(payload)
    budget = parse_monthly_budget(payload.get("budget"))
    providers = payload.get("provider_quotas") or []
    title = tray_status_title(payload, set(DEFAULT_TITLE_METRICS), providers, budget)
    print(labels["output_speed_label"])
    print(f"active-title={title}")
    print(
        "budget-state="
        f"{budget_compact_label(budget)} exceeded={budget_any_exceeded(budget)}"
    )
    print(
        "tab=Run title-metrics="
        + ",".join(label for key, label in TITLE_METRICS if key in DEFAULT_TITLE_METRICS)
    )
    print(
        f"quota-alerts={'on' if (feed or {}).get('quota_alerts', True) else 'off'} "
        f"warn-at={(feed or {}).get('quota_threshold', 80)}%"
    )
    print(
        f"notifications=server feed={'v1' if feed else 'missing'} "
        f"unclaimed={len(deliverable_notifications(feed))}"
    )
    for provider in providers:
        windows = ",".join(
            f"{window.get('label')}={percentage(window.get('used_percent'))}"
            for window in (provider.get("windows") or [])
        ) or "none"
        coverage = provider.get("coverage_note") or "complete"
        label = provider.get("label") or provider.get("id")
        print(
            f"quota={label} status={provider.get('status')} "
            f"windows={windows} coverage={coverage}"
        )


if __name__ == "__main__":
    if "--check" in sys.argv:
        raise SystemExit(0)
    if "--smoke" in sys.argv:
        try:
            run_smoke()
        except (OSError, ValueError, URLError) as exc:
            print(f"Token Meter tray smoke failed: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        raise SystemExit(0)
    if not GTK_AVAILABLE:
        print(gtk_requirements_message(), file=sys.stderr)
        raise SystemExit(1)
    sweep_stale_launchers()
    TokenMeterTray()
    Gtk.main()
