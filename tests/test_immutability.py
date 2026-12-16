import json
from collections.abc import Mapping
from operator import setitem
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from sufficiency_engine import Answer, AnswerConstraints, AnswerSubmission, Assumption
from sufficiency_engine._discovery import ProposedAssumption
from sufficiency_engine.persistence import StoredSession

ID = uuid4()
JSON = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(),
    lambda children: st.lists(children) | st.dictionaries(st.text(), children),
    max_leaves=12,
)


def json_models(value):
    return (
        (Answer(question_id=ID, requirement_id=ID, value=value, status="valid"), "value", value),
        (
            Assumption(
                requirement_id=ID, description="Default", value=value, risk="low", reversible=True
            ),
            "value",
            value,
        ),
        (
            ProposedAssumption(description="Default", value=value, risk="low", reversible=True),
            "value",
            value,
        ),
        (AnswerConstraints(choices=(value,)), "choices", [value]),
        (AnswerSubmission(question_id=ID, values={ID: value}), "values", {str(ID): value}),
        (StoredSession(revision=1, state={"value": value}), "state", {"value": value}),
    )


def assert_immutable(value):
    if isinstance(value, Mapping):
        with pytest.raises(TypeError):
            setitem(value, "unexpected", None)  # type: ignore[no-matching-overload]
        for item in value.values():
            assert_immutable(item)
    elif isinstance(value, (tuple, list)):
        with pytest.raises(AttributeError):
            value.append(None)  # type: ignore[missing-attribute]
        for item in value:
            assert_immutable(item)


@given(JSON)
def test_json_models_are_recursively_immutable_and_round_trip(value):
    for model, field, expected in json_models(value):
        assert_immutable(getattr(model, field))
        wire = model.model_dump(mode="json")
        # Compare JSON as well as equality to distinguish booleans from integers.
        assert json.dumps(wire[field], allow_nan=False) == json.dumps(expected, allow_nan=False)
        encoded = model.model_dump_json()
        restored = type(model).model_validate_json(encoded)
        assert restored == model
        assert restored.model_dump_json() == encoded
        assert_immutable(getattr(restored, field))
        assert model.model_copy(deep=True) == model


def test_nested_json_copies_and_dump_do_not_alias_model_data():
    original: dict[str, dict[str, list[object]]] = {
        "object": {"array": [{"inner": []}, {}, False, None]}
    }
    answer = Answer(question_id=ID, requirement_id=ID, value=original, status="valid")
    assert_immutable(answer.value)
    original["object"]["array"].append("changed input")
    updated = answer.model_copy(update={"value": original})
    original["object"]["array"].append("changed again")
    wire = answer.model_dump(mode="json")
    wire["value"]["object"]["array"][0]["inner"].append("changed dump")
    assert answer.model_dump(mode="json")["value"]["object"]["array"] == [
        {"inner": []},
        {},
        False,
        None,
    ]
    assert updated.model_dump(mode="json")["value"]["object"]["array"][-1] == "changed input"
    assert_immutable(updated.value)
    with pytest.raises(ValidationError):
        answer.model_copy(update={"value": {"invalid": object()}})


@pytest.mark.parametrize(
    "value",
    [
        object(),
        {"invalid": {1: "not a JSON key"}},
        b"bytes",
        {1, 2},
        float("nan"),
        float("inf"),
        float("-inf"),
        "\ud800",
        {"\ud800": None},
    ],
)
def test_invalid_json_is_rejected_at_each_value_boundary(value):
    with pytest.raises(ValidationError):
        Answer(question_id=ID, requirement_id=ID, value=value, status="valid")
    with pytest.raises(ValidationError):
        AnswerSubmission(question_id=ID, values={ID: value})
    with pytest.raises(ValidationError):
        AnswerConstraints(choices=(value,))
    with pytest.raises(ValidationError):
        StoredSession(revision=1, state={"value": value})


def test_json_rejects_cycles_and_non_object_snapshots():
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(ValidationError, match="nesting"):
        Answer(question_id=ID, requirement_id=ID, value=cyclic, status="valid")
    with pytest.raises(ValidationError, match="JSON object"):
        StoredSession.model_validate({"revision": 1, "state": []})
