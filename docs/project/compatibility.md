# Compatibility

Sufficiency Engine is stable and follows [semantic versioning](https://semver.org/)
from 1.0.0. This page states what may change between releases and how stored sessions are protected across upgrades.

## Supported versions

| Component | Supported |
| --- | --- |
| Python | 3.12+; CI targets 3.12, 3.13, 3.14, and 3.15 on Linux and Windows |
| AGXAI | `>=2.0.1,<3` |
| Pydantic | `>=2.14.4,<3` |
| LangGraph (optional) | `>=1.2.24,<2` |
| OpenTelemetry API (optional) | `>=1.45.2,<2` |

## Public API

The public API is everything in the [API reference](../api/index.md). Only a major
release (1.x to 2.0) removes or changes it incompatibly, and the
[changelog](changelog.md) lists every such change with what to update. Minor
releases only add to it; patch releases do not change it. Names that start with an underscore are private.

## Migrating from 1.x

Construct a request for every execution, and move individual policy settings
to `EngineConfig`:

```python
from sufficiency_engine import AssessmentRequest, EngineConfig, SufficiencyEngine

engine = SufficiencyEngine(
    model_call=model_call,
    config=EngineConfig(max_iterations=5, require_optional=False),
)
result = await engine.execute(AssessmentRequest(task=task, session_id=session_id, resume=True))
```

Use the request's `response`, `source_references`, and `preview_only` fields
where applicable. Old `execute(input=...)` and individual constructor settings
are not supported. Removed requirement fields include `related_ids` and
`confidence`; `RequirementStatus.MISSING` has no 2.0 equivalent.

LangGraph callers send task-entry input and resume values, not internal
`assessment`, `response`, or `readiness` state. Protect the host's checkpoint
store and routing; see [LangGraph](../integrations/langgraph.md). AGXAI-backed
extensions must target AGXAI 2.0's typed models and public store/plugin APIs.

## Stored sessions

A paused standalone assessment is stored as a versioned envelope. LangGraph
hosts keep the same assessment state in their graph checkpoint.

| Field | Current value | Meaning |
| --- | --- | --- |
| `StoredSession.version` | `1` | The storage envelope format |
| `schema_version` in the assessment state | `3` (unreleased) | The assessment state format |

An unknown or invalid version is rejected when the session is resumed, with a
`SerializationError`, before any model call, callback, or write. A session is
never partially read or silently reinterpreted.

## Upgrading with active sessions

The 2.0 release changed `schema_version` from `1` to `2`. The unreleased
integrity changes use schema `3` and cannot safely reconstruct trusted
expectations for older audit records. Complete or retain existing 1.x and 2.0
standalone snapshots and graph checkpoints with their original deployment; no
automatic migration is provided. Direct `AGXAIAudit.verify` calls also require
an `AuditManifest` built from trusted prepared intents, and checkpointed graph
execution requires `ainvoke` or `astream`. These incompatible changes require a
major release rather than a 2.0.x patch. For future changes:

1. The changelog states the change and whether earlier sessions can be read.
2. Finish or delete paused sessions before upgrading, unless the changelog
   provides a migration.
3. A migration, when provided, is an explicit step you run. The engine never
   rewrites stored sessions on its own.

Roll back by restoring the previous version together with its stored sessions;
sessions written by a newer version are rejected by an older one.

## AGXAI records

Assessment records are written through AGXAI's public API. Their format follows
AGXAI's own compatibility policy; see the
[AGXAI documentation](https://agxai.readthedocs.io/).