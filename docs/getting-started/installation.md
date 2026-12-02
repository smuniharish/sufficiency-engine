# Installation

Sufficiency Engine requires Python 3.12 or later. Its runtime dependencies are
[AGXAI](https://agxai.readthedocs.io/), Pydantic v2, and RapidFuzz. No model
provider, agent framework, vector database, or network service is installed or
selected for you.

## From PyPI

The distribution is `sufficiency-engine` and the import is `sufficiency_engine`:

```bash
pip install "sufficiency-engine>=2,<3"
```

With [uv](https://docs.astral.sh/uv/):

```bash
uv add "sufficiency-engine>=2,<3"
```

## Versions

This documentation describes Sufficiency Engine 2.x. Version 2.0 changes the
public API and the stored session format, and it rejects 1.x sessions and
checkpoints rather than migrating them; see
[Migrating from 1.x](../project/compatibility.md#migrating-from-1x). The
`>=2,<3` constraint keeps the installer from selecting a 1.x release whose API
does not match these pages.

If you use 1.x, read the documentation for the release you run. The 1.0.2
documentation is the `docs` directory of its
[release commit](https://github.com/smuniharish/sufficiency-engine/tree/790bb1ad63256c53312a32a9e1cd627dee323694/docs),
and the [version list](../project/compatibility.md#documentation-versions)
explains which hosted version to read.

## From source

To run the examples and tests, install from a clone of the repository:

```bash
git clone https://github.com/smuniharish/sufficiency-engine.git
cd sufficiency-engine
uv sync
uv run python examples/quickstart.py
```

## Optional extras

| Extra | Adds | Use it for |
| --- | --- | --- |
| `langgraph` | `langgraph` | A checkpointed readiness subgraph at a graph's task entry; see [LangGraph](../integrations/langgraph.md) |
| `observability` | `agxai[otel]`, `opentelemetry-api` | Engine spans and metrics through your OpenTelemetry providers; see [OpenTelemetry](../integrations/opentelemetry.md) |

```bash
pip install "sufficiency-engine[langgraph]>=2,<3"
pip install "sufficiency-engine[langgraph,observability]>=2,<3"
```

To call a hosted model, install its client yourself, for example
`pip install openai`. See [OpenAI-compatible models](../examples/openai-compatible.md).

## Development groups

These groups exist only in the repository. They support the examples and tests
and are never runtime dependencies.

| Group | Contents |
| --- | --- |
| `dev` | Test, lint, and type-check tools; installed by default |
| `docs` | Zensical and mkdocstrings for this site |
| `bge` | `FlagEmbedding` for the local [BGE-M3 example](../examples/bge-m3.md) |
| `local-integration` | PostgreSQL, OTLP, and Prometheus clients for the [observability](../examples/observability.md) and [PostgreSQL recovery](../examples/postgres-recovery.md) examples |
| `live` | `openai` and `truststore` for the [OpenAI-compatible example](../examples/openai-compatible.md) and the live model tests |

## Check the installation

```bash
python -c "import sufficiency_engine; print(sufficiency_engine.SufficiencyEngine)"
```

Continue with the [Quickstart](quickstart.md).
