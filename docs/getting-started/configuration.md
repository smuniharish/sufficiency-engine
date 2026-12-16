# Configuration

Pass an `EngineDependencies` object to the engine. Its `EngineConfig` controls
assessment behavior, and `Limits` bounds resources. Invalid object fields
raise Pydantic `ValidationError`; engine configuration failures after validation
raise `ConfigurationError`.

```python
from sufficiency_engine import (
    AGXAIAudit,
    AuditConfig,
    EngineConfig,
    EngineDependencies,
    Limits,
    SufficiencyEngine,
)

engine = SufficiencyEngine(
    EngineDependencies(
        model_call=model_call,
        interrupt_call=interrupt_call,
        command_call=command_call,
        config=EngineConfig(
            max_iterations=5,
            max_model_retries=2,
            require_optional=False,
            allow_assumptions=False,
            limits=Limits(max_input_bytes=65_536),
        ),
        persistence=persistence,
        audit=AGXAIAudit(AuditConfig(store=store, archive=archive)),
        application_id="deployments",
        tenant_id="acme",
    )
)
```

The callbacks, `persistence`, `store`, and `archive` are application-owned
objects.

All engine, audit, graph, observer, and policy configuration models are frozen
and revalidate updates made with `model_copy(update=...)`. Invalid updates
raise Pydantic `ValidationError`; the original instance is unchanged. For
example:

```python
config = EngineConfig(max_iterations=5)
updated = config.model_copy(update={"max_iterations": 3})
```

Nested policy settings are also validated and immutable:
`EngineConfig.model_copy(update={"limits": {"max_input_bytes": 1}})` validates
the replacement `Limits` model. A plain `model_copy()` remains supported.
Callbacks, stores, checkpointers, and telemetry providers are references to
application-owned runtime objects; freezing a configuration does not take
ownership of or recursively freeze those objects. Constructors revalidate
configuration instances at injection boundaries, including instances built
with Pydantic's explicitly unvalidated `model_construct()`.

## Policy and budgets

| Argument | Default | Meaning |
| --- | --- | --- |
| `max_iterations` | `5` | Clarification, validation, and reassessment cycles. Initial discovery is not counted. Between 0 and 100. |
| `max_model_retries` | `2` | Extra attempts after a model failure marked transient, or an async callback timeout. Between 0 and 10. |
| `require_optional` | `False` | Make unresolved optional requirements block too. |
| `allow_assumptions` | `False` | Allow low-risk, reversible assumptions that the host explicitly approves. |

## Limits

`Limits` bounds untrusted input and callback execution. Exceeding a limit is
reported as an error; data is never silently truncated.

| Field | Default | Bounds |
| --- | ---: | --- |
| `max_input_bytes` | 65,536 | UTF-8 bytes of task text |
| `max_prompt_bytes` | 1,048,576 | UTF-8 bytes of the JSON-serialized discovery messages, including task and history |
| `max_requirements` | 256 | Requirements per assessment |
| `max_dependency_edges` | 2,048 | Dependency edges across all requirements |
| `max_questions` | 64 | Pending clarification questions |
| `max_answer_bytes` | 16,384 | UTF-8 JSON bytes per answer |
| `max_clarification_bytes` | 1,048,576 | Compact UTF-8 JSON bytes for the entire clarification response, including cancellation |
| `callback_timeout_seconds` | 120 | Each model, interaction, notification, telemetry, and embedding call |

Model responses are limited to eight times `max_input_bytes` in serialized
UTF-8 JSON. Oversized text and mappings are rejected before materializing the
complete encoded response. Source references are limited to `max_requirements`
UUIDs. The prompt limit includes serialized prior requirements, questions, and
answer history.

Oversized explicit standalone responses raise `ClarificationError` before
session access. Invalid callback responses follow the normal clarification
error path. A standalone graph rejects an oversized resume before consuming its
checkpoint; an embedded graph rejects it during response processing.

## Components

| Argument | Default | Purpose |
| --- | --- | --- |
| `model_call` | Required | Requirement discovery; see the [Quickstart](quickstart.md#1-connect-a-model) |
| `interrupt_call` | `None` | Collects answers and assumption approvals; see [Clarification](../guide/concepts/clarification.md) |
| `command_call` | `None` | Receives the terminal result once |
| `persistence` | `InMemoryPersistence()` | Session storage; see [Persistence](../guide/concepts/persistence.md) |
| `audit` | `AGXAIAudit(AuditConfig())` | AGXAI provenance; see [Provenance](../guide/concepts/provenance.md) |
| `embedding_model` | `None` | Optional semantic duplicate candidates; see [Semantic duplicates](../guide/how-to/semantic-duplicates.md) |
| `telemetry_call` | `None` | Optional observer, such as [OpenTelemetry](../integrations/opentelemetry.md) |
| `application_id`, `tenant_id` | `"application"`, `"default"` | The scope every session and audit record belongs to |
| `integrity_key` | `None` | Host-held secret of at least 32 bytes that keys the saved-state seal and provenance commitment; see [Provenance](../guide/concepts/provenance.md) |
| `previous_integrity_keys` | `()` | Retired keys still accepted for sessions sealed with them during rotation |

The defaults keep everything in memory, which suits tests and examples but
does not survive a restart. Configure durable storage before production; see
[Use durable storage](../guide/how-to/durable-storage.md). With durable
storage, also pass a stable `integrity_key` loaded from your secret manager;
state sealed under a key the engine does not know cannot be resumed. To rotate,
move the old key to `previous_integrity_keys` until its sessions finish.

## Sync and async callbacks

Async callbacks are awaited. Sync callbacks run in a worker thread so they
never block the event loop. A timeout or cancellation cannot stop a sync
callback that is already running. A synchronous model timeout is not retried
automatically. At most 32 synchronous callbacks can remain outstanding across
the process; exhaustion is reported explicitly. A slot remains occupied until
the thread actually finishes, even after its caller times out or is cancelled.
Configure idempotency and timeouts in external systems; a later independent
invocation may still overlap the timed-out callback. A stuck worker may also
delay interpreter shutdown; use process isolation when hard cancellation is
required.
