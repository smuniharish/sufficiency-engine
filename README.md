<p align="center">
  <img src="https://raw.githubusercontent.com/smuniharish/sufficiency-engine/main/docs/assets/logo.svg" alt="Sufficiency Engine logo" width="96">
</p>

<h1 align="center">Sufficiency Engine</h1>

<p align="center">
  <a href="https://github.com/smuniharish/sufficiency-engine/actions/workflows/ci.yml"><img src="https://github.com/smuniharish/sufficiency-engine/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://sufficiency-engine.readthedocs.io/"><img src="https://readthedocs.org/projects/sufficiency-engine/badge/?version=stable" alt="Documentation"></a>
  <a href="https://pypi.org/project/sufficiency-engine/"><img src="https://img.shields.io/pypi/v/sufficiency-engine.svg" alt="PyPI"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/sufficiency-engine"><img src="https://img.shields.io/pepy/dt/sufficiency-engine.svg" alt="Downloads"></a>
  <a href="https://pypi.org/project/sufficiency-engine/"><img src="https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg" alt="Python 3.12 | 3.13 | 3.14 | 3.15"></a>
  <img src="https://img.shields.io/badge/coverage-100%25-brightgreen.svg" alt="Coverage 100%">
  <img src="https://img.shields.io/badge/typing-typed-blue.svg" alt="Typed">
  <a href="https://github.com/smuniharish/sufficiency-engine/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License: Apache 2.0"></a>
</p>

**Decide whether a task has enough information to proceed, before your agent starts work.**

