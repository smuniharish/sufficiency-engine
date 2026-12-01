"""Conservative question deduplication and declarative answer validation."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from uuid import UUID, uuid5

from pydantic import BaseModel, JsonValue
from rapidfuzz.fuzz import ratio

from .embedding import EmbeddingModelABC
from .exceptions import ClarificationError, ModelResponseError
from .models import AnswerConstraints, AnswerType, ClarificationQuestion, Diagnostic

# Bounds container nesting so later recursive validation and encoding cannot overflow.
_MAX_JSON_DEPTH = 64


def _response_members(
    items: Iterable[tuple[object, object]], *, model_response: bool
) -> Iterator[object]:
    for key, item in items:
        if isinstance(key, (str, UUID)):
            yield key
        elif model_response and (key is None or isinstance(key, (int, float, bool))):
            yield json.dumps(key, allow_nan=False)
        else:
            raise ValueError("invalid JSON mapping key")
        yield item


def validate_response_size(
    response: object, max_bytes: int, *, model_response: bool = False
) -> None:
    """Bound compact UTF-8 JSON without materializing the full response."""
    error_type = ModelResponseError if model_response else ClarificationError
    invalid_message = (
        "model response is not valid discovery JSON"
        if model_response
        else "clarification response must contain finite UTF-8 JSON"
    )
    size_message = (
        "model response exceeds the configured size limit"
        if model_response
        else "clarification response exceeds the configured size limit"
    )
    frames: list[tuple[Iterator[object], int | None]] = [(iter((response,)), None)]
    active: set[int] = set()
    size = 0
    while frames:
        iterator, parent = frames[-1]
        try:
            value = next(iterator)
        except StopIteration:
            frames.pop()
            if parent is not None:
                active.remove(parent)
            continue
        except (TypeError, ValueError) as exc:
            raise error_type(invalid_message) from exc
        original = value
        if isinstance(value, BaseModel):
            value = {name: getattr(value, name) for name in type(value).model_fields}
        children: Iterator[object] | None = None
        if isinstance(value, Mapping):
            size += 2 + max(0, len(value) - 1) + len(value)
            children = _response_members(value.items(), model_response=model_response)
        elif isinstance(value, (list, tuple)):
            size += 2 + max(0, len(value) - 1)
            children = iter(value)
        else:
            if isinstance(value, UUID):
                value = str(value)
            if isinstance(value, str) and len(value) > max_bytes - size:
                raise error_type(size_message)
            if not isinstance(value, (str, int, float, bool)) and value is not None:
                raise error_type(invalid_message)
            try:
                size += len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            except (TypeError, ValueError) as exc:
                raise error_type(invalid_message) from exc
        if size > max_bytes:
            raise error_type(size_message)
        if children is not None:
            identity = id(original)
            if identity in active or len(frames) > _MAX_JSON_DEPTH:
                raise error_type(invalid_message)
            active.add(identity)
            frames.append((children, identity))


def validate_answer(
    value: JsonValue,
    expected_type: AnswerType,
    constraints: AnswerConstraints,
    max_bytes: int,
) -> str | None:
    """Return a safe validation reason, or ``None`` for an acceptable value."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        return "answer is not finite JSON"
    if len(encoded) > max_bytes:
        return "answer exceeds the configured size limit"
    if value is None:
        return None if constraints.nullable else "null is not allowed"
    types = {
        AnswerType.STRING: str,
        AnswerType.INTEGER: int,
        AnswerType.NUMBER: (int, float),
        AnswerType.BOOLEAN: bool,
        AnswerType.ARRAY: list,
        AnswerType.OBJECT: dict,
    }
    if expected_type is not AnswerType.ANY:
        expected = types[expected_type]
        if not isinstance(value, expected) or (
            expected_type in (AnswerType.INTEGER, AnswerType.NUMBER) and isinstance(value, bool)
        ):
            return "answer has the wrong type"
    if constraints.min_length is not None or constraints.max_length is not None:
        if not isinstance(value, (str, list, dict)):
            return "length constraints do not apply to this answer"
        if constraints.min_length is not None and len(value) < constraints.min_length:
            return "answer is shorter than the minimum"
        if constraints.max_length is not None and len(value) > constraints.max_length:
            return "answer is longer than the maximum"
    if constraints.minimum is not None or constraints.maximum is not None:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return "numeric constraints do not apply to this answer"
        if constraints.minimum is not None and value < constraints.minimum:
            return "answer is below the minimum"
        if constraints.maximum is not None and value > constraints.maximum:
            return "answer is above the maximum"
    if constraints.choices is not None:
        serialized_choices = {
            json.dumps(choice, ensure_ascii=False, sort_keys=True, allow_nan=False)
            for choice in constraints.choices
        }
        if json.dumps(value, ensure_ascii=False, sort_keys=True) not in serialized_choices:
            return "answer is not one of the allowed values"
    return None


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().casefold()).removesuffix("?").rstrip()


