"""Render draft P3-04 labels for independent Agent review outside the corpus."""

# ruff: noqa: RUF001

from __future__ import annotations

import json
import re
from pathlib import Path


def evidence_block(text: str) -> list[str]:
    """Fence verbatim source without replacing backticks or indentation."""
    longest = max((len(match.group()) for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}text", text, fence]


def render(root: Path) -> Path:
    public = root / "benchmarks" / "retrieval_experiment"
    private = root / ".patchloop" / "retrieval_experiment"
    tasks = [
        *json.loads((public / "offline_tasks.json").read_text(encoding="utf-8")),
        *json.loads((public / "agent_tasks.json").read_text(encoding="utf-8")),
    ]
    gold = {
        item["id"]: item
        for name in ("offline_gold.json", "agent_gold.json")
        for item in json.loads((private / "gold" / name).read_text(encoding="utf-8"))
    }
    if len(tasks) != 78 or len(gold) != 78:
        raise ValueError("expected 78 tasks and labels")
    lines = [
        "# P3-04 检索实验标注复核包",
        "",
        "状态：草案，尚未通过独立 Agent 复核。仅用于核对题面、家族、证据与结论标准。",
        "保留题与既有 SWE-bench 保留集的重叠检查需由隔离的复核 Agent 完成。",
        "本文件位于模型不可读的私有运行目录，不应复制进任何语料仓库。",
        "",
    ]
    for task in sorted(tasks, key=lambda item: (item["split"], item["repository_id"], item["id"])):
        reference = gold[task["id"]]
        lines.extend(
            [
                f"## {task['id']}",
                "",
                f"- 仓库／版本：`{task['repository_id']}` / `{task['revision']}`",
                f"- 分集／类别／语种：{task['split']} / {task['category']} / {task['language']}",
                f"- 功能族：`{task['family_id']}`",
                f"- 当前复核记录：{reference['review_record']}",
                "- 独立复核：□ 题面与目标一致　□ 证据完整且行段准确　□ 家族隔离",
                "",
                f"**题面：** {task['prompt']}",
                "",
            ]
        )
        if "queries" in task:
            lines.extend(
                [
                    f"**预定查询：** {', '.join(f'`{q}`' for q in task['queries'])}",
                    "",
                    f"**期望行为：** `{reference['expected_behavior']}`",
                    "",
                ]
            )
            if reference["expected_behavior"] == "ambiguous":
                lines.extend(
                    [
                        "这里 ambiguous 表示同名符号或多个实现需要分别定位；"
                        "不是题意仍未确定。全部必要证据组均须覆盖。",
                        "",
                    ]
                )
        else:
            lines.extend([f"**结论标准：** {reference['claim_rubric']}", ""])
        for number, group in enumerate(reference["required_evidence_groups"], 1):
            lines.extend([f"**必要证据组 {number}：**", ""])
            for alternative in group["alternatives"]:
                lines.extend(
                    [
                        f"- `{alternative['path']}:{alternative['start_line']}`–"
                        f"`{alternative['end_line']}`，SHA-256 `{alternative['content_sha256']}`",
                        "",
                        "原文：",
                        "",
                        *evidence_block(alternative["text"]),
                        "",
                    ]
                )
            lines.append("")
    path = private / "review-packet.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


if __name__ == "__main__":
    print(render(Path(__file__).resolve().parents[1]))
