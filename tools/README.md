# Explore local API data

On macOS or Linux, run `python3 tools/collect_local_api.py --output /absolute/path/to/token-meter.jsonl` from the checkout. Keep the output outside Git. The collector uses the existing bearer token and connects only to Token Meter on loopback.

Each line is a JSON object. Session records have type `session_snapshot` or `session_change`. Aggregate responses use `resource_page`, followed by `resource_complete`. All records in a batch share a batch ID and collection timestamp.

Rerun with the same path to append more records. Resume uses the last `session_checkpoint`. An expired checkpoint triggers a new snapshot. When replaying, apply only batches with a completion record. Replace the session inventory for a completed snapshot batch. Apply upserts and deletions for a completed changes batch. Keep the latest completed batch per aggregate resource when you want its current value. The file keeps previous observations and grows on each run.

To inspect record types, run `jq -r '.type' /absolute/path/to/token-meter.jsonl | sort | uniq -c`.


The [API v1 reference](../specs/API-V1.md) describes each dataset, its identity and
selection scope, time semantics and source coverage. The collector exports every
Work view using the same default six-month period, including Work status. Completion
records retain dataset, namespace, snapshot and selection identifiers. A completed
collection may still have partial or unknown source coverage.

Requests are GET-only and use the owner's existing `api-token`; the credential
itself also permits protected API writes. Expired snapshot cursors restart the
scan with partial pages discarded. Transient retries honor `Retry-After` within
a 30-second waiting budget; longer requested delays defer collection to a later run.
An exporter can attach its configured `deployment_id` to each output record. Token
Meter does not infer organization, employee or team identity.

Session snapshot/change records and checkpoint completion records retain the API
source context, including namespace, dataset/version, snapshot and selection. Full
snapshot records also retain the baseline sequence watermark. Completion context
comes from the same baseline/page as its records, without decoding checkpoints.
