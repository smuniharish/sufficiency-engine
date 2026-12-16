"""Async-first, provider-independent task readiness assessment."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import secrets
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TypeVar
from uuid import UUID, uuid4, uuid5

from pydantic import (
    ConfigDict,
    Field,
    JsonValue,
    StrictBytes,
    ValidationError,
    model_validator,
)

from ._callbacks import invoke
from ._clarification import (
    combine_related_questions,
    deduplicate_questions,
    validate_answer,
    validate_response_size,
)
from ._discovery import DiscoveryResponse, RequirementProposal, discover
from ._json import FrozenConfig, thaw_json, thaw_object
from ._state import AssessmentState
from .config import EngineConfig
from .embedding import EmbeddingModelABC
from .exceptions import (
    CallbackError,
    ClarificationError,
    ConfigurationError,
    ModelResponseError,
    PersistenceError,
    ProvenanceError,
    SerializationError,
    SessionConflictError,
    SufficiencyError,
)
from .models import (
    Answer,
    AnswerStatus,
    AnswerSubmission,
    AssessmentRequest,
    AssessmentResult,
    AssessmentStatus,
    Assumption,
    AssumptionStatus,
    ClarificationPayload,
    ClarificationQuestion,
    Decision,
    DeletePreviewAuditRequest,
    DeleteSessionRequest,
    Diagnostic,
    InteractionResponse,
    NecessityDecision,
    ProvenanceReferences,
    QuestionStatus,
    Requirement,
    RequirementClassification,
    RequirementLifecycle,
    RequirementLineage,
    RequirementStatus,
    RiskLevel,
)
from .persistence import (
    AcquireSessionRequest,
    DeleteStoredSessionRequest,
    InMemoryPersistence,
    PersistenceABC,
    ReleaseSessionRequest,
    RenewSessionRequest,
    SaveSessionRequest,
    SessionClaim,
    SessionScope,
    _OpaqueIdentifier,
)
from .policy import (
    BlockingPolicyRequest,
    TransitionRequirementRequest,
    apply_blocking_policy,
    transition_requirement,
)
from .provenance import (
    AGXAIAudit,
    AuditConfig,
    AuditIntent,
    AuditManifest,
    CommitAuditRequest,
    PrepareAuditRequest,
    VerifyAuditRequest,
    _intent_matches,
)
from .telemetry import Observation

_COMPLETION_REASONS = {
    AssessmentStatus.SUFFICIENT: "All discovered required information is supported and audited.",
    AssessmentStatus.INSUFFICIENT: "The supplied information does not establish readiness.",
    AssessmentStatus.CANCELLED: "The application cancelled the assessment.",
    AssessmentStatus.ITERATION_LIMIT_REACHED: "The clarification iteration limit was reached.",
    AssessmentStatus.FAILED: "The assessment could not be completed safely.",
}
_T = TypeVar("_T")
_RUN_NAMESPACE = UUID("6f1c2a43-56b8-5d0e-9a51-6a3f0c7d2b84")
_MIN_INTEGRITY_KEY_BYTES = 32
_SEAL_VERSION = "hmac-sha256-v1"
_SEAL_DOMAIN = b"sufficiency-engine/state-seal/v1\x00"
_COMMITMENT_DOMAIN = b"sufficiency-engine/state-commitment/v1\x00"
_KEY_ID_DOMAIN = b"sufficiency-engine/key-id/v1"
_INVALID_STATE = "session state has an invalid or unsupported schema"


def _contains_whitespace_normalized(quote: str, text: str) -> bool:
    """Match evidence despite differences in whitespace encoding or layout."""
    return " ".join(quote.split()) in " ".join(text.split())


def _integrity_key_id(key: bytes) -> str:
    """Identify a key without revealing it, so sessions can select their sealing key."""
    return hmac.new(key, _KEY_ID_DOMAIN, hashlib.sha256).hexdigest()[:32]


class EngineDependencies(FrozenConfig):
    """Application-owned dependencies, trusted scope, and engine policy.

    The model callback receives provider-neutral messages. The optional
    interrupt, command, and telemetry callbacks receive clarification
    payloads, terminal results, and sanitized observations, respectively.
    Unless provided, each engine creates isolated in-memory session and audit
    stores. ``config`` controls assessment policy, retries, and limits.

    Keep ``integrity_key`` outside storage. It binds saved state and audit
    commitments to a host-held secret of at least 32 bytes. Retired keys in
    ``previous_integrity_keys`` can verify existing sessions; new sessions
    always use the current key.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, hide_input_in_errors=True)

    model_call: Callable[[list[dict[str, str]]], object]
    interrupt_call: Callable[[ClarificationPayload], object] | None = None
    command_call: Callable[[AssessmentResult], object] | None = None
    config: EngineConfig = Field(default_factory=EngineConfig)
    persistence: PersistenceABC | None = None
    audit: AGXAIAudit | None = None
    embedding_model: EmbeddingModelABC | None = None
    telemetry_call: Callable[[Observation], object] | None = None
    application_id: _OpaqueIdentifier = "application"
    tenant_id: _OpaqueIdentifier = "default"
    integrity_key: StrictBytes | None = Field(default=None, repr=False, exclude=True)
    previous_integrity_keys: tuple[StrictBytes, ...] = Field(default=(), repr=False, exclude=True)

    @model_validator(mode="after")
    def _validate_keys(self) -> EngineDependencies:
        if self.previous_integrity_keys and self.integrity_key is None:
            raise ValueError("previous_integrity_keys require an integrity_key")
        keys = self.previous_integrity_keys
        if self.integrity_key is not None:
            keys = (self.integrity_key, *keys)
        if any(len(key) < _MIN_INTEGRITY_KEY_BYTES for key in keys):
            raise ValueError("integrity_key must be at least 32 bytes")
        if len(set(keys)) != len(keys):
            raise ValueError("integrity keys must be distinct")
        return self


