"""Opt-in real-model engineering acceptance for production Jedi navigation only."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from benchmarks.engineering_closeout_smoke import write_new
from benchmarks.harness_baseline_smoke import CaptureRuntime
from patchloop.cli import _all_tools
from patchloop.domain import Task, TaskBudget, TaskExecutionConfig
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers.config import CredentialResolver
from patchloop.providers.contracts import ProviderBinding
from patchloop.providers.factory import ProviderFactory
from patchloop.providers.transport import HttpxTransport
from patchloop.tools import ToolContext, ToolGateway

CASES = ("alias_and_references", "resource_limit_fallback")


def prepare(repository: Path, case: str) -> dict[str, str]:
    if case not in CASES:
        raise ValueError("unknown case")
    repository.mkdir(parents=True)
    files = {
        "main.py": "from lib import work as go\nanswer = go(7)\n",
        "lib.py": 'def work(value):\n    """Verified source marker: JEDI-LIVE-4927."""\n'
        "    return value * 3 + 2\n",
        "caller.py": "from lib import work\nother_answer = work(4)\n",
        "unrelated.py": "def work(value):\n    return value - 100\n",
    }
    if case == "resource_limit_fallback":
        files["oversized.py"] = "#" + "x" * (1024 * 1024) + "\n"
    for name, content in files.items():
        (repository / name).write_text(content, encoding="utf-8")
    return hashes(repository)


def hashes(repository: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in repository.glob("*.py")}


def make_task(repository: Path, case: str, binding: ProviderBinding) -> Task:
    goal = (
        "这是只读工具接入工程验收,不执行源码、不修改文件。先读取 main.py,"
        "然后调用 navigate_python(path='main.py', line=2, column=9, operation='definition')"
        "定位 go 的定义。"
    )
    if case == "alias_and_references":
        goal += (
            "读取导航返回的定义文件确认内容;再对该定义调用 references 操作,"
            "读取调用方文件核对引用。不要把同名函数当作同一对象,"
            "不要把候选集合称为完整调用图。"
        )
    else:
        goal += (
            "仓库有用于触发真实资源上限的 oversized.py,不要读取它。导航失败后不要重试,"
            "改用 search_text 和 read_file 完成定位与源码核对。"
        )
    goal += (
        "最后用中文回答:main.py 中 answer 的值、实际定义位置、定义中的 source marker;"
        "附来源说明及导航的局限。不要声称执行过测试。"
    )
    return Task(
        id="jedi-" + case.replace("_", "-"),
        repository=str(repository),
        goal=goal,
        budget=TaskBudget(
            max_steps=12,
            max_seconds=900,
            max_context_tokens=32000,
            max_cost_usd=1_000_000,
            max_input_tokens=1_000_000,
            max_output_tokens=131072,
            max_logical_tool_calls=24,
        ),
        execution=TaskExecutionConfig(
            provider=binding, python_navigation="jedi_v1", tool_contract_version="recovery_v1"
        ),
    )


def inspect(case, task, store, repository, before):
    steps = store.list_steps(task.id)
    results = [r for s in steps for r in s.tool_results]
    calls = {c["id"]: c for s in steps for c in (s.model_response or {}).get("tool_calls", [])}
    nav = [r for r in results if r.tool_name == "navigate_python"]
    reads = {
        calls[r.call_id]["arguments"]["path"]
        for r in results
        if r.success and r.tool_name == "read_file"
    }
    checks = {
        "completed": task.status.value == "completed",
        "sources_unchanged": hashes(repository) == before,
        "definition_source_read": "lib.py" in reads,
        "no_compaction": task.report.context_compactions == 0,
        "usage_known": task.report.unknown_model_usage_calls == 0
        and task.report.unknown_usage_attempts == 0,
        "config_persisted": store.get_task(task.id).execution.python_navigation == "jedi_v1",
    }
    if case == "alias_and_references":
        payloads = [json.loads(r.output) for r in nav if r.success]
        definitions = [p for p in payloads if p["query"]["operation"] == "definition"]
        references = [p for p in payloads if p["query"]["operation"] == "references"]
        checks.update(
            {
                "alias_resolves_to_lib": any(
                    any(c["path"] == "lib.py" and c["line"] == 1 for c in p["candidates"])
                    for p in definitions
                ),
                "references_include_both_callers": any(
                    {"main.py", "caller.py"} <= {c["path"] for c in p["candidates"]}
                    for p in references
                ),
                "unrelated_excluded": all(
                    c["path"] != "unrelated.py" for p in payloads for c in p["candidates"]
                ),
                "candidate_hashes_match": bool(payloads)
                and all(
                    c["source_sha256"] == before[c["path"]]
                    for p in payloads
                    for c in p["candidates"]
                ),
                "callers_read": {"main.py", "caller.py"} <= reads,
                "no_tool_errors": all(r.success for r in results),
            }
        )
    else:
        checks["real_limit_once"] = (
            len(nav) == 1
            and not nav[0].success
            and (json.loads(nav[0].output)["status"] == "resource_limit")
        )
        after = results[results.index(nav[0]) + 1 :] if nav else []
        checks["fallback_after_error"] = {"search_text", "read_file"} <= {
            r.tool_name for r in after if r.success
        }
        checks["no_other_tool_errors"] = all(r.success for r in results if r not in nav)
        checks["padding_not_read"] = "oversized.py" not in reads
    return {
        "case": case,
        "passed": all(checks.values()),
        "checks": checks,
        "answer": task.result,
        "api_requests": task.report.provider_requests,
        "report": task.report.model_dump(mode="json"),
        "navigation": [json.loads(r.output) for r in nav],
        "tool_sequence": [
            {"name": r.tool_name, "success": r.success, "arguments": calls[r.call_id]["arguments"]}
            for r in results
        ],
    }


def run_case(directory, case, binding, provider):
    before = prepare(directory / "repo", case)
    task = make_task(directory / "repo", case, binding)
    write_new(directory / "frozen.json", {"task": task.model_dump(mode="json"), "hashes": before})
    (directory / "state").mkdir()
    (directory / "requests").mkdir()
    store = SQLiteStore(directory / "state/state.sqlite")
    runtime = CaptureRuntime(
        provider,
        ToolGateway(
            ToolContext(directory / "repo"), _all_tools(recovery=True, jedi_navigation=True)
        ),
        EventLogger(directory / "state/trace.jsonl"),
        store,
    )
    runtime.capture_directory = directory / "requests"
    result = runtime.run(task)
    write_new(directory / "task-result.json", result.model_dump(mode="json"))
    check = inspect(case, result, store, directory / "repo", before)
    write_new(directory / "checks.json", check)
    write_new(
        directory / "attempts.json",
        [a.model_dump(mode="json") for a in store.list_task_provider_attempts(task.id)],
    )
    return check


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--execute-authorized", action="store_true")
    args = parser.parse_args()
    if not args.execute_authorized:
        parser.error("explicit authorization required")
    binding = ProviderBinding.model_validate_json(args.binding.read_text(encoding="utf-8"))
    if binding.profile_id != "local-openai" or binding.model != "gpt-6.1-sol":
        raise ValueError("frozen provider/model mismatch")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    write_new(
        output / "manifest.json",
        {
            "cases": CASES,
            "binding": binding.model_dump(mode="json"),
            "purpose": "prompted engineering smoke, not retrieval efficacy or benchmark",
            "actual_billing": "unknown; configured reservation rates are placeholders",
        },
    )
    credential = CredentialResolver().resolve(binding, env_file=args.env_file)
    checks = []
    for case in CASES:
        print(json.dumps({"started": case}), flush=True)
        provider = ProviderFactory().create(
            binding,
            HttpxTransport(binding.base_url, credential=credential, config=binding.transport),
        )
        check = run_case(output / case, case, binding, provider)
        checks.append(check)
        print(
            json.dumps({"case": case, "passed": check["passed"], "checks": check["checks"]}),
            flush=True,
        )
        if not check["passed"]:
            break
    write_new(
        output / "summary.json",
        {"passed": len(checks) == len(CASES) and all(c["passed"] for c in checks), "cases": checks},
    )


if __name__ == "__main__":
    main()
