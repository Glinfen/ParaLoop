"""Offline rubrics only. Never import this module into production compression."""

import json
from pathlib import Path

from patchloop.context.history import HistoryEntry, content_hash, history_id
from patchloop.context.summary_evidence import PROMPT_VERSION, freeze_sources
from patchloop.domain import utc_now
from patchloop.providers.base import ModelMessage
from tests.support.tiered_fixtures import config, response, setup_runtime

FIXTURES = Path(__file__).parents[1] / "fixtures" / "compaction_fidelity"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def history(text, *, kind="tool_result", call_id="call", task_id="task", sequence=1, **kw):
    key = f"{kind}:{call_id}:{sequence}"
    return HistoryEntry(
        task_id=task_id,
        history_id=history_id(task_id, key),
        source_key=key,
        kind=kind,
        call_id=call_id,
        sequence=sequence,
        created_at=utc_now(),
        content=text,
        content_sha256=content_hash(text),
        **kw,
    )


def evidence_source(text='1: observed 中文 \\"value\\"\n2: pending', *, kind="tool_result"):
    raw = json.dumps(
        {"call_id": "call", "tool_name": "read_file", "output": text, "success": True},
        ensure_ascii=False,
    )
    entry = history(raw, kind=kind)
    message = ModelMessage(role="tool", tool_call_id="call", content=raw)
    return freeze_sources([message], [entry], task_id="task", next_messages=[]), entry, message


def candidate(source_id="s0000", quote="1: observed", *, kind="finding", text="Historical finding"):
    return {
        "items": [
            {"kind": kind, "text": text, "evidence": [{"source_id": source_id, "quote": quote}]}
        ],
        "open_questions": [],
    }


def evidence_response(value=None, tier="small"):
    return response(
        {
            "status": "summary",
            "tier": tier,
            "summary": value if value is not None else {"items": [], "open_questions": []},
        }
    )


def setup_evidence_runtime(tmp_path, candidates, *, runtime_class=None, reader=True):
    from patchloop.tools import ToolContext, ToolGateway
    from patchloop.tools.history import ReadHistoryTool
    from patchloop.tools.readonly import ReadFileTool

    runtime, task, provider, store = setup_runtime(
        tmp_path,
        candidates,
        runtime_class=runtime_class,
        tier_config=config(prompt_version=PROMPT_VERSION),
    )
    gateway = ToolGateway(
        ToolContext(Path(task.repository)),
        [ReadFileTool(), *([ReadHistoryTool()] if reader else [])],
    )
    runtime = type(runtime)(provider, gateway, state_store=store)
    return runtime, task, provider, store
