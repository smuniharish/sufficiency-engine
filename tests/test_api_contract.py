import inspect
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

import sufficiency_engine
from sufficiency_engine import (
    AcquireSessionRequest,
    AGXAIAudit,
    AssessmentRequest,
    AuditConfig,
    CommitAuditRequest,
    DeletePreviewAuditRequest,
    DeleteSessionRequest,
    DeleteStoredSessionRequest,
    EngineDependencies,
    InMemoryPersistence,
    InMemorySemanticArchive,
    PrepareAuditRequest,
    ReleaseSessionRequest,
    RenewSessionRequest,
    SaveSessionRequest,
    SufficiencyEngine,
    VerifyAuditRequest,
)
from sufficiency_engine.exceptions import ConfigurationError
from sufficiency_engine.integrations.langgraph import AssessmentGraphConfig, build_assessment_graph
from sufficiency_engine.integrations.opentelemetry import (
    OpenTelemetryObserver,
    OpenTelemetryObserverConfig,
)
from sufficiency_engine.policy import (
    BlockingPolicyRequest,
    TransitionRequirementRequest,
    apply_blocking_policy,
    transition_requirement,
)


@pytest.mark.parametrize(
    "contract",
    [
        AcquireSessionRequest,
        AssessmentGraphConfig,
        AssessmentRequest,
        CommitAuditRequest,
        DeletePreviewAuditRequest,
        DeleteSessionRequest,
        DeleteStoredSessionRequest,
        EngineDependencies,
        OpenTelemetryObserverConfig,
        PrepareAuditRequest,
        ReleaseSessionRequest,
        RenewSessionRequest,
        SaveSessionRequest,
        VerifyAuditRequest,
        BlockingPolicyRequest,
        TransitionRequirementRequest,
    ],
)
def test_required_request_fields_and_unknown_fields_are_rejected(contract):
    with pytest.raises(ValidationError) as missing:
        contract.model_validate({})
    assert any(error["type"] == "missing" for error in missing.value.errors())
    with pytest.raises(ValidationError) as extra:
        contract.model_validate({"unknown": None})
    assert any(error["type"] == "extra_forbidden" for error in extra.value.errors())


def test_runtime_dependencies_do_not_accept_extras_even_when_optional():
    with pytest.raises(ValidationError, match="extra_forbidden"):
        AuditConfig.model_validate({"unknown": None})
    dependencies = EngineDependencies(model_call=lambda _: {})
    assert (
        SufficiencyEngine(dependencies).persistence
        is not SufficiencyEngine(dependencies).persistence
    )


@pytest.mark.parametrize(
    "operation",
    [SufficiencyEngine, AGXAIAudit, build_assessment_graph, OpenTelemetryObserver],
)
def test_runtime_construction_requires_a_typed_object(operation):
    with pytest.raises(ConfigurationError):
        operation({})


async def test_deletion_rejects_untyped_inputs_before_accessing_stores():
    engine = SufficiencyEngine(EngineDependencies(model_call=lambda _: {}))
    invalid_session: Any = "session"
    invalid_preview: Any = {"session_id": "session", "run_id": uuid4()}
    with pytest.raises(ConfigurationError, match="DeleteSessionRequest"):
        await engine.delete_session(invalid_session)
    with pytest.raises(ConfigurationError, match="DeletePreviewAuditRequest"):
        await engine.delete_preview_audit(invalid_preview)


async def test_execute_revalidates_runtime_scope_before_discovery():
    engine = SufficiencyEngine(
        EngineDependencies(model_call=lambda _: pytest.fail("must reject scope before discovery"))
    )
    engine.application_id = "not an opaque id"
    with pytest.raises(ConfigurationError, match="session ID must be an opaque identifier"):
        await engine.execute(AssessmentRequest(task="Deploy", session_id="valid-session"))


@pytest.mark.parametrize("session_id", ["", "opaque id", "x" * 129, b"not-text"])
def test_deletion_requires_opaque_session_identifiers(session_id):
    with pytest.raises(ValidationError, match="session_id"):
        DeleteSessionRequest(session_id=session_id)
    with pytest.raises(ValidationError, match="session_id"):
        DeletePreviewAuditRequest(session_id=session_id, run_id=uuid4())


def test_public_operations_take_one_input_and_exports_resolve():
    operations = (
        SufficiencyEngine,
        SufficiencyEngine.execute,
        SufficiencyEngine.delete_session,
        SufficiencyEngine.delete_preview_audit,
        build_assessment_graph,
        OpenTelemetryObserver,
        InMemoryPersistence.acquire,
        InMemoryPersistence.renew,
        InMemoryPersistence.release,
        InMemoryPersistence.save,
        InMemoryPersistence.load,
        InMemoryPersistence.delete,
        InMemorySemanticArchive.get,
        InMemorySemanticArchive.list_run,
        AGXAIAudit,
        AGXAIAudit.prepare,
        AGXAIAudit.commit,
        AGXAIAudit.verify,
        apply_blocking_policy,
        transition_requirement,
    )
    for operation in operations:
        parameters = inspect.signature(operation).parameters
        assert len(parameters.keys() - {"self"}) == 1, operation
    assert all(getattr(sufficiency_engine, name) is not None for name in sufficiency_engine.__all__)
