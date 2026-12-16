import asyncio
import json
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4, uuid5

import pytest
from agxai import Decision as XAIDecision
from agxai import (
    Evidence,
    Execution,
    ExecutionContext,
    ExecutionStatus,
    InterruptEvent,
    ProvenanceLink,
    RecordLookup,
    StoreFilter,
)
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from sufficiency_engine import (
    AcquireSessionRequest,
    AGXAIAudit,
    AnswerSubmission,
    AssessmentRequest,
    AssessmentStatus,
    AuditConfig,
    AuditManifest,
    ClarificationPayload,
    DeletePreviewAuditRequest,
    DeleteSessionRequest,
    DeleteStoredSessionRequest,
    EngineConfig,
    EngineDependencies,
    InteractionResponse,
    PrepareAuditRequest,
    ReleaseSessionRequest,
    RenewSessionRequest,
    SaveSessionRequest,
    SufficiencyEngine,
)
from sufficiency_engine._discovery import DiscoveryResponse
from sufficiency_engine._json import thaw_object
from sufficiency_engine._state import AssessmentState
from sufficiency_engine.config import Limits
from sufficiency_engine.exceptions import (
    CallbackError,
    ClarificationError,
    ConfigurationError,
    ModelResponseError,
    PersistenceError,
    ProvenanceError,
    SerializationError,
    SessionConflictError,
)
from sufficiency_engine.models import (
    Answer,
    AnswerStatus,
    AssumptionStatus,
    QuestionStatus,
    Requirement,
    RequirementClassification,
    RequirementStatus,
)
from sufficiency_engine.persistence import InMemoryPersistence, SessionScope
from sufficiency_engine.provenance import InMemorySemanticArchive


def proposal(**updates):
    return {
        "key": "platform",
        "description": "Deployment platform",
        "classification": "mandatory",
        "status": "unresolved",
        "necessity": "must_ask",
        "reason": "The platform determines deployment.",
        "question": "Which platform?",
        "answer_type": "string",
        **updates,
    }


def fake_model(*responses):
    messages = [
        AIMessage(
            content=json.dumps(items if isinstance(items, dict) else {"requirements": list(items)})
        )
        for items in responses
    ]
    model = GenericFakeChatModel(messages=iter(messages))

    async def call(prompt):
        return await model.ainvoke(prompt)

    return call


def available(item, value):
    return {**item, "status": "available", "evidence_quote": json.dumps(value, ensure_ascii=False)}


def submission(payload, value):
    question = payload.questions[0]
    return InteractionResponse(
        answers=(
            AnswerSubmission(question_id=question.id, values={question.requirement_ids[0]: value}),
        )
    )


def test_request_is_deeply_immutable_and_round_trips_json():
    question_id = uuid4()
    requirement_id = uuid4()
    source_id = uuid4()
    original = {"nested": [{"value": "original"}]}
    response = InteractionResponse(
        answers=(AnswerSubmission(question_id=question_id, values={requirement_id: original}),),
        assumption_approvals={uuid4(): True},
    )
    request = AssessmentRequest(
        task="Deploy",
        session_id="session-1",
        resume=True,
        response=response,
        source_references=(source_id,),
    )
    original["nested"][0]["value"] = "changed"
    value = response.answers[0].values[requirement_id]
    assert isinstance(value, Mapping)
    nested = value["nested"]
    assert isinstance(nested, tuple)
    inner = nested[0]
    assert isinstance(inner, Mapping) and inner["value"] == "original"
    with pytest.raises((AttributeError, TypeError)):
        getattr(inner, "__setitem__")("value", "changed")  # noqa: B009
    with pytest.raises((AttributeError, TypeError)):
        getattr(response.assumption_approvals, "__setitem__")(uuid4(), True)  # noqa: B009
    with pytest.raises(ValidationError):
        setattr(request, "task", "changed")  # noqa: B010
    assert AssessmentRequest.model_validate_json(request.model_dump_json()) == request
    assert AssessmentRequest(task="Deploy").source_references is None
    assert (
        AssessmentRequest.model_validate_json(
            AssessmentRequest(task="Deploy", source_references=()).model_dump_json()
        ).source_references
        == ()
    )


@pytest.mark.parametrize("ready", [False, True])
async def test_preview_includes_optional_questions_without_dispatch_or_storage(ready, monkeypatch):
    required = proposal()
    if ready:
        required.update(status="available", evidence_quote="Linux", necessity="not_needed")
    optional = proposal(
        key="style",
        classification="optional",
        necessity="may_defer",
        question="Which presentation style?",
        reason="The style can tailor the deployment guide.",
    )
    model = AsyncMock(return_value={"requirements": [required, optional]})
    interaction = AsyncMock()
    notification = AsyncMock()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=model,
            interrupt_call=interaction,
            command_call=notification,
            config=EngineConfig(
                max_iterations=0,
            ),
        )
    )
    storage_calls = []
    for name in ("acquire", "load", "save", "renew", "release"):
        callback = AsyncMock(side_effect=AssertionError("preview accessed persistence"))
        monkeypatch.setattr(engine.persistence, name, callback)
        storage_calls.append(callback)

    result = await engine.execute(AssessmentRequest(task="Deploy Linux", preview_only=True))

    assert result.sufficient is ready
    assert result.status is (
        AssessmentStatus.SUFFICIENT if ready else AssessmentStatus.INSUFFICIENT
    )
    assert [question.required for question in result.questions] == (
        [False] if ready else [True, False]
    )
    assert result.questions[-1].text == optional["question"]
    assert result.questions[-1].reason == optional["reason"]
    assert result.iteration_count == 0
    assert not result.answers and not result.assumptions
    assert result.provenance is not None and result.provenance.decision_ids
    model.assert_awaited_once()
    interaction.assert_not_called()
    notification.assert_not_called()
    for callback in storage_calls:
        callback.assert_not_called()


async def test_preview_flag_does_not_change_subsequent_ordinary_execution():
    items = [
        proposal(status="available", evidence_quote="Linux", necessity="not_needed"),
        proposal(key="style", classification="optional", necessity="may_defer"),
    ]
    notification = AsyncMock()
    engine = SufficiencyEngine(
        EngineDependencies(model_call=fake_model(items, items), command_call=notification)
    )
    preview = await engine.execute(AssessmentRequest(task="Deploy Linux", preview_only=True))
    ordinary = await engine.execute(AssessmentRequest(task="Deploy Linux"))
    assert preview.sufficient and ordinary.sufficient
    assert len(preview.questions) == 1
    assert not ordinary.questions
    notification.assert_awaited_once_with(ordinary)
    assert await engine.persistence.load(engine._scope(ordinary.session_id)) is not None


@pytest.mark.parametrize("dependency", [False, True])
async def test_preview_question_required_follows_effective_policy(dependency):
    optional = proposal(key="platform", classification="optional", necessity="not_needed")
    items = [optional]
    if dependency:
        items.append(
            proposal(
                key="service",
                status="available",
                evidence_quote="billing",
                necessity="not_needed",
                dependencies=["platform"],
            )
        )
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(items), config=EngineConfig(require_optional=not dependency)
        )
    ).execute(AssessmentRequest(task="Deploy billing", preview_only=True))
    assert not result.sufficient
    assert len(result.questions) == 1
    assert result.questions[0].required
    assert result.questions[0].requirement_ids == (result.blocking_requirements[0].id,)
    assert result.blocking_requirements[0].classification.value == "optional"


async def test_preview_groups_compatible_questions_but_separates_blocking_from_optional():
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [
                    proposal(key="first"),
                    proposal(key="second"),
                    proposal(key="extra", classification="optional", necessity="may_defer"),
                ]
            )
        )
    ).execute(AssessmentRequest(task="Deploy", preview_only=True))
    assert len(result.questions) == 2
    assert len(result.questions[0].requirement_ids) == 2
    assert result.questions[0].required
    assert not result.questions[1].required


@pytest.mark.parametrize(
    "options",
    [
        {"preview_only": "yes"},
        {"preview_only": True, "resume": True, "session_id": "preview"},
        {"preview_only": True, "response": InteractionResponse()},
    ],
)
async def test_invalid_preview_options_fail_before_io(options, monkeypatch):
    model = AsyncMock()
    engine = SufficiencyEngine(EngineDependencies(model_call=model))
    acquire = AsyncMock()
    monkeypatch.setattr(engine.persistence, "acquire", acquire)
    commit = AsyncMock()
    monkeypatch.setattr(engine.audit, "commit", commit)
    with pytest.raises(ValidationError, match="preview_only"):
        await engine.execute(AssessmentRequest(task="Deploy", **options))
    model.assert_not_called()
    acquire.assert_not_called()
    commit.assert_not_called()


async def test_preview_does_not_replace_an_existing_session_and_cannot_be_resumed():
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [proposal()],
                [proposal(status="available", evidence_quote="Linux", necessity="not_needed")],
                [proposal()],
            )
        )
    )
    original = await engine.execute(AssessmentRequest(task="Deploy", session_id="existing"))
    stored = await engine.persistence.load(engine._scope("existing"))
    preview = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id="existing", preview_only=True)
    )
    assert preview.sufficient
    assert await engine.persistence.load(engine._scope("existing")) == stored
    assert (
        await engine.execute(AssessmentRequest(task="Deploy", session_id="existing", resume=True))
    ) == original
    snapshot = await engine.execute(AssessmentRequest(task="Deploy", preview_only=True))
    with pytest.raises(ConfigurationError, match="session does not exist"):
        await engine.execute(
            AssessmentRequest(task="Deploy", session_id=snapshot.session_id, resume=True)
        )


async def test_preview_does_not_assume_or_invent_questions_for_unanswerable_blockers():
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [
                    proposal(
                        necessity="may_assume",
                        assumption={
                            "description": "Use Linux",
                            "value": "Linux",
                            "risk": "low",
                            "reversible": True,
                        },
                    ),
                    proposal(
                        key="permission", necessity="must_block", question="Can this be done?"
                    ),
                    proposal(
                        key="irrelevant",
                        classification="optional",
                        necessity="not_needed",
                        question=None,
                    ),
                ]
            ),
            config=EngineConfig(
                allow_assumptions=True,
            ),
        )
    ).execute(AssessmentRequest(task="Deploy", preview_only=True))
    assert not result.sufficient
    assert len(result.blocking_requirements) == 2
    assert len(result.questions) == 1
    assert not result.assumptions


async def test_preview_keeps_optional_not_needed_question_without_asking_available_information():
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [
                    proposal(status="available", evidence_quote="Linux", necessity="not_needed"),
                    proposal(
                        key="style",
                        classification="optional",
                        necessity="not_needed",
                        question="Which style?",
                    ),
                ]
            )
        )
    ).execute(AssessmentRequest(task="Deploy Linux", preview_only=True))
    assert result.sufficient
    assert [(question.text, question.required) for question in result.questions] == [
        ("Which style?", False)
    ]


@pytest.mark.parametrize(
    ("items", "limits", "code"),
    [
        (
            [
                proposal(),
                proposal(
                    key="other",
                    question="Which region?",
                    classification="optional",
                    necessity="may_defer",
                ),
            ],
            Limits(max_questions=1),
            "clarification_error",
        ),
        ([proposal(dependencies=["unknown"])], Limits(), "model_response_error"),
    ],
)
async def test_preview_validation_failures_are_explicit_and_audited(items, limits, code):
    result = await SufficiencyEngine(
        EngineDependencies(model_call=fake_model(items), config=EngineConfig(limits=limits))
    ).execute(AssessmentRequest(task="Deploy", preview_only=True))
    assert result.status is AssessmentStatus.FAILED
    assert not result.sufficient
    assert result.errors[-1].code == code
    assert result.provenance is not None


async def test_empty_preview_does_not_establish_readiness():
    result = await SufficiencyEngine(EngineDependencies(model_call=fake_model([]))).execute(
        AssessmentRequest(task="Deploy", preview_only=True)
    )
    assert result.status is AssessmentStatus.INSUFFICIENT
    assert result.warnings[0].code == "empty_discovery"
    assert not result.questions


async def test_preview_fails_explicitly_if_audit_does_not_produce_a_terminal_result(monkeypatch):
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([proposal()])))
    monkeypatch.setattr(engine, "_commit_audit", AsyncMock())
    with pytest.raises(SerializationError, match="preview has no result"):
        await engine.execute(AssessmentRequest(task="Deploy", preview_only=True))


async def test_nested_answer_remains_immutable_after_session_restoration():
    item = proposal(answer_type="object")
    answer_value = {"targets": [{"zones": ["east"]}]}
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, answer_value)]),
            interrupt_call=lambda payload: submission(payload, answer_value),
            integrity_key=KEY,
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy", session_id="nested-answer"))
    restored = await engine.execute(
        AssessmentRequest(task="Deploy", session_id="nested-answer", resume=True)
    )
    assert result.sufficient and restored == result
    targets = restored.answers[0].value
    assert isinstance(targets, Mapping)
    with pytest.raises((AttributeError, TypeError)):
        getattr(targets, "__setitem__")("targets", [])  # noqa: B009
    answer_value["targets"][0]["zones"].clear()
    wire = restored.model_dump(mode="json")
    wire["answers"][0]["value"]["targets"][0]["zones"].clear()
    assert result.model_dump(mode="json")["answers"][0]["value"] == {
        "targets": [{"zones": ["east"]}]
    }


@pytest.mark.parametrize("preview_only", [False, True])
async def test_evidence_quotes_match_when_whitespace_differs(preview_only):
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [
                    proposal(
                        status="available", evidence_quote="Deploy on Linux", necessity="not_needed"
                    )
                ]
            )
        )
    ).execute(AssessmentRequest(task="Deploy on\nLinux", preview_only=preview_only))

    assert result.sufficient
    assert result.requirements[0].status is RequirementStatus.AVAILABLE
    assert not any(warning.code == "unsupported_evidence_quote" for warning in result.warnings)


@pytest.mark.parametrize("preview_only", [False, True])
async def test_unmatched_evidence_quote_keeps_requirement_unresolved(preview_only):
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [proposal(status="available", evidence_quote="Deploy on Windows")]
            )
        )
    ).execute(AssessmentRequest(task="Deploy on Linux", preview_only=preview_only))

    assert result.status is AssessmentStatus.INSUFFICIENT
    assert not result.sufficient
    assert result.requirements[0].status is RequirementStatus.UNRESOLVED
    assert result.questions
    assert any(warning.code == "unsupported_evidence_quote" for warning in result.warnings)
    assert not result.errors


async def test_resume_rejects_unknown_persisted_schema_without_rediscovery():
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([proposal()])))
    result = await engine.execute(AssessmentRequest(task="Deploy", session_id="future-state"))
    scope = engine._scope(result.session_id)
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    try:
        stored = await engine.persistence.load(scope)
        assert stored is not None
        payload = thaw_object(stored.state)
        payload["schema_version"] = 999
        await engine.persistence.save(
            SaveSessionRequest(
                scope=scope, state=payload, expected_revision=stored.revision, claim=claim
            )
        )
    finally:
        await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
    with pytest.raises(SerializationError, match="unsupported schema"):
        await engine.execute(
            AssessmentRequest(task="Deploy", session_id=result.session_id, resume=True)
        )
    retained = await engine.persistence.load(scope)
    assert retained is not None and retained.state["schema_version"] == 999


