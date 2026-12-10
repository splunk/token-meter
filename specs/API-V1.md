# Token Meter API v1

Token Meter serves this API on the same loopback listener as its dashboard:

```text
http://127.0.0.1:8722/api/v1
```

The API is a general local interface for applications, custom dashboards, UI
extensions, and analysis tools. Clients can request individual views on demand
or synchronize state using snapshots and changes. An API client is the
application making these requests; response fields named `client` identify the
source agent application.

The analytics API reads existing cached summaries, local ledgers, and bounded
session projections. Responses exclude prompts, replies, reasoning text, raw
provider session IDs, filesystem paths, credentials, tool arguments, or results.
Optional local labels, including repository and branch names, require the configured label permission and explicit request profile.

Use `GET /api/v1/schema` as the running server's machine-readable contract. This
reference explains its semantics and how the records fit together. Existing
budget, discount, and token-management operations retain their compatibility
shapes; their request/response details are in [Local API for Clients](LOCAL-API.md).

## Configuration and authentication

API v1 is disabled by default. Add an `api_v1` block to the existing
`~/.token-meter/settings.json` (or `TOKEN_METER_SETTINGS` override):

```json
{
  "api_v1": {
    "enabled": false,
    "token": "",
    "labels": {"allow_local_labels": false}
  }
}
```

To enable it, set `enabled` to true and supply a separately generated random token
of 32–128 URL-safe characters (`A-Z`, `a-z`, `0-9`, `_`, `-`). Do not reuse the
owner token from `~/.token-meter/api-token`. On POSIX systems, configuration
containing a token must have mode `0600`; insecure file permissions leave the API
disabled. Missing, malformed or invalid configuration also disables the API without
interrupting the dashboard. Existing settings do not auto-enable the API on upgrade.

Send the dedicated `api_v1.token` in `Authorization: Bearer <token>` for API GETs.
It grants read access and cannot authenticate dashboard/native clients, change
settings, rotate the owner token or perform management writes. The owner token and
browser session remain separate. Token edits take effect on subsequent requests;
there is no fallback to the owner token. Tokens are never returned by the API.

All `/api/v1/*` routes return 404 while disabled. The feed worker and database are
inactive in that state. Enabling starts one consumer of existing dashboard
publications, not an independent trace poller. Disabling stops it and closes the
store while preserving durable identity for later use. Activity not retained by
the sources while disabled cannot be recovered. Existing in-memory scans expire.

Host must match the loopback listener (`127.0.0.1:8722` or `localhost:8722` at the
default port). If Origin is supplied, it must be loopback. Browser clients must
also satisfy the browser's same-origin rules.

`GET /settings/api-v1` returns non-secret settings to the authenticated owner.
`POST /settings/api-v1` accepts partial configuration updates with the owner's
credentials and dashboard action token; omitting `token` preserves it. Validation
rejects unknown fields, repeated unchanged saves do not rewrite the file, and
atomic writes containing a token create their temporary file privately as well.
The ordinary settings watcher applies hand edits; no new polling service is added.

`GET /api/v1/settings` lets an authenticated API client discover effective state,
`token_configured`, read scope, label permissions/profiles, fixed paging/snapshot/
retention bounds and the recommended client polling interval. It never exposes
configuration paths, the token, or a token fingerprint.

Dashboard management uses owner-only `/settings/api-cost-discounts`,
`/settings/api-budgets` and `/settings/api-token/rotate` aliases and works with API
v1 disabled. Compatibility `/api/v1` management URLs retain their payload shapes
when enabled: GETs require the dedicated read token; POSTs still require owner
credentials. The read token never authorizes those POSTs.

## Discover the contract

`GET /schema` describes:

- `operations`: methods, paths, accepted query/path parameters, defaults, enums,
  parameter applicability, response datasets, and conditional-read behavior.
- `datasets`: row grain, stable key fields, typed fields/dimensions, parents,
  update and temporal semantics, and measure references.
- `types` and `field_sets`: shared nested-object and field descriptors.
- `measure_catalog` and `measure_sets`: value types, units, nullability, meanings,
  and aggregation rules.
- `response_envelope`, `errors`, `limits`, profiles, time semantics, and polling
  guidance.

These are catalog descriptors, including `nullable` and `required_fields`.
Resolve shared field/measure references before interpreting a dataset. The
catalog version for a dataset is separate from the URL major version. Clients
should tolerate additional optional fields and reject unsupported breaking
contract versions explicitly.

