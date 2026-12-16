import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

import pytest
from agxai import Decision as XAIDecision
from agxai import (
    Evidence,
    Execution,
    ExecutionContext,
    ExecutionStatus,
    ExplanationContext,
    InMemoryProvenanceStore,
    LineageQuery,
    RecordLookup,
    StoreFilter,
)
from hypothesis import given
from hypothesis import strategies as st
from pydantic import JsonValue, ValidationError

from sufficiency_engine import (
    AcquireSessionRequest,
    AuditConfig,
    CommitAuditRequest,
    DeleteStoredSessionRequest,
    PrepareAuditRequest,
    ReleaseSessionRequest,
    RenewSessionRequest,
    SaveSessionRequest,
    VerifyAuditRequest,
)
from sufficiency_engine._state import AssessmentState
from sufficiency_engine.exceptions import ProvenanceError, SessionConflictError
from sufficiency_engine.models import (
    Answer,
    AnswerStatus,
    ClarificationQuestion,
    Requirement,
    RequirementClassification,
    RequirementStatus,
)
from sufficiency_engine.persistence import InMemoryPersistence, SessionScope
from sufficiency_engine.provenance import (
    AGXAIAudit,
    AuditManifest,
    InMemorySemanticArchive,
    _fingerprint,
)


def scope(tenant="tenant", session="session"):
    return SessionScope(application_id="app", tenant_id=tenant, session_id=session)


def assessment_state(task):
    return AssessmentState(
        schema_version=3,
        scope=scope(),
        task=task,
        source_references=(),
        assessment_id=uuid4(),
        run_id=uuid4(),
        started_at=datetime.now(UTC),
        phase="discover",
        audit_integrity_key="0" * 64,
        integrity_key_id=None,
    )


@given(st.text(max_size=200))
def test_assessment_state_round_trips_without_changing_identity(task):
    state = assessment_state(task)
    restored = AssessmentState.model_validate_json(state.model_dump_json())
    assert restored == state
    assert restored.assessment_id == state.assessment_id
    assert restored.run_id == state.run_id


def test_legacy_state_with_invalid_answers_fails_validation():
    state = assessment_state("Deploy").model_dump(mode="json")
    state.pop("unresolved_contradictions")
    state["answers"] = None
    with pytest.raises(ValidationError):
        AssessmentState.model_validate(state)


async def test_storage_is_scoped_revision_checked_and_copy_isolated():
    store = InMemoryPersistence()
    claim = await store.acquire(
        AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=60)
    )
    original: dict[str, JsonValue] = {"nested": {"items": [0, "no"]}}
    saved = await store.save(
        SaveSessionRequest(scope=scope(), state=original, expected_revision=None, claim=claim)
    )
    nested = original["nested"]
    assert isinstance(nested, dict)
    items = nested["items"]
    assert isinstance(items, list)
    items.append("changed")
    detached = saved.model_dump(mode="json")["state"]
    detached["nested"]["items"].append("also changed")
    loaded = await store.load(scope())
    assert loaded is not None
    assert loaded.model_dump(mode="json")["state"] == {"nested": {"items": [0, "no"]}}
    assert await store.load(scope("other")) is None
    with pytest.raises(SessionConflictError, match="revision"):
        await store.save(
            SaveSessionRequest(scope=scope(), state={}, expected_revision=None, claim=claim)
        )
    with pytest.raises(ValidationError, match="finite JSON"):
        await store.save(
            SaveSessionRequest(
                scope=scope(), state={"invalid": float("nan")}, expected_revision=1, claim=claim
            )
        )
    updated = await store.save(
        SaveSessionRequest(scope=scope(), state={"ok": True}, expected_revision=1, claim=claim)
    )
    assert updated.revision == 2
    await store.delete(DeleteStoredSessionRequest(scope=scope(), expected_revision=2, claim=claim))
    await store.release(ReleaseSessionRequest(scope=scope(), claim=claim))
    assert await store.load(scope()) is None


async def test_claims_reject_concurrent_writers_and_recover_after_expiry(monkeypatch):
    store = InMemoryPersistence()
    clock = [100.0]
    monkeypatch.setattr("sufficiency_engine.persistence.time.monotonic", lambda: clock[0])
    first = await store.acquire(
        AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=2)
    )
    with pytest.raises(SessionConflictError):
        await store.acquire(AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=2))
    clock[0] = 103.0
    second = await store.acquire(
        AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=2)
    )
    assert second.fence > first.fence
    with pytest.raises(SessionConflictError):
        await store.save(
            SaveSessionRequest(scope=scope(), state={}, expected_revision=None, claim=first)
        )
    await store.release(ReleaseSessionRequest(scope=scope(), claim=first))
    await store.renew(RenewSessionRequest(scope=scope(), claim=second, lease_seconds=2))
    await store.save(
        SaveSessionRequest(scope=scope(), state={}, expected_revision=None, claim=second)
    )


