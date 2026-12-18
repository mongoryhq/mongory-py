"""# Mongory (Python)

Zero-dependency, C99-backed in-memory MongoDB-style query & rule engine for Python,
powered by `mongory-core` and verified against `mongory-spec`.

## Quick Start

```python
import re
import mongory
from mongory import op

users = [
    {"name": "Ann", "age": 30, "tags": ["py", "go"], "active": True},
    {"name": "Bob", "age": 15, "tags": ["ruby"], "active": True},
]

# One-shot evaluation
mongory.match({"age": {op.GTE: 18}}, users[0])  # True

# Compile once, reuse across collections / streams
matcher = mongory.compile({
    "active": True,
    op.OR: [{"tags": "py"}, {"name": re.compile(r"^b", re.IGNORECASE)}],
})

matched = list(matcher.filter(users))     # [Ann, Bob]
ok, trace = matcher.trace(users[0])       # PASS / FAIL / SKIP tree
```

## Key Entry Points

- `compile(condition, ...)` — Compile a MongoDB-style dict condition into a reusable `Matcher`.
- `match(condition, record, ...)` — One-shot convenience helper.
- `Matcher` — Compiled matcher with `.match()`, `.filter()`, `.filter_list()`, `.find_one()`, `.any()`, `.count()`, `.explain()`, `.trace()`, `.explain_tree()`, and `.trace_tree()`.
- `mongory.op` — Typo-free operator constants (`op.GTE`, `op.IN`, `op.OR`, `op.ELEM_MATCH`, ...).

Links: [GitHub](https://github.com/mongoryhq/mongory-py) · [Interactive Playground](https://mongoryhq.github.io/mongory-central/?ref=mongory-py-docs) · [Performance Benchmarks](https://github.com/mongoryhq/mongory-py/blob/main/docs/performance.md)
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any, TypeVar

from . import op, operator, q
from ._mongory_ext import CMatcher as _CMatcher
from ._mongory_ext import InvalidConditionError, MongoryError
from ._normalize import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_NODES,
    MISSING,
    CompileContext,
    FieldGetter,
    FieldResolver,
    OperatorCompiler,
    OperatorPredicate,
    attr_resolver,
)
from ._tree import render_explain_tree, render_trace_tree

__version__ = "0.4.0"

T = TypeVar("T")


def _copy_tree(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _copy_tree(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy_tree(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_copy_tree(v) for v in value)
    return value


class InvalidOptionError(MongoryError, ValueError):
    """Raised when compile-time configuration options (converters, operators, limits) are invalid."""


class LimitExceededError(InvalidConditionError):
    """Raised when a query condition exceeds `max_depth` or `max_nodes`."""


class Matcher:
    """Immutable compiled query matcher backed by `mongory-core` (C99)."""

    __slots__ = ("_c_matcher", "_context")

    def __init__(
        self,
        condition: Mapping[str, Any] | None = None,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool = False,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> None:
        ctx = CompileContext(
            converters=converters,
            fields=fields,
            field_resolvers=field_resolvers,
            operators=operators,
            attr_access=attr_access,
            max_depth=max_depth,
            max_nodes=max_nodes,
            invalid_option_error=InvalidOptionError,
            invalid_condition_error=InvalidConditionError,
            limit_exceeded_error=LimitExceededError,
        )
        normalized = ctx.normalize_root(condition)
        self._context = ctx
        self._c_matcher = _CMatcher(normalized, ctx)

    def __repr__(self) -> str:
        return f"Matcher({self._c_matcher.condition!r})"

    def __sizeof__(self) -> int:
        return super().__sizeof__() + sys.getsizeof(self._c_matcher)

    @property
    def condition(self) -> dict[str, Any]:
        """Normalized condition dictionary (a fresh copy; mutating it does not affect the matcher)."""
        return _copy_tree(self._c_matcher.condition)

    def compile_json(
        self,
        raw: str | bytes | bytearray,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> Matcher:
        """Decode a JSON condition string/bytes and compile it using this engine's defaults."""
        parsed = _parse_json_condition(raw)
        return self.compile(
            parsed,
            converters=converters,
            fields=fields,
            field_resolvers=field_resolvers,
            operators=operators,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )

    def match(self, record: Any) -> bool:
        """Return True if `record` satisfies the compiled query condition."""
        return self._c_matcher.match(record)

    def __call__(self, record: Any) -> bool:
        """Callable alias for `match(record)` (usable directly with built-in `filter(matcher, records)`)."""
        return self._c_matcher.match(record)

    def __contains__(self, record: Any) -> bool:
        """Membership protocol alias for `match(record)` (`if user in matcher:`)."""
        return self._c_matcher.match(record)

    def _combine(self, other: Any, operator_key: str, *, reverse: bool = False) -> Matcher:
        if isinstance(other, Matcher):
            other_cond = other.condition
            other_ctx = other._context
        elif isinstance(other, Mapping):
            other_cond = other
            other_ctx = None
        else:
            return NotImplemented  # type: ignore[return-value]

        left_cond = other_cond if reverse else self.condition
        right_cond = self.condition if reverse else other_cond
        branches: list[Any] = []
        for branch in (left_cond, right_cond):
            if isinstance(branch, dict) and len(branch) == 1 and operator_key in branch and isinstance(branch[operator_key], list):
                branches.extend(branch[operator_key])
            else:
                branches.append(branch)

        ctx = self._context
        converters = dict(ctx.converters)
        fields = dict(ctx.fields)
        field_resolvers = dict(ctx.field_resolvers)
        operators = dict(ctx.operators)
        attr_access = ctx.attr_access
        max_depth = ctx.max_depth
        max_nodes = ctx.max_nodes
        if other_ctx is not None:
            converters.update(other_ctx.converters)
            fields.update(other_ctx.fields)
            field_resolvers.update(other_ctx.field_resolvers)
            operators.update(other_ctx.operators)
            attr_access = attr_access or other_ctx.attr_access
            max_depth = max(max_depth, other_ctx.max_depth)
            max_nodes = max(max_nodes, other_ctx.max_nodes)

        return Matcher(
            {operator_key: branches},
            converters=converters or None,
            fields=fields or None,
            field_resolvers=field_resolvers or None,
            operators=operators or None,
            attr_access=attr_access,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )

    def __and__(self, other: Matcher | Mapping[str, Any]) -> Matcher:
        """Combine two matchers or conditions with logical AND (`$and`)."""
        return self._combine(other, "$and")

    def __rand__(self, other: Mapping[str, Any]) -> Matcher:
        """Right-hand logical AND (`dict & matcher`)."""
        return self._combine(other, "$and", reverse=True)

    def __or__(self, other: Matcher | Mapping[str, Any]) -> Matcher:
        """Combine two matchers or conditions with logical OR (`$or`)."""
        return self._combine(other, "$or")

    def __ror__(self, other: Mapping[str, Any]) -> Matcher:
        """Right-hand logical OR (`dict | matcher`)."""
        return self._combine(other, "$or", reverse=True)

    def __invert__(self) -> Matcher:
        """Return a new Matcher negating this condition (`$not`)."""
        ctx = self._context
        return Matcher(
            {"$not": self.condition},
            converters=dict(ctx.converters) or None,
            fields=dict(ctx.fields) or None,
            field_resolvers=dict(ctx.field_resolvers) or None,
            operators=dict(ctx.operators) or None,
            attr_access=ctx.attr_access,
            max_depth=ctx.max_depth,
            max_nodes=ctx.max_nodes,
        )

    def filter(self, records: Iterable[T], *, limit: int | None = None) -> Iterator[T]:
        """Lazily yield matching records from `records` (up to `limit` when specified)."""
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool)):
            raise InvalidOptionError("limit must be an integer or None")
        return self._filter(records, limit)

    def _filter(self, records: Iterable[T], limit: int | None) -> Iterator[T]:
        if limit is not None and limit <= 0:
            return
        yielded = 0
        c_match = self._c_matcher.match
        for item in records:
            if c_match(item):
                yield item
                yielded += 1
                if limit is not None and yielded >= limit:
                    return

    def filter_list(self, records: Iterable[T], *, limit: int | None = None) -> list[T]:
        """Return a list of matching records from `records` (up to `limit` when specified)."""
        return list(self.filter(records, limit=limit))

    def find_one(self, records: Iterable[T]) -> T | None:
        """Return the first matching record from `records`, or `None` if none match."""
        c_match = self._c_matcher.match
        for item in records:
            if c_match(item):
                return item
        return None

    def any(self, records: Iterable[Any]) -> bool:
        """Return True if at least one record in `records` matches."""
        c_match = self._c_matcher.match
        for item in records:
            if c_match(item):
                return True
        return False

    def count(self, records: Iterable[Any]) -> int:
        """Return the number of matching records in `records`."""
        total = 0
        c_match = self._c_matcher.match
        for item in records:
            if c_match(item):
                total += 1
        return total

    def explain_tree(self) -> dict[str, Any]:
        """Return the structured cost-sorted execution plan tree."""
        return self._c_matcher.explain_tree()

    def explain(self) -> str:
        """Return a human-readable execution plan string."""
        return render_explain_tree(self._c_matcher.explain_tree())

    def trace_tree(self, record: Any) -> tuple[bool, dict[str, Any]]:
        """Evaluate `record` and return `(matched, trace_tree_dict)` with pass/fail/skip nodes."""
        tree = self._c_matcher.trace_tree(record)
        matched = tree.get("status") == "pass"
        return (matched, tree)

    def trace(self, record: Any) -> tuple[bool, str]:
        """Evaluate `record` and return `(matched, human_readable_trace_str)`."""
        matched, tree = self.trace_tree(record)
        return (matched, render_trace_tree(tree))

    @classmethod
    def __get_pydantic_core_schema__(cls, _source_type: Any, _handler: Any) -> Any:
        """Zero-dependency Pydantic v2 / FastAPI hook for `field: mongory.Matcher`."""
        from pydantic_core import core_schema

        def _validate(value: Any) -> Matcher:
            if isinstance(value, cls):
                return value
            if isinstance(value, (str, bytes, bytearray)):
                return compile_json(value)
            return cls(value)

        return core_schema.json_or_python_schema(
            json_schema=core_schema.no_info_after_validator_function(cls, core_schema.dict_schema()),
            python_schema=core_schema.union_schema(
                [
                    core_schema.is_instance_schema(cls),
                    core_schema.no_info_plain_validator_function(_validate),
                ]
            ),
            serialization=core_schema.plain_serializer_function_ser_schema(lambda m: m.condition),
        )


