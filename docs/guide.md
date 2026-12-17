# mongory-py API Guide

This guide covers the full public API of `mongory` (Python): `compile`, `match`, reusable `Engine` presets, `Matcher` methods, supported Python data types and `converters`, custom `operators`, unified `explain_tree` / `trace_tree` schemas, and exceptions.

> Tip: Prefer `import mongory` and call `mongory.compile(...)` (rather than `from mongory import compile`) so you do not shadow Python's built-in `compile()`.

## Entrypoints

### `mongory.compile` & `mongory.match`

```python
import mongory
from mongory import op

# Compile once and reuse across collections / streams
m = mongory.compile(
    {"age": {op.GTE: 18}, "status": {op.IN: ["active", "trial"]}},
    max_depth=32,
    max_nodes=1024,
)

# One-shot check
ok = mongory.match({"age": {op.GTE: 18}}, {"age": 21})

# Compile directly from raw JSON string / bytes
m_json = mongory.compile_json('{"age": {"$gte": 18}, "active": true}')
```

### Zero-Dependency Pydantic v2 / FastAPI Integration

`mongory.Matcher` implements `__get_pydantic_core_schema__` (with zero runtime dependency on Pydantic). You can use `mongory.Matcher` directly as a field type on Pydantic v2 models and FastAPI request bodies:

```python
from pydantic import BaseModel
import mongory

class AlertRule(BaseModel):
    name: str
    condition: mongory.Matcher

# Validates & compiles at parse time (bad operators -> Pydantic ValidationError / HTTP 422)
rule = AlertRule.model_validate_json('{"name": "adults", "condition": {"age": {"$gte": 18}}}')
rule.condition(user)      # compiled C99 matcher ready to run
rule.model_dump_json()    # serializes back to JSON cleanly
```

### Reusable `mongory.Engine`

Use `mongory.Engine` to bundle `converters`, `fields`, `field_resolvers`, `operators`, `max_depth`, and `max_nodes` once and reuse them across many rules. Individual `engine.compile(...)` / `engine.match(...)` calls can override or extend the preset without mutating the engine:

```python
import mongory

engine = mongory.Engine(
    converters={set: sorted},
    operators={"$even": lambda arg: (lambda val, exists: exists and isinstance(val, int) and not isinstance(val, bool) and (val % 2 == 0) == bool(arg))},
    max_depth=32,
    max_nodes=1024,
)

rule_a = engine.compile({"count": {"$even": True}})
rule_b = engine.compile({"tags": {"$in": ["vip"]}}, max_nodes=256)
matched = engine.match({"tags": {"$in": ["vip"]}}, {"tags": {"vip", "beta"}})
```

`max_depth` (default `64`) and `max_nodes` (default `4096`) are applied per-compile inside `mongory-core` without mutating process-global limits. Pass `0` to disable a limit.

## `Matcher` Methods

| Method / Property | Behavior |
|---|---|
| `matcher.match(record)` / `matcher(record)` | Returns `bool` (also works directly with built-in `filter(matcher, records)`) |
| `record in matcher` | Membership protocol (`__contains__`), alias for `matcher.match(record)` |
| `m1 & m2`, `m1 \| m2`, `~m1` | Composes `Matcher`s (or plain `dict`s) into a new compiled `Matcher` (`$and` / `$or` / `$not`), preserving compile options |
| `matcher.filter(records, *, limit=None)` | Lazily yields matching items from any `Iterable[T]` |
| `matcher.filter_list(records, *, limit=None)` | Eagerly returns `list[T]` (optional `limit`) |
| `matcher.find_one(records)` | Returns first matching item or `None` |
| `matcher.any(records)` | Returns `True` on the first match |
| `matcher.count(records)` | Counts matching items |
| `matcher.condition` | Normalized condition `dict` |
| `matcher.explain()` | Formatted cost-sorted execution plan `str` |
| `matcher.explain_tree()` | Structured `dict` following the unified `snake_case` schema |
| `matcher.trace(record)` | Returns `(matched: bool, trace_text: str)` |
| `matcher.trace_tree(record)` | Returns `(matched: bool, trace_node: dict)` |
| `repr(matcher)` | Readable summary, e.g. `Matcher({'age': {'$gte': 18}})` |

## Supported Python Data Types & `converters`

Out of the box, `mongory` supports:
- `dict` and any `collections.abc.Mapping`
- `list`, `tuple`
- `@dataclass` instances and `types.SimpleNamespace`
- Pydantic v2 models (via `model_dump()` duck-typing)
- `str`, `int`, `float`, `bool`, `None` (`bool` is strictly distinct from `int`: `True != 1`, `False != 0`)
- `re.Pattern` (precompiled regexes) in conditions; string `$regex` patterns are validated fail-fast at compile time with `re.compile`

For plain Python classes or ORM models (SQLAlchemy, Django), pass `attr_access=True` (or scope to specific classes with `field_resolvers={User: mongory.attr_resolver()}`): public attributes are read lazily via `getattr()` while `_`-prefixed private and dunder attributes (such as `__class__`) are blocked by default.

For domain objects or built-in subclasses (`NamedTuple`, `IntEnum`, `StrEnum`, `defaultdict`, `set`, `Decimal`, `UUID`, `datetime`), register `converters={Type: fn}`:

```python
from datetime import datetime
from enum import StrEnum
from typing import NamedTuple
from uuid import UUID
import mongory

class Role(StrEnum):
    ADMIN = "admin"
    USER = "user"

class Point(NamedTuple):
    x: int
    y: int

engine = mongory.Engine(
    converters={
        UUID: str,
        datetime: lambda dt: dt.timestamp(),
        Role: str,
        Point: lambda p: {"x": p.x, "y": p.y},
    }
)
```

Converters run symmetrically at both compile time and match time (including built-in subclasses such as `NamedTuple`, `IntEnum`, and `StrEnum`). Custom `operators` still receive the raw unconverted Python value.

## Virtual Fields (`fields`) & Dynamic Field Resolvers (`field_resolvers`)

To query derived attributes or ORM/domain objects lazily without converting the whole object into a `dict`, pass `fields`, `field_resolvers`, or both (using `mongory.MISSING` to signal an absent field):

```python
import mongory

engine = mongory.Engine(
    fields={
        "total": lambda order: order.unit_price * order.qty,
    },
    field_resolvers={
        UserModel: lambda user, key: getattr(user, key, mongory.MISSING),
    },
)

m = engine.compile({"status": "active", "total": {"$gte": 100}})
```

Lookup precedence at match time:
1. **`converters`** (value transformation): runs first on explicitly registered value types (`UUID`, `Decimal`, `Enum`, `NamedTuple`, etc.).
2. **`fields`** (virtual field getters): O(1) lookup by field name; returning `mongory.MISSING` marks the field absent without falling through.
3. **`field_resolvers`** (per-type dynamic lookup): runs lazily on matching object types without triggering `model_dump()` or full `dict` copies; returning `mongory.MISSING` falls through to the next resolver or backing mapping.
4. **Native mapping / dataclass / Pydantic lookup**: fallback for standard fields.

> Note: Pure `field_resolvers` objects (without a backing `dict`) are intended for field-path queries (such as `{"user.role": "admin"}` or `{"user": {"$present": True}}`). If you need exact whole-document `$eq` against a dict literal, register a `converters` entry to materialize the object as a `dict`.

## Custom Operators

Custom operator names must start with `$` and cannot override any of the 18 built-in operators or `$options` (doing so raises `InvalidOptionError`).

Each compiler callable receives the raw condition argument once at compile time and returns a predicate `(value, exists) -> bool`:

```python
def compile_divisible(divisor: int):
    if not isinstance(divisor, int) or isinstance(divisor, bool) or divisor == 0:
        raise ValueError("$divisibleBy requires a non-zero int")
    return lambda val, exists: (
        exists
        and isinstance(val, int)
        and not isinstance(val, bool)
        and val % divisor == 0
    )

m = mongory.compile(
    {"score": {"$divisibleBy": 5}},
    operators={"$divisibleBy": compile_divisible},
)
```

## Operator Constants (`mongory.op`)

`from mongory import op` provides constants for all 18 operators plus `$options`:
`EQ`, `NE`, `GT`, `GTE`, `LT`, `LTE`, `IN`, `NIN`, `EXISTS`, `PRESENT`, `AND`, `OR`, `NOR`, `NOT`, `ELEM_MATCH`, `EVERY`, `SIZE`, `REGEX`, `OPTIONS`.

## Expression Builder (`mongory.q`)

For hand-written Python queries, the optional `mongory.q` module provides `F`, `Q`, `and_`, `or_`, `nor`, and `not_`. Expressions implement `Mapping[str, Any]` (so they pass straight into `Matcher` / `compile`) and serialize to standard JSON dicts via `.to_dict()`:

```python
import mongory
from mongory.q import F, Q

rule = (
    F.active.eq(True)
    & (F.age >= 18) & (F.age < 65)
    & (F.tags.in_(["py", "go"]) | F.name.regex(r"^A", "i"))
    & ~Q(status="banned")
)

matcher = mongory.Matcher(rule)
portable_json = rule.to_dict()  # {"active": {"$eq": True}, "age": {"$gte": 18, "$lt": 65}, ...}
```

Nested paths (`F.user.profile.city`), escaped literal dots (`F["a.b"]`), and array indices (`F.tags[0]`, `F.tags[-1]`) are all supported.

## Explain & Trace Schema

`explain_tree()` and `trace_tree(record)` return JSON-serializable `dict` trees following the cross-language [`mongory-spec` schema](https://github.com/mongoryhq/mongory-spec/blob/main/docs/explain-trace-schema.md) in `snake_case`:

- **Explain fields**: `kind`, `label`, `priority`, `children`, plus optional `order`, `operator`, `field`
- **Trace fields**: all explain fields plus `status` (`"pass"` | `"fail"` | `"skip"`), and optional `exists`, `value`, `value_text`, `detail`

## Exceptions

| Exception | Base | When Raised |
|---|---|---|
| `MongoryError` | `Exception` | Base class for all library errors |
| `InvalidConditionError` | `MongoryError, ValueError` | Unknown `$` operator, invalid argument, invalid `$regex` / `$options` syntax |
| `LimitExceededError` | `InvalidConditionError` | Condition exceeds `max_depth` or `max_nodes` |
| `InvalidOptionError` | `MongoryError, ValueError` | Invalid `converters`, `operators` (e.g. built-in override), or limit option |
