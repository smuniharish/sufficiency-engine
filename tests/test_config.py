from importlib import import_module

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from pydantic import ValidationError

from sufficiency_engine import (
    AGXAIAudit,
    AuditConfig,
    EngineConfig,
    EngineDependencies,
    Limits,
    SufficiencyEngine,
)
from sufficiency_engine.integrations.langgraph import AssessmentGraphConfig, build_assessment_graph
from sufficiency_engine.integrations.opentelemetry import (
    OpenTelemetryObserver,
    OpenTelemetryObserverConfig,
)


def model_call(_messages):
    return {}


@pytest.fixture
def configs():
    engine = SufficiencyEngine(EngineDependencies(model_call=model_call))
    tracer = TracerProvider()
    meter = MeterProvider()
    return (
        (
            EngineDependencies(model_call=model_call),
            {"application_id": "new-app"},
            "application_id",
        ),
        (AuditConfig(), {"operation_timeout": 2.0}, "operation_timeout"),
        (
            AssessmentGraphConfig(engine=engine),
            {"checkpointer": InMemorySaver()},
            "checkpointer",
        ),
        (
            OpenTelemetryObserverConfig(tracer_provider=tracer, meter_provider=meter),
            {"tracer_provider": TracerProvider()},
            "tracer_provider",
        ),
        (EngineConfig(), {"max_iterations": 8}, "max_iterations"),
        (Limits(), {"max_requirements": 32}, "max_requirements"),
    )


@pytest.mark.parametrize(
    ("config_type", "create", "updates"),
    [
        (
            EngineDependencies,
            lambda: EngineDependencies(model_call=model_call),
            ({"integrity_key": b"x"}, {"application_id": "invalid id"}),
        ),
        (AuditConfig, AuditConfig, ({"operation_timeout": 0},)),
        (
            AssessmentGraphConfig,
            lambda: AssessmentGraphConfig(
                engine=SufficiencyEngine(EngineDependencies(model_call=model_call))
            ),
            ({"engine": object()},),
        ),
        (
            OpenTelemetryObserverConfig,
            lambda: OpenTelemetryObserverConfig(
                tracer_provider=TracerProvider(), meter_provider=MeterProvider()
            ),
            ({"meter_provider": object()},),
        ),
        (EngineConfig, EngineConfig, ({"max_iterations": 101},)),
        (Limits, Limits, ({"max_input_bytes": 0},)),
    ],
)
def test_configuration_copy_updates_revalidate_without_mutating_original(
    config_type, create, updates
):
    original = create()
    for update in updates:
        before = original.model_dump()
        with pytest.raises(ValidationError):
            original.model_copy(update=update)
        assert original.model_dump() == before
    assert isinstance(original, config_type)


def test_integrity_key_copy_regression_uses_the_declared_minimum():
    dependencies = EngineDependencies(model_call=model_call)
    with pytest.raises(ValidationError, match="at least 32 bytes"):
        dependencies.model_copy(update={"integrity_key": b"x"})
    assert dependencies.integrity_key is None
    assert dependencies.model_copy(update={"integrity_key": b"x" * 32}).integrity_key == b"x" * 32


def test_nested_engine_configuration_updates_are_validated_and_immutable():
    limits_input = {"max_input_bytes": 128}
    config = EngineConfig(limits=limits_input)
    limits_input["max_input_bytes"] = 0
    assert config.limits.max_input_bytes == 128
    with pytest.raises(ValidationError):
        config.model_copy(update={"limits": {"max_input_bytes": 0}})
    updated = config.model_copy(update={"limits": {"max_input_bytes": 256}})
    assert updated.limits.max_input_bytes == 256
    assert config.limits.max_input_bytes == 128
    attribute = "max_input_bytes"
    with pytest.raises(ValidationError):
        setattr(config.limits, attribute, 1)


def test_engine_dependencies_freeze_input_sequences_without_freezing_runtime_refs():
    previous_keys = [b"p" * 32]
    model = model_call
    dependencies = EngineDependencies(
        model_call=model, integrity_key=b"k" * 32, previous_integrity_keys=previous_keys
    )
    previous_keys.append(b"q" * 32)
    assert dependencies.previous_integrity_keys == (b"p" * 32,)
    assert dependencies.model_call is model
    assert dependencies.model_copy() == dependencies


def test_valid_updates_work_for_all_configuration_models(configs):
    for config, update, field in configs:
        updated = config.model_copy(update=update)
        assert getattr(updated, field) == update[field]
        assert getattr(config, field) != update[field]
        assert config.model_copy() == config


def test_all_configuration_models_round_trip_through_validated_python_dumps(configs):
    for config, _, _ in configs:
        restored = type(config).model_validate(config.model_dump(mode="python"))
        assert restored == config


def test_configuration_serialization_revalidates_values():
    config = EngineConfig(max_iterations=7, limits=Limits(max_questions=12))
    restored = EngineConfig.model_validate_json(config.model_dump_json())
    assert restored == config
    assert restored.limits.max_questions == 12

    dependencies = EngineDependencies(model_call=model_call)
    restored_dependencies = EngineDependencies.model_validate(dependencies.model_dump())
    assert restored_dependencies.model_call is model_call
    assert restored_dependencies.config == dependencies.config


def test_constructors_revalidate_bypass_constructed_configuration():
    dependencies = EngineDependencies.model_construct(model_call=model_call, integrity_key=b"x")
    audit = AuditConfig.model_construct(operation_timeout=0)
    graph_config = AssessmentGraphConfig.model_construct(
        engine=SufficiencyEngine(EngineDependencies(model_call=model_call))
    )
    object.__setattr__(graph_config, "engine", object())
    observer_config = OpenTelemetryObserverConfig.model_construct(
        tracer_provider=TracerProvider(), meter_provider=MeterProvider()
    )
    object.__setattr__(observer_config, "meter_provider", object())

    with pytest.raises(ValidationError):
        SufficiencyEngine(dependencies)
    with pytest.raises(ValidationError):
        AGXAIAudit(audit)
    with pytest.raises(ValidationError):
        build_assessment_graph(graph_config)
    with pytest.raises(ValidationError):
        OpenTelemetryObserver(observer_config)


def test_injected_engine_dependencies_revalidate_nested_config_instances():
    invalid_config = EngineConfig.model_construct(max_iterations=101)
    dependencies = EngineDependencies.model_construct(model_call=model_call, config=invalid_config)
    with pytest.raises(ValidationError, match="max_iterations"):
        SufficiencyEngine(dependencies)


def test_graph_and_observer_constructors_accept_valid_configuration():
    engine = SufficiencyEngine(EngineDependencies(model_call=model_call))
    graph_config = AssessmentGraphConfig(engine=engine, checkpointer=InMemorySaver())
    assert build_assessment_graph(graph_config) is not None
    observer_config = OpenTelemetryObserverConfig(
        tracer_provider=TracerProvider(), meter_provider=MeterProvider()
    )
    assert isinstance(OpenTelemetryObserver(observer_config), OpenTelemetryObserver)


def test_optional_integration_modules_resolve_the_documented_configuration_symbols():
    graph_module = import_module("sufficiency_engine.integrations.langgraph")
    observer_module = import_module("sufficiency_engine.integrations.opentelemetry")
    assert graph_module.AssessmentGraphConfig is AssessmentGraphConfig
    assert graph_module.build_assessment_graph is build_assessment_graph
    assert observer_module.OpenTelemetryObserverConfig is OpenTelemetryObserverConfig
    assert observer_module.OpenTelemetryObserver is OpenTelemetryObserver