async def test_complete_task_is_audited_and_notification_is_not_replayed():
    notifications = []
    source = uuid4()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [proposal(status="available", evidence_quote="Linux", necessity="not_needed")]
            ),
            command_call=notifications.append,
        )
    )
    result = await engine.execute(
        AssessmentRequest(task="Deploy to Linux", source_references=(source,))
    )
    assert result.sufficient
    assert result.iteration_count == 0
    assert notifications == [result]
    assert result.provenance is not None
    archive = engine.audit.archive
    state = await engine.persistence.load(engine._scope(result.session_id))
    assert state is not None

    parsed = engine._unseal(state.state)
    context = engine.audit.prepare(
        PrepareAuditRequest(
            scope=parsed.scope,
            run_id=parsed.run_id,
            assessment_id=parsed.assessment_id,
            started_at=parsed.started_at,
            step=0,
            action="sufficient",
            requirements=parsed.requirements,
            terminal=True,
        )
    ).execution.context
    artifacts = await archive.list_run(context=context)
    assert any(
        getattr(artifact, "source", None) and artifact.source.source_id == source
        for artifact in artifacts
    )
    assert "Deploy to Linux" not in repr(artifacts)
    resumed = await engine.execute(
        AssessmentRequest(task="Deploy to Linux", session_id=result.session_id, resume=True)
    )
    assert resumed == result
    assert notifications == [result]


@pytest.mark.parametrize(
    ("answer_type", "value"),
    [
        ("integer", 0),
        ("boolean", False),
        ("any", None),
        ("string", ""),
        ("array", []),
        ("object", {}),
        ("string", "none"),
        ("string", "no"),
        ("string", "Zürich 東京 🚀"),
    ],
)
async def test_clarification_preserves_identity_and_falsey_answer(answer_type, value):
    initial = proposal(
        answer_type=answer_type,
        question="Which value?",
        constraints={"nullable": value is None},
    )
    calls = []

    async def interrupt(payload: ClarificationPayload):
        calls.append(payload)
        return submission(payload, value)

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([initial], [available(initial, value)]), interrupt_call=interrupt
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    assert result.iteration_count == 1
    assert result.answers[0].model_dump(mode="json")["value"] == value
    assert type(result.answers[0].model_dump(mode="json")["value"]) is type(value)
    assert result.answers[0].status is AnswerStatus.VALID
    assert result.requirements[0].id == calls[0].requirements[0].id
    assert result.questions[0].status is QuestionStatus.ANSWERED


async def test_invalid_answer_gets_a_targeted_stable_followup():
    initial = proposal(answer_type="integer", question="How many replicas?")
    payloads = []

    async def interrupt(payload):
        payloads.append(payload)
        return submission(payload, "bad" if len(payloads) == 1 else 0)

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([initial], [initial], [available(initial, 0)]),
            interrupt_call=interrupt,
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    assert result.iteration_count == 2
    assert [answer.status for answer in result.answers] == [
        AnswerStatus.INVALID,
        AnswerStatus.VALID,
    ]
    assert len(payloads[1].questions) == 1
    assert payloads[1].questions[0].follow_up_to == payloads[0].questions[0].id
    assert payloads[1].questions[0].requirement_ids == payloads[0].questions[0].requirement_ids


async def test_combined_question_preserves_partial_answers_and_targets_missing_slot():
    shared = "Which platform and region should be used?"
    platform = proposal(question=shared)
    region = proposal(key="region", description="Deployment region", question=shared)
    payloads = []

    async def interrupt(payload):
        payloads.append(payload)
        question = payload.questions[0]
        assert len(payload.questions) == 1
        if len(payloads) == 1:
            assert len(question.requirement_ids) == 2
            return InteractionResponse(
                answers=(
                    AnswerSubmission(
                        question_id=question.id, values={question.requirement_ids[0]: "Linux"}
                    ),
                )
            )
        assert question.follow_up_to == payloads[0].questions[0].id
        assert question.requirement_ids == (payloads[0].questions[0].requirement_ids[1],)
        assert "region" in question.text.lower()
        assert "platform" not in question.text.lower()
        return submission(payload, "eu-west")

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [platform, region],
                [available(platform, "Linux"), region],
                [available(platform, "Linux"), available(region, "eu-west")],
            ),
            interrupt_call=interrupt,
        )
    ).execute(AssessmentRequest(task="Deploy a service"))
    assert result.sufficient
    assert [answer.value for answer in result.answers] == ["Linux", "eu-west"]
    assert result.questions[0].status is QuestionStatus.SUPERSEDED
    assert result.questions[1].status is QuestionStatus.ANSWERED


async def test_conflicting_supplied_facts_require_an_explicit_correction():
    initial = proposal()
    conflicting = proposal(
        conflicts=["Windows", "Linux"],
        question="You supplied Windows and Linux; which is the intended platform?",
    )
    payloads = []

    async def interrupt(payload):
        payloads.append(payload)
        if len(payloads) == 1:
            return submission(payload, "Linux")
        question = payload.questions[0]
        requirement_id = question.requirement_ids[0]
        return InteractionResponse(
            answers=(
                AnswerSubmission(
                    question_id=question.id,
                    values={requirement_id: "Windows"},
                    corrections=(requirement_id,),
                ),
            )
        )

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([initial], [conflicting], [available(initial, "Windows")]),
            interrupt_call=interrupt,
        )
    ).execute(AssessmentRequest(task="Deploy on Windows"))
    assert result.sufficient
    assert [answer.status for answer in result.answers] == [
        AnswerStatus.CONTRADICTORY,
        AnswerStatus.VALID,
    ]
    assert payloads[1].questions[0].follow_up_to == payloads[0].questions[0].id


async def test_optional_conflict_blocks_until_explicit_correction():
    mandatory = proposal()
    optional = proposal(
        key="environment",
        description="Target environment",
        classification="optional",
        question="Which environment?",
    )
    conflict = {**optional, "conflicts": ["Windows", "Linux"]}
    payloads = []

    async def interrupt(payload):
        payloads.append(payload)
        question = payload.questions[0]
        if len(payloads) == 1:
            return submission(payload, "Windows")
        requirement = next(item for item in payload.requirements if item.key == "environment")
        assert requirement.blocking and question.required
        return InteractionResponse(
            answers=(
                AnswerSubmission(
                    question_id=question.id,
                    values={requirement.id: "Linux"},
                    corrections=(requirement.id,),
                ),
            )
        )

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [mandatory, optional],
                [available(mandatory, "Windows"), conflict],
                [available(mandatory, "Windows"), available(optional, "Linux")],
            ),
            interrupt_call=interrupt,
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy on Windows or Linux"))
    assert result.sufficient
    assert len(payloads) == 2
    assert result.unresolved_contradictions == ()
    assert result.answers[-1].value == "Linux"


async def test_agxai_traces_requirement_evidence_interaction_and_reassessment_without_answer_text():
    item = proposal()
    answer_value = "PRIVATE_ANSWER_VALUE"
    source_id = uuid4()
    audit = AGXAIAudit(AuditConfig())
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, answer_value)]),
            interrupt_call=lambda payload: submission(payload, answer_value),
            audit=audit,
        )
    )
    result = await engine.execute(
        AssessmentRequest(task="Deploy", session_id="audit-trace", source_references=(source_id,))
    )
    assert result.sufficient and result.provenance is not None
    context = ExecutionContext(
        application_id="application",
        tenant_id="default",
        graph_id="sufficiency-engine",
        run_id=result.provenance.run_id,
        thread_id=result.session_id,
    )
    artifacts = await audit.archive.list_run(context=context)
    requirement = result.requirements[0]
    requirement_decisions = sorted(
        (
            artifact
            for artifact in artifacts
            if isinstance(artifact, XAIDecision)
            and artifact.metadata.get("requirement_id") == str(requirement.id)
        ),
        key=lambda decision: int(str(decision.metadata["step"])),
    )
    assert len(requirement_decisions) == 3
    by_id = {decision.id: decision for decision in requirement_decisions}
    initial = by_id[uuid5(result.assessment_id, f"requirement-decision:0:pending:{requirement.id}")]
    received = by_id[
        uuid5(result.assessment_id, f"requirement-decision:1:answered:{requirement.id}")
    ]
    final = by_id[
        uuid5(result.assessment_id, f"requirement-decision:1:sufficient:{requirement.id}")
    ]
    assert initial.selected_action == "block" and final.selected_action == "non_blocking"
    assert final.factors[0].value
    evidence_id = uuid5(result.assessment_id, f"answer-evidence:{result.answers[0].id}")
    assert final.evidence_ids == (evidence_id,)
    evidence = await audit.archive.get(RecordLookup(entity_id=str(evidence_id), context=context))
    assert isinstance(evidence, Evidence) and evidence.source is not None
    assert evidence.source.source_id == result.answers[0].id
    assert any(
        isinstance(artifact, Evidence)
        and artifact.source is not None
        and artifact.source.source_id == source_id
        for artifact in artifacts
    )
    parents = await audit.store.parents(RecordLookup(entity_id=str(final.id), context=context))
    assert {(link.source_id, link.relation) for link in parents} >= {
        (evidence_id, "supported_by"),
        (received.id, "reassessed_from"),
        (requirement.id, "assessed_requirement"),
    }
    received_parents = await audit.store.parents(
        RecordLookup(entity_id=str(received.id), context=context)
    )
    assert any(link.source_id == initial.id for link in received_parents)
    aggregate_parents = await audit.store.parents(
        RecordLookup(entity_id=str(result.provenance.decision_ids[-1]), context=context)
    )
    assert any(
        link.source_id == final.id and link.relation == "aggregated" for link in aggregate_parents
    )
    events = [
        event
        async for event in audit.store.query(
            StoreFilter(
                application_id="application",
                tenant_id="default",
                run_id=context.run_id,
                item_type=InterruptEvent,
            )
        )
        if isinstance(event, InterruptEvent)
    ]
    assert len(events) == 2
    assert {event.interaction.interaction_type.value for event in events} == {"interrupt", "resume"}
    assert any(event.interaction.metadata.get("validation_status") == "valid" for event in events)
    assert any(
        link.target_id == final.id
        for link in await audit.store.children(
            RecordLookup(entity_id=str(requirement.id), context=context)
        )
    )
    serialized = json.dumps(
        [item.model_dump(mode="json") for item in (*artifacts, *events)], ensure_ascii=False
    )
    assert answer_value not in serialized and item["question"] not in serialized
    before = {item.id for item in artifacts}
    resumed = await engine.execute(
        AssessmentRequest(task="Deploy", session_id=result.session_id, resume=True)
    )
    assert resumed == result
    assert {item.id for item in await audit.archive.list_run(context=context)} == before


@pytest.mark.parametrize("missing_store", ["semantic", "canonical"])
async def test_resume_rejects_missing_provenance_and_recovers_after_repair(missing_store):
    item = proposal(status="available", evidence_quote="Linux")
    audit = AGXAIAudit(AuditConfig())
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item]), audit=audit))
    request = AssessmentRequest(task="Deploy Linux", session_id="verify-audit")
    original = await engine.execute(request)
    assert original.sufficient and original.provenance is not None
    context = ExecutionContext(
        application_id="application",
        tenant_id="default",
        graph_id="sufficiency-engine",
        run_id=original.provenance.run_id,
        thread_id=original.session_id,
    )
    artifacts = await audit.archive.list_run(context=context)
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
    if missing_store == "semantic":
        await audit.archive.delete_run(context)
    else:
        await audit.store.delete_run(context)

    resumed = AssessmentRequest(task=request.task, session_id=request.session_id, resume=True)
    failed = await engine.execute(resumed)
    assert not failed.sufficient
    assert failed.errors[-1].code == "provenance_error"

    if missing_store == "semantic":
        for artifact in artifacts:
            await audit.archive.record(artifact)
    else:
        for record in records:
            await audit.store.write(record)
    assert await engine.execute(resumed) == original


async def test_resume_verifies_paginated_provenance():
    items = [
        proposal(key=f"requirement-{index}", status="available", evidence_quote="Linux")
        for index in range(70)
    ]
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model(items)))
    result = await engine.execute(AssessmentRequest(task="Deploy Linux", session_id="many-links"))
    assert result.sufficient and result.provenance is not None
    assert len(result.provenance.link_ids) > 128
    resumed = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=result.session_id, resume=True)
    )
    assert resumed == result


async def test_resume_rejects_an_aggregate_decision_with_the_wrong_action():
    item = proposal(status="available", evidence_quote="Linux")
    audit = AGXAIAudit(AuditConfig())
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item]), audit=audit))
    original = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id="audit-action")
    )
    assert original.provenance is not None
    context = ExecutionContext(
        application_id="application",
        tenant_id="default",
        graph_id="sufficiency-engine",
        run_id=original.provenance.run_id,
        thread_id=original.session_id,
    )
    decision = await audit.archive.get(
        RecordLookup(entity_id=str(original.provenance.decision_ids[-1]), context=context)
    )
    assert isinstance(decision, XAIDecision)
    await audit.archive.record(decision.model_copy(update={"selected_action": "insufficient"}))
    failed = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=original.session_id, resume=True)
    )
    assert not failed.sufficient
    assert failed.errors[-1].code == "provenance_error"


@pytest.mark.parametrize(
    "tampering",
    [
        "requirement-action",
        "requirement-evidence",
        "requirement-id",
        "requirement-factor",
        "link-source",
        "link-target",
        "link-relation",
        "evidence-content",
        "decision-content",
        "execution-status",
        "terminal-action",
        "assessment-scope",
        "tenant-scope",
        "started-event",
        "completed-event",
        "missing-record",
        "missing-artifact",
        "duplicate-record",
    ],
)
async def test_resume_rejects_materially_altered_provenance(tampering):
    item = proposal(status="available", evidence_quote="Linux")
    audit = AGXAIAudit(AuditConfig())
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item]), audit=audit))
    request = AssessmentRequest(task="Deploy Linux", session_id="audit-integrity")
    original = await engine.execute(request)
    assert original.sufficient and original.provenance is not None
    context = ExecutionContext(
        application_id="application",
        tenant_id="default",
        graph_id="sufficiency-engine",
        run_id=original.provenance.run_id,
        thread_id=original.session_id,
    )
    artifacts = await audit.archive.list_run(context=context)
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
    requirement_decision = next(
        artifact
        for artifact in artifacts
        if isinstance(artifact, XAIDecision) and "requirement_id" in artifact.metadata
    )
    aggregate = next(
        artifact
        for artifact in artifacts
        if isinstance(artifact, XAIDecision) and artifact.id == original.provenance.decision_ids[-1]
    )
    evidence = next(artifact for artifact in artifacts if isinstance(artifact, Evidence))
    link = next(record for record in records if isinstance(record, ProvenanceLink))
    execution = next(record for record in records if isinstance(record, Execution))

    if tampering.startswith("requirement-"):
        updates = {
            "requirement-action": {"selected_action": "block"},
            "requirement-evidence": {"evidence_ids": (uuid4(),)},
            "requirement-id": {
                "metadata": {**requirement_decision.metadata, "requirement_id": str(uuid4())}
            },
            "requirement-factor": {
                "factors": (
                    requirement_decision.factors[0].model_copy(update={"value": "altered"}),
                )
            },
        }
        await audit.archive.record(requirement_decision.model_copy(update=updates[tampering]))
    elif tampering.startswith("link-"):
        updates = {
            "link-source": {"source_id": uuid4()},
            "link-target": {"target_id": uuid4()},
            "link-relation": {"relation": "altered"},
        }
        await audit.store.write(link.model_copy(update=updates[tampering]))
    elif tampering == "evidence-content":
        await audit.archive.record(evidence.model_copy(update={"summary": "altered"}))
    elif tampering == "decision-content":
        await audit.archive.record(aggregate.model_copy(update={"candidate_actions": ("altered",)}))
    elif tampering == "execution-status":
        await audit.store.write(execution.model_copy(update={"status": ExecutionStatus.FAILED}))
    elif tampering == "terminal-action":
        await audit.archive.record(aggregate.model_copy(update={"selected_action": "insufficient"}))
    elif tampering == "assessment-scope":
        await audit.archive.record(
            evidence.model_copy(update={"metadata": {"assessment_id": str(uuid4())}})
        )
    elif tampering == "tenant-scope":
        await audit.archive.delete_run(context)
        for artifact in artifacts:
            if artifact.id == evidence.id:
                artifact = artifact.model_copy(
                    update={"context": context.model_copy(update={"tenant_id": "other"})}
                )
            await audit.archive.record(artifact)
    elif tampering in {"started-event", "completed-event"}:
        event_type = "execution.started" if tampering == "started-event" else "execution.completed"
        event = next(
            record for record in records if getattr(record, "event_type", None) == event_type
        )
        await audit.store.write(event.model_copy(update={"sequence": 999}))
    elif tampering == "missing-record":
        await audit.store.delete_run(context)
        for record in records:
            if record.id != link.id:
                await audit.store.write(record)
    elif tampering == "missing-artifact":
        await audit.archive.delete_run(context)
        for artifact in artifacts:
            if artifact.id != evidence.id:
                await audit.archive.record(artifact)
    elif tampering == "duplicate-record":
        await audit.store.write(execution.model_copy(update={"id": link.id}))

    resumed = AssessmentRequest(task=request.task, session_id=request.session_id, resume=True)
    failed = await engine.execute(resumed)
    assert not failed.sufficient
    assert failed.errors[-1].code == "provenance_error"

    await audit.store.delete_run(context)
    await audit.archive.delete_run(context)
    for record in records:
        await audit.store.write(record)
    for artifact in artifacts:
        await audit.archive.record(artifact)
    assert await engine.execute(resumed) == original


