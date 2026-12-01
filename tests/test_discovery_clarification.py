import asyncio
import json
import string
import threading
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import JsonValue

from sufficiency_engine import _callbacks
from sufficiency_engine._clarification import (
    combine_related_questions,
    deduplicate_questions,
    validate_answer,
    validate_response_size,
)
from sufficiency_engine._discovery import build_messages, discover, normalize_response
from sufficiency_engine.config import EngineConfig, Limits
from sufficiency_engine.embedding import EmbeddingModelABC
from sufficiency_engine.exceptions import (
    ClarificationError,
    ModelInvocationError,
    ModelResponseError,
    TransientModelError,
)
from sufficiency_engine.models import AnswerConstraints, AnswerType, ClarificationQuestion


def proposal(**updates):
    return {
        "key": "platform",
        "description": "Deployment platform",
        "classification": "mandatory",
        "status": "unresolved",
        "necessity": "must_ask",
        "reason": "The platform determines deployment.",
        "question": "Which platform?",
        **updates,
    }


def question(text="Which platform?", **updates):
    return ClarificationQuestion(
        requirement_ids=updates.pop("requirement_ids", (uuid4(),)),
        text=text,
        reason="Needed",
        **updates,
    )


@pytest.mark.parametrize(
    ("value", "answer_type", "constraints"),
    [
        (0, AnswerType.INTEGER, AnswerConstraints()),
        ("none", AnswerType.STRING, AnswerConstraints()),
        ("no", AnswerType.STRING, AnswerConstraints()),
        ([], AnswerType.ARRAY, AnswerConstraints()),
        (False, AnswerType.BOOLEAN, AnswerConstraints()),
        (None, AnswerType.ANY, AnswerConstraints(nullable=True)),
    ],
)
def test_falsey_answers_are_not_generically_rejected(value, answer_type, constraints):
    assert validate_answer(value, answer_type, constraints, 100) is None


@pytest.mark.parametrize(
    ("value", "answer_type", "constraints"),
    [
        (False, AnswerType.INTEGER, AnswerConstraints()),
        (None, AnswerType.ANY, AnswerConstraints()),
        ("", AnswerType.STRING, AnswerConstraints(min_length=1)),
        (4, AnswerType.INTEGER, AnswerConstraints(minimum=5)),
        (6, AnswerType.INTEGER, AnswerConstraints(maximum=5)),
        ("yes", AnswerType.STRING, AnswerConstraints(choices=("no",))),
        (True, AnswerType.ANY, AnswerConstraints(choices=(1,))),
    ],
)
def test_invalid_answers_are_rejected_by_their_specific_constraints(
    value, answer_type, constraints
):
    assert validate_answer(value, answer_type, constraints, 100) is not None


@pytest.mark.parametrize(
    ("value", "answer_type", "constraints", "reason"),
    [
        (float("nan"), AnswerType.ANY, AnswerConstraints(), "not finite JSON"),
        ({"items": {1, 2}}, AnswerType.ANY, AnswerConstraints(), "not finite JSON"),
        (5, AnswerType.ANY, AnswerConstraints(min_length=1), "length constraints do not apply"),
        ("abcd", AnswerType.STRING, AnswerConstraints(max_length=3), "longer than the maximum"),
        ([1, 2], AnswerType.ARRAY, AnswerConstraints(max_length=1), "longer than the maximum"),
        ("5", AnswerType.ANY, AnswerConstraints(minimum=1), "numeric constraints do not apply"),
        (True, AnswerType.ANY, AnswerConstraints(maximum=1), "numeric constraints do not apply"),
        ("x", AnswerType.STRING, AnswerConstraints(choices=("y", "z")), "not one of the allowed"),
    ],
)
def test_answer_validation_reports_the_specific_violated_constraint(
    value, answer_type, constraints, reason
):
    result = validate_answer(value, answer_type, constraints, 100)
    assert result is not None and reason in result


@pytest.mark.parametrize(
    ("value", "answer_type", "constraints"),
    [
        ("abc", AnswerType.STRING, AnswerConstraints(min_length=1, max_length=3)),
        ({"a": 1}, AnswerType.OBJECT, AnswerConstraints(max_length=1)),
        (5, AnswerType.INTEGER, AnswerConstraints(minimum=5)),
        (2.5, AnswerType.NUMBER, AnswerConstraints(minimum=1, maximum=2.5)),
        ({"b": 2, "a": 1}, AnswerType.OBJECT, AnswerConstraints(choices=({"a": 1, "b": 2},))),
    ],
)
def test_answers_satisfying_their_constraints_are_accepted(value, answer_type, constraints):
    assert validate_answer(value, answer_type, constraints, 100) is None


