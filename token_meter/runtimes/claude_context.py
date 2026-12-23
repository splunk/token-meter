"""Main-thread context, as Claude Code's context meter reports it.

Claude Code shows input + cache-read + cache-write tokens of the latest main-loop request
over that model's window. Subagents run in their own context, so their requests never set it.
"""

from pathlib import Path

from token_meter.runtimes.claude_window import claude_code_window

CONTEXT_USAGE_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def is_subagent_owner(path):
    return bool(path) and Path(str(path)).parent.name == "subagents"


def main_thread_context(owned_messages, normalize_usage, client=None):
    """Return latest, peak, window and samples over main-thread requests only.

    The window follows the latest run of one model and one requested model (a `/model`
    switch starts a new run), so an earlier `[1m]` request or a larger earlier context
    never widens the current model's window.
    """

    latest = peak = run_peak = 0
    model = run = None
    samples = []
    for message in owned_messages:
        if message.get("side") or is_subagent_owner(message.get("_owner_path")):
            continue
        usage = normalize_usage(message.get("usage"))
        if not usage:
            continue
        latest = sum(int(usage.get(field) or 0) for field in CONTEXT_USAGE_FIELDS)
        peak = max(peak, latest)
        model = message.get("model")
        if (model, message.get("one_m")) != run:
            run, run_peak = (model, message.get("one_m")), 0
        run_peak = max(run_peak, latest)
        samples.append(latest)
    window = claude_code_window(model, client, bool(run and run[1]), run_peak)
    return {"latest": latest, "peak": peak, "window": window, "samples": samples}
