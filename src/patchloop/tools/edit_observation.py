"""Bounded, advisory structural analysis of a committed text mutation."""

from __future__ import annotations

import ast
import hashlib
from difflib import SequenceMatcher
from typing import Any

from patchloop.domain import EditObservation


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _definitions(text: str) -> set[str]:
    names: set[str] = set()

    class Definitions(ast.NodeVisitor):
        prefix = ""

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            name = self.prefix + node.name
            names.add(name)
            previous, self.prefix = self.prefix, name + "."
            for child in node.body:
                self.visit(child)
            self.prefix = previous

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            names.add(self.prefix + node.name)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            names.add(self.prefix + node.name)

    Definitions().visit(ast.parse(text))
    return names


def observe_edit(call_id: str, path: str, before: str | None, after: str) -> EditObservation:
    original = before or ""
    old, new = original.splitlines(), after.splitlines()
    facts: dict[str, Any] = dict(
        call_id=call_id,
        path=path,
        before_sha256=None if before is None else content_sha256(before),
        after_sha256=content_sha256(after),
        before_lines=len(old),
        after_lines=len(new),
        analysis_status="skipped",
        large_reduction=len(old) - len(new) >= 50 and len(new) <= len(old) * 0.6,
    )
    if (
        any(len(text.encode("utf-8")) > 256 * 1024 for text in (original, after))
        or max(len(old), len(new)) > 4000
    ):
        return EditObservation(**facts)
    try:
        operations = SequenceMatcher(None, old, new).get_opcodes()
        facts.update(
            analysis_status="checked",
            added_lines=sum(
                j2 - j1 for tag, _, _, j1, j2 in operations if tag in {"replace", "insert"}
            ),
            deleted_lines=sum(
                i2 - i1 for tag, i1, i2, _, _ in operations if tag in {"replace", "delete"}
            ),
            definition_status="not_python",
        )
        if path.endswith(".py"):
            try:
                removed = sorted(_definitions(original) - _definitions(after))
            except (SyntaxError, ValueError):
                facts["definition_status"] = "unparseable"
            else:
                facts.update(
                    definition_status="checked",
                    removed_definitions=[name[:80] for name in removed[:8]],
                    removed_definition_count=len(removed),
                )
    except Exception:
        # Only pure analysis is best-effort. Disk, lease and receipt failures propagate.
        facts.update(analysis_status="unavailable", definition_status="not_checked")
    return EditObservation(**facts)


def edit_display(observation: EditObservation) -> dict[str, Any]:
    import json

    from patchloop.context.engine import ContextEngine
    from patchloop.providers.base import ModelMessage

    value = observation.model_dump(
        exclude={"before_sha256", "after_sha256", "call_id", "path"}, exclude_none=True
    )
    if observation.large_reduction or observation.removed_definition_count:
        value["notice"] = (
            "Structural change observed; deletion may be intentional. "
            "Syntax acceptance is not a regression check."
        )
    while (
        ContextEngine.estimate_message(
            ModelMessage(role="tool", content=json.dumps(value, ensure_ascii=False))
        )
        > 256
    ):
        if value.get("removed_definitions"):
            value["removed_definitions"].pop()
        elif "notice" in value:
            value.pop("notice")
        else:
            return {"analysis_status": observation.analysis_status}
    return value