def test_answer_size_is_measured_as_utf8_json_bytes():
    assert validate_answer("é", AnswerType.STRING, AnswerConstraints(), 4) is None
    assert validate_answer("é", AnswerType.STRING, AnswerConstraints(), 3) is not None


def test_response_size_uses_compact_utf8_json_and_accepts_uuid_keys():
    question_id, requirement_id = uuid4(), uuid4()
    value = {
        "answers": [{"question_id": question_id, "values": {requirement_id: "é\n"}}],
        "cancelled": False,
    }
    json_value = {
        "answers": [{"question_id": str(question_id), "values": {str(requirement_id): "é\n"}}],
        "cancelled": False,
    }
    size = len(json.dumps(json_value, ensure_ascii=False, separators=(",", ":")).encode())
    validate_response_size(value, size)
    with pytest.raises(ClarificationError, match="response.*size"):
        validate_response_size(value, size - 1)


@pytest.mark.parametrize(
    "value",
    [
        {"answer": float("nan")},
        {"answer": {1, 2}},
        {"answer": "\ud800"},
        {1: "not a JSON key"},
    ],
)
def test_response_size_rejects_non_json_values(value):
    with pytest.raises(ClarificationError, match="response.*JSON"):
        validate_response_size(value, 1_000)


def test_response_size_rejects_cycles_and_large_collections():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ClarificationError, match="response.*JSON"):
        validate_response_size(cycle, 1_000)
    with pytest.raises(ClarificationError, match="response.*size"):
        validate_response_size([None] * 1_000, 20)


def nested(depth):
    value: list[object] = []
    for _ in range(depth - 1):
        value = [value]
    return value


def test_response_nesting_depth_is_bounded_before_recursive_validation():
    validate_response_size({"answer": nested(63)}, 10_000)
    with pytest.raises(ClarificationError, match="response.*JSON"):
        validate_response_size({"answer": nested(64)}, 10_000)
    with pytest.raises(ModelResponseError, match="not valid discovery JSON"):
        validate_response_size({"answer": nested(64)}, 10_000, model_response=True)


@pytest.mark.parametrize("depth", [65, 100_000])
@pytest.mark.parametrize("as_text", [False, True])
def test_deeply_nested_model_response_is_a_response_error(depth, as_text):
    if as_text:
        value = '{"requirements":[],"extra":' + "[" * depth + "]" * depth + "}"
    else:
        value = {"requirements": [], "extra": nested(depth)}
    with pytest.raises(ModelResponseError, match="not valid discovery JSON"):
        normalize_response(value, EngineConfig())


def test_response_normalization_and_untrusted_schema():
    response = {"requirements": [proposal()]}
    assert (
        normalize_response(json.dumps(response), EngineConfig()).requirements[0].key == "platform"
    )

    class Message:
        content = json.dumps(response)

    assert normalize_response(Message(), EngineConfig()).requirements
    for invalid in (
        "not json",
        {"requirements": [proposal(status="available")]},
        {"requirements": [proposal(), proposal()]},
        {"requirements": [proposal(necessity="must_ask", question=None)]},
        {"requirements": [proposal(blocking=False)]},
        [],
    ):
        with pytest.raises(ModelResponseError):
            normalize_response(invalid, EngineConfig())


@pytest.mark.parametrize("as_text", [False, True])
def test_model_response_rejects_lone_unicode_surrogates(as_text):
    response = {"requirements": [proposal(description="\ud800")]}
    supplied = json.dumps(response) if as_text else response
    with pytest.raises(ModelResponseError, match="valid discovery JSON"):
        normalize_response(supplied, EngineConfig())


def lineage(operation, parents, successors=()):
    return {"operation": operation, "parent_keys": parents, "successor_keys": successors}


