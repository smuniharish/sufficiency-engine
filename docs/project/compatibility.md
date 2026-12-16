# Compatibility

Sufficiency Engine is stable and follows [semantic versioning](https://semver.org/)
from 1.0.0. This page states what may change between releases and how stored sessions are protected across upgrades.

## Supported versions

| Component | Supported |
| --- | --- |
| Python | 3.12+; CI targets 3.12, 3.13, 3.14, and 3.15 on Linux and Windows |
| AGXAI | `>=2.0.2,<3` |
| Pydantic | `>=2.14.4,<3` |
| RapidFuzz | `>=3.14.7,<4` |
| LangGraph (optional) | `>=1.3.3,<2` |
| OpenTelemetry API (optional) | `>=1.46.1,<2` |

## Public API

The public API is everything in the [API reference](../api/index.md). Only a major
release (1.x to 2.0) removes or changes it incompatibly, and the
[changelog](changelog.md) lists every such change with what to update. Minor
releases only add to it; patch releases do not change it. Names that start with an underscore are private.

## Migrating from the published 2.0.0 API

The development branch contains breaking API changes for the next major
release. Follow the [2.0.0 documentation](https://sufficiency-engine.readthedocs.io/en/v2.0.0/)
if you are still running the published version. When upgrading, migrate each
domain operation to its typed input:

| Published 2.0.0 | Development API |
| --- | --- |
| `SufficiencyEngine(model_call=..., config=..., ...)` | `SufficiencyEngine(EngineDependencies(model_call=..., config=..., ...))` |
| `engine.execute(AssessmentRequest(...))` | Unchanged |
| `engine.delete_session(session_id)` | `engine.delete_session(DeleteSessionRequest(session_id=session_id))` |
| `engine.delete_preview_audit(session_id=..., run_id=...)` | `engine.delete_preview_audit(DeletePreviewAuditRequest(session_id=..., run_id=...))` |
| `build_assessment_graph(engine, checkpointer=...)` | `build_assessment_graph(AssessmentGraphConfig(engine=engine, checkpointer=...))` |
| `OpenTelemetryObserver(tracer_provider=..., meter_provider=...)` | `OpenTelemetryObserver(OpenTelemetryObserverConfig(tracer_provider=..., meter_provider=...))` |
| `AGXAIAudit(store=..., archive=..., ...)` | `AGXAIAudit(AuditConfig(store=..., archive=..., ...))` |
| `audit.prepare(...)`, `audit.commit(intent, scope=...)`, `audit.verify(...)` | Pass `PrepareAuditRequest`, `CommitAuditRequest`, or `VerifyAuditRequest`, respectively |
| `AuditManifest.from_intent(intent, previous=...)` | `previous_manifest.extend(intent)` (start with `AuditManifest()`) |
| Persistence adapter methods with separate scope, revision, or claim arguments | Implement the typed inputs in [Storage](../api/storage.md); `load(SessionScope(...))` is unchanged |
| Archive `get(artifact_id, context=...)` | `get(RecordLookup(context=..., entity_id=str(artifact_id)))`; `list_run` and `delete_run` take one `ExecutionContext`, and `delete_run` returns a count |
| `apply_blocking_policy(requirements, ...)`, `transition_requirement(requirement, target=...)` | Pass `BlockingPolicyRequest` or `TransitionRequirementRequest`, respectively |

`EngineConfig` still controls assessment behavior and `Limits` still bounds
resource use. LangGraph's framework methods and checkpoint wire format are
unchanged. For answers, assumptions, choices, and stored state, use read-only
mapping and tuple operations in memory. To edit or serialize data, first call
`model_dump(mode="json")` for a detached copy. The JSON layout and state seal
are unchanged for existing valid data.

## Migrating from 1.x

Construct a request for every execution, and move individual policy settings
to `EngineConfig`:

```python
from sufficiency_engine import (
    AssessmentRequest,
    EngineConfig,
    EngineDependencies,
    SufficiencyEngine,
)

engine = SufficiencyEngine(
    EngineDependencies(
        model_call=model_call,
        config=EngineConfig(max_iterations=5, require_optional=False),
    )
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
From AGXAI 2.0.2 those APIs take one request object, such as `RecordLookup`
for store reads, and a semantic archive's `delete_run` returns the number of
artifacts it deleted.

## Stored sessions

A paused standalone assessment is stored as a versioned envelope. LangGraph
hosts keep the same assessment state in their graph checkpoint.

| Field | Current value | Meaning |
| --- | --- | --- |
| `StoredSession.version` | `1` | The storage envelope format |
| `schema_version` in the assessment state | `3` | The assessment state format |

An unknown or invalid version is rejected when the session is resumed, with a
`SerializationError`, before any model call, callback, or write. A session is
never partially read or silently reinterpreted.

## Upgrading with active sessions

Version 2.0 uses assessment `schema_version` `3`. Snapshots and checkpoints
from 1.x (schema `1`) and from pre-release 2.0 development builds (schema `2`)
lack the integrity manifest needed to verify their audit records, so they are
rejected rather than migrated. Complete or retain them with their original
deployment. Direct `AGXAIAudit.verify` calls require an `AuditManifest` built
from trusted prepared intents, and checkpointed graph execution requires
`ainvoke` or `astream`. For future changes:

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

## Documentation versions

Read the Docs builds this site from `.readthedocs.yaml`. Which repository
revision each hosted version shows is set in the Read the Docs dashboard, not
in the repository:

| Hosted version | Source | Describes |
| --- | --- | --- |
| `stable` | the highest version tag | The newest published release; the site root opens it |
| `latest` | the `main` branch | The current development line, which may be ahead of PyPI |
| `vX.Y.Z` | the release tag | That release only |

[`stable`](https://sufficiency-engine.readthedocs.io/en/stable/) and
[`v2.0.0`](https://sufficiency-engine.readthedocs.io/en/v2.0.0/) describe 2.0.0.
The 1.x releases were published without tags; tag `v1.0.2` was added later at
commit `790bb1ad63256c53312a32a9e1cd627dee323694`, which matches the 1.0.2 sdist
on PyPI, so 1.x users should read
[`v1.0.2`](https://sufficiency-engine.readthedocs.io/en/v1.0.2/). Links on the
1.x PyPI pages open the site root, which shows the newest release rather than
1.x. The maintainer steps for these versions are in
[Releasing](releasing.md#read-the-docs-versions).