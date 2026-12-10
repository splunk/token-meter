# Local API for Clients

See [API v1 reference](API-V1.md) for analytics endpoints, typed records, joins, snapshot metadata, and synchronization. This page also documents compatibility budget and discount writes.

Token Meter exposes a versioned HTTP API on the dashboard’s existing loopback
listener. Local clients can read usage, session summaries, model and capability
use, Git delivery, Work insights, goals, and pricing to build custom dashboards,
extend UI workflows, integrate local applications, or analyze the available data.
Clients can also manage discounts and monthly budgets through the documented
write operations.

The new analytics routes accept only read requests. They reuse dashboard
summaries and bounded session projections. Responses omit prompts, replies,
reasoning text, raw provider IDs, filesystem paths, credentials, tool arguments,
and tool results.

## Connection, configuration and authentication

API v1 is off by default. Configure `api_v1.enabled`, a dedicated `api_v1.token`,
and `api_v1.labels.allow_local_labels` in Token Meter's settings. See
[API v1 configuration](API-V1.md#configuration-and-authentication) for the exact
block, private file permissions, validation and migration behavior.

The listener remains `http://127.0.0.1:8722`; Host must match it and Origin, when
present, must be loopback. This applies to every Token Meter route and blocks DNS
rebinding; a port-forward or custom `TOKEN_METER_URL` with a different Host is
refused. API GETs require the configured dedicated Bearer token.
It is read-only and cannot authenticate the dashboard or authorize management
writes. `~/.token-meter/api-token` remains the separate dashboard/native owner
credential. Neither token appears in API responses or errors.

`GET /api/v1/settings` reports effective non-secret API settings and limits.
Owner-only `GET`/`POST /settings/api-v1` can inspect/update configuration even while
the API is off; writes require owner credentials and the dashboard action token.
All `/api/v1/*` routes are unavailable with 404 while disabled. No feed worker or
database is started until configured opt-in. Settings changes take effect through
existing application lifecycle events and request checks, without a new poller.

The dashboard uses `/settings/api-cost-discounts`, `/settings/api-budgets` and
`/settings/api-token/rotate` owner aliases independently of API enablement.
Compatibility API management POSTs below keep their owner authorization when
enabled; the dedicated read credential cannot perform them. Optional
`X-Token-Meter-Client` identifies an owner management caller in discount metadata.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/cost-discounts` | Discounts, revision, active-now summary, Claude app channels, allowed values, invalid stored rules |
| `POST` | `/api/v1/cost-discounts` | Atomic batch of discount operations |
| `GET` | `/api/v1/cost-discounts/resolve` | Which discount applies to a price list and channel at a time |
| `GET` | `/api/v1/budgets` | Monthly budgets, revision, this month's spend |
| `POST` | `/api/v1/budgets` | Partial budget update |
| `POST` | `/api/v1/api-token/rotate` | Replace the API token |
| `GET` | `/health` | Readiness, including `pricing_revision` and `pricing_recalculating` |

## Read usage and session evidence

Request `GET /api/v1/schema` for supported routes, query parameters, profiles,
and limits. Add `/api/v1` before each path below.

| GET path | Evidence |
|---|---|
| `/overview` | Current-session count, total spend and usage, runtime totals, coverage |
| `/sessions` | Paginated discovered session summaries; defaults to all observed sessions. Filter by runtime, client, model, state, or UTC activity time. |
| `/sessions/{session_id}` | One session and context estimates. Use `view=executions`, `tools`, or `subagents` for paginated detail. |
| `/sessions/compare?ids=…` | Compare two to four comma-separated API session IDs. |
| `/sessions/changes?after=…` | Coalesced session upserts and removals. |
| `/usage`, `/models` | Aggregate runtime, model, or model-day evidence, including model workload medians and coverage counters for Efficiency metrics. Use `view=model_days` for daily trends and `view=pace` for matched workload comparisons. |
| `/spend` | Day or month aggregates, or sessions contributing cost between the requested dates. |
| `/capabilities` | Skills, plugin packs with observed member evidence, MCP servers, and tools. Configured, advertised, and observed use are distinct. |
| `/git` | Totals, days, repositories, branches, or model attribution from locally observed pushes. Repository and branch labels require configured permission and `profile=local_labels`; unsafe values are `null`. Repository labels are basenames, not filesystem paths. |
| `/subagents` | Child-run inventory and role, model, or runtime aggregates where adapters report them. Inventory rows include token/cost availability, work time, attempts, retries, tool calls, activity time, and bounded attention codes; `inventory_count` and `inventory_truncated` describe source coverage. |
| `/work` | Summary, model, right-sizing, suggestion, trend, or bounded session evidence from Work insights. |
| `/goals` | Goal measurements and progress. Use `goal` and optional `period_start` to read a trend and check-in. |
| `/pricing` | Effective model price catalog. |
| `/runtime-status` | Discovery and pricing readiness plus cached provider quotas. |

Successful analytics responses include `api_version`, `dataset`, `data_scope`, `as_of`,
`revision`, and `coverage`. Collection routes return a continuation in
`page.next_cursor`. Keep filters and page size identical while paging.
A `409 stale_cursor` means evidence moved and the caller should restart that
collection. Session inventories instead pin their pages for five minutes; an expired scan returns `410 cursor_expired`. Most resources return an ETag. Send it with `If-None-Match` to get
HTTP 304 when the selected data is unchanged. The session change feed uses a
checkpoint instead. Collection pages default to 20 rows and are capped at 100
rows and 60 KiB per response. The schema catalog is capped at 128 KiB; its
`limits` reports both response caps.

`GET /api/v1/schema` is the running server's contract. Its `operations` entries
describe each supported API method and path, authentication, typed query and path
parameters, view-specific parameter applicability, response dataset references,
conditional-read behavior, and request body contracts for budget and discount writes
plus optional bodyless token rotation. Detail paging parameters list the views where
they apply; the summary view does not accept `limit` or `cursor`.
`response_by_view`
lists the datasets selected by a detail view. Each dataset declares its grain,
stable key fields, dimensions, typed non-measure fields, measure names, parent
relationships, and update policy. A dataset can reference a shared `measure_set`;
resolve its names through `measure_sets`, then use `measure_catalog` for each
measure's type, unit, nullability, meaning, and aggregation rule. Do not sum
non-additive medians or rates. `derived_measures.efficiency` describes how to
recreate Output / $, Reasoning ratio, Context load, and Cache hit ratio from
model and model-day numerators, denominators, availability, and coverage. The
`/git` repository and branch views return readable `project` and `branch` labels
when safe; a label that contains a recognized secret, account ID, or resource ID
is `null`. `repository_id` and `branch_id` remain opaque join keys; source
filesystem paths and commit identifiers are not returned. Model views keep an
opaque `model_id` when the display name contains resource or account
information. Subagent model, runtime, and daily views use that opaque ID in
their row keys, so redacted model labels remain distinct and can be joined.
The schema also lists the
allowlisted subagent attention codes. Time filters on session lists use UTC. Spend
and model-day buckets follow the local calendar used by the dashboard.
Optional local labels require both `api_v1.labels.allow_local_labels: true` and
`profile=local_labels`, including Git `project` and `branch` fields. Default
responses omit/alias those labels, and unsafe values remain `null`. Stable opaque
IDs remain available for joins. Configuration permission is a server policy;
clients cannot override it by changing the profile.

Start synchronization by consuming every page of the unfiltered
`GET /api/v1/sessions` snapshot. The last page supplies `checkpoint` once
initial discovery is complete. Take a new full snapshot when a paginated
snapshot becomes stale. Poll `GET /api/v1/sessions/changes?after=<checkpoint>`.
Apply each `upsert` as a replacement of its session summary and each `delete`
as removal from the local inventory. Each change includes its `feed_generation`
and sequence so a client can use their pair as the stable change identity. Save
`next_checkpoint` after applying the whole page. A deleted entry means the source left the observed inventory.
Multiple observed changes can collapse into one upsert. A session is active when
observed activity is within the threshold in `/schema`, typically 90 seconds.
`latest_execution_completed` refers to the runtime’s latest turn or task marker.
A resumable session may have no terminal timestamp. `503` indicates
temporary unavailability during discovery or source read failures.
`500 internal_error` returns a generic message when an unexpected API source
failure occurs; exception details are omitted.

The feed persists opaque IDs and sequence metadata under Token Meter’s user
state directory, normally `~/.token-meter/session-api-state.sqlite3`. A restart
or reboot reconciles the sources that remain discoverable. If the checkpoint
falls beyond the retained window (30 days or 10,000 latest change markers),
or the feed state was reset, `410 cursor_expired` tells the caller to replace
its local inventory from a fresh full snapshot. Expired history and edits that
left no discoverable evidence during downtime cannot be recovered. The feed's
persisted secret also derives opaque session, model, repository, branch, and
capability IDs. If the state store is reset or replaced after corruption, those
IDs and the feed generation can change; rebuild affected snapshots and joins
instead of joining records across feed generations.

## Discounts

### Rule object

| Field | Type | Rules |
|---|---|---|
| `id` | string | Server-assigned (`d_…`); read-only |
| `external_id` | string, optional | Caller's stable key, ≤64 `[A-Za-z0-9._:-]`, unique; use a tool prefix such as `sync:` |
| `price_list` | enum | `anthropic`, `openai`, `cursor`, `kiro`, `opencode` |
| `channel` | enum | `direct`, `bedrock`, `vertex`, `azure`, `any`. Must be `any` for `cursor`, `kiro`, `opencode` |
| `percent` | number | `0 < percent < 100`, two decimals |
| `start`, `end` | ISO-8601 with an offset or `Z`, Unix seconds, or `null` | `null` = open; the start is included and the end is not; `start < end`; times without an offset are rejected |
| `label` | string, optional | ≤60 printable characters |
| `source`, `set_by`, `updated_at` | — | Server-set |

Ranges for the same (`price_list`, `channel`) may not overlap; touching ranges
are allowed. Limits: 64 rules per (price list, channel), 256 in total.

### Operations

`POST /api/v1/cost-discounts` with `{"expected_revision"?: "r_…", "ops": [...]}`,
at most 64 ops, all applied or none:

| Op | Body | Effect |
|---|---|---|
| `upsert` | `{"op":"upsert","rule":{…}}` | Match by `id` or `external_id` and replace it, or create a new rule when only `external_id` is given. An unknown `id` is rejected |
| `delete` | `{"op":"delete","id":"…"}` or `"external_id"` | Remove; a missing rule is a no-op |
| `replace_scope` | `{"op":"replace_scope","price_list":"…","channel":"…","rules":[…]}` | Make the caller own that one schedule. Other price lists and channels are untouched; every rule in that one scope that is not listed is removed, including ones added on the Spend page |
| `set_runtime_channels` | `{"op":"set_runtime_channels","claude_code":"auto"|"direct"|"bedrock"|"vertex","claude_desktop":…}` | Override Claude app billing detection |

Response: `{"ok":true,"changed":bool,"revision":"r_…","rules":[…],"recalculation":"scheduled"|"complete","pricing_revision":"p_…"}`.
An unchanged write returns `changed:false` and does no work. A changed write
reprices history in the background. The previous figures keep serving until
`/health` reports the returned `pricing_revision`.

`GET /api/v1/cost-discounts/resolve?price_list=anthropic&channel=bedrock&at=2026-11-01T12:00:00Z`
returns `{ok, price_list, channel, at, percent, rule_id}`, with `percent` and
`rule_id` `null` when nothing applies.

## Budgets

`GET /api/v1/budgets` returns:

```json
{"ok": true, "revision": "b_…",
 "budgets": {"currency": "USD", "allocations": {"claude": 300, "codex": 200, "cursor": 0,
             "opencode": 0, "kiro": 0, "pi": 0, "hermes": 0},
             "monthly_total": 500, "thresholds": [80, 90, 100],
             "native_notifications": true, "default_session_budget": 10},
 "runtimes": ["claude", "codex", "cursor", "opencode", "kiro", "pi", "hermes"],
 "limits": {"max_monthly_budget": …, "min_session_budget": …},
 "month": {"month": "2026-10", "spent": 212.4, "list_spent": 351.9, "coverage_partial": false}}
```

`month` is `null` until the first cross-session build exists. `spent` is the
discounted figure budgets are measured against; `list_spent` is the same
spending at list price.

`POST /api/v1/budgets` takes `{"expected_revision"?, "allocations"?, "thresholds"?, "native_notifications"?, "default_session_budget"?}`.
`allocations` is merged per runtime, so runtimes you leave out keep their value.
Unknown fields or runtimes are rejected. Per-session budgets set in the dashboard
are never read or changed through this API. The response is
`{"ok":true,"changed":bool,"revision":"b_…","budgets":{…}}`.

## Dashboard goal endpoints

The dashboard also uses unversioned `/goals` routes, separate from the tool API
above. Their mutations require the owner (bearer token or browser session), the current
`X-Token-Meter-Action` token, and the existing local-host/origin checks; the bearer
token does not replace that dashboard action token.

`GET /goals?preview=1&metric=…&period=…` includes the historical baseline,
allowed target options, and a `suggested_range` (`low`, `high`) when valid
improvement presets form a band. `GET /goals?goal=<id>&period_start=YYYY-MM-DD`
selects an anchored occurrence. Its response includes `trend_grain` (`day` or
`hour`), bounded chart points, and the selected occurrence's `reflection`.
Hourly points include `at`, local `label`/`through` offsets, `partial`, and
nullable `value`. Missing evidence carries a bounded explanatory `reason`.

`POST /goals` supports a check-in action:

```json
{"operation":"reflect","id":"<goal-id>","period_start":"YYYY-MM-DD","definition":"<hash-from-detail>","reflection":{"changes":["context"],"outcome":"useful","next_step":"keep"}}
```

`changes` allows `model`, `reasoning`, `context`, or `none` (alone); `outcome`
allows `useful`, `not_useful`, `unsure`; `next_step` allows `keep`, `adjust`,
`end`. The latter is an intention, not a goal mutation. The server rejects open
periods, dates outside the saved schedule, and stale definition hashes. At most
six structured check-ins are retained per goal. Repeating an identical action
does not rewrite settings. Check-ins do not appear in general goal lists,
native summaries, `/state`, or MCP. See [Goals](GOALS.md).

## Errors

| Status | When |
|---|---|
| 400 | Invalid JSON, unknown field, or a validation error (`error` is a plain-English message) |
| 401 | Missing or wrong token |
| 403 | Host not allowed, or non-loopback Origin |
| 409 | `expected_revision` is stale; the body includes the current `revision` |
| 413 | Body over 8,192 bytes |
| 415 | Content type is not JSON |

Error bodies never include local paths or exception text.

## Example

```bash
TOKEN=$(cat ~/.token-meter/api-token)
curl -fsS -X POST http://127.0.0.1:8722/api/v1/cost-discounts \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "X-Token-Meter-Client: contract-sync" \
  -d '{"ops":[{"op":"replace_scope","price_list":"openai","channel":"any",
       "rules":[{"external_id":"sync:openai-ea","percent":62,"start":null,"end":null,
                 "label":"Enterprise agreement"}]}]}'
```

## Integration guidance

- Read the token file on every run, and never copy it elsewhere.
- Send `X-Token-Meter-Client` so people can see where a discount came from.
- Use `replace_scope` only for a scope the tool owns, with prefixed `external_id`s.
  Other price lists and channels are untouched, but `replace_scope` removes every
  rule in its one scope, including ones a person added on the Spend page. Use
  `upsert` and `delete` to change single rules in a shared scope.
- Unknown fields, at the top level or in an operation, are rejected with 400
  `Unknown field: <name>`. Rule dates must fall between 1970 and 2100.
- A file written by a newer Token Meter (`version` above 1) is read but never
  rewritten; writes return 409 `Discounts were saved by a newer Token Meter.` Any
  other unsupported shape (a non-object value, non-list `rules`, or a version that
  is not the integer 1) returns 409 `Discounts in settings.json can't be changed by
  this version.`
- Send `expected_revision` from a fresh `GET`. On 409, re-read and retry once.
- Treat connection refused as "Token Meter not running" and retry later.