@pytest.mark.parametrize(
    "response",
    [
        {"requirements": [proposal(conflicts=["Linux"])]},
        {"requirements": [proposal(conflicts=["Linux", "Linux"])]},
        {"requirements": [proposal(conflicts=["Linux", " "])]},
        {"requirements": [proposal(necessity="may_assume", assumption=None)]},
        {"requirements": [proposal()], "lineage": [lineage("split", ["a", "a"], ["b", "c"])]},
        {"requirements": [proposal()], "lineage": [lineage("supersede", ["a"], ["a"])]},
        {"requirements": [proposal()], "lineage": [lineage("split", ["a"], ["b"])]},
        {"requirements": [proposal()], "lineage": [lineage("merge", ["a"], ["b"])]},
        {"requirements": [proposal()], "lineage": [lineage("supersede", ["a"], ["b", "c"])]},
        {"requirements": [proposal()], "lineage": [lineage("retire", ["a"], ["b"])]},
    ],
)
def test_structurally_inconsistent_proposals_are_rejected(response):
    with pytest.raises(ModelResponseError, match="not valid discovery JSON"):
        normalize_response(response, EngineConfig())


@pytest.mark.parametrize(
    ("response", "limits", "message"),
    [
        (
            json.dumps({"requirements": [proposal()]}),
            Limits(max_input_bytes=8),
            "configured size limit",
        ),
        ({"requirements": [proposal()]}, Limits(max_input_bytes=8), "configured size limit"),
        (
            {"requirements": [proposal(), proposal(key="region")]},
            Limits(max_requirements=1),
            "requirement limit",
        ),
        (
            {"requirements": [proposal(dependencies=["region"])]},
            Limits(max_dependency_edges=0),
            "dependency edge limit",
        ),
        (
            {
                "requirements": [proposal()],
                "lineage": [lineage("retire", ["a"]), lineage("retire", ["b"])],
            },
            Limits(max_requirements=1),
            "lineage limit",
        ),
    ],
)
def test_model_responses_exceeding_configured_bounds_are_rejected(response, limits, message):
    with pytest.raises(ModelResponseError, match=message):
        normalize_response(response, EngineConfig(limits=limits))


def test_oversized_model_text_is_rejected_before_encoding():
    class OversizedText(str):
        def encode(self, *args, **kwargs):
            raise AssertionError("oversized model text must not be encoded")

    config = EngineConfig(limits=Limits(max_input_bytes=32))
    with pytest.raises(ModelResponseError, match="configured size limit"):
        normalize_response(OversizedText("x" * 257), config)


def test_oversized_model_mapping_is_rejected_before_serialization(monkeypatch):
    config = EngineConfig(limits=Limits(max_input_bytes=32))
    response = {"requirements": [], "payload": "x" * 257}
    original_dumps = json.dumps

    def bounded_dumps(value, *args, **kwargs):
        if value is response:
            raise AssertionError("oversized model mapping must not be serialized")
        return original_dumps(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", bounded_dumps)
    with pytest.raises(ModelResponseError, match="configured size limit"):
        normalize_response(response, config)


def test_model_mapping_is_bounded_by_its_escaped_json_encoding():
    response = {"requirements": [], "note": "\u00e9" * 100}
    config = EngineConfig(limits=Limits(max_input_bytes=32))
    validate_response_size(response, 256, model_response=True)
    with pytest.raises(ModelResponseError, match="configured size limit"):
        normalize_response(response, config)


def test_model_mapping_preserves_json_scalar_key_normalization():
    assumption = {
        "description": "Use the supplied values",
        "value": {1: "one", 2.5: "two", False: "no", None: "missing"},
        "risk": "low",
        "reversible": True,
    }
    response = normalize_response(
        {"requirements": [proposal(necessity="may_assume", assumption=assumption)]},
        EngineConfig(),
    )
    normalized = response.requirements[0].assumption
    assert normalized is not None
    assert normalized.value == {
        "1": "one",
        "2.5": "two",
        "false": "no",
        "null": "missing",
    }


async def test_transient_model_retry_is_bounded_and_validation_is_not_retried():
    calls = 0

    async def transient(_messages):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TransientModelError("temporary")
        return {"requirements": [proposal()]}

    result = await discover(transient, "task", [], EngineConfig(max_model_retries=2))
    assert len(result.requirements) == 1
    assert calls == 3

    calls = 0

    async def invalid(_messages):
        nonlocal calls
        calls += 1
        return "bad JSON"

    with pytest.raises(ModelResponseError):
        await discover(invalid, "task", [], EngineConfig(max_model_retries=2))
    assert calls == 1


async def test_permanent_failure_does_not_retry_and_callback_timeout_is_bounded():
    calls = 0

    def fail(_messages):
        nonlocal calls
        calls += 1
        raise ValueError("private callback details")

    with pytest.raises(ModelInvocationError, match="model callback failed"):
        await discover(fail, "task", [], EngineConfig())
    assert calls == 1

    async def slow(_messages):
        await asyncio.sleep(1)

    config = EngineConfig(max_model_retries=0, limits=Limits(callback_timeout_seconds=0.01))
    with pytest.raises(ModelInvocationError, match="retries exhausted"):
        await discover(slow, "task", [], config)


async def test_sync_model_timeout_does_not_retry_a_still_running_callback():
    release = threading.Event()
    started = threading.Event()
    calls = 0

    def blocked(_messages):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(5)
        return {"requirements": [proposal()]}

    config = EngineConfig(max_model_retries=2, limits=Limits(callback_timeout_seconds=0.05))
    try:
        with pytest.raises(ModelInvocationError):
            await discover(blocked, "task", [], config)
        assert started.is_set()
        assert calls == 1
    finally:
        release.set()


async def test_timed_out_sync_callbacks_keep_capacity_until_threads_finish(monkeypatch):
    monkeypatch.setattr(_callbacks, "_sync_slots", threading.BoundedSemaphore(1))
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked(_messages):
        started.set()
        try:
            release.wait(5)
        finally:
            finished.set()
        return {"requirements": [proposal()]}

    config = EngineConfig(max_model_retries=2, limits=Limits(callback_timeout_seconds=0.05))
    try:
        with pytest.raises(ModelInvocationError, match="synchronous model callback timed out"):
            await discover(blocked, "task", [], config)
        assert started.is_set()
        with pytest.raises(ModelInvocationError, match="callback capacity is exhausted"):
            await discover(lambda _messages: {"requirements": [proposal()]}, "task", [], config)
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)


