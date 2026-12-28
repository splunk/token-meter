"""Session context window, latest and peak for the detail state."""


def state_context(source, executions):
    """Return (window, latest, peak) for one recomputed session.

    A runtime that knows its main thread (Claude) supplies ``_context_main_thread``: Claude
    Code's meter follows that thread, and subagent turns keep their own windows. Otherwise
    the window is the largest one seen and latest/peak come from the executions.
    """

    main = source.get("_context_main_thread")
    if main is not None:
        return main["window"], main["latest"], main["peak"]
    window = (source.get("context_window") or
              max((e.get("context_window") or 0 for e in executions), default=0) or None)
    peak = max(
        int(source.get("context_latest") or 0),
        max((e.get("context_tokens") or (e.get("tokens") or {}).get("input") or 0
             for e in executions), default=0),
    )
    latest = int(source.get("context_latest") or
                 (executions[-1].get("context_tokens") or 0 if executions else 0))
    return window, latest, peak
