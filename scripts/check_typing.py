"""Public API static typing smoke check (verified with `mypy --strict`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from mongory import MISSING, Engine, Matcher, attr_resolver, compile, compile_json, match, op
from mongory.q import F, Q, and_, nor, not_, or_


@dataclass
class _User:
    name: str
    age: int
    tags: list[str]
    active: bool


def _check_public_api(users: list[dict[str, Any]], dc_users: list[_User]) -> None:
    m1: Matcher = compile({"age": {op.GTE: 18}, "active": True}, attr_access=True)
    ok1: bool = m1.match(users[0])
    ok2: bool = users[0] in m1
    ok3: bool = m1(users[0])
    matched_list: list[dict[str, Any]] = m1.filter_list(users)
    matched_iter: list[dict[str, Any]] = list(m1.filter(users, limit=5))
    found: dict[str, Any] | None = m1.find_one(users)
    has_any: bool = m1.any(users)
    cnt: int = m1.count(users)

    m2: Matcher = compile_json('{"name": {"$regex": "^A", "$options": "i"}}', attr_access=True)
    m_and: Matcher = m1 & m2
    m_or: Matcher = m1 | m2
    m_not: Matcher = ~m1
    ok_one: bool = match({"age": {"$lt": 30}}, dc_users[0], attr_access=True)
    exp_str: str = m1.explain()
    exp_tree: dict[str, Any] = m1.explain_tree()
    tr_ok, tr_str = m1.trace(users[0])
    tt_ok, tt_tree = m1.trace_tree(users[0])

    eng = Engine(
        max_depth=32,
        max_nodes=1024,
        attr_access=True,
        fields={"full": lambda u: u.name},
        field_resolvers={SimpleNamespace: attr_resolver()},
    )
    rule = (
        F.active.eq(True)
        & (F.age >= 18)
        & (F.age < 65)
        & (F.tags.in_(["py", "go"]) | F.name.regex(re.compile(r"^A"), "i"))
        & ~Q(status="banned")
        & nor(F.role == "bot", F.role == "spam")
        & and_(Q(tier="pro"), or_(F.score > 10, not_(F.flag.eq(True))))
    )
    m_dc: Matcher = eng.compile(rule)
    _ = (
        ok1,
        ok2,
        ok3,
        matched_list,
        matched_iter,
        found,
        has_any,
        cnt,
        m_and,
        m_or,
        m_not,
        ok_one,
        exp_str,
        exp_tree,
        tr_ok,
        tr_str,
        tt_ok,
        tt_tree,
        m_dc.filter_list(dc_users),
        rule.to_dict(),
        MISSING,
    )
