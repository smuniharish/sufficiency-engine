# Provenance

Sufficiency Engine uses AGXAI for every provenance responsibility: evidence,
decisions, attribution, lineage relationships, and explainability. It adds
only the mapping from an assessment to AGXAI's public models. For the
user-facing guide, see [Provenance](../guide/concepts/provenance.md).

![Provenance delivery through the audit outbox](../assets/diagrams/provenance-flow.png){ .diagram }

## Mapping

| Assessment | AGXAI |
| --- | --- |
| Session scope | `ExecutionContext` with the application, tenant, `graph_id="sufficiency-engine"`, the run ID, and the session ID as the thread |
| Assessment run | `Execution`, plus `ExecutionStartedEvent` and `ExecutionCompletedEvent` or `ExecutionFailedEvent` |
| Task input, accepted answers, approvals, source references | `Evidence` of type `STATE`, with an opaque `SourceReference` |
| Pending, answered, or terminal outcome | `Decision` of type `CUSTOM` with the selected action and counts |
| Evidence considered for the decision | `ProvenanceLink` with relation `considered` |

The executions, events, and links are written to the AGXAI `ProvenanceStore`.
The adapter records evidence and decisions directly through the registered
`SemanticArchiveABC` plugin's `record` method so replay uses stable IDs.

## Guarantees

- **Strict.** The runtime runs in AGXAI's `STRICT` failure mode, with a
  timeout per operation. Any failure raises `ProvenanceError`, and no ready
  result is returned without a delivered audit record.
- **Sanitized.** Records contain IDs, statuses, and counts. Raw task text,
  answers, and questions are never written to AGXAI.
- **Scoped.** Each intent is checked against the session scope before it is
  written; a mismatch is rejected.
- **Replayable.** IDs are stable, so the outbox can deliver an intent again
  after a crash or outage.
- **Verified.** Complete expected models are fingerprinted in trusted session
  state, and an aggregate decision commits to the assessment state. Existing
  records are checked before replay and delivered records are read back.

## Boundaries

- AGXAI is the provenance and lineage system of record. Telemetry supports
  operational correlation; it does not replace the audit.
- Source references are attached to the assessment decision. The engine does
  not claim that a reference supports an individual requirement unless that
  relationship is established by the application.
- Delivery may be retried after an ambiguous failure. Use idempotent AGXAI
  stores; there is no cross-system exactly-once transaction.
- Saved state is HMAC-sealed and its AGXAI run ID is derived from the session
  scope. With a host-held `integrity_key`, an attacker controlling the state and
  AGXAI storage cannot forge or alter a consistent history; without it the
  seal detects only corruption. Rolling a session back alone leaves unlisted
  records in the run, which verification rejects; restoring every store
  together to an earlier consistent copy is not detectable without an external
  monotonic counter. Separate stores do not provide an atomic verification snapshot,
  and lease renewal around AGXAI writes narrows, but cannot close, the window
  for a superseded writer.
