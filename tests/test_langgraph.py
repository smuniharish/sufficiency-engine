import asyncio
import json
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from agxai import Decision as XAIDecision
from agxai import Execution, ExecutionContext, RecordLookup, StoreFilter
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import BaseModel, JsonValue

from sufficiency_engine import (
    AGXAIAudit,
    AssessmentResult,
    AuditConfig,
    EngineConfig,
    EngineDependencies,
    SufficiencyEngine,
)
from sufficiency_engine._state import AssessmentState
from sufficiency_engine.config import Limits
from sufficiency_engine.exceptions import ClarificationError, ConfigurationError, ProvenanceError
from sufficiency_engine.integrations.langgraph import (
    AssessmentGraphConfig,
    AssessmentGraphInput,
    build_assessment_graph,
)
from sufficiency_engine.provenance import InMemorySemanticArchive


def proposal():
    return {
        "key": "platform",
        "description": "Deployment platform",
        "classification": "mandatory",
        "status": "unresolved",
        "necessity": "must_ask",
        "reason": "The platform affects the deployment.",
        "question": "Which platform?",
        "answer_type": "string",
    }


class HostState(BaseModel):
    task: str
    session_id: str | None = None
    readiness: dict[str, JsonValue] | None = None


def model_with_calls(counts):
    model = GenericFakeChatModel(
        messages=iter(
            AIMessage(content=json.dumps({"requirements": [item]}))
            for item in (
                proposal(),
                {**proposal(), "status": "available", "evidence_quote": "Linux"},
            )
        )
    )

    async def call(prompt):
        counts.append(prompt)
        return await model.ainvoke(prompt)

    return call


def answer(payload):
    question = payload["questions"][0]
    return {
        "answers": [
            {"question_id": question["id"], "values": {question["requirement_ids"][0]: "Linux"}}
        ]
    }


async def test_interrupt_resume_uses_same_checkpoint_and_no_standalone_session():
    calls = []
    engine = SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls)))
    graph = build_assessment_graph(
        AssessmentGraphConfig(engine=engine, checkpointer=InMemorySaver())
    )
    config = {"configurable": {"thread_id": "graph-thread"}}
    first = await graph.ainvoke({"task": "Deploy the service", "session_id": "graph"}, config)
    payload = first["__interrupt__"][0].value
    checkpoint = await graph.aget_state(config)
    assert checkpoint.values["assessment"]["pending_audit"] is None
    assert await engine.persistence.load(engine._scope("graph")) is None
    result = await graph.ainvoke(Command(resume=answer(payload)), config)
    readiness = AssessmentResult.model_validate(result["readiness"])
    assert readiness.sufficient
    assert readiness.iteration_count == 1
    assert readiness.questions[0].id.hex == payload["questions"][0]["id"].replace("-", "")
    assert len(calls) == 2


async def test_graph_restores_a_checkpointed_response_between_nodes():
    calls = []
    engine = SufficiencyEngine(
        EngineDependencies(model_call=model_with_calls(calls), integrity_key=b"k" * 32)
    )
    graph_config = AssessmentGraphConfig(engine=engine, checkpointer=InMemorySaver())
    graph = build_assessment_graph(graph_config)
    config = {"configurable": {"thread_id": "response-recovery"}}
    paused = await graph.ainvoke({"task": "Deploy"}, config)
    await graph.ainvoke(
        Command(resume=answer(paused["__interrupt__"][0].value)),
        config,
        interrupt_after=["interrupt"],
    )
    assert (await graph.aget_state(config)).next == ("apply_response",)
    assert len(calls) == 1

    restored_graph = build_assessment_graph(graph_config)
    restored = await restored_graph._graph.ainvoke(None, config)
    assert AssessmentResult.model_validate(restored["readiness"]).sufficient
    assert len(calls) == 2


@pytest.mark.parametrize(
    "record",
    [
        {"answers": []},
        {"payload": None, "seal": None},
        {"payload": None, "seal": "invalid"},
    ],
)
async def test_graph_does_not_apply_a_response_without_valid_integrity(record):
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(
                EngineDependencies(model_call=model_with_calls(calls), integrity_key=b"k" * 32)
            ),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "response-integrity"}}
    await graph.ainvoke({"task": "Deploy"}, config)
    await graph._graph.aupdate_state(config, {"response": record}, as_node="interrupt")

    with pytest.raises(ConfigurationError, match="checkpointed clarification response"):
        await graph._graph.ainvoke(None, config)
    saved = (await graph.aget_state(config)).values["assessment"]
    assert not saved["answers"]
    assert saved["iterations"] == 0
    assert len(calls) == 1