Optional and nullable are independent: an optional member may be absent; a
nullable member may be present with a null value. Clients ignore unfamiliar
response members at every nesting level. An existing field's type, identity and
meaning remain stable within v1. Request parameters and request bodies retain
their published restrictions on unknown members.

Closed response descriptors describe what the current producer may emit.
For example, `additionalProperties: false` means emitted members must be
declared in the current catalog. A client using a saved descriptor validates its
understood projection or obtains the current catalog; it must not reject a newer
response solely because it contains newly declared optional members.

## Endpoints and selections

All paths below are relative to `/api/v1`. Query parameters are optional unless
marked required. Unknown, repeated, empty, oversized, or invalid parameters return
`400`. Project filtering is not supported.

| GET path | Views and useful parameters | Records or context |
|---|---|---|
| `/schema` | None | Operation and dataset catalog |
| `/settings` | None | Effective API state, label policy, read scope and fixed limits; no token value |
| `/overview` | None | Current-session count, usage/spend totals, runtime totals, coverage |
| `/sessions` | `runtime`, `client`, `model`, `state`, `start`, `end`, `profile`, `limit`, `cursor` | All discovered session summaries by default; state can be `active` or `inactive_unknown` |
| `/sessions/{session_id}` | `view=summary` (default), `executions`, `tools`, `subagents`; `profile`; detail collections support `limit`, `cursor` | One session plus selected detail; summary rejects paging parameters |
| `/sessions/compare` | Required `ids`, two to four distinct comma-separated API session IDs | Content-free session comparison |
| `/sessions/changes` | Required `after`; optional `limit` | Coalesced upserts/deletions and next checkpoint; no generic cursor |
| `/usage` | `view=runtimes` (default), `models`, `model_days`, `days`, `months`, `pace`; `group_by`, `model`, `runtime`, `start`, `end`, `window`, paging as applicable | Aggregate runtime/model/day/month evidence and matched workload comparisons |
| `/models` | `view=models` (default), `model_days`, `pace`; `model`, `runtime`, `start`, `end`, `window`, paging as applicable | Model usage scoped by runtime and reasoning effort |
| `/spend` | `view=days` (default), `months`, `sessions`; `start`, `end`, `profile`, paging | Spend buckets or contributing sessions; sessions requires both date bounds |
| `/capabilities` | `type=all` (default), `tool`, `mcp`, `skill`, `plugin`; `runtime`, paging | Inventory/configuration and observed use; plugin membership references |
| `/git` | `profile`, `range`, `view=summary` (default), `days`, `repositories`, `branches`, `models`; paging | Locally observed push statistics and estimated model attribution |
| `/work` | `period`, `runtime`, `view`, `profile`, view-specific drilldown filters, paging as applicable | Work Insights analytics and classified-session drilldowns |
| `/work/status` | `profile` | Allowlisted classifier settings and operational/setup state |
| `/subagents` | `view=roles` (default), `runtimes`, `models`, `model_runtimes`, `depths`, `kinds`, `inventory`, `role_days`, `model_days`; `runtime`, `profile`, paging | Child-run inventory and aggregates |
| `/goals` | `goal`, optional `period_start` with `goal`, paging | Goal state, selected trend and structured check-in context |
| `/pricing` | Paging | Effective model-price catalog |
| `/runtime-status` | None | Readiness, pricing state, discovery coverage, cached quotas |

`/changes` is a deprecated alias for `/sessions/changes`.

`group_by` is an alternative to `view` on `/usage`; do not supply both. Supported
values are `runtime`, `model`, `day`, and `day,model`. Day bounds apply to the day
and model-day views. Pace comparisons accept their published `window` choices,
not arbitrary model/runtime/date filters. See the operation catalog for exact
view-specific applicability.

Git ranges are `today`, `yesterday`, `7` (default), `30`, `90`, `month`,
`last_month`, and `all`. `all` means the available bounded local history, not an
unlimited event archive.

Work periods are `1d`, `7d`, `30d`, `90d`, `month`, `3`, `6` (default), `12`,
and `0`; numeric values are months and `0` selects available bounded history.

## Analytics response context

Analytics responses retain their existing resource-specific row containers, such
as `sessions`, `rows`, `items`, `models`, `branches`, or nested Work objects.
The added metadata identifies how to interpret those records; it does not require
a client to treat every array as the same dataset.

