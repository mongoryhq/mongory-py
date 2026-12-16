"""Human-readable explain() and trace() tree formatters."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any


def _format_val(val: Any) -> str:
    try:
        return json.dumps(val, ensure_ascii=False)
    except TypeError:
        return repr(val)


def _format_node_label(node: dict[str, Any]) -> str:
    label = node.get("label")
    if isinstance(label, str) and label:
        return label
    return str(node.get("kind", ""))


def _render_tree(root: dict[str, Any], fmt_node: Callable[[dict[str, Any]], str]) -> str:
    lines: list[str] = [fmt_node(root)]

    def walk(children: list[dict[str, Any]], prefix: str) -> None:
        total = len(children)
        for idx, child in enumerate(children):
            is_last = idx == total - 1
            branch = "└── " if is_last else "├── "
            lines.append(f"{prefix}{branch}{fmt_node(child)}")
            sub = child.get("children") or []
            if sub:
                walk(sub, prefix + ("    " if is_last else "│   "))

    walk(root.get("children") or [], "")
    return "\n".join(lines)


def render_explain_tree(root: dict[str, Any]) -> str:
    return _render_tree(root, _format_node_label)


def render_trace_tree(root: dict[str, Any]) -> str:
    def fmt_line(node: dict[str, Any]) -> str:
        status = str(node.get("status", "skip")).upper()
        label = _format_node_label(node)
        if status == "SKIP":
            return f"[SKIP] {label}"
        if "value_text" in node:
            return f"[{status}] {label} | value={node['value_text']}"
        if "value" in node:
            return f"[{status}] {label} | value={_format_val(node['value'])}"
        return f"[{status}] {label}"

    return _render_tree(root, fmt_line)