async def test_nested_answer_round_trips_through_the_graph_checkpoint_as_json():
    item = {**proposal(), "answer_type": "object"}
    replies = iter((item, {**item, "status": "available", "evidence_quote": "east"}))
    engine = SufficiencyEngine(
        EngineDependencies(model_call=lambda _: {"requirements": [next(replies)]})
    )
    saver = InMemorySaver()
    graph_config = AssessmentGraphConfig(engine=engine, checkpointer=saver)
    thread = {"configurable": {"thread_id": "nested-json"}}
    graph = build_assessment_graph(graph_config)
    paused = await graph.ainvoke({"task": "Deploy the service"}, thread)
    question = paused["__interrupt__"][0].value["questions"][0]
    original = {"targets": [{"zones": ["east"]}]}
    result = await graph.ainvoke(
        Command(
            resume={
                "answers": [
                    {
                        "question_id": question["id"],
                        "values": {question["requirement_ids"][0]: original},
                    }
                ],
            }
        ),
        thread,
    )

    original["targets"][0]["zones"].clear()
    restored_graph = build_assessment_graph(graph_config)
    checkpoint = await restored_graph.aget_state(thread)
    wire = checkpoint.values["assessment"]["answers"][0]["value"]
    assert wire == {"targets": [{"zones": ["east"]}]}
    readiness = AssessmentResult.model_validate(result["readiness"])
    assert readiness.sufficient
    with pytest.raises(TypeError):
        readiness.answers[0].value["targets"][0]["zones"] = ()  # type: ignore[unsupported-operation]


async def test_finished_graph_thread_does_not_repeat_assessment_or_accept_a_new_task():
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "finished-thread"}}
    paused = await graph.ainvoke({"task": "Deploy", "session_id": "finished"}, config)
    response = answer(paused["__interrupt__"][0].value)
    finished = await graph.ainvoke(Command(resume=response), config)
    result = AssessmentResult.model_validate(finished["readiness"])
    repeated = await graph.ainvoke(Command(resume=response), config)
    assert AssessmentResult.model_validate(repeated["readiness"]) == result
    with pytest.raises(ConfigurationError, match="task does not match"):
        await graph.ainvoke({"task": "A new objective", "session_id": "finished"}, config)
    assert len(calls) == 2


async def test_invalid_resume_reinterrupts_without_discarding_state():
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "bad-answer"}}
    first = await graph.ainvoke({"task": "Deploy"}, config)
    payload = first["__interrupt__"][0].value
    bad = await graph.ainvoke(Command(resume={"answers": [{"question_id": "bad"}]}), config)
    again = bad["__interrupt__"][0].value
    assert again["questions"][0]["id"] == payload["questions"][0]["id"]
    finished = await graph.ainvoke(Command(resume=answer(again)), config)
    result = AssessmentResult.model_validate(finished["readiness"])
    assert result.sufficient
    assert any(warning.code == "clarification_error" for warning in result.warnings)
    assert len(calls) == 2


class FlakyArchive(InMemorySemanticArchive):
    def __init__(self):
        super().__init__()
        self.fail_once = True

    async def record(self, artifact):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("archive temporarily unavailable")
        await super().record(artifact)


async def test_checkpointed_audit_intent_can_be_replayed_without_rediscovery():
    calls = []
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=model_with_calls(calls),
            audit=AGXAIAudit(AuditConfig(archive=FlakyArchive())),
        )
    )
    graph = build_assessment_graph(
        AssessmentGraphConfig(engine=engine, checkpointer=InMemorySaver())
    )
    config = {"configurable": {"thread_id": "audit-retry"}}
    failed = await graph.ainvoke({"task": "Deploy", "session_id": "retry"}, config)
    assert failed["readiness"] is not None
    assert failed["readiness"]["status"] == "failed"
    checkpoint = await graph.aget_state(config)
    assert checkpoint.values["assessment"]["pending_audit"] is not None
    resumed = await graph.ainvoke({"task": "Deploy", "session_id": "retry"}, config)
    assert resumed["__interrupt__"]
    assert len(calls) == 1