| Field | Meaning |
|---|---|
| `api_version` | Response API version; the major URL remains `/api/v1` |
| `dataset`, `data_scope` | Existing resource/compatibility identifiers |
| `dataset_id` | Precise dataset catalog identifier for the selected row collection, such as `usage:model_days` |
| `dataset_version` | Version of that dataset's record contract |
| `id_namespace` | Public identifier namespace derived from the persisted feed generation; changes when local identity state is reset |
| `source_snapshot_id` | Identity of the selected source observation, shared by its collection pages; compare within the dataset/selection/namespace scope |
| `revision` | Response/page content revision used for ETags; not an ordered record version |
| `as_of` | Source publication/build timestamp when known, in RFC 3339 UTC; may be null for unavailable timing |
| `selection` | Effective view/filter/profile parameters, excluding paging position and page size; unsafe labels are null and model/area filters carry opaque IDs |
| `selection_key` | Deterministic opaque identity of the dataset and effective selection, scoped to this identifier namespace |
| `window` | Selected bounds and inclusivity, bucket grain, timezone/calendar, and observed extent where known |
| `collections` | Dataset catalog IDs and JSON Pointer paths for independent row collections, including Work summary/model arrays |
| `update_mode` | `latest_state_upsert`, `replaceable_snapshot`, or `coalesced_upsert_or_delete` |
| `coverage` | Source completeness/truncation, unavailable runtimes, and resource-specific evidence coverage |
| `grain` | Row grain when supplied; distinct from the time-bucket grain in `window` |
| `page` | Continuation and counts for a paged collection |

Clients combining data from multiple Token Meter installations should supply a
stable `deployment_id` for each installation. Request or observation identifiers
and the time the client reads a response are also client-owned context. The API
does not infer these values, organization, employee or team identities, or
cross-installation catalog mappings.

Treat a local entity reference as:

```text
(client-supplied deployment_id, id_namespace, entity_id)
```

Two installations can use the same model or repository while exposing different
local opaque IDs. Do not use a display label or an opaque local ID as an
organization-wide canonical identity. A copied trace observed on two deployments
cannot necessarily be deduplicated as one logical session from this API alone.

Illustrative metadata around model-day rows:

```json
{
  "api_version": "1.0",
  "dataset": "models",
  "dataset_id": "usage:model_days",
  "dataset_version": "1.1",
  "id_namespace": "0123456789abcdef0123456789abcdef",
  "source_snapshot_id": "example-source-snapshot",
  "revision": "example-page-revision",
  "as_of": "2026-12-07T10:00:00.000Z",
  "selection": {"view": "model_days"},
  "selection_key": "example-selection",
  "update_mode": "replaceable_snapshot",
  "rows": [{
    "record_key": "example-row",
    "day": "2026-12-06",
    "runtime": "Codex",
    "model_id": "tm_m_example",
    "model": "gpt-5",
    "reasoning_effort": "high",
    "input_tokens": 1000,
    "output_tokens": 200,
    "cost": 0.01
  }],
  "coverage": {"source_complete": null, "source_truncated": false},
  "page": {"offset": 0, "returned": 1, "total": 1, "truncated": false, "next_cursor": null}
}
```

Example IDs are placeholders. Read actual IDs and window metadata from responses.
`null` source completeness means not established; it does not mean the source was
complete. A source snapshot identifier does not promise an atomic observation
across independently generated API resources.

## Records, keys, and relationships

| Dataset family | Grain and keys | Joins and interpretation |
|---|---|---|
| `sessions:sessions` | One discovered session; `session_id` | Current cumulative summary, runtime/client, model references, timing/usage bases, availability |
| `sessions:executions` | Session execution; deterministic `record_key` from session/index | `session_id` references session; model ID references the same local model identity used by aggregates |
| `sessions:tools` | Session/tool name | Session-level tool observation; tool arguments and results are excluded |
| `sessions:subagents`, `subagents:inventory` | Child run | Parent/root session and model references where source evidence resolves them |
| `usage:models`, `usage:model_days` | Model/runtime/effort, optionally day | Keep runtime and model provider distinct; retain unknown effort as null |
| `usage:days`, `usage:months`, `spend:sessions` | Day, month, or session within requested range | Overlap other usage views; choose the appropriate fact grain |
| `capabilities:items` | Capability identity | Type/runtime and observed/configured/advertised evidence; plugin member IDs reference capability IDs |
| `git:repositories`, `git:branches` | Repository, or repository/branch | Branch rows reference repository IDs; readable names are labels |
| `git:models`, `git:days` | Model/runtime/effort attribution, or day | Attribution and source coverage are separate from measured push volume |
| `work:sessions` | Work record in selected period; stable `record_key` | Session reference can be null; preserve model/area identity, match metrics, tags and classification context |
| Other Work views | Published aggregate cells or time buckets | Grain, denominators, model/runtime and classification estimates remain meaningful together |
| `goals:*`, `pricing:*`, quota datasets | Goal/bucket, price entry, provider window | Refer to dataset-specific keys and effective-time fields |

