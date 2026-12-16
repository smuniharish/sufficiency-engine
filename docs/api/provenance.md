# Provenance and embeddings

`AGXAIAudit` records every assessment decision through AGXAI in strict mode.
Its semantic archive keeps the AGXAI evidence and decision models; implement
`SemanticArchiveABC` to keep them across restarts. `EmbeddingModelABC` is the
optional extension point for duplicate-question warnings. See
[Provenance](../architecture/provenance.md) and
[Detect semantic duplicates](../guide/how-to/semantic-duplicates.md).

```python
from sufficiency_engine import AuditConfig
from sufficiency_engine import EngineDependencies
from sufficiency_engine import AGXAIAudit, SufficiencyEngine

engine = SufficiencyEngine(
    EngineDependencies(
        model_call=model_call,
        audit=AGXAIAudit(AuditConfig(store=provenance_store, archive=semantic_archive)),
    )
)
```

::: sufficiency_engine.provenance.AGXAIAudit

::: sufficiency_engine.provenance.AuditConfig

::: sufficiency_engine.provenance.PrepareAuditRequest

::: sufficiency_engine.provenance.CommitAuditRequest

::: sufficiency_engine.provenance.VerifyAuditRequest

::: sufficiency_engine.provenance.AuditIntent

::: sufficiency_engine.provenance.AuditManifest

::: sufficiency_engine.provenance.SemanticArchiveABC

::: sufficiency_engine.provenance.InMemorySemanticArchive

::: sufficiency_engine.embedding.EmbeddingModelABC

`AuditConfig` is frozen and validates `model_copy(update=...)` changes. The
`AGXAIAudit` constructor revalidates injected config instances before
registering the configured stores and observers.