async def test_repeated_malformed_resumes_exhaust_checkpointed_iteration_budget():
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(
                EngineDependencies(
                    model_call=model_with_calls(calls), config=EngineConfig(max_iterations=2)
                )
            ),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "bounded-invalid"}}
    initial = await graph.ainvoke({"task": "Deploy"}, config)
    question_id = initial["__interrupt__"][0].value["questions"][0]["id"]
    first = await graph.ainvoke(Command(resume={"answers": [{"question_id": "bad"}]}), config)
    assert first["__interrupt__"][0].value["questions"][0]["id"] == question_id
    second = await graph.ainvoke(Command(resume={"answers": [{"question_id": "bad"}]}), config)
    assert not second.get("__interrupt__")
    result = AssessmentResult.model_validate(second["readiness"])
    assert result.status.value == "iteration_limit_reached"
    assert result.iteration_count == 2
    assert result.blocking_requirements and result.provenance is not None
    assert len(result.warnings) == 2
    assert len(calls) == 1
    assert (await graph.aget_state(config)).values["assessment"]["pending_audit"] is None


async def test_graph_rejects_invalid_or_mismatched_entry_state():
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    for session_id in ("", " "):
        with pytest.raises(ConfigurationError, match="invalid graph task-entry input"):
            await graph.ainvoke(
                {"task": "Deploy", "session_id": session_id},
                {"configurable": {"thread_id": f"invalid-session-{len(session_id)}"}},
            )
    with pytest.raises(ConfigurationError, match="invalid graph task-entry input"):
        await graph.ainvoke(
            {"task": "Deploy", "source_references": ["not-a-uuid"]},
            {"configurable": {"thread_id": "bad-reference"}},
        )
    with pytest.raises(ConfigurationError, match="not trusted"):
        await graph.ainvoke(
            {"task": "Deploy", "assessment": {"phase": "unknown"}},
            {"configurable": {"thread_id": "bad-assessment"}},
        )


async def test_graph_rejects_forged_results_and_command_state_updates():
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "forgery"}}
    for field in ("assessment", "readiness"):
        with pytest.raises(ConfigurationError, match="not trusted"):
            await graph.ainvoke(
                {
                    "task": "Deploy",
                    field: {
                        "status": "sufficient",
                        "sufficient": True,
                        "provenance": {"run_id": str(uuid4()), "decision_ids": [str(uuid4())]},
                    },
                },
                config,
            )
    assert calls == []

    first = await graph.ainvoke({"task": "Deploy"}, config)
    payload = first["__interrupt__"][0].value
    checkpoint = await graph.aget_state(config)
    forged = deepcopy(checkpoint.values["assessment"])
    forged["phase"] = "finished"
    forged["decision_ids"] = [str(uuid4())]
    with pytest.raises(ConfigurationError, match="not trusted"):
        await graph.ainvoke({"task": "Deploy", "assessment": forged}, config)
    with pytest.raises(ConfigurationError, match="may not update"):
        await graph.ainvoke(Command(resume=answer(payload), update={"assessment": forged}), config)
    with pytest.raises(ConfigurationError, match="may not update"):
        await graph.ainvoke(Command(goto="__end__"), config)
    assert (await graph.aget_state(config)).values == checkpoint.values
    result = await graph.ainvoke(Command(resume=answer(payload)), config)
    assert AssessmentResult.model_validate(result["readiness"]).sufficient


async def test_graph_resume_requires_real_checkpointed_provenance():
    calls = []
    audit = AGXAIAudit(AuditConfig())
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(
                EngineDependencies(model_call=model_with_calls(calls), audit=audit)
            ),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "missing-provenance"}}
    first = await graph.ainvoke({"task": "Deploy", "session_id": "audit"}, config)
    payload = first["__interrupt__"][0].value
    checkpoint = await graph.aget_state(config)
    state = checkpoint.values["assessment"]
    context = ExecutionContext(
        application_id="application",
        tenant_id="default",
        graph_id="sufficiency-engine",
        run_id=UUID(state["run_id"]),
        thread_id="audit",
    )
    artifacts = await audit.archive.list_run(context=context)
    await audit.archive.delete_run(context)
    command = Command(resume=answer(payload))
    failed = await graph.ainvoke(command, config)
    readiness = AssessmentResult.model_validate(failed["readiness"])
    assert not readiness.sufficient
    assert readiness.errors[-1].code == "provenance_error"
    assert (await graph.aget_state(config)).values == checkpoint.values
    for artifact in artifacts:
        await audit.archive.record(artifact)
    result = await graph.ainvoke(command, config)
    assert AssessmentResult.model_validate(result["readiness"]).sufficient