The diagram shows exposed logical references. Optional references can be null.

```mermaid
flowchart TD
  namespace["Client deployment_id + API id_namespace"]
  sessions["Sessions · session_id"]
  executions["Executions · session_id + index"]
  models["Model usage · model_id + runtime + effort"]
  work["Work records · record_key"]
  capabilities["Capabilities · capability_id"]
  plugins["Plugin membership · member_capability_ids"]
  repositories["Git repositories · repository_id"]
  branches["Git branches · repository_id + branch_id"]
  namespace --> sessions
  namespace --> models
  namespace --> capabilities
  namespace --> repositories
  executions -->|session_id| sessions
  executions -->|model_id| models
  sessions -->|model_ids| models
  work -->|nullable session_id| sessions
  work -->|model_id| models
  plugins -->|member IDs| capabilities
  branches -->|repository_id| repositories
  sessions -.->|detail repository_id| repositories
  sessions -.->|detail branch_id| branches
```

Session detail (`GET /sessions/{session_id}`, any view) includes nullable
`repository_id`, `branch_id`, and `git_context_basis`. The resolver uses the existing
persisted canonical repository mapping and cached Git candidates; it does not run Git.
Inventory and changes alone do not contain these references. `mapped_trace_branch`
is observed session context, not commit authorship. Unmapped context remains null.
Session repository/branch labels alone do not establish a repository foreign key.
Do not join basenames or infer a session/model/capability/Git relationship merely
because separate aggregate rows exist. A session may use several models; assigning
its full spend to every model would duplicate spend.

## Work Insights

`/work` supports these views:

| View | Context |
|---|---|
| `summary` | Area allocation, work economics, outcomes, pushback, human/agent turns, tags and thresholds |
| `models` | Model scorecard, fit, support denominators and pushback |
| `right_sizing` | Complexity/tier/effort cells and flagged estimates |
| `suggestions` | Recommendations and effort changes; estimated savings can overlap |
| `trend` | Allocation buckets |
| `breakdown` | Overall, work-type and model breakdowns |
| `effort_by_model` | Per-model effort cells/verdict context |
| `pushback_trend` | Overall and per-model pushback series |
| `agent_trend` | Overall and per-model human/agent series |
| `rhythm` | Session-start weekday/hour and day-period evidence |
| `sessions` | Sessions matching one drilldown selection, including match cost/request counts and source coverage |

Work session references are emitted only when the available runtime/logical identity
resolves uniquely. Ambiguous physical forks retain distinct Work record keys and
null session references.

The session view supports the operation catalog's `month`, `start_month`, `area`, `area_id`,
`outcome`, `tag`, `work_type`, `complexity`, `tier`, `effort`, `model`, and
`model_runtime` filters, plus runtime and period. Aggregate views do not accept
session-only filters, including `area_id`. Use `area_id` returned by Work rows/settings for an ID-based drilldown. `area` accepts the configured name; do not supply both. Profile display aliases are not filter keys or organization-wide area identifiers.

The versioned Work session view reads all matching source rows before normal
API paging; the dashboard retains its 50-row drilldown default. `source_limit` is
null for the uncapped source adapter. The existing Work history window and evidence
coverage still apply; this is not a persisted request event archive.

`total`, `spend`, `source_limit`, and `truncated` describe the matching source
selection where provided. They are distinct from `page.total`, `page.returned`,
and `page.next_cursor`. A source-truncated drilldown is not a complete matching
Work result, even after every available API page has been read. General session
joins cannot recover Work classifications absent from the source result.

`/work/status` returns allowlisted supported/enabled/paused state, classifier
progress and settings. It does not return action tokens, machine-local classifier
URLs, or raw error messages. Area names/descriptions remain profile-dependent.
A classifier model setting is not proof that every historical label was produced
by that model; use supplied provenance and coverage and retain unknowns.

