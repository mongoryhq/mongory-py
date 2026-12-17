"""Optional Pythonic expression builder (`F` and `Q`) for Mongory queries.

Builds standard, JSON-serializable MongoDB-style condition dictionaries using
Python operators (`==`, `!=`, `>`, `>=`, `<`, `<=`, `&`, `|`, `~`):

```python
import mongory
from mongory.q import F, Q, nor

rule = (
    (F.active == True)
    & (F.age >= 18) & (F.age < 65)
    & (F.tags.in_(["py", "go"]) | F.name.regex(r"^A", "i"))
    & ~Q(status="banned")
)

matcher = mongory.Matcher(rule)  # Expr implements Mapping[str, Any]
payload = rule.to_dict()         # portable JSON dict for DB / JS / Go
```
"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any


def _escape_segment(segment: str) -> str:
    return segment.replace(".", r"\.")


def _as_dict(cond: Mapping[str, Any] | Expr | None) -> dict[str, Any] | None:
    if cond is None:
        return None
    if isinstance(cond, Expr):
        return cond.to_dict()
    if isinstance(cond, Mapping):
        return copy.deepcopy(dict(cond))
    raise TypeError(f"Expected Mapping, Expr, or None; got {type(cond).__name__}")


def _is_pure_op_map(val: Any) -> bool:
    return (
        isinstance(val, dict)
        and len(val) > 0
        and all(
            isinstance(k, str) and k.startswith("$") and k not in ("$regex", "$options")
            for k in val
        )
    )


def _maps_compatible(a: dict[str, Any], b: dict[str, Any]) -> bool:
    for k, bv in b.items():
        if k in a and a[k] != bv:
            return False
    return True


def _append_unique(items: list[dict[str, Any]], doc: dict[str, Any]) -> None:
    for existing in items:
        if existing == doc:
            return
    items.append(doc)


def _flatten_and(out: list[dict[str, Any]], cond: dict[str, Any] | None) -> None:
    if not cond:
        return
    if "$and" not in cond or not isinstance(cond["$and"], list) or not all(
        item is None or isinstance(item, dict) for item in cond["$and"]
    ):
        out.append(cond)
        return
    if len(cond) > 1:
        out.append({k: v for k, v in cond.items() if k != "$and"})
    for sub in cond["$and"]:
        _flatten_and(out, sub)


def _flatten_or(out: list[dict[str, Any]], cond: dict[str, Any] | None) -> bool:
    if cond is None:
        return False
    if len(cond) == 0:
        return True
    if (
        len(cond) == 1
        and "$or" in cond
        and isinstance(cond["$or"], list)
        and all(item is None or isinstance(item, dict) for item in cond["$or"])
    ):
        for sub in cond["$or"]:
            if _flatten_or(out, sub):
                return True
        return False
    _append_unique(out, copy.deepcopy(cond))
    return False


class Expr(Mapping[str, Any]):
    """Immutable, composable query expression implementing `Mapping[str, Any]`.

    Can be passed directly to `mongory.Matcher(expr)`, `mongory.compile(expr)`,
    or serialized via `expr.to_dict()`.
    """

    __slots__ = ("_doc",)

    def __init__(self, doc: Mapping[str, Any] | None = None) -> None:
        self._doc: dict[str, Any] = copy.deepcopy(dict(doc)) if doc is not None else {}

    def to_dict(self) -> dict[str, Any]:
        """Return a fresh copy of the underlying MongoDB-style condition dict."""
        return copy.deepcopy(self._doc)

    def __getitem__(self, key: str) -> Any:
        return self._doc[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._doc)

    def __len__(self) -> int:
        return len(self._doc)

    def __repr__(self) -> str:
        return f"Expr({self._doc!r})"

    def __and__(self, other: Mapping[str, Any] | Expr) -> Expr:
        if not isinstance(other, (Mapping, Expr)):
            return NotImplemented
        return and_(self, other)

    def __rand__(self, other: Mapping[str, Any]) -> Expr:
        if not isinstance(other, Mapping):
            return NotImplemented
        return and_(other, self)

    def __or__(self, other: Mapping[str, Any] | Expr) -> Expr:
        if not isinstance(other, (Mapping, Expr)):
            return NotImplemented
        return or_(self, other)

    def __ror__(self, other: Mapping[str, Any]) -> Expr:
        if not isinstance(other, Mapping):
            return NotImplemented
        return or_(other, self)

    def __invert__(self) -> Expr:
        return not_(self)


def Q(condition: Mapping[str, Any] | Expr | None = None, /, **equals: Any) -> Expr:
    """Wrap a dict condition or keyword equality clauses into a composable `Expr`.

    Examples:
        Q(active=True, role="admin")
        Q({"age": {"$gte": 18}}) & ~Q(banned=True)
    """
    parts: list[Mapping[str, Any] | Expr | None] = []
    if condition is not None:
        parts.append(condition)
    if equals:
        parts.append(equals)
    if not parts:
        return Expr({})
    if len(parts) == 1:
        doc = _as_dict(parts[0])
        return Expr(doc)
    return and_(*parts)


def and_(*conditions: Mapping[str, Any] | Expr | None) -> Expr:
    """Combine conditions with normalized `$and` semantics without mutating inputs."""
    flat: list[dict[str, Any]] = []
    for cond in conditions:
        _flatten_and(flat, _as_dict(cond))

    merged: dict[str, Any] = {}
    conflicts: list[dict[str, Any]] = []
    for clause in flat:
        for k, sv in clause.items():
            if k not in merged:
                merged[k] = sv
                continue
            dv = merged[k]
            if dv == sv and type(dv) is type(sv):
                continue
            if _is_pure_op_map(dv) and _is_pure_op_map(sv) and _maps_compatible(dv, sv):
                merged[k] = {**dv, **sv}
                continue
            _append_unique(conflicts, {k: sv})

    if not conflicts:
        return Expr(merged)
    if not merged and len(conflicts) == 1:
        return Expr(conflicts[0])
    merged["$and"] = conflicts
    return Expr(merged)


def or_(*conditions: Mapping[str, Any] | Expr | None) -> Expr:
    """Combine conditions with normalized `$or` semantics (`{}` absorbs; empty is fail-closed)."""
    branches: list[dict[str, Any]] = []
    for cond in conditions:
        if _flatten_or(branches, _as_dict(cond)):
            return Expr({})
    if not branches:
        return Expr({"$or": []})
    if len(branches) == 1:
        return Expr(branches[0])
    return Expr({"$or": branches})


def nor(*conditions: Mapping[str, Any] | Expr | None) -> Expr:
    """Combine conditions with normalized `$nor` semantics."""
    branches: list[dict[str, Any]] = []
    for cond in conditions:
        if _flatten_or(branches, _as_dict(cond)):
            return Expr({"$nor": [{}]})
    return Expr({"$nor": branches})


def not_(condition: Mapping[str, Any] | Expr | None = None) -> Expr:
    """Negate a condition with `$not`."""
    doc = _as_dict(condition)
    return Expr({"$not": doc if doc is not None else {}})


class FieldRef:
    """Represents a field path built via `F.age`, `F.user.city`, `F['a.b']`, or `F.tags[0]`."""

    __slots__ = ("_segments",)

    def __init__(self, segments: tuple[str, ...]) -> None:
        self._segments = segments

    @property
    def path(self) -> str:
        return ".".join(self._segments)

    def __repr__(self) -> str:
        return f"FieldRef({self.path!r})"

    def __getattr__(self, name: str) -> FieldRef:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return FieldRef((*self._segments, _escape_segment(name)))

    def __getitem__(self, key: str | int) -> FieldRef:
        if isinstance(key, int) and not isinstance(key, bool):
            return FieldRef((*self._segments, str(key)))
        if isinstance(key, str) and key:
            return FieldRef((*self._segments, _escape_segment(key)))
        raise KeyError(f"Field segment must be a non-empty str or int, got {key!r}")

    def _op(self, op_name: str, value: Any) -> Expr:
        return Expr({self.path: {op_name: value}})

    def eq(self, value: Any) -> Expr:
        return self._op("$eq", value)

    def ne(self, value: Any) -> Expr:
        return self._op("$ne", value)

    def gt(self, value: Any) -> Expr:
        return self._op("$gt", value)

    def gte(self, value: Any) -> Expr:
        return self._op("$gte", value)

    def lt(self, value: Any) -> Expr:
        return self._op("$lt", value)

    def lte(self, value: Any) -> Expr:
        return self._op("$lte", value)

    def __eq__(self, other: Any) -> Expr:  # type: ignore[override]
        return self.eq(other)

    def __ne__(self, other: Any) -> Expr:  # type: ignore[override]
        return self.ne(other)

    def __gt__(self, other: Any) -> Expr:
        return self.gt(other)

    def __ge__(self, other: Any) -> Expr:
        return self.gte(other)

    def __lt__(self, other: Any) -> Expr:
        return self.lt(other)

    def __le__(self, other: Any) -> Expr:
        return self.lte(other)

    def in_(self, values: Iterable[Any]) -> Expr:
        return self._op("$in", list(values))

    def nin(self, values: Iterable[Any]) -> Expr:
        return self._op("$nin", list(values))

    def exists(self, flag: bool = True) -> Expr:
        return self._op("$exists", flag)

    def present(self, flag: bool = True) -> Expr:
        return self._op("$present", flag)

    def size(self, cond: int | Mapping[str, Any] | Expr) -> Expr:
        val = cond.to_dict() if isinstance(cond, Expr) else cond
        return self._op("$size", val)

    def elem_match(self, cond: Mapping[str, Any] | Expr) -> Expr:
        doc = _as_dict(cond)
        return self._op("$elemMatch", doc if doc is not None else {})

    def every(self, cond: Mapping[str, Any] | Expr) -> Expr:
        doc = _as_dict(cond)
        return self._op("$every", doc if doc is not None else {})

    def regex(self, pattern: str | re.Pattern[str], options: str | None = None) -> Expr:
        op_map: dict[str, Any] = {"$regex": pattern}
        if options:
            op_map["$options"] = options
        return Expr({self.path: op_map})

    def op(self, operator: str, value: Any) -> Expr:
        """Build a custom operator clause `{path: {operator: value}}`."""
        return self._op(operator, value)


class _FieldRoot:
    """Root proxy for constructing field references via `F.field` or `F['a.b']`."""

    __slots__ = ()

    def __getattr__(self, name: str) -> FieldRef:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return FieldRef((_escape_segment(name),))

    def __getitem__(self, key: str) -> FieldRef:
        if isinstance(key, str) and key:
            return FieldRef((_escape_segment(key),))
        raise KeyError(f"Top-level field name must be a non-empty str, got {key!r}")


F = _FieldRoot()

__all__ = [
    "Expr",
    "FieldRef",
    "F",
    "Q",
    "and_",
    "or_",
    "nor",
    "not_",
]
