"""Condition normalizer and compile-scoped context for mongory-py.

Handles:
- Top-level condition validation (`None` -> `{}`, `Mapping` -> normalized `dict`).
- Cycle detection and `max_depth` / `max_nodes` safety limits.
- Compile-scoped type converters and custom operators.
(Dotted-path splitting, `\\.` unescaping, and leaf-collision `$and` merging are
performed natively by `mongory-core` inside `mongory_matcher_new`.)
"""

from __future__ import annotations

import contextlib
import dataclasses
import re
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

DEFAULT_MAX_DEPTH = 64
DEFAULT_MAX_NODES = 4096

OperatorPredicate = Callable[[Any, bool], bool]
OperatorCompiler = Callable[[Any], OperatorPredicate]
FieldGetter = Callable[[Any], Any]
FieldResolver = Callable[[Any, str], Any]


class _MissingType:
    """Sentinel returned by custom field getters or resolvers to signal an absent field."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"


MISSING = _MissingType()


def attr_resolver(*, allow_private: bool = False) -> FieldResolver:
    """Return a field resolver that reads object attributes lazily via `getattr()`.

    By default, attribute names starting with `_` (private and dunder attributes
    such as `__class__`) return `MISSING` to prevent unintended probing.
    """
    if not isinstance(allow_private, bool):
        raise TypeError("allow_private must be a bool")

    def _resolve(obj: Any, key: str) -> Any:
        if not allow_private and key.startswith("_"):
            return MISSING
        return getattr(obj, key, MISSING)

    return _resolve

# Operators whose operand is a data literal (compared against records), not a nested condition.
_LITERAL_OPERATORS = frozenset({"$eq", "$ne", "$in", "$nin"})
_BUILTIN_OPERATORS = frozenset(
    {
        "$eq",
        "$ne",
        "$gt",
        "$gte",
        "$lt",
        "$lte",
        "$in",
        "$nin",
        "$exists",
        "$present",
        "$and",
        "$or",
        "$nor",
        "$not",
        "$elemMatch",
        "$every",
        "$size",
        "$regex",
        "$options",
    }
)


def _analyze_key(key: str) -> tuple[int, str]:
    """Splits a dotted key respecting `\\.` escapes and trailing dots (matching mongory-core).

    Returns `(extra_depth, unescaped_leaf_key)` for per-compile `max_depth` enforcement
    and literal/custom-operator leaf detection; actual key expansion happens in `mongory-core`.
    """
    segments: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(key)
    while i < n:
        if key[i] == "\\" and i + 1 < n and key[i + 1] == ".":
            buf.append(".")
            i += 2
        elif key[i] == ".":
            segments.append("".join(buf))
            buf.clear()
            i += 1
        else:
            buf.append(key[i])
            i += 1
    segments.append("".join(buf))
    while len(segments) > 1 and segments[-1] == "":
        segments.pop()
    return (len(segments) - 1, segments[-1])


class CompileContext:
    """Holds compile-scoped converters, custom operators, and safety limits."""

    def __init__(
        self,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool = False,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
        invalid_option_error: type[Exception],
        invalid_condition_error: type[Exception],
        limit_exceeded_error: type[Exception],
    ) -> None:
        if not isinstance(max_depth, int) or isinstance(max_depth, bool) or max_depth < 1:
            raise invalid_option_error("max_depth must be a positive integer")
        if not isinstance(max_nodes, int) or isinstance(max_nodes, bool) or max_nodes < 1:
            raise invalid_option_error("max_nodes must be a positive integer")
        if not isinstance(attr_access, bool):
            raise invalid_option_error("attr_access must be a bool")

        self.converters: dict[type, Callable[[Any], Any]] = {}
        if converters is not None:
            if not isinstance(converters, Mapping):
                raise invalid_option_error("converters must be a mapping of {type: callable}")
            for typ, fn in converters.items():
                if not isinstance(typ, type) or not callable(fn):
                    raise invalid_option_error("converters entries must be (type, callable)")
                self.converters[typ] = fn

        self.fields: dict[str, FieldGetter] = {}
        if fields is not None:
            if not isinstance(fields, Mapping):
                raise invalid_option_error("fields must be a mapping of {str: callable}")
            for name, getter in fields.items():
                if not isinstance(name, str) or not name or not callable(getter):
                    raise invalid_option_error(f"Invalid custom field registration: {name!r}")
                self.fields[name] = getter

        self.field_resolvers: dict[type, FieldResolver] = {}
        if field_resolvers is not None:
            if not isinstance(field_resolvers, Mapping):
                raise invalid_option_error("field_resolvers must be a mapping of {type: callable}")
            for typ, resolver in field_resolvers.items():
                if not isinstance(typ, type) or not callable(resolver):
                    raise invalid_option_error("field_resolvers entries must be (type, callable)")
                self.field_resolvers[typ] = resolver

        self.operators: dict[str, OperatorCompiler] = {}
        if operators is not None:
            if not isinstance(operators, Mapping):
                raise invalid_option_error("operators must be a mapping of {'$op': callable}")
            for name, compiler in operators.items():
                if not isinstance(name, str) or not name.startswith("$") or len(name) < 2 or not callable(compiler):
                    raise invalid_option_error(f"Invalid custom operator registration: {name!r}")
                if name in _BUILTIN_OPERATORS:
                    raise invalid_option_error(f"Cannot override built-in operator: {name!r}")
                self.operators[name] = compiler

        self.attr_access = attr_access
        self.missing = MISSING
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self._invalid_condition_error = invalid_condition_error
        self._limit_exceeded_error = limit_exceeded_error

    def has_operator(self, key: str) -> bool:
        return key in self.operators

    def has_field_resolver(self, obj: Any) -> bool:
        for typ in self.field_resolvers:
            if isinstance(obj, typ):
                return True
        if self.attr_access and not isinstance(obj, (Mapping, Sequence, type)):
            return True
        return False

    def resolve_field(self, obj: Any, key: str) -> Any:
        for typ, resolver in self.field_resolvers.items():
            if isinstance(obj, typ):
                val = resolver(obj, key)
                if val is not MISSING:
                    return val
        if self.attr_access and not isinstance(obj, (Mapping, Sequence, type)):
            if not key.startswith("_"):
                return getattr(obj, key, MISSING)
        return MISSING

    def convert_explicit(self, value: Any) -> Any:
        return self._apply_converter(value)

    def convert_builtin(self, value: Any) -> Any:
        if isinstance(value, types.SimpleNamespace):
            return vars(value)
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
        if not isinstance(value, type):
            model_dump = getattr(value, "model_dump", None)
            if callable(model_dump):
                dumped = model_dump()
                if isinstance(dumped, Mapping):
                    return dict(dumped)
        if isinstance(value, Mapping) and not isinstance(value, dict):
            return dict(value)
        if isinstance(value, Sequence) and not isinstance(value, (list, tuple, str, bytes, bytearray)):
            return list(value)
        return value

    def build_operator(self, key: str, raw_arg: Any) -> tuple[str, OperatorPredicate]:
        compiler = self.operators[key]
        pred = compiler(raw_arg)
        if not callable(pred):
            raise self._invalid_condition_error(f"Custom operator {key} compiler must return a callable")
        return (key, pred)

    def convert_data(self, value: Any) -> Any:
        return self.convert_builtin(self._apply_converter(value))

    def normalize_root(self, condition: Any) -> dict[str, Any]:
        if condition is None:
            return {}
        if not isinstance(condition, Mapping):
            raise self._invalid_condition_error("Top-level condition must be a mapping (dict) or None")
        nodes = [0]
        seen: set[int] = set()
        return self._normalize_mapping(condition, depth=1, seen=seen, nodes=nodes)

    def _bump_node(self, nodes: list[int]) -> None:
        nodes[0] += 1
        if nodes[0] > self.max_nodes:
            raise self._limit_exceeded_error(f"Condition exceeds max_nodes limit ({self.max_nodes})")

    def _normalize_mapping(
        self,
        mapping: Mapping[Any, Any],
        *,
        depth: int,
        seen: set[int],
        nodes: list[int],
    ) -> dict[str, Any]:
        if depth > self.max_depth:
            raise self._limit_exceeded_error(f"Condition exceeds max_depth limit ({self.max_depth})")
        obj_id = id(mapping)
        if obj_id in seen:
            raise self._invalid_condition_error("Circular reference detected in condition")
        seen.add(obj_id)
        try:
            result: dict[str, Any] = {}
            for raw_key, raw_val in mapping.items():
                if not isinstance(raw_key, str):
                    raise self._invalid_condition_error(f"Condition key must be a str, got {type(raw_key).__name__}")
                self._bump_node(nodes)
                extra_depth, leaf_key = _analyze_key(raw_key)
                if depth + extra_depth > self.max_depth:
                    raise self._limit_exceeded_error(f"Condition exceeds max_depth limit ({self.max_depth})")
                norm_val = self._normalize_value(
                    raw_val,
                    parent_key=leaf_key,
                    depth=depth + extra_depth,
                    seen=seen,
                    nodes=nodes,
                )
                result[raw_key] = norm_val
            return result
        finally:
            seen.remove(obj_id)

    def _normalize_value(
        self,
        value: Any,
        *,
        parent_key: str,
        depth: int,
        seen: set[int],
        nodes: list[int],
    ) -> Any:
        # Preserve raw argument structure/types for custom operators unless a converter applies
        if parent_key in self.operators:
            converted = self.convert_data(value)
            self._validate_custom_arg(converted, depth=depth, seen=seen, nodes=nodes)
            return converted

        if parent_key in _LITERAL_OPERATORS:
            return self._copy_literal(value, depth=depth, seen=seen)

        value = self._apply_converter(value)

        if parent_key == "$regex" and isinstance(value, str):
            try:
                re.compile(value)
            except re.error as exc:
                raise self._invalid_condition_error(f"Invalid $regex pattern: {exc}") from exc
            return value

        if isinstance(value, Mapping):
            return self._normalize_mapping(value, depth=depth + 1, seen=seen, nodes=nodes)

        if isinstance(value, (list, tuple)):
            with self._enter_container(value, depth=depth + 1, seen=seen):
                out: list[Any] = []
                for item in value:
                    self._bump_node(nodes)
                    out.append(self._normalize_value(item, parent_key="", depth=depth + 1, seen=seen, nodes=nodes))
                return out

        return value

    def _apply_converter(self, value: Any) -> Any:
        for typ, fn in self.converters.items():
            if typ is int and isinstance(value, bool):
                continue
            if isinstance(value, typ):
                return fn(value)
        return value

    def _validate_custom_arg(
        self,
        value: Any,
        *,
        depth: int,
        seen: set[int],
        nodes: list[int],
    ) -> None:
        if isinstance(value, Mapping):
            with self._enter_container(value, depth=depth + 1, seen=seen):
                for key, item in value.items():
                    self._bump_node(nodes)
                    if not isinstance(key, str):
                        raise self._invalid_condition_error(f"Condition key must be a str, got {type(key).__name__}")
                    self._validate_custom_arg(item, depth=depth + 1, seen=seen, nodes=nodes)
        elif isinstance(value, (list, tuple)):
            with self._enter_container(value, depth=depth + 1, seen=seen):
                for item in value:
                    self._bump_node(nodes)
                    self._validate_custom_arg(item, depth=depth + 1, seen=seen, nodes=nodes)

    @contextlib.contextmanager
    def _enter_container(self, container: Any, *, depth: int, seen: set[int]) -> Iterator[None]:
        obj_id = id(container)
        if obj_id in seen:
            raise self._invalid_condition_error("Circular reference detected in condition")
        if depth > self.max_depth:
            raise self._limit_exceeded_error(f"Condition exceeds max_depth limit ({self.max_depth})")
        seen.add(obj_id)
        try:
            yield
        finally:
            seen.remove(obj_id)

    def _copy_literal(self, value: Any, *, depth: int, seen: set[int]) -> Any:
        """Copy a data operand verbatim: no dotted-key splitting, no `$and` merging."""
        value = self._apply_converter(value)
        if isinstance(value, Mapping):
            with self._enter_container(value, depth=depth + 1, seen=seen):
                result: dict[str, Any] = {}
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise self._invalid_condition_error(f"Condition key must be a str, got {type(key).__name__}")
                    result[key] = self._copy_literal(item, depth=depth + 1, seen=seen)
                return result
        if isinstance(value, (list, tuple)):
            with self._enter_container(value, depth=depth + 1, seen=seen):
                return [self._copy_literal(item, depth=depth + 1, seen=seen) for item in value]
        return value
