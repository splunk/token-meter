"""Dashboard-requested server restart through the host service manager."""

import os
import sys
import threading

# Non-zero so a systemd unit with Restart=on-failure relaunches the server too;
# launchd KeepAlive relaunches on any exit.
EXIT_STATUS = 75
DELAY_S = 0.4
_lock = threading.Lock()
_requested = False


def supported(platform_services):
    """True only when a service manager will start the server again after it exits."""
    try:
        return bool(platform_services.server_restart_supported())
    except Exception:
        return False


def request(platform_services, exit_process=None, timer=None):
    """Exit after the response is sent so the service manager relaunches the server.

    Refused when nothing would start the server again, which would leave the
    dashboard and menu bar with no server at all.
    """
    global _requested
    if not supported(platform_services):
        return {"ok": False, "error": "This Token Meter server was not started by its "
                "background service, so it cannot restart itself. Run the installer again."}
    with _lock:
        if _requested:
            return {"ok": True, "restarting": True}
        _requested = True
    print("server restart requested from the dashboard", file=sys.stderr, flush=True)
    worker = (timer or threading.Timer)(DELAY_S, exit_process or os._exit, args=(EXIT_STATUS,))
    worker.daemon = True
    worker.start()
    return {"ok": True, "restarting": True}