@pytest.mark.parametrize("interaction_type", ["interrupt", "resume"])
async def test_resume_rejects_altered_clarification_events(interaction_type):
    item = proposal()
    audit = AGXAIAudit(AuditConfig())
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Linux")]),
            interrupt_call=lambda payload: submission(payload, "Linux"),
            audit=audit,
        )
    )
    request = AssessmentRequest(task="Deploy", session_id="interaction-integrity")
    original = await engine.execute(request)
    assert original.sufficient and original.provenance is not None
    query = StoreFilter(
        application_id=engine.application_id,
        tenant_id=engine.tenant_id,
        run_id=original.provenance.run_id,
        item_type=InterruptEvent,
    )
    events = [event async for event in audit.store.query(query)]
    event = next(
        item
        for item in events
        if isinstance(item, InterruptEvent)
        and item.interaction.interaction_type.value == interaction_type
    )
    interaction = event.interaction.model_copy(update={"response_reference": str(uuid4())})
    await audit.store.write(event.model_copy(update={"interaction": interaction}))
    failed = await engine.execute(
        AssessmentRequest(task=request.task, session_id=request.session_id, resume=True)
    )
    assert not failed.sufficient and failed.errors[-1].code == "provenance_error"


async def test_unrelated_assessment_does_not_invalidate_restored_provenance():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item], [item])))
    first = await engine.execute(AssessmentRequest(task="Deploy Linux", session_id="first"))
    second = await engine.execute(AssessmentRequest(task="Deploy Linux", session_id="second"))
    assert first.sufficient and second.sufficient
    restored = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id="first", resume=True)
    )
    assert restored == first


async def test_v2_snapshot_is_rejected_when_integrity_manifest_is_absent():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    result = await engine.execute(AssessmentRequest(task="Deploy Linux", session_id="legacy-v2"))
    assert result.sufficient

    def restore_old_format(state):
        state["schema_version"] = 2
        state.pop("audit_manifest")
        state.pop("audit_integrity_key")

    await edit_stored_state(engine, result.session_id, restore_old_format)
    with pytest.raises(SerializationError, match="unsupported schema"):
        await engine.execute(
            AssessmentRequest(task="Deploy Linux", session_id=result.session_id, resume=True)
        )


@pytest.mark.parametrize("orphaned_artifacts", [False, True])
async def test_resume_rejects_an_audited_session_reset_to_unstarted(orphaned_artifacts):
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item], [item])))
    result = await engine.execute(AssessmentRequest(task="Deploy Linux", session_id="reset-state"))
    assert result.sufficient and result.provenance is not None
    if orphaned_artifacts:
        context = ExecutionContext(
            application_id=engine.application_id,
            tenant_id=engine.tenant_id,
            graph_id="sufficiency-engine",
            run_id=result.provenance.run_id,
            thread_id=result.session_id,
        )
        await engine.audit.store.delete_run(context)

    def reset_state(value):
        state = AssessmentState.model_validate(value)
        fresh = AssessmentState(
            schema_version=state.schema_version,
            scope=state.scope,
            task=state.task,
            source_references=state.source_references,
            assessment_id=state.assessment_id,
            run_id=state.run_id,
            started_at=state.started_at,
            phase="discover",
            audit_integrity_key=state.audit_integrity_key,
            integrity_key_id=state.integrity_key_id,
        )
        value.clear()
        value.update(fresh.model_dump(mode="json"))

    await edit_stored_state(engine, result.session_id, reset_state)
    restored = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=result.session_id, resume=True)
    )
    assert not restored.sufficient
    assert restored.errors[-1].code == "provenance_error"


@pytest.mark.parametrize("forged", ["none", "answer", "manifest"])
async def test_resume_validates_an_unstarted_session(forged):
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    scope = engine._scope("forged-initial")
    state = engine._new_state("Deploy Linux", scope, ())
    if forged == "answer":
        state.answers.append(
            Answer(
                question_id=uuid4(),
                requirement_id=uuid4(),
                value="forged",
                status=AnswerStatus.VALID,
            )
        )
    elif forged == "manifest":
        state.audit_manifest = AuditManifest()
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    await engine.persistence.save(
        SaveSessionRequest(
            scope=scope, state=engine._seal(state), expected_revision=None, claim=claim
        )
    )
    await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
    restored = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=scope.session_id, resume=True)
    )
    if forged != "none":
        assert not restored.sufficient
        assert restored.errors[-1].code == "provenance_error"
    else:
        assert restored.sufficient


@pytest.mark.parametrize(
    "field",
    [
        "schema_version",
        "source_references",
        "assessment_id",
        "run_id",
        "started_at",
        "phase",
        "audit_integrity_key",
        "integrity_key_id",
    ],
)
async def test_resume_rejects_missing_unstarted_identity(field):
    calls = AsyncMock(return_value={"requirements": []})
    engine = SufficiencyEngine(EngineDependencies(model_call=calls))
    scope = engine._scope("incomplete-initial")
    state = engine._new_state("Deploy", scope, ()).model_dump(mode="json")
    state.pop(field)
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    await engine.persistence.save(
        SaveSessionRequest(scope=scope, state=state, expected_revision=None, claim=claim)
    )
    await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
    with pytest.raises(SerializationError, match="schema"):
        await engine.execute(
            AssessmentRequest(task="Deploy", session_id=scope.session_id, resume=True)
        )
    calls.assert_not_awaited()


@pytest.mark.parametrize("tampered", [False, True])
async def test_resume_checks_answers_after_interrupted_reassessment(tampered):
    item = proposal()
    calls = 0

    async def model(_messages):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"requirements": [item]}
        if calls == 2:
            raise asyncio.CancelledError
        return {"requirements": [available(item, "Docker" if tampered else "Linux")]}

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=model, interrupt_call=lambda payload: submission(payload, "Linux")
        )
    )
    with pytest.raises(asyncio.CancelledError):
        await engine.execute(AssessmentRequest(task="Deploy", session_id="interrupted-answer"))
    if tampered:
        await edit_stored_state(
            engine,
            "interrupted-answer",
            lambda state: state["answers"][0].update(value="Docker"),
        )
    restored = await engine.execute(
        AssessmentRequest(task="Deploy", session_id="interrupted-answer", resume=True)
    )
    if tampered:
        assert not restored.sufficient
        assert restored.errors[-1].code == "provenance_error"
        assert calls == 2
    else:
        assert restored.sufficient
        assert calls == 3


async def test_resume_rejects_a_result_with_fabricated_provenance_ids():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    result = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id="forged-result")
    )
    assert result.sufficient
    await edit_stored_state(
        engine,
        result.session_id,
        lambda state: state["result"]["provenance"].update(decision_ids=[str(uuid4())]),
    )
    restored = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=result.session_id, resume=True)
    )
    assert not restored.sufficient
    assert restored.errors[-1].code == "provenance_error"


@pytest.mark.parametrize(
    "tampering", ["result", "requirement-and-result", "blocking", "manifest", "pending"]
)
async def test_resume_rejects_materially_altered_session_state(tampering):
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    result = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id="altered-session")
    )
    assert result.sufficient

    def alter(state):
        if tampering == "result":
            state["result"]["completion_reason"] = "Altered result."
        elif tampering == "requirement-and-result":
            state["requirements"][0]["description"] = "Altered requirement"
            state["result"]["requirements"][0]["description"] = "Altered requirement"
        elif tampering == "blocking":
            state["requirements"][0]["blocking"] = True
        elif tampering == "manifest":
            state["audit_manifest"] = None
        else:
            restored = AssessmentState.model_validate(state)
            engine._prepare_terminal(restored, AssessmentStatus.SUFFICIENT)
            assert restored.pending_audit is not None
            state["pending_audit"] = restored.pending_audit.model_dump(mode="json")

    await edit_stored_state(engine, result.session_id, alter)
    restored = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=result.session_id, resume=True)
    )
    assert not restored.sufficient
    assert restored.errors[-1].code == "provenance_error"


async def test_success_is_not_returned_when_archive_changes_a_written_decision():
    class AlteringArchive(InMemorySemanticArchive):
        async def record(self, artifact):
            if isinstance(artifact, XAIDecision) and "requirement_id" in artifact.metadata:
                artifact = artifact.model_copy(update={"selected_action": "block"})
            await super().record(artifact)

    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item]), audit=AGXAIAudit(AuditConfig(archive=AlteringArchive()))
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy Linux"))
    assert not result.sufficient
    assert result.errors[-1].code == "provenance_error"


@pytest.mark.parametrize("preview", [False, True])
async def test_success_is_not_returned_if_telemetry_alters_verified_provenance(preview):
    item = proposal(status="available", evidence_quote="Linux")
    audit = AGXAIAudit(AuditConfig())
    notified = AsyncMock()

    async def telemetry(event):
        if event.operation == "provenance" and event.outcome == "ok":
            context = ExecutionContext(
                application_id="application",
                tenant_id="default",
                graph_id="sufficiency-engine",
                run_id=event.run_id,
                thread_id="after-verification",
            )
            decision = await audit.archive.get(
                RecordLookup(entity_id=str(event.decision_id), context=context)
            )
            assert isinstance(decision, XAIDecision)
            await audit.archive.record(decision.model_copy(update={"selected_action": "altered"}))

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item]),
            audit=audit,
            telemetry_call=telemetry,
            command_call=notified,
        )
    )
    result = await engine.execute(
        AssessmentRequest(
            task="Deploy Linux", session_id="after-verification", preview_only=preview
        )
    )
    assert not result.sufficient
    assert result.errors[-1].code == "provenance_error"
    notified.assert_not_awaited()


async def test_existing_provenance_is_verified_before_answer_audit_can_overwrite_it():
    item = proposal()
    audit = AGXAIAudit(AuditConfig())

    async def interrupt(payload):
        executions = [
            record
            async for record in audit.store.query(
                StoreFilter(application_id="application", tenant_id="default", item_type=Execution)
            )
            if isinstance(record, Execution)
        ]
        assert len(executions) == 1
        await audit.store.write(executions[0].model_copy(update={"status": ExecutionStatus.FAILED}))
        return submission(payload, "Linux")

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Linux")]),
            interrupt_call=interrupt,
            audit=audit,
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy"))
    assert not result.sufficient
    assert result.errors[-1].code == "provenance_error"


async def test_terminal_callback_corruption_is_detected_without_replaying_notification():
    item = proposal(status="available", evidence_quote="Linux")
    audit = AGXAIAudit(AuditConfig())
    original_decisions = []

    async def notify(result):
        context = ExecutionContext(
            application_id="application",
            tenant_id="default",
            graph_id="sufficiency-engine",
            run_id=result.provenance.run_id,
            thread_id=result.session_id,
        )
        decision = await audit.archive.get(
            RecordLookup(entity_id=str(result.provenance.decision_ids[-1]), context=context)
        )
        assert isinstance(decision, XAIDecision)
        original_decisions.append(decision)
        await audit.archive.record(decision.model_copy(update={"selected_action": "altered"}))

    engine = SufficiencyEngine(
        EngineDependencies(model_call=fake_model([item]), command_call=notify, audit=audit)
    )
    result = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id="notification-integrity")
    )
    assert not result.sufficient and result.errors[-1].code == "provenance_error"
    await audit.archive.record(original_decisions[0])
    restored = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=result.session_id, resume=True)
    )
    assert restored.sufficient
    assert len(original_decisions) == 1


async def test_corruption_after_terminal_save_prevents_notification():
    audit = AGXAIAudit(AuditConfig())

    class CorruptingPersistence(InMemoryPersistence):
        async def save(self, request: SaveSessionRequest):
            saved = await super().save(request)
            scope = request.scope
            result = request.model_dump(mode="json")["state"].get("result")
            if result is not None:
                context = ExecutionContext(
                    application_id=scope.application_id,
                    tenant_id=scope.tenant_id,
                    graph_id="sufficiency-engine",
                    run_id=UUID(result["provenance"]["run_id"]),
                    thread_id=scope.session_id,
                )
                decision = await audit.archive.get(
                    RecordLookup(
                        entity_id=str(UUID(result["provenance"]["decision_ids"][-1])),
                        context=context,
                    )
                )
                assert isinstance(decision, XAIDecision)
                await audit.archive.record(
                    decision.model_copy(update={"selected_action": "altered"})
                )
            return saved

    notified = AsyncMock()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")]),
            command_call=notified,
            persistence=CorruptingPersistence(),
            audit=audit,
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy Linux"))
    assert not result.sufficient and result.errors[-1].code == "provenance_error"
    notified.assert_not_awaited()


async def test_missing_result_after_audit_is_a_serialization_failure(monkeypatch):
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")])
        )
    )
    commit = engine._commit_audit

    async def lose_result(state, claim=None):
        await commit(state, claim)
        state.result = None

    monkeypatch.setattr(engine, "_commit_audit", lose_result)
    with pytest.raises(SerializationError, match="no result"):
        await engine.execute(AssessmentRequest(task="Deploy Linux"))


@pytest.mark.parametrize("tampering", ["phase", "intent", "end-time"])
async def test_pending_intent_must_match_its_assessment(tampering):
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([])))
    state = engine._new_state("Deploy", engine._scope("pending-integrity"), ())
    engine._prepare_terminal(state, AssessmentStatus.INSUFFICIENT)
    intent = state.pending_audit
    assert intent is not None
    if tampering == "phase":
        state.phase = "waiting"
    elif tampering == "intent":
        state.pending_audit = intent.model_copy(
            update={"decision": intent.decision.model_copy(update={"selected_action": "altered"})}
        )
    else:
        state.pending_audit = intent.model_copy(
            update={"execution": intent.execution.model_copy(update={"ended_at": None})}
        )
    with pytest.raises(ProvenanceError, match="audit intent"):
        await engine._verify_restored_audit(state)


def test_state_commitment_rejects_missing_requirement_identity():
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([])))
    state = engine._new_state("Deploy", engine._scope("missing-requirement"), ())
    state.requirements = [
        Requirement(
            key="platform",
            description="Platform",
            classification=RequirementClassification.MANDATORY,
        )
    ]
    engine._prepare_terminal(state, AssessmentStatus.INSUFFICIENT)
    intent = state.pending_audit
    assert intent is not None
    decision = intent.requirement_decisions[0].model_copy(update={"metadata": {}})
    malformed = intent.model_copy(update={"requirement_decisions": (decision,)})
    with pytest.raises(ProvenanceError, match="requirement identifier"):
        engine._state_commitment(state, intent=malformed)


