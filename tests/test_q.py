from __future__ import annotations

import json
import unittest

import mongory
from mongory.q import Expr, F, Q, and_, nor, not_, or_


class TestMongoryQBuilder(unittest.TestCase):
    def test_field_operators_merging_and_execution(self) -> None:
        rule = (
            F.active.eq(True)
            & (F.age >= 18)
            & (F.age < 65)
            & (F.tags.in_(["py", "go"]) | F.name.regex(r"^ann", "i"))
            & ~Q(status="banned")
        )

        self.assertIsInstance(rule, Expr)
        doc = rule.to_dict()
        # Disjoint range ops on same field merge cleanly
        self.assertEqual(doc["age"], {"$gte": 18, "$lt": 65})
        # JSON-serializable for cross-language sharing
        self.assertEqual(json.loads(json.dumps(doc)), doc)

        m = mongory.Matcher(rule)
        self.assertIn({"active": True, "age": 30, "tags": ["py"], "name": "Bob", "status": "ok"}, m)
        self.assertIn({"active": True, "age": 22, "tags": ["js"], "name": "Ann", "status": "ok"}, m)
        self.assertNotIn({"active": True, "age": 15, "tags": ["py"], "name": "Ann", "status": "ok"}, m)
        self.assertNotIn({"active": True, "age": 30, "tags": ["py"], "name": "Ann", "status": "banned"}, m)

    def test_nested_paths_escaped_dots_indices_and_array_ops(self) -> None:
        # Nested attributes, literal dot escaping, and array indexing
        self.assertEqual((F.user.profile.city == "Taipei").to_dict(), {"user.profile.city": {"$eq": "Taipei"}})
        self.assertEqual(F["a.b"].exists(True).to_dict(), {r"a\.b": {"$exists": True}})
        self.assertEqual((F.tags[0] == "py").to_dict(), {"tags.0": {"$eq": "py"}})
        self.assertEqual((F.tags[-1] != "old").to_dict(), {"tags.-1": {"$ne": "old"}})

        rule = (
            (F.user.profile.city == "Taipei")
            & F["a.b"].present(True)
            & (F.tags[0] == "py")
            & F.tags.nin(["spam"])
            & F.tags.size(Expr({"$gte": 1}))
            & F.items.elem_match((F.qty >= 2) & (F.price > 10) & (F.price <= 100))
            & F.scores.every(Expr({"$gte": 60}))
        )
        rec = {
            "user": {"profile": {"city": "Taipei"}},
            "a.b": "yes",
            "tags": ["py", "go"],
            "items": [{"qty": 3, "price": 50}],
            "scores": [70, 90],
        }
        self.assertTrue(mongory.match(rule, rec))
        self.assertFalse(mongory.match(rule, {**rec, "scores": [50, 90]}))

    def test_combinators_q_and_custom_op(self) -> None:
        # Q with dict + kwargs, right-hand dict & Expr / dict | Expr
        q1 = Q({"age": {"$gte": 18}}, active=True)
        self.assertTrue(mongory.match(q1, {"age": 20, "active": True}))

        combined = {"role": "member"} & (F.age >= 18)
        self.assertTrue(mongory.match(combined, {"role": "member", "age": 20}))
        disj = {"role": "admin"} | (F.age >= 18)
        self.assertTrue(mongory.match(disj, {"role": "admin", "age": 10}))

        # nor / not_ / or_ / and_ edge cases
        self.assertEqual(or_().to_dict(), {"$or": []})
        self.assertEqual(or_(None, {}).to_dict(), {})
        self.assertEqual(nor().to_dict(), {"$nor": []})
        self.assertEqual(nor(None, F.role == "bot", {}).to_dict(), {"$nor": [{}]})
        self.assertEqual(not_().to_dict(), {"$not": {}})
        self.assertTrue(mongory.match(nor(F.role == "bot", F.role == "banned"), {"role": "user"}))
        self.assertFalse(mongory.match(nor(F.role == "bot", F.role == "banned"), {"role": "bot"}))

        # Conflicting keys on same field preserved in $and
        conflict = and_(F.age == 18, F.age == 20)
        self.assertIn("$and", conflict)

        # Custom operator via F.field.op("$even", True)
        m_custom = mongory.compile(
            F.n.op("$even", True),
            operators={"$even": lambda want: (lambda v, e: e and isinstance(v, int) and (v % 2 == 0) == bool(want))},
        )
        self.assertTrue(m_custom.match({"n": 4}))
        self.assertFalse(m_custom.match({"n": 3}))

    def test_edge_cases_flattening_repr_and_errors(self) -> None:
        # Q() empty and single-dict paths
        self.assertEqual(Q().to_dict(), {})
        self.assertEqual(Q({"a": 1}).to_dict(), {"a": 1})
        with self.assertRaises(TypeError):
            Q(123)  # type: ignore[arg-type]

        # Expr mapping helpers, repr, and NotImplemented operator guards
        e = Q(a=1, b=2)
        self.assertEqual(len(e), 2)
        self.assertIn("Expr(", repr(e))
        with self.assertRaises(TypeError):
            _ = e & 1  # type: ignore[operator]
        with self.assertRaises(TypeError):
            _ = 1 & e  # type: ignore[operator]
        with self.assertRaises(TypeError):
            _ = e | 1  # type: ignore[operator]
        with self.assertRaises(TypeError):
            _ = 1 | e  # type: ignore[operator]

        # and_ flattening (empty/None, sibling + $and, exact duplicate, duplicate conflict)
        flat_and = and_(
            None,
            {},
            {"x": 1, "$and": [{"y": 2}, {"z": 3}]},
            {"x": 1},
            {"k": 1},
            {"k": 2},
            {"k": 2},
        )
        self.assertEqual(flat_and["x"], 1)
        self.assertEqual(flat_and["y"], 2)
        self.assertEqual(flat_and["z"], 3)
        self.assertEqual(flat_and["$and"], [{"k": 2}])

        # or_ flattening (single branch collapse, dedupe, nested $or, absorbing {})
        self.assertEqual(or_(F.a == 1).to_dict(), {"a": {"$eq": 1}})
        self.assertEqual(or_(F.a == 1, F.a == 1).to_dict(), {"a": {"$eq": 1}})
        nested_or = or_(or_(F.a == 1, F.b == 2), F.c == 3)
        self.assertEqual(len(nested_or["$or"]), 3)
        self.assertEqual(or_({"$or": [{"a": 1}, {}]}).to_dict(), {})

        # FieldRef & _FieldRoot repr, nested string indexing, regex without options, and error guards
        ref = F.user["a.b"]
        self.assertEqual(ref.path, r"user.a\.b")
        self.assertEqual(repr(ref), r"FieldRef('user.a\\.b')")
        self.assertEqual(F.name.regex(r"^ann").to_dict(), {"name": {"$regex": r"^ann"}})
        with self.assertRaises(AttributeError):
            _ = getattr(F, "__deepcopy__")
        with self.assertRaises(AttributeError):
            _ = getattr(F.user, "__deepcopy__")
        with self.assertRaises(KeyError):
            _ = F[""]
        with self.assertRaises(KeyError):
            _ = F.user[""]
        with self.assertRaises(KeyError):
            _ = F.user[True]  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
