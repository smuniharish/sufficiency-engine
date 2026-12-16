"""Strict integration with AGXAI's actual storage and semantic-artifact APIs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
from abc import abstractmethod
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid5

from agxai import (
    CanonicalEvent,
    DecisionFactor,
    DecisionType,
    Evidence,
    EvidenceType,
    Execution,
    ExecutionContext,
    ExecutionStatus,
    FailureMode,
    HumanInteraction,
    HumanInteractionType,
    InMemoryProvenanceStore,
    InterruptEvent,
    ObservabilityProvider,
    ProvenanceLink,
    ProvenanceStore,
    SemanticArtifact,
    SourceReference,
    StoreFilter,
    XAIConfig,
    XAIPlugin,
    XAIRuntime,
)
from agxai import (
    Decision as XAIDecision,
)
from agxai.core.models import (
    ExceptionEvent,
    ExecutionCompletedEvent,
    ExecutionFailedEvent,
    ExecutionStartedEvent,
)
from pydantic import BaseModel, ConfigDict, Field

from .exceptions import ProvenanceError
from .models import Answer, ClarificationQuestion, Decision, Diagnostic, Requirement
from .persistence import SessionScope


class SemanticArchiveABC(XAIPlugin):
    """An idempotent, scoped archive for the AGXAI semantic artifacts it receives.

    A production implementation must provide durable upserts and reads by
    application, tenant, run, artifact type, and artifact ID.
    """

    @abstractmethod
    async def get(self, artifact_id: UUID, *, context: ExecutionContext) -> SemanticArtifact | None:
        """Read one artifact in its run scope."""

    @abstractmethod
    async def list_run(self, *, context: ExecutionContext) -> Sequence[SemanticArtifact]:
        """Read the semantic artifacts in one run."""

    @abstractmethod
    async def delete_run(self, context: ExecutionContext) -> int:
        """Idempotently delete one run's semantic artifacts and return how many were deleted."""


class InMemorySemanticArchive(SemanticArchiveABC):
    """Copy-isolated AGXAI semantic archive for ephemeral use."""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str, UUID, str, UUID], SemanticArtifact] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _prefix(context: ExecutionContext) -> tuple[str, str, UUID]:
        return context.application_id, context.tenant_id, context.run_id

    async def record(self, artifact: SemanticArtifact) -> None:
        key = (*self._prefix(artifact.context), type(artifact).__name__, artifact.id)
        with self._lock:
            self._items[key] = artifact.model_copy(deep=True)

    async def get(self, artifact_id: UUID, *, context: ExecutionContext) -> SemanticArtifact | None:
        prefix = self._prefix(context)
        with self._lock:
            matches = [
                artifact
                for key, artifact in self._items.items()
                if key[:3] == prefix and key[4] == artifact_id
            ]
            if len(matches) > 1:
                raise LookupError("artifact ID is ambiguous in this run")
            return None if not matches else matches[0].model_copy(deep=True)

    async def list_run(self, *, context: ExecutionContext) -> Sequence[SemanticArtifact]:
        prefix = self._prefix(context)
        with self._lock:
            return tuple(
                artifact.model_copy(deep=True)
                for key, artifact in self._items.items()
                if key[:3] == prefix
            )

    async def delete_run(self, context: ExecutionContext) -> int:
        prefix = self._prefix(context)
        with self._lock:
            keys = [key for key in self._items if key[:3] == prefix]
            for key in keys:
                del self._items[key]
            return len(keys)


class AuditIntent(BaseModel):
    """A serializable outbox item with stable AGXAI records."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution: Execution
    evidence: tuple[Evidence, ...]
    decision: XAIDecision
    requirement_decisions: tuple[XAIDecision, ...] = ()
    links: tuple[ProvenanceLink, ...]
    events: tuple[CanonicalEvent, ...] = ()


class AuditManifest(BaseModel):
    """Expected fingerprints of an assessment's AGXAI records and artifacts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    records: dict[UUID, str] = Field(default_factory=dict)
    artifacts: dict[UUID, str] = Field(default_factory=dict)

    @classmethod
    def from_intent(
        cls, intent: AuditIntent, *, previous: AuditManifest | None = None
    ) -> AuditManifest:
        """Extend a trusted manifest with the records of a prepared audit intent."""
        records = {} if previous is None else dict(previous.records)
        artifacts = {} if previous is None else dict(previous.artifacts)
        new_records = (intent.execution, *intent.events, *intent.links)
        new_artifacts = (*intent.evidence, *intent.requirement_decisions, intent.decision)
        if len({item.id for item in new_records}) != len(new_records) or len(
            {item.id for item in new_artifacts}
        ) != len(new_artifacts):
            raise ProvenanceError("audit intent contains ambiguous record identifiers")
        records.update({item.id: _fingerprint(item) for item in new_records})
        artifacts.update({item.id: _fingerprint(item) for item in new_artifacts})
        if records.keys() & artifacts.keys():
            raise ProvenanceError("audit intent contains ambiguous record identifiers")
        return cls(records=records, artifacts=artifacts)


