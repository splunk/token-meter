# Explore local API data

On macOS or Linux, run `python3 tools/collect_local_api.py --output /absolute/path/to/token-meter.jsonl` from the checkout. Keep the output outside Git. The collector uses the existing bearer token and connects only to Token Meter on loopback.

Each line is a JSON object. Session records have type `session_snapshot` or `session_change`. Aggregate responses use `resource_page`, followed by `resource_complete`. All records in a batch share a batch ID and collection timestamp.

Rerun with the same path to append more records. Resume uses the last `session_checkpoint`. An expired checkpoint triggers a new snapshot. When replaying, apply only batches with a completion record. Replace the session inventory for a completed snapshot batch. Apply upserts and deletions for a completed changes batch. Keep the latest completed batch per aggregate resource when you want its current value. The file keeps previous observations and grows on each run.

To inspect record types, run `jq -r '.type' /absolute/path/to/token-meter.jsonl | sort | uniq -c`.
