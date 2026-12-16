# Callbacks, policy, and recovery

Use the public imports `SufficiencyEngine`, `AssessmentRequest`, `EngineConfig`, `InteractionResponse`, and
`AnswerSubmission`. The core has no provider SDK. `model_call(messages)` may
be synchronous or asynchronous and must return the discovery JSON described in
the engine's prompt, or a supported message with JSON text content.

A host interaction callback receives typed questions and assumptions:

```python
from sufficiency_engine import AnswerSubmission, InteractionResponse


async def interrupt_call(payload):
    question = payload.questions[0]
    # host_collect_values is application code; it returns requirement-ID keys.
    values = await host_collect_values(question)
    return InteractionResponse(answers=(AnswerSubmission(question_id=question.id, values=values),))
```

Combined questions have separate requirement answer slots. Return only known
IDs. Use `declined` or `ambiguous` slots explicitly, `corrections` when replacing
an accepted conflicting value, and `cancelled=True` for cancellation. Falsey
values such as `0` and `[]` are allowed when their declared constraints permit.
Malformed callback responses consume the clarification budget. The complete
response is bounded by `Limits.max_clarification_bytes`; oversized explicit
standalone responses raise `ClarificationError` before session access.

Synchronous callback timeouts do not stop the worker thread. Outstanding work
is bounded, retries do not overlap a timed-out synchronous model call, and a
stuck worker can delay interpreter shutdown. Configure downstream timeouts and
idempotency, or use process isolation for hard cancellation.

An available reassessment must cite an exact supplied task/answer quote again.
If it remains unresolved, do not force readiness by changing classification,
fabricating evidence, or rewriting a requirement under its old key.

`command_call(result)` is a terminal notification for standalone execution.
The host must use assessment/session IDs for its own idempotency. An ambiguous
notification is not automatically replayed.

For an ambiguous standalone interaction, resume with the same task/session,
`AssessmentRequest(task=task, session_id=session_id, resume=True, response=response)`.
For a required provenance failure,
repair the sink and resume the same session to replay its persisted stable
intent. Never create a new successful assessment merely to conceal the failure.
Durable recovery requires both durable session state and durable AGXAI
provenance and semantic storage. Saved state is HMAC-sealed; pass a stable
host-held `integrity_key` in `EngineDependencies` (32+ bytes, kept outside all
stores) so the state and AGXAI records cannot be forged together. Rotate by
moving the old key to `previous_integrity_keys` until its sessions finish;
never generate a new key per process.
Task-level `source_references` are opaque
assessment references, not verified per-requirement source attribution.

## Telemetry

Install the `observability` extra. Construct
`OpenTelemetryObserver(OpenTelemetryObserverConfig(tracer_provider=..., meter_provider=...))` from
`sufficiency_engine.integrations.opentelemetry` with the application's own
providers, and pass its `observe` method as `telemetry_call`. It does not
configure global providers or exporters, and records no task or answer text.
Configure AGXAI's own observability on `AGXAIAudit` separately. Telemetry is
not a provenance record and never replaces the durable AGXAI store.
