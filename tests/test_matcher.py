"""Unit tests for mongory-py Pythonic API, operator constants, extensions, and limits."""

from __future__ import annotations

import dataclasses
import re
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if list((ROOT / "src" / "mongory").glob("_mongory_ext*")):
    sys.path.insert(0, str(ROOT / "src"))

import mongory  # noqa: E402
from mongory import op  # noqa: E402
import mongory.operator as op_alias  # noqa: E402


@dataclasses.dataclass
class UserRecord:
    name: str
    age: int
    tags: list[str]
    active: bool = True


class Money:
    def __init__(self, currency: str, amount: int) -> None:
        self.currency = currency
        self.amount = amount


class TestMongoryPythonAPI(unittest.TestCase):
    def test_operator_constants_and_alias(self) -> None:
        self.assertEqual(op.EQ, "$eq")
        self.assertEqual(op.NE, "$ne")
        self.assertEqual(op.GT, "$gt")
        self.assertEqual(op.GTE, "$gte")
        self.assertEqual(op.LT, "$lt")
        self.assertEqual(op.LTE, "$lte")
        self.assertEqual(op.IN, "$in")
        self.assertEqual(op.NIN, "$nin")
        self.assertEqual(op.EXISTS, "$exists")
        self.assertEqual(op.PRESENT, "$present")
        self.assertEqual(op.AND, "$and")
        self.assertEqual(op.OR, "$or")
        self.assertEqual(op.NOR, "$nor")
        self.assertEqual(op.NOT, "$not")
        self.assertEqual(op.ELEM_MATCH, "$elemMatch")
        self.assertEqual(op.EVERY, "$every")
        self.assertEqual(op.SIZE, "$size")
        self.assertEqual(op.REGEX, "$regex")
        self.assertEqual(op.OPTIONS, "$options")
        self.assertEqual(op_alias.ELEM_MATCH, "$elemMatch")
        self.assertEqual(op_alias.IN, "$in")

        m = mongory.compile(
            {
                "age": {op.GTE: 18, op.LT: 65},
                op.OR: [
                    {"role": {op.IN: ["admin", "editor"]}},
                    {"tags": {op.ELEM_MATCH: {op.EQ: "vip"}}},
                ],
            }
        )
        self.assertTrue(m.match({"age": 30, "role": "admin"}))
        self.assertTrue(m.match({"age": 22, "role": "guest", "tags": ["vip"]}))
        self.assertFalse(m.match({"age": 16, "role": "admin"}))

    def test_collection_helpers_and_callable(self) -> None:
        users = [
            {"name": "Ann", "age": 30, "tags": ("py", "c"), "active": True},
            {"name": "Bob", "age": 15, "tags": ("ruby",), "active": True},
            {"name": "Cid", "age": 42, "tags": ("py", "go"), "active": False},
            {"name": "Dan", "age": 25, "tags": ("py",), "active": True},
        ]
        m = mongory.compile(
            {
                op.AND: [
                    {"active": True},
                    {op.OR: [{"tags": "py"}, {"age": {op.LT: 18}}]},
                ]
            }
        )

        # __call__ works directly with built-in filter()
        self.assertEqual([u["name"] for u in filter(m, users)], ["Ann", "Bob", "Dan"])

        # Lazy iterator filter() + limit
        it = m.filter(users)
        self.assertEqual(next(it)["name"], "Ann")
        self.assertEqual([u["name"] for u in m.filter(users, limit=2)], ["Ann", "Bob"])
        self.assertEqual(m.filter_list(users, limit=0), [])
        self.assertEqual(m.find_one(users), users[0])
        self.assertIsNone(mongory.compile({"age": {op.GT: 100}}).find_one(users))
        self.assertTrue(m.any(users))
        self.assertFalse(mongory.compile({op.OR: []}).any(users))
        self.assertEqual(m.count(users), 3)
        self.assertTrue(mongory.match(None, {"anything": 1}))

    def test_compiled_re_pattern_and_dataclass_records(self) -> None:
        m = mongory.compile(
            {
                "name": re.compile(r"^a", re.IGNORECASE),
                "age": {op.GTE: 18},
                "tags": "py",
            }
        )
        self.assertTrue(m.match(UserRecord(name="Alice", age=28, tags=["py", "c"])))
        self.assertFalse(m.match(UserRecord(name="Bob", age=28, tags=["py"])))

    def test_explain_and_trace(self) -> None:
        m = mongory.compile(
            {
                "name": {op.REGEX: "^A"},
                "age": {op.GTE: 18},
                "active": True,
            }
        )
        plan_text = m.explain()
        self.assertIn("Field", plan_text)
        plan_tree = m.explain_tree()
        self.assertEqual(plan_tree["kind"], "and")
        self.assertEqual(plan_tree["label"], "And")
        self.assertEqual(len(plan_tree["children"]), 3)
        leaf_ops = {child["field"]: child["children"][0]["operator"] for child in plan_tree["children"]}
        self.assertEqual(leaf_ops, {"name": "$regex", "age": "$gte", "active": "$eq"})

        rec = {"name": "Bob", "age": 15, "active": False}
        matched, trace_text = m.trace(rec)
        self.assertFalse(matched)
        self.assertIn("[FAIL]", trace_text)
        self.assertIn("[SKIP]", trace_text)

        matched2, trace_tree = m.trace_tree({"name": "Alice", "age": 25, "active": True})
        self.assertTrue(matched2)
        self.assertEqual(trace_tree["status"], "pass")
        self.assertTrue(trace_tree["exists"])
        self.assertEqual(trace_tree["value"], {"name": "Alice", "age": 25, "active": True})

    def test_compile_scoped_converters_and_custom_operators(self) -> None:
        def compile_money_gte(target: Any):
            if not isinstance(target, Money):
                raise ValueError("$moneyGte requires a Money instance")

            def predicate(val: Any, exists: bool) -> bool:
                return (
                    exists
                    and isinstance(val, Money)
                    and val.currency == target.currency
                    and val.amount >= target.amount
                )

            return predicate

        m = mongory.compile(
            {
                "price": {"$moneyGte": Money("USD", 100)},
                "tags": {op.IN: ["sale"]},
            },
            converters={set: sorted},
            operators={"$moneyGte": compile_money_gte},
        )
        self.assertTrue(m.match({"price": Money("USD", 150), "tags": {"sale", "new"}}))
        self.assertFalse(m.match({"price": Money("USD", 80), "tags": {"sale"}}))
        self.assertFalse(m.match({"price": Money("EUR", 200), "tags": {"sale"}}))

        # Without the custom operator registered, $moneyGte is rejected
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile({"price": {"$moneyGte": Money("USD", 100)}})

    def test_limits_cycles_and_error_hierarchy(self) -> None:
        self.assertTrue(issubclass(mongory.InvalidConditionError, mongory.MongoryError))
        self.assertTrue(issubclass(mongory.InvalidConditionError, ValueError))
        self.assertTrue(issubclass(mongory.LimitExceededError, mongory.InvalidConditionError))
        self.assertTrue(issubclass(mongory.InvalidOptionError, mongory.MongoryError))
        self.assertTrue(issubclass(mongory.InvalidOptionError, ValueError))

        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({}, max_depth=0)

        with self.assertRaises(mongory.LimitExceededError):
            mongory.compile({"a.b.c.d": 1}, max_depth=2)

        with self.assertRaises(mongory.LimitExceededError):
            mongory.compile({"a": 1, "b": 2, "c": 3}, max_nodes=2)

        # Single large $in counts as 1 node
        m = mongory.compile({"a": {op.IN: list(range(100))}}, max_nodes=5)
        self.assertTrue(m.match({"a": 42}))

        # Circular condition is rejected
        cyclic: dict[str, Any] = {}
        cyclic["self"] = cyclic
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile(cyclic)

    def test_python_bool_vs_int_isolation(self) -> None:
        # In Python, `True == 1`, `False == 0`, and `isinstance(True, int)` are True.
        # Mongory must strictly distinguish bool and int across all operators and converters.
        self.assertFalse(mongory.match({"a": True}, {"a": 1}))
        self.assertFalse(mongory.match({"a": False}, {"a": 0}))
        self.assertFalse(mongory.match({"a": 1}, {"a": True}))
        self.assertFalse(mongory.match({"a": 0}, {"a": False}))
        self.assertTrue(mongory.match({"a": {op.NE: True}}, {"a": 1}))
        self.assertTrue(mongory.match({"a": {op.NE: 1}}, {"a": True}))
        self.assertFalse(mongory.match({"a": {op.IN: [1, 0]}}, {"a": True}))
        self.assertFalse(mongory.match({"a": {op.IN: [True, False]}}, {"a": 1}))
        self.assertFalse(mongory.match({"a": {op.GTE: 0}}, {"a": True}))
        self.assertFalse(mongory.match({"a": {op.LTE: 1}}, {"a": False}))

        # Registering an `int` converter must NOT convert `bool` values
        class BoxedInt:
            def __init__(self, v: int) -> None:
                self.v = v

        m = mongory.compile(
            {"flag": True, "count": 50},
            converters={
                int: lambda x: x + 1,
                BoxedInt: lambda b: b.v,
            },
        )
        self.assertTrue(m.match({"flag": True, "count": BoxedInt(51)}))
        self.assertFalse(m.match({"flag": 2, "count": BoxedInt(51)}))

    def test_literal_operands_are_not_normalized(self) -> None:
        cond = {"x": {"$eq": {"a.b": 1}}}
        self.assertEqual(mongory.compile(cond).condition, cond)
        self.assertTrue(mongory.match(cond, {"x": {"a.b": 1}}))
        self.assertFalse(mongory.match(cond, {"x": {"a": {"b": 1}}}))
        self.assertTrue(mongory.match({"x": {"$in": [{"a.b": 1}]}}, {"x": {"a.b": 1}}))
        self.assertTrue(mongory.match({"x": {"$nin": [{"a.b": 1}]}}, {"x": {"a": {"b": 1}}}))

    def test_callback_exceptions_propagate(self) -> None:
        class Boom(Exception):
            pass

        def raising_pred(value: Any, exists: bool) -> bool:
            raise Boom("pred")

        m = mongory.compile({"x": {"$boom": 1}}, operators={"$boom": lambda arg: raising_pred})
        with self.assertRaises(Boom):
            m.match({"x": 1})
        with self.assertRaises(Boom):
            m.trace_tree({"x": 1})

        def interrupting_pred(value: Any, exists: bool) -> bool:
            raise KeyboardInterrupt

        m = mongory.compile({"x": {"$stop": 1}}, operators={"$stop": lambda arg: interrupting_pred})
        with self.assertRaises(KeyboardInterrupt):
            m.match({"x": 1})

        def bad_converter(value: Any) -> Any:
            raise Boom("converter")

        m = mongory.compile({"x": 1}, converters={Money: bad_converter})
        with self.assertRaises(Boom):
            m.match({"x": Money("USD", 1)})

        def bad_compiler(arg: Any) -> Any:
            raise Boom("compiler")

        with self.assertRaises(mongory.InvalidConditionError) as ctx:
            mongory.compile({"x": {"$bad": 1}}, operators={"$bad": bad_compiler})
        self.assertIsInstance(ctx.exception.__cause__, Boom)

        with self.assertRaises(mongory.InvalidConditionError) as ctx:
            mongory.match({"s": {"$regex": "("}}, {"s": "x"})
        self.assertIsInstance(ctx.exception.__cause__, re.error)

    def test_matcher_cycles_are_collected(self) -> None:
        import gc
        import weakref

        class Holder:
            matcher: Any = None

        holder = Holder()
        m = mongory.compile({"x": {"$ref": 1}}, operators={"$ref": lambda arg: (lambda v, e: holder is not None)})
        holder.matcher = m
        self.assertTrue(m.match({"x": 1}))
        ref = weakref.ref(holder)
        del holder, m
        gc.collect()
        self.assertIsNone(ref())

    def test_concurrent_matches_with_python_callbacks(self) -> None:
        import threading

        def slow_pred(value: Any, exists: bool) -> bool:
            sum(range(2000))  # give the interpreter a chance to switch threads
            return value == 1

        m = mongory.compile(
            {"x": {"$slow": 1}, "tags": "a"},
            operators={"$slow": lambda arg: slow_pred},
        )
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(300):
                    assert m.match({"x": 1, "tags": ["b", "a"]})
                    assert not m.match({"x": 2, "tags": ["a"]})
                    assert m.trace_tree({"x": 1, "tags": ["a"]})[0]
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "deadlock")
        self.assertEqual(errors, [])

    def test_recursive_reentry_preserves_scratch_pool(self) -> None:
        nested_results: list[bool] = []

        class ReentrantScore:
            def __init__(self, value: int) -> None:
                self.value = value

        m_box: list[mongory.Matcher] = []

        def convert_score(obj: ReentrantScore) -> int:
            nested_results.append(m_box[0].match({"score": 1, "tag": "no"}))
            nested_results.append(m_box[0].match({"score": 9, "tag": "ok"}))
            return obj.value

        m = mongory.compile({"score": {"$gt": 5}, "tag": "ok"}, converters={ReentrantScore: convert_score})
        m_box.append(m)

        for _ in range(3):
            nested_results.clear()
            self.assertTrue(m.match({"score": ReentrantScore(10), "tag": "ok"}))
            self.assertEqual(nested_results, [False, True])
        self.assertTrue(m.match({"score": 7, "tag": "ok"}))

    def test_lossy_scalars_never_compare_equal(self) -> None:
        self.assertFalse(mongory.match({"s": "a\x00b"}, {"s": "a"}))
        self.assertFalse(mongory.match({"n": 2**63}, {"n": 2**63 + 1}))
        self.assertTrue(mongory.match({"n": 2**64}, {"n": 2**64}))
        self.assertTrue(mongory.match({"n": {"$gt": 2**63}}, {"n": 2**70}))

    def test_filter_validates_limit_eagerly_and_condition_is_a_copy(self) -> None:
        m = mongory.compile({"a": {"b": 1}})
        with self.assertRaises(mongory.InvalidOptionError):
            m.filter([], limit="1")  # type: ignore[arg-type]
        m.condition["a"]["b"] = 2
        self.assertEqual(m.condition, {"a": {"b": 1}})

    def test_custom_operator_missing_parent_receives_none_and_false(self) -> None:
        seen: list[tuple[Any, bool]] = []

        def capture_pred(value: Any, exists: bool) -> bool:
            seen.append((value, exists))
            return not exists and value is None

        m = mongory.compile({"a.b": {"$capture": True}}, operators={"$capture": lambda arg: capture_pred})
        self.assertTrue(m.match({}))
        self.assertTrue(m.match({"a": 1}))
        self.assertFalse(m.match({"a": {"b": None}}))
        self.assertEqual(seen, [(None, False), (None, False), (None, True)])

    def test_regex_explain_consistent_before_and_after_match(self) -> None:
        m_str = mongory.compile({"name": {"$regex": "^a"}})
        m_opt = mongory.compile({"name": {"$regex": "^a", "$options": "i"}})
        m_re = mongory.compile({"name": re.compile(r"^a", re.IGNORECASE)})
        for m in (m_str, m_opt, m_re):
            expected_match = m is not m_str
            before_tree = m.explain_tree()
            before_text = m.explain()
            self.assertEqual(before_tree["children"][0]["label"], '$regex("^a")')
            self.assertEqual(before_tree["children"][0]["operator"], "$regex")
            self.assertEqual(m.match({"name": "Alice"}), expected_match)
            self.assertEqual(m.explain_tree(), before_tree)
            self.assertEqual(m.explain(), before_text)
            self.assertIn('$regex("^a")', before_text)
            traced_ok, trace_tree = m.trace_tree({"name": "Alice"})
            self.assertEqual(traced_ok, expected_match)
            self.assertEqual(trace_tree["children"][0]["label"], '$regex("^a")')

    def test_size_combined_with_custom_operator_receives_length(self) -> None:
        seen: list[tuple[Any, bool]] = []

        def check_even(value: Any, exists: bool) -> bool:
            seen.append((value, exists))
            return exists and isinstance(value, int) and value % 2 == 0

        m = mongory.compile(
            {"tags": {"$size": {"$even": True}}},
            operators={"$even": lambda _arg: check_even},
        )
        self.assertTrue(m.match({"tags": ["a", "b"]}))
        self.assertFalse(m.match({"tags": ["a"]}))
        self.assertEqual(seen, [(2, True), (1, True)])

    def test_lone_surrogate_key_is_rejected(self) -> None:
        with self.assertRaises(mongory.InvalidConditionError) as ctx:
            mongory.compile({"\ud800": 1})
        self.assertIsInstance(ctx.exception.__cause__, UnicodeEncodeError)

    def test_trace_tree_blocks_reentrant_match_and_trace(self) -> None:
        holder: list[mongory.Matcher] = []

        def reenter_match(_val: Any, _exists: bool) -> bool:
            holder[0].match({"x": 1})
            return True

        m_match = mongory.compile({"x": {"$re": True}}, operators={"$re": lambda _a: reenter_match})
        holder.append(m_match)
        with self.assertRaises(mongory.MongoryError):
            m_match.trace_tree({"x": 1})

        holder2: list[mongory.Matcher] = []

        def reenter_trace(_val: Any, _exists: bool) -> bool:
            holder2[0].trace_tree({"x": 1})
            return True

        m_trace = mongory.compile({"x": {"$re": True}}, operators={"$re": lambda _a: reenter_trace})
        holder2.append(m_trace)
        with self.assertRaises(mongory.MongoryError):
            m_trace.trace_tree({"x": 1})

    def test_custom_operator_arg_validation_and_limits(self) -> None:
        cyclic: dict[str, Any] = {}
        cyclic["self"] = cyclic
        ops = {"$noop": lambda _arg: (lambda _v, _e: True)}
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile({"x": {"$noop": cyclic}}, operators=ops)

        deep_arg: Any = 1
        for _ in range(10):
            deep_arg = [deep_arg]
        with self.assertRaises(mongory.LimitExceededError):
            mongory.compile({"x": {"$noop": deep_arg}}, operators=ops, max_depth=5)

        deep_cond: dict[str, Any] = {"leaf": 1}
        for _ in range(70):
            deep_cond = {"next": deep_cond}
        m_deep = mongory.compile(deep_cond, max_depth=100)
        rec: dict[str, Any] = {"leaf": 1}
        for _ in range(70):
            rec = {"next": rec}
        self.assertTrue(m_deep.match(rec))

        m_tuple = mongory.compile({"x": {"$noop": ({"a": [1]},)}}, operators=ops)
        cond_copy = m_tuple.condition
        cond_copy["x"]["$noop"][0]["a"].append(2)
        self.assertEqual(m_tuple.condition["x"]["$noop"], ({"a": [1]},))

    def test_sizeof_and_tracemalloc_account_for_native_pools(self) -> None:
        import gc
        import sys
        import tracemalloc

        simple = mongory.compile({"age": {"$gte": 18}})
        large_in = mongory.compile({"name": {"$in": [f"item-{i}" for i in range(500)]}})
        self.assertGreaterEqual(sys.getsizeof(simple), 2048)
        self.assertGreater(sys.getsizeof(large_in), 20_000)

        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        try:
            gc.collect()
            cur0, _ = tracemalloc.get_traced_memory()
            retained = [mongory.compile({"age": {"$gte": 18}}) for _ in range(50)]
            gc.collect()
            cur1, _ = tracemalloc.get_traced_memory()
            self.assertGreater((cur1 - cur0) / len(retained), 2500)

            cond_large = {"name": {"$in": [f"item-{i}" for i in range(500)]}}
            gc.collect()
            cur2, _ = tracemalloc.get_traced_memory()
            retained_large = [mongory.compile(cond_large) for _ in range(20)]
            gc.collect()
            cur3, _ = tracemalloc.get_traced_memory()
            self.assertGreater((cur3 - cur2) / len(retained_large), 80_000)

            del retained
            del retained_large
            gc.collect()
        finally:
            if not was_tracing:
                tracemalloc.stop()

    def test_oversized_scratch_pool_is_evicted_on_release(self) -> None:
        import sys

        matcher = mongory.compile({"items": {"$elemMatch": {"id": 42}}})
        oversized = {"items": [{"id": i + 100} for i in range(8_000)]}

        self.assertFalse(matcher.match(oversized))
        self.assertLess(sys.getsizeof(matcher), 100_000)

        self.assertTrue(matcher.match({"items": [{"id": 42}]}))
        self.assertLess(sys.getsizeof(matcher), 100_000)

    def test_builtin_operator_override_rejected(self) -> None:
        for builtin in ("$eq", "$ne", "$gte", "$in", "$and", "$or", "$nor", "$not", "$regex", "$options"):
            with self.subTest(builtin=builtin):
                with self.assertRaises(mongory.InvalidOptionError):
                    mongory.compile({}, operators={builtin: lambda _arg: (lambda _v, _e: True)})

    def test_regex_syntax_validated_at_compile_time(self) -> None:
        for cond in (
            {"s": {"$regex": "("}},
            {"s": {"$regex": "[", "$options": "i"}},
            {"user.email.$regex": "(unclosed"},
            {"$or": [{"s": {"$regex": "*bad"}}]},
        ):
            with self.subTest(cond=cond):
                with self.assertRaises(mongory.InvalidConditionError) as ctx:
                    mongory.compile(cond)
                self.assertIsInstance(ctx.exception.__cause__, re.error)

        # Literal $eq document containing a "$regex" key is data, not a regex operator
        m_lit = mongory.compile({"doc": {"$eq": {"$regex": "("}}})
        self.assertTrue(m_lit.match({"doc": {"$regex": "("}}))

    def test_converters_apply_to_builtin_subclasses_and_exact_builtins_at_match_time(self) -> None:
        from collections import defaultdict
        from enum import IntEnum
        from typing import NamedTuple

        class Point(NamedTuple):
            x: int
            y: int

        class Color(IntEnum):
            RED = 1
            BLUE = 2

        class TagStr(str):
            pass

        # NamedTuple -> dict works for both top-level and nested records
        m_pt = mongory.compile({"x": 1, "y": {"$gte": 2}}, converters={Point: lambda p: p._asdict()})
        self.assertTrue(m_pt.match(Point(1, 3)))
        self.assertFalse(m_pt.match(Point(1, 1)))

        m_nested_pt = mongory.compile({"pt": Point(1, 2)}, converters={Point: lambda p: p._asdict()})
        self.assertTrue(m_nested_pt.match({"pt": Point(1, 2)}))
        self.assertTrue(m_nested_pt.match({"pt": {"x": 1, "y": 2}}))

        # IntEnum, str subclass, and dict subclass converters fire at match time
        m_enum = mongory.compile({"color": "RED"}, converters={Color: lambda c: c.name})
        self.assertTrue(m_enum.match({"color": Color.RED}))
        self.assertFalse(m_enum.match({"color": Color.BLUE}))

        m_str_sub = mongory.compile({"tag": "prod"}, converters={TagStr: lambda s: s.lower()})
        self.assertTrue(m_str_sub.match({"tag": TagStr("PROD")}))
        self.assertFalse(m_str_sub.match({"tag": "PROD"}))

        m_dd = mongory.compile({"bag": {"k": "v"}}, converters={defaultdict: lambda d: {"k": d["k"]}})
        dd: defaultdict[str, str] = defaultdict(str, {"k": "v", "extra": "ignored"})
        self.assertTrue(m_dd.match({"bag": dd}))

        # Exact builtin converter (str) applies symmetrically on both sides
        m_ci = mongory.compile({"name": "ALICE"}, converters={str: lambda s: s.lower()})
        self.assertTrue(m_ci.match({"name": "Alice"}))
        self.assertFalse(m_ci.match({"name": "Bob"}))

        # Unregistered builtin subclasses still fall back to normal tuple/int behavior
        # even when another converter is registered.
        m_other = mongory.compile({"pt.0": 1, "color": 1}, converters={Money: lambda m: m.amount})
        self.assertTrue(m_other.match({"pt": Point(1, 2), "color": Color.RED}))

    def test_engine_preset_matcher_repr_and_pydantic_duck_typing(self) -> None:
        # Reusable Engine validates eagerly and merges per-call overrides
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.Engine(max_depth=0)

        class BoxNum:
            def __init__(self, n: int) -> None:
                self.n = n

        engine = mongory.Engine(
            converters={BoxNum: lambda b: b.n},
            operators={
                "$moneyGte": lambda target: (
                    lambda val, exists: exists
                    and isinstance(val, Money)
                    and val.currency == target.currency
                    and val.amount >= target.amount
                )
            },
            max_depth=16,
            max_nodes=64,
        )
        self.assertIn("Engine(", repr(engine))
        self.assertIn("$moneyGte", repr(engine))

        m = engine.compile({"price": {"$moneyGte": Money("USD", 100)}, "alt": {"$gte": 50}})
        self.assertIn("Matcher(", repr(m))
        self.assertTrue(m.match({"price": Money("USD", 120), "alt": BoxNum(60)}))
        self.assertFalse(m.match({"price": Money("TWD", 120), "alt": BoxNum(60)}))
        self.assertTrue(engine.match({"alt": 50}, {"alt": BoxNum(50)}))

        # Per-call limit override
        with self.assertRaises(mongory.LimitExceededError):
            engine.compile({"a": {"b": {"c": 1}}}, max_depth=2)

        # Duck-typed Pydantic v2 BaseModel (model_dump) works out of the box
        class FakePydanticUser:
            def __init__(self, name: str, age: int) -> None:
                self.name = name
                self.age = age

            def model_dump(self) -> dict[str, Any]:
                return {"name": self.name, "age": self.age}

        m_user = mongory.compile({"name": "Ann", "age": {op.GTE: 18}})
        self.assertTrue(m_user.match(FakePydanticUser("Ann", 30)))
        self.assertFalse(m_user.match(FakePydanticUser("Bob", 15)))

    def test_fields_and_field_resolvers_with_missing_sentinel(self) -> None:
        from dataclasses import dataclass

        @dataclass
        class Order:
            unit_price: int
            qty: int
            tag: str = "std"

        class LazyModel:
            def __init__(self, attrs: dict[str, Any]) -> None:
                self._attrs = attrs
                self.accessed: list[str] = []
                self.dumped = False

            def model_dump(self) -> dict[str, Any]:
                self.dumped = True
                return dict(self._attrs)

            def get_attr(self, key: str) -> Any:
                self.accessed.append(key)
                return self._attrs.get(key, mongory.MISSING)

        self.assertEqual(repr(mongory.MISSING), "MISSING")

        # 1. Virtual fields on dicts & dataclasses (without losing regular fields)
        m_order = mongory.compile(
            {"total": {op.GTE: 100}, "tag": "vip"},
            fields={"total": lambda o: o.unit_price * o.qty if isinstance(o, Order) else o["unit_price"] * o["qty"]},
        )
        self.assertTrue(m_order.match(Order(unit_price=30, qty=4, tag="vip")))
        self.assertFalse(m_order.match(Order(unit_price=30, qty=2, tag="vip")))
        self.assertTrue(m_order.match({"unit_price": 50, "qty": 2, "tag": "vip"}))

        # 2. Virtual field returning MISSING explicitly hides underlying dict key
        m_hide = mongory.compile(
            {"secret": {op.EXISTS: False}},
            fields={"secret": lambda _rec: mongory.MISSING},
        )
        self.assertTrue(m_hide.match({"secret": "top-secret"}))

        # 3. field_resolvers resolve lazily without triggering eager model_dump()
        engine = mongory.Engine(
            field_resolvers={LazyModel: lambda obj, key: obj.get_attr(key)},
            fields={"full_name": lambda obj: f"{obj._attrs['first']} {obj._attrs['last']}" if isinstance(obj, LazyModel) else mongory.MISSING},
        )
        m_lazy = engine.compile({"status": "active", "full_name": "Ann Lee"})
        rec = LazyModel({"status": "active", "first": "Ann", "last": "Lee", "unused_huge_col": "x" * 1000})
        self.assertTrue(m_lazy.match(rec))
        self.assertFalse(rec.dumped)
        self.assertEqual(rec.accessed, ["status"])

        # Nested object with field_resolver + $present / $eq semantics
        nested = LazyModel({"owner": LazyModel({"role": "admin"})})
        self.assertTrue(engine.match({"owner.role": "admin", "owner": {op.PRESENT: True}}, nested))
        self.assertFalse(engine.match({"owner": {op.EQ: {}}}, nested))
        self.assertFalse(engine.match({"owner": {op.EQ: {"role": "admin"}}}, nested))

        # 4. Callback exceptions inside fields / field_resolvers propagate cleanly
        m_boom_field = mongory.compile({"x": 1}, fields={"x": lambda _r: 1 / 0})
        with self.assertRaises(ZeroDivisionError):
            m_boom_field.match({"x": 1})

        m_boom_resolver = mongory.compile(
            {"x": 1},
            field_resolvers={LazyModel: lambda _r, _k: (_ for _ in ()).throw(RuntimeError("resolver boom"))},
        )
        with self.assertRaisesRegex(RuntimeError, "resolver boom"):
            m_boom_resolver.match(LazyModel({"x": 1}))

        # 5. Option validation rejects malformed fields / field_resolvers
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({}, fields="bad")  # type: ignore[arg-type]
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({}, fields={"": lambda _r: 1})
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({}, fields={"x": 123})  # type: ignore[dict-item]
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({}, field_resolvers="bad")  # type: ignore[arg-type]
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({}, field_resolvers={"not_a_type": lambda _r, _k: 1})  # type: ignore[dict-item]
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.Engine(field_resolvers={LazyModel: "not_callable"})  # type: ignore[dict-item]

    def test_compile_json_and_pydantic_v2_schema_hook(self) -> None:
        # compile_json accepts str, bytes, bytearray, and JSON null
        m1 = mongory.compile_json('{"age": {"$gte": 18}}')
        self.assertTrue(m1.match({"age": 20}))
        self.assertFalse(m1.match({"age": 12}))

        m2 = mongory.compile_json(b'{"status": "active"}')
        self.assertTrue(m2.match({"status": "active"}))
        self.assertTrue(mongory.compile_json(bytearray(b"null")).match({"any": 1}))

        eng = mongory.Engine(max_depth=4)
        self.assertTrue(eng.compile_json('{"a": {"b": 1}}').match({"a": {"b": 1}}))
        with self.assertRaises(mongory.LimitExceededError):
            eng.compile_json('{"a": {"b": {"c": {"d": {"e": 1}}}}}')

        for bad in ("{bad json", "[1, 2, 3]", '"hello"', 123):
            with self.assertRaises(mongory.InvalidConditionError):
                mongory.compile_json(bad)  # type: ignore[arg-type]

        # Test __get_pydantic_core_schema__ via a lightweight fake pydantic_core module
        # (ensuring zero runtime dependency while verifying validate & serialize hooks)
        import sys
        import types

        captured: dict[str, Any] = {}

        fake_cs = types.SimpleNamespace(
            dict_schema=lambda: {"type": "dict"},
            is_instance_schema=lambda cls: {"type": "is-instance", "cls": cls},
            no_info_after_validator_function=lambda fn, schema: {"type": "after", "fn": fn, "schema": schema},
            no_info_plain_validator_function=lambda fn: {"type": "plain", "fn": fn},
            union_schema=lambda choices: {"type": "union", "choices": choices},
            plain_serializer_function_ser_schema=lambda fn: {"type": "ser", "fn": fn},
            json_or_python_schema=lambda **kw: captured.update(kw) or kw,
        )
        fake_mod = types.ModuleType("pydantic_core")
        fake_mod.core_schema = fake_cs  # type: ignore[attr-defined]
        old_mod = sys.modules.get("pydantic_core")
        sys.modules["pydantic_core"] = fake_mod
        try:
            schema = mongory.Matcher.__get_pydantic_core_schema__(mongory.Matcher, None)
            self.assertIn("json_schema", schema)
            validator = schema["python_schema"]["choices"][1]["fn"]
            serializer = schema["serialization"]["fn"]

            compiled_from_dict = validator({"age": {"$gte": 18}})
            self.assertIsInstance(compiled_from_dict, mongory.Matcher)
            self.assertIs(validator(compiled_from_dict), compiled_from_dict)
            self.assertTrue(validator('{"age": {"$gte": 18}}').match({"age": 21}))
            self.assertEqual(serializer(compiled_from_dict), {"age": {"$gte": 18}})

            # Invalid operator raises ValueError subclass (for Pydantic ValidationError / FastAPI 422)
            with self.assertRaises(ValueError):
                validator({"$nope": 1})
        finally:
            if old_mod is None:
                sys.modules.pop("pydantic_core", None)
            else:
                sys.modules["pydantic_core"] = old_mod

    def test_matcher_membership_and_bitwise_composition(self) -> None:
        is_adult = mongory.Matcher({"age": {op.GTE: 18}})
        is_vip = mongory.Matcher({"tags": "vip"})
        is_banned = mongory.Matcher({"banned": True})

        # `in` protocol (__contains__)
        self.assertIn({"age": 25}, is_adult)
        self.assertNotIn({"age": 12}, is_adult)

        # &, |, ~ composition on Matchers and plain dicts
        eligible = (is_adult & is_vip) | ~is_banned
        self.assertIn({"age": 25, "tags": ["vip"], "banned": True}, eligible)
        self.assertIn({"age": 10, "tags": [], "banned": False}, eligible)
        self.assertNotIn({"age": 10, "tags": [], "banned": True}, eligible)

        # Right-hand dict & matcher and dict | matcher
        with_dict_and = {"active": True} & is_adult
        self.assertIn({"active": True, "age": 20}, with_dict_and)
        self.assertNotIn({"active": False, "age": 20}, with_dict_and)

        with_dict_or = {"role": "admin"} | is_adult
        self.assertIn({"role": "admin", "age": 10}, with_dict_or)
        self.assertIn({"role": "user", "age": 20}, with_dict_or)
        self.assertNotIn({"role": "user", "age": 10}, with_dict_or)

        # Composition preserves compile-scoped options (fields / converters)
        m_field = mongory.Matcher({"total": {op.GTE: 100}}, fields={"total": lambda d: d["p"] * d["q"]})
        m_combined = m_field & {"ok": True}
        self.assertIn({"p": 25, "q": 4, "ok": True}, m_combined)
        self.assertNotIn({"p": 25, "q": 3, "ok": True}, m_combined)

        # Unsupported operand returns NotImplemented -> TypeError
        with self.assertRaises(TypeError):
            _ = is_adult & 123  # type: ignore[operator]
        with self.assertRaises(TypeError):
            _ = is_adult | "bad"  # type: ignore[operator]

    def test_simple_namespace_and_safe_attr_access(self) -> None:
        from types import SimpleNamespace

        # 1. SimpleNamespace works out of the box
        ns = SimpleNamespace(name="Ann", age=30, profile=SimpleNamespace(city="Taipei"))
        self.assertTrue(mongory.match({"name": "Ann", "profile.city": "Taipei"}, ns))
        self.assertFalse(mongory.match({"profile.city": "Tokyo"}, ns))

        # 2. Plain Python objects / ORM-style classes with attr_access=True
        class Address:
            def __init__(self, city: str) -> None:
                self.city = city

        class User:
            def __init__(self, name: str, age: int, addr: Address) -> None:
                self.name = name
                self.age = age
                self.address = addr
                self._secret = "hidden"

        u = User("Ann", 30, Address("Taipei"))
        # Without attr_access, plain class does not expose attributes
        self.assertFalse(mongory.match({"name": "Ann"}, u))

        # With attr_access=True, public attributes & nested objects resolve lazily,
        # while private `_` and dunder `__class__` attributes are blocked by default.
        eng = mongory.Engine(attr_access=True)
        m = eng.compile({"name": "Ann", "age": {op.GTE: 18}, "address.city": "Taipei"})
        self.assertIn(u, m)
        self.assertFalse(eng.match({"_secret": "hidden"}, u))
        self.assertFalse(eng.match({"__class__": {op.EXISTS: True}}, u))

        # Scoped attr_resolver with explicit allow_private=True opt-in
        m_priv = mongory.compile(
            {"_secret": "hidden"},
            field_resolvers={User: mongory.attr_resolver(allow_private=True)},
        )
        self.assertTrue(m_priv.match(u))

        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({}, attr_access="yes")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            mongory.attr_resolver(allow_private="yes")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