async def test_parallel_claims_have_exactly_one_writer():
    store = InMemoryPersistence()
    results = await asyncio.gather(
        *(
            store.acquire(AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=60))
            for _ in range(10)
        ),
        return_exceptions=True,
    )
    assert sum(not isinstance(result, BaseException) for result in results) == 1
    assert sum(isinstance(result, SessionConflictError) for result in results) == 9


def intent(audit, item=None):
    requirement = item or Requirement(
        key="platform", description="Platform", classification=RequirementClassification.MANDATORY
    )
    return audit.prepare(
        PrepareAuditRequest(
            scope=scope(),
            run_id=uuid4(),
            assessment_id=uuid4(),
            started_at=datetime.now(UTC),
            step=0,
            action="insufficient",
            requirements=[requirement],
            terminal=True,
        )
    )


def verification_arguments(pending):
    return {
        "scope": scope(),
        "run_id": pending.execution.context.run_id,
        "assessment_id": UUID(str(pending.decision.metadata["assessment_id"])),
        "evidence_ids": tuple(item.id for item in pending.evidence),
        "decision_ids": (*(item.id for item in pending.requirement_decisions), pending.decision.id),
        "link_ids": tuple(item.id for item in pending.links),
        "interaction_ids": tuple[UUID, ...](),
        "terminal_action": "insufficient",
        "manifest": AuditManifest().extend(pending),
        "step": 0,
    }


@pytest.mark.parametrize("collision", ["records", "artifacts", "cross-type"])
def test_manifest_rejects_ambiguous_intent_identifiers(collision):
    pending = intent(AGXAIAudit(AuditConfig()))
    if collision == "records":
        pending = pending.model_copy(update={"links": (*pending.links, pending.links[0])})
    elif collision == "artifacts":
        pending = pending.model_copy(update={"evidence": (*pending.evidence, pending.evidence[0])})
    else:
        pending = pending.model_copy(
            update={
                "execution": pending.execution.model_copy(update={"id": pending.evidence[0].id})
            }
        )
    with pytest.raises(ProvenanceError, match="ambiguous"):
        AuditManifest().extend(pending)


@pytest.mark.parametrize(
    "problem",
    [
        "no-manifest",
        "no-step",
        "no-evidence",
        "no-decision",
        "incomplete-artifacts",
        "incomplete-records",
        "empty",
        "duplicate-record-id",
        "state-commitment",
        "start-time",
    ],
)
async def test_provenance_verification_rejects_invalid_expectations(problem):
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    evidence_ids: tuple[UUID, ...] = tuple(item.id for item in pending.evidence)
    decision_ids: tuple[UUID, ...] = (
        *(item.id for item in pending.requirement_decisions),
        pending.decision.id,
    )
    link_ids: tuple[UUID, ...] = tuple(item.id for item in pending.links)
    full_manifest = AuditManifest().extend(pending)
    manifest: AuditManifest | None = full_manifest
    step: int | None = 0
    commitment: str | None = None
    started_at: datetime | None = None
    if problem == "no-manifest":
        manifest = None
    elif problem == "no-step":
        step = None
    elif problem == "no-evidence":
        evidence_ids = ()
    elif problem == "no-decision":
        decision_ids = ()
    elif problem == "incomplete-artifacts":
        manifest = full_manifest.model_copy(update={"artifacts": {}})
    elif problem == "incomplete-records":
        manifest = full_manifest.model_copy(update={"records": {}})
    elif problem == "empty":
        evidence_ids, decision_ids, link_ids, manifest = (), (), (), AuditManifest()
    elif problem == "duplicate-record-id":
        link_ids = (pending.execution.id, *link_ids)
    elif problem == "state-commitment":
        commitment = "not-the-recorded-commitment"
    else:
        started_at = pending.execution.started_at + timedelta(seconds=1)
    error = ValidationError if problem == "no-manifest" else ProvenanceError
    with pytest.raises(error):
        await audit.verify(
            VerifyAuditRequest(
                scope=scope(),
                run_id=pending.execution.context.run_id,
                assessment_id=UUID(str(pending.decision.metadata["assessment_id"])),
                evidence_ids=evidence_ids,
                decision_ids=decision_ids,
                link_ids=link_ids,
                interaction_ids=(),
                terminal_action="insufficient",
                manifest=manifest,  # type: ignore[bad-argument-type]
                step=step,
                started_at=started_at,
                state_commitment=commitment,
            )
        )


