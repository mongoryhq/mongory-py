# mongory-py

[![PyPI](https://img.shields.io/pypi/v/mongory)](https://pypi.org/project/mongory/)
[![API Docs](https://img.shields.io/badge/API%20Docs-pdoc-blue)](https://mongoryhq.github.io/mongory-py/)
[![CI](https://github.com/mongoryhq/mongory-py/actions/workflows/ci.yml/badge.svg)](https://github.com/mongoryhq/mongory-py/actions/workflows/ci.yml)
[![mongory-spec](https://github.com/mongoryhq/mongory-py/actions/workflows/spec-conformance.yml/badge.svg)](https://github.com/mongoryhq/mongory-py/actions/workflows/spec-conformance.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Zero-dependency, C99-backed in-memory MongoDB-style query and rule engine for Python**, powered by [`mongory-core`](https://github.com/mongoryhq/mongory-core) with built-in `explain` / `trace` debugging and cross-language parity via [`mongory-spec`](https://github.com/mongoryhq/mongory-spec).

**[Try the Interactive Playground & Visual Explain/Trace Debugger ↗](https://mongoryhq.github.io/mongory-central/?ref=mongory-py-readme)**

[![Mongory Playground & Visual Trace](https://mongoryhq.github.io/mongory-central/playground-trace.png)](https://mongoryhq.github.io/mongory-central/?ref=mongory-py-readme)

> **Ecosystem:** [Playground](https://mongoryhq.github.io/mongory-central/?ref=mongory-py-readme) · [`mongory-go` (Go)](https://github.com/mongoryhq/mongory-go) · [`mongory-js` (TypeScript/JS)](https://github.com/mongoryhq/mongory-js) · [`mongory-rb` (Ruby)](https://github.com/mongoryhq/mongory-rb) · [`mongory-core` (C99)](https://github.com/mongoryhq/mongory-core) · [`mongory-spec`](https://github.com/mongoryhq/mongory-spec)

## Installation

```bash
pip install mongory
```

The package requires Python `3.10+` and ships precompiled wheels for Linux (`x86_64`/`aarch64`, glibc and musl), macOS (Intel and Apple Silicon), and Windows AMD64 with zero runtime Python dependencies and full PEP 561 `.pyi` type stubs.

## Quick Start

```python
import re
import mongory
from mongory import op

users = [
    {"name": "Ann", "age": 30, "tags": ["py", "go"], "active": True},
    {"name": "Bob", "age": 15, "tags": ["ruby"], "active": True},
    {"name": "Cid", "age": 42, "tags": ["py", "c"], "active": False},
]

# 1. One-shot matching
is_adult = mongory.match({"age": {op.GTE: 18}}, users[0])  # True

# 2. Compile once, reuse across collections / streams
matcher = mongory.compile(
    {
        "active": True,
        op.OR: [
            {"tags": "py"},
            {"name": re.compile(r"^b", re.IGNORECASE)},
        ],
    }
)

matched = list(matcher.filter(users))        # [Ann, Bob]
top1 = list(matcher.filter(users, limit=1))  # [Ann]
first = matcher.find_one(users)              # Ann
total = matcher.count(users)                 # 2

# Matcher implements __call__ and __contains__:
via_builtin = list(filter(matcher, users))   # [Ann, Bob]
is_match = users[0] in matcher               # True
```

### Pythonic Workflows: `mongory.q`, Composition, Pydantic v2 & `attr_access`

- **Expression builder (`mongory.q`) & matcher composition (`&`, `|`, `~`)**: write Pythonic rules with `F` / `Q` and still serialize to portable JSON dicts via `.to_dict()`, or compose compiled `Matcher` instances while preserving their options:

```python
import mongory
from mongory.q import F, Q

rule = (
    Q(active=True)
    & (F.age >= 18) & (F.age < 65)
    & (F.tags.in_(["py", "go"]) | F.name.regex(r"^A", "i"))
    & ~Q(status="banned")
)

base = mongory.Matcher(rule)
vip_only = base & mongory.Matcher({"role": "vip"})
matched = [u for u in users if u in vip_only]
portable_json = rule.to_dict()  # share with DB / JS / Go
```

- **Zero-dependency Pydantic v2 / FastAPI & `compile_json`**: use `mongory.Matcher` directly as a Pydantic v2 field type (invalid queries surface as `ValidationError` / HTTP `422` at parse time) or decode standalone JSON with `compile_json`:

```python
from pydantic import BaseModel
import mongory

class AlertRule(BaseModel):
    name: str
    condition: mongory.Matcher

rule = AlertRule.model_validate_json('{"name": "adults", "condition": {"age": {"$gte": 18}}}')
rule.condition(users[0])  # compiled C99 matcher ready to run

m = mongory.compile_json('{"age": {"$gte": 18}, "active": true}')
```

- **Plain objects, `SimpleNamespace` & safe `attr_access`**: `dict`, `@dataclass`, `SimpleNamespace`, and Pydantic v2 models work out of the box. For ORM models or plain Python classes, pass `attr_access=True` (or `field_resolvers={User: mongory.attr_resolver()}`) — `_`-prefixed private and dunder attributes are blocked by default. See [docs/guide.md](docs/guide.md) for the full API reference.

## Why Mongory? (and When Not to Use It)

- **Use Mongory when**: filter/routing rules come from JSON/DB/config/API, need identical semantics across Python + TS/Go/Ruby services, or need `explain()` / `trace()` to show why a record failed.
- **Don't use Mongory when**: your filter is a simple static list comprehension hardcoded in Python, or when you need a full aggregation pipeline (`$group`, `$lookup`, `$project`).
- **Python ergonomics built in**: immune to Python's `bool <: int` trap (`True != 1`, `False != 0`), zero-dep Pydantic v2 / FastAPI `Matcher` schema hook, `compile_json`, `in` / `&` / `|` / `~` matcher protocols, optional `mongory.q` (`F` / `Q`) expression builder, `mongory.Engine(...)` presets, `attr_access=True`, and `dict` / `dataclass` / `SimpleNamespace` / Pydantic (`model_dump`) / `fields` / `field_resolvers` / `converters` inputs.
- **Differences from MongoDB**: Mongory is MongoDB-style, not MongoDB-compatible. A nested object condition matches a subset of fields (use `$eq` for an exact document), several comparisons on one array field must hold for the same element, and negative indexes count from the end of an array. `$every`, `$present`, field-level `$and`/`$or`/`$nor`, and `$size` with operators are Mongory extensions. Full list with examples: [Differences from MongoDB](https://github.com/mongoryhq/mongory-spec/blob/main/docs/mongodb-differences.md).

## Benchmark Snapshot

Measured on Apple M3 (macOS arm64, Python `3.14.5`, `10,000` records x 20 rounds; full monomorphic & polymorphic tables in [docs/performance.md](docs/performance.md)):

| Case (Monomorphic) | `plain_fast` | `plain_safe` | `mongory` (C99) | `mongoquery` (`1.4.3`) | `mongory` vs `mongoquery` |
|---|---:|---:|---:|---:|---:|
| `simple` (`age >= 18`) | `139.9 ns` | `242.5 ns` | `86.8 ns` | `1,543.1 ns` | **17.8x faster** |
| `or` (`age >= 18` or `status == "active"`) | `157.2 ns` | `303.1 ns` | `123.3 ns` | `2,722.4 ns` | **22.1x faster** |
| `in_array_field` (`tags $in ["go", "rust"]`) | `238.5 ns` | `303.8 ns` | `140.8 ns` | `2,213.3 ns` | **15.7x faster** |
| `large_in_500` (`name $in [500 items]`) | `80.3 ns` | `215.4 ns` | `111.6 ns` | `258,170.1 ns` | **2,314x faster** |

## Debugging with `explain` & `trace`

Sibling conditions are automatically cost-sorted so cheap `$eq`/`$exists`/`$in` checks short-circuit before `$regex` or array scans:

```python
matcher = mongory.compile({
    "name": {op.REGEX: "^A"},
    "age": {op.GTE: 18},
    "active": True,
})

print(matcher.explain())

matched, trace_str = matcher.trace({"name": "Bob", "age": 15, "active": False})
print(matched)    # False
print(trace_str)

# Or retrieve unified snake_case dicts (status: "pass" | "fail" | "skip") for logging / UIs:
plan_tree = matcher.explain_tree()
matched, trace_tree = matcher.trace_tree({"name": "Bob", "age": 15, "active": False})
```

## Reusable `Engine`, Custom Operators & Converters

Configure converters, custom operators, and safety budgets once on a reusable `mongory.Engine` (per-compile, with zero global mutable state):

```python
import mongory
from mongory import op


class Money:
    def __init__(self, currency: str, amount: int) -> None:
        self.currency = currency
        self.amount = amount


def compile_money_gte(target: Money):
    if not isinstance(target, Money):
        raise ValueError("$moneyGte requires Money")
    return lambda val, exists: (
        exists
        and isinstance(val, Money)
        and val.currency == target.currency
        and val.amount >= target.amount
    )


engine = mongory.Engine(
    converters={set: sorted},
    operators={"$moneyGte": compile_money_gte},
    max_depth=32,
    max_nodes=1024,
)

matcher = engine.compile(
    {"price": {"$moneyGte": Money("USD", 100)}, "tags": {op.IN: ["vip"]}}
)
print(matcher.match({"price": Money("USD", 150), "tags": {"vip", "new"}}))  # True
```

`dict`, `Mapping`, `@dataclass`, `types.SimpleNamespace`, and Pydantic v2 models (`model_dump()`) work out of the box; plain classes/ORMs can opt into `attr_access=True` / `attr_resolver()`, while `NamedTuple`, `IntEnum`, `StrEnum`, and custom types can be mapped symmetrically via `converters` or queried lazily via `fields` / `field_resolvers` (using `mongory.MISSING`).

## Guides, Development & Benchmarks

- [API Guide](docs/guide.md) — `Engine`, `compile_json`, Pydantic v2 `Matcher` fields, `mongory.q` (`F`/`Q`), `in`/`&`/`|`/`~` protocols, `attr_access`, `converters`/`fields`/`field_resolvers`, custom `operators`, unified `explain_tree`/`trace_tree` schema, and exceptions
- [Performance & Benchmarks](docs/performance.md) — full monomorphic & polymorphic tables vs `mongoquery` and plain Python

```bash
python3 scripts/build_ext.py
MONGORY_SPEC_DIR=../mongory-spec python3 -m unittest discover -s tests -v
python3 scripts/bench.py
```

## Security & Untrusted Input

- **Engine protections**: Pure in-memory C99 evaluation (no SQL, no `$where`/`eval`), arena memory pool limits, and configurable `max_depth` (default `64`) / `max_nodes` (default `4096`) compile budgets.
- **Application responsibility**: When accepting query conditions from untrusted callers, validate scalar types (to prevent operator injection such as `{"$ne": None}`), allowlist queryable fields, and restrict untrusted `$regex` patterns (Python `re` uses backtracking).

## License

MIT
