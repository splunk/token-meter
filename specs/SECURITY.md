# Security Policy

The canonical component and privacy-boundary map is
[ARCHITECTURE.md](ARCHITECTURE.md#privacy-and-security-invariants).

## Supported Versions

Token Meter is a small local tool. Security fixes should target the current
`main` branch unless the project later publishes versioned releases.

## Reporting A Vulnerability

Please report security issues privately to the project maintainers rather than
opening a public issue with exploit details.

When reporting, include:

- The affected commit or release.
- Your operating system and Python version.
- Steps to reproduce.
- Any relevant error messages.

Do not attach Claude Code, Codex, or Cursor session data unless you have reviewed
and redacted it. Local transcripts, Cursor's shared state database, and request
logs may contain prompts, responses, project paths, tool outputs, and other
sensitive information.

## Security Model

Token Meter is intended to run on your own machine and bind to `127.0.0.1`.
It should not expose the dashboard to public networks. The project should not
send logs, prompts, responses, project paths, token counts, or costs to external
services.

Loopback is a host boundary, not a user boundary: every local account can reach
`127.0.0.1:8722`. Dashboard and native data routes, and owner-only management
operations, require the owner's API token from `~/.token-meter/api-token` (mode `0600`,
which other accounts cannot read). Native clients send it as
`Authorization: Bearer`. The menu bar, the trays, and `scripts/open-dashboard`
sign the browser in by opening `/auth#t=<token>`. That page trades the token
once for an HttpOnly, `SameSite=Strict` session cookie derived from it, so
rotating the token signs every browser out. Only data-free routes are public: a
readiness-only `/health`, static dashboard assets, `/auth`, and a locked page
shown instead of the dashboard. The per-process action token appears only in
authenticated responses and is required, together with the owner's session, for
dashboard writes. Clients send the token only to a listener on port 8722 that
runs under the same account: `lsof` filtered by UID on macOS, `/proc/net` on
Linux, and the listener process's owner SID on Windows. That way another account
that takes the port while Token Meter is stopped receives nothing. The menu bar
and the Windows tray remember the verified server PID and check it again after it
exits or once a minute. Notification click links never carry the token.

Residual risks:
- Browsers do not separate cookies by port. Following any link to a page that
  another account serves on a different `127.0.0.1` port, in the same browser,
  can expose the session cookie, which lasts until the token is rotated.
- There is a short window between a client's owner check and its connection. If
  the server exits and another account binds the port in that moment, one request
  can reach the wrong listener.
- On Linux, the sign-in redirect page sits in a private folder directly in the
  home folder for up to two minutes, because snap and Flatpak browsers cannot read
  `/tmp` or hidden folders.

Work insights are opt-in. When enabled, typed user-turn text and the last 600
characters of the preceding assistant reply are held only in a bounded
in-memory queue and sent only to a loopback Ollama endpoint (`127.0.0.1` or
`::1`; `localhost` is stored as `127.0.0.1`; plain HTTP; redirects refused).
Before every model request, Token Meter also confirms that the process
listening on the configured Ollama port runs under the user's own account
(`lsof` filtered by UID and matched by address family on macOS, `/proc/net` on
Linux) and refuses the endpoint otherwise, so another account cannot receive
request text by listening on a loopback port. A probe that cannot decide also
refuses. Residual risks:
- The check runs just before each request but on a separate connection, so an
  Ollama exit followed by another account binding the port within milliseconds
  is not covered.
- On macOS, lsof cannot see other accounts' sockets. If the user's Ollama
  listens on a wildcard address, another account's more specific bind on the
  same port would not be detected. Ollama models that report a remote host or a cloud tag are refused; the local model entry is re-checked before every model request. A user who re-points the model name while a request is already in flight, or forwards the loopback port elsewhere, is outside this guarantee. The label
ledger stores salted keys, enum labels, confidences, and reason codes; it never
stores text. "Delete all labels" removes the ledger and rotates its salt.

The Git page is a local-only Git reader. It inspects bounded remote-tracking reflogs
for successful-push markers and never fetches, pulls, pushes, updates refs, or
contacts a remote. Its SQLite ledger stores salted repository/object keys,
timestamped clear baselines, numeric text-line totals, coverage state, and enum
commit work-type labels only. With Work insights on, a commit's subject and first
body line, with counts of the kinds of files and lines it changed (never paths or names), are
read into the Work insights in-memory queue and sent only to the loopback model; they
are never stored.
Public project suffixes use the same per-machine salt. It must not
persist or project paths, remote/ref names, identities, messages, filenames,
diff content, raw object IDs, subprocess output, or exceptions.
Runtime-specific provider resources are not automatically safe public model
identifiers. For example, a Pi application-profile reference can contain
account-bearing segments. Such a value must never be projected verbatim or used
to infer a priced foundation model; it is replaced with a non-account generic
label before dashboard, native, or MCP projection.
Antigravity transcripts mix message content with structural rows. Token Meter
reads prompt text only to find the model-selection setting and to count
characters for token estimates, and never projects it. A session's project
comes only from Antigravity's own workspace metadata: subagent workspace URIs
and `conversation_summaries.db`. Token Meter opens that database read-only, and
a SQLite authorizer allows reading only its `conversation_id`,
`workspace_uris`, and `last_modified_time` columns, so conversation titles,
previews, and summaries cannot be read. It never infers a project from prompt text or tool-call arguments.
A subagent's type and name come from Antigravity's subagent descriptors and
`invoke_subagent` calls, and are projected only when they are a short
lowercase identifier or two to three capitalized words; prose and
credential-shaped values are dropped. A model name taken from a model-selection
setting is kept only when it has the shape of a released model name.
Antigravity session storage is read-only: the dashboard offers no delete
action, and the server rejects delete requests for these sessions.
Grok session files contain prompts, responses, and tool payloads. The Grok
adapter does not project that text. It reads session metadata, payload-free
tool names, and numeric fields on `shell.turn.inference_done` rows in the
local inference log. Grok session storage is read-only.