@pytest.mark.parametrize("child_checkpointer", [False, True])
async def test_parent_graph_can_retry_resume_after_provenance_is_repaired(child_checkpointer):
    calls = []
    audit = AGXAIAudit(AuditConfig())
    engine = SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls), audit=audit))
    node = build_assessment_graph(
        AssessmentGraphConfig(
            engine=engine, checkpointer=InMemorySaver() if child_checkpointer else None
        )
    )

    async def readiness(state: HostState, config: RunnableConfig):
        return await node(state, config)

    builder = StateGraph(HostState)
    builder.add_node("readiness", readiness)
    builder.add_edge(START, "readiness")
    builder.add_edge("readiness", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "parent-retry"}}
    first = await graph.ainvoke({"task": "Deploy", "session_id": "audit"}, config)
    payload = first["__interrupt__"][0].value
    executions = [
        item
        async for item in audit.store.query(
            StoreFilter(application_id="application", tenant_id="default", item_type=Execution)
        )
        if isinstance(item, Execution)
    ]
    assert len(executions) == 1
    context = executions[0].context
    artifacts = await audit.archive.list_run(context=context)
    await audit.archive.delete_run(context)
    command = Command(resume=answer(payload))
    with pytest.raises(ProvenanceError, match="provenance"):
        await graph.ainvoke(command, config)
    assert len(calls) == 1
    for artifact in artifacts:
        await audit.archive.record(artifact)
    result = await graph.ainvoke(command, config)
    assert AssessmentResult.model_validate(result["readiness"]).sufficient
    assert len(calls) == 2


@pytest.mark.parametrize("child_checkpointer", [False, True])
async def test_parent_graph_retries_a_failed_audit_without_rediscovery(child_checkpointer):
    calls = []
    audit = AGXAIAudit(AuditConfig(archive=FlakyArchive()))
    engine = SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls), audit=audit))
    node = build_assessment_graph(
        AssessmentGraphConfig(
            engine=engine, checkpointer=InMemorySaver() if child_checkpointer else None
        )
    )

    async def readiness(state: HostState, config: RunnableConfig):
        return await node(state, config)

    builder = StateGraph(HostState)
    builder.add_node("readiness", readiness)
    builder.add_edge(START, "readiness")
    builder.add_edge("readiness", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "parent-audit-retry"}}
    with pytest.raises(ProvenanceError, match="provenance"):
        await graph.ainvoke({"task": "Deploy", "session_id": "audit"}, config)
    assert len(calls) == 1
    recovered = await graph.ainvoke(None, config)
    assert len(calls) == 1
    payload = recovered["__interrupt__"][0].value
    result = await graph.ainvoke(Command(resume=answer(payload)), config)
    assert AssessmentResult.model_validate(result["readiness"]).sufficient
    assert len(calls) == 2


@pytest.mark.parametrize("child_checkpointer", [False, True])
async def test_parent_graph_recovers_when_answer_audit_fails(child_checkpointer):
    calls = []
    archive = FlakyArchive()
    archive.fail_once = False
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=model_with_calls(calls), audit=AGXAIAudit(AuditConfig(archive=archive))
        )
    )
    node = build_assessment_graph(
        AssessmentGraphConfig(
            engine=engine, checkpointer=InMemorySaver() if child_checkpointer else None
        )
    )

    async def readiness(state: HostState, config: RunnableConfig):
        return await node(state, config)

    builder = StateGraph(HostState)
    builder.add_node("readiness", readiness)
    builder.add_edge(START, "readiness")
    builder.add_edge("readiness", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "parent-answer-audit"}}
    paused = await graph.ainvoke({"task": "Deploy", "session_id": "audit"}, config)
    command = Command(resume=answer(paused["__interrupt__"][0].value))
    archive.fail_once = True
    with pytest.raises(ProvenanceError, match="provenance"):
        await graph.ainvoke(command, config)
    assert len(calls) == 1
    recovered = await graph.ainvoke(command, config)
    assert AssessmentResult.model_validate(recovered["readiness"]).sufficient
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("tampered", "message"),
    [
        ({"task": "Changed"}, "checkpointed task does not match assessment"),
        ({"session_id": "changed"}, "checkpointed session scope does not match assessment"),
        (
            {"source_references": [str(uuid4())]},
            "checkpointed source references do not match assessment",
        ),
        ({"source_references": ["invalid"]}, "source references must be UUIDs"),
    ],
)
async def test_graph_rejects_mismatched_checkpoint_channels(tampered, message):
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "tampered-checkpoint"}}
    first = await graph.ainvoke({"task": "Deploy", "session_id": "session"}, config)
    payload = first["__interrupt__"][0].value
    await graph._graph.aupdate_state(config, tampered, as_node="prepare")
    with pytest.raises(ConfigurationError, match=message):
        await graph.ainvoke(Command(resume=answer(payload)), config)