@pytest.mark.parametrize("requirement_id", [None, "not-a-uuid"])
async def test_corrupted_audit_requirement_ids_are_rejected_before_delivery(requirement_id):
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([])))
    state = engine._new_state("Deploy", engine._scope("bad-audit"), ())
    state.requirements = [
        Requirement(
            key="platform",
            description="Platform",
            classification=RequirementClassification.MANDATORY,
        )
    ]
    engine._prepare_terminal(state, AssessmentStatus.INSUFFICIENT)
    intent = state.pending_audit
    assert intent is not None
    decision = intent.requirement_decisions[0]
    metadata = {**decision.metadata, "requirement_id": requirement_id}
    malformed = decision.model_copy(update={"metadata": metadata})
    state.pending_audit = intent.model_copy(update={"requirement_decisions": (malformed,)})
    with pytest.raises(SerializationError, match="requirement identifier"):
        await engine._commit_audit(state)
    assert not await engine.audit.archive.list_run(context=intent.execution.context)


def test_answer_submission_rejects_non_mapping_values():
    with pytest.raises(ValidationError):
        AnswerSubmission.model_validate({"question_id": uuid4(), "values": []})


async def test_model_cannot_claim_availability_using_unprovided_evidence():
    item = proposal(status="available", evidence_quote="Linux")
    result = await SufficiencyEngine(EngineDependencies(model_call=fake_model([item]))).execute(
        AssessmentRequest(task="Deploy")
    )
    assert result.status is AssessmentStatus.INSUFFICIENT
    assert result.requirements[0].status is RequirementStatus.UNRESOLVED
    assert any(warning.code == "unsupported_evidence_quote" for warning in result.warnings)


async def test_optional_prerequisite_of_required_requirement_is_clarified():
    root = proposal(
        key="service",
        description="Service to deploy",
        status="available",
        evidence_quote="service",
        dependencies=["platform"],
        necessity="not_needed",
    )
    dependency = proposal(classification="optional")

    async def interrupt(payload):
        assert payload.questions[0].requirement_ids == (payload.requirements[1].id,)
        return submission(payload, "Linux")

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([root, dependency], [root, available(dependency, "Linux")]),
            interrupt_call=interrupt,
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    assert result.requirements[1].classification.value == "optional"


async def test_requirement_split_preserves_lineage_and_requires_successors():
    parent = proposal(key="deployment", question="What deployment is needed?")
    region = proposal(key="region", description="Region", question="Which region?")
    platform = proposal(key="platform", question="Which platform?")
    split = {
        "requirements": [region, platform],
        "lineage": [
            {
                "operation": "split",
                "parent_keys": ["deployment"],
                "successor_keys": ["region", "platform"],
            }
        ],
    }

    async def interrupt(payload):
        return InteractionResponse(
            answers=tuple(
                AnswerSubmission(
                    question_id=question.id, values={question.requirement_ids[0]: "approved"}
                )
                for question in payload.questions
            )
        )

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [parent], split, [available(region, "approved"), available(platform, "approved")]
            ),
            interrupt_call=interrupt,
        )
    ).execute(AssessmentRequest(task="Deploy a service"))
    assert result.sufficient
    assert result.requirements[0].lifecycle.value == "superseded"
    original_question = next(
        question
        for question in result.questions
        if result.requirements[0].id in question.requirement_ids
    )
    assert original_question.status is QuestionStatus.SUPERSEDED
    assert not any(
        question.status in {QuestionStatus.PENDING, QuestionStatus.PARTIALLY_ANSWERED}
        for question in result.questions
    )
    change = next(event for event in result.lineage if event.operation == "split")
    assert change.parent_ids == (result.requirements[0].id,)
    assert set(change.successor_ids) == {result.requirements[1].id, result.requirements[2].id}
    assert all(result.requirements[0].id in item.parent_ids for item in result.requirements[1:])


async def test_requirement_merge_preserves_all_parent_identities():
    first = proposal(key="platform", question="Which platform?")
    second = proposal(key="region", description="Region", question="Which region?")
    merged = proposal(key="deployment", description="Deployment", question="Which deployment?")
    change = {
        "requirements": [merged],
        "lineage": [
            {
                "operation": "merge",
                "parent_keys": ["platform", "region"],
                "successor_keys": ["deployment"],
            }
        ],
    }

    async def interrupt(payload):
        return InteractionResponse(
            answers=tuple(
                AnswerSubmission(
                    question_id=question.id, values={question.requirement_ids[0]: "approved"}
                )
                for question in payload.questions
            )
        )

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([first, second], change, [available(merged, "approved")]),
            interrupt_call=interrupt,
        )
    ).execute(AssessmentRequest(task="Deploy a service"))
    assert result.sufficient
    event = next(event for event in result.lineage if event.operation == "merge")
    parents = result.requirements[:2]
    successor = result.requirements[2]
    assert set(event.parent_ids) == {item.id for item in parents}
    assert event.successor_ids == (successor.id,)
    assert set(successor.parent_ids) == set(event.parent_ids)
    assert all(item.lifecycle.value == "superseded" for item in parents)


async def test_merge_after_split_retains_shared_ancestor_evidence():
    parent = proposal(key="original", description="Original target")
    left = proposal(key="left", description="Left target", question="Which left target?")
    right = proposal(key="right", description="Right target", question="Which right target?")
    merged = proposal(key="merged", description="Merged target", question="Which merged target?")
    split = {
        "requirements": [left, right],
        "lineage": [
            {"operation": "split", "parent_keys": ["original"], "successor_keys": ["left", "right"]}
        ],
    }
    merge = {
        "requirements": [available(merged, "approved")],
        "lineage": [
            {"operation": "merge", "parent_keys": ["left", "right"], "successor_keys": ["merged"]}
        ],
    }
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([parent], split, merge), interrupt_call=answer_all("approved")
        )
    ).execute(AssessmentRequest(task="Deploy a service"))
    assert result.sufficient
    by_key = {requirement.key: requirement for requirement in result.requirements}
    assert set(by_key["merged"].parent_ids) == {by_key["left"].id, by_key["right"].id}
    assert by_key["merged"].source_evidence_ids


async def test_only_available_unreferenced_requirement_can_be_retired():
    satisfied = proposal(key="platform", status="available", evidence_quote="Linux")
    remaining = proposal(key="region", description="Region", question="Which region?")
    retired = {
        "requirements": [available(remaining, "eu-west")],
        "lineage": [{"operation": "retire", "parent_keys": ["platform"]}],
    }

    async def interrupt(payload):
        return submission(payload, "eu-west")

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([satisfied, remaining], retired), interrupt_call=interrupt
        )
    ).execute(AssessmentRequest(task="Deploy to Linux"))
    assert result.sufficient
    assert result.requirements[0].lifecycle.value == "retired"
    event = next(event for event in result.lineage if event.operation == "retire")
    assert event.parent_ids == (result.requirements[0].id,)
    assert not event.successor_ids

    unresolved = proposal(key="platform")
    unsafe = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([unresolved, remaining], retired),
            interrupt_call=lambda payload: InteractionResponse(
                answers=(
                    AnswerSubmission(
                        question_id=payload.questions[1].id,
                        values={payload.questions[1].requirement_ids[0]: "eu-west"},
                    ),
                )
            ),
        )
    ).execute(AssessmentRequest(task="Deploy"))
    assert unsafe.status is AssessmentStatus.FAILED
    assert unsafe.errors[-1].code == "model_response_error"


async def test_lineage_cannot_silently_weaken_a_mandatory_requirement():
    parent = proposal(key="parent")
    successor = proposal(key="successor", classification="optional")
    replacement = {
        "requirements": [successor],
        "lineage": [
            {
                "operation": "supersede",
                "parent_keys": ["parent"],
                "successor_keys": ["successor"],
            }
        ],
    }

    async def interrupt(payload):
        return submission(payload, "answer")

    result = await SufficiencyEngine(
        EngineDependencies(model_call=fake_model([parent], replacement), interrupt_call=interrupt)
    ).execute(AssessmentRequest(task="Deploy"))
    assert result.status is AssessmentStatus.FAILED
    assert result.errors[0].code == "model_response_error"


async def test_declined_question_is_not_repeated():
    item = proposal()
    calls = 0

    async def interrupt(payload):
        nonlocal calls
        calls += 1
        question = payload.questions[0]
        return InteractionResponse(
            answers=(AnswerSubmission(question_id=question.id, declined=question.requirement_ids),)
        )

    result = await SufficiencyEngine(
        EngineDependencies(model_call=fake_model([item], [item]), interrupt_call=interrupt)
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert not result.sufficient
    assert result.status is AssessmentStatus.INSUFFICIENT
    assert len(result.blocking_requirements) == 1
    assert calls == 1


@pytest.mark.parametrize(
    ("operation", "parent_keys", "successor_keys"),
    [
        ("split", ["platform"], ["os", "runtime"]),
        ("merge", ["platform", "region"], ["target"]),
        ("supersede", ["platform"], ["runtime"]),
    ],
)
async def test_lineage_preserves_declines(operation, parent_keys, successor_keys):
    def decline(payload):
        question = payload.questions[0]
        return InteractionResponse(
            answers=(AnswerSubmission(question_id=question.id, declined=question.requirement_ids),)
        )

    replacement = {
        "requirements": [proposal(key=key) for key in successor_keys],
        "lineage": [
            {"operation": operation, "parent_keys": parent_keys, "successor_keys": successor_keys}
        ],
    }
    initial = [proposal(key=key) for key in parent_keys]
    engine = SufficiencyEngine(
        EngineDependencies(model_call=fake_model(initial, replacement), interrupt_call=decline)
    )
    result = await engine.execute(AssessmentRequest(task="Deploy the service"))

    assert result.status is AssessmentStatus.FAILED
    assert result.errors[-1].code == "model_response_error"
    assert "declined requirement" in result.errors[-1].message
    assert result.requirements[0].status is RequirementStatus.DECLINED


async def test_approved_safe_assumption_satisfies_only_when_enabled():
    item = proposal(
        necessity="may_assume",
        answer_type="integer",
        question=None,
        assumption={"description": "One replica", "value": 1, "risk": "low", "reversible": True},
    )

    async def approve(payload):
        return InteractionResponse(assumption_approvals={payload.assumptions[0].id: True})

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [item]),
            interrupt_call=approve,
            config=EngineConfig(allow_assumptions=True),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    assert result.assumptions[0].status is AssumptionStatus.APPROVED
    disabled = await SufficiencyEngine(EngineDependencies(model_call=fake_model([item]))).execute(
        AssessmentRequest(task="Deploy the service")
    )
    assert not disabled.sufficient
    assert disabled.blocking_requirements


async def test_empty_discovery_and_iteration_limit_fail_closed():
    empty = await SufficiencyEngine(EngineDependencies(model_call=fake_model([]))).execute(
        AssessmentRequest(task="A task")
    )
    assert empty.status is AssessmentStatus.INSUFFICIENT
    assert empty.warnings[0].code == "empty_discovery"
    item = proposal()

    async def no_answer(payload):
        return InteractionResponse(answers=(AnswerSubmission(question_id=payload.questions[0].id),))

    limited = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [item], [item]),
            interrupt_call=no_answer,
            config=EngineConfig(
                max_iterations=2,
            ),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert limited.status is AssessmentStatus.ITERATION_LIMIT_REACHED
    assert limited.iteration_count == 2
    assert limited.blocking_requirements
    assert limited.provenance is not None


class FlakyArchive(InMemorySemanticArchive):
    def __init__(self):
        super().__init__()
        self.fail_once = True

    async def record(self, artifact):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("private")
        await super().record(artifact)


class WriteThenFailArchive(InMemorySemanticArchive):
    async def record(self, artifact):
        await super().record(artifact)
        raise RuntimeError("acknowledgement lost after write")


async def test_failed_preview_audit_is_not_advertised_as_resumable():
    item = proposal(status="available", evidence_quote="Linux", necessity="not_needed")
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [item]),
            audit=AGXAIAudit(AuditConfig(archive=FlakyArchive())),
        )
    )
    failed = await engine.execute(AssessmentRequest(task="Deploy Linux", preview_only=True))
    assert failed.status is AssessmentStatus.FAILED
    assert not failed.sufficient
    assert failed.errors[-1].code == "provenance_error"
    assert not failed.errors[-1].retryable
    assert "not saved" in failed.errors[-1].message
    assert failed.provenance is None
    assert failed.preview_run_id is not None
    context = ExecutionContext(
        application_id=engine.application_id,
        tenant_id=engine.tenant_id,
        graph_id="sufficiency-engine",
        run_id=failed.preview_run_id,
        thread_id=failed.session_id,
    )
    query = StoreFilter(
        application_id=engine.application_id, tenant_id=engine.tenant_id, run_id=context.run_id
    )
    assert [record async for record in engine.audit.store.query(query)]
    await engine.delete_preview_audit(
        DeletePreviewAuditRequest(session_id=failed.session_id, run_id=failed.preview_run_id)
    )
    assert not [record async for record in engine.audit.store.query(query)]
    assert not await engine.audit.archive.list_run(context=context)
    assert await engine.persistence.load(engine._scope(failed.session_id)) is None
    fresh = await engine.execute(AssessmentRequest(task="Deploy Linux", preview_only=True))
    assert fresh.sufficient
    assert fresh.assessment_id != failed.assessment_id


async def test_failed_preview_cleanup_removes_partially_written_archive():
    item = proposal(status="available", evidence_quote="Linux", necessity="not_needed")
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item]),
            audit=AGXAIAudit(AuditConfig(archive=WriteThenFailArchive())),
        )
    )
    result = await engine.execute(AssessmentRequest(task="Linux", preview_only=True))
    assert result.status is AssessmentStatus.FAILED
    assert result.provenance is None and result.preview_run_id is not None
    context = ExecutionContext(
        application_id=engine.application_id,
        tenant_id=engine.tenant_id,
        graph_id="sufficiency-engine",
        run_id=result.preview_run_id,
        thread_id=result.session_id,
    )
    assert await engine.audit.archive.list_run(context=context)
    await engine.delete_preview_audit(
        DeletePreviewAuditRequest(session_id=result.session_id, run_id=result.preview_run_id)
    )
    assert not await engine.audit.archive.list_run(context=context)


async def test_failed_provenance_preserves_intent_and_resume_does_not_repeat_model():
    calls = 0
    model = fake_model(
        [proposal(status="available", evidence_quote="Linux", necessity="not_needed")]
    )

    async def counted(messages):
        nonlocal calls
        calls += 1
        return await model(messages)

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=counted, audit=AGXAIAudit(AuditConfig(archive=FlakyArchive()))
        )
    )
    failed = await engine.execute(AssessmentRequest(task="Deploy Linux"))
    assert failed.status is AssessmentStatus.FAILED
    assert failed.errors[-1].code == "provenance_error"
    resumed = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=failed.session_id, resume=True)
    )
    assert resumed.sufficient
    assert calls == 1


async def test_failed_invalid_answer_audit_is_replayed_before_response_recovery():
    item = proposal()
    archive = FlakyArchive()
    archive.fail_once = False
    payloads = []

    async def interrupt(payload):
        payloads.append(payload)
        archive.fail_once = True
        return {"answers": [{"question_id": "invalid"}]}

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Linux")]),
            interrupt_call=interrupt,
            audit=AGXAIAudit(AuditConfig(archive=archive)),
        )
    )
    failed = await engine.execute(AssessmentRequest(task="Deploy", session_id="bad-answer-audit"))
    assert failed.errors[-1].code == "provenance_error"
    response = submission(payloads[0], "Linux")
    recovered = await engine.execute(
        AssessmentRequest(
            task="Deploy", session_id="bad-answer-audit", resume=True, response=response
        )
    )
    assert recovered.sufficient
    assert len(payloads) == 1