@pytest.mark.parametrize("problem", ["execution-status", "terminal-action", "artifact-type"])
async def test_provenance_verification_rejects_semantically_inconsistent_intent(problem):
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    if problem == "execution-status":
        pending = pending.model_copy(
            update={
                "execution": pending.execution.model_copy(update={"status": ExecutionStatus.FAILED})
            }
        )
    elif problem == "terminal-action":
        pending = pending.model_copy(
            update={
                "decision": pending.decision.model_copy(update={"selected_action": "sufficient"})
            }
        )
    else:
        wrong_type = pending.evidence[0].model_copy(update={"id": pending.decision.id})
        with pytest.raises(ValidationError, match="decision"):
            pending.model_copy(update={"decision": wrong_type})
        fields = {name: getattr(pending, name) for name in type(pending).model_fields}
        pending = type(pending).model_construct(**{**fields, "decision": wrong_type})
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    with pytest.raises(ProvenanceError, match="does not match"):
        await audit.verify(VerifyAuditRequest(**verification_arguments(pending)))


@pytest.mark.parametrize("target", ["store", "archive"])
async def test_unexpected_record_in_the_assessment_run_is_rejected(target):
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    if target == "store":
        await audit.store.write(pending.execution.model_copy(update={"id": uuid4()}))
    else:
        await audit.archive.record(pending.evidence[0].model_copy(update={"id": uuid4()}))
    with pytest.raises(ProvenanceError, match="unexpected records"):
        await audit.verify(VerifyAuditRequest(**verification_arguments(pending)))


async def test_records_of_another_run_in_the_same_store_are_ignored():
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    await audit.commit(CommitAuditRequest(intent=intent(audit), scope=scope()))
    await audit.verify(VerifyAuditRequest(**verification_arguments(pending)))


async def test_provenance_verification_rejects_a_store_that_exceeds_page_limit():
    class OversizedPageStore(InMemoryProvenanceStore):
        extra: tuple[Execution, ...] = ()

        async def query(self, query):
            for item in self.extra[: query.limit + 1]:
                yield item

    store = OversizedPageStore()
    audit = AGXAIAudit(AuditConfig(store=store))
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    store.extra = tuple(pending.execution.model_copy(update={"id": uuid4()}) for _ in range(129))
    arguments = verification_arguments(pending)
    manifest = arguments["manifest"]
    arguments["interaction_ids"] = tuple(item.id for item in store.extra)
    arguments["manifest"] = manifest.model_copy(
        update={
            "records": {
                **manifest.records,
                **{item.id: _fingerprint(item) for item in store.extra},
            }
        }
    )
    with pytest.raises(ProvenanceError, match="pagination"):
        await audit.verify(VerifyAuditRequest(**arguments))


async def test_unstarted_verification_surfaces_archive_failure():
    class UnavailableArchive(InMemorySemanticArchive):
        async def get(self, request):
            raise RuntimeError("private storage details")

    audit = AGXAIAudit(AuditConfig(archive=UnavailableArchive()))
    with pytest.raises(ProvenanceError, match="verification failed") as raised:
        await audit._verify_unstarted(scope=scope(), run_id=uuid4(), assessment_id=uuid4())
    assert "private" not in str(raised.value)


async def test_real_agxai_artifacts_lineage_explanation_and_idempotent_replay():
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    context = pending.execution.context
    artifacts = await audit.archive.list_run(context=context)
    assert len(artifacts) == len(pending.evidence) + len(pending.requirement_decisions) + 1
    assert isinstance(
        await audit.archive.get(
            RecordLookup(entity_id=str(pending.evidence[0].id), context=context)
        ),
        Evidence,
    )
    decision = await audit.archive.get(
        RecordLookup(entity_id=str(pending.decision.id), context=context)
    )
    assert isinstance(decision, XAIDecision)
    parents = await audit.store.parents(
        RecordLookup(entity_id=str(pending.decision.id), context=context)
    )
    assert {link.source_id for link in parents} == {
        *decision.evidence_ids,
        *(item.id for item in pending.requirement_decisions),
    }
    lineage = await audit.store.lineage(LineageQuery(entity_id=str(decision.id), context=context))
    assert len(lineage) == len(pending.links)
    explanation = await audit.runtime.explain(
        ExplanationContext(
            execution=pending.execution,
            decision=decision,
            evidence=tuple(item for item in artifacts if isinstance(item, Evidence)),
        )
    )
    assert explanation.context.run_id == context.run_id
    other_tenant = context.model_copy(update={"tenant_id": "other"})
    assert not await audit.archive.list_run(context=other_tenant)
    assert not await audit.store.parents(
        RecordLookup(entity_id=str(decision.id), context=other_tenant)
    )
    await audit.delete_run(context)
    assert not await audit.archive.list_run(context=context)
    assert not await audit.store.parents(RecordLookup(entity_id=str(decision.id), context=context))