async def test_graph_rejects_a_checkpoint_with_forged_readiness():
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "forged-readiness"}}
    paused = await graph.ainvoke({"task": "Deploy", "session_id": "audit"}, config)
    payload = paused["__interrupt__"][0].value
    ready_engine = SufficiencyEngine(
        EngineDependencies(
            model_call=lambda _messages: {
                "requirements": [
                    {
                        **proposal(),
                        "status": "available",
                        "evidence_quote": "Linux",
                        "necessity": "not_needed",
                    }
                ]
            }
        )
    )
    from sufficiency_engine import AssessmentRequest

    unrelated = await ready_engine.execute(AssessmentRequest(task="Deploy Linux"))
    assert unrelated.sufficient
    await graph._graph.aupdate_state(
        config, {"readiness": unrelated.model_dump(mode="json")}, as_node="audit"
    )
    with pytest.raises(ConfigurationError, match="readiness"):
        await graph.ainvoke(Command(resume=answer(payload)), config)


@pytest.mark.parametrize("forgery", ["no-assessment", "incomplete", "completed"])
async def test_graph_rejects_readiness_inconsistent_with_its_checkpoint(forgery):
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "readiness-mismatch"}}
    paused = await graph.ainvoke({"task": "Deploy"}, config)
    response = answer(paused["__interrupt__"][0].value)
    if forgery == "completed":
        await graph.ainvoke(Command(resume=response), config)
    update: dict[str, JsonValue] = {"readiness": {"sufficient": True, "status": "sufficient"}}
    if forgery == "no-assessment":
        update["assessment"] = None
    await graph._graph.aupdate_state(
        config, update, as_node="audit" if forgery == "completed" else "prepare"
    )
    with pytest.raises(ConfigurationError, match="readiness"):
        await graph.ainvoke(Command(resume=response), config)


async def test_graph_rejects_removed_checkpoint_source_references():
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "removed-source"}}
    paused = await graph.ainvoke({"task": "Deploy", "source_references": [str(uuid4())]}, config)
    payload = paused["__interrupt__"][0].value
    await graph._graph.aupdate_state(config, {"source_references": None}, as_node="prepare")
    with pytest.raises(ConfigurationError, match="source references"):
        await graph.ainvoke(Command(resume=answer(payload)), config)


async def test_graph_rejects_a_checkpoint_reset_to_an_unstarted_assessment():
    calls = []
    engine = SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls)))
    graph = build_assessment_graph(
        AssessmentGraphConfig(engine=engine, checkpointer=InMemorySaver())
    )
    config = {"configurable": {"thread_id": "reset-assessment"}}
    paused = await graph.ainvoke({"task": "Deploy"}, config)
    assessment = engine._unseal((await graph.aget_state(config)).values["assessment"])
    fresh = AssessmentState(
        schema_version=assessment.schema_version,
        scope=assessment.scope,
        task=assessment.task,
        source_references=assessment.source_references,
        assessment_id=assessment.assessment_id,
        run_id=assessment.run_id,
        started_at=assessment.started_at,
        phase="discover",
        audit_integrity_key=assessment.audit_integrity_key,
        integrity_key_id=assessment.integrity_key_id,
    )
    await graph._graph.aupdate_state(config, {"assessment": engine._seal(fresh)}, as_node="prepare")
    result = await graph.ainvoke(Command(resume=answer(paused["__interrupt__"][0].value)), config)
    readiness = AssessmentResult.model_validate(result["readiness"])
    assert not readiness.sufficient
    assert readiness.errors[-1].code == "provenance_error"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "field", ["run_id", "source_references", "phase", "audit_integrity_key", "integrity_key_id"]
)
async def test_graph_rejects_checkpoint_missing_assessment_identity(field):
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "missing-identity"}}
    paused = await graph.ainvoke({"task": "Deploy"}, config)
    saved = deepcopy((await graph.aget_state(config)).values["assessment"])
    saved.pop(field)
    await graph._graph.aupdate_state(config, {"assessment": saved}, as_node="prepare")
    with pytest.raises(ConfigurationError, match="state is invalid"):
        await graph.ainvoke(Command(resume=answer(paused["__interrupt__"][0].value)), config)
    assert len(calls) == 1