def _fingerprint(item: BaseModel) -> str:
    payload = {"type": type(item).__name__, "value": item.model_dump(mode="json")}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _intent_matches(actual: AuditIntent, expected: AuditIntent) -> bool:
    def content(item: BaseModel) -> tuple[str, dict[str, object]]:
        value = item.model_dump(mode="json")
        value.pop("timestamp", None)
        if isinstance(item, Execution):
            value.pop("ended_at", None)
        if isinstance(item, InterruptEvent):
            value["interaction"].pop("timestamp", None)
        if isinstance(item, ExecutionFailedEvent):
            value["error"].pop("timestamp", None)
        return type(item).__name__, value

    if (actual.execution.ended_at is None) != (expected.execution.ended_at is None):
        return False
    actual_items = (
        actual.execution,
        *actual.evidence,
        *actual.requirement_decisions,
        actual.decision,
        *actual.links,
        *actual.events,
    )
    expected_items = (
        expected.execution,
        *expected.evidence,
        *expected.requirement_decisions,
        expected.decision,
        *expected.links,
        *expected.events,
    )
    return [content(item) for item in actual_items] == [content(item) for item in expected_items]


class AGXAIAudit:
    """Deliver stable, sanitized assessment records through real AGXAI APIs."""

    def __init__(
        self,
        *,
        store: ProvenanceStore | None = None,
        archive: SemanticArchiveABC | None = None,
        observer: ObservabilityProvider | None = None,
        operation_timeout: float = 10.0,
    ) -> None:
        if (
            isinstance(operation_timeout, bool)
            or not isinstance(operation_timeout, (int, float))
            or not math.isfinite(operation_timeout)
            or operation_timeout <= 0
        ):
            raise ValueError("operation_timeout must be finite and positive")
        self.store = store if store is not None else InMemoryProvenanceStore()
        self.archive = archive if archive is not None else InMemorySemanticArchive()
        if observer is not None and not isinstance(observer, ObservabilityProvider):
            raise TypeError("observer must be an AGXAI observability provider")
        self.observer = observer
        if not isinstance(self.store, ProvenanceStore) or not isinstance(
            self.archive, SemanticArchiveABC
        ):
            raise TypeError("AGXAI requires a provenance store and semantic archive")
        self.operation_timeout = operation_timeout
        self.runtime = XAIRuntime(
            XAIConfig(failure_mode=FailureMode.STRICT, operation_timeout_seconds=operation_timeout)
        )
        self.runtime.plugins.add(self.archive)
        self.runtime.register(self.store)

    def prepare(
        self,
        *,
        scope: SessionScope,
        run_id: UUID,
        assessment_id: UUID,
        started_at: datetime,
        step: int,
        action: str,
        requirements: Sequence[Requirement],
        terminal: bool,
        source_references: tuple[UUID, ...] = (),
        questions: Sequence[ClarificationQuestion] = (),
        answers: Sequence[Answer] = (),
        decisions: Sequence[Decision] = (),
        previous_requirement_decisions: Mapping[UUID, UUID] | None = None,
        previous_aggregate_id: UUID | None = None,
        audited_interaction_ids: Collection[UUID] = (),
        rejected_response_steps: Sequence[int] = (),
        previous_sequence: int = 0,
    ) -> AuditIntent:
        """Prepare replayable AGXAI models without raw task or answer contents."""
        if action not in {
            "pending",
            "answered",
            "sufficient",
            "insufficient",
            "cancelled",
            "iteration_limit_reached",
            "failed",
        }:
            raise ValueError("unsupported audit action")
        context = ExecutionContext(
            application_id=scope.application_id,
            tenant_id=scope.tenant_id,
            graph_id="sufficiency-engine",
            run_id=run_id,
            thread_id=scope.session_id,
        )
        status = ExecutionStatus.RUNNING
        if terminal:
            status = (
                ExecutionStatus.FAILED
                if action == "failed"
                else ExecutionStatus.CANCELLED
                if action == "cancelled"
                else ExecutionStatus.COMPLETED
            )
        execution = Execution(
            id=uuid5(run_id, "execution"),
            context=context,
            status=status,
            started_at=started_at,
            ended_at=datetime.now(UTC) if terminal else None,
        )
        input_id = uuid5(assessment_id, "task-input")
        evidence_ids = {input_id}
        source_by_evidence = {
            uuid5(assessment_id, f"source:{source_id}"): source_id
            for source_id in source_references
        }
        answer_by_evidence = {
            uuid5(assessment_id, f"answer-evidence:{answer.id}"): answer for answer in answers
        }
        evidence_ids.update(source_by_evidence)
        evidence_ids.update(answer_by_evidence)
        for requirement in requirements:
            evidence_ids.update(requirement.source_evidence_ids)
        evidence: list[Evidence] = []
        for evidence_id in sorted(evidence_ids, key=str):
            answer = answer_by_evidence.get(evidence_id)
            source_id = (
                source_by_evidence[evidence_id]
                if evidence_id in source_by_evidence
                else answer.id
                if answer is not None
                else evidence_id
            )
            source_type = (
                "application_reference"
                if evidence_id in source_by_evidence
                else "clarification_answer"
                if answer is not None
                else "supplied_information"
            )
            metadata = {"assessment_id": str(assessment_id)}
            if answer is not None:
                metadata.update(
                    requirement_id=str(answer.requirement_id),
                    question_id=str(answer.question_id),
                    validation_status=answer.status.value,
                )
            evidence.append(
                Evidence(
                    id=evidence_id,
                    evidence_type=EvidenceType.STATE,
                    context=context,
                    source=SourceReference(source_id=source_id, source_type=source_type),
                    metadata=metadata,
                )
            )
        decision_id = uuid5(assessment_id, f"decision:{step}:{action}")
        decision = XAIDecision(
            id=decision_id,
            context=context,
            decision_type=DecisionType.CUSTOM,
            selected_action=action,
            evidence_ids=list(sorted(evidence_ids, key=str)),
            metadata={
                "assessment_id": str(assessment_id),
                "step": step,
                "requirement_count": len(requirements),
                "blocking_count": sum(requirement.blocking for requirement in requirements),
            },
        )
        links: list[ProvenanceLink] = []

        def link(source_id: UUID, target_id: UUID, relation: str) -> None:
            links.append(
                ProvenanceLink(
                    id=uuid5(assessment_id, f"link:{source_id}:{target_id}:{relation}"),
                    source_id=source_id,
                    target_id=target_id,
                    relation=relation,
                    context=context,
                )
            )

        for evidence_id in sorted(evidence_ids, key=str):
            link(evidence_id, decision_id, "considered")
        requirement_decisions: list[XAIDecision] = []
        decision_by_requirement: dict[UUID, UUID] = {}
        previous = previous_requirement_decisions or {}
        for requirement in requirements:
            requirement_decision_id = uuid5(
                assessment_id, f"requirement-decision:{step}:{action}:{requirement.id}"
            )
            decision_by_requirement[requirement.id] = requirement_decision_id
            inactive = requirement.lifecycle.value in {"superseded", "retired"}
            outcome = (
                "inactive" if inactive else "block" if requirement.blocking else "non_blocking"
            )
            rationale = (
                f"{requirement.classification.value} requirement is {requirement.status.value}; "
                f"policy outcome is {outcome}."
            )
            latest = next(
                (
                    item
                    for item in reversed(decisions)
                    if item.id == uuid5(assessment_id, f"necessity:{step}:{requirement.id}")
                ),
                None,
            )
            requirement_decisions.append(
                XAIDecision(
                    id=requirement_decision_id,
                    context=context,
                    decision_type=DecisionType.CUSTOM,
                    selected_action=outcome,
                    evidence_ids=requirement.source_evidence_ids,
                    factors=(
                        DecisionFactor(
                            name="readiness_policy",
                            value=rationale,
                            evidence_ids=requirement.source_evidence_ids,
                        ),
                    ),
                    metadata={
                        "assessment_id": str(assessment_id),
                        "requirement_id": str(requirement.id),
                        "classification": requirement.classification.value,
                        "status": requirement.status.value,
                        "lifecycle": requirement.lifecycle.value,
                        "blocking": requirement.blocking,
                        "necessity": latest.action.value
                        if latest is not None
                        else "must_block"
                        if requirement.blocking
                        else "not_needed",
                        "step": step,
                    },
                )
            )
            link(requirement.id, requirement_decision_id, "assessed_requirement")
            for evidence_id in requirement.source_evidence_ids:
                link(evidence_id, requirement_decision_id, "supported_by")
            for ancestor in (requirement.id, *requirement.parent_ids):
                prior = previous.get(ancestor)
                if prior is not None and prior != requirement_decision_id:
                    link(prior, requirement_decision_id, "reassessed_from")
            link(requirement_decision_id, decision_id, "aggregated")
        if previous_aggregate_id is not None and previous_aggregate_id != decision_id:
            link(previous_aggregate_id, decision_id, "reassessed_from")
        events: list[CanonicalEvent] = [
            ExecutionStartedEvent(
                id=uuid5(run_id, "execution.started"),
                context=context,
                timestamp=started_at,
                sequence=0,
            )
        ]
        sequence = previous_sequence
        recorded = set(audited_interaction_ids)
        for answer in answers:
            event_id = uuid5(answer.id, f"validation:{answer.status.value}")
            if event_id in recorded:
                continue
            sequence += 1
            interaction = HumanInteraction(
                id=uuid5(event_id, "interaction"),
                context=context,
                interaction_type=HumanInteractionType.RESUME,
                request_reference=str(answer.question_id),
                response_reference=str(answer.id),
                metadata={
                    "assessment_id": str(assessment_id),
                    "requirement_id": str(answer.requirement_id),
                    "validation_status": answer.status.value,
                },
            )
            events.append(
                InterruptEvent(
                    id=event_id, context=context, sequence=sequence, interaction=interaction
                )
            )
            link(answer.question_id, event_id, "answered")
            link(event_id, uuid5(assessment_id, f"answer-evidence:{answer.id}"), "recorded_answer")
        for rejected_step in rejected_response_steps:
            event_id = uuid5(assessment_id, f"invalid-response:{rejected_step}")
            if event_id in recorded:
                continue
            sequence += 1
            interaction = HumanInteraction(
                id=uuid5(event_id, "interaction"),
                context=context,
                interaction_type=HumanInteractionType.RESUME,
                metadata={
                    "assessment_id": str(assessment_id),
                    "validation_status": "invalid",
                    "step": rejected_step,
                },
            )
            events.append(
                InterruptEvent(
                    id=event_id, context=context, sequence=sequence, interaction=interaction
                )
            )
        for question in questions:
            event_id = uuid5(question.id, "question-created")
            if event_id in recorded:
                continue
            sequence += 1
            interaction = HumanInteraction(
                id=uuid5(event_id, "interaction"),
                context=context,
                interaction_type=HumanInteractionType.INTERRUPT,
                request_reference=str(question.id),
                metadata={
                    "assessment_id": str(assessment_id),
                    "requirement_ids": [str(item) for item in question.requirement_ids],
                },
            )
            events.append(
                InterruptEvent(
                    id=event_id, context=context, sequence=sequence, interaction=interaction
                )
            )
            for requirement_id in question.requirement_ids:
                try:
                    requirement_decision = decision_by_requirement[requirement_id]
                except KeyError as exc:
                    raise ProvenanceError("question references an unknown requirement") from exc
                link(requirement_decision, question.id, "clarified_by")
            link(question.id, event_id, "recorded_question")
        if terminal:
            sequence += 1
            event_id = uuid5(run_id, f"execution.finished:{step}:{action}")
            if status in {ExecutionStatus.FAILED, ExecutionStatus.CANCELLED}:
                error = ExceptionEvent(
                    id=uuid5(event_id, "error"),
                    context=context,
                    exception_type="AssessmentFailed"
                    if status is ExecutionStatus.FAILED
                    else "AssessmentCancelled",
                    message="Assessment failed"
                    if status is ExecutionStatus.FAILED
                    else "Cancelled",
                )
                events.append(
                    ExecutionFailedEvent(
                        id=event_id, context=context, sequence=sequence, error=error
                    )
                )
            else:
                events.append(
                    ExecutionCompletedEvent(id=event_id, context=context, sequence=sequence)
                )
        return AuditIntent(
            execution=execution,
            evidence=tuple(evidence),
            decision=decision,
            requirement_decisions=tuple(requirement_decisions),
            links=tuple(links),
            events=tuple(events),
        )

    async def commit(self, intent: AuditIntent, *, scope: SessionScope) -> tuple[Diagnostic, ...]:
        """Deliver an outbox item; replay is safe only with conforming stores.

        A failure can happen after a write has committed. The caller must keep
        the intent and reconcile or retry it; no cross-system transaction is
        implied.
        """
        context = intent.execution.context
        if (
            context.application_id != scope.application_id
            or context.tenant_id != scope.tenant_id
            or context.thread_id != scope.session_id
            or any(
                item.context != context
                for item in (
                    *intent.evidence,
                    intent.decision,
                    *intent.requirement_decisions,
                    *intent.links,
                    *intent.events,
                )
            )
        ):
            raise ProvenanceError("audit intent does not match the session scope")
        try:
            async with asyncio.timeout(self.operation_timeout):
                await self.store.write(intent.execution)
                for event in intent.events:
                    await self.store.write(event)
                for evidence in intent.evidence:
                    await self.archive.record(evidence)
                for requirement_decision in intent.requirement_decisions:
                    await self.archive.record(requirement_decision)
                await self.archive.record(intent.decision)
                for link in intent.links:
                    await self.store.write(link)
        except Exception as exc:
            raise ProvenanceError("required AGXAI provenance write failed") from exc
        if self.observer is not None:
            try:
                async with asyncio.timeout(self.operation_timeout):
                    for event in intent.events:
                        await self.observer.emit(event)
            except Exception:
                return (
                    Diagnostic(
                        code="telemetry_error",
                        message="An AGXAI observability provider failed to emit an event.",
                    ),
                )
        return ()

    async def _verify_unstarted(
        self, *, scope: SessionScope, run_id: UUID, assessment_id: UUID
    ) -> None:
        context = ExecutionContext(
            application_id=scope.application_id,
            tenant_id=scope.tenant_id,
            graph_id="sufficiency-engine",
            run_id=run_id,
            thread_id=scope.session_id,
        )
        try:
            async with asyncio.timeout(self.operation_timeout):
                query = StoreFilter(
                    application_id=scope.application_id,
                    tenant_id=scope.tenant_id,
                    run_id=run_id,
                    limit=1,
                )
                async for _ in self.store.query(query):
                    raise ProvenanceError("unstarted assessment already has provenance")
                if await self.archive.get(uuid5(assessment_id, "task-input"), context=context):
                    raise ProvenanceError("unstarted assessment already has provenance")
        except ProvenanceError:
            raise
        except Exception as exc:
            raise ProvenanceError("required AGXAI provenance verification failed") from exc

    async def verify(
        self,
        *,
        scope: SessionScope,
        run_id: UUID,
        assessment_id: UUID,
        evidence_ids: Sequence[UUID],
        decision_ids: Sequence[UUID],
        link_ids: Sequence[UUID],
        interaction_ids: Collection[UUID],
        terminal_action: str | None,
        manifest: AuditManifest | None = None,
        pending: AuditIntent | None = None,
        started_at: datetime | None = None,
        step: int | None = None,
        state_commitment: str | None = None,
    ) -> None:
        """Verify a trusted intent manifest against the scoped AGXAI stores.

        Build and persist the manifest from prepared intents, not from records
        read back from an untrusted store. Verification fails without it.
        """
        if manifest is None:
            raise ProvenanceError("saved assessment has no provenance integrity manifest")
        semantic_ids = (*evidence_ids, *decision_ids)
        record_ids = (
            uuid5(run_id, "execution"),
            uuid5(run_id, "execution.started"),
            *link_ids,
            *interaction_ids,
        )
        if terminal_action is not None:
            if step is None:
                raise ProvenanceError("saved assessment has incomplete provenance references")
            record_ids += (uuid5(run_id, f"execution.finished:{step}:{terminal_action}"),)
        if len(set(semantic_ids)) != len(semantic_ids) or len(set(record_ids)) != len(record_ids):
            raise ProvenanceError("saved assessment has ambiguous provenance references")
        if semantic_ids:
            if (
                not evidence_ids
                or not decision_ids
                or not link_ids
                or set(manifest.artifacts) != set(semantic_ids)
                or set(manifest.records) != set(record_ids)
            ):
                raise ProvenanceError("saved assessment has incomplete provenance references")
        elif manifest.artifacts or manifest.records or pending is None:
            raise ProvenanceError("saved assessment has incomplete provenance references")
        pending_manifest = AuditManifest.from_intent(pending) if pending else AuditManifest()
        context = ExecutionContext(
            application_id=scope.application_id,
            tenant_id=scope.tenant_id,
            graph_id="sufficiency-engine",
            run_id=run_id,
            thread_id=scope.session_id,
        )
        semantic: dict[UUID, type[Evidence | XAIDecision]] = {
            **dict.fromkeys(evidence_ids, Evidence),
            **dict.fromkeys(decision_ids, XAIDecision),
        }
        try:
            async with asyncio.timeout(self.operation_timeout):
                for artifact_id in manifest.artifacts.keys() | pending_manifest.artifacts.keys():
                    artifact = await self.archive.get(artifact_id, context=context)
                    expected_hash = manifest.artifacts.get(artifact_id)
                    pending_hash = pending_manifest.artifacts.get(artifact_id)
                    if artifact is None:
                        if expected_hash is not None:
                            raise ProvenanceError("saved assessment provenance is missing")
                        continue
                    expected = semantic.get(artifact.id)
                    if (
                        (expected is not None and not isinstance(artifact, expected))
                        or artifact.context != context
                        or artifact.metadata.get("assessment_id") != str(assessment_id)
                        or _fingerprint(artifact) not in {expected_hash, pending_hash}
                        or (
                            decision_ids
                            and artifact.id == decision_ids[-1]
                            and (
                                not isinstance(artifact, XAIDecision)
                                or (
                                    terminal_action is not None
                                    and artifact.selected_action != terminal_action
                                )
                                or (
                                    state_commitment is not None
                                    and artifact.metadata.get("state_commitment")
                                    != state_commitment
                                )
                            )
                        )
                    ):
                        raise ProvenanceError("saved assessment provenance does not match")
                expected_artifacts = manifest.artifacts.keys() | pending_manifest.artifacts.keys()
                for artifact in await self.archive.list_run(context=context):
                    if artifact.id not in expected_artifacts:
                        raise ProvenanceError("saved assessment provenance has unexpected records")
                seen: set[UUID] = set()
                offset = 0
                while True:
                    count = 0
                    query = StoreFilter(
                        application_id=scope.application_id,
                        tenant_id=scope.tenant_id,
                        run_id=run_id,
                        limit=128,
                        offset=offset,
                    )
                    async for record in self.store.query(query):
                        count += 1
                        if count > query.limit:
                            raise ProvenanceError("provenance pagination exceeded its limit")
                        expected_hash = manifest.records.get(record.id)
                        pending_hash = pending_manifest.records.get(record.id)
                        if expected_hash is None and pending_hash is None:
                            raise ProvenanceError(
                                "saved assessment provenance has unexpected records"
                            )
                        if record.id in seen:
                            raise ProvenanceError("saved assessment provenance is ambiguous")
                        seen.add(record.id)
                        if record.context != context or _fingerprint(record) not in {
                            expected_hash,
                            pending_hash,
                        }:
                            raise ProvenanceError("saved assessment provenance does not match")
                        if isinstance(record, Execution) and pending is None:
                            expected_status = (
                                ExecutionStatus.RUNNING
                                if terminal_action is None
                                else ExecutionStatus.FAILED
                                if terminal_action == "failed"
                                else ExecutionStatus.CANCELLED
                                if terminal_action == "cancelled"
                                else ExecutionStatus.COMPLETED
                            )
                            if (
                                record.status is not expected_status
                                or (record.ended_at is None) != (terminal_action is None)
                                or (started_at is not None and record.started_at != started_at)
                            ):
                                raise ProvenanceError("saved assessment provenance does not match")
                    if count == 0:
                        break
                    offset += count
                    await asyncio.sleep(0)
                if manifest.records.keys() - seen:
                    raise ProvenanceError("saved assessment provenance is missing")
        except ProvenanceError:
            raise
        except LookupError as exc:
            raise ProvenanceError("saved assessment provenance is ambiguous") from exc
        except Exception as exc:
            raise ProvenanceError("required AGXAI provenance verification failed") from exc

    async def delete_run(self, context: ExecutionContext) -> None:
        """Delete both AGXAI store and archive records for one run."""
        try:
            async with asyncio.timeout(self.operation_timeout):
                await self.store.delete_run(context)
                await self.archive.delete_run(context)
        except Exception as exc:
            raise ProvenanceError("AGXAI provenance deletion failed") from exc