async def test_partial_terminal_write_after_committed_pause_is_safely_replayed():
    class AcknowledgementLossArchive(InMemorySemanticArchive):
        fail_after_write = False

        async def record(self, artifact):
            await super().record(artifact)
            if self.fail_after_write:
                self.fail_after_write = False
                raise RuntimeError("acknowledgement lost")

    archive = AcknowledgementLossArchive()
    item = proposal()
    calls = []

    def interrupt(payload):
        calls.append(payload)
        archive.fail_after_write = True
        return submission(payload, "Linux")

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Linux")]),
            interrupt_call=interrupt,
            audit=AGXAIAudit(AuditConfig(archive=archive)),
        )
    )
    failed = await engine.execute(AssessmentRequest(task="Deploy", session_id="partial-terminal"))
    assert failed.errors[-1].code == "provenance_error"
    restored = await engine.execute(
        AssessmentRequest(task="Deploy", session_id="partial-terminal", resume=True)
    )
    assert restored.sufficient
    assert len(calls) == 1


async def test_ambiguous_callback_is_not_replayed_and_explicit_response_recovers():
    item = proposal()
    calls = 0

    async def fail(_payload):
        nonlocal calls
        calls += 1
        raise RuntimeError("provider may have sent a message")

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Linux")]), interrupt_call=fail
        )
    )
    failed = await engine.execute(AssessmentRequest(task="Deploy"))
    assert failed.errors[-1].code == "clarification_callback_error"
    question = failed.questions[0]
    again = await engine.execute(
        AssessmentRequest(task="Deploy", session_id=failed.session_id, resume=True)
    )
    assert again.errors[-1].code == "interaction_ambiguous"
    answer = InteractionResponse(
        answers=(
            AnswerSubmission(
                question_id=question.id, values={question.requirement_ids[0]: "Linux"}
            ),
        )
    )
    recovered = await engine.execute(
        AssessmentRequest(task="Deploy", session_id=failed.session_id, resume=True, response=answer)
    )
    assert recovered.sufficient
    assert calls == 1


async def test_cancellation_and_same_session_conflict():
    entered = asyncio.Event()
    release = asyncio.Event()
    item = proposal()

    async def interrupt(_payload):
        entered.set()
        await release.wait()
        return InteractionResponse(cancelled=True)

    engine = SufficiencyEngine(
        EngineDependencies(model_call=fake_model([item]), interrupt_call=interrupt)
    )
    task = asyncio.create_task(
        engine.execute(AssessmentRequest(task="Deploy", session_id="shared"))
    )
    await entered.wait()
    with pytest.raises(SessionConflictError):
        await engine.execute(AssessmentRequest(task="Deploy", session_id="shared", resume=True))
    release.set()
    result = await task
    assert result.status is AssessmentStatus.CANCELLED
    assert not result.sufficient


async def test_concurrent_sessions_and_engines_remain_isolated():
    async def model(messages):
        await asyncio.sleep(0)
        task = json.loads(messages[-1]["content"])["task"]
        return {
            "requirements": [
                proposal(status="available", evidence_quote=task, necessity="not_needed")
            ]
        }

    first = SufficiencyEngine(EngineDependencies(model_call=model, tenant_id="tenant-a"))
    second = SufficiencyEngine(
        EngineDependencies(
            model_call=model,
            tenant_id="tenant-b",
            persistence=first.persistence,
            audit=first.audit,
        )
    )
    inputs = [f"Task {index}" for index in range(20)]
    results = await asyncio.gather(
        *(
            (first if index % 2 == 0 else second).execute(
                AssessmentRequest(task=task, session_id=f"s{index}")
            )
            for index, task in enumerate(inputs)
        )
    )
    assert all(result.sufficient for result in results)
    assert len({result.assessment_id for result in results}) == len(inputs)
    assert len({result.provenance.run_id for result in results if result.provenance}) == len(inputs)
    assert all(result.session_id == f"s{index}" for index, result in enumerate(results))
    for index in range(len(inputs)):
        other = second if index % 2 == 0 else first
        assert await other.persistence.load(other._scope(f"s{index}")) is None


async def test_task_input_utf8_limits_and_invalid_unicode_are_rejected_explicitly():
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [proposal(status="available", evidence_quote="é", necessity="not_needed")]
            ),
            config=EngineConfig(
                limits=Limits(max_input_bytes=128),
            ),
        )
    )
    assert (await engine.execute(AssessmentRequest(task="é" * 64))).sufficient
    with pytest.raises(ConfigurationError, match="size limit"):
        await engine.execute(AssessmentRequest(task="é" * 64 + "x"))
    with pytest.raises(ValidationError, match="UTF-8"):
        await engine.execute(AssessmentRequest(task="\ud800"))


async def test_oversized_clarification_callback_is_rejected_before_cancellation():
    def interrupt(payload):
        question = payload.questions[0]
        return {
            "cancelled": True,
            "answers": [
                {
                    "question_id": str(question.id),
                    "values": {str(question.requirement_ids[0]): "é" * 600_000},
                }
            ],
        }

    engine = SufficiencyEngine(
        EngineDependencies(model_call=fake_model([proposal()]), interrupt_call=interrupt)
    )
    result = await engine.execute(AssessmentRequest(task="Deploy"))
    assert result.status is AssessmentStatus.FAILED
    assert result.errors[-1].code == "clarification_error"
    assert not result.answers


async def test_oversized_explicit_response_is_rejected_before_session_io():
    engine = SufficiencyEngine(EngineDependencies(model_call=AsyncMock()))
    engine.persistence.acquire = AsyncMock(side_effect=AssertionError("session IO was attempted"))
    response = InteractionResponse(
        answers=(AnswerSubmission(question_id=uuid4(), values={uuid4(): "é" * 600_000}),)
    )
    with pytest.raises(ClarificationError, match="response.*size"):
        await engine.execute(
            AssessmentRequest(task="Deploy", session_id="large", resume=True, response=response)
        )
    engine.persistence.acquire.assert_not_awaited()


async def test_callback_response_accepts_uuid_keys_within_configured_limit():
    item = proposal()

    def interrupt(payload):
        question = payload.questions[0]
        return {
            "answers": [
                {"question_id": question.id, "values": {question.requirement_ids[0]: "Linux"}}
            ]
        }

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Linux")]),
            interrupt_call=interrupt,
            config=EngineConfig(limits=Limits(max_clarification_bytes=512)),
        )
    )
    assert (await engine.execute(AssessmentRequest(task="Deploy"))).sufficient
    with pytest.raises(ValidationError):
        Limits(max_clarification_bytes=int("0"))


async def test_heartbeat_renews_a_long_running_session_and_fences_other_writers():
    class TrackingPersistence(InMemoryPersistence):
        def __init__(self):
            super().__init__()
            self.renewals = 0

        async def renew(self, request: RenewSessionRequest):
            self.renewals += 1
            await super().renew(request)

    entered = asyncio.Event()
    finish = asyncio.Event()

    async def model(_messages):
        entered.set()
        await finish.wait()
        return {"requirements": [proposal(status="available", evidence_quote="Linux")]}

    persistence = TrackingPersistence()
    engine = SufficiencyEngine(EngineDependencies(model_call=model, persistence=persistence))
    other = SufficiencyEngine(EngineDependencies(model_call=model, persistence=persistence))
    engine._lease_seconds = 0.3
    task = asyncio.create_task(
        engine.execute(AssessmentRequest(task="Deploy Linux", session_id="shared-lease"))
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(0.7)
        with pytest.raises(SessionConflictError):
            await other.execute(
                AssessmentRequest(task="Deploy Linux", session_id="shared-lease", resume=True)
            )
        assert persistence.renewals >= 3
    finally:
        finish.set()
    assert (await asyncio.wait_for(task, 2)).sufficient


async def test_lost_lease_cancels_execution_and_releases_the_claim():
    class LostLeasePersistence(InMemoryPersistence):
        def __init__(self):
            super().__init__()
            self.renewals = 0

        async def renew(self, request: RenewSessionRequest):
            self.renewals += 1
            if self.renewals > 1:
                raise SessionConflictError("session lease lost")
            await super().renew(request)

    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def model(_messages):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    persistence = LostLeasePersistence()
    engine = SufficiencyEngine(EngineDependencies(model_call=model, persistence=persistence))
    engine._lease_seconds = 0.3
    task = asyncio.create_task(
        engine.execute(AssessmentRequest(task="Deploy", session_id="lost-lease"))
    )
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(SessionConflictError, match="lease lost"):
        await asyncio.wait_for(task, 2)
    assert cancelled.is_set()
    scope = engine._scope("lost-lease")
    claim = await persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=1)
    )
    await persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))


@pytest.mark.parametrize("external_cancel", [False, True])
async def test_lost_lease_does_not_leave_or_swallow_task_cancellation(external_cancel):
    owner: list[asyncio.Task] = []

    class LostLeasePersistence(InMemoryPersistence):
        renewals = 0

        async def renew(self, request: RenewSessionRequest):
            self.renewals += 1
            if self.renewals > 1:
                if external_cancel:
                    owner[0].cancel()
                raise SessionConflictError("session lease lost")
            await super().renew(request)

    async def model(_messages):
        await asyncio.Event().wait()

    engine = SufficiencyEngine(
        EngineDependencies(model_call=model, persistence=LostLeasePersistence())
    )
    engine._lease_seconds = 0.3

    async def run():
        current = asyncio.current_task()
        assert current is not None
        owner.append(current)
        try:
            await engine.execute(AssessmentRequest(task="Deploy", session_id="lease-cancel"))
        except SessionConflictError:
            return current.cancelling()

    task = asyncio.create_task(run())
    if external_cancel:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    else:
        assert await asyncio.wait_for(task, 2) == 0


async def test_stalled_lease_renewal_cancels_execution_and_releases_the_claim():
    class StalledRenewal(InMemoryPersistence):
        def __init__(self):
            super().__init__()
            self.renewals = 0

        async def renew(self, request: RenewSessionRequest):
            self.renewals += 1
            if self.renewals > 1:
                await asyncio.Event().wait()
            await super().renew(request)

    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def model(_messages):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    persistence = StalledRenewal()
    engine = SufficiencyEngine(EngineDependencies(model_call=model, persistence=persistence))
    engine._lease_seconds = 0.3
    task = asyncio.create_task(
        engine.execute(AssessmentRequest(task="Deploy", session_id="stalled-lease"))
    )
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(PersistenceError, match="renewal timed out"):
        await asyncio.wait_for(task, 2)
    assert cancelled.is_set()
    scope = engine._scope("stalled-lease")
    claim = await persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=1)
    )
    await persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))


async def test_cancellation_releases_the_lease_and_stops_its_heartbeat():
    entered = asyncio.Event()

    async def model(_messages):
        entered.set()
        await asyncio.Event().wait()

    engine = SufficiencyEngine(EngineDependencies(model_call=model))
    engine._lease_seconds = 0.3
    task = asyncio.create_task(
        engine.execute(AssessmentRequest(task="Deploy", session_id="cancelled-lease"))
    )
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    scope = engine._scope("cancelled-lease")
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=1)
    )
    await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))


def test_lease_budget_covers_maximum_model_retries_and_backoff():
    config = EngineConfig(max_model_retries=10, limits=Limits(callback_timeout_seconds=10))
    engine = SufficiencyEngine(EngineDependencies(model_call=lambda _messages: {}, config=config))
    backoff = sum(min(0.1 * (2**attempt), 1.0) for attempt in range(10))
    assert engine._lease_seconds > 11 * 10 + backoff + engine.audit.operation_timeout


@pytest.mark.parametrize(
    "values",
    [
        {"max_iterations": True},
        {"max_model_retries": "2"},
        {"require_optional": "yes"},
        {"allow_assumptions": 1},
    ],
)
def test_engine_config_rejects_coerced_scalar_values(values):
    with pytest.raises(ValidationError):
        EngineConfig(**values)


@pytest.mark.parametrize("timeout", [True, float("nan"), float("inf"), 0, -1, "1"])
def test_callback_timeout_must_be_a_finite_positive_number(timeout):
    with pytest.raises(ValidationError):
        Limits(callback_timeout_seconds=timeout)


async def test_terminal_callback_failure_is_explicit_and_never_automatically_replayed():
    calls = 0

    async def notify(_result):
        nonlocal calls
        calls += 1
        raise RuntimeError("sent but acknowledgement failed")

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")]),
            command_call=notify,
        )
    )
    with pytest.raises(CallbackError, match="notification failed"):
        await engine.execute(AssessmentRequest(task="Linux", session_id="notify"))
    with pytest.raises(CallbackError, match="ambiguous"):
        await engine.execute(AssessmentRequest(task="Linux", session_id="notify", resume=True))
    assert calls == 1


class FailingDeletionArchive(InMemorySemanticArchive):
    def __init__(self):
        super().__init__()
        self.fail_once = True

    async def delete_run(self, context):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("deletion failed after a partial external side effect")
        return await super().delete_run(context)


async def test_partial_deletion_is_tombstoned_until_retry():
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")]),
            audit=AGXAIAudit(AuditConfig(archive=FailingDeletionArchive())),
        )
    )
    result = await engine.execute(AssessmentRequest(task="Linux"))
    with pytest.raises(ProvenanceError, match="provenance deletion failed"):
        await engine.delete_session(DeleteSessionRequest(session_id=result.session_id))
    with pytest.raises(PersistenceError, match="deletion is pending"):
        await engine.execute(
            AssessmentRequest(task="Linux", session_id=result.session_id, resume=True)
        )
    await engine.delete_session(DeleteSessionRequest(session_id=result.session_id))
    assert await engine.persistence.load(engine._scope(result.session_id)) is None


async def test_preview_cleanup_is_scoped_idempotent_and_preserves_sessions_and_other_runs():
    item = proposal(status="available", evidence_quote="Linux", necessity="not_needed")
    audit = AGXAIAudit(AuditConfig())
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [item], [item]), audit=audit, tenant_id="one"
        )
    )
    session = await engine.execute(AssessmentRequest(task="Linux", session_id="shared"))
    first = await engine.execute(
        AssessmentRequest(task="Linux", session_id="shared", preview_only=True)
    )
    second = await engine.execute(
        AssessmentRequest(task="Linux", session_id="shared", preview_only=True)
    )
    assert first.preview_run_id is not None and first.provenance is not None
    assert session.provenance is not None
    assert first.preview_run_id == first.provenance.run_id
    assert second.preview_run_id is not None
    assert session.preview_run_id is None
    stored = await engine.persistence.load(engine._scope("shared"))
    assert stored is not None

    def context(run_id, tenant="one"):
        return ExecutionContext(
            application_id=engine.application_id,
            tenant_id=tenant,
            graph_id="sufficiency-engine",
            run_id=run_id,
            thread_id="shared",
        )

    def query(run_id, tenant="one"):
        return StoreFilter(application_id=engine.application_id, tenant_id=tenant, run_id=run_id)

    other = SufficiencyEngine(
        EngineDependencies(model_call=fake_model([item]), audit=audit, tenant_id="two")
    )
    await other.delete_preview_audit(
        DeletePreviewAuditRequest(session_id="shared", run_id=first.preview_run_id)
    )
    other_app = SufficiencyEngine(
        EngineDependencies(model_call=fake_model([item]), audit=audit, application_id="other")
    )
    await other_app.delete_preview_audit(
        DeletePreviewAuditRequest(session_id="shared", run_id=first.preview_run_id)
    )
    assert await audit.archive.list_run(context=context(first.preview_run_id))
    assert [record async for record in audit.store.query(query(first.preview_run_id))]
    with pytest.raises(ProvenanceError, match="preview audit does not match"):
        await engine.delete_preview_audit(
            DeletePreviewAuditRequest(session_id="different-session", run_id=first.preview_run_id)
        )
    with pytest.raises(ValidationError, match="UUID version 4"):
        DeletePreviewAuditRequest(session_id="shared", run_id=session.provenance.run_id)
    await engine.delete_preview_audit(
        DeletePreviewAuditRequest(session_id="shared", run_id=first.preview_run_id)
    )
    await engine.delete_preview_audit(
        DeletePreviewAuditRequest(session_id="shared", run_id=first.preview_run_id)
    )
    assert not await audit.archive.list_run(context=context(first.preview_run_id))
    assert not [record async for record in audit.store.query(query(first.preview_run_id))]
    assert await audit.archive.list_run(context=context(second.preview_run_id))
    assert await audit.archive.list_run(context=context(session.provenance.run_id))
    assert await engine.persistence.load(engine._scope("shared")) == stored
    assert (
        await engine.execute(AssessmentRequest(task="Linux", session_id="shared", resume=True))
    ) == session
    await engine.delete_session(DeleteSessionRequest(session_id="shared"))
    assert await audit.archive.list_run(context=context(second.preview_run_id))