async def test_graph_does_not_return_success_if_telemetry_alters_verified_provenance():
    audit = AGXAIAudit(AuditConfig())
    item = {
        **proposal(),
        "status": "available",
        "evidence_quote": "Linux",
        "necessity": "not_needed",
    }

    async def telemetry(event):
        if event.operation == "provenance" and event.outcome == "ok":
            context = ExecutionContext(
                application_id="application",
                tenant_id="default",
                graph_id="sufficiency-engine",
                run_id=event.run_id,
                thread_id="graph-verification",
            )
            decision = await audit.archive.get(
                RecordLookup(entity_id=str(event.decision_id), context=context)
            )
            assert isinstance(decision, XAIDecision)
            await audit.archive.record(decision.model_copy(update={"selected_action": "altered"}))

    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=lambda _messages: {"requirements": [item]},
            telemetry_call=telemetry,
            audit=audit,
        )
    )
    graph = build_assessment_graph(
        AssessmentGraphConfig(engine=engine, checkpointer=InMemorySaver())
    )
    result = await graph.ainvoke(
        {"task": "Deploy Linux", "session_id": "graph-verification"},
        {"configurable": {"thread_id": "graph-verification"}},
    )
    readiness = AssessmentResult.model_validate(result["readiness"])
    assert not readiness.sufficient
    assert readiness.errors[-1].code == "provenance_error"


async def test_graph_resume_requires_a_checkpoint():
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    with pytest.raises(ConfigurationError, match="checkpoint"):
        await graph.ainvoke(
            Command(resume={"answers": []}), {"configurable": {"thread_id": "missing"}}
        )
    graph_without_saver = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([])))
        )
    )
    with pytest.raises(ConfigurationError, match="checkpoint"):
        await graph_without_saver.ainvoke(Command())


async def test_graph_cancellation_finishes_without_reassessment():
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "cancelled-graph"}}
    await graph.ainvoke({"task": "Deploy"}, config)
    result = await graph.ainvoke(Command(resume={"cancelled": True}), config)
    readiness = AssessmentResult.model_validate(result["readiness"])
    assert readiness.status.value == "cancelled"
    assert not readiness.sufficient
    assert len(calls) == 1


async def test_graph_rejects_oversized_resume_before_consuming_checkpoint():
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "large-response"}}
    paused = await graph.ainvoke({"task": "Deploy"}, config)
    checkpoint = await graph.aget_state(config)
    payload = paused["__interrupt__"][0].value
    response = answer(payload)
    response["answers"][0]["values"][payload["questions"][0]["requirement_ids"][0]] = "é" * 600_000
    with pytest.raises(ClarificationError, match="response.*size"):
        await graph.ainvoke(Command(resume={**response, "cancelled": True}), config)
    assert (await graph.aget_state(config)).values == checkpoint.values


async def test_embedded_graph_rejects_an_oversized_response_and_can_resume():
    calls = []
    engine = SufficiencyEngine(
        EngineDependencies(
            model_call=model_with_calls(calls),
            config=EngineConfig(limits=Limits(max_clarification_bytes=512)),
        )
    )
    node = build_assessment_graph(AssessmentGraphConfig(engine=engine))

    async def readiness(state: HostState, config: RunnableConfig):
        return await node(state, config)

    builder = StateGraph(HostState)
    builder.add_node("readiness", readiness)
    builder.add_edge(START, "readiness")
    builder.add_edge("readiness", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "large-parent-response"}}
    paused = await graph.ainvoke({"task": "Deploy"}, config)
    payload = paused["__interrupt__"][0].value
    oversized = answer(payload)
    oversized["answers"][0]["values"][payload["questions"][0]["requirement_ids"][0]] = "x" * 600
    again = await graph.ainvoke(Command(resume=oversized), config)
    assert again["__interrupt__"][0].value["questions"][0]["id"] == payload["questions"][0]["id"]
    assert len(calls) == 1
    result = await graph.ainvoke(Command(resume=answer(payload)), config)
    assert AssessmentResult.model_validate(result["readiness"]).sufficient


