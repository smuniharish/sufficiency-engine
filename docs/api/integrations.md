# Integrations

Optional integrations, imported from their own modules. Install them with the
`langgraph` and `observability` extras. See [LangGraph](../integrations/langgraph.md)
and [OpenTelemetry](../integrations/opentelemetry.md).

```python
from sufficiency_engine.integrations.langgraph import AssessmentGraphConfig, build_assessment_graph
from sufficiency_engine.integrations.opentelemetry import (
    OpenTelemetryObserver,
    OpenTelemetryObserverConfig,
)
```

Both integration config models are frozen and validate updates made with
`model_copy(update=...)`. Builders and observers revalidate injected
configuration instances before accessing framework dependencies. Checkpointers
and OpenTelemetry providers remain application-owned runtime references.

## LangGraph

::: sufficiency_engine.integrations.langgraph.build_assessment_graph

::: sufficiency_engine.integrations.langgraph.AssessmentGraphConfig

::: sufficiency_engine.integrations.langgraph.AssessmentGraphInput

::: sufficiency_engine.integrations.langgraph.AssessmentGraphOutput

::: sufficiency_engine.integrations.langgraph.AssessmentGraphState

## OpenTelemetry

::: sufficiency_engine.integrations.opentelemetry.OpenTelemetryObserver

::: sufficiency_engine.integrations.opentelemetry.OpenTelemetryObserverConfig

::: sufficiency_engine.telemetry.Observation