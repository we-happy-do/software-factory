"""L0 pure model serialization base and validation helpers."""

from __future__ import annotations

import types
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, fields
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar, Union, get_args, get_origin, get_type_hints

TModel = TypeVar("TModel", bound="SerializableModel")


def _require_non_empty_str(value: Any, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")


def _require_mode_id(value: Any, field_name: str) -> None:
    _require_non_empty_str(value, field_name)
    if any(ch.isspace() for ch in value):
        raise ValueError(f"{field_name} must be a mode ID without whitespace (e.g. 'auto-review'), got {value!r}")


def _require_positive_int(value: Any, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer, got {value!r}")


def _require_non_negative_int(value: Any, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer, got {value!r}")


def _serialize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, str):
        return value
    if isinstance(value, SerializableModel):
        return value.to_dict()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    return value


def _deserialize_value(expected: Any, value: Any, field_name: str) -> Any:
    if expected is Any:
        return value

    origin = get_origin(expected)
    args = get_args(expected)

    if origin in (Union, types.UnionType):
        non_none = [arg for arg in args if arg is not type(None)]
        if value is None:
            if type(None) in args:
                return None
            raise ValueError(f"Field '{field_name}' does not allow None")
        if len(non_none) == 1:
            return _deserialize_value(non_none[0], value, field_name)
        for option in non_none:
            try:
                return _deserialize_value(option, value, field_name)
            except (TypeError, ValueError):
                continue
        raise ValueError(f"Field '{field_name}' value {value!r} does not match {expected}")

    if value is None:
        if expected is type(None):
            return None
        raise ValueError(f"Field '{field_name}' expected {expected}, got None")

    if origin is list:
        if not isinstance(value, list):
            raise ValueError(f"Field '{field_name}' expected list, got {type(value).__name__}")
        elem_type = args[0] if args else Any
        return [_deserialize_value(elem_type, item, f"{field_name}[]") for item in value]

    if origin is dict:
        if not isinstance(value, Mapping):
            raise ValueError(f"Field '{field_name}' expected mapping, got {type(value).__name__}")
        val_type = args[1] if len(args) == 2 else Any
        return {str(k): _deserialize_value(val_type, v, f"{field_name}.{k}") for k, v in value.items()}

    if isinstance(expected, type):
        if issubclass(expected, Enum):
            return value if isinstance(value, expected) else expected(value)
        if issubclass(expected, SerializableModel):
            return value if isinstance(value, expected) else expected.from_dict(value)
        if issubclass(expected, Path):
            if isinstance(value, Path):
                return value
            if isinstance(value, str):
                return Path(value)
            raise ValueError(f"Field '{field_name}' expected Path/str, got {type(value).__name__}")
        if expected is bool:
            if not isinstance(value, bool):
                raise ValueError(f"Field '{field_name}' expected bool, got {type(value).__name__}")
            return value
        if expected is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"Field '{field_name}' expected int, got {type(value).__name__}")
            return value
        if expected is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Field '{field_name}' expected float, got {type(value).__name__}")
            return float(value)
        if expected is str:
            if not isinstance(value, str):
                raise ValueError(f"Field '{field_name}' expected str, got {type(value).__name__}")
            return value

    return value


@dataclass
class SerializableModel:
    """Base dataclass supporting lossless recursive JSON dict round-trips."""

    def to_dict(self) -> dict[str, Any]:
        return {f.name: _serialize_value(getattr(self, f.name)) for f in fields(self)}

    @classmethod
    def from_dict(cls: type[TModel], data: Mapping[str, Any]) -> TModel:
        if not isinstance(data, Mapping):
            raise ValueError(f"{cls.__name__}.from_dict expects a mapping")
        hints = get_type_hints(cls)
        kwargs: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in data:
                kwargs[f.name] = _deserialize_value(hints.get(f.name, Any), data[f.name], f.name)
            elif f.default is MISSING and f.default_factory is MISSING:
                raise ValueError(f"{cls.__name__} missing required field '{f.name}'")
        return cls(**kwargs)