async def test_graph_checks_checkpoint_task_scope_session_and_source_references():
    calls = []
    saver = InMemorySaver()
    engine = SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls)))
    graph = build_assessment_graph(AssessmentGraphConfig(engine=engine, checkpointer=saver))
    config = {"configurable": {"thread_id": "trusted-boundary"}}
    source = uuid4()
    entry = {"task": "Deploy", "session_id": "session", "source_references": [str(source)]}
    initial = await graph.ainvoke(entry, config)
    payload = initial["__interrupt__"][0].value
    checkpoint = await graph.aget_state(config)
    for changed in (
        {**entry, "task": "Other task"},
        {**entry, "session_id": "other"},
        {**entry, "source_references": []},
        {**entry, "source_references": [str(uuid4())]},
    ):
        with pytest.raises(ConfigurationError, match=r"do(?:es)? not match"):
            await graph.ainvoke(changed, config)
    other_scope = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(
                EngineDependencies(model_call=model_with_calls([]), tenant_id="other")
            ),
            checkpointer=saver,
        )
    )
    with pytest.raises(ConfigurationError, match="scope does not match"):
        await other_scope.ainvoke(Command(resume=answer(payload)), config)
    assert (await graph.aget_state(config)).values == checkpoint.values
    result = await graph.ainvoke(Command(resume=answer(payload)), config)
    assert AssessmentResult.model_validate(result["readiness"]).sufficient


async def test_graph_discovery_failure_produces_a_failed_readiness_result():
    async def invalid_model(_messages):
        return "not discovery JSON"

    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=invalid_model)),
            checkpointer=InMemorySaver(),
        )
    )
    result = await graph.ainvoke(
        {"task": "Deploy"}, {"configurable": {"thread_id": "invalid-model"}}
    )
    assert not result.get("__interrupt__")
    readiness = AssessmentResult.model_validate(result["readiness"])
    assert readiness.status.value == "failed"
    assert not readiness.sufficient
    assert readiness.errors[-1].code == "model_response_error"
    assert readiness.provenance is not None


async def test_graph_streams_interrupt_and_resume_from_typed_input():
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "stream"}}
    first = [
        item
        async for item in graph.astream(
            AssessmentGraphInput(task="Deploy"), config, stream_mode="values"
        )
    ]
    payload = first[-1]["__interrupt__"][0].value
    resumed = [
        item
        async for item in graph.astream(
            Command(resume=answer(payload)), config, stream_mode="values"
        )
    ]
    assert AssessmentResult.model_validate(resumed[-1]["readiness"]).sufficient
    assert graph.get_state(config).values["assessment"] is not None
    assert graph.get_graph().nodes
    replayed = await graph.ainvoke(AssessmentGraphInput(task="Deploy"), config)
    assert AssessmentResult.model_validate(replayed["readiness"]).sufficient
    assert len(calls) == 2


async def test_graph_stream_refuses_missing_provenance_without_consuming_resume():
    audit = AGXAIAudit(AuditConfig())
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(
                EngineDependencies(model_call=model_with_calls([]), audit=audit)
            ),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "stream-retry"}}
    first = await graph.ainvoke({"task": "Deploy", "session_id": "audit"}, config)
    payload = first["__interrupt__"][0].value
    executions = [
        item
        async for item in audit.store.query(
            StoreFilter(application_id="application", tenant_id="default", item_type=Execution)
        )
        if isinstance(item, Execution)
    ]
    context = executions[0].context
    artifacts = await audit.archive.list_run(context=context)
    await audit.archive.delete_run(context)
    command = Command(resume=answer(payload))
    with pytest.raises(ProvenanceError, match="provenance"):
        _ = [item async for item in graph.astream(command, config)]
    for artifact in artifacts:
        await audit.archive.record(artifact)
    assert AssessmentResult.model_validate(
        (await graph.ainvoke(command, config))["readiness"]
    ).sufficient


@pytest.mark.parametrize("method", ["invoke", "stream"])
async def test_sync_finished_graph_refuses_missing_provenance(method):
    audit = AGXAIAudit(AuditConfig())
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(
                EngineDependencies(model_call=model_with_calls([]), audit=audit)
            ),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "sync-tampered"}}
    paused = await graph.ainvoke({"task": "Deploy"}, config)
    response = answer(paused["__interrupt__"][0].value)
    completed = await graph.ainvoke(Command(resume=response), config)
    result = AssessmentResult.model_validate(completed["readiness"])
    assert result.provenance is not None
    context = ExecutionContext(
        application_id="application",
        tenant_id="default",
        graph_id="sufficiency-engine",
        run_id=result.provenance.run_id,
        thread_id=result.session_id,
    )
    await audit.archive.delete_run(context)

    def replay():
        if method == "invoke":
            return graph.invoke(Command(resume=response), config)
        return list(graph.stream(Command(resume=response), config))

    with pytest.raises(ConfigurationError, match="asynchronous"):
        await asyncio.to_thread(replay)


