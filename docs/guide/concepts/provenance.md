# Provenance

AGXAI is a required dependency. Every readiness decision is recorded through
AGXAI's public APIs as an execution, canonical events, evidence, a decision,
and evidence-to-decision links. Sufficiency Engine does not implement its own
provenance engine.

## What is recorded

Each assessment is one AGXAI run, scoped by `application_id`, `tenant_id`, and
the session ID as the thread. An audit record is written when the engine pauses
for clarification, after an accepted response and before reassessment, and
when it reaches a terminal outcome.

| AGXAI record | Contents |
| --- | --- |
| `Execution` | Running, completed, cancelled, or failed |
| Canonical events | Execution lifecycle and clarification creation/answer-validation interactions |
| `Evidence` | Opaque references to the task input, answers, and application source references |
| `Decision` | Deterministic requirement-level decisions and rationale, plus aggregate readiness |
| `ProvenanceLink` | Requirement, supporting evidence, clarification, answer, reassessment, and aggregate relationships |

Records contain stable IDs and counts, never the raw task or answer text. The
result's `provenance` field holds the AGXAI run, evidence, decision, and link
IDs, so you can look the records up in your stores.

The archive can be queried by artifact ID or run; requirement decisions carry
the assessment and requirement IDs in metadata. AGXAI links can be queried by
requirement, question, evidence, or decision ID. Answer evidence has a distinct
stable ID for each submission, and interaction events record validation
outcomes without answer values.

Each trusted session or checkpoint stores fingerprints of the complete expected
AGXAI models. The aggregate decision stores a keyed commitment to the
assessment's policy-relevant state and audit references. Before replay, after
delivery, and on resume, the engine verifies scoped execution and lifecycle
events, interaction events, links, evidence, and every requirement and
aggregate decision against those expectations. It rechecks after telemetry and
before terminal notification. Missing, duplicated, altered, or unavailable
expected records produce `provenance_error` rather than a sufficient result.
Restore both the session/checkpoint and its AGXAI records before retrying.

These checks assume the stores honor their scoped read and idempotent upsert
contracts. Every saved session and checkpoint carries an HMAC seal over its
complete state. Each session's AGXAI run ID is derived from its application,
tenant, and session ID, so replacing the state with new IDs cannot escape the
existing run. Verification also rejects any store record or archive artifact in
the run that the trusted manifest or pending intent does not list. That
detects records left behind by a rollback or a replaced state.

Pass a host-held secret of at least 32 bytes as
`EngineDependencies(integrity_key=..., model_call=...)` for durable persistence. Keep it outside
the session, checkpoint, and AGXAI stores, and keep it stable. Saved state
records a non-secret identifier of the key that sealed it and a versioned
`hmac-sha256-v1` seal. State sealed under an unknown key, or under no key once a
key is configured, fails with `SerializationError`. With the key, an attacker
who controls the state and the stores cannot forge or alter a consistent
history. Without it, the seal only detects corruption, because its salt is
stored with the state. Neither mode detects restoring every store together to
an earlier, consistent copy; protect backups and restores accordingly.

To rotate, configure the new key as `integrity_key` and move the old one to
`previous_integrity_keys`. Existing sessions keep the key they started with;
new sessions use the new key. Remove the old key once its sessions have
finished or been deleted:

```python
from sufficiency_engine import EngineDependencies

engine = SufficiencyEngine(
    EngineDependencies(
        model_call=model_call,
        integrity_key=secrets_manager.get("sufficiency-engine/current"),
        previous_integrity_keys=(secrets_manager.get("sufficiency-engine/previous"),),
    )
)
```

A lost session whose run still has AGXAI records fails with `provenance_error`
until you call `delete_session`, which also removes an orphaned run. Session IDs
therefore identify one assessment session per application and tenant, across
standalone and LangGraph use. Previews keep random run IDs.

The engine renews its session lease immediately before and after each AGXAI
write, so a writer whose claim was superseded stops. AGXAI stores cannot reject
a stale fencing token, so this narrows but does not close the window: a stale
write that lands anyway is detected as a mismatch and fails closed. The stores
have no shared transaction, so a privileged writer can still change records
between verification and use. Protect and serialize access to all three stores.

For direct audit use, build the expected manifest with
`previous_manifest.extend(intent)` (starting with `AuditManifest()` for a new
run). Persist it before delivery, and pass it in `VerifyAuditRequest`.
Never derive the expected manifest from the records being verified.

![Provenance delivery through the audit outbox](../../assets/diagrams/provenance-flow.png){ .diagram }

## Delivery and failure

The audit record is prepared first, saved with the session as an **outbox**
item, and only then delivered to AGXAI in strict failure mode. If delivery
fails:

- The assessment returns `status="failed"` with a retryable `provenance_error`.
  It never returns an unaudited success.
- The prepared intent stays in the session. Resuming the session retries the
  same records with the same IDs, without calling the model again; see
  [Recover an interrupted assessment](../how-to/recover-interrupted.md).

A network timeout can happen after a write was accepted, so stores must treat
a repeated write with the same ID as idempotent. There is no cross-system
exactly-once guarantee.

## Storage

`AGXAIAudit(AuditConfig())` defaults to AGXAI's `InMemoryProvenanceStore` and an
`InMemorySemanticArchive`. Neither survives a restart. For production,
configure both:

```python
from sufficiency_engine import AuditConfig
from sufficiency_engine import EngineDependencies
from sufficiency_engine import AGXAIAudit, SufficiencyEngine

audit = AGXAIAudit(AuditConfig(store=durable_store, archive=durable_archive))
engine = SufficiencyEngine(EngineDependencies(model_call=model_call, audit=audit))
```

1. A durable AGXAI `ProvenanceStore` keeps executions, canonical events, and
   links.
2. A durable `SemanticArchiveABC` keeps the evidence and decision artifacts.
   AGXAI's provenance store alone does **not** persist them.

Both are application-owned, with scoped, idempotent writes. See
[Use durable storage](../how-to/durable-storage.md).

## Source references

Pass UUIDs of the documents or records a task came from as
`source_references`:

```python
from sufficiency_engine import AssessmentRequest

result = await engine.execute(AssessmentRequest(task=task, source_references=(ticket_id,)))
```

Each becomes an `application_reference` evidence record linked to the
decision; the source content is never copied into AGXAI. These references are
kept at assessment level. A requirement that quotes the task cites the
task-input evidence, not every attached source, because the model's quote does
not show which source supports it.

## Inspecting provenance

AGXAI owns lineage and explainability. Query its store and semantic archive to
inspect relationships, or attach an AGXAI observability provider with
`AGXAIAudit(AuditConfig(observer=...))` to emit its events next to your traces. Traces are
useful for correlation, but they are not an audit store.

AGXAI 2.0's runtime-owned `record_*` methods generate their own IDs. To replay
an outbox with stable IDs, the adapter writes validated AGXAI models through
the public `ProvenanceStore.write` and `XAIPlugin.record` contracts. Those
direct calls do not apply runtime sanitization, so this adapter constructs only
fixed policy text, status values, IDs, and counts; task, question, model
rationale, and answer text are never included in those records.