Freehand journals mix usage rows with prompt, reply, reasoning, and tool text.
Token Meter keeps only allowlisted numeric fields, timestamps, tool names,
exit status, and result sizes from `model_call`, `tool_call`, `tool_result`,
and `user` rows, and reads only the `id`, `title`, `project`, and `cwd` keys of
`session.json` and the `provider`, `model`, and `context_window` keys of
`config.json`. Each bash command is examined in memory only to recognize a
`freehand mcp call <server> <tool>` MCP call and `<skill>/SKILL.md` skill
loads; only the validated server, tool, and skill names are kept. Configured
capabilities come from skill folder names and the keys of `mcp_servers` in
Freehand's `config.json`; server definitions are never read. Freehand session
storage is read-only.

The menu-bar quota view is a bounded exception to otherwise local processing.
It makes read-only account-usage requests to the provider matching the local
credential: Codex through its local app-server or signed-in usage API, Claude
through Anthropic's OAuth usage endpoint for first-party OAuth accounts, and
Cursor through its account usage summary. It must never send a provider token
to a different provider, persist copied credentials, expose credentials or raw
response bodies through localhost, or include them in logs and errors. Provider
requests use fixed HTTPS endpoints, hard timeouts, bounded response sizes, and
sanitized failures. Third-party Claude auth must fail closed as unavailable.

The optional `tokenmeter` MCP server is local and uses stdio; it does not open
another listening port. Its evidence tools return bounded derived evidence. It
must never return prompts, messages, reasoning text, tool arguments, tool
results, credentials, environment variables, unrelated configuration values, or log
paths. `check` detail is limited to the caller's matched current runtime and
project. Query tools may return opaque session IDs and content-free historical
evidence, but never session titles, project names, source paths, or native
provider payloads. Capability names are returned only when capability review is
explicitly requested.

The `sessions`, `trace`, `stats`, and `schema` tools use strict input schemas,
positive output allowlists, and fixed limits. Session IDs identify only an
already discovered local source. Pagination cursors contain hashed query and
revision bindings, not paths or trace content; a changed revision invalidates
the cursor. Serialized query pages are capped at 65,536 bytes. The
`native_structure` view is not raw trace content: it admits only fixed native
type/subtype enums plus bounded numeric, status, model, and tool fields. Raw
prompts, responses, tool payloads, account data, and trace paths are not
available through MCP.

When an MCP tool is called, the bounded derived result is handed to the
connected Codex or Claude client. That client may send the result to its model
provider under the client's own terms and configuration. “Local analysis” means
Token Meter does not upload trace content or derived analytics; it does not mean
data returned to an explicitly connected AI client necessarily remains on the
machine. The separate quota requests above contain authentication and ordinary
provider usage-request metadata, but no local transcript content.

Dashboard connection actions are protected by the existing local-origin action
token and fixed subprocess argument vectors. They may add or remove only the
exact user-level MCP entry named `tokenmeter`, must refuse a conflicting entry,
and must verify the persisted state before reporting success. The MCP tools
themselves cannot change configuration, budgets, sessions, or Token Meter state,
except for the narrowly scoped `set_session_budget` and
`set_default_session_budget` tools. Those setters require `confirm: true`,
accept only a validated USD cap, can compare against an expected current cap,
and write only the atomically persisted session-cap/default-cap settings. They
cannot alter monthly allocations, pricing, connections, traces, or sessions.

Dashboard session deletion uses the same owner session and local-origin action token and accepts
only a canonical ID from the currently discovered session inventory. It moves
the exact discovered `.jsonl` file to the system Trash with collision-safe naming;
it does not delete provider metadata, project files, configuration, Cursor's
shared `state.vscdb` database/WAL, or Cursor request logs. The UI
requires an explicit confirmation and warns when the target appears to be the
live session.

Cursor enrichment is strictly read-only. Token Meter opens `state.vscdb` with
SQLite `mode=ro` and `query_only`, retains WAL visibility for a live Cursor
process, uses a short busy timeout, and falls back to the per-session transcript
if the shared database is missing, locked, corrupt, or has an unsupported
schema. Request-trace parsing accepts only a bounded allowlist of completed span
names and derives timing fields; it does not expose raw request-log contents.

### Opt-in local API clients

API v1 is disabled by default. The user must enable `api_v1.enabled` and configure
a dedicated read-only `api_v1.token`, separate from the owner token. This token
authorizes API reads only; it cannot authorize management writes or obtain a
dashboard session. The API uses only the dashboard's existing loopback listener
and port.

API responses use bounded, content-free field allowlists. They exclude prompts,
assistant responses, reasoning, tool arguments/results, credentials and source
filesystem paths. The `local_labels` profile requires explicit user consent
through `api_v1.labels.allow_local_labels` (false by default), plus an explicit
`profile=local_labels` request.

The API is pull-only: Token Meter returns data to authenticated local clients
and sends no telemetry or API data to external services itself. Any onward
transmission is the client's responsibility and must be governed by its own
configuration and user consent. See the [API v1 reference](API-V1.md) for the
access and data contracts.