def test_sync_graph_entry_points_reject_forged_state():
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "sync-forgery"}}
    for method in (graph.invoke, graph.stream):
        with pytest.raises(ConfigurationError, match="not trusted"):
            method({"task": "Deploy", "readiness": {"sufficient": True}}, config)


async def test_sync_graph_entry_guards_check_existing_checkpoint(monkeypatch):
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "sync-checkpoint"}}
    await graph.ainvoke({"task": "Deploy", "session_id": "session"}, config)
    monkeypatch.setattr(graph._graph, "invoke", lambda value, _config, **_kwargs: value)
    monkeypatch.setattr(graph._graph, "stream", lambda value, _config, **_kwargs: iter([value]))
    entry = {"task": "Deploy", "session_id": "session"}
    with pytest.raises(ConfigurationError, match="asynchronous"):
        graph.invoke(entry, config)
    with pytest.raises(ConfigurationError, match="asynchronous"):
        graph.stream(entry, config)
    with pytest.raises(ConfigurationError, match="task does not match"):
        graph.invoke({"task": "Changed", "session_id": "session"}, config)


async def test_graph_snapshot_errors_are_not_silenced(monkeypatch):
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([])))
        )
    )

    def broken(_config):
        raise ValueError("checkpoint failure")

    async def broken_async(_config):
        raise ValueError("checkpoint failure")

    monkeypatch.setattr(graph._graph, "get_state", broken)
    monkeypatch.setattr(graph._graph, "aget_state", broken_async)
    with pytest.raises(ValueError, match="checkpoint failure"):
        graph.invoke({"task": "Deploy"})
    with pytest.raises(ValueError, match="checkpoint failure"):
        await graph.ainvoke({"task": "Deploy"})


async def test_graph_rejects_non_mapping_input_without_model_calls():
    calls = []
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls(calls))),
            checkpointer=InMemorySaver(),
        )
    )
    with pytest.raises(ConfigurationError, match="task-entry mapping"):
        await graph.ainvoke(1, {"configurable": {"thread_id": "invalid"}})
    assert not calls


async def test_stateless_graph_can_assess_without_a_checkpointer(monkeypatch):
    async def model(_messages):
        return {
            "requirements": [
                {
                    **proposal(),
                    "status": "available",
                    "evidence_quote": "Linux",
                    "necessity": "not_needed",
                }
            ]
        }

    graph = build_assessment_graph(
        AssessmentGraphConfig(engine=SufficiencyEngine(EngineDependencies(model_call=model)))
    )
    result = await graph.ainvoke(AssessmentGraphInput(task="Deploy Linux"))
    assert AssessmentResult.model_validate(result["readiness"]).sufficient
    streamed = [
        item
        async for item in graph.astream(
            AssessmentGraphInput(task="Deploy Linux"), stream_mode="values"
        )
    ]
    assert AssessmentResult.model_validate(streamed[-1]["readiness"]).sufficient
    monkeypatch.setattr(graph._graph, "invoke", lambda value, _config, **_kwargs: value)
    monkeypatch.setattr(graph._graph, "stream", lambda value, _config, **_kwargs: iter([value]))
    assert graph.invoke({"task": "Deploy Linux"})["task"] == "Deploy Linux"
    assert list(graph.stream({"task": "Deploy Linux"}))[0]["task"] == "Deploy Linux"


async def test_graph_rejects_invalid_checkpoint_assessment_schema():
    graph = build_assessment_graph(
        AssessmentGraphConfig(
            engine=SufficiencyEngine(EngineDependencies(model_call=model_with_calls([]))),
            checkpointer=InMemorySaver(),
        )
    )
    config = {"configurable": {"thread_id": "invalid-checkpoint"}}
    first = await graph.ainvoke({"task": "Deploy"}, config)
    payload = first["__interrupt__"][0].value
    saved = deepcopy((await graph.aget_state(config)).values["assessment"])
    saved["schema_version"] = 999
    await graph._graph.aupdate_state(config, {"assessment": saved}, as_node="prepare")
    with pytest.raises(ConfigurationError, match="checkpointed assessment state is invalid"):
        await graph.ainvoke(Command(resume=answer(payload)), config)