def test_preview_cleanup_rejects_invalid_identifiers():
    with pytest.raises(ValidationError, match="run_id"):
        DeletePreviewAuditRequest.model_validate({"session_id": "valid", "run_id": "not-a-uuid"})
    with pytest.raises(ValidationError, match="session_id"):
        DeletePreviewAuditRequest(session_id="", run_id=uuid4())


async def test_preview_cleanup_can_retry_after_partial_deletion():
    item = proposal(status="available", evidence_quote="Linux", necessity="not_needed")
    audit = AGXAIAudit(AuditConfig(archive=FailingDeletionArchive()))
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item]), audit=audit))
    result = await engine.execute(AssessmentRequest(task="Linux", preview_only=True))
    assert result.preview_run_id is not None
    context = ExecutionContext(
        application_id=engine.application_id,
        tenant_id=engine.tenant_id,
        graph_id="sufficiency-engine",
        run_id=result.preview_run_id,
        thread_id=result.session_id,
    )
    query = StoreFilter(
        application_id=engine.application_id, tenant_id=engine.tenant_id, run_id=context.run_id
    )
    with pytest.raises(ProvenanceError, match="provenance deletion failed"):
        await engine.delete_preview_audit(
            DeletePreviewAuditRequest(session_id=result.session_id, run_id=result.preview_run_id)
        )
    assert not [record async for record in audit.store.query(query)]
    assert await audit.archive.list_run(context=context)
    with pytest.raises(ProvenanceError, match="preview audit does not match"):
        await engine.delete_preview_audit(
            DeletePreviewAuditRequest(session_id="different-session", run_id=result.preview_run_id)
        )
    await engine.delete_preview_audit(
        DeletePreviewAuditRequest(session_id=result.session_id, run_id=result.preview_run_id)
    )
    assert not await audit.archive.list_run(context=context)


async def test_unresolved_reassessment_cannot_reuse_a_structurally_valid_answer():
    item = proposal(key="region", description="Deployment region", question="Which region?")
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [item]),
            interrupt_call=lambda payload: submission(payload, "Linux"),
            config=EngineConfig(
                max_iterations=1,
            ),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.status is AssessmentStatus.ITERATION_LIMIT_REACHED
    assert not result.sufficient
    assert result.requirements[0].status.value == "unresolved"
    assert not result.requirements[0].source_evidence_ids
    assert result.answers[0].value == "Linux"
    assert result.answers[0].status is AnswerStatus.AMBIGUOUS


@pytest.mark.parametrize(
    "updates",
    [
        {"description": "Deployment region"},
        {"answer_type": "integer"},
        {"constraints": {"choices": ["Europe"]}},
        {"answer_slot": "region"},
    ],
)
async def test_requirement_identity_drift_requires_explicit_lineage(updates):
    item = proposal()
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [{**item, **updates}]),
            interrupt_call=lambda payload: submission(payload, "Linux"),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.status is AssessmentStatus.FAILED
    assert result.errors[-1].code == "model_response_error"
    assert "identity" in result.errors[-1].message


async def test_new_requirement_cannot_borrow_another_requirements_answer():
    platform = proposal()
    region = proposal(key="region", description="Geographic deployment region")
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [platform],
                [available(platform, "Linux"), available(region, "Linux")],
                [available(platform, "Linux"), available(region, "Linux")],
            ),
            interrupt_call=lambda payload: submission(payload, "Linux"),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    assert any(warning.code == "unsupported_evidence_quote" for warning in result.warnings)
    region_requirement = next(item for item in result.requirements if item.key == "region")
    assert any(answer.requirement_id == region_requirement.id for answer in result.answers)


async def test_existing_requirement_cannot_cite_a_sibling_answer():
    platform = proposal()
    region = proposal(key="region", description="Deployment region", question="Which region?")

    async def interrupt(payload):
        return InteractionResponse(
            answers=(
                AnswerSubmission(
                    question_id=payload.questions[0].id,
                    values={payload.questions[0].requirement_ids[0]: "Linux"},
                ),
            )
        )

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [platform, region],
                [available(platform, "Linux"), available(region, "Linux")],
                [available(platform, "Linux"), available(region, "Linux")],
            ),
            interrupt_call=interrupt,
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    assert any(warning.code == "unsupported_evidence_quote" for warning in result.warnings)


async def test_mismatched_owned_answer_quote_does_not_establish_availability():
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([])))
    state = engine._new_state("Deploy", engine._scope("test"), ())
    requirement_id = uuid4()
    state.answers.append(
        Answer(
            question_id=uuid4(),
            requirement_id=requirement_id,
            value="Linux",
            status=AnswerStatus.VALID,
        )
    )

    evidence = engine._evidence_for_quote(state, "Windows", frozenset({requirement_id}))

    assert evidence == ()
    assert state.warnings[0].code == "unsupported_evidence_quote"


async def test_explicit_supersede_lineage_may_carry_parent_answer_evidence():
    platform = proposal()
    runtime = proposal(key="runtime", description="Runtime operating system")
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [platform],
                {
                    "requirements": [available(runtime, "Linux")],
                    "lineage": [
                        {
                            "operation": "supersede",
                            "parent_keys": ["platform"],
                            "successor_keys": ["runtime"],
                        }
                    ],
                },
            ),
            interrupt_call=lambda payload: submission(payload, "Linux"),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    parent, successor = result.requirements
    assert parent.lifecycle.value == "superseded"
    assert successor.source_evidence_ids == (
        uuid5(
            result.assessment_id,
            f"answer-evidence:{result.answers[0].id}",
        ),
    )


async def test_task_sources_are_preserved_without_claim_specific_attribution():
    first = proposal(status="available", evidence_quote="Linux")
    second = proposal(
        key="region", description="Region", status="available", evidence_quote="Europe"
    )
    sources = (uuid4(), uuid4())
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([first, second])))
    result = await engine.execute(
        AssessmentRequest(task="Deploy Linux in Europe", source_references=sources)
    )
    task_evidence = uuid5(result.assessment_id, "task-input")
    assert result.sufficient
    assert all(item.source_evidence_ids == (task_evidence,) for item in result.requirements)
    assert result.provenance is not None
    assert {uuid5(result.assessment_id, f"source:{source}") for source in sources}.issubset(
        result.provenance.evidence_ids
    )


async def test_malformed_standalone_response_consumes_persisted_interaction_budget():
    item = proposal()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item]),
            interrupt_call=lambda _payload: {"answers": [{"question_id": "bad"}]},
            config=EngineConfig(
                max_iterations=2,
            ),
        )
    )
    first = await engine.execute(AssessmentRequest(task="Deploy"))
    assert first.status is AssessmentStatus.FAILED
    assert first.iteration_count == 1
    assert first.provenance is not None
    events = [
        event
        async for event in engine.audit.store.query(
            StoreFilter(
                application_id="application",
                tenant_id="default",
                run_id=first.provenance.run_id,
                item_type=InterruptEvent,
            )
        )
        if isinstance(event, InterruptEvent)
    ]
    assert any(event.interaction.metadata.get("validation_status") == "invalid" for event in events)
    second = await engine.execute(
        AssessmentRequest(
            task="Deploy",
            session_id=first.session_id,
            resume=True,
            response=InteractionResponse(answers=(AnswerSubmission(question_id=uuid4()),)),
        )
    )
    assert second.status is AssessmentStatus.ITERATION_LIMIT_REACHED
    assert second.iteration_count == 2
    assert second.provenance is not None


SOURCE = uuid4()


def answer_all(value):
    def interrupt(payload):
        return InteractionResponse(
            answers=tuple(
                AnswerSubmission(
                    question_id=question.id,
                    values={requirement_id: value for requirement_id in question.requirement_ids},
                )
                for question in payload.questions
            )
        )

    return interrupt


def failing_interrupt(_payload):
    raise RuntimeError("delivery outcome unknown")


def reseal(engine, payload):
    """Seal edited state as any writer can without integrity_key: unkeyed, with its salt."""
    payload = {key: value for key, value in payload.items() if key != "integrity_seal"}
    if payload.get("integrity_key_id") is not None:
        payload["integrity_key_id"] = None
    try:
        state = AssessmentState.model_validate(payload)
    except ValidationError:
        return payload
    keyless = SufficiencyEngine(EngineDependencies(model_call=engine.model_call))
    return {**payload, "integrity_seal": keyless._state_seal(state, payload)}


async def edit_stored_state(engine, session_id, mutate):
    scope = engine._scope(session_id)
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    try:
        stored = await engine.persistence.load(scope)
        assert stored is not None
        payload = thaw_object(stored.state)
        payload.pop("integrity_seal")
        mutate(payload)
        await engine.persistence.save(
            SaveSessionRequest(
                scope=scope,
                state=reseal(engine, payload),
                expected_revision=stored.revision,
                claim=claim,
            )
        )
    finally:
        await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))


async def edit_and_reaudit_state(engine, session_id, mutate):
    scope = engine._scope(session_id)
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    try:
        stored = await engine.persistence.load(scope)
        assert stored is not None
        state = engine._unseal(stored.state)
        mutate(state)
        engine._prepare_audit(state, "pending", terminal=False)
        await engine._commit_audit(state)
        await engine.persistence.save(
            SaveSessionRequest(
                scope=scope,
                state=engine._seal(state),
                expected_revision=stored.revision,
                claim=claim,
            )
        )
    finally:
        await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"model_call": "not callable"}, "model_call"),
        ({"interrupt_call": 1}, "interrupt_call"),
        ({"command_call": 1}, "command_call"),
        ({"telemetry_call": 1}, "telemetry_call"),
        ({"config": object()}, "config"),
        (
            {
                "config": EngineConfig(
                    max_model_retries=10, limits=Limits(callback_timeout_seconds=1e308)
                )
            },
            "callback timeout is too large",
        ),
        ({"max_iterations": -1}, "max_iterations"),
        ({"max_model_retries": 11}, "max_model_retries"),
        ({"tenant_id": "tenant with spaces"}, "tenant_id"),
        ({"application_id": ""}, "application_id"),
        ({"persistence": object()}, "PersistenceABC"),
        ({"audit": object()}, "AGXAIAudit"),
        ({"embedding_model": object()}, "EmbeddingModelABC"),
        ({"integrity_key": b"short"}, "integrity_key must be at least 32 bytes"),
        ({"integrity_key": "k" * 40}, "valid bytes"),
        (
            {"integrity_key": b"k" * 32, "previous_integrity_keys": (b"short",)},
            "integrity_key must be at least 32 bytes",
        ),
        (
            {"integrity_key": b"k" * 32, "previous_integrity_keys": (b"k" * 32,)},
            "integrity keys must be distinct",
        ),
        ({"previous_integrity_keys": (b"k" * 32,)}, "require an integrity_key"),
        ({"previous_integrity_keys": b"k" * 32}, "previous_integrity_keys"),
        ({"previous_integrity_keys": None}, "previous_integrity_keys"),
    ],
)
def test_invalid_engine_configuration_is_rejected(options, message):
    with pytest.raises((ConfigurationError, ValidationError), match=message):
        if "max_iterations" in options or "max_model_retries" in options:
            options = {"config": EngineConfig(**options)}
        arguments: dict[str, Any] = {"model_call": fake_model([]), **options}
        SufficiencyEngine(EngineDependencies(**arguments))


async def test_execute_rejects_non_request_values_before_model_call():
    calls = []

    def model(_messages):
        calls.append(True)
        return {"requirements": []}

    invalid: Any = {"task": "Deploy"}
    with pytest.raises(ConfigurationError, match="must be an AssessmentRequest"):
        await SufficiencyEngine(EngineDependencies(model_call=model)).execute(invalid)
    assert not calls


def test_internal_task_entry_rejects_invalid_integration_values():
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([])))
    scope = engine._scope("invalid-integration")
    for task, message in (("", "nonempty"), ("\ud800", "valid UTF-8")):
        with pytest.raises(ConfigurationError, match=message):
            engine._new_state(task, scope, ())
    invalid: Any = ("not-a-uuid",)
    with pytest.raises(ConfigurationError, match="must be UUIDs"):
        engine._new_state("Deploy", scope, invalid)
    source = uuid4()
    with pytest.raises(ConfigurationError, match="must be unique"):
        engine._new_state("Deploy", scope, (source, source))


def test_contradictory_requirement_cannot_be_retired_even_if_marked_available():
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([])))
    state = engine._new_state("Deploy", engine._scope("conflict-retire"), ())
    requirement = Requirement(
        key="platform",
        description="Platform",
        classification=RequirementClassification.MANDATORY,
        status=RequirementStatus.AVAILABLE,
        source_evidence_ids=(uuid4(),),
    )
    state.requirements = [requirement]
    state.unresolved_contradictions.add(requirement.id)
    response = DiscoveryResponse.model_validate(
        {
            "requirements": [],
            "lineage": [{"operation": "retire", "parent_keys": ["platform"]}],
        }
    )
    with pytest.raises(ModelResponseError, match="contradictory requirement cannot be retired"):
        engine._apply_lineage(state, {"platform": requirement}, {"platform"}, response)


async def test_resume_recovers_a_session_saved_before_its_first_model_call():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    scope = engine._scope("abandoned-before-discovery")
    state = engine._new_state("Deploy Linux", scope, ())
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    try:
        await engine.persistence.save(
            SaveSessionRequest(
                scope=scope, state=engine._seal(state), expected_revision=None, claim=claim
            )
        )
    finally:
        await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
    result = await engine.execute(
        AssessmentRequest(task="Deploy Linux", session_id=scope.session_id, resume=True)
    )
    assert result.sufficient


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"task": "   "}, "nonempty text"),
        ({"task": None}, "valid string"),
        ({"task": "Deploy", "resume": True}, "requires a session ID"),
        ({"task": "Deploy", "response": InteractionResponse()}, "requires resume=True"),
        ({"task": "Deploy", "session_id": ""}, "session_id"),
        ({"task": "Deploy", "session_id": "  "}, "session_id"),
        ({"task": "Deploy", "session_id": "not/opaque"}, "session_id"),
        ({"task": "Deploy", "session_id": "missing", "resume": True}, "does not exist"),
        (
            {
                "task": "Deploy",
                "session_id": "refs",
                "source_references": (uuid4(), uuid4(), SOURCE),
            },
            "source reference limit",
        ),
        (
            {"task": "Deploy", "session_id": "refs", "source_references": (str(SOURCE),)},
            "UUID",
        ),
        (
            {"task": "Deploy", "session_id": "refs", "source_references": (SOURCE, SOURCE)},
            "must be unique",
        ),
    ],
)
async def test_invalid_execute_arguments_are_rejected_without_creating_sessions(options, message):
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal()]),
            config=EngineConfig(limits=Limits(max_requirements=2)),
        )
    )
    with pytest.raises((ConfigurationError, ValidationError), match=message):
        await engine.execute(AssessmentRequest(**options))
    for session_id in ("missing", "refs"):
        assert await engine.persistence.load(engine._scope(session_id)) is None