## Labels and missing evidence

`profile=default` omits or aliases optional local labels. To request readable
labels, the operator must set `api_v1.labels.allow_local_labels` to true and the
client must send `profile=local_labels`. This applies to Git repository/branch
names as well as supported session, spend, subagent and Work views. A disallowed
profile returns 403 before source data is read. Permitted labels are sanitized;
unsafe values are null and source filesystem paths are never exposed. Opaque IDs
remain stable join keys in both profiles. Changing policy clears retained pages
and caches; a client must restart an expired scan.

`null` or missing evidence is not a measured zero. For example, unavailable cost,
unsupported reasoning counts, and absent timing must not become zero spend,
zero reasoning, or instantaneous work. Preserve availability, coverage and basis
fields with the measures they qualify.

Work labels and Git model attribution are estimates. Git model attribution uses
project spend share rather than observed line authorship. Plugin usage is inferred
from member skill activations; adding plugin activations to its member activations
would count the same evidence twice. Work tags can overlap.

Counts and spend can be summed only across disjoint rows at the declared grain
and selection. Do not sum snapshots, day totals together with month totals, rates,
medians, percentiles, or overlapping savings recommendations. Recreate weighted
ratios from published numerators and denominators. The schema describes derived
Efficiency measures such as Output / $, reasoning ratio, context load and cache
hit ratio. Cost may change when pricing/discount evidence is recalculated; retain
pricing revisions and estimated/reported basis where supplied.

## Time and windows

Envelope and session activity timestamps use RFC 3339 UTC. Execution `timestamp`
is Unix seconds, as declared by its field unit. Work `start`/`last` fields retain
source display context and must not be treated as UTC instants. Session `start`/`end` filters use UTC activity
timestamps and include both supplied bounds. Spend/model-day buckets and Work/Git
calendar views follow the Token Meter host's local calendar. A known IANA zone is
reported; an unknown zone remains null. An abbreviation or current UTC offset is
not a historical daylight-saving rule.

`window` distinguishes the selected bounds from the observed extent. Null bounds
mean no exact selected bound was established, not unlimited retained evidence.
Preserve its boundary semantics instead of silently converting inclusive dates
into exclusive timestamps. `as_of` is publication/build time; the time a client
reads a response and the original execution time have different meanings.

A resumable session does not necessarily have an end timestamp.
`latest_execution_completed` describes the latest runtime turn/task marker, not
permanent session closure. Active state is based on recent observed activity and
the threshold published by `/schema` (normally 90 seconds).

## Paging and conditional reads

Collections default to 20 rows, accept at most 100, and are bounded by serialized
response size. A page may therefore contain fewer rows than requested while still
having a continuation. Follow `page.next_cursor` until null, retaining identical
filters, profile and page size. Do not construct or parse cursors.

`page.truncated` means more rows remain in the API collection. Source truncation is
reported separately in coverage/resource fields. Empty complete datasets are valid
snapshots. Failed or incomplete collections must not erase prior complete state.

Session inventory scans retain a bounded public snapshot for five minutes, with
at most four active scans and a 32 MiB encoded-row budget. Concurrent feed changes
do not change the rows in that scan. Expiry, eviction or process restart produces
`410 cursor_expired` for the continuation; restart the scan. A malformed cursor or
changed selection/page size returns `400`.

Other revision-bound collections can return `409 stale_cursor` when their evidence
changes. Discard that partial scan and restart it. Most resources return an ETag;
send it as `If-None-Match` for `304` when the selected response is unchanged.
`/schema` and the session change feed do not use ETags. The source snapshot ID is
separate from the page's ETag/revision.

The ordinary response bound is 60 KiB. The schema is bounded at 128 KiB,
reported by `/schema.limits`; clients should read the running value rather than
infer it from the ordinary page limit. An oversized single record/snapshot returns
`413` rather than silently dropping records.

## Synchronize sessions

1. Read all pages of unfiltered `GET /sessions` with the default profile.
2. After initial discovery is complete, the final page supplies `checkpoint`.
   Apply the complete inventory and save that checkpoint together. A null
   checkpoint means the response cannot establish the synchronization baseline.
3. Poll `GET /sessions/changes?after=<checkpoint>&limit=100`.
4. Apply each `upsert` as replacement of that session summary. Apply each `delete`
   as removal from the observed current inventory.
