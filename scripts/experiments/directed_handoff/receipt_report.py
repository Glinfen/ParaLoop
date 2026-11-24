"""Audit actual write effects and admitted interface notices for the paired experiment."""

import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from lab import read, save
from work_report import archive_results


def audit(folder):
    result = read(folder / "result.json")
    start = read(folder / "arrivals.json")["A"]
    events = read(folder / "handoffs.json")
    timeline, violations = [], []
    admitted, receipts, peer_admitted = set(), {}, set()
    touched, held, writes = set(), set(), set()
    with sqlite3.connect(folder / "coordination.sqlite") as db:
        labels = {
            "project-dev-" + j["id"]: j["request_id"]
            for (raw,) in db.execute("SELECT payload_json FROM project_tasks")
            for j in [json.loads(raw)]
        }
        effects = {
            (t, c): json.loads(raw)
            for t, c, raw in db.execute(
                "SELECT task_id,call_id,result_json FROM tool_calls WHERE result_json IS NOT NULL"
            )
        }
    for event in events:
        kind = event["type"].removeprefix("project/")
        if not kind.startswith("interface_"):
            continue
        data, task = event["data"], event["task_id"]
        issue = data["interface_id"]
        when = datetime.fromisoformat(event["timestamp"]).timestamp()
        entry = {"event": kind, "worker": labels[task], "seconds": round(when - start, 3), **data}
        entry.pop("instruction", None)
        if event.get("admitted_at"):
            entry["admitted_seconds"] = round(
                datetime.fromisoformat(event["admitted_at"]).timestamp() - start, 3
            )
            if kind == "interface_notice":
                admitted.add(issue)
            if kind == "interface_peer_receipt":
                peer_admitted.add(issue)
        if kind == "interface_receipt":
            receipts[issue] = when
        if kind == "interface_write":
            key = task, data["call_id"]
            touched.add(key)
            effect = effects.get(key)
            entry["tool_succeeded"] = effect.get("success") if effect else None
            outcome = data["outcome"]
            if outcome in ("show_notice_first", "receipt_required"):
                held.add(key)
                if not effect or effect["success"]:
                    violations.append(["unverified_hold", issue, data["call_id"]])
            elif effect and effect["success"]:
                writes.add(key)
                if result["arm"] == "receipt_required_v1" and (
                    outcome != "allowed_with_receipt" or receipts.get(issue, float("inf")) > when
                ):
                    violations.append(["required_write_without_prior_receipt", issue])
        timeline.append(entry)
    wire = read(folder / "wire-index.json")
    return {
        **{
            k: result[k]
            for k in (
                "case",
                "arm",
                "first_A",
                "jointly_delivered",
                "checks",
                "joint_delivery_seconds",
                "repairs",
                "requests",
                "reported_total_tokens",
            )
        },
        "notices_admitted": len(admitted),
        "receipts": len(receipts),
        "receipts_admitted_by_peer": len(peer_admitted),
        "related_attempts": len(touched),
        "held_attempts": len(held),
        "related_writes": len(writes),
        "violations": violations,
        "http_status": dict(Counter(str(w.get("status")) for w in wire)),
        "timeline": timeline,
    }


def main(root):
    results = root / "results"
    protocol = read(results / "protocol.json")
    cells = [
        audit(results / f"{case}-{arm}") for case in protocol["cases"] for arm in protocol["arms"]
    ]
    save(results / "interface-receipts.json", cells)
    lines = [
        "# 接口变更通知与写入前回执实验",
        "",
        "每格运行一次。两组共用通知、工具模板、评分器和工作区隔离。时间单位为秒。"
        "首任务和联合交付均按通过独立评分的实际发布计时。",
        "",
        "| 题目与条件 | 首任务 | 联合交付 | 返工 | 进入上下文的接口通知 | 回执 |"
        " 暂缓的写入尝试 | 涉及接口的成功写入 | 模型请求 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for c in cells:
        lines.append(
            f"| {c['case']} / {c['arm']} | {c['first_A']['seconds'] or '未通过'} | "
            f"{c['joint_delivery_seconds'] or '未通过'} | {c['repairs']} | "
            f"{c['notices_admitted']} | {c['receipts']} | {c['held_attempts']} | "
            f"{c['related_writes']} | {c['requests']} |"
        )
    lines += [
        "",
        "逐条通知、回执、写入结果和检查均记录在同目录的 interface-receipts.json 中。"
        "缺少相关写入的格只用于观察误拦和开销。",
        "",
    ]
    (results / "实验结果.md").write_text("\n".join(lines), encoding="utf-8")
    archive_results(root, protocol)
    if any(c["violations"] for c in cells):
        raise RuntimeError(
            "receipt audit found an inconsistent write; preserve and inspect the archive"
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