async def test_existing_session_must_be_resumed_with_matching_inputs():
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")])
        )
    )
    result = await engine.execute(
        AssessmentRequest(task="Linux", session_id="existing", source_references=(SOURCE,))
    )
    with pytest.raises(SessionConflictError, match="already exists"):
        await engine.execute(AssessmentRequest(task="Linux", session_id="existing"))
    with pytest.raises(ConfigurationError, match="does not match"):
        await engine.execute(AssessmentRequest(task="Windows", session_id="existing", resume=True))
    with pytest.raises(ConfigurationError, match="source references do not match"):
        await engine.execute(
            AssessmentRequest(
                task="Linux", session_id="existing", resume=True, source_references=(uuid4(),)
            )
        )
    with pytest.raises(ConfigurationError, match="source references do not match"):
        await engine.execute(
            AssessmentRequest(
                task="Linux", session_id="existing", resume=True, source_references=()
            )
        )
    with pytest.raises(ValidationError, match="must be unique"):
        await engine.execute(
            AssessmentRequest(
                task="Linux", session_id="existing", resume=True, source_references=(SOURCE, SOURCE)
            )
        )
    with pytest.raises(ConfigurationError, match="finished assessment"):
        await engine.execute(
            AssessmentRequest(
                task="Linux", session_id="existing", resume=True, response=InteractionResponse()
            )
        )
    resumed = await engine.execute(
        AssessmentRequest(
            task="Linux", session_id="existing", resume=True, source_references=(SOURCE,)
        )
    )
    assert resumed == result
    assert (
        await engine.execute(AssessmentRequest(task="Linux", session_id="existing", resume=True))
        == result
    )


class BrokenPersistence(InMemoryPersistence):
    async def load(self, scope):
        raise RuntimeError("private database detail")


async def test_unexpected_persistence_failure_is_wrapped_and_claim_released():
    engine = SufficiencyEngine(
        EngineDependencies(model_call=fake_model([proposal()]), persistence=BrokenPersistence())
    )
    with pytest.raises(PersistenceError, match="persistence operation failed") as raised:
        await engine.execute(AssessmentRequest(task="Deploy", session_id="broken"))
    assert "private" not in str(raised.value)
    assert isinstance(raised.value.__cause__, RuntimeError)
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=engine._scope("broken"), owner=uuid4(), lease_seconds=60)
    )
    assert claim.fence == 2


def move_scope(state):
    state["scope"].update(session_id="other")
    state["run_id"] = str(SufficiencyEngine._session_run_id(SessionScope(**state["scope"])))


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda state: state.update(schema_version=999), "unsupported schema"),
        (lambda state: state["scope"].update(session_id="other"), "not bound to its session run"),
        (move_scope, "scope does not match"),
    ],
)
async def test_deleting_a_corrupted_session_fails_without_removing_it(mutate, message):
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")])
        )
    )
    await engine.execute(AssessmentRequest(task="Linux", session_id="corrupt"))
    await edit_stored_state(engine, "corrupt", mutate)
    with pytest.raises(SerializationError, match=message):
        await engine.delete_session(DeleteSessionRequest(session_id="corrupt"))
    assert await engine.persistence.load(engine._scope("corrupt")) is not None


async def test_deleting_an_unknown_session_is_a_no_op():
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([])))
    await engine.delete_session(DeleteSessionRequest(session_id="unknown"))
    assert await engine.persistence.load(engine._scope("unknown")) is None


async def test_lost_session_cannot_restart_over_its_provenance_until_deleted():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item], [item], [item])))
    first = await engine.execute(AssessmentRequest(task="Linux", session_id="orphan"))
    assert first.sufficient and first.provenance is not None
    assert first.provenance.run_id == engine._session_run_id(engine._scope("orphan"))
    scope = engine._scope("orphan")
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    stored = await engine.persistence.load(scope)
    assert stored is not None
    await engine.persistence.delete(
        DeleteStoredSessionRequest(scope=scope, expected_revision=stored.revision, claim=claim)
    )
    await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))

    restarted = await engine.execute(AssessmentRequest(task="Linux", session_id="orphan"))
    assert not restarted.sufficient
    assert restarted.errors[-1].code == "provenance_error"

    await engine.delete_session(DeleteSessionRequest(session_id="orphan"))
    assert await engine.persistence.load(scope) is None
    assert (await engine.execute(AssessmentRequest(task="Linux", session_id="orphan"))).sufficient


async def test_orphaned_run_is_deleted_without_a_saved_session():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    result = await engine.execute(AssessmentRequest(task="Linux", session_id="graph-owned"))
    assert result.provenance is not None
    scope = engine._scope("graph-owned")
    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    stored = await engine.persistence.load(scope)
    assert stored is not None
    await engine.persistence.delete(
        DeleteStoredSessionRequest(scope=scope, expected_revision=stored.revision, claim=claim)
    )
    await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
    await engine.delete_session(DeleteSessionRequest(session_id="graph-owned"))
    context = ExecutionContext(
        application_id=engine.application_id,
        tenant_id=engine.tenant_id,
        graph_id="sufficiency-engine",
        run_id=result.provenance.run_id,
        thread_id="graph-owned",
    )
    assert not await engine.audit.archive.list_run(context=context)


KEY = b"k" * 32


@pytest.mark.parametrize("saved", ["not a mapping", "native uuid"])
async def test_unsealing_rejects_state_that_is_not_json_mapping(saved):
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    await engine.execute(AssessmentRequest(task="Linux", session_id="native"))
    stored = await engine.persistence.load(engine._scope("native"))
    assert stored is not None
    payload: dict[str, object] = stored.model_dump(mode="json")["state"]
    saved_state: object = [payload]
    if saved == "native uuid":
        payload["run_id"] = UUID(str(payload["run_id"]))
        saved_state = payload
    with pytest.raises(SerializationError, match="invalid or unsupported schema"):
        engine._unseal(saved_state)


async def test_integrity_key_rejects_state_resealed_with_its_saved_salt():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item]), integrity_key=KEY))
    result = await engine.execute(AssessmentRequest(task="Linux", session_id="keyed"))
    assert result.sufficient

    def alter(state):
        state["result"]["completion_reason"] = "Altered result."

    await edit_stored_state(engine, "keyed", alter)
    with pytest.raises(SerializationError, match="sealed without the integrity key"):
        await engine.execute(AssessmentRequest(task="Linux", session_id="keyed", resume=True))


async def test_keyed_seal_is_versioned_and_cannot_be_forged_with_the_saved_salt():
    item = proposal(status="available", evidence_quote="Linux")
    engine = SufficiencyEngine(EngineDependencies(model_call=fake_model([item]), integrity_key=KEY))
    await engine.execute(AssessmentRequest(task="Linux", session_id="versioned"))
    stored = await engine.persistence.load(engine._scope("versioned"))
    assert stored is not None
    seal = stored.state["integrity_seal"]
    assert isinstance(seal, str) and seal.startswith("hmac-sha256-v1:")
    assert KEY.hex() not in stored.model_dump_json()
    payload = thaw_object(stored.state)
    payload.pop("integrity_seal")
    payload["result"]["completion_reason"] = "Altered result."  # type: ignore[index]
    state = AssessmentState.model_validate(payload)
    salt_only = state.model_copy(update={"integrity_key_id": None})
    forged = SufficiencyEngine(EngineDependencies(model_call=engine.model_call))._state_seal(
        salt_only, payload
    )
    for candidate in (forged, seal.replace("v1:", "v2:", 1), seal.split(":", 1)[1]):
        with pytest.raises(SerializationError, match="integrity check failed"):
            engine._unseal({**payload, "integrity_seal": candidate})


@pytest.mark.parametrize(
    ("key", "message"),
    [
        (KEY, None),
        (b"o" * 32, "unknown integrity key"),
        (None, "requires an integrity key"),
    ],
)
async def test_restarted_engine_requires_the_same_integrity_key(key, message):
    item = proposal(status="available", evidence_quote="Linux")
    first = SufficiencyEngine(EngineDependencies(model_call=fake_model([item]), integrity_key=KEY))
    result = await first.execute(AssessmentRequest(task="Linux", session_id="restart"))
    restarted = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(),
            persistence=first.persistence,
            audit=first.audit,
            integrity_key=key,
        )
    )
    request = AssessmentRequest(task="Linux", session_id="restart", resume=True)
    if message is None:
        assert await restarted.execute(request) == result
    else:
        with pytest.raises(SerializationError, match=message):
            await restarted.execute(request)


async def test_unkeyed_sessions_are_refused_once_an_integrity_key_is_configured():
    item = proposal(status="available", evidence_quote="Linux")
    first = SufficiencyEngine(EngineDependencies(model_call=fake_model([item])))
    await first.execute(AssessmentRequest(task="Linux", session_id="unkeyed"))
    keyed = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(),
            persistence=first.persistence,
            audit=first.audit,
            integrity_key=KEY,
        )
    )
    with pytest.raises(SerializationError, match="sealed without the integrity key"):
        await keyed.execute(AssessmentRequest(task="Linux", session_id="unkeyed", resume=True))


async def test_key_rotation_keeps_existing_sessions_on_their_key_until_finished():
    old_key, new_key = b"o" * 32, KEY
    unresolved = proposal()
    first = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([unresolved]),
            interrupt_call=failing_interrupt,
            integrity_key=old_key,
        )
    )
    waiting = await first.execute(AssessmentRequest(task="Deploy", session_id="rotating"))
    assert waiting.errors[-1].code == "clarification_callback_error"
    snapshot = await first.persistence.load(first._scope("rotating"))
    assert snapshot is not None
    payload = first._payload(first._unseal(snapshot.state))

    rotated = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([available(unresolved, "Linux")], [proposal(key="fresh")]),
            persistence=first.persistence,
            audit=first.audit,
            integrity_key=new_key,
            previous_integrity_keys=(old_key,),
        )
    )
    resumed = await rotated.execute(
        AssessmentRequest(
            task="Deploy",
            session_id="rotating",
            resume=True,
            response=submission(payload, "Linux"),
        )
    )
    assert resumed.sufficient
    finished = await first.persistence.load(first._scope("rotating"))
    assert finished is not None
    assert rotated._unseal(finished.state).integrity_key_id == first._integrity_key_id
    await rotated.execute(AssessmentRequest(task="Deploy", session_id="fresh"))
    fresh = await first.persistence.load(first._scope("fresh"))
    assert fresh is not None
    assert rotated._unseal(fresh.state).integrity_key_id == rotated._integrity_key_id

    retired = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(),
            persistence=first.persistence,
            audit=first.audit,
            integrity_key=new_key,
        )
    )
    with pytest.raises(SerializationError, match="unknown integrity key"):
        await retired.execute(AssessmentRequest(task="Deploy", session_id="rotating", resume=True))


async def test_integrity_key_detects_rollback_to_an_earlier_sealed_state():
    unresolved = proposal()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([unresolved], [available(unresolved, "Linux")]),
            interrupt_call=failing_interrupt,
            integrity_key=KEY,
        )
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="rollback"))
    assert waiting.errors[-1].code == "clarification_callback_error"
    scope = engine._scope("rollback")
    snapshot = await engine.persistence.load(scope)
    assert snapshot is not None
    payload = engine._payload(engine._unseal(snapshot.state))
    request = AssessmentRequest(
        task="Deploy",
        session_id="rollback",
        resume=True,
        response=submission(payload, "Linux"),
    )
    assert (await engine.execute(request)).sufficient

    claim = await engine.persistence.acquire(
        AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
    )
    current = await engine.persistence.load(scope)
    assert current is not None
    await engine.persistence.save(
        SaveSessionRequest(
            scope=scope,
            state=thaw_object(snapshot.state),
            expected_revision=current.revision,
            claim=claim,
        )
    )
    await engine.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
    replayed = await engine.execute(request)
    assert not replayed.sufficient
    assert replayed.errors[-1].code == "provenance_error"


@pytest.mark.parametrize("tenant", ["tenant-a", "tenant-b"])
async def test_sealed_state_cannot_be_substituted_into_another_tenant_or_session(tenant):
    calls = []

    async def model(messages):
        calls.append(messages)
        return {"requirements": [proposal(status="available", evidence_quote="Linux")]}

    source = SufficiencyEngine(
        EngineDependencies(model_call=model, tenant_id="tenant-a", integrity_key=KEY)
    )
    victim = SufficiencyEngine(
        EngineDependencies(
            model_call=model,
            tenant_id=tenant,
            persistence=source.persistence,
            audit=source.audit,
            integrity_key=KEY,
        )
    )
    await source.execute(AssessmentRequest(task="Linux", session_id="attacker"))
    await victim.execute(AssessmentRequest(task="Linux", session_id="victim"))
    stolen = await source.persistence.load(source._scope("attacker"))
    assert stolen is not None
    scope = victim._scope("victim")
    rebound = {**stolen.state, "scope": scope.model_dump(mode="json")}
    request = AssessmentRequest(task="Linux", session_id="victim", resume=True)
    calls.clear()
    for state, error, message in (
        (stolen.state, ConfigurationError, "session scope does not match"),
        (rebound, SerializationError, "integrity check failed"),
    ):
        claim = await victim.persistence.acquire(
            AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=60)
        )
        current = await victim.persistence.load(scope)
        assert current is not None
        await victim.persistence.save(
            SaveSessionRequest(
                scope=scope, state=state, expected_revision=current.revision, claim=claim
            )
        )
        await victim.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
        with pytest.raises(error, match=message):
            await victim.execute(request)
    assert calls == []


@pytest.mark.parametrize("moment", ["before-write", "after-write"])
async def test_agxai_writes_are_fenced_by_the_session_lease(moment, monkeypatch):
    class LosingPersistence(InMemoryPersistence):
        lost = False

        async def renew(self, request: RenewSessionRequest):
            if self.lost:
                raise PersistenceError("session lease was lost")
            await super().renew(request)

    persistence = LosingPersistence()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")]),
            persistence=persistence,
        )
    )
    commits = []
    commit = engine.audit.commit
    verify_restored = engine._verify_restored_audit

    async def lose_before_write(state):
        await verify_restored(state)
        persistence.lost = True

    async def lose_after_write(request):
        commits.append(request.intent)
        warnings = await commit(request)
        persistence.lost = True
        return warnings

    if moment == "before-write":
        monkeypatch.setattr(engine, "_verify_restored_audit", lose_before_write)
    monkeypatch.setattr(engine.audit, "commit", lose_after_write)
    with pytest.raises(PersistenceError, match="lease was lost"):
        await engine.execute(AssessmentRequest(task="Linux", session_id="fenced"))
    assert len(commits) == (0 if moment == "before-write" else 1)
    persistence.lost = False
    stored = await persistence.load(engine._scope("fenced"))
    assert stored is not None
    assert engine._unseal(stored.state).pending_audit is not None


async def test_finished_session_without_result_is_rejected_on_resume():
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")])
        )
    )
    await engine.execute(AssessmentRequest(task="Linux", session_id="no-result"))
    await edit_stored_state(engine, "no-result", lambda state: state.update(result=None))
    with pytest.raises(SerializationError, match="no result"):
        await engine.execute(AssessmentRequest(task="Linux", session_id="no-result", resume=True))


async def test_pending_terminal_audit_without_status_is_rejected_on_resume():
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([proposal(status="available", evidence_quote="Linux")]),
            audit=AGXAIAudit(AuditConfig(archive=FlakyArchive())),
        )
    )
    failed = await engine.execute(AssessmentRequest(task="Linux", session_id="no-status"))
    assert failed.errors[-1].code == "provenance_error"
    await edit_stored_state(engine, "no-status", lambda state: state.update(terminal_status=None))
    with pytest.raises(SerializationError, match="no terminal status"):
        await engine.execute(AssessmentRequest(task="Linux", session_id="no-status", resume=True))


async def test_stored_requirement_without_discovery_contract_fails_reassessment():
    item = proposal()
    engine = SufficiencyEngine(
        EngineDependencies(model_call=fake_model([item]), interrupt_call=failing_interrupt)
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="contract"))
    await edit_stored_state(engine, "contract", lambda state: state.update(proposals=[]))
    stored = await engine.persistence.load(engine._scope("contract"))
    assert stored is not None
    with pytest.raises(SerializationError, match="discovery contract"):
        engine._prior(engine._unseal(stored.state))
    result = await engine.execute(
        AssessmentRequest(
            task="Deploy",
            session_id="contract",
            resume=True,
            response=submission(waiting, "Linux"),
        )
    )
    assert result.status is AssessmentStatus.FAILED
    assert result.errors[-1].code == "provenance_error"