async def test_sync_callback_submission_failure_releases_capacity(monkeypatch):
    class ClosedExecutor:
        def submit(self, *_args):
            raise RuntimeError("executor closed")

    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(_callbacks, "_sync_slots", slots)
    monkeypatch.setattr(_callbacks, "_sync_executor", ClosedExecutor())
    with pytest.raises(RuntimeError, match="executor closed"):
        await _callbacks.invoke(lambda _value: None, None, 1)
    assert slots.acquire(blocking=False)
    slots.release()


async def test_discovery_prompt_is_bounded_in_utf8_bytes_before_model_call():
    task = "Déploy"
    prior: list[dict[str, JsonValue]] = [{"answers": ["é" * 10]}]
    messages = build_messages(task, prior)
    size = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
    calls = 0

    async def model(_messages):
        nonlocal calls
        calls += 1
        return {"requirements": [proposal()]}

    with pytest.raises(ModelInvocationError, match="prompt.*size"):
        await discover(model, task, prior, EngineConfig(limits=Limits(max_prompt_bytes=size - 1)))
    assert calls == 0
    result = await discover(model, task, prior, EngineConfig(limits=Limits(max_prompt_bytes=size)))
    assert result.requirements
    assert calls == 1


async def test_invalid_unicode_in_discovery_prompt_is_rejected_before_model_call():
    calls = 0

    async def model(_messages):
        nonlocal calls
        calls += 1
        return {"requirements": [proposal()]}

    with pytest.raises(ModelInvocationError, match="valid UTF-8 JSON"):
        await discover(model, "task", [{"answers": ["\ud800"]}], EngineConfig())
    assert calls == 0


async def test_preview_discovery_requests_optional_questions_without_changing_normal_prompt():
    prompts = []

    async def model(messages):
        prompts.append(messages[0]["content"])
        return {"requirements": [proposal()]}

    await discover(model, "task", [], EngineConfig())
    await discover(model, "task", [], EngineConfig(), preview_only=True)
    await discover(model, "task", [], EngineConfig())
    assert prompts[0] == prompts[2]
    assert "non-interactive question preview" not in prompts[0]
    assert "Propose only necessary questions." in prompts[0]
    assert "Propose only necessary questions." not in prompts[1]
    assert "using necessity not_needed" in prompts[1]
    assert "using necessity may_defer" not in prompts[1]
    assert "optional information" in prompts[1]
    assert "user-facing reason" in prompts[1]


async def test_deduplication_preserves_followups_and_distinct_slots():
    original = question()
    exact = question("  which   platform  ", requirement_ids=original.requirement_ids)
    followup = question(requirement_ids=original.requirement_ids, follow_up_to=original.id)
    different_slot = question(requirement_ids=original.requirement_ids, answer_slot="region")
    negated = question("Which platform is not allowed?", requirement_ids=original.requirement_ids)
    kept, warnings = await deduplicate_questions(
        [original, exact, followup, different_slot, negated]
    )
    assert [item.id for item in kept] == [
        original.id,
        followup.id,
        different_slot.id,
        negated.id,
    ]
    assert not warnings