class Engine:
    """Reusable compile-scoped configuration preset (`converters`, `fields`, `field_resolvers`, `operators`, `attr_access`, limits)."""

    __slots__ = ("_converters", "_fields", "_field_resolvers", "_operators", "_attr_access", "_max_depth", "_max_nodes")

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
    ) -> None:
        # Validate eagerly at construction time so misconfigurations fail fast.
        ctx = CompileContext(
            converters=converters,
            fields=fields,
            field_resolvers=field_resolvers,
            operators=operators,
            attr_access=attr_access,
            max_depth=max_depth,
            max_nodes=max_nodes,
            invalid_option_error=InvalidOptionError,
            invalid_condition_error=InvalidConditionError,
            limit_exceeded_error=LimitExceededError,
        )
        self._converters = dict(ctx.converters)
        self._fields = dict(ctx.fields)
        self._field_resolvers = dict(ctx.field_resolvers)
        self._operators = dict(ctx.operators)
        self._attr_access = ctx.attr_access
        self._max_depth = ctx.max_depth
        self._max_nodes = ctx.max_nodes

    def __repr__(self) -> str:
        return (
            f"Engine(converters={len(self._converters)}, fields={list(self._fields)}, "
            f"field_resolvers={len(self._field_resolvers)}, operators={list(self._operators)}, "
            f"attr_access={self._attr_access}, max_depth={self._max_depth}, max_nodes={self._max_nodes})"
        )

    def compile(
        self,
        condition: Mapping[str, Any] | None = None,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> Matcher:
        """Compile `condition` using this engine's defaults merged with any per-call overrides."""
        merged_converters: dict[type, Callable[[Any], Any]] | None
        if converters is None:
            merged_converters = self._converters or None
        elif isinstance(converters, Mapping):
            merged_converters = {**self._converters, **converters}
        else:
            merged_converters = converters  # Let CompileContext raise InvalidOptionError

        merged_fields: dict[str, FieldGetter] | None
        if fields is None:
            merged_fields = self._fields or None
        elif isinstance(fields, Mapping):
            merged_fields = {**self._fields, **fields}
        else:
            merged_fields = fields  # Let CompileContext raise InvalidOptionError

        merged_field_resolvers: dict[type, FieldResolver] | None
        if field_resolvers is None:
            merged_field_resolvers = self._field_resolvers or None
        elif isinstance(field_resolvers, Mapping):
            merged_field_resolvers = {**self._field_resolvers, **field_resolvers}
        else:
            merged_field_resolvers = field_resolvers  # Let CompileContext raise InvalidOptionError

        merged_operators: dict[str, OperatorCompiler] | None
        if operators is None:
            merged_operators = self._operators or None
        elif isinstance(operators, Mapping):
            merged_operators = {**self._operators, **operators}
        else:
            merged_operators = operators  # Let CompileContext raise InvalidOptionError

        return Matcher(
            condition,
            converters=merged_converters,
            fields=merged_fields,
            field_resolvers=merged_field_resolvers,
            operators=merged_operators,
            attr_access=self._attr_access if attr_access is None else attr_access,
            max_depth=self._max_depth if max_depth is None else max_depth,
            max_nodes=self._max_nodes if max_nodes is None else max_nodes,
        )

    def compile_json(
        self,
        raw: str | bytes | bytearray,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> Matcher:
        """Decode a JSON condition string/bytes and compile it using this engine's defaults."""
        parsed = _parse_json_condition(raw)
        return self.compile(
            parsed,
            converters=converters,
            fields=fields,
            field_resolvers=field_resolvers,
            operators=operators,
            attr_access=attr_access,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )

    def match(
        self,
        condition: Mapping[str, Any] | None,
        record: Any,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> bool:
        """One-shot compile and evaluate `record` using this engine's configuration."""
        return self.compile(
            condition,
            converters=converters,
            fields=fields,
            field_resolvers=field_resolvers,
            operators=operators,
            attr_access=attr_access,
            max_depth=max_depth,
            max_nodes=max_nodes,
        ).match(record)


def _parse_json_condition(raw: str | bytes | bytearray) -> Mapping[str, Any] | None:
    if not isinstance(raw, (str, bytes, bytearray)):
        raise InvalidConditionError(f"JSON condition must be str, bytes, or bytearray, got {type(raw).__name__}")
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidConditionError(f"Invalid JSON condition: {exc}") from exc
    if parsed is not None and not isinstance(parsed, dict):
        raise InvalidConditionError(f"JSON condition root must be a JSON object or null, got {type(parsed).__name__}")
    return parsed


def compile(
    condition: Mapping[str, Any] | None = None,
    *,
    converters: Mapping[type, Callable[[Any], Any]] | None = None,
    fields: Mapping[str, FieldGetter] | None = None,
    field_resolvers: Mapping[type, FieldResolver] | None = None,
    operators: Mapping[str, OperatorCompiler] | None = None,
    attr_access: bool = False,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> Matcher:
    """Compile a MongoDB-style query condition into a reusable `Matcher`."""
    return Matcher(
        condition,
        converters=converters,
        fields=fields,
        field_resolvers=field_resolvers,
        operators=operators,
        attr_access=attr_access,
        max_depth=max_depth,
        max_nodes=max_nodes,
    )


def compile_json(
    raw: str | bytes | bytearray,
    *,
    converters: Mapping[type, Callable[[Any], Any]] | None = None,
    fields: Mapping[str, FieldGetter] | None = None,
    field_resolvers: Mapping[type, FieldResolver] | None = None,
    operators: Mapping[str, OperatorCompiler] | None = None,
    attr_access: bool = False,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> Matcher:
    """Decode a UTF-8 JSON condition string/bytes and compile it into a reusable `Matcher`."""
    parsed = _parse_json_condition(raw)
    return compile(
        parsed,
        converters=converters,
        fields=fields,
        field_resolvers=field_resolvers,
        operators=operators,
        attr_access=attr_access,
        max_depth=max_depth,
        max_nodes=max_nodes,
    )


def match(
    condition: Mapping[str, Any] | None,
    record: Any,
    *,
    converters: Mapping[type, Callable[[Any], Any]] | None = None,
    fields: Mapping[str, FieldGetter] | None = None,
    field_resolvers: Mapping[type, FieldResolver] | None = None,
    operators: Mapping[str, OperatorCompiler] | None = None,
    attr_access: bool = False,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> bool:
    """One-shot convenience helper: compile `condition` and evaluate `record`."""
    return compile(
        condition,
        converters=converters,
        fields=fields,
        field_resolvers=field_resolvers,
        operators=operators,
        attr_access=attr_access,
        max_depth=max_depth,
        max_nodes=max_nodes,
    ).match(record)


__all__ = [
    "__version__",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_NODES",
    "MISSING",
    "MongoryError",
    "InvalidConditionError",
    "InvalidOptionError",
    "LimitExceededError",
    "OperatorPredicate",
    "OperatorCompiler",
    "FieldGetter",
    "FieldResolver",
    "attr_resolver",
    "Engine",
    "Matcher",
    "compile",
    "compile_json",
    "match",
    "op",
    "operator",
    "q",
]
