"""Edge-case tests for condition normalization, option validation, and tree formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import unittest
from typing import Any

import mongory


class _CustomMapping(Mapping[str, Any]):
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


class _CustomSequence(Sequence[Any]):
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def __getitem__(self, index: Any) -> Any:
        return self._items[index]

    def __len__(self) -> int:
        return len(self._items)


class NormalizeAndEdgeTest(unittest.TestCase):
    def test_invalid_compile_options(self) -> None:
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({"a": 1}, max_depth=0)
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({"a": 1}, max_nodes=0)
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({"a": 1}, converters="bad")  # type: ignore[arg-type]
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({"a": 1}, converters={"not_a_type": str})  # type: ignore[dict-item]
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({"a": 1}, operators="bad")  # type: ignore[arg-type]
        with self.assertRaises(mongory.InvalidOptionError):
            mongory.compile({"a": 1}, operators={"no_dollar": lambda arg: lambda v, e: True})

    def test_invalid_conditions_keys_cycles_and_limits(self) -> None:
        # Top-level non-mapping
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile([1, 2, 3])  # type: ignore[arg-type]

        # Non-str key at top level and inside literal operator
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile({123: "bad"})  # type: ignore[dict-item]
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile({"a": {"$eq": {123: "bad"}}})

        # Circular reference inside list container
        cyc_list: list[Any] = []
        cyc_list.append(cyc_list)
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile({"$and": cyc_list})

        # max_depth exceeded on nested mapping & container
        with self.assertRaises(mongory.LimitExceededError):
            mongory.compile({"a": {"b": {"c": 1}}}, max_depth=2)
        with self.assertRaises(mongory.LimitExceededError):
            mongory.compile({"a": {"$eq": [[[1]]]}}, max_depth=2)

        # Custom operator compiler returning non-callable
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile({"a": {"$bad": 1}}, operators={"$bad": lambda _arg: "not_callable"})  # type: ignore[arg-type,return-value]

    def test_trailing_dot_copy_tree_converters_and_tree_format(self) -> None:
        # Trailing dot exercises segments.pop() in _analyze_key
        m_dot = mongory.compile({"a.": 1})
        self.assertTrue(m_dot.match({"a": 1}))

        # Nested list in condition exercises _copy_tree list branch
        m_list = mongory.compile({"tags": {"$in": ["go", "py"]}})
        self.assertEqual(m_list.condition, {"tags": {"$in": ["go", "py"]}})

        # int converter applies symmetrically on condition & record while skipping bool
        m_conv = mongory.compile(
            {"flag": True, "score": -10},
            converters={int: abs},
        )
        self.assertTrue(m_conv.match(_CustomMapping({"flag": True, "score": 10})))
        self.assertTrue(m_conv.match(_CustomMapping({"flag": True, "score": -10})))
        self.assertFalse(m_conv.match(_CustomMapping({"flag": True, "score": 20})))
        self.assertFalse(m_conv.match(_CustomMapping({"flag": False, "score": 10})))
        self.assertFalse(m_conv.match(_CustomMapping({"flag": 1, "score": 10})))

        m_seq = mongory.compile({"tags": "py"})
        self.assertTrue(m_seq.match(_CustomMapping({"tags": _CustomSequence(["go", "py"])})))

        # Non-JSON-serializable value falls back to repr() via public trace()
        class _Opaque:
            def __repr__(self) -> str:
                return "<Opaque>"

        m_obj = mongory.compile({"a": {"$exists": True}})
        matched, trace_text = m_obj.trace({"a": _Opaque()})
        self.assertTrue(matched)
        self.assertIn("<Opaque>", trace_text)

    def test_filter_exhaustion_and_engine_compile_overrides(self) -> None:
        # Exhausting filter() with both matching and non-matching items (no limit hit)
        m = mongory.compile({"age": {"$gte": 18}})
        records = [{"age": 10}, {"age": 20}, {"age": 15}, {"age": 30}]
        self.assertEqual(list(m.filter(records)), [{"age": 20}, {"age": 30}])
        self.assertEqual(list(m.filter([])), [])

        class _Box:
            def __init__(self, val: int) -> None:
                self.val = val

        class _Other:
            def __init__(self, attrs: dict[str, Any]) -> None:
                self._attrs = attrs

        class _AltModel:
            def __init__(self, attrs: dict[str, Any]) -> None:
                self._attrs = attrs

        engine = mongory.Engine(
            converters={_Box: lambda b: b.val},
            fields={"base": lambda r: r.get("a", 0) if isinstance(r, dict) else mongory.MISSING},
            field_resolvers={_Other: lambda obj, k: obj._attrs.get(k, mongory.MISSING)},
            operators={"$gt_x": lambda arg: lambda v, e: e and isinstance(v, (int, float)) and v > arg},
        )

        # Per-call valid overrides merge with Engine defaults
        m_merged = engine.compile(
            {"base": 5, "extra": 10, "box": _Box(7), "score": -10, "val": {"$gt_x": 1, "$lt_x": 100}},
            converters={int: abs},
            fields={"extra": lambda r: r["a"] * 2},
            field_resolvers={_AltModel: lambda obj, k: obj._attrs.get(k, mongory.MISSING)},
            operators={"$lt_x": lambda arg: lambda v, e: e and isinstance(v, (int, float)) and v < arg},
        )
        self.assertTrue(m_merged.match({"a": 5, "box": _Box(7), "score": 10, "val": 50}))
        self.assertFalse(m_merged.match({"a": 5, "box": _Box(7), "score": 10, "val": 150}))

        # Resolver fallback when object type does not match registered resolvers or returns MISSING
        m_res = engine.compile(
            {"k": "v", "missing_key": {"$exists": False}},
            field_resolvers={_AltModel: lambda obj, k: obj._attrs.get(k, mongory.MISSING)},
        )
        self.assertTrue(m_res.match(_AltModel({"k": "v"})))
        self.assertFalse(m_res.match(_Box(1)))

        # Per-call invalid non-Mapping overrides raise InvalidOptionError
        with self.assertRaises(mongory.InvalidOptionError):
            engine.compile({"a": 1}, converters="bad")  # type: ignore[arg-type]
        with self.assertRaises(mongory.InvalidOptionError):
            engine.compile({"a": 1}, fields="bad")  # type: ignore[arg-type]
        with self.assertRaises(mongory.InvalidOptionError):
            engine.compile({"a": 1}, field_resolvers="bad")  # type: ignore[arg-type]
        with self.assertRaises(mongory.InvalidOptionError):
            engine.compile({"a": 1}, operators="bad")  # type: ignore[arg-type]

    def test_normalize_custom_op_key_and_builtin_convert_edges(self) -> None:
        # Non-str key inside custom operator mapping argument raises InvalidConditionError
        with self.assertRaises(mongory.InvalidConditionError):
            mongory.compile(
                {"a": {"$custom": {123: "bad"}}},
                operators={"$custom": lambda _arg: lambda _v, _e: True},
            )

        # Class object (type) and object whose model_dump() returns non-Mapping
        class _BadDump:
            def model_dump(self) -> list[int]:
                return [1, 2]

        m_exists = mongory.compile({"cls": {"$exists": True}, "bad": {"$exists": True}})
        self.assertTrue(m_exists.match({"cls": _BadDump, "bad": _BadDump()}))

    def test_tree_renderer_fallback_branches(self) -> None:
        from mongory._tree import render_explain_tree, render_trace_tree

        class _Unserializable:
            def __repr__(self) -> str:
                return "<Unserializable>"

        # Fallback to kind when label is absent/empty
        explain = render_explain_tree({"kind": "And", "children": [{"label": "", "kind": "Eq"}]})
        self.assertIn("And", explain)
        self.assertIn("Eq", explain)

        # Trace nodes with raw `value` (JSON & non-JSON) and without value/value_text
        trace = render_trace_tree(
            {
                "kind": "And",
                "status": "pass",
                "children": [
                    {"label": "Field: a", "status": "pass", "value": {"x": 1}},
                    {"label": "Field: b", "status": "fail", "value": _Unserializable()},
                    {"label": "Field: c", "status": "skip"},
                ],
            }
        )
        self.assertIn("[PASS] And", trace)
        self.assertIn('{"x": 1}', trace)
        self.assertIn("<Unserializable>", trace)
        self.assertIn("[SKIP] Field: c", trace)


if __name__ == "__main__":
    unittest.main()