def _same_slot(left: ClarificationQuestion, right: ClarificationQuestion) -> bool:
    return (
        set(left.requirement_ids) == set(right.requirement_ids)
        and left.answer_slot == right.answer_slot
        and left.expected_type is right.expected_type
        and left.constraints == right.constraints
        and left.required == right.required
        and left.follow_up_to is None
        and right.follow_up_to is None
    )


def _lexical_candidate(left: ClarificationQuestion, right: ClarificationQuestion) -> bool:
    return (
        _same_slot(left, right)
        and 90 <= ratio(_normalized(left.text), _normalized(right.text)) < 100
    )


def combine_related_questions(
    questions: Sequence[ClarificationQuestion], assessment_id: UUID
) -> tuple[ClarificationQuestion, ...]:
    """Combine explicitly identical, compatible initial questions into separate answer slots."""
    combined: list[ClarificationQuestion] = []
    for question in questions:
        for index, existing in enumerate(combined):
            if (
                question.follow_up_to is None
                and existing.follow_up_to is None
                and question.text == existing.text
                and question.reason == existing.reason
                and question.answer_slot == existing.answer_slot
                and question.expected_type is existing.expected_type
                and question.constraints == existing.constraints
                and question.required == existing.required
                and not set(question.requirement_ids) & set(existing.requirement_ids)
            ):
                ids = (*existing.requirement_ids, *question.requirement_ids)
                stable_ids = ":".join(sorted(str(item) for item in ids))
                combined[index] = existing.model_copy(
                    update={
                        "id": uuid5(
                            assessment_id, f"question-group:{existing.answer_slot}:{stable_ids}"
                        ),
                        "requirement_ids": ids,
                    }
                )
                break
        else:
            combined.append(question)
    return tuple(combined)


def _vectors_are_valid(vectors: list[list[float]], count: int) -> bool:
    if len(vectors) != count or not vectors:
        return False
    dimensions = len(vectors[0])
    if not 0 < dimensions <= 16_384 or any(len(vector) != dimensions for vector in vectors):
        return False
    for vector in vectors:
        if any(isinstance(value, bool) or not isinstance(value, (float, int)) for value in vector):
            return False
        if not all(math.isfinite(value) for value in vector):
            return False
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or norm == 0:
            return False
    return True


async def deduplicate_questions(
    questions: Sequence[ClarificationQuestion],
    embedding_model: EmbeddingModelABC | None = None,
    *,
    timeout: float = 120.0,
) -> tuple[tuple[ClarificationQuestion, ...], tuple[Diagnostic, ...]]:
    """Drop only demonstrably identical answer slots; preserve distinct follow-ups.

    Lexical and optional vector similarity identify candidates, but similarity
    alone never proves that two questions have the same meaning.
    """
    warnings: list[Diagnostic] = []
    candidates = (
        [
            (index, other_index)
            for index, question in enumerate(questions)
            for other_index in range(index)
            if _lexical_candidate(question, questions[other_index])
        ]
        if embedding_model is not None
        else []
    )
    if embedding_model is not None and candidates:
        try:
            indices = sorted({index for pair in candidates for index in pair})
            async with asyncio.timeout(timeout):
                vectors = await embedding_model.embed([questions[index].text for index in indices])
            if not _vectors_are_valid(vectors, len(indices)):
                raise ValueError("invalid embedding vectors")
            norms = [math.hypot(*vector) for vector in vectors]
            positions = {index: position for position, index in enumerate(indices)}
            potential_duplicate = False
            for index, other_index in candidates:
                first, second = positions[index], positions[other_index]
                similarity = sum(
                    (a / norms[first]) * (b / norms[second])
                    for a, b in zip(vectors[first], vectors[second], strict=True)
                )
                if not math.isfinite(similarity) or not -1.000000001 <= similarity <= 1.000000001:
                    raise ValueError("invalid cosine similarity")
                if similarity >= 0.98:
                    potential_duplicate = True
            if potential_duplicate:
                warnings.append(
                    Diagnostic(
                        code="potential_duplicate",
                        message="Similar questions were retained because equivalence is uncertain.",
                    )
                )
        except Exception:
            warnings.append(
                Diagnostic(
                    code="embedding_unavailable",
                    message=(
                        "Embedding deduplication failed; conservative lexical matching was used."
                    ),
                )
            )
    kept: list[ClarificationQuestion] = []
    seen_ids = set()
    for question in questions:
        if question.id in seen_ids:
            continue
        seen_ids.add(question.id)
        text = _normalized(question.text)
        duplicate = False
        for existing in kept:
            if _same_slot(question, existing) and ratio(text, _normalized(existing.text)) == 100:
                duplicate = True
                break
        if not duplicate:
            kept.append(question)
    return tuple(kept), tuple(warnings)