async def test_question_for_unknown_stored_requirement_is_rejected():
    shared = "Which platform and region?"
    platform = proposal(question=shared)
    region = proposal(key="region", description="Deployment region", question=shared)
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([platform, region]), interrupt_call=failing_interrupt
        )
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="dangling"))
    assert len(waiting.questions[0].requirement_ids) == 2

    def drop_region(state):
        state["requirements"] = [item for item in state["requirements"] if item["key"] != "region"]

    await edit_stored_state(engine, "dangling", drop_region)
    stored = await engine.persistence.load(engine._scope("dangling"))
    assert stored is not None
    with pytest.raises(ClarificationError, match="unknown requirement"):
        engine._payload(engine._unseal(stored.state))
    result = await engine.execute(
        AssessmentRequest(
            task="Deploy",
            session_id="dangling",
            resume=True,
            response=submission(waiting, "Linux"),
        )
    )
    assert result.status is AssessmentStatus.FAILED
    assert result.errors[-1].code == "provenance_error"
    assert not result.answers


@pytest.mark.parametrize("corrected", [False, True])
async def test_answer_conflicting_with_a_prior_valid_answer_requires_correction(corrected):
    item = proposal()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Linux") if corrected else item]),
            interrupt_call=failing_interrupt,
            config=EngineConfig(
                max_iterations=1,
            ),
        )
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="prior"))
    question = waiting.questions[0]
    requirement_id = question.requirement_ids[0]
    prior = Answer(
        question_id=question.id,
        requirement_id=requirement_id,
        value="Windows",
        status=AnswerStatus.VALID,
    )
    await edit_and_reaudit_state(engine, "prior", lambda state: state.answers.append(prior))
    response = InteractionResponse(
        answers=(
            AnswerSubmission(
                question_id=question.id,
                values={requirement_id: "Linux"},
                corrections=(requirement_id,) if corrected else (),
            ),
        )
    )
    result = await engine.execute(
        AssessmentRequest(task="Deploy", session_id="prior", resume=True, response=response)
    )
    if corrected:
        assert result.sufficient
        assert [answer.status for answer in result.answers] == [
            AnswerStatus.CONTRADICTORY,
            AnswerStatus.VALID,
        ]
    else:
        assert result.status is AssessmentStatus.ITERATION_LIMIT_REACHED
        assert result.answers[-1].status is AnswerStatus.CONTRADICTORY
        assert result.answers[-1].reason == "Answer conflicts with a prior answer."
        assert result.questions[0].status is QuestionStatus.INVALID


async def test_contradiction_blocks_reassessment_until_explicit_correction_after_resume():
    item = proposal()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Windows")], [available(item, "Linux")]),
            interrupt_call=failing_interrupt,
        )
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="conflict-resume"))
    question = waiting.questions[0]
    requirement_id = question.requirement_ids[0]
    prior = Answer(
        question_id=question.id,
        requirement_id=requirement_id,
        value="Windows",
        status=AnswerStatus.VALID,
    )
    await edit_and_reaudit_state(
        engine, "conflict-resume", lambda state: state.answers.append(prior)
    )
    conflict = await engine.execute(
        AssessmentRequest(
            task="Deploy",
            session_id="conflict-resume",
            resume=True,
            response=submission(waiting, "Linux"),
        )
    )
    assert not conflict.sufficient
    assert conflict.blocking_requirements[0].status.value == "unresolved"
    assert [answer.status for answer in conflict.answers] == [
        AnswerStatus.VALID,
        AnswerStatus.CONTRADICTORY,
    ]
    followup = conflict.questions[-1]
    corrected = InteractionResponse(
        answers=(
            AnswerSubmission(
                question_id=followup.id,
                values={requirement_id: "Linux"},
                corrections=(requirement_id,),
            ),
        )
    )
    result = await engine.execute(
        AssessmentRequest(
            task="Deploy", session_id="conflict-resume", resume=True, response=corrected
        )
    )
    assert result.sufficient
    assert [answer.value for answer in result.answers] == ["Windows", "Linux", "Linux"]
    assert [answer.status for answer in result.answers] == [
        AnswerStatus.CONTRADICTORY,
        AnswerStatus.CONTRADICTORY,
        AnswerStatus.VALID,
    ]


async def test_resume_recovers_unresolved_contradiction_from_previous_session_schema():
    item = proposal()
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [available(item, "Windows")]),
            interrupt_call=failing_interrupt,
        )
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="old-conflict"))
    question = waiting.questions[0]
    requirement_id = question.requirement_ids[0]

    def restore_old_answers(state):
        for value, status in (
            ("Windows", AnswerStatus.VALID),
            ("Linux", AnswerStatus.CONTRADICTORY),
            (None, AnswerStatus.INVALID),
        ):
            state.answers.append(
                Answer(
                    question_id=question.id,
                    requirement_id=requirement_id,
                    value=value,
                    status=status,
                )
            )
        state.unresolved_contradictions.add(requirement_id)

    await edit_and_reaudit_state(engine, "old-conflict", restore_old_answers)
    await edit_stored_state(
        engine, "old-conflict", lambda state: state.pop("unresolved_contradictions")
    )
    resumed = await engine.execute(
        AssessmentRequest(
            task="Deploy", session_id="old-conflict", resume=True, response=InteractionResponse()
        )
    )
    assert not resumed.sufficient
    assert resumed.blocking_requirements[0].status.value == "unresolved"
    assert all(error.code != "provenance_error" for error in resumed.errors)


def supersede(parent, successor):
    return {"operation": "supersede", "parent_keys": [parent], "successor_keys": [successor]}


async def test_shared_question_remains_active_for_an_unresolved_surviving_requirement():
    shared = "Which platform and region?"
    platform = proposal(question=shared)
    region = proposal(key="region", description="Region", question=shared)
    runtime = proposal(key="runtime", description="Runtime", question="Which runtime?")
    calls = 0

    async def interrupt(payload):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("wait for explicit resume")
        question = payload.questions[0]
        return InteractionResponse(
            answers=(
                AnswerSubmission(
                    question_id=question.id, values={question.requirement_ids[0]: "Linux"}
                ),
            )
        )

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [platform, region],
                {
                    "requirements": [available(runtime, "Linux"), region],
                    "lineage": [supersede("platform", "runtime")],
                },
                [available(runtime, "Linux"), available(region, "Europe")],
            ),
            interrupt_call=interrupt,
        )
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="shared-question"))
    assert waiting.status is AssessmentStatus.FAILED
    original = waiting.questions[0]
    assert original.status is QuestionStatus.PARTIALLY_ANSWERED
    region_id = next(item.id for item in waiting.requirements if item.key == "region")
    stored = await engine.persistence.load(engine._scope(waiting.session_id))
    assert stored is not None

    state = engine._unseal(stored.state)
    state.pending_question_ids = [original.id]
    assert engine._payload(state).questions[0].requirement_ids == (region_id,)
    state.requirements = [
        item.model_copy(update={"blocking": False}) for item in state.requirements
    ]
    assert not engine._payload(state).questions
    followup = next(item for item in waiting.questions if item.status is QuestionStatus.PENDING)
    response = InteractionResponse(
        answers=(AnswerSubmission(question_id=followup.id, values={region_id: "Europe"}),)
    )
    result = await engine.execute(
        AssessmentRequest(
            task="Deploy", session_id=waiting.session_id, resume=True, response=response
        )
    )
    assert result.sufficient, result.errors
    assert result.questions[0].status is QuestionStatus.SUPERSEDED
    assert not any(
        question.status in {QuestionStatus.PENDING, QuestionStatus.PARTIALLY_ANSWERED}
        for question in result.questions
    )


async def test_dependencies_are_added_and_preserved_until_supersession():
    service = proposal(key="service", description="Service")
    region = proposal(key="region", description="Region", classification="optional")
    with_dependency = {**available(service, "Linux"), "dependencies": ["region"]}
    answers = iter(("Linux", "Europe"))

    async def interrupt(payload):
        return submission(payload, next(answers))

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [service, region],
                [with_dependency, region],
                [available(service, "Linux"), available(region, "Europe")],
            ),
            interrupt_call=interrupt,
        )
    )
    result = await engine.execute(AssessmentRequest(task="Deploy"))
    assert result.sufficient
    by_key = {item.key: item for item in result.requirements}
    assert by_key["service"].dependencies == (by_key["region"].id,)


async def test_superseding_does_not_hide_unresolved_answer_contradiction():
    item = proposal()
    replacement = proposal(key="runtime", description="Runtime operating system")
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [item],
                {
                    "requirements": [available(replacement, "Windows")],
                    "lineage": [supersede("platform", "runtime")],
                },
                [available(replacement, "Linux")],
            ),
            interrupt_call=failing_interrupt,
        )
    )
    waiting = await engine.execute(AssessmentRequest(task="Deploy", session_id="lineage-conflict"))
    question = waiting.questions[0]
    requirement_id = question.requirement_ids[0]
    prior = Answer(
        question_id=question.id,
        requirement_id=requirement_id,
        value="Windows",
        status=AnswerStatus.VALID,
    )
    await edit_and_reaudit_state(
        engine, "lineage-conflict", lambda state: state.answers.append(prior)
    )
    blocked = await engine.execute(
        AssessmentRequest(
            task="Deploy",
            session_id="lineage-conflict",
            resume=True,
            response=submission(waiting, "Linux"),
        )
    )
    assert not blocked.sufficient
    assert blocked.blocking_requirements[0].key == "runtime"
    followup = blocked.questions[-1]
    successor_id = followup.requirement_ids[0]
    corrected = InteractionResponse(
        answers=(
            AnswerSubmission(
                question_id=followup.id,
                values={successor_id: "Linux"},
                corrections=(successor_id,),
            ),
        )
    )
    resolved = await engine.execute(
        AssessmentRequest(
            task="Deploy", session_id="lineage-conflict", resume=True, response=corrected
        )
    )
    assert resolved.sufficient
    assert resolved.unresolved_contradictions == ()


@pytest.mark.parametrize(
    ("responses", "options", "code", "message"),
    [
        (
            [[proposal(status="available", evidence_quote="  ")]],
            {},
            "model_response_error",
            "empty evidence quote",
        ),
        (
            [[proposal()], [proposal(classification="optional")]],
            {},
            "model_response_error",
            "changed classification",
        ),
        (
            [[proposal(dependencies=["missing"])]],
            {},
            "model_response_error",
            "unknown dependency",
        ),
        (
            [
                [proposal(), proposal(key="region", description="Region")],
                {
                    "requirements": [proposal(), proposal(key="region", description="Region")],
                    "lineage": [supersede("platform", "region")],
                },
            ],
            {},
            "model_response_error",
            "ambiguous or unknown requirement lineage",
        ),
        (
            [
                [proposal()],
                {
                    "requirements": [proposal(key="runtime")],
                    "lineage": [supersede("platform", "runtime")],
                },
                {"requirements": [proposal(key="os")], "lineage": [supersede("platform", "os")]},
            ],
            {},
            "model_response_error",
            "lineage parent is inactive",
        ),
        (
            [
                [
                    proposal(dependencies=["region"]),
                    proposal(key="region", dependencies=["platform"]),
                ]
            ],
            {},
            "invalid_dependencies",
            "dependency cycle",
        ),
        (
            [[proposal(), proposal(key="region", question="Which region?")]],
            {"config": EngineConfig(limits=Limits(max_questions=1))},
            "clarification_error",
            "pending question limit",
        ),
    ],
)
async def test_unsafe_discovery_or_reassessment_fails_closed(responses, options, code, message):
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(*responses), interrupt_call=answer_all("Linux"), **options
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.status is AssessmentStatus.FAILED
    assert not result.sufficient
    assert result.errors[-1].code == code
    assert message in result.errors[-1].message
    assert result.provenance is not None


async def test_superseded_dependency_is_replaced_by_its_successor():
    service = proposal(
        key="service",
        description="Service to deploy",
        status="available",
        evidence_quote="service",
        necessity="not_needed",
        dependencies=["platform"],
    )
    platform = proposal()
    runtime = proposal(key="runtime", description="Runtime operating system")
    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model(
                [service, platform],
                {
                    "requirements": [service, available(runtime, "Linux")],
                    "lineage": [supersede("platform", "runtime")],
                },
            ),
            interrupt_call=answer_all("Linux"),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    by_key = {item.key: item for item in result.requirements}
    assert by_key["platform"].lifecycle.value == "superseded"
    assert by_key["service"].dependencies == (by_key["runtime"].id,)


async def test_rejected_assumption_is_not_offered_again():
    item = proposal(
        necessity="may_assume",
        answer_type="integer",
        question=None,
        assumption={"description": "One replica", "value": 1, "risk": "low", "reversible": True},
    )
    calls = 0

    async def reject(payload):
        nonlocal calls
        calls += 1
        return InteractionResponse(assumption_approvals={payload.assumptions[0].id: False})

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [item]),
            interrupt_call=reject,
            config=EngineConfig(allow_assumptions=True),
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.status is AssessmentStatus.INSUFFICIENT
    assert result.assumptions[0].status is AssumptionStatus.REJECTED
    assert result.blocking_requirements[0].status.value == "unresolved"
    assert calls == 1


def unknown_question(payload):
    return InteractionResponse(answers=(AnswerSubmission(question_id=uuid4()),))


def duplicate_question(payload):
    answer = AnswerSubmission(question_id=payload.questions[0].id)
    return InteractionResponse(answers=(answer, answer))


def unknown_assumption(payload):
    return InteractionResponse(assumption_approvals={uuid4(): True})


def foreign_slot(payload):
    return InteractionResponse(
        answers=(AnswerSubmission(question_id=payload.questions[0].id, values={uuid4(): "x"}),)
    )


def provided_and_declined(payload):
    question = payload.questions[0]
    requirement_id = question.requirement_ids[0]
    return InteractionResponse(
        answers=(
            AnswerSubmission(
                question_id=question.id,
                values={requirement_id: "Linux"},
                declined=(requirement_id,),
            ),
        )
    )


@pytest.mark.parametrize(
    "respond",
    [unknown_question, duplicate_question, unknown_assumption, foreign_slot, provided_and_declined],
)
async def test_inconsistent_responses_are_rejected_without_accepting_answers(respond):
    result = await SufficiencyEngine(
        EngineDependencies(model_call=fake_model([proposal()]), interrupt_call=respond)
    ).execute(AssessmentRequest(task="Deploy"))
    assert result.status is AssessmentStatus.FAILED
    assert result.errors[-1].code == "clarification_error"
    assert result.iteration_count == 1
    assert not result.answers
    assert result.requirements[0].status.value == "unresolved"


async def test_ambiguous_answer_gets_a_followup_question():
    item = proposal()
    payloads = []

    async def interrupt(payload):
        payloads.append(payload)
        question = payload.questions[0]
        if len(payloads) == 1:
            return InteractionResponse(
                answers=(
                    AnswerSubmission(question_id=question.id, ambiguous=question.requirement_ids),
                )
            )
        return submission(payload, "Linux")

    result = await SufficiencyEngine(
        EngineDependencies(
            model_call=fake_model([item], [item], [available(item, "Linux")]),
            interrupt_call=interrupt,
        )
    ).execute(AssessmentRequest(task="Deploy the service"))
    assert result.sufficient
    assert [answer.status for answer in result.answers] == [
        AnswerStatus.AMBIGUOUS,
        AnswerStatus.VALID,
    ]
    assert result.answers[0].reason == "Answer is ambiguous."
    assert result.questions[0].status is QuestionStatus.INVALID
    assert payloads[1].questions[0].follow_up_to == payloads[0].questions[0].id