class SufficiencyEngine:
    """Assess one task without executing it or managing the host's context.

    Args:
        dependencies: Application-owned callbacks, stores, scope, and policy.

    Synchronous callbacks run in a worker thread. Timeout or cancellation cannot
    forcibly stop an already running synchronous callback. The host must enforce
    authorization for session and tenant identifiers.
    """

    def __init__(self, dependencies: EngineDependencies) -> None:
        if not isinstance(dependencies, EngineDependencies):
            raise ConfigurationError("dependencies must be EngineDependencies")
        dependencies = EngineDependencies.model_validate(dependencies)
        integrity_key = dependencies.integrity_key
        keys = (
            () if integrity_key is None else (integrity_key, *dependencies.previous_integrity_keys)
        )
        self._integrity_keys = {_integrity_key_id(key): key for key in keys}
        self._integrity_key_id = None if integrity_key is None else _integrity_key_id(integrity_key)
        self.config = dependencies.config
        self.model_call = dependencies.model_call
        self.interrupt_call = dependencies.interrupt_call
        self.command_call = dependencies.command_call
        self.telemetry_call = dependencies.telemetry_call
        self.persistence = (
            InMemoryPersistence() if dependencies.persistence is None else dependencies.persistence
        )
        self.audit = AGXAIAudit(AuditConfig()) if dependencies.audit is None else dependencies.audit
        self.embedding_model = dependencies.embedding_model
        self.application_id = dependencies.application_id
        self.tenant_id = dependencies.tenant_id
        timeout = self.config.limits.callback_timeout_seconds
        retries = self.config.max_model_retries
        backoff = sum(min(0.1 * (2**attempt), 1.0) for attempt in range(retries))
        telemetry_budget = (retries + 2) * timeout if self.telemetry_call is not None else 0.0
        budget = (retries + 1) * timeout + backoff + telemetry_budget + self.audit.operation_timeout
        self._lease_seconds = max(60.0, budget * 1.5 + 5.0)
        if not math.isfinite(self._lease_seconds):
            raise ConfigurationError("callback timeout is too large for a session lease")

    def _scope(self, session_id: str) -> SessionScope:
        try:
            return SessionScope(
                application_id=self.application_id, tenant_id=self.tenant_id, session_id=session_id
            )
        except ValidationError as exc:
            raise ConfigurationError("session ID must be an opaque identifier") from exc

    @staticmethod
    def _session_run_id(scope: SessionScope) -> UUID:
        """Bind a session's AGXAI run to its scope so replaced state cannot escape it."""
        name = json.dumps(
            [scope.application_id, scope.tenant_id, scope.session_id], separators=(",", ":")
        )
        return uuid5(_RUN_NAMESPACE, name)

    def _key(self, state: AssessmentState) -> bytes:
        """Return the session's keying material; refuse unknown keys and downgrades."""
        salt = bytes.fromhex(state.audit_integrity_key)
        if state.integrity_key_id is None:
            if self._integrity_keys:
                raise SerializationError("session state was sealed without the integrity key")
            return salt
        key = self._integrity_keys.get(state.integrity_key_id)
        if key is None:
            if not self._integrity_keys:
                raise SerializationError("session state requires an integrity key")
            raise SerializationError("session state was sealed with an unknown integrity key")
        return hmac.new(key, salt, hashlib.sha256).digest()

    def _state_seal(self, state: AssessmentState, payload: Mapping[str, object]) -> str:
        try:
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise SerializationError(_INVALID_STATE) from exc
        digest = hmac.new(
            self._key(state), _SEAL_DOMAIN + encoded.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return f"{_SEAL_VERSION}:{digest}"

    def _seal(self, state: AssessmentState) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = state.model_dump(mode="json")
        payload["integrity_seal"] = self._state_seal(state, payload)
        return payload

    def _unseal(self, saved: object) -> AssessmentState:
        """Restore saved state only if its keyed seal and session run binding hold."""
        if not isinstance(saved, Mapping):
            raise SerializationError(_INVALID_STATE)
        payload = thaw_object(saved) if isinstance(saved, MappingProxyType) else dict(saved)
        seal = payload.pop("integrity_seal", None)
        try:
            state = AssessmentState.model_validate(payload)
        except ValidationError as exc:
            raise SerializationError(_INVALID_STATE) from exc
        expected = self._state_seal(state, payload)
        if not isinstance(seal, str) or not hmac.compare_digest(
            seal.encode("utf-8"), expected.encode("utf-8")
        ):
            raise SerializationError("session state integrity check failed")
        if state.run_id != self._session_run_id(state.scope):
            raise SerializationError("session state is not bound to its session run")
        return state

    def _new_state(
        self,
        task: str,
        scope: SessionScope,
        source_references: tuple[UUID, ...],
        *,
        preview: bool = False,
    ) -> AssessmentState:
        self._validate_task(task)
        self._validate_source_references(source_references)
        return AssessmentState(
            schema_version=3,
            scope=scope,
            task=task,
            source_references=source_references,
            assessment_id=uuid4(),
            run_id=uuid4() if preview else self._session_run_id(scope),
            started_at=datetime.now(UTC),
            phase="discover",
            audit_integrity_key=secrets.token_hex(32),
            integrity_key_id=self._integrity_key_id,
        )

    def _validate_source_references(self, source_references: tuple[UUID, ...]) -> None:
        if len(source_references) > self.config.limits.max_requirements:
            raise ConfigurationError("source reference limit exceeded")
        if any(not isinstance(reference, UUID) for reference in source_references):
            raise ConfigurationError("source references must be UUIDs")
        if len(set(source_references)) != len(source_references):
            raise ConfigurationError("source references must be unique")

    def _validate_task(self, task: str) -> None:
        if not isinstance(task, str) or not task.strip():
            raise ConfigurationError("task input must be nonempty text")
        try:
            size = len(task.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ConfigurationError("task input must be valid UTF-8") from exc
        if size > self.config.limits.max_input_bytes:
            raise ConfigurationError("task input exceeds the configured size limit")

    def _validate_response(self, response: object) -> None:
        validate_response_size(response, self.config.limits.max_clarification_bytes)

    async def execute(
        self,
        request: AssessmentRequest,
    ) -> AssessmentResult:
        """Assess a task or resume an existing session.

        A previously dispatched interaction is never automatically replayed after
        failure or interruption. Supply ``response`` explicitly when resuming an
        ambiguous interaction. A failed audit remains pending and is retried
        using the same stable identifiers on resume.

        With ``preview_only=True``, return an audited readiness snapshot with
        missing required and useful optional questions. No interaction or terminal
        callback is dispatched, and no session is read or saved. The snapshot
        cannot accept answers or be resumed; a later assessment starts separately.

        Raises:
            ConfigurationError: If input, resume options, or identifiers are invalid.
            ClarificationError: If an explicit response is oversized or not valid JSON.
            PersistenceError: If session state cannot be safely loaded or saved.
            CallbackError: If terminal notification fails or has an ambiguous outcome.
        """
        if not isinstance(request, AssessmentRequest):
            raise ConfigurationError("request must be an AssessmentRequest")
        input = request.task
        session_id = request.session_id
        resume = request.resume
        response = request.response
        source_references = request.source_references
        preview_only = request.preview_only
        self._validate_task(input)
        if response is not None:
            self._validate_response(response)
        scope = self._scope(uuid4().hex if session_id is None else session_id)
        if preview_only:
            references = () if source_references is None else source_references
            return await self._preview(self._new_state(input, scope, references, preview=True))
        async with self._claimed(scope) as claim:
            stored = await self._persistence_call(self.persistence.load(scope))
            if resume:
                if stored is None:
                    raise ConfigurationError("session does not exist")
                state = self._unseal(stored.state)
                if state.scope != scope or state.task != input:
                    raise ConfigurationError("resume input or session scope does not match")
                if state.deleting:
                    raise PersistenceError("session deletion is pending; retry delete_session")
                self._validate_source_references(state.source_references)
                if source_references is not None:
                    self._validate_source_references(source_references)
                    if source_references != state.source_references:
                        raise ConfigurationError("resume source references do not match")
                try:
                    await self._verify_restored_audit(state)
                except ProvenanceError:
                    return self._failed_result(
                        state,
                        "provenance_error",
                        "Saved provenance could not be verified; retry the session.",
                        retryable=True,
                    )
                revision: int | None = stored.revision
            else:
                if stored is not None:
                    raise SessionConflictError("session already exists")
                references = () if source_references is None else source_references
                state = self._new_state(input, scope, references)
                revision = None
                revision = await self._save(state, revision, claim)

            supplied = response
            while True:
                await self._persistence_call(
                    self.persistence.renew(
                        RenewSessionRequest(
                            scope=scope, claim=claim, lease_seconds=self._lease_seconds
                        )
                    )
                )
                if state.pending_audit is not None:
                    try:
                        await self._commit_audit(state, claim)
                    except ProvenanceError:
                        return self._failed_result(
                            state,
                            "provenance_error",
                            "Required provenance could not be committed; "
                            "the session can be resumed.",
                            retryable=True,
                        )
                    revision = await self._save(state, revision, claim)
                    continue
                if state.phase == "finished":
                    if supplied is not None:
                        raise ConfigurationError(
                            "cannot submit a response to a finished assessment"
                        )
                    if state.result is None:
                        raise SerializationError("finished session has no result")
                    if self.command_call is not None and state.notification == "dispatched":
                        raise CallbackError(
                            "terminal notification outcome is ambiguous and will not be replayed"
                        )
                    try:
                        await self._verify_restored_audit(state)
                    except ProvenanceError:
                        return self._failed_result(
                            state,
                            "provenance_error",
                            "Saved provenance could not be verified; retry the session.",
                            retryable=True,
                        )
                    if self.command_call is not None and state.notification == "not_started":
                        state.notification = "dispatched"
                        revision = await self._save(state, revision, claim)
                        try:
                            await invoke(
                                self.command_call,
                                state.result,
                                self.config.limits.callback_timeout_seconds,
                            )
                        except Exception as exc:
                            raise CallbackError(
                                "terminal notification failed; it may have run "
                                "and will not be replayed"
                            ) from exc
                        state.notification = "done"
                        revision = await self._save(state, revision, claim)
                        try:
                            await self._verify_restored_audit(state)
                        except ProvenanceError:
                            return self._failed_result(
                                state,
                                "provenance_error",
                                "Saved provenance could not be verified; retry the session.",
                                retryable=True,
                            )
                    return state.result
                if state.phase == "discover":
                    try:
                        await self._discover_and_plan(state)
                    except SufficiencyError as exc:
                        state.errors.append(
                            Diagnostic(code=exc.code, message=str(exc), retryable=exc.retryable)
                        )
                        self._prepare_terminal(state, AssessmentStatus.FAILED)
                    revision = await self._save(state, revision, claim)
                    continue

                if supplied is None:
                    if state.interaction_dispatched:
                        return self._failed_result(
                            state,
                            "interaction_ambiguous",
                            "The prior interaction may have run; resume with an explicit response.",
                            retryable=True,
                        )
                    if self.interrupt_call is None:
                        self._prepare_terminal(state, AssessmentStatus.INSUFFICIENT)
                        revision = await self._save(state, revision, claim)
                        continue
                    state.interaction_dispatched = True
                    revision = await self._save(state, revision, claim)
                    try:
                        supplied = await invoke(
                            self.interrupt_call,
                            self._payload(state),
                            self.config.limits.callback_timeout_seconds,
                        )
                    except Exception:
                        return self._failed_result(
                            state,
                            "clarification_callback_error",
                            "Clarification callback failed; resume with an explicit response.",
                            retryable=True,
                        )
                try:
                    started = time.perf_counter()
                    self._validate_response(supplied)
                    parsed = InteractionResponse.model_validate(supplied)
                    self._apply_response(state, parsed)
                    if state.phase == "discover":
                        self._prepare_audit(state, "answered", terminal=False)
                    await self._observe(
                        state,
                        "clarification",
                        "cancelled" if parsed.cancelled else "ok",
                        time.perf_counter() - started,
                    )
                except (ValidationError, ClarificationError):
                    self._reject_response(state)
                    if state.phase != "finished":
                        self._prepare_audit(state, "pending", terminal=False)
                    revision = await self._save(state, revision, claim)
                    if state.phase == "finished":
                        supplied = None
                        continue
                    try:
                        await self._commit_audit(state, claim)
                    except ProvenanceError:
                        return self._failed_result(
                            state,
                            "provenance_error",
                            "Required provenance could not be committed; "
                            "the session can be resumed.",
                            retryable=True,
                        )
                    revision = await self._save(state, revision, claim)
                    return self._failed_result(
                        state,
                        "clarification_error",
                        "Clarification response is invalid; resume with a corrected response.",
                        retryable=True,
                    )
                supplied = None
                revision = await self._save(state, revision, claim)

    async def delete_session(self, request: DeleteSessionRequest) -> None:
        """Delete a saved session and its AGXAI run; previews are separate.

        The AGXAI run is bound to the session scope, so this also removes
        provenance left without a saved session, such as by an interrupted first
        save or a LangGraph assessment using this session ID. Repeating it is safe.
        """
        if not isinstance(request, DeleteSessionRequest):
            raise ConfigurationError("request must be a DeleteSessionRequest")
        scope = self._scope(request.session_id)
        from agxai import ExecutionContext

        context = ExecutionContext(
            application_id=scope.application_id,
            tenant_id=scope.tenant_id,
            graph_id="sufficiency-engine",
            run_id=self._session_run_id(scope),
            thread_id=scope.session_id,
        )
        async with self._claimed(scope) as claim:
            stored = await self._persistence_call(self.persistence.load(scope))
            if stored is None:
                await self._fence(scope, claim)
                await self.audit.delete_run(context)
                return
            state = self._unseal(stored.state)
            if state.scope != scope:
                raise SerializationError("stored session scope does not match")
            state.deleting = True
            revision = await self._save(state, stored.revision, claim)
            await self._fence(scope, claim)
            await self.audit.delete_run(context)
            await self._persistence_call(
                self.persistence.delete(
                    DeleteStoredSessionRequest(scope=scope, expected_revision=revision, claim=claim)
                )
            )

    async def delete_preview_audit(self, request: DeletePreviewAuditRequest) -> None:
        """Delete one preview's AGXAI run in this engine's application and tenant.

        Use the session ID and preview_run_id returned by execute. No session is
        read or modified. The host must authorize the run ID. The audit checks
        that surviving records match the full preview context before deletion.
        Repeating a completed or partially failed deletion is safe.

        Raises:
            ConfigurationError: If the input is not a DeletePreviewAuditRequest.
            ProvenanceError: If records do not match the preview or deletion fails.
        """
        if not isinstance(request, DeletePreviewAuditRequest):
            raise ConfigurationError("request must be a DeletePreviewAuditRequest")
        scope = self._scope(request.session_id)
        from agxai import ExecutionContext

        context = ExecutionContext(
            application_id=scope.application_id,
            tenant_id=scope.tenant_id,
            graph_id="sufficiency-engine",
            run_id=request.run_id,
            thread_id=scope.session_id,
        )
        await self.audit._delete_preview(context)

    @staticmethod
    async def _persistence_call(operation: Awaitable[_T]) -> _T:
        try:
            return await operation
        except PersistenceError:
            raise
        except Exception as exc:
            raise PersistenceError("session persistence operation failed") from exc

    @asynccontextmanager
    async def _claimed(self, scope: SessionScope) -> AsyncGenerator[SessionClaim]:
        claim = await self._persistence_call(
            self.persistence.acquire(
                AcquireSessionRequest(scope=scope, owner=uuid4(), lease_seconds=self._lease_seconds)
            )
        )
        owner = asyncio.current_task()
        assert owner is not None
        failures: list[PersistenceError] = []

        async def heartbeat() -> None:
            try:
                while True:
                    await asyncio.sleep(self._lease_seconds / 3)
                    try:
                        async with asyncio.timeout(self._lease_seconds / 3):
                            await self._persistence_call(
                                self.persistence.renew(
                                    RenewSessionRequest(
                                        scope=scope, claim=claim, lease_seconds=self._lease_seconds
                                    )
                                )
                            )
                    except TimeoutError as exc:
                        raise PersistenceError("session lease renewal timed out") from exc
            except asyncio.CancelledError:
                raise
            except PersistenceError as exc:
                failures.append(exc)
                owner.cancel()

        renewal = asyncio.create_task(heartbeat())
        try:
            try:
                yield claim
            finally:
                renewal.cancel()
                try:
                    await asyncio.gather(renewal, return_exceptions=True)
                finally:
                    await self._persistence_call(
                        self.persistence.release(ReleaseSessionRequest(scope=scope, claim=claim))
                    )
        except asyncio.CancelledError as exc:
            # Undo only the heartbeat's own cancellation; an external one still propagates.
            if failures and owner.uncancel() == 0:
                raise failures[0] from exc
            raise

    async def _fence(self, scope: SessionScope, claim: SessionClaim | None) -> None:
        """Confirm the lease and fencing token immediately around AGXAI writes."""
        if claim is not None:
            await self._persistence_call(
                self.persistence.renew(
                    RenewSessionRequest(scope=scope, claim=claim, lease_seconds=self._lease_seconds)
                )
            )

    async def _save(self, state: AssessmentState, revision: int | None, claim: SessionClaim) -> int:
        saved = await self._persistence_call(
            self.persistence.save(
                SaveSessionRequest(
                    scope=state.scope,
                    state=self._seal(state),
                    expected_revision=revision,
                    claim=claim,
                )
            )
        )
        return saved.revision

    def _prior(self, state: AssessmentState) -> list[dict[str, JsonValue]]:
        proposals = {proposal.key: proposal for proposal in state.proposals}
        if any(item.key not in proposals for item in state.requirements):
            raise SerializationError("a stored requirement has no discovery contract")
        return [
            {
                "key": item.key,
                "description": item.description,
                "classification": item.classification.value,
                "status": item.status.value,
                "lifecycle": item.lifecycle.value,
                "answer_type": proposals[item.key].answer_type.value,
                "answer_slot": proposals[item.key].answer_slot,
                "constraints": proposals[item.key].constraints.model_dump(mode="json"),
                "evidence_ids": [str(evidence_id) for evidence_id in item.source_evidence_ids],
                "dependencies": [str(dependency_id) for dependency_id in item.dependencies],
                "answers": [
                    thaw_json(answer.value)
                    for answer in state.answers
                    if answer.requirement_id == item.id and answer.status is AnswerStatus.VALID
                ],
                "answer_history": [
                    {"value": thaw_json(answer.value), "status": answer.status.value}
                    for answer in state.answers
                    if answer.requirement_id == item.id
                ],
                "questions": [
                    {"text": question.text, "status": question.status.value}
                    for question in state.questions
                    if item.id in question.requirement_ids
                ],
                "decisions": [
                    {"action": decision.action.value, "reason": decision.reason}
                    for decision in state.decisions
                    if item.id in decision.requirement_ids
                ],
            }
            for item in state.requirements
        ]

    def _evidence_for_quote(
        self, state: AssessmentState, quote: str, requirement_ids: frozenset[UUID]
    ) -> tuple[UUID, ...]:
        """Resolve a quote to the task or to answers owned by ``requirement_ids``.

        Answers are bound to the requirement they were given for, so a quote can never borrow
        another requirement's answer unless explicit lineage names that requirement as a parent.
        """
        if not quote.strip():
            raise ModelResponseError("available requirement has an empty evidence quote")
        if _contains_whitespace_normalized(quote, state.task):
            return (uuid5(state.assessment_id, "task-input"),)
        for answer in reversed(state.answers):
            if answer.status is AnswerStatus.VALID and answer.requirement_id in requirement_ids:
                text = json.dumps(thaw_json(answer.value), ensure_ascii=False, allow_nan=False)
                if _contains_whitespace_normalized(quote, text):
                    return (
                        uuid5(
                            state.assessment_id,
                            f"answer-evidence:{answer.id}",
                        ),
                    )
        state.warnings.append(
            Diagnostic(
                code="unsupported_evidence_quote",
                message=(
                    "A model-provided evidence quote could not be matched to the task "
                    "or an accepted answer; the requirement remains unresolved."
                ),
            )
        )
        return ()

    def _reconcile(self, state: AssessmentState, response: DiscoveryResponse) -> None:
        existing = {item.key: item for item in state.requirements}
        prior_by_id = {item.id: item for item in state.requirements}
        prior_proposals = {proposal.key: proposal for proposal in state.proposals}
        prior_keys = set(existing)
        ids = {key: item.id for key, item in existing.items()}
        for proposal in response.requirements:
            ids.setdefault(proposal.key, uuid5(state.assessment_id, f"requirement:{proposal.key}"))
        inherited: dict[str, set[UUID]] = {}
        for change in response.lineage:
            if change.operation == "retire":
                continue
            parent_ids = {existing[key].id for key in change.parent_keys if key in existing}
            for key in change.successor_keys:
                if key not in existing:
                    inherited.setdefault(key, set()).update(parent_ids)
        for proposal in response.requirements:
            previous = existing.get(proposal.key)
            owner_ids = {ids[proposal.key], *inherited.get(proposal.key, ())}
            pending_owners = list(owner_ids)
            while pending_owners:
                owner = prior_by_id.get(pending_owners.pop())
                if owner is None:
                    continue
                for parent_id in owner.parent_ids:
                    if parent_id not in owner_ids:
                        owner_ids.add(parent_id)
                        pending_owners.append(parent_id)
            owners = frozenset(owner_ids)
            if previous is not None and previous.classification is not proposal.classification:
                raise ModelResponseError("an existing requirement changed classification")
            if previous is not None:
                prior = prior_proposals[proposal.key]
                if (
                    previous.description != proposal.description
                    or prior.answer_type is not proposal.answer_type
                    or prior.answer_slot != proposal.answer_slot
                    or prior.constraints != proposal.constraints
                    or previous.lifecycle
                    in {RequirementLifecycle.SUPERSEDED, RequirementLifecycle.RETIRED}
                ):
                    raise ModelResponseError(
                        "requirement identity changed; use explicit superseding lineage"
                    )
            try:
                dependencies = tuple(ids[key] for key in proposal.dependencies)
            except KeyError as exc:
                raise ModelResponseError("model proposed an unknown dependency") from exc
            if proposal.conflicts:
                for quote in proposal.conflicts:
                    self._evidence_for_quote(state, quote, owners)
                state.unresolved_contradictions.add(ids[proposal.key])
            if previous is None:
                evidence = ()
                status = RequirementStatus.UNRESOLVED
                if proposal.status == "available" and not proposal.conflicts:
                    evidence = self._evidence_for_quote(
                        state, proposal.evidence_quote or "", owners
                    )
                    if evidence:
                        status = RequirementStatus.AVAILABLE
                item = Requirement(
                    id=ids[proposal.key],
                    key=proposal.key,
                    description=proposal.description,
                    classification=proposal.classification,
                    status=status,
                    source_evidence_ids=evidence,
                    dependencies=dependencies,
                )
            else:
                evidence = previous.source_evidence_ids
                status = previous.status
                if status is not RequirementStatus.DECLINED:
                    if proposal.conflicts:
                        status = RequirementStatus.UNRESOLVED
                    elif proposal.status == "available":
                        evidence = self._evidence_for_quote(
                            state, proposal.evidence_quote or "", owners
                        )
                        status = (
                            RequirementStatus.AVAILABLE
                            if evidence and previous.id not in state.unresolved_contradictions
                            else RequirementStatus.UNRESOLVED
                        )
                    elif status is not RequirementStatus.ASSUMED:
                        status = RequirementStatus.UNRESOLVED
                    if status is RequirementStatus.UNRESOLVED:
                        evidence = ()
                        state.answers = [
                            answer.model_copy(
                                update={
                                    "status": AnswerStatus.CONTRADICTORY
                                    if proposal.conflicts
                                    else AnswerStatus.AMBIGUOUS,
                                    "reason": "Reassessment did not establish this requirement.",
                                }
                            )
                            if answer.requirement_id == previous.id
                            and answer.status is AnswerStatus.VALID
                            and (
                                proposal.conflicts
                                or previous.id not in state.unresolved_contradictions
                            )
                            else answer
                            for answer in state.answers
                        ]
                merged_dependencies = tuple(dict.fromkeys((*previous.dependencies, *dependencies)))
                changed = (
                    previous.description != proposal.description
                    or previous.status is not status
                    or previous.dependencies != merged_dependencies
                )
                item = Requirement.model_validate(
                    {
                        **previous.model_dump(),
                        "description": proposal.description,
                        "status": status,
                        "lifecycle": (
                            RequirementLifecycle.ACTIVE
                            if status is RequirementStatus.UNRESOLVED
                            else previous.lifecycle
                        ),
                        "source_evidence_ids": evidence,
                        "dependencies": merged_dependencies,
                        "updated_at": datetime.now(UTC) if changed else previous.updated_at,
                    }
                )
                if changed:
                    state.lineage.append(
                        RequirementLineage(
                            operation="update", parent_ids=(item.id,), successor_ids=(item.id,)
                        )
                    )
            existing[proposal.key] = item
        self._apply_lineage(state, existing, prior_keys, response)
        state.requirements = list(existing.values())
        proposals = {proposal.key: proposal for proposal in state.proposals}
        proposals.update({proposal.key: proposal for proposal in response.requirements})
        state.proposals = list(proposals.values())

    @staticmethod
    def _apply_lineage(
        state: AssessmentState,
        requirements: dict[str, Requirement],
        prior_keys: set[str],
        response: DiscoveryResponse,
    ) -> None:
        severity = {
            RequirementClassification.OPTIONAL: 0,
            RequirementClassification.MINIMUM: 1,
            RequirementClassification.MANDATORY: 2,
        }
        used_parents: set[str] = set()
        used_successors: set[str] = set()
        replacements: dict[UUID, tuple[UUID, ...]] = {}
        for change in response.lineage:
            parents = set(change.parent_keys)
            successors = set(change.successor_keys)
            if (
                not parents.issubset(prior_keys)
                or not successors.issubset(requirements)
                or successors & prior_keys
                or parents & used_parents
                or successors & used_successors
            ):
                raise ModelResponseError("ambiguous or unknown requirement lineage")
            parent_items = [requirements[key] for key in change.parent_keys]
            successor_items = [requirements[key] for key in change.successor_keys]
            if any(
                item.lifecycle not in {RequirementLifecycle.ACTIVE, RequirementLifecycle.SATISFIED}
                for item in parent_items
            ):
                raise ModelResponseError("lineage parent is inactive")
            if change.operation == "retire":
                parent = parent_items[0]
                if parent.status is not RequirementStatus.AVAILABLE or any(
                    parent.id in item.dependencies
                    for item in requirements.values()
                    if item.lifecycle
                    in {RequirementLifecycle.ACTIVE, RequirementLifecycle.SATISFIED}
                ):
                    raise ModelResponseError(
                        "an unresolved or referenced requirement cannot be retired"
                    )
            elif any(item.status is RequirementStatus.DECLINED for item in parent_items):
                raise ModelResponseError("lineage cannot replace a declined requirement")
            elif any(
                severity[successor.classification] < severity[parent.classification]
                for successor in successor_items
                for parent in parent_items
            ):
                raise ModelResponseError("lineage cannot weaken requirement classification")
            parent_ids = tuple(item.id for item in parent_items)
            successor_ids = tuple(item.id for item in successor_items)
            contradictory = bool(state.unresolved_contradictions.intersection(parent_ids))
            if contradictory and not successor_ids:
                raise ModelResponseError("a contradictory requirement cannot be retired")
            if contradictory:
                state.unresolved_contradictions.difference_update(parent_ids)
            for item in parent_items:
                lifecycle = (
                    RequirementLifecycle.RETIRED
                    if change.operation == "retire"
                    else RequirementLifecycle.SUPERSEDED
                )
                requirements[item.key] = transition_requirement(
                    TransitionRequirementRequest(requirement=item, lifecycle=lifecycle)
                )
                replacements[item.id] = successor_ids
            for item in successor_items:
                updates: dict[str, object] = {
                    "parent_ids": tuple(dict.fromkeys((*item.parent_ids, *parent_ids)))
                }
                if contradictory:
                    state.unresolved_contradictions.add(item.id)
                    updates.update(
                        status=RequirementStatus.UNRESOLVED,
                        lifecycle=RequirementLifecycle.ACTIVE,
                        source_evidence_ids=(),
                    )
                requirements[item.key] = item.model_copy(update=updates)
            state.lineage.append(
                RequirementLineage(
                    operation=change.operation, parent_ids=parent_ids, successor_ids=successor_ids
                )
            )
            used_parents.update(parents)
            used_successors.update(successors)
        if replacements:
            for key, item in tuple(requirements.items()):
                if item.lifecycle in {
                    RequirementLifecycle.SUPERSEDED,
                    RequirementLifecycle.RETIRED,
                }:
                    continue
                dependencies = tuple(
                    dict.fromkeys(
                        replacement
                        for dependency in item.dependencies
                        for replacement in replacements.get(dependency, (dependency,))
                    )
                )
                if dependencies != item.dependencies:
                    requirements[key] = item.model_copy(update={"dependencies": dependencies})

    async def _preview(self, state: AssessmentState) -> AssessmentResult:
        try:
            await self._discover_and_plan(state, preview_only=True)
        except SufficiencyError as exc:
            state.errors.append(
                Diagnostic(code=exc.code, message=str(exc), retryable=exc.retryable)
            )
            self._prepare_terminal(state, AssessmentStatus.FAILED)
        try:
            await self._commit_audit(state)
        except ProvenanceError:
            result = self._failed_result(
                state,
                "provenance_error",
                "Required preview provenance could not be committed. "
                "The preview was not saved; a new call starts a separate assessment.",
                retryable=False,
            )
            return result.model_copy(update={"preview_run_id": state.run_id})
        if state.result is None:
            raise SerializationError("preview has no result")
        return state.result.model_copy(update={"preview_run_id": state.run_id})

    async def _discover_and_plan(
        self, state: AssessmentState, *, preview_only: bool = False
    ) -> None:
        async def on_retry(_attempt: int) -> None:
            await self._observe(state, "model_retry", "retry", 0)

        started = time.perf_counter()
        try:
            response = await discover(
                self.model_call,
                state.task,
                self._prior(state),
                self.config,
                on_retry,
                preview_only=preview_only,
            )
            self._reconcile(state, response)
        except SufficiencyError:
            await self._observe(state, "model", "failed", time.perf_counter() - started)
            raise
        await self._observe(state, "model", "ok", time.perf_counter() - started)
        started = time.perf_counter()
        try:
            state.requirements = list(
                apply_blocking_policy(
                    BlockingPolicyRequest(
                        requirements=state.requirements,
                        assumptions=state.assumptions,
                        require_optional=self.config.require_optional,
                        allow_assumptions=self.config.allow_assumptions,
                        unresolved_contradictions=state.unresolved_contradictions,
                        limits=self.config.limits,
                    )
                )
            )
        except SufficiencyError:
            await self._observe(state, "policy", "failed", time.perf_counter() - started)
            raise
        self._update_question_lifecycle(state)
        await self._observe(state, "policy", "ok", time.perf_counter() - started)
        if not any(
            item.lifecycle in {RequirementLifecycle.ACTIVE, RequirementLifecycle.SATISFIED}
            for item in state.requirements
        ):
            state.warnings.append(
                Diagnostic(
                    code="empty_discovery",
                    message="No requirements were discovered; readiness cannot be established.",
                )
            )
            self._prepare_terminal(state, AssessmentStatus.INSUFFICIENT)
            return
        if preview_only:
            await self._plan_preview_questions(state)
            return
        blockers = [item for item in state.requirements if item.blocking]
        if not blockers:
            self._prepare_terminal(state, AssessmentStatus.SUFFICIENT)
            return
        if state.iterations >= self.config.max_iterations:
            self._prepare_terminal(state, AssessmentStatus.ITERATION_LIMIT_REACHED)
            return
        proposals = {proposal.key: proposal for proposal in state.proposals}
        pending: list[ClarificationQuestion] = []
        pending_assumptions: list[Assumption] = []
        for item in blockers:
            proposal = proposals.get(item.key)
            action = NecessityDecision.MUST_BLOCK
            if proposal is not None and item.status is not RequirementStatus.DECLINED:
                action, question, assumption = self._question_or_assumption(state, item, proposal)
                if question is not None:
                    pending.append(question)
                if assumption is not None:
                    pending_assumptions.append(assumption)
            state.decisions.append(
                Decision(
                    id=uuid5(state.assessment_id, f"necessity:{state.iterations}:{item.id}"),
                    requirement_ids=(item.id,),
                    action=action,
                    reason=proposal.reason
                    if proposal is not None
                    else "The requirement is unresolved.",
                )
            )
        pending_questions = await self._retain_questions(state, pending)
        old_assumptions = {assumption.id for assumption in state.assumptions}
        state.assumptions.extend(
            assumption for assumption in pending_assumptions if assumption.id not in old_assumptions
        )
        state.pending_question_ids = [question.id for question in pending_questions]
        state.pending_assumption_ids = [assumption.id for assumption in pending_assumptions]
        if not pending_questions and not pending_assumptions:
            self._prepare_terminal(state, AssessmentStatus.INSUFFICIENT)
            return
        state.phase = "waiting"
        self._prepare_audit(state, "pending", terminal=False)

    async def _plan_preview_questions(self, state: AssessmentState) -> None:
        proposals = {proposal.key: proposal for proposal in state.proposals}
        pending: list[ClarificationQuestion] = []
        for item in state.requirements:
            if (
                item.lifecycle is not RequirementLifecycle.ACTIVE
                or item.status is not RequirementStatus.UNRESOLVED
            ):
                continue
            proposal = proposals.get(item.key)
            action = NecessityDecision.MUST_BLOCK if item.blocking else NecessityDecision.NOT_NEEDED
            if (
                proposal is not None
                and proposal.question is not None
                and proposal.necessity
                in {
                    NecessityDecision.MUST_ASK,
                    NecessityDecision.MAY_ASSUME,
                    NecessityDecision.MAY_DEFER,
                    NecessityDecision.NOT_NEEDED,
                }
            ):
                pending.append(self._make_question(state, item, proposal, proposal.question))
                action = (
                    NecessityDecision.MUST_ASK if item.blocking else NecessityDecision.MAY_DEFER
                )
            state.decisions.append(
                Decision(
                    id=uuid5(state.assessment_id, f"necessity:{state.iterations}:{item.id}"),
                    requirement_ids=(item.id,),
                    action=action,
                    reason=proposal.reason
                    if proposal is not None
                    else "The requirement is unresolved.",
                )
            )
        await self._retain_questions(state, pending)
        self._prepare_terminal(
            state,
            AssessmentStatus.INSUFFICIENT
            if any(item.blocking for item in state.requirements)
            else AssessmentStatus.SUFFICIENT,
        )

    async def _retain_questions(
        self, state: AssessmentState, pending: list[ClarificationQuestion]
    ) -> tuple[ClarificationQuestion, ...]:
        pending_questions, warnings = await deduplicate_questions(
            combine_related_questions(pending, state.assessment_id),
            self.embedding_model,
            timeout=self.config.limits.callback_timeout_seconds,
        )
        state.warnings.extend(warnings)
        if len(pending_questions) > self.config.limits.max_questions:
            raise ClarificationError("pending question limit exceeded")
        old_ids = {question.id for question in state.questions}
        state.questions.extend(
            question for question in pending_questions if question.id not in old_ids
        )
        return pending_questions

    @staticmethod
    def _update_question_lifecycle(state: AssessmentState) -> None:
        requirements = {item.id: item for item in state.requirements}
        updated: list[ClarificationQuestion] = []
        for question in state.questions:
            active = [
                requirements[requirement_id]
                for requirement_id in question.requirement_ids
                if requirement_id in requirements
                and requirements[requirement_id].lifecycle
                in {RequirementLifecycle.ACTIVE, RequirementLifecycle.SATISFIED}
            ]
            if not active or (
                question.status in {QuestionStatus.PENDING, QuestionStatus.PARTIALLY_ANSWERED}
                and not any(item.blocking for item in active)
            ):
                question = question.model_copy(update={"status": QuestionStatus.SUPERSEDED})
            updated.append(question)
        state.questions = updated
        open_ids = {
            question.id
            for question in updated
            if question.status in {QuestionStatus.PENDING, QuestionStatus.PARTIALLY_ANSWERED}
        }
        state.pending_question_ids = [
            question_id for question_id in state.pending_question_ids if question_id in open_ids
        ]

    def _question_or_assumption(
        self, state: AssessmentState, item: Requirement, proposal: RequirementProposal
    ) -> tuple[NecessityDecision, ClarificationQuestion | None, Assumption | None]:
        if proposal.necessity is NecessityDecision.MAY_ASSUME and proposal.assumption is not None:
            candidate = proposal.assumption
            assumption_id = uuid5(
                state.assessment_id,
                f"assumption:{item.id}:{json.dumps(candidate.value, sort_keys=True)}",
            )
            previous = next((a for a in state.assumptions if a.id == assumption_id), None)
            safe = (
                self.config.allow_assumptions
                and item.id not in state.unresolved_contradictions
                and candidate.risk is RiskLevel.LOW
                and candidate.reversible
                and validate_answer(
                    thaw_json(candidate.value),
                    proposal.answer_type,
                    proposal.constraints,
                    self.config.limits.max_answer_bytes,
                )
                is None
            )
            if safe and (previous is None or previous.status is AssumptionStatus.PROPOSED):
                assumption = previous or Assumption(
                    id=assumption_id,
                    requirement_id=item.id,
                    description=candidate.description,
                    value=candidate.value,
                    risk=candidate.risk,
                    reversible=candidate.reversible,
                )
                return NecessityDecision.MAY_ASSUME, None, assumption
        should_ask = proposal.necessity is NecessityDecision.MUST_ASK or (
            proposal.necessity is NecessityDecision.MAY_ASSUME and proposal.question is not None
        )
        if not should_ask or proposal.question is None:
            return NecessityDecision.MUST_BLOCK, None, None
        return (
            NecessityDecision.MUST_ASK,
            self._make_question(state, item, proposal, proposal.question),
            None,
        )

    def _make_question(
        self,
        state: AssessmentState,
        item: Requirement,
        proposal: RequirementProposal,
        text: str,
    ) -> ClarificationQuestion:
        previous_question = next(
            (
                question
                for question in reversed(state.questions)
                if item.id in question.requirement_ids
                and question.answer_slot == proposal.answer_slot
            ),
            None,
        )
        follow_up = (
            previous_question.id
            if previous_question is not None
            and previous_question.status
            in {
                QuestionStatus.INVALID,
                QuestionStatus.PARTIALLY_ANSWERED,
                QuestionStatus.ANSWERED,
            }
            else None
        )
        question_id = uuid5(
            state.assessment_id,
            f"question:{item.id}:{proposal.answer_slot}:{follow_up or 'initial'}",
        )
        if (
            follow_up is not None
            and previous_question is not None
            and len(previous_question.requirement_ids) > 1
            and text == previous_question.text
        ):
            prefix = "Please provide or clarify: "
            text = (
                f"{prefix}{item.description}"
                if len(prefix) + len(item.description) <= 2_048
                else item.description
            )
        return ClarificationQuestion(
            id=question_id,
            requirement_ids=(item.id,),
            text=text,
            reason=proposal.reason,
            expected_type=proposal.answer_type,
            constraints=proposal.constraints,
            required=item.blocking,
            answer_slot=proposal.answer_slot,
            follow_up_to=follow_up,
        )

    def _state_commitment(
        self, state: AssessmentState, *, intent: AuditIntent | None = None
    ) -> str:
        fields = {
            "schema_version",
            "scope",
            "task",
            "source_references",
            "assessment_id",
            "run_id",
            "started_at",
            "phase",
            "iterations",
            "requirements",
            "proposals",
            "questions",
            "answers",
            "unresolved_contradictions",
            "assumptions",
            "decisions",
            "lineage",
            "errors",
            "pending_question_ids",
            "pending_assumption_ids",
            "rejected_response_steps",
            "terminal_status",
        }
        payload = state.model_dump(mode="json", include=fields)
        payload["unresolved_contradictions"] = sorted(
            str(item) for item in state.unresolved_contradictions
        )
        payload["policy"] = {
            "require_optional": self.config.require_optional,
            "allow_assumptions": self.config.allow_assumptions,
        }
        evidence_ids = list(state.evidence_ids)
        decision_ids = list(state.decision_ids)
        link_ids = list(state.link_ids)
        interactions = set(state.audited_interaction_ids)
        requirement_decisions = dict(state.requirement_decision_ids)
        sequence = state.audit_sequence
        if intent is not None:
            evidence_ids = list(
                dict.fromkeys((*evidence_ids, *(item.id for item in intent.evidence)))
            )
            decision_ids = list(
                dict.fromkeys(
                    (
                        *decision_ids,
                        *(item.id for item in intent.requirement_decisions),
                        intent.decision.id,
                    )
                )
            )
            link_ids = list(dict.fromkeys((*link_ids, *(item.id for item in intent.links))))
            interactions.update(
                event.id for event in intent.events if event.event_type == "interrupt"
            )
            for decision in intent.requirement_decisions:
                requirement_id = decision.metadata.get("requirement_id")
                if not isinstance(requirement_id, str):
                    raise ProvenanceError("audit decision has no requirement identifier")
                requirement_decisions[UUID(requirement_id)] = decision.id
            sequence = max(sequence, *(event.sequence for event in intent.events))
        payload["audit_references"] = {
            "evidence_ids": [str(item) for item in evidence_ids],
            "decision_ids": [str(item) for item in decision_ids],
            "link_ids": [str(item) for item in link_ids],
            "interaction_ids": sorted(str(item) for item in interactions),
            "requirement_decisions": {
                str(key): str(value) for key, value in requirement_decisions.items()
            },
            "sequence": sequence,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hmac.new(
            self._key(state), _COMMITMENT_DOMAIN + encoded.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _audit_intent(self, state: AssessmentState, action: str, *, terminal: bool) -> AuditIntent:
        intent = self.audit.prepare(
            PrepareAuditRequest(
                scope=state.scope,
                run_id=state.run_id,
                assessment_id=state.assessment_id,
                started_at=state.started_at,
                step=state.iterations,
                action=action,
                requirements=state.requirements,
                terminal=terminal,
                source_references=state.source_references,
                questions=state.questions,
                answers=state.answers,
                decisions=state.decisions,
                previous_requirement_decisions=state.requirement_decision_ids,
                previous_aggregate_id=state.decision_ids[-1] if state.decision_ids else None,
                audited_interaction_ids=state.audited_interaction_ids,
                rejected_response_steps=state.rejected_response_steps,
                previous_sequence=state.audit_sequence,
            )
        )
        decision = intent.decision.model_copy(
            update={
                "metadata": {
                    **intent.decision.metadata,
                    "state_commitment": self._state_commitment(state, intent=intent),
                }
            }
        )
        return intent.model_copy(update={"decision": decision})

    def _prepare_audit(self, state: AssessmentState, action: str, *, terminal: bool) -> None:
        state.pending_audit = self._audit_intent(state, action, terminal=terminal)

    def _prepare_terminal(self, state: AssessmentState, status: AssessmentStatus) -> None:
        state.phase = "finished"
        state.terminal_status = status
        self._prepare_audit(state, status.value, terminal=True)

    def _validate_pending_audit(self, state: AssessmentState, intent: AuditIntent) -> None:
        if state.phase == "finished" and state.terminal_status is not None:
            action, terminal = state.terminal_status.value, True
        elif state.phase == "waiting" and state.terminal_status is None:
            action, terminal = "pending", False
        elif state.phase == "discover" and state.terminal_status is None:
            action, terminal = "answered", False
        else:
            raise ProvenanceError("saved assessment has an inconsistent audit intent")
        expected = self._audit_intent(state, action, terminal=terminal)
        if not _intent_matches(intent, expected):
            raise ProvenanceError("saved assessment audit intent does not match its state")

    async def _commit_audit(
        self, state: AssessmentState, claim: SessionClaim | None = None
    ) -> None:
        intent = state.pending_audit
        # Both callers (execute and the LangGraph audit node) check pending_audit first.
        if intent is None:  # pragma: no cover
            raise SerializationError("session has no pending audit intent")
        requirement_decisions: dict[UUID, UUID] = {}
        for decision in intent.requirement_decisions:
            requirement_id = decision.metadata.get("requirement_id")
            if not isinstance(requirement_id, str):
                raise SerializationError("audit decision has no requirement identifier")
            try:
                requirement_decisions[UUID(requirement_id)] = decision.id
            except ValueError as exc:
                raise SerializationError(
                    "audit decision has an invalid requirement identifier"
                ) from exc
        manifest = (state.audit_manifest or AuditManifest()).extend(intent)
        evidence_ids = list(dict.fromkeys((*state.evidence_ids, *(e.id for e in intent.evidence))))
        decision_ids = list(
            dict.fromkeys(
                (
                    *state.decision_ids,
                    *(decision.id for decision in intent.requirement_decisions),
                    intent.decision.id,
                )
            )
        )
        link_ids = list(dict.fromkeys((*state.link_ids, *(link.id for link in intent.links))))
        interaction_ids = state.audited_interaction_ids | {
            event.id for event in intent.events if event.event_type == "interrupt"
        }
        terminal_status = state.terminal_status
        terminal_action = terminal_status.value if terminal_status is not None else None
        started = time.perf_counter()

        async def verify_committed() -> None:
            await self.audit.verify(
                VerifyAuditRequest(
                    scope=state.scope,
                    run_id=state.run_id,
                    assessment_id=state.assessment_id,
                    evidence_ids=evidence_ids,
                    decision_ids=decision_ids,
                    link_ids=link_ids,
                    interaction_ids=interaction_ids,
                    terminal_action=terminal_action,
                    manifest=manifest,
                    started_at=state.started_at,
                    step=state.iterations,
                    state_commitment=self._state_commitment(state, intent=intent),
                )
            )

        try:
            await self._verify_restored_audit(state)
            await self._fence(state.scope, claim)
            state.warnings.extend(
                await self.audit.commit(CommitAuditRequest(intent=intent, scope=state.scope))
            )
            await verify_committed()
            await self._fence(state.scope, claim)
            await self._observe(
                state,
                "provenance",
                "ok",
                time.perf_counter() - started,
                evidence_ids=tuple(item.id for item in intent.evidence),
                decision_id=intent.decision.id,
                link_ids=tuple(item.id for item in intent.links),
            )
            if terminal_status is not None:
                await self._observe(
                    state,
                    "assessment",
                    terminal_status.value,
                    max(0.0, (datetime.now(UTC) - state.started_at).total_seconds()),
                )
            if self.telemetry_call is not None:
                await verify_committed()
        except ProvenanceError:
            await self._observe(state, "provenance", "failed", time.perf_counter() - started)
            await self._observe(
                state,
                "assessment",
                "failed",
                max(0.0, (datetime.now(UTC) - state.started_at).total_seconds()),
            )
            raise
        state.audit_manifest = manifest
        state.evidence_ids = evidence_ids
        state.decision_ids = decision_ids
        state.requirement_decision_ids.update(requirement_decisions)
        state.link_ids = link_ids
        state.audited_interaction_ids = interaction_ids
        state.audit_sequence = max(
            state.audit_sequence, *(event.sequence for event in intent.events)
        )
        state.pending_audit = None
        if terminal_status is not None:
            state.result = self._result(state, terminal_status)

    async def _verify_restored_audit(self, state: AssessmentState) -> None:
        if state.result is not None:
            references = state.result.provenance
            if (
                state.phase != "finished"
                or state.result.status != state.terminal_status
                or state.result.assessment_id != state.assessment_id
                or state.result.session_id != state.scope.session_id
                or references is None
                or references.run_id != state.run_id
                or references.evidence_ids != tuple(state.evidence_ids)
                or references.decision_ids != tuple(state.decision_ids)
                or references.link_ids != tuple(state.link_ids)
            ):
                raise ProvenanceError("saved result does not match its provenance references")
            try:
                if state.result != self._result(state, state.result.status):
                    raise ProvenanceError("saved result does not match its assessment state")
            except ValidationError as exc:
                raise ProvenanceError("saved result has an inconsistent assessment state") from exc
        elif state.phase == "finished" and state.pending_audit is None:
            raise SerializationError("finished session has no result")
        if state.pending_audit is not None:
            if state.phase == "finished" and state.terminal_status is None:
                raise SerializationError("finished session has no terminal status")
            if state.result is not None:
                raise ProvenanceError("saved result has an uncommitted audit intent")
            self._validate_pending_audit(state, state.pending_audit)
        if not state.decision_ids and state.phase == "discover" and not state.iterations:
            if state.pending_audit is None and state.audit_manifest is None:
                pristine = AssessmentState(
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
                if state != pristine:
                    raise ProvenanceError("unstarted assessment contains saved assessment data")
                await self.audit._verify_unstarted(
                    scope=state.scope, run_id=state.run_id, assessment_id=state.assessment_id
                )
                return
        if state.audit_manifest is None and state.decision_ids:
            raise ProvenanceError("saved assessment has no provenance integrity manifest")
        terminal_action = state.result.status.value if state.result is not None else None
        await self.audit.verify(
            VerifyAuditRequest(
                scope=state.scope,
                run_id=state.run_id,
                assessment_id=state.assessment_id,
                evidence_ids=state.evidence_ids,
                decision_ids=state.decision_ids,
                link_ids=state.link_ids,
                interaction_ids=state.audited_interaction_ids,
                terminal_action=terminal_action,
                manifest=state.audit_manifest or AuditManifest(),
                pending=state.pending_audit,
                started_at=state.started_at,
                step=state.iterations,
                state_commitment=(
                    self._state_commitment(state)
                    if state.pending_audit is None and state.decision_ids
                    else None
                ),
            )
        )

    async def _observe(
        self,
        state: AssessmentState,
        operation: str,
        outcome: str,
        duration: float,
        *,
        evidence_ids: tuple[UUID, ...] = (),
        decision_id: UUID | None = None,
        link_ids: tuple[UUID, ...] = (),
    ) -> None:
        if self.telemetry_call is None:
            return
        event = Observation.model_validate(
            {
                "operation": operation,
                "outcome": outcome,
                "duration_seconds": duration,
                "assessment_id": state.assessment_id,
                "run_id": state.run_id,
                "evidence_ids": evidence_ids,
                "decision_id": decision_id,
                "link_ids": link_ids,
            }
        )
        try:
            await invoke(self.telemetry_call, event, self.config.limits.callback_timeout_seconds)
        except Exception:
            if not any(warning.code == "telemetry_error" for warning in state.warnings):
                state.warnings.append(
                    Diagnostic(
                        code="telemetry_error",
                        message="An optional telemetry callback failed.",
                    )
                )

    def _payload(self, state: AssessmentState) -> ClarificationPayload:
        requirements = {item.id: item for item in state.requirements}
        questions = []
        for question in state.questions:
            if question.id not in state.pending_question_ids or question.status not in {
                QuestionStatus.PENDING,
                QuestionStatus.PARTIALLY_ANSWERED,
            }:
                continue
            if not set(question.requirement_ids).issubset(requirements):
                raise ClarificationError("question references an unknown requirement")
            requirement_ids = tuple(
                requirement_id
                for requirement_id in question.requirement_ids
                if requirements[requirement_id].blocking
            )
            if requirement_ids:
                questions.append(question.model_copy(update={"requirement_ids": requirement_ids}))
        return ClarificationPayload(
            assessment_id=state.assessment_id,
            session_id=state.scope.session_id,
            questions=tuple(questions),
            requirements=tuple(state.requirements),
            assumptions=tuple(
                assumption
                for assumption in state.assumptions
                if assumption.id in state.pending_assumption_ids
                and assumption.status is AssumptionStatus.PROPOSED
            ),
        )

    def _apply_response(self, state: AssessmentState, response: InteractionResponse) -> None:
        if response.cancelled:
            state.interaction_dispatched = False
            self._prepare_terminal(state, AssessmentStatus.CANCELLED)
            return
        payload = self._payload(state)
        questions = {question.id: question for question in payload.questions}
        assumptions = {assumption.id: assumption for assumption in payload.assumptions}
        if len({answer.question_id for answer in response.answers}) != len(response.answers):
            raise ClarificationError("duplicate question response")
        if any(answer.question_id not in questions for answer in response.answers):
            raise ClarificationError("unknown question response")
        if not set(response.assumption_approvals).issubset(assumptions):
            raise ClarificationError("unknown assumption approval")
        for answer in response.answers:
            valid_ids = set(questions[answer.question_id].requirement_ids)
            provided = set(answer.values)
            declined = set(answer.declined)
            ambiguous = set(answer.ambiguous)
            if (
                not (provided | declined | ambiguous).issubset(valid_ids)
                or provided & declined
                or declined & ambiguous
                or len(declined) != len(answer.declined)
                or len(ambiguous) != len(answer.ambiguous)
                or not set(answer.corrections).issubset(provided)
            ):
                raise ClarificationError("invalid answer slots")
        for answer in response.answers:
            self._apply_submission(state, questions[answer.question_id], answer)
        for assumption_id, approved in response.assumption_approvals.items():
            assumption = assumptions[assumption_id]
            updated = assumption.model_copy(
                update={
                    "status": AssumptionStatus.APPROVED if approved else AssumptionStatus.REJECTED
                }
            )
            state.assumptions = [
                updated if item.id == assumption_id else item for item in state.assumptions
            ]
            if approved:
                self._set_requirement(
                    state,
                    assumption.requirement_id,
                    RequirementStatus.ASSUMED,
                    evidence_id=uuid5(state.assessment_id, f"approval:{assumption.id}"),
                )
        state.iterations += 1
        state.interaction_dispatched = False
        state.phase = "discover"

    def _reject_response(self, state: AssessmentState) -> None:
        state.iterations += 1
        state.rejected_response_steps.append(state.iterations)
        state.warnings.append(
            Diagnostic(
                code="clarification_error",
                message="The submitted response was invalid; no answers were accepted.",
            )
        )
        if state.iterations >= self.config.max_iterations:
            self._prepare_terminal(state, AssessmentStatus.ITERATION_LIMIT_REACHED)

    def _apply_submission(
        self, state: AssessmentState, question: ClarificationQuestion, submission: AnswerSubmission
    ) -> None:
        outcomes: list[AnswerStatus] = []
        for requirement_id in question.requirement_ids:
            answer_id = uuid5(state.assessment_id, f"answer-record:{len(state.answers)}")
            if requirement_id in submission.declined:
                status, value, reason = AnswerStatus.DECLINED, None, None
                self._set_requirement(state, requirement_id, RequirementStatus.DECLINED)
            elif requirement_id in submission.ambiguous:
                status, value, reason = (
                    AnswerStatus.AMBIGUOUS,
                    submission.values.get(requirement_id),
                    "Answer is ambiguous.",
                )
                self._set_requirement(state, requirement_id, RequirementStatus.UNRESOLVED)
            elif requirement_id in submission.values:
                value = submission.values[requirement_id]
                wire_value = thaw_json(value)
                reason = validate_answer(
                    wire_value,
                    question.expected_type,
                    question.constraints,
                    self.config.limits.max_answer_bytes,
                )
                status = AnswerStatus.INVALID if reason else AnswerStatus.VALID
                previous = [
                    answer
                    for answer in state.answers
                    if answer.requirement_id == requirement_id
                    and answer.status is AnswerStatus.VALID
                ]
                if status is AnswerStatus.VALID and requirement_id in submission.corrections:
                    state.unresolved_contradictions.discard(requirement_id)
                    state.answers = [
                        answer.model_copy(update={"status": AnswerStatus.CONTRADICTORY})
                        if answer in previous
                        else answer
                        for answer in state.answers
                    ]
                elif status is AnswerStatus.VALID and (
                    requirement_id in state.unresolved_contradictions
                    or (
                        previous
                        and json.dumps(thaw_json(previous[-1].value), sort_keys=True)
                        != json.dumps(wire_value, sort_keys=True)
                    )
                ):
                    status, reason = (
                        AnswerStatus.CONTRADICTORY,
                        "Answer conflicts with a prior answer.",
                    )
                    state.unresolved_contradictions.add(requirement_id)
                    self._set_requirement(state, requirement_id, RequirementStatus.UNRESOLVED)
                if status is AnswerStatus.VALID:
                    evidence_id = uuid5(state.assessment_id, f"answer-evidence:{answer_id}")
                    self._set_requirement(
                        state,
                        requirement_id,
                        RequirementStatus.AVAILABLE,
                        evidence_id=evidence_id,
                        replace_evidence=requirement_id in submission.corrections,
                    )
            else:
                continue
            outcomes.append(status)
            state.answers.append(
                Answer(
                    id=answer_id,
                    question_id=question.id,
                    requirement_id=requirement_id,
                    value=value,
                    status=status,
                    reason=reason,
                )
            )
        if any(
            status in {AnswerStatus.INVALID, AnswerStatus.AMBIGUOUS, AnswerStatus.CONTRADICTORY}
            for status in outcomes
        ):
            question_status = QuestionStatus.INVALID
        elif len(outcomes) < len(question.requirement_ids):
            question_status = QuestionStatus.PARTIALLY_ANSWERED
        elif outcomes and all(status is AnswerStatus.DECLINED for status in outcomes):
            question_status = QuestionStatus.DECLINED
        else:
            question_status = QuestionStatus.ANSWERED
        state.questions = [
            item.model_copy(update={"status": question_status}) if item.id == question.id else item
            for item in state.questions
        ]

    @staticmethod
    def _set_requirement(
        state: AssessmentState,
        requirement_id: UUID,
        status: RequirementStatus,
        *,
        evidence_id: UUID | None = None,
        replace_evidence: bool = False,
    ) -> None:
        updated = []
        for item in state.requirements:
            if item.id != requirement_id:
                updated.append(item)
                continue
            evidence = item.source_evidence_ids
            if evidence_id is not None:
                evidence = (
                    (evidence_id,)
                    if replace_evidence
                    else tuple(dict.fromkeys((*evidence, evidence_id)))
                )
            updated.append(
                Requirement.model_validate(
                    {
                        **item.model_dump(),
                        "status": status,
                        "source_evidence_ids": evidence,
                        "lifecycle": (
                            RequirementLifecycle.SATISFIED
                            if status in {RequirementStatus.AVAILABLE, RequirementStatus.ASSUMED}
                            else RequirementLifecycle.ACTIVE
                        ),
                        "updated_at": datetime.now(UTC),
                    }
                )
            )
        state.requirements = updated

    def _result(self, state: AssessmentState, status: AssessmentStatus) -> AssessmentResult:
        provenance = (
            ProvenanceReferences(
                run_id=state.run_id,
                evidence_ids=tuple(state.evidence_ids),
                decision_ids=tuple(state.decision_ids),
                link_ids=tuple(state.link_ids),
            )
            if state.decision_ids
            else None
        )
        return AssessmentResult(
            assessment_id=state.assessment_id,
            session_id=state.scope.session_id,
            status=status,
            sufficient=status is AssessmentStatus.SUFFICIENT,
            require_optional=self.config.require_optional,
            allow_assumptions=self.config.allow_assumptions,
            requirements=tuple(state.requirements),
            blocking_requirements=tuple(item for item in state.requirements if item.blocking),
            questions=tuple(state.questions),
            answers=tuple(state.answers),
            unresolved_contradictions=tuple(sorted(state.unresolved_contradictions, key=str)),
            assumptions=tuple(state.assumptions),
            decisions=tuple(state.decisions),
            iteration_count=state.iterations,
            warnings=tuple(state.warnings),
            errors=tuple(state.errors),
            provenance=provenance,
            lineage=tuple(state.lineage),
            completion_reason=_COMPLETION_REASONS[status],
        )

    def _failed_result(
        self, state: AssessmentState, code: str, message: str, *, retryable: bool
    ) -> AssessmentResult:
        result = self._result(state, AssessmentStatus.FAILED)
        return result.model_copy(
            update={
                "errors": (
                    *result.errors,
                    Diagnostic(code=code, message=message, retryable=retryable),
                )
            }
        )
