# LangGraph

`build_assessment_graph` returns a guarded LangGraph subgraph callable that
assesses a task once, at task entry, and pauses with a LangGraph `interrupt`
when it needs answers. Your graph routes on the result.

```bash
pip install "sufficiency-engine[langgraph]>=2,<3"
```

![LangGraph task-entry subgraph](../assets/diagrams/langgraph-integration.png){ .diagram }

## Add the subgraph

Your graph state supplies `task` and optionally `session_id` and
`source_references` (UUID strings). It receives `readiness`; the internal
assessment and answer state belongs only to the trusted checkpoint.

```python
from sufficiency_engine import EngineDependencies
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import BaseModel, JsonValue

from sufficiency_engine import AssessmentResult, SufficiencyEngine
from sufficiency_engine.integrations.langgraph import AssessmentGraphConfig
from sufficiency_engine.integrations.langgraph import build_assessment_graph


class HostState(BaseModel):
    task: str
    session_id: str
    readiness: dict[str, JsonValue] | None = None


engine = SufficiencyEngine(EngineDependencies(model_call=model_call))

builder = StateGraph(HostState)
builder.add_node("readiness", build_assessment_graph(AssessmentGraphConfig(engine=engine)))
builder.add_node("work", do_work)
builder.add_edge(START, "readiness")
builder.add_conditional_edges(
    "readiness",
    lambda state: "work" if AssessmentResult.model_validate(state.readiness).sufficient else "stop",
    {"work": "work", "stop": END},
)
builder.add_edge("work", END)
graph = builder.compile(checkpointer=InMemorySaver())
```

`model_call` and `do_work` are yours. The engine's `interrupt_call` and
`command_call` are not used by the subgraph: LangGraph's `interrupt` asks the
questions, and your graph acts on the result.

## Answer the questions

The first invocation pauses. The interrupt value is a `ClarificationPayload` as
JSON. Resume the same thread with an `InteractionResponse`:

```python
config = {"configurable": {"thread_id": "task-42"}}
paused = await graph.ainvoke({"task": task, "session_id": "task-42"}, config)

payload = paused["__interrupt__"][0].value
question = payload["questions"][0]
response = {
    "answers": [{"question_id": question["id"], "values": {question["requirement_ids"][0]: answer}}]
}
finished = await graph.ainvoke(Command(resume=response), config)
```

The subgraph then reassesses with the answer, and either pauses again or writes
the final `readiness`.

## Recovery

The checkpointer is the authoritative state. The subgraph does not save a
second standalone session.

- **Process restart:** with a durable checkpointer, resume the same thread ID.
  The [PostgreSQL recovery example](../examples/postgres-recovery.md) shows this
  across two processes.
- **Upgrade with an in-flight answer:** a checkpoint between the interrupt
  and response application must contain a sealed response. If an older
  checkpoint in that step has an unsealed response, resume from the preceding
  interrupt checkpoint and resubmit the answer through the host.
- **Malformed response:** the response is rejected, one iteration is consumed,
  and the subgraph interrupts again with the same questions. When the budget
  runs out, the result is `iteration_limit_reached`. A standalone graph rejects
  an oversized `Command(resume=...)` before consuming the checkpoint; an
  embedded graph rejects it while processing the response.
- **AGXAI outage:** A standalone graph returns a `failed` readiness result with
  `provenance_error`; its audit intent stays in the trusted checkpoint. After
  the store recovers, invoke the thread again with the same `task`,
  `session_id`, and any supplied source references. An embedded graph raises
  `ProvenanceError` instead, so the parent remains retryable: retry the
  interrupted resume command, or invoke the parent with `None` after an
  initial node failure. Do not send the checkpointed assessment back as input.
  The same records are retried without rediscovery.

## What to know

- Assess each task once, at entry. Ordinary worker steps do not need
  reassessment; assess a genuinely new task explicitly.
- The host owns the checkpointer, its durability, concurrency, and deletion.
  `engine.delete_session` does not delete graph checkpoints.
- The guarded assessment node is a callable wrapper, so a parent's LangGraph
  `get_subgraphs()` may not discover it. Inspect the returned assessment
  graph's `get_graph()` instead.
- External `assessment`, `response`, or `readiness` values are rejected.
  Resume with `Command(resume=...)` only; state updates and redirects in a
  resume command are rejected by the subgraph boundary. The host must also
  protect its own graph inputs, routing, and checkpointer from tampering.
- Checkpoint restore checks the task, application/tenant scope, session, and
  explicitly supplied source references. Omitted references retain their saved
  value; an explicit empty collection must match an empty saved collection.
- Saved provenance is verified against the actual scoped AGXAI records before
  resume. A standalone `ainvoke` returns a retryable failed result without
  consuming the resume command; an embedded graph or `astream` raises
  `ProvenanceError` so the parent can retry. Repair the stores and retry.
- Use `ainvoke` or `astream` for checkpointed assessments. Synchronous `invoke`
  and `stream` reject an existing assessment because verification uses async
  stores. `get_state` and `aget_state` expose raw checkpoints for inspection;
  their readiness values have not been independently verified by those methods.
- Accepted responses are audited before reassessment. Checkpointed assessment
  state and the adapter's pending response are sealed. The response seal
  binds it to the assessment, thread, and audit step. Configure a stable
  host-held `integrity_key` for protection against modified records; without
  it the seals detect accidental corruption only. Your application must
  still authorize resumes and protect LangGraph's own resume messages,
  routing state, and checkpoint serializer.
  The AGXAI run is derived from the session scope, so do not reuse a standalone
  session ID as a graph thread for a different assessment.
- Start a new independent task in a new graph thread or otherwise establish a
  fresh task-entry checkpoint. The host supplies all relevant task information;
  the subgraph does not inspect conversation messages or tool outputs.
- Checkpoints contain the raw task and answers. Protect them like sessions.
- Discovery runs inside a graph node. If the process stops during discovery,
  LangGraph re-runs the node and the model is called again.

See the [supervisor-worker example](../examples/supervisor-worker.md) for a
complete graph.
