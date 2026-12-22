# Internal organization feed V1

Forge HTTP contract for organization-owned connectors. [Architecture, manual seed and guardrails](../engineering-design/27-organization-feed-connectors.md)

## Request

After successful extraction of every page, immediately send one full snapshot to `POST /internal/v1/organization/feeds` on the dedicated internal HTTPS Service `otm-org-feed` in the Forge namespace. Hosted callers verify the Service DNS name and present the environment connector client certificate during the TLS handshake. The deployment binds one workspace, source, population and service actor. Forge requires a saved organization definition and a successful full manual seed for that definition before accepting automation.

| Input | Rule |
| --- | --- |
| Content-Type | `text/csv`, UTF-8. Enforce 2 MiB while streaming and 1–5,000 employees. |
| X-OTM-Delivery | One UUID per logical delivery. Store the canonical lowercase UUID prefixed with `connector:`. Reserve this namespace for the internal listener. |
| Body | `EMPLOYEE_FULL_NAME,EMAIL,MGR,TOP_MGR` using the [shared parser](../../backend/src/otm/organization/csv_feed.py). Reject empty files and duplicate employees. |

Full is implicit. Reject partial requests, duplicate controls, caller timestamps, scope selectors and policy overrides. Forge uses the UTC body arrival time of the transaction that first records this delivery ID. A delivery timestamp is independent of upstream export metadata. The [manual upload](../../backend/src/otm/organization/web.py) uses administrator authority and a separate delivery namespace. Both use the same receipt clock and full-only semantics for new submissions.

## Outcomes

Return JSON after commit for persisted outcomes. Include `delivery_id`, `snapshot_id` (immutable `org_feed.id`), `received_at` in UTC, `state`, `accepted_rows` for publication and `original_state` for duplicates. Before persistence return only `code` and a fixed `message`. Count only a published original as success. A duplicate confirms the original outcome without advancing freshness. Treat unexpected nonterminal states as unresolved.

| HTTP | Meaning and connector action |
| --- | --- |
| 200 | Published or exact replay of a publication. Log accepted count and original receipt time. |
| 400 / 413 / 415 | Invalid controls or CSV, too large, or unsupported media type. Correct the request. |
| 409 | `DEFINITION_REQUIRED`, `MANUAL_SEED_REQUIRED`, `BINDING_MISMATCH`, `DELIVERY_CHANGED` or `SUPERSEDED`. Stop and log the specific reason. |
| 422 | Rejected by guardrails or domain validation. Record the safe reason and exit unsuccessfully. |

The following example shows a persisted 422 response for a size rejection. Use `TOP_MANAGER_SET_CHANGED`, `TOP_MANAGER_INVALID`, `REPORTING_PATH_INVALID`, `BASELINE_INVALID`, `ROW_COUNT_LOW` or `ROW_COUNT_HIGH` as applicable. Include counts of unexpected and missing leaders for a set mismatch. Limit responses to safe codes, fixed messages, identifiers, timestamps and aggregate counts. Domain validation has its own `VALIDATION_FAILED` code.

```json
{
  "delivery_id": "00000000-0000-4000-8000-000000000001",
  "snapshot_id": "00000000-0000-4000-8000-000000000002",
  "received_at": "2026-01-01T02:00:00Z",
  "state": "rejected",
  "code": "ROW_COUNT_LOW",
  "message": "Forge guardrails rejected the feed. Employee count is below the allowed range.",
  "baseline_rows": 101,
  "received_rows": 75,
  "minimum_rows": 76,
  "maximum_rows": 126
}
```

## Replay and recovery

Use a stable UUID for the scheduled occurrence scoped by environment and connector installation. Give each deliberate standalone run a fresh UUID. Retain the exact CSV bytes in memory through submission. Under the workspace lock resolve the bound source and delivery before constructing the timestamp-dependent digest. For a prior receipt, use its original time and evidence type and verify population, full declaration, canonical digest and raw SHA-256. Changed evidence returns 409. A matching replay returns the original HTTP outcome with duplicate state and original diagnostics, even after a manual reset. Apply this rule to manual retries as well. Identical CSV on a new night is a fresh observation.

Retry only a confirmed pre-send failure, at most twice with bounded backoff using the same bytes and ID. Treat a timeout or 5xx after sending as ambiguous. On an ambiguous send, stop and record the delivery UUID and raw SHA-256 in restricted operational evidence. An authorized operator checks `org_feed` by bound workspace, source and prefixed external ID, then verifies population, digest, receipt time, state and applied revision. A missing row can still mean an in-flight transaction. Settle that outcome before any replacement run. Never re-date an uncertain payload or re-fetch it under the same ID.
