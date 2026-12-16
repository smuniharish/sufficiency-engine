"""Checkpoint-safe task-entry integration for LangGraph 1.x."""

from __future__ import annotations

import hmac
import time
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TypedDict
from uuid import UUID, uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_config
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Interrupt, interrupt
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

from .._json import FrozenConfig, FrozenModel, FrozenObject, thaw_json
from .._state import AssessmentState
from ..engine import SufficiencyEngine
from ..exceptions import (
    ClarificationError,
    ConfigurationError,
    ProvenanceError,
    SerializationError,
    SufficiencyError,
)
from ..models import AssessmentRequest, AssessmentStatus, Diagnostic, InteractionResponse

_embedded_call: ContextVar[bool] = ContextVar("sufficiency_embedded_graph_call", default=False)
_AUDIT_RETRY_MESSAGE = "Required provenance could not be committed; retry the checkpointed intent."


class AssessmentGraphInput(BaseModel):
    """Untrusted task-entry fields supplied by the host graph."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task: str
    session_id: str | None = None
    source_references: tuple[UUID, ...] | None = None


class AssessmentGraphOutput(FrozenModel):
    """Readiness output returned to the host graph."""

    readiness: FrozenObject | None = None


class AssessmentGraphState(FrozenModel):
    """Internal state restored only from the host's trusted checkpoint."""

    task: str
    session_id: str | None = None
    source_references: tuple[str, ...] | None = None
    assessment: FrozenObject | None = None
    response: FrozenObject | None = None
    readiness: FrozenObject | None = None


class _GraphResult(TypedDict, total=False):
    readiness: dict[str, JsonValue] | None
    __interrupt__: tuple[Interrupt, ...]


def _source_references(values: list[str] | tuple[str, ...]) -> tuple[UUID, ...]:
    try:
        return tuple(UUID(item) for item in values)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("source references must be UUIDs") from exc


def _restore_assessment(
    engine: SufficiencyEngine,
    saved: object,
    *,
    task: str | None,
    session_id: str | None,
    source_references: list[str] | tuple[str, ...] | None,
) -> AssessmentState:
    try:
        assessment = engine._unseal(saved)
    except SerializationError as exc:
        raise ConfigurationError("checkpointed assessment state is invalid") from exc
    engine._validate_task(assessment.task)
    engine._validate_source_references(assessment.source_references)
    expected_scope = engine._scope(
        assessment.scope.session_id if session_id is None else session_id
    )
    if assessment.scope != expected_scope:
        raise ConfigurationError("checkpointed session scope does not match assessment")
    if task != assessment.task:
        raise ConfigurationError("checkpointed task does not match assessment")
    if source_references is None:
        if assessment.source_references:
            raise ConfigurationError("checkpointed source references do not match assessment")
    else:
        references = _source_references(source_references)
        engine._validate_source_references(references)
        if references != assessment.source_references:
            raise ConfigurationError("checkpointed source references do not match assessment")
    return assessment