5. Save `next_checkpoint` only after applying the entire page. If `has_more` is
   true, continue from that checkpoint; otherwise wait for the next poll.

An illustrative change page contains:

```json
{
  "changes": [{
    "feed_generation": "0123456789abcdef0123456789abcdef",
    "sequence": 42,
    "session_id": "tm_s_example",
    "operation": "delete",
    "updated_at": "2026-12-07T10:00:00.000Z"
  }],
  "next_checkpoint": "opaque-checkpoint",
  "has_more": false
}
```

Change keys are scoped by feed generation and sequence. The feed coalesces
observations: multiple updates to one session can become one latest upsert. It is
not a complete execution event log or every intermediate historical state. Delete
means no longer observed locally, not reversal of historical organizational usage.

Normal restart/reboot preserves the durable feed identity/checkpoints and
reconciles discoverable local sources. In-flight memory-only page scans expire.
After retained change markers expire (normally 30 days or 10,000 latest markers),
or identity state is reset/replaced, `410 cursor_expired` requires a fresh full
snapshot. Changed namespace means affected local IDs and joins must be rebuilt;
do not merge them into old identities on the strength of labels alone. Activity
that left no discoverable evidence during downtime cannot be recovered.

For clients following the session change feed, the recommended poll interval is
30 seconds. Refresh aggregate views as needed, use ETags, and honor `Retry-After`
on temporary errors. Clients that persist synchronization state should save data
and its checkpoint durably before acknowledging progress.

## Errors and methods

Analytics failures use an object with `error.code`, generic `error.message`, and
`error.resync_required`. Error messages omit local paths and raw exception text.
Authentication and legacy management operations retain their documented
compatibility error shapes.

| Status/code | Client action |
|---|---|
| `400 invalid_argument` | Correct a parameter, combination, or cursor binding |
| `400 invalid_checkpoint` | Supply an unmodified valid checkpoint |
| `401` | Reread the configured dedicated token and authenticate |
| `403` | Use an allowed local Host/Origin |
| `404 resource_not_found` | Treat the requested resource as absent |
| `409 stale_cursor` | Restart the affected collection |
| `410 cursor_expired` | Start a fresh scan/inventory synchronization as appropriate |
| `413 response_too_large` | Inspect bounds; do not accept a partial record as complete |
| `500 internal_error` | Retain prior completed state; report/retry the generic failure |
| `503 source_unavailable`, `session_inventory_loading`, `feed_schema_unsupported` | Retain prior state, respect Retry-After, and retry when the source/version is available |

Analytics resources accept GET only. Supported write operations remain
`POST /budgets`, `POST /cost-discounts`, and `POST /api-token/rotate`; see
[Local API for Clients](LOCAL-API.md) for atomic writes, expected revisions,
JSON/body limits and owner authentication.

## Client usage

A custom UI can read aggregate views for summary panels, request session details
or comparisons when a user drills down, and use the session change feed to keep
its local state current. Clients can derive additional views and models from the
published records, relationships, measure definitions, and source context.

Request the views and pages needed by the application. Use conditional reads for
refreshes and retain the metadata that qualifies each response. Show unavailable
evidence and partial coverage explicitly. When maintaining synchronized state,
apply only complete snapshots within their exact selection, then apply ordered
session changes.

See the [example client guide](../tools/README.md) for a runnable Python client.


## Modeling boundaries

The API preserves model IDs in session summaries, changes and executions, and Work
model references, including when display labels are redacted. Plugin membership
IDs come from exact inventory member IDs; an empty ID list does not authorize
matching members by display name. Session capabilities currently expose counts;
the API does not publish a complete session-to-skill activation relation. Separate
model/Git/capability aggregates cannot reconstruct that absent relationship.

Work model and effort panels retain existing dashboard source bounds (for example,
ranked model selections). `history_bounded` identifies the bounded all-history
Work selection. `coverage.source_complete: null` means completeness was not
established; false means a known source gap/truncation. It is independent of a
client successfully reading every API page. Work taxonomy/classifier provenance
is not supplied per historical label; current settings must not substitute for it.

Dataset `record_schema` and field `$ref` values resolve against `/schema`.
Dataset `field_set` resolves through `field_sets`, and measures through their named
catalog/set. These are typed catalog descriptors, not an OpenAPI document or a
promise of validation by an arbitrary JSON Schema implementation. The checked-in
contract fixture is `tests/contracts/api_v1_schema.snapshot.json`; payload tests
independently check representative emitted records and nested fields.

