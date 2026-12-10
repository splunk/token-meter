# Example local API client

The local API supports custom dashboards, UI extensions, application integrations,
and analysis. This runnable Python example reads API views and saves responses
and synchronization state in a local JSONL file. Applications can also use the
responses directly.

On macOS or Linux, run `python3 tools/collect_local_api.py --output /absolute/path/to/token-meter.jsonl` from the checkout. Keep the output outside Git. Enable API v1 first and configure its dedicated token as described in the [API reference](../specs/API-V1.md#configuration-and-authentication). The client reads `api_v1.token` from the private Token Meter settings file and connects only on loopback. Use `--settings-file` for another settings path. It never falls back to the dashboard owner token, and verifies that the local listener belongs to the current user before sending credentials.

Each line is a JSON object. Session records have type `session_snapshot` or `session_change`. Aggregate responses use `resource_page`, followed by `resource_complete`. All records in a batch share a batch ID and observation timestamp.

Rerun with the same path to append more records. Resume uses the last `session_checkpoint`. An expired checkpoint triggers a new snapshot. When replaying, apply only batches with a completion record. Replace the session inventory for a completed snapshot batch. Apply upserts and deletions for a completed changes batch. Keep the latest completed batch per aggregate resource when you want its current value. The file keeps previous observations and grows on each run.

To inspect record types, run `jq -r '.type' /absolute/path/to/token-meter.jsonl | sort | uniq -c`.


The [API v1 reference](../specs/API-V1.md) describes each dataset, its identity and
selection scope, time semantics and source coverage. The example client reads every
Work view using the same default six-month period, including Work status. Completion
records retain dataset, namespace, snapshot and selection identifiers. A completed
scan may still have partial or unknown source coverage.

This example client issues GET requests using the dedicated read-only API token.
`--token-file` is an explicit dedicated-token override, not a reference to the
owner token file; explicit token files must also be private and contain a valid
dedicated token. The script uses the adjacent checked-in platform ownership
helper, so run it from the checkout rather than copying the script alone.
`--local-labels` requests optional labels for supported views;
the server must also allow them. Session synchronization keeps the default
profile so its full-inventory checkpoint remains valid.

Session snapshot/change records and checkpoint completion records retain the API
source context, including namespace, dataset/version, snapshot and selection. Full
snapshot records also retain the baseline sequence watermark. Completion context
comes from the same baseline/page as its records, without decoding checkpoints.