async def test_repeated_answer_slots_keep_distinct_stable_evidence_and_validation():
    audit = AGXAIAudit(AuditConfig())
    assessment_id = uuid4()
    requirement_id = uuid4()
    question = ClarificationQuestion(
        requirement_ids=(requirement_id,), text="Private question", reason="Private reason"
    )
    first = Answer(
        question_id=question.id,
        requirement_id=requirement_id,
        value="Private first answer",
        status=AnswerStatus.VALID,
    )
    second = Answer(
        question_id=question.id,
        requirement_id=requirement_id,
        value="Private second answer",
        status=AnswerStatus.CONTRADICTORY,
    )
    first_evidence = uuid5(assessment_id, f"answer-evidence:{first.id}")
    second_evidence = uuid5(assessment_id, f"answer-evidence:{second.id}")
    requirement = Requirement(
        id=requirement_id,
        key="platform",
        description="Private requirement",
        classification=RequirementClassification.MANDATORY,
        status=RequirementStatus.AVAILABLE,
        source_evidence_ids=(first_evidence,),
    )
    pending = audit.prepare(
        PrepareAuditRequest(
            scope=scope(),
            run_id=uuid4(),
            assessment_id=assessment_id,
            started_at=datetime.now(UTC),
            step=1,
            action="insufficient",
            requirements=[requirement],
            questions=[question],
            answers=[first, second],
            terminal=True,
        )
    )
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    context = pending.execution.context
    for evidence_id, answer in ((first_evidence, first), (second_evidence, second)):
        evidence = await audit.archive.get(
            RecordLookup(entity_id=str(evidence_id), context=context)
        )
        assert isinstance(evidence, Evidence) and evidence.source is not None
        assert evidence.source.source_id == answer.id
        assert evidence.metadata["validation_status"] == answer.status.value
    assert first_evidence != second_evidence
    assert pending.requirement_decisions[0].evidence_ids == (first_evidence,)
    serialized = pending.model_dump_json()
    assert "Private" not in serialized


def test_audit_rejects_a_question_without_a_known_requirement():
    audit = AGXAIAudit(AuditConfig())
    question = ClarificationQuestion(requirement_ids=(uuid4(),), text="Question", reason="Reason")
    with pytest.raises(ProvenanceError, match="unknown requirement"):
        audit.prepare(
            PrepareAuditRequest(
                scope=scope(),
                run_id=uuid4(),
                assessment_id=uuid4(),
                started_at=datetime.now(UTC),
                step=0,
                action="pending",
                requirements=[],
                questions=[question],
                terminal=False,
            )
        )


async def test_provenance_verification_checks_identity_type_and_unrelated_artifacts():
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    context = pending.execution.context
    evidence_ids = tuple(item.id for item in pending.evidence)
    link_ids = tuple(item.id for item in pending.links)

    async def verify(evidence: tuple[UUID, ...], links: tuple[UUID, ...]) -> None:
        await audit.verify(
            VerifyAuditRequest(
                scope=scope(),
                run_id=context.run_id,
                assessment_id=UUID(str(pending.decision.metadata["assessment_id"])),
                evidence_ids=evidence,
                decision_ids=(
                    *(item.id for item in pending.requirement_decisions),
                    pending.decision.id,
                ),
                link_ids=links,
                interaction_ids=(),
                terminal_action="insufficient",
                manifest=AuditManifest().extend(pending),
                step=0,
            )
        )

    with pytest.raises(ProvenanceError, match="incomplete"):
        await verify(evidence_ids, ())
    with pytest.raises(ProvenanceError, match="ambiguous"):
        await verify((pending.decision.id,), link_ids)

    unrelated = pending.evidence[0].model_copy(update={"id": uuid4()})
    await audit.archive.record(unrelated)
    with pytest.raises(ProvenanceError, match="unexpected records"):
        await verify(evidence_ids, link_ids)
    await audit.archive.delete_run(context)
    for artifact in (*pending.evidence, *pending.requirement_decisions, pending.decision):
        await audit.archive.record(artifact)
    await verify(evidence_ids, link_ids)

    duplicate = pending.evidence[0].model_copy(update={"id": pending.decision.id})
    await audit.archive.record(duplicate)
    with pytest.raises(ProvenanceError, match="ambiguous"):
        await verify(evidence_ids, link_ids)
    await audit.archive.delete_run(context)
    for artifact in (*pending.evidence, *pending.requirement_decisions, pending.decision):
        await audit.archive.record(artifact)

    records = [
        record
        async for record in audit.store.query(
            StoreFilter(
                application_id=context.application_id,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
            )
        )
    ]
    link_id = pending.links[0].id
    await audit.store.delete_run(context)
    for record in records:
        if record.id != link_id:
            await audit.store.write(record)
    await audit.store.write(pending.execution.model_copy(update={"id": link_id}))
    with pytest.raises(ProvenanceError, match="does not match"):
        await verify(evidence_ids, link_ids)


