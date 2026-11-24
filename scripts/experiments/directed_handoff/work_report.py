"""Summarize only observed deliveries and contribution use, then archive the four cells."""

from __future__ import annotations

import difflib
import hashlib
import json
import sqlite3
import subprocess
import sys
import tarfile
from collections import Counter
from pathlib import Path

from lab import read, save


def retained_lines(base: str, changed: str, final: str) -> tuple[int, int]:
    """Match added lines through both diffs, leaving semantic adaptation for trace review."""
    old, part, end = (x.splitlines() for x in (base, changed, final))
    new = set()
    for tag, _, _, i, j in difflib.SequenceMatcher(None, old, part, autojunk=False).get_opcodes():
        if tag in ("insert", "replace"):
            new.update(k for k in range(i, j) if part[k].strip())
    kept = set()
    for i, _, size in difflib.SequenceMatcher(
        None, part, end, autojunk=False
    ).get_matching_blocks():
        kept.update(range(i, i + size))
    return len(new & kept), len(new)


def audit(root: Path, name: str) -> dict:
    folder = root / "results" / name
    result = read(folder / "result.json")
    events = read(folder / "handoffs.json")
    kinds = Counter(e["type"].removeprefix("project/") for e in events)
    parts = {
        (e["task_id"].removeprefix("project-dev-"), e["data"]["artifact"], e["data"]["peer"]): e[
            "data"
        ]
        for e in events
        if e["type"] == "project/part"
    }
    uses = []
    with sqlite3.connect(folder / "coordination.sqlite") as db:
        for task, raw, receipt in db.execute(
            "SELECT task_id,call_json,result_json FROM tool_calls "
            "WHERE json_extract(call_json,'$.name')='apply_shared_work' ORDER BY completed_at"
        ):
            args, outcome = json.loads(raw)["arguments"], json.loads(receipt)
            item = {
                "recipient": task,
                "arguments": args,
                "success": outcome["success"],
                "observation": outcome["output"][:400],
            }
            part = parts.get(
                (args.get("peer"), args.get("artifact"), task.removeprefix("project-dev-"))
            )
            item["changed"] = bool(
                part and outcome["success"] and outcome["output"].startswith("applied peer")
            )
            if item["changed"]:
                repo = root / "arms" / name / "work/repo"
                blob = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "cat-file",
                        "blob",
                        result["accepted_sha"] + ":" + part["path"],
                    ],
                    capture_output=True,
                )
                final = blob.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
                item["final_content_matches"] = blob.returncode == 0 and final == part["content"]
                kept, total = retained_lines(part["base_text"] or "", part["content"], final)
                item["added_lines_retained"], item["nonblank_added_lines"] = kept, total
            uses.append(item)
    return {
        **{
            k: result[k]
            for k in (
                "case",
                "arm",
                "first_A",
                "jointly_delivered",
                "joint_delivery_seconds",
                "repairs",
                "requests",
                "responses_with_usage",
                "reported_total_tokens",
                "checks",
            )
        },
        "events": dict(kinds),
        "uses": uses,
    }


def main(root: Path):
    results = root / "results"
    protocol = read(results / "protocol.json")
    cells = [audit(root, f"{case}-{arm}") for case in protocol["cases"] for arm in protocol["arms"]]
    save(results / "work-sharing.json", cells)
    report = [
        "# 并发分工与产物复用实验",
        "",
        "每格运行一次。A 时间按 A 自己首次发布且通过独立 A 与回归的版本计。"
        "联合时间按两项均交付且独立评分全过的提交计。单位为秒。外部评分耗时单列。",
        "",
        "| 题目与组 | A | 联合 | 返工 | 模型请求 | 提出/接受/发布/实际应用 |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for c in cells:
        e = c["events"]
        sequence = [e.get(k, 0) for k in ("offer", "accept", "part")]
        sequence.append(sum(u["changed"] for u in c["uses"]))
        report.append(
            f"| {c['case']} / {c['arm']} | {c['first_A']['seconds'] or '未通过'} | "
            f"{c['joint_delivery_seconds'] or '未通过'} | {c['repairs']} | {c['requests']} | "
            + " / ".join(map(str, sequence))
            + " |"
        )
    report.extend(
        [
            "",
            "逐格 JSON 附有独立检查、实际应用回执、最终文件相等性和新增行保留数。"
            "日志记录工具的实际使用。减少重复劳动及单题时间差的原因需结合轨迹解读。",
            "",
        ]
    )
    (results / "实验结果.md").write_text("\n".join(report), encoding="utf-8")
    archive_results(root, protocol)


def archive_results(root: Path, protocol: dict) -> None:
    results = root / "results"
    archive = root / "trial-records.tar.gz"
    with tarfile.open(archive.with_suffix(".part"), "w:gz", compresslevel=3) as tar:
        tar.add(results, "results")
        for case in protocol["cases"]:
            repo = (root / "inputs" / case / "base").resolve()
            target = root / f"base-{case}.tar.gz"
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "archive",
                    "--format=tar.gz",
                    "-o",
                    str(target),
                    protocol["cases"][case][2],
                ],
                check=True,
            )
            tar.add(target, f"bases/{case}.tar.gz")
    archive.with_suffix(".part").replace(archive)
    with archive.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    (root / "archive.sha256").write_text(f"{checksum}  {archive.name}\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