def test_grouping_requires_identical_compatible_questions_and_stable_members():
    first = question("Which platform and region?", expected_type=AnswerType.STRING)
    second = question("Which platform and region?", expected_type=AnswerType.STRING)
    different_type = question("Which platform and region?", expected_type=AnswerType.INTEGER)
    followup = question(
        "Which platform and region?", expected_type=AnswerType.STRING, follow_up_to=first.id
    )
    assessment_id = uuid4()
    grouped = combine_related_questions([first, second, different_type, followup], assessment_id)
    assert len(grouped) == 3
    assert grouped[0].requirement_ids == (*first.requirement_ids, *second.requirement_ids)
    assert grouped[1:] == (different_type, followup)
    reversed_group = combine_related_questions([second, first], assessment_id)
    assert grouped[0].id == reversed_group[0].id


class BadEmbedding(EmbeddingModelABC):
    async def embed(self, texts):
        return [[float("nan")] for _ in texts]


async def test_embedding_failure_preserves_questions_and_warns():
    first = question("Which platform should be used?")
    second = question("Which platform should be used now?", requirement_ids=first.requirement_ids)
    kept, warnings = await deduplicate_questions([first, second], BadEmbedding())
    assert kept == (first, second)
    assert warnings[0].code == "embedding_unavailable"


class SimilarEmbedding(EmbeddingModelABC):
    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


class StaticEmbedding(EmbeddingModelABC):
    def __init__(self, vectors):
        self.vectors = vectors

    async def embed(self, texts):
        return self.vectors


class InconsistentFloat(float):
    """A float subtype whose arithmetic violates the normalized cosine range."""

    def __truediv__(self, other):
        return 2.0


@pytest.mark.parametrize(
    "vectors",
    [
        [[1.0, 0.0]],
        [],
        [[], []],
        [[1.0, 0.0], [1.0]],
        [[1.0, True], [1.0, 0.0]],
        [[1.0, "0"], [1.0, 0.0]],
        [[0.0, 0.0], [1.0, 0.0]],
        [[1.7e308, 1.7e308], [1.0, 0.0]],
        [[InconsistentFloat(1.0)], [InconsistentFloat(1.0)]],
    ],
)
async def test_invalid_embedding_vectors_fall_back_to_conservative_matching(vectors):
    first = question("Which platform should be used?")
    second = question("Which platform should be used now?", requirement_ids=first.requirement_ids)
    kept, warnings = await deduplicate_questions([first, second], StaticEmbedding(vectors))
    assert kept == (first, second)
    assert [warning.code for warning in warnings] == ["embedding_unavailable"]


async def test_embedding_is_not_called_without_compatible_lexical_candidates():
    first = question()
    unrelated = question("Which region?", requirement_ids=first.requirement_ids)
    kept, warnings = await deduplicate_questions([first, unrelated], BadEmbedding())
    assert kept == (first, unrelated)
    assert not warnings


async def test_dissimilar_embeddings_produce_no_duplicate_warning():
    first = question("Which platform should be used?")
    second = question("Which platform should be used now?", requirement_ids=first.requirement_ids)
    kept, warnings = await deduplicate_questions(
        [first, second], StaticEmbedding([[1.0, 0.0], [0.0, 1.0]])
    )
    assert kept == (first, second)
    assert warnings == ()


async def test_repeated_question_identity_is_kept_once():
    first = question()
    kept, warnings = await deduplicate_questions([first, first])
    assert kept == (first,)
    assert warnings == ()


async def test_semantic_candidate_is_reported_without_suppressing_a_distinct_question():
    first = question("Which platform should be used?")
    second = question("Which platform should be used now?", requirement_ids=first.requirement_ids)
    kept, warnings = await deduplicate_questions([first, second], SimilarEmbedding())
    assert kept == (first, second)
    assert warnings[0].code == "potential_duplicate"


@given(st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=50))
def test_followup_with_identical_text_is_never_deduplicated(text):
    first = question(text)
    followup = question(text, requirement_ids=first.requirement_ids, follow_up_to=first.id)
    kept, _warnings = asyncio.run(deduplicate_questions([first, followup]))
    assert kept == (first, followup)