## Maintaining v1 compatibility

The checked-in catalog is a minimum supported contract, rather than an exact
copy that every additive change must refresh. New declared optional response
fields, including nested fields, and new operations/datasets may be added.
New optional request parameters and simple request-enum extensions may also be
added without invalidating existing requests.

Compatibility tests reject removed/renamed fields, incompatible value types,
weakened response presence or nullability guarantees, newly required inputs,
and changes to existing defaults, formats, bounds or accepted-input meanings.
They protect row grain, ordered natural keys, joins, update/time semantics and
measure units, aggregation and declared meanings. Existing response enums and
complex changed constraints are conservatively fixed. Optional response fields
can be non-nullable when present; adding a descriptor does not make it required.

Keep `/api/v1` for compatible evolution. The current response `api_version` is
`1.0`; dataset `schema_version` and emitted `dataset_version` are `1.1`.
Future additive record-contract changes advance the shared dataset minor
revision consistently. A minor bump does not authorize an incompatible change;
breaking established shapes or meanings needs a separately designed major
contract. The compatibility guard itself does not change these versions.

The ordinary contract tests compare production declarations with the saved
floor. `api_v1_measures.snapshot.json` additionally preserves full authoritative
measure meanings, because the public HTTP catalog shortens some descriptions.
Producer payload/privacy tests remain strict about undeclared output. Metadata
checks cannot prove that calculation code still implements its declared meaning;
calculation and payload tests remain necessary.

Run the focused checks from the repository root:

```sh
python3 -m unittest tests.contracts.test_local_api_schema tests.contracts.test_api_v1_compat -v
```

CI also compares the generated contract from the exact previous source with the
proposed source and protects the previous saved floor. Thus an optional field
added without a snapshot refresh is protected against removal in the next PR.
Rewriting the candidate's snapshots cannot approve a break. The original API
introduction uses the immutable pre-change API source when the upstream base
contains none of the v1 implementation; partial API presence or unavailable
history fails. Subsequent changes always use the actual previous v1 source.
Checks must run against the latest base before merging concurrent changes.

For the same generated-source check locally, set `TOKEN_METER_API_BASE` to a
separate checkout of the exact previous source, then run the focused checks
above. Without that variable the local suite explicitly skips only the
generated-base check and still checks the saved support floors.

An ordinary optional addition does not require snapshot regeneration. To
deliberately advance both saved floors after compatibility succeeds:

```sh
python3 scripts/update-api-v1-contract
git diff -- tests/contracts/api_v1_schema.snapshot.json tests/contracts/api_v1_measures.snapshot.json
```

Generation uses production declarations offline, produces deterministic JSON,
and refuses incompatible changes against the existing floors. Setting
`TOKEN_METER_API_BASE` also checks that source before regeneration. Review the
resulting diffs; regeneration is not a remedy for a breaking declaration.
If a newly added optional field is absent from the saved floor, advance that
floor while the field remains optional before later making it required. No API
client or running Token Meter process needs to execute this development command.


## Paged Work model collections

`breakdown`, `effort_by_model`, `pushback_trend`, and `agent_trend` page their
per-model collection with the ordinary `limit` and `cursor` parameters. Their
shared overall/work-type context remains in each response. `collections` identifies
the nested model-array path and its dataset contract; follow `page.next_cursor`
to retrieve every model row. `source_snapshot_id` covers the full source view and
is unchanged by which page is selected. These views and `sessions`/`trend` accept
cursors; the other Work views reject cursors with 400. A `limit` on a nonpaged Work
view remains accepted for compatibility and does not truncate its bounded view.

Work setup progress uses the source fields `done_bytes`, `total_bytes`,
`needed_bytes`, `attempts`, `retry_at`, `managed`, `ollama_version`, `state`,
`reason`, and `failed_during` when supplied. State/reason/failure-stage values
are allowlisted; setup detail strings and raw errors are excluded. Work task
outcomes include `unjudged`, which is distinct from a rejected or failed task.

During session synchronization, retain the namespace, dataset/version, source
snapshot, and selection context from the same API response or baseline as the
records and checkpoint. Full snapshots additionally carry their
`snapshot_sequence` watermark. Clients need not parse an opaque checkpoint or
read a later aggregate view to discover the identity namespace.
