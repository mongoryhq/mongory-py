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


if __name__ == "__main__":
    unittest.main()
