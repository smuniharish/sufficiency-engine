"""Immutable JSON values and their Pydantic wire representation."""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    JsonValue,
    PlainSerializer,
    PlainValidator,
    SerializerFunctionWrapHandler,
    WrapSerializer,
)

MAX_JSON_DEPTH = 64

type ImmutableJson = (
    str | int | float | bool | None | tuple[ImmutableJson, ...] | Mapping[str, ImmutableJson]
)


def _freeze(value: object, depth: int = 0, *, max_depth: int = MAX_JSON_DEPTH) -> ImmutableJson:
    if isinstance(value, (Mapping, list, tuple)) and depth >= max_depth:
        raise ValueError("JSON nesting exceeds the limit")
    if isinstance(value, Mapping):
        result: dict[str, ImmutableJson] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            key.encode("utf-8")
            result[str.__str__(key)] = _freeze(item, depth + 1, max_depth=max_depth)
        return MappingProxyType(result)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item, depth + 1, max_depth=max_depth) for item in value)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        value.encode("utf-8")
        return str.__str__(value)
    if isinstance(value, int):
        return int.__int__(value)
    if isinstance(value, float) and math.isfinite(value):
        return float.__float__(value)
    raise ValueError("value must be finite JSON data")


def thaw_object(value: Mapping[str, ImmutableJson]) -> dict[str, JsonValue]:
    return {key: thaw_json(item) for key, item in value.items()}


def thaw_json(value: ImmutableJson) -> JsonValue:
    if isinstance(value, Mapping):
        return thaw_object(value)
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    return value


def _freeze_object(value: object) -> Mapping[str, ImmutableJson]:
    # A persisted envelope adds model fields around already-bounded JSON values.
    result = _freeze(value, max_depth=MAX_JSON_DEPTH + 16)
    if not isinstance(result, Mapping):
        raise ValueError("expected a JSON object")
    return result


def _serialize_mapping(
    value: Mapping[object, object], handler: SerializerFunctionWrapHandler
) -> object:
    return handler(dict(value))


type FrozenJson = Annotated[
    ImmutableJson,
    PlainValidator(_freeze, json_schema_input_type=JsonValue),
    PlainSerializer(thaw_json, return_type=JsonValue),
]
type FrozenObject = Annotated[
    Mapping[str, ImmutableJson],
    PlainValidator(_freeze_object, json_schema_input_type=dict[str, JsonValue]),
    PlainSerializer(thaw_object, return_type=dict[str, JsonValue]),
]
type FrozenMapping[K, V] = Annotated[
    Mapping[K, V],
    AfterValidator(MappingProxyType),
    WrapSerializer(_serialize_mapping),
]


class FrozenModel(BaseModel):
    """A value model whose copy updates run the same validation as construction."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    def __deepcopy__(self, memo: dict[int, object] | None = None) -> Self:
        return self

    def model_copy(self, *, update: Mapping[str, object] | None = None, deep: bool = False) -> Self:
        if not update:
            return super().model_copy(deep=deep)
        fields = {name: getattr(self, name) for name in type(self).model_fields}
        copied = type(self).model_validate({**fields, **update})
        copied.__pydantic_fields_set__.intersection_update(self.model_fields_set | update.keys())
        return copied


class FrozenConfig(FrozenModel):
    """Validated immutable configuration that is rechecked when injected."""

    model_config = ConfigDict(revalidate_instances="always")