Sufficiency Engine finds the requirements a task depends on, asks only the
questions that matter, and records every readiness decision with
[AGXAI](https://agxai.readthedocs.io/) provenance. It works with any model
through one callback, and with LangGraph or any other framework.

<p align="center">
  <img src="https://raw.githubusercontent.com/smuniharish/sufficiency-engine/main/docs/assets/diagrams/architecture-overview.png" alt="Sufficiency Engine architecture" width="720">
</p>

## Why Sufficiency Engine

A user asks an agent to deploy a service but names no platform. Today the usual
outcomes fall short:

- **The agent guesses.** It picks a platform, and the mistake surfaces only
  after the work is done.
- **The agent asks too much.** A string of loosely related questions, some
  already answered in the task, wears the user down.
- **The model decides alone.** Whether a task is ready rests on a model's
  judgment, with no rule an engineer can test.
- **Nobody can say why.** When a task proceeds on missing information, there
  is no record of what was known and what was decided.

How Sufficiency Engine addresses each one:

| Problem | What Sufficiency Engine does |
| --- | --- |
| Agents guess | Blocks the task until every required piece of information is supplied, answered, or covered by an approved assumption |
| Too many questions | Asks only for blocking information, combines and deduplicates questions, and never repeats a declined one |
| The model decides alone | The model proposes requirements; deterministic Python policy decides what blocks |
| No record of why | Records the evidence and every readiness decision through AGXAI; a failed audit is a failed assessment |

Sufficiency Engine decides readiness only. Your application keeps the model,
the conversation, the workflow, and the task itself.

## Highlights

- **Evidence, not guesses.** A requirement counts as available only when the
  model quotes the task or an accepted answer for it. Unsupported quotes are
  rejected.
- **Only the questions that matter.** Zero questions is a valid outcome.
  Answers are validated against typed constraints, and an invalid answer gets
  a targeted follow-up.
- **Audited with AGXAI.** Every terminal outcome records evidence, decisions,
  and their links, without the raw task or answer text.
- **Recoverable by design.** Session claims, revisions, and fencing protect
  concurrent use. An interrupted interaction or audit resumes without
  rediscovery or replayed side effects.
- **Provider- and framework-neutral.** Any model, sync or async, through one
  callback. LangGraph and OpenTelemetry are optional extras; storage and
  embeddings plug in through abstract base classes.
- **Bounded and typed.** Input sizes, requirement counts, dependency edges,
  questions, and iterations are limited by default. The package ships type
  hints and is tested on Python 3.12 to 3.15.

## Installation

```bash
pip install "sufficiency-engine>=2,<3"                 # core
pip install "sufficiency-engine[langgraph]>=2,<3"      # with the LangGraph integration
```

Or with [uv](https://docs.astral.sh/uv/): `uv add "sufficiency-engine>=2,<3"`. The core
depends only on AGXAI, Pydantic, and RapidFuzz; it does not install a model
provider.

The examples below use the typed configuration and requests in the development
checkout. For the API shipped on PyPI, use the hosted
[`stable` documentation](https://sufficiency-engine.readthedocs.io/en/stable/).
See [Compatibility](docs/project/compatibility.md) for migration instructions.
The 1.0.2 documentation is hosted as
[`v1.0.2`](https://sufficiency-engine.readthedocs.io/en/v1.0.2/).

Optional extras:

| Extra | Adds |
| --- | --- |
| `langgraph` | `build_assessment_graph`, a task-entry node with interrupts and checkpointed resumes |
| `observability` | `OpenTelemetryObserver` and AGXAI's OpenTelemetry support |

To call a hosted model, install its client yourself, for example `pip install openai`; see
[OpenAI-compatible models](https://sufficiency-engine.readthedocs.io/en/stable/examples/openai-compatible/).

## Quickstart

A deployment task names no platform. The engine asks one question, reassesses
with the answer, and returns an audited result. The model callback is
deterministic so the example runs offline; in your application it calls your
own model:

```python
import asyncio
import json

from sufficiency_engine import (
    AnswerSubmission,
    AssessmentRequest,
    EngineDependencies,
    InteractionResponse,
    SufficiencyEngine,
)


async def model_call(messages):
    # Replace with your own model, e.g. `return await chat_model.ainvoke(messages)`.
    prior = json.loads(messages[-1]["content"])["prior"]
    answered = bool(prior and prior[0]["answers"] == ["Linux"])
    return {
        "requirements": [
            {
                "key": "platform",
                "description": "Deployment platform",
                "classification": "mandatory",
                "status": "available" if answered else "unresolved",
                "evidence_quote": "Linux" if answered else None,
                "necessity": "must_ask",
                "reason": "The deployment steps depend on the platform.",
                "question": "Which platform should the service be deployed on?",
                "answer_type": "string",
            }
        ]
    }


async def ask_user(payload):
    question = payload.questions[0]
    print("Question:", question.text)
    return InteractionResponse(
        answers=(
            AnswerSubmission(
                question_id=question.id,
                values={question.requirement_ids[0]: "Linux"},
            ),
        )
    )


async def main():
    engine = SufficiencyEngine(EngineDependencies(model_call=model_call, interrupt_call=ask_user))
    result = await engine.execute(AssessmentRequest(task="Deploy the billing service."))
    print("Status:", result.status.value)
    print("Sufficient:", result.sufficient)
    print("Clarification rounds:", result.iteration_count)
    for requirement in result.requirements:
        print(f"  {requirement.key}: {requirement.status.value}, blocking={requirement.blocking}")
    print("Audited decisions:", len(result.provenance.decision_ids))


if __name__ == "__main__":
    asyncio.run(main())
```

Output:

```text
Question: Which platform should the service be deployed on?
Status: sufficient
Sufficient: True
Clarification rounds: 1
  platform: available, blocking=False
Audited decisions: 6
```

Run it with `uv run python examples/quickstart.py`. The
[quickstart guide](https://sufficiency-engine.readthedocs.io/en/stable/getting-started/quickstart/) explains each step.

### LangGraph

Add readiness as the entry node of your graph. Questions become LangGraph
interrupts, and answers resume from the checkpoint:

```python
from sufficiency_engine.integrations.langgraph import AssessmentGraphConfig, build_assessment_graph

builder.add_node("readiness", build_assessment_graph(AssessmentGraphConfig(engine=engine)))
```

See the [LangGraph integration](https://sufficiency-engine.readthedocs.io/en/stable/integrations/langgraph/).

### Your own storage

Sessions and AGXAI records are kept in memory by default. For recovery across
processes, implement `PersistenceABC` and `SemanticArchiveABC` for your
database, and check them with the extension skill's contract checker. See
[Use durable storage](https://sufficiency-engine.readthedocs.io/en/stable/guide/how-to/durable-storage/).

## Benchmarks

Historical 1.x library overhead with a deterministic local model and in-memory
AGXAI; model and network time are excluded. These figures do not certify 2.0:

| Scenario | p50 ms | p95 ms |
| --- | ---: | ---: |
| Audited assessment of a complete task | 16.77 | 21.52 |
| Readiness policy, 256 requirements and 2,012 dependency edges | 10.58 | 15.77 |
| Lexical deduplication of 64 questions | 37.88 | 50.05 |

Measured on one machine; see [Benchmarks](https://sufficiency-engine.readthedocs.io/en/stable/benchmarks/) for the method,
duplicate-detection quality, and how to reproduce.

## Downloads

<p>
  <a href="https://clickpy.clickhouse.com/dashboard/sufficiency-engine"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520sum%2528count%2529%2520v%2520FROM%2520pypi.pypi_downloads_per_day%2520WHERE%2520project%253D%2527sufficiency-engine%2527%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=downloads&color=blue&cacheSeconds=3600" alt="Total downloads"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/sufficiency-engine"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520sum%2528count%2529%2520v%2520FROM%2520pypi.pypi_downloads_per_day%2520WHERE%2520project%253D%2527sufficiency-engine%2527%2520AND%2520date%2520%253E%253D%2520toStartOfWeek%2528today%2528%2529%252C%25201%2529%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=this%20week&color=blue&cacheSeconds=3600" alt="Downloads this week"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/sufficiency-engine"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520sum%2528count%2529%2520v%2520FROM%2520pypi.pypi_downloads_per_day%2520WHERE%2520project%253D%2527sufficiency-engine%2527%2520AND%2520date%2520%253E%253D%2520toStartOfMonth%2528today%2528%2529%2529%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=this%20month&color=blue&cacheSeconds=3600" alt="Downloads this month"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/sufficiency-engine"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520sum%2528count%2529%2520v%2520FROM%2520pypi.pypi_downloads_per_day%2520WHERE%2520project%253D%2527sufficiency-engine%2527%2520AND%2520date%2520%253E%253D%2520toStartOfYear%2528today%2528%2529%2529%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=this%20year&color=blue&cacheSeconds=3600" alt="Downloads this year"></a>
</p>
<p>
  <a href="https://clickpy.clickhouse.com/dashboard/sufficiency-engine"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat%2528groupArray%2528concat%2528toString%2528y%2529%252C%2520%2527%253A%2520%2527%252C%2520toString%2528c%2529%2529%2529%252C%2520%2527%2520%257C%2520%2527%2529%2520v%2520FROM%2520%2528SELECT%2520toYear%2528date%2529%2520y%252C%2520sum%2528count%2529%2520c%2520FROM%2520pypi.pypi_downloads_per_day%2520WHERE%2520project%253D%2527sufficiency-engine%2527%2520GROUP%2520BY%2520y%2520ORDER%2520BY%2520y%2529%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=by%20year&color=blue&cacheSeconds=3600" alt="Downloads by year"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/sufficiency-engine"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2520arrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2520%2527%2520%2527%252C%2520toString%2528c%2529%2529%2529%252C%2520%2527%2520%257C%2520%2527%2529%2520v%2520FROM%2520%2528SELECT%2520country_code%252C%2520sum%2528count%2529%2520c%2520FROM%2520pypi.pypi_downloads_per_day_by_version_by_country%2520WHERE%2520project%253D%2527sufficiency-engine%2527%2520GROUP%2520BY%2520country_code%2520ORDER%2520BY%2520c%2520DESC%2520LIMIT%25205%2529%2520FORMAT%2520JSON&query=%24.data%5B0%5D.v&label=top%20countries&color=blue&cacheSeconds=3600" alt="Top download countries"></a>
</p>

The counts are fetched live from the
[ClickHouse public PyPI dataset](https://clickpy.clickhouse.com/dashboard/sufficiency-engine)
each time the badges load. The dataset refreshes daily and badge images are
cached for up to an hour. Weeks start on Monday (UTC). Daily, monthly, version,
and country charts are on the
[ClickPy dashboard](https://clickpy.clickhouse.com/dashboard/sufficiency-engine).

## Examples

Complete programs in [`examples/`](https://github.com/smuniharish/sufficiency-engine/tree/main/examples):

- [Quickstart](https://sufficiency-engine.readthedocs.io/en/stable/examples/quickstart/)
- [Standalone](https://sufficiency-engine.readthedocs.io/en/stable/examples/standalone/)
- [Supervisor and workers](https://sufficiency-engine.readthedocs.io/en/stable/examples/supervisor-worker/)
- [Observability](https://sufficiency-engine.readthedocs.io/en/stable/examples/observability/)
- [BGE-M3 duplicates](https://sufficiency-engine.readthedocs.io/en/stable/examples/bge-m3/)
- [PostgreSQL recovery](https://sufficiency-engine.readthedocs.io/en/stable/examples/postgres-recovery/)
- [OpenAI-compatible models](https://sufficiency-engine.readthedocs.io/en/stable/examples/openai-compatible/)

## Documentation

- [Getting started](https://sufficiency-engine.readthedocs.io/en/stable/getting-started/)
- [User guide](https://sufficiency-engine.readthedocs.io/en/stable/guide/)
- [Integrations](https://sufficiency-engine.readthedocs.io/en/stable/integrations/)
- [Architecture](https://sufficiency-engine.readthedocs.io/en/stable/architecture/)
- [Security](https://sufficiency-engine.readthedocs.io/en/stable/security/)
- [API reference](https://sufficiency-engine.readthedocs.io/en/stable/api/)

Two [Agent Skills](https://sufficiency-engine.readthedocs.io/en/stable/agent-skills/) teach coding agents such as
Claude Code, Codex, Cursor, and GitHub Copilot to use Sufficiency Engine
correctly. `sufficiency-engine` adds readiness checks to your application,
and `sufficiency-engine-extend` implements durable storage and embedding
models:

```bash
npx skills add smuniharish/sufficiency-engine
```

Sufficiency Engine is stable and follows semantic versioning: only a major
release changes the public API incompatibly, and stored sessions are versioned. See [Compatibility](https://sufficiency-engine.readthedocs.io/en/stable/project/compatibility/)
and the [changelog](https://github.com/smuniharish/sufficiency-engine/blob/main/CHANGELOG.md).

> [!WARNING]
> Readiness is not a safety guarantee. A model can miss or misclassify
> requirements, and the engine sees only the supplied task and answers. Your
> application remains responsible for authorization, task execution, and
> independent safety checks.

## Contributing

Contributions are welcome. See
[CONTRIBUTING.md](https://github.com/smuniharish/sufficiency-engine/blob/main/CONTRIBUTING.md) for the development setup
and checks, and [SECURITY.md](https://github.com/smuniharish/sufficiency-engine/blob/main/SECURITY.md) to report a
vulnerability.

## License

Apache License 2.0. See [LICENSE](https://github.com/smuniharish/sufficiency-engine/blob/main/LICENSE).