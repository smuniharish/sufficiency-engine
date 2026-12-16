# Changelog

## Unreleased

## 2.0.1 - 2026-12-16

### Breaking changes

- Package-owned domain operations now take one typed input. This includes
  engine construction, deletion, integration builders, and the persistence,
  audit, and policy extension boundaries. `execute(AssessmentRequest(...))`
  and required LangGraph methods are unchanged. See
  [Compatibility](docs/project/compatibility.md#migrating-from-the-published-200-api).
- JSON-bearing models expose read-only mappings and tuples, including after
  restoration or a validated copy update. JSON dumps still use dictionaries
  and arrays. This change does not alter snapshot or checkpoint wire formats.

### Fixes

- Seal queued LangGraph clarification responses before writing them to an
  adapter checkpoint. Older checkpoints with an unsealed queued response
  must resume from the preceding interrupt.
- Reject model-proposed lineage that would replace a declined requirement.
- Engine, audit, graph, observer, and policy configuration models now share
  validated frozen copy semantics. Runtime constructors also revalidate
  injected config instances, including instances built with `model_construct()`.
- Preview cleanup rejects ordinary assessment run IDs and verifies the full
  preview context of surviving records before deleting.
- Match evidence quotes despite whitespace differences, and leave requirements
  unresolved with a warning instead of failing the assessment when a quote
  cannot be matched to supplied task text or an accepted answer.

### Dependencies

- Require AGXAI 2.0.2. Its public operations take one request object:
  `AGXAIAudit` now builds its runtime from `XAIConfig` alone and adds the
  semantic archive with `runtime.plugins.add`. Store lookups take
  `RecordLookup` and `LineageQuery`, and `OpenTelemetryObservability` takes an
  `OpenTelemetryObservabilityConfig`.
- `SemanticArchiveABC.delete_run` returns the number of deleted artifacts, as
  AGXAI 2.0.2's `XAIPlugin.delete_run` requires. Custom archives must return a
  count (`0` when there is nothing to delete).
- Raise every runtime, optional, documentation, and development dependency to
  its latest PyPI release, and pin the PostgreSQL recovery fixture to AGXAI
  commit `67ad078`, the source of the published AGXAI 2.0.2 release.

### Documentation

- Point the README and documentation links at the hosted `stable` version, and
  the 1.x documentation at `v1.0.2`, instead of the development `latest` build.
- List RapidFuzz in the supported dependency versions.
- Sync the extras and groups CI installs before the release checklist's local
  checks, which otherwise fail on a fresh clone.

## 2.0.0

This is a breaking release. Finish or retain 1.x sessions with a 1.x deployment;
2.0 does not resume their assessment snapshots or graph checkpoints. Assessment
state uses schema 3; snapshots written by pre-release 2.0 development builds
(schema 2) lack integrity manifests and are rejected rather than migrated.

### Breaking changes

- Replace execution keyword arguments with the immutable `AssessmentRequest`
  and configure policy and limits through `EngineConfig`.
- Require a trusted `AuditManifest` for direct `AGXAIAudit.verify` calls.
- Seal saved sessions and LangGraph checkpoints with a versioned HMAC
  (`hmac-sha256-v1`); unsealed or altered state is rejected. Derive each
  session's AGXAI run ID from its scope, so a session ID identifies one
  assessment session per application and tenant.
- Reject store records and archive artifacts in an assessment run that the
  trusted manifest does not list.
- Require asynchronous LangGraph invocation or streaming when restoring an
  assessment checkpoint, so provenance is verified before readiness is returned.

### Added

- `SufficiencyEngine(integrity_key=...)`: a host-held key that keys the state
  seal and the provenance commitment, so whoever controls the stores cannot
  forge or alter a consistent history.
- `SufficiencyEngine(previous_integrity_keys=...)`: explicit key rotation.
  Each session records the identifier of the key it was sealed with and keeps
  that key until it finishes; sessions sealed under an unknown key, or without
  a key once one is configured, fail closed.
- Accept AGXAI 2.0, record requirement-level decisions and interaction
  provenance, and retain stable, replayable audit identifiers. Require AGXAI
  2.0.1, which marks failed startups as failed and persists terminal executions
  before finalizing run state.

### Fixes

- Guard LangGraph task entry against caller-supplied internal state; resume only
  from the host's trusted checkpoint.
- Renew fenced persistence leases during long assessments and immediately
  before and after AGXAI writes, so a superseded writer stops. Losing a lease no
  longer leaves a stale cancellation request on the running task or swallows a
  concurrent external cancellation.
- Bound outstanding synchronous callbacks.
- `delete_session` removes a session's AGXAI run even when no session is saved.
- Verify complete AGXAI records and semantic artifacts against persisted intent
  fingerprints and bind assessment state to its aggregate decision. Reject
  mismatched records, checkpoint results, missing assessment identity, and
  non-pristine unstarted state.
- Audit accepted clarification responses before reassessment; verify existing
  records before replay and again after telemetry callbacks.
- Block unresolved contradictions regardless of requirement classification,
  preserve dependencies until supersession, and close obsolete questions.
- Bound complete clarification responses with `max_clarification_bytes`, and
  reject oversized explicit and standalone graph resume inputs before state I/O.
- Reject oversized model responses before encoding or serializing their complete
  contents, and reject JSON nested deeper than 64 containers as a response
  error instead of failing with a recursion error.
- Upgrade runtime, optional, and development dependencies; use the OpenAI 3
  HTTPX2 transport in the optional live example.
- Correct dependency references and quickstart output in the documentation.

### Project tooling and documentation

- Pin the CI PostgreSQL recovery fixture to AGXAI commit `da41789`, the source
  of the published AGXAI 2.0.1 release, and reject fixtures that do not provide
  an AGXAI `ProvenanceStore`.
- Derive every expected wheel metadata value in `scripts/check_distribution.py`,
  including authors, from `pyproject.toml`.
- Add `scripts/audit_dependencies.py`, a reproducible OSV audit of every locked
  package. It reports incomplete or unavailable scans explicitly and never as
  a clean result.
- Pin installation commands to `>=2,<3` and document which documentation
  versions apply to 1.x and 2.x.

## 1.0.2

- Add `execute(preview_only=True)` for audited, non-interactive readiness
  snapshots with missing required and useful optional questions and user-facing
  reasons. Reuse the existing result models without invoking interaction or
  terminal callbacks, consuming clarification rounds, or saving sessions.
- Preview question `required` flags follow effective blocking policy. Ready
  snapshots can still show non-blocking optional questions; ordinary execution
  and stored-session formats remain unchanged.
- Retain optional preview questions marked `not_needed`. Expose a preview audit
  cleanup handle even when audit delivery fails and provide explicit,
  retryable `delete_preview_audit` deletion.
- Show live PyPI download badges (total, this week, this month, this year, by
  year, and top countries) in the README and documentation home page.

## 1.0.1

Backward-compatible maintenance release. No public API or stored-session
format changes.

- Update compatible build, audit, documentation, and development dependencies.
- Clarify public architecture contracts and simplify internal flow diagrams.
- Document verified upstream Agent Skills and dependency version research.

## 1.0.0

First stable release. The public API and the stored-session format follow
semantic versioning from this release.


- Add async task-readiness assessment, deterministic policy, clarification,
  session recovery, and strict AGXAI provenance.
- Add optional LangGraph and OpenTelemetry integrations and offline examples.
- Fix stale-answer readiness on unresolved reassessment; require explicit
  superseding lineage for changed requirement meaning or answer contracts.
- Bound malformed standalone/LangGraph responses by the clarification budget.
- Keep task-level source references without asserting per-requirement support.
- Add repository-distributed usage/extension Agent Skills, labeled evaluation
  tools, lifecycle properties, storage conformance checks, and PostgreSQL CI.
- Evaluate both Agent Skills on all six tasks and blind trigger routing; add
  OpenTelemetry guidance to the usage skill.
- Document API/state compatibility and deployment acceptance boundaries.
- Add Mermaid diagram sources under `diagrams/` with rendered images, a
  renderer, and a CI staleness check.
- Restructure the documentation into getting started, user guide (concepts,
  how-to guides, troubleshooting), integrations, examples, architecture, Agent
  Skills, security, benchmarks, API reference, and project pages.
- Add `examples/quickstart.py`, kept identical to the README and documentation
  quickstarts by tests, and `scripts/benchmark.py`.
- Add an SQLite storage template to the extension skill, eval starting
  projects, balanced trigger queries, and a skills validation guide.
- Add `examples/openai_compatible.py`, an adapter for any OpenAI-compatible
  chat completions endpoint, opt-in live model tests (`pytest -m live`), and
  `scripts/run_live_evaluation.py`, with an optional CI job keyed on secrets.
- Tighten the discovery prompt: conventional details are optional, and missing
  information the user can supply is asked rather than blocked. Measured live
  readiness rose from 21/24 to 40/40 runs.
- Add `scripts/run_postgres_recovery.py`, which runs the PostgreSQL recovery
  test locally against a disposable Podman or Docker container.
- Record coding-agent evaluations of both Agent Skills, with and without the
  skill.
- Test on Python 3.15 and require 100% line and branch coverage of the whole
  package in CI.
- Add the author email, keywords, classifiers, and documentation, changelog,
  and issue URLs to the package metadata; document installation from PyPI.