class _AssessmentGraph:
    """Guard a compiled graph before LangGraph can apply external updates."""

    def __init__(self, graph, engine: SufficiencyEngine) -> None:
        self._graph = graph
        self._engine = engine

    def _input(self, value):
        if isinstance(value, Command):
            if value.update is not None or value.goto or value.graph is not None:
                raise ConfigurationError("graph resume may not update or redirect state")
            if value.resume is not None:
                self._engine._validate_response(value.resume)
            return value
        if isinstance(value, BaseModel):
            fields = {
                name: getattr(value, name, None)
                for name in (
                    "task",
                    "session_id",
                    "source_references",
                    "assessment",
                    "response",
                    "readiness",
                )
            }
        elif isinstance(value, Mapping):
            fields = dict(value)
        else:
            raise ConfigurationError("graph input must be a task-entry mapping")
        if any(fields.get(name) is not None for name in ("assessment", "response", "readiness")):
            raise ConfigurationError("external assessment, response, or readiness is not trusted")
        try:
            entry = AssessmentGraphInput.model_validate(
                {
                    name: fields[name]
                    for name in ("task", "session_id", "source_references")
                    if name in fields
                }
            )
            request = AssessmentRequest(
                task=entry.task,
                session_id=entry.session_id,
                source_references=entry.source_references,
            )
        except ValidationError as exc:
            raise ConfigurationError("invalid graph task-entry input") from exc
        return request.model_dump(mode="json", include={"task", "session_id", "source_references"})

    def _check_checkpoint(self, value, snapshot) -> AssessmentState | None:
        if snapshot is None:
            if isinstance(value, Command) and not _embedded_call.get():
                raise ConfigurationError("graph resume requires a trusted checkpoint")
            return None
        saved = snapshot.values.get("assessment")
        if saved is None:
            if snapshot.values.get("readiness") is not None:
                raise ConfigurationError("checkpointed readiness has no assessment")
            if isinstance(value, Command) and not _embedded_call.get():
                raise ConfigurationError("graph resume requires a trusted checkpoint")
            return None
        assessment = _restore_assessment(
            self._engine,
            saved,
            task=snapshot.values.get("task"),
            session_id=snapshot.values.get("session_id"),
            source_references=snapshot.values.get("source_references"),
        )
        readiness = snapshot.values.get("readiness")
        if readiness is not None:
            if assessment.result is not None:
                expected_readiness = assessment.result.model_dump(mode="json")
            elif assessment.pending_audit is not None:
                expected_readiness = self._engine._failed_result(
                    assessment,
                    "provenance_error",
                    _AUDIT_RETRY_MESSAGE,
                    retryable=True,
                ).model_dump(mode="json")
            else:
                raise ConfigurationError("checkpointed readiness has no completed assessment")
            if readiness != expected_readiness:
                raise ConfigurationError("checkpointed readiness does not match assessment")
        if isinstance(value, Mapping):
            if value["task"] != assessment.task:
                raise ConfigurationError("checkpointed task does not match")
            if (
                value["session_id"] is not None
                and value["session_id"] != assessment.scope.session_id
            ):
                raise ConfigurationError("checkpointed session does not match")
            references = value["source_references"]
            if (
                references is not None
                and tuple(UUID(item) for item in references) != assessment.source_references
            ):
                raise ConfigurationError("checkpointed source references do not match")
        return assessment

    def _snapshot(self, config):
        try:
            return self._graph.get_state(config)
        except ValueError as exc:
            if self._graph.checkpointer is None and str(exc) == "No checkpointer set":
                return None
            raise

    async def _asnapshot(self, config):
        try:
            return await self._graph.aget_state(config)
        except ValueError as exc:
            if self._graph.checkpointer is None and str(exc) == "No checkpointer set":
                return None
            raise

    def invoke(self, value, config=None, **kwargs):
        value = self._input(value)
        snapshot = self._snapshot(config)
        if self._check_checkpoint(value, snapshot) is not None:
            raise ConfigurationError("checkpointed assessments require asynchronous invocation")
        return self._graph.invoke(value, config, **kwargs)

    async def ainvoke(self, value, config=None, **kwargs) -> _GraphResult:
        value = self._input(value)
        snapshot = await self._asnapshot(config)
        assessment = self._check_checkpoint(value, snapshot)
        if assessment is not None:
            try:
                await self._engine._verify_restored_audit(assessment)
            except ProvenanceError:
                if self._graph.checkpointer is None or _embedded_call.get():
                    raise
                return {
                    "readiness": self._engine._failed_result(
                        assessment,
                        "provenance_error",
                        "Required checkpointed provenance could not be verified.",
                        retryable=True,
                    ).model_dump(mode="json")
                }
        return await self._graph.ainvoke(value, config, **kwargs)

    def stream(self, value, config=None, **kwargs):
        value = self._input(value)
        snapshot = self._snapshot(config)
        if self._check_checkpoint(value, snapshot) is not None:
            raise ConfigurationError("checkpointed assessments require asynchronous invocation")
        return self._graph.stream(value, config, **kwargs)

    async def astream(self, value, config=None, **kwargs):
        value = self._input(value)
        snapshot = await self._asnapshot(config)
        assessment = self._check_checkpoint(value, snapshot)
        if assessment is not None:
            await self._engine._verify_restored_audit(assessment)
        async for item in self._graph.astream(value, config, **kwargs):
            yield item

    async def __call__(self, value, config):
        token = _embedded_call.set(True)
        try:
            return await self.ainvoke(value, config)
        finally:
            _embedded_call.reset(token)

    def get_state(self, config, **kwargs):
        return self._graph.get_state(config, **kwargs)

    async def aget_state(self, config, **kwargs):
        return await self._graph.aget_state(config, **kwargs)

    def get_graph(self, **kwargs):
        return self._graph.get_graph(**kwargs)