async def test_provenance_verification_surfaces_store_read_failure():
    class UnavailableArchive(InMemorySemanticArchive):
        async def get(self, request):
            raise RuntimeError("private storage details")

    audit = AGXAIAudit(AuditConfig(archive=UnavailableArchive()))
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    with pytest.raises(ProvenanceError, match="verification failed") as raised:
        await audit.verify(
            VerifyAuditRequest(
                scope=scope(),
                run_id=pending.execution.context.run_id,
                assessment_id=UUID(str(pending.decision.metadata["assessment_id"])),
                evidence_ids=tuple(item.id for item in pending.evidence),
                decision_ids=(
                    *(item.id for item in pending.requirement_decisions),
                    pending.decision.id,
                ),
                link_ids=tuple(item.id for item in pending.links),
                interaction_ids=(),
                terminal_action="insufficient",
                manifest=AuditManifest().extend(pending),
                step=0,
            )
        )
    assert "private" not in str(raised.value)


@pytest.mark.parametrize("duplicate", [False, True])
async def test_provenance_verification_reads_short_pages_and_detects_late_duplicates(duplicate):
    class ShortPageStore(InMemoryProvenanceStore):
        duplicate_at = -1
        offsets: list[int]

        def __init__(self):
            super().__init__()
            self.offsets = []
            self.extra = None

        async def query(self, query):
            self.offsets.append(query.offset)
            if query.offset == self.duplicate_at and self.extra is not None:
                yield self.extra
                return
            short_page = StoreFilter(
                application_id=query.application_id,
                tenant_id=query.tenant_id,
                run_id=query.run_id,
                limit=2,
                offset=query.offset,
            )
            async for record in super().query(short_page):
                yield record

    store = ShortPageStore()
    audit = AGXAIAudit(AuditConfig(store=store))
    pending = intent(audit)
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    store.duplicate_at = 1 + len(pending.events) + len(pending.links)
    store.extra = pending.execution if duplicate else None
    kwargs = {
        "scope": scope(),
        "run_id": pending.execution.context.run_id,
        "assessment_id": UUID(str(pending.decision.metadata["assessment_id"])),
        "evidence_ids": tuple(item.id for item in pending.evidence),
        "decision_ids": (*(item.id for item in pending.requirement_decisions), pending.decision.id),
        "link_ids": tuple(item.id for item in pending.links),
        "interaction_ids": (),
        "terminal_action": "insufficient",
        "manifest": AuditManifest().extend(pending),
        "step": 0,
    }
    if duplicate:
        with pytest.raises(ProvenanceError, match="ambiguous"):
            await audit.verify(VerifyAuditRequest(**kwargs))
    else:
        await audit.verify(VerifyAuditRequest(**kwargs))
    assert len(store.offsets) > 2
    assert store.duplicate_at in store.offsets


class FlakyArchive(InMemorySemanticArchive):
    def __init__(self):
        super().__init__()
        self.fail = True

    async def record(self, artifact):
        if self.fail:
            self.fail = False
            raise RuntimeError("sensitive provider failure")
        await super().record(artifact)


async def test_failed_provenance_is_explicit_and_the_same_intent_is_replayable():
    audit = AGXAIAudit(AuditConfig(archive=FlakyArchive()))
    pending = intent(audit)
    with pytest.raises(ProvenanceError, match="required AGXAI provenance write failed"):
        await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    await audit.commit(CommitAuditRequest(intent=pending, scope=scope()))
    assert await audit.archive.get(
        RecordLookup(entity_id=str(pending.decision.id), context=pending.execution.context)
    )


