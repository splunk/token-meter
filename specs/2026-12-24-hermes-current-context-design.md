# Hermes Current-Session Context

## Status

Approved on 2026-12-24. This is the design record for showing live Hermes
session tokens and context quota on Sessions, Current sessions.

## Problem

Token Meter already reads Hermes session token aggregates. Current sessions
still treats Hermes context as unavailable, so a live session cannot show
quota used. Hermes stores the last request's prompt tokens and the model
context window in `sessions.model_config`. That evidence is numeric and
session-scoped. Message tables stay unread.

The adapter uses whatever window and prompt-token values Hermes recorded.
It does not assume a model name, provider, port, or local runtime.

## Decisions

1. One Current sessions card per Hermes session with activity in the last
   30 minutes, same as the other apps.
2. Session tokens stay the Hermes aggregate: input, output, and cache.
3. Quota is last-request `prompt_tokens` against recorded `context_length`
   from `model_config`. Local and cloud windows both count.
4. Extract only those two numeric fields. Do not retain or project
   fingerprints, base URLs, prompts, or API keys.
5. If the window or used tokens are missing, keep recorded session tokens
   and mark quota unavailable. Never publish that as 0%.
6. Session detail uses the same context evidence so the opened session
   matches the card.
7. Runtime slot APIs are out of scope. They are not tied to a Hermes session.

## Out of scope

- Per-process rows for desktop, gateway, or ACP
- Menu bar changes
- A new top-level page
- Treating unfinished idle sessions as live after 30 minutes
- Reading `messages` or other content tables

## Done when

- A Hermes session with recorded window and prompt tokens shows that quota
- A session with no window shows quota unavailable
- Tests cover the context read, missing evidence, privacy, and the
  existing 30-minute current rule
- The same behavior works from any Hermes home that Token Meter already
  discovers through `HERMES_STATE_DB`, `HERMES_HOME`, or the default path