class AssessmentGraphConfig(FrozenConfig):
    """Runtime dependencies for a standalone or embedded assessment graph."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    engine: SufficiencyEngine
    checkpointer: BaseCheckpointSaver | None = None


def build_assessment_graph(config: AssessmentGraphConfig) -> _AssessmentGraph:
    """Build a task-entry subgraph using LangGraph's authoritative checkpoints.

    The host owns the checkpointer and must resume with the same thread ID.
    No standalone session snapshot is written. The host consumes ``readiness``
    and owns terminal notification; ``command_call`` is not invoked by this
    adapter because a restarted graph node could replay external side effects.

    """
    if not isinstance(config, AssessmentGraphConfig):
        raise ConfigurationError("config must be an AssessmentGraphConfig")
    config = AssessmentGraphConfig.model_validate(config)
    engine, checkpointer = config.engine, config.checkpointer

    async def prepare(state: AssessmentGraphState) -> dict[str, JsonValue]:
        task = state.task
        # AssessmentGraphState validation rejects non-string tasks before nodes run.
        if not isinstance(task, str):  # pragma: no cover
            raise ConfigurationError("graph state must include a task")
        saved = state.assessment
        if saved is None:
            scope = engine._scope(uuid4().hex if state.session_id is None else state.session_id)
            references = _source_references(state.source_references or ())
            assessment = engine._new_state(task, scope, references)
        else:
            assessment = _restore_assessment(
                engine,
                saved,
                task=task,
                session_id=state.session_id,
                source_references=state.source_references,
            )
            await engine._verify_restored_audit(assessment)
        if assessment.phase == "discover" and assessment.pending_audit is None:
            try:
                await engine._discover_and_plan(assessment)
            except SufficiencyError as exc:
                assessment.errors.append(
                    Diagnostic(code=exc.code, message=str(exc), retryable=exc.retryable)
                )
                engine._prepare_terminal(assessment, AssessmentStatus.FAILED)
        return {
            "session_id": assessment.scope.session_id,
            "assessment": engine._seal(assessment),
            "readiness": None,
        }

    async def audit(state: AssessmentGraphState) -> dict[str, JsonValue]:
        assessment = engine._unseal(state.assessment)
        if assessment.pending_audit is not None:
            try:
                await engine._commit_audit(assessment)
            except ProvenanceError:
                if checkpointer is None or _embedded_call.get():
                    raise
                failed = engine._failed_result(
                    assessment,
                    "provenance_error",
                    _AUDIT_RETRY_MESSAGE,
                    retryable=True,
                )
                return {
                    "assessment": engine._seal(assessment),
                    "readiness": failed.model_dump(mode="json"),
                }
        return {
            "assessment": engine._seal(assessment),
            "readiness": assessment.result.model_dump(mode="json") if assessment.result else None,
        }

    def route(graph_state: AssessmentGraphState) -> str:
        if graph_state.readiness is not None:
            return "done"
        return "interrupt"

    def response_seal(assessment: AssessmentState, value: JsonValue) -> str:
        return engine._state_seal(
            assessment,
            {
                "graph_response": value,
                "thread_id": get_config()["configurable"].get("thread_id"),
                "assessment_id": str(assessment.assessment_id),
                "audit_sequence": assessment.audit_sequence,
            },
        )

    def interrupt_node(state: AssessmentGraphState) -> dict[str, JsonValue]:
        assessment = engine._unseal(state.assessment)
        value = interrupt(engine._payload(assessment).model_dump(mode="json"))
        try:
            engine._validate_response(value)
            response = InteractionResponse.model_validate(value)
            payload = response.model_dump(mode="json", exclude_unset=True)
            engine._validate_response(payload)
        except (ValidationError, ClarificationError):
            payload = None
        return {"response": {"payload": payload, "seal": response_seal(assessment, payload)}}

    async def apply_response(state: AssessmentGraphState) -> dict[str, JsonValue]:
        assessment = engine._unseal(state.assessment)
        saved = state.response
        if not isinstance(saved, Mapping) or set(saved) != {"payload", "seal"}:
            raise ConfigurationError("checkpointed clarification response is not sealed")
        payload = saved["payload"]
        engine._validate_response(payload)
        value = thaw_json(payload)
        seal = saved["seal"]
        if not isinstance(seal, str) or not hmac.compare_digest(
            seal.encode("utf-8"), response_seal(assessment, value).encode("utf-8")
        ):
            raise ConfigurationError("checkpointed clarification response integrity check failed")
        await engine._verify_restored_audit(assessment)
        try:
            started = time.perf_counter()
            response = InteractionResponse.model_validate(value)
            engine._apply_response(assessment, response)
            if assessment.phase == "discover":
                engine._prepare_audit(assessment, "answered", terminal=False)
            await engine._observe(
                assessment,
                "clarification",
                "cancelled" if response.cancelled else "ok",
                time.perf_counter() - started,
            )
        except (ValidationError, ClarificationError):
            engine._reject_response(assessment)
            if assessment.phase != "finished":
                engine._prepare_audit(assessment, "pending", terminal=False)
        return {"assessment": engine._seal(assessment), "response": None}

    builder = StateGraph(
        AssessmentGraphState,
        input_schema=AssessmentGraphInput,
        output_schema=AssessmentGraphOutput,
    )
    builder.add_node("prepare", prepare)
    builder.add_node("audit", audit)
    builder.add_node("audit_response", audit)
    builder.add_node("interrupt", interrupt_node)
    builder.add_node("apply_response", apply_response)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "audit")
    builder.add_conditional_edges("audit", route, {"done": END, "interrupt": "interrupt"})
    builder.add_edge("interrupt", "apply_response")
    builder.add_edge("apply_response", "audit_response")
    builder.add_conditional_edges(
        "audit_response",
        lambda state: "done" if state.readiness is not None else "prepare",
        {"done": END, "prepare": "prepare"},
    )
    graph = builder.compile(checkpointer=checkpointer, name="sufficiency_assessment")
    return _AssessmentGraph(graph, engine)
