"""Content-bound evidence for a large net removal from an existing text file."""

import difflib
import hashlib
from itertools import islice

from pydantic import BaseModel, ConfigDict


class LargeDeletion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    reference_lines: int
    before_lines: int
    after_lines: int
    before_hash: str
    after_hash: str | None

    @classmethod
    def inspect(
        cls, path: str, before: str | None, after: str | None, reference_lines: int | None
    ) -> "LargeDeletion | None":
        if before is None or "\0" in before or before == after:
            return None
        old = len(before.splitlines())
        new = len(after.splitlines()) if after is not None and "\0" not in after else 0
        reference = old if reference_lines is None else reference_lines
        largest = max(old, reference)
        if largest < 200 or largest - new < 100 or 2 * new > largest:
            return None
        return cls(
            path=path,
            reference_lines=reference,
            before_lines=old,
            after_lines=new,
            before_hash=hashlib.sha256(before.encode()).hexdigest(),
            after_hash=hashlib.sha256(after.encode()).hexdigest() if after is not None else None,
        )

    def describe(self) -> str:
        return (
            f"{self.path}: {self.before_lines} -> {self.after_lines} lines "
            f"(reference {self.reference_lines})"
        )


def removal_preview(path: str, before: str, after: str | None) -> str:
    rows = difflib.unified_diff(
        before.splitlines(), (after or "").splitlines(), path, path, n=1, lineterm=""
    )
    return "\n".join(line[:240] for line in islice(rows, 14))[:1500]


class LargeDeletionRequired(ValueError):
    def __init__(self, review: LargeDeletion, source_call: int):
        self.path = review.path
        super().__init__(
            f"large_deletion: {review.describe()}. Originals retained. "
            f"Inspect source_call {source_call} and request exact review."
        )