async def test_mismatched_audit_scope_is_rejected():
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    with pytest.raises(ProvenanceError, match="scope"):
        await audit.commit(CommitAuditRequest(intent=pending, scope=scope(tenant="other")))
    assert not await audit.archive.list_run(
        context=ExecutionContext(
            application_id="app",
            tenant_id="other",
            graph_id="sufficiency-engine",
            run_id=pending.execution.context.run_id,
        )
    )


@pytest.mark.parametrize("lease_seconds", [0, -1, float("inf"), float("nan")])
async def test_claim_leases_must_be_positive_and_finite(lease_seconds):
    store = InMemoryPersistence()
    with pytest.raises(ValueError, match="lease_seconds"):
        await store.acquire(
            AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=lease_seconds)
        )
    claim = await store.acquire(
        AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=60)
    )
    with pytest.raises(ValueError, match="lease_seconds"):
        await store.renew(
            RenewSessionRequest(scope=scope(), claim=claim, lease_seconds=lease_seconds)
        )


@pytest.mark.parametrize("state", [["not", "an", "object"], {1: "non-string key"}])
async def test_state_must_round_trip_as_a_json_object(state):
    store = InMemoryPersistence()
    claim = await store.acquire(
        AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=60)
    )
    with pytest.raises(ValidationError, match="JSON object"):
        await store.save(
            SaveSessionRequest(scope=scope(), state=state, expected_revision=None, claim=claim)
        )
    assert await store.load(scope()) is None


async def test_stale_claims_and_revisions_cannot_renew_or_delete():
    store = InMemoryPersistence()
    claim = await store.acquire(
        AcquireSessionRequest(scope=scope(), owner=uuid4(), lease_seconds=60)
    )
    await store.save(
        SaveSessionRequest(scope=scope(), state={"ok": True}, expected_revision=None, claim=claim)
    )
    with pytest.raises(SessionConflictError, match="revision changed"):
        await store.delete(
            DeleteStoredSessionRequest(scope=scope(), expected_revision=2, claim=claim)
        )
    await store.release(ReleaseSessionRequest(scope=scope(), claim=claim))
    with pytest.raises(SessionConflictError, match="expired or superseded"):
        await store.renew(RenewSessionRequest(scope=scope(), claim=claim, lease_seconds=60))
    with pytest.raises(SessionConflictError, match="expired or superseded"):
        await store.delete(
            DeleteStoredSessionRequest(scope=scope(), expected_revision=1, claim=claim)
        )
    assert await store.load(scope()) is not None


async def test_archive_rejects_ambiguous_artifact_ids_within_a_run():
    audit = AGXAIAudit(AuditConfig())
    pending = intent(audit)
    evidence = pending.evidence[0]
    await audit.archive.record(evidence)
    await audit.archive.record(pending.decision.model_copy(update={"id": evidence.id}))
    with pytest.raises(LookupError, match="ambiguous"):
        await audit.archive.get(
            RecordLookup(entity_id=str(evidence.id), context=pending.execution.context)
        )


@pytest.mark.parametrize(
    ("options", "error", "message"),
    [
        ({"operation_timeout": 0}, ValueError, "operation_timeout"),
        ({"observer": object()}, ValidationError, "observer"),
        ({"store": object()}, ValidationError, "store"),
        ({"archive": object()}, ValidationError, "archive"),
    ],
)
def test_invalid_audit_configuration_is_rejected(options, error, message):
    with pytest.raises(error, match=message):
        AGXAIAudit(AuditConfig(**options))


@pytest.mark.parametrize(
    "timeout", [float("nan"), float("inf"), float("-inf"), True, False, "1", None]
)
def test_audit_timeout_must_be_finite_positive_and_not_boolean(timeout):
    with pytest.raises(ValueError, match="operation_timeout"):
        AGXAIAudit(AuditConfig(operation_timeout=timeout))


def test_unsupported_audit_action_is_rejected():
    audit = AGXAIAudit(AuditConfig())
    with pytest.raises(ValueError, match="unsupported audit action"):
        audit.prepare(
            PrepareAuditRequest(
                scope=scope(),
                run_id=uuid4(),
                assessment_id=uuid4(),
                started_at=datetime.now(UTC),
                step=0,
                action="executed",
                requirements=[],
                terminal=False,
            )
        )
