"""Single real next-action probe at the optional arm's first skipped interface receipt."""

import argparse
import gzip
import hashlib
import http.client
import json
import re
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from lab import read, save

from patchloop.context.history import history_id
from patchloop.context.presentation import recovery_tool_observation
from patchloop.context.tool_batch import bound_tool_batch
from patchloop.domain import ContextFeaturesV1, ErrorKind, ToolCall, ToolResult
from patchloop.evaluation.retrieval_cny import offpeak_window
from patchloop.project.interface_coordination import InterfaceCoordination, InterfaceReceipt
from patchloop.project.interfaces import InterfaceChange
from patchloop.providers.base import ModelMessage
from patchloop.security import SecretRedactor
from patchloop.tools.contracts import backend_failure


def decoded(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def patch(text, call):
    args = call.arguments
    if call.name in ("write_file", "create_file"):
        return args["content"]
    edits = args["edits"] if call.name == "apply_patch" else [args]
    for edit in edits:
        count = edit.get("expected_occurrences", 1)
        assert text.count(edit["old_text"]) == count
        text = text.replace(edit["old_text"], edit["new_text"], count)
    return text


def prepare(run, fork):
    folder = run / "results/click-receipt_optional_v1"
    handoffs = read(folder / "handoffs.json")
    write = next(
        e
        for e in handoffs
        if e["type"] == "project/interface_write"
        and e["data"]["outcome"] == "allowed_without_receipt"
    )
    task, call_id = write["task_id"], write["data"]["call_id"]
    issue = write["data"]["interface_id"]
    notice = next(
        e
        for e in handoffs
        if e["type"] == "project/interface_notice" and e["data"]["interface_id"] == issue
    )
    assert notice["admitted_at"] and notice["admitted_at"] < write["timestamp"]
    assert not any(
        e["type"] == "project/interface_receipt"
        and e["data"]["interface_id"] == issue
        and e["timestamp"] < write["timestamp"]
        for e in handoffs
    )
    data = notice["data"]
    change = InterfaceChange(**{k: data[k] for k in ("path", "symbol", "before", "after")})
    path = write["data"]["path"]
    repo = run / "inputs/click/base"
    base = read(run / "results/protocol.json")["cases"]["click"][2]
    text = subprocess.check_output(["git", "-C", repo, "show", base + ":" + path]).decode()
    with sqlite3.connect(f"file:{folder}/coordination.sqlite?mode=ro", uri=True) as db:
        for cj, rj in db.execute(
            "SELECT call_json,result_json FROM tool_calls "
            "WHERE task_id=? ORDER BY completed_at,call_id",
            (task,),
        ):
            call = ToolCall.model_validate_json(cj)
            if call.arguments.get("path") != path or call.name not in {
                "apply_patch",
                "replace_text",
                "write_file",
                "create_file",
            }:
                continue
            if not json.loads(rj)["success"]:
                continue
            target = patch(text, call)
            if call.id == call_id:
                break
            text = target
        else:
            raise ValueError("no matching successful write in the recorded prefix")
    # Supply journal facts as they stood immediately before this write. Use the frozen gate.
    channel = Mock()
    channel.interfaces.return_value = [(None, change, data)]
    channel._admitted.return_value = True
    channel._stored.return_value = None
    channel.project.coordination = "receipt_required_v1"
    try:
        InterfaceCoordination.before_write(channel, path, text, target, call_id)
    except ValueError as exc:
        message = str(exc)
    else:
        raise ValueError("the native gate did not hold this write")
    assert channel._record.call_args.args[2]["outcome"] == "receipt_required"
    assert issue in message
    wire = run / "results/wire/click-receipt_optional_v1"
    for request in sorted(wire.glob("*/request.json.gz")):
        body = decoded(request)
        last = body["messages"][-1]
        if last.get("role") == "tool" and last.get("tool_call_id") == call_id:
            break
    else:
        raise ValueError("no uncontaminated next request for the chosen write")
    batch = body["messages"][-2].get("tool_calls", [])
    assert len(batch) == 1 and batch[0]["id"] == call_id
    good = json.loads(last["content"])
    assert good["success"] and good["call_id"] == call_id
    prefix_hash = hashlib.sha256(
        json.dumps(body["messages"][:-1], sort_keys=True).encode()
    ).hexdigest()
    failure = backend_failure(
        "execution_error", message, invoked=True, exception_type="ValueError", resource_key=path
    ).model_copy(
        update={"diagnostic_ref": "history:" + history_id(task, "tool-diagnostic:" + call_id)}
    )
    failed = ToolResult(
        call_id=call_id,
        tool_name=call.name,
        success=False,
        error_kind=ErrorKind.EXECUTION_ERROR,
        output=message,
        failure=failure,
    )
    meta = good["metadata"]
    ordinal = int(re.search(r"#(\d+)", meta["toolcall_label"])[1])
    ts = datetime.strptime(meta["timestamp_label"], "[%Y-%m-%d %H:%M:%S] UTC").replace(tzinfo=UTC)
    shown = recovery_tool_observation(
        SimpleNamespace(id=task),
        failed,
        diagnostic=None,
        capture_status="unavailable",
        features=ContextFeaturesV1(),
        ordinal=ordinal,
        event_time=ts,
        max_chars=8000,
    )
    (new,) = bound_tool_batch(
        task,
        [failed],
        per_tool_chars=8000,
        fits=lambda _: True,
        redactor=SecretRedactor(),
        presentations=[ModelMessage(role="tool", content=shown, tool_call_id=call_id)],
        tool_output_policy="bounded_evidence_v2",
        tool_result_presentation="compact_v1",
        recoverable_calls={call_id},
        calls=[call],
    )
    held = json.loads(new.content)
    assert (
        not held["success"]
        and held["history_ref"] == good["history_ref"]
        and held["metadata"] == meta
    )
    last["content"] = new.content
    if body["stream"] or body["model"] != "deepseek-flash" or body["reasoning_effort"] != "high":
        raise ValueError("unexpected provider contract")
    original_next = decoded(request.with_name("response.gz"))["choices"][0]["message"]
    (fork / "request.json.gz").write_bytes(
        gzip.compress(json.dumps(body, ensure_ascii=False).encode())
    )
    save(
        fork / "design.json",
        {
            "case": "first Optional Click write executed without a receipt",
            "source_trace": request.parent.name,
            "source_call": call_id,
            "interface_id": issue,
            "unchanged_message_count": len(body["messages"]) - 1,
            "prefix_hash": prefix_hash,
            "field_changed": "messages[-1].content",
            "native_gate_result": held,
            "recorded_control_next_tools": [
                c["function"]["name"] for c in original_next.get("tool_calls", [])
            ],
            "outcome": (
                "first tool is respond_interface with the addressed ID and three valid fields"
            ),
            "scope": "one next response, no tool execution or joint delivery measurement",
        },
    )
    print("Prepared one held write from", request.parent.name, flush=True)


class SocketConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=1200)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def one_response(run, fork):
    design = read(fork / "design.json")
    if not offpeak_window(datetime.now(UTC), 1200):
        raise ValueError("outside the authorized window")
    results = fork / "results"
    results.mkdir(mode=0o700, exist_ok=True)
    if (fork / "sent").exists() or any((results / "wire").glob("*/*")):
        raise RuntimeError("this paired continuation has already been dispatched")
    (results / "stop-broker").unlink(missing_ok=True)
    scripts = fork / "scripts"
    scripts.mkdir(mode=0o700, exist_ok=True)
    broker_source = (run / "scripts/broker.py").read_text()
    broker_source, changed = re.subn(r"^arms=.*$", "arms=('r',)", broker_source, flags=re.M)
    assert changed == 1
    (scripts / "broker.py").write_text(broker_source)
    broker = subprocess.Popen([sys.executable, "-u", scripts / "broker.py"])
    try:
        sock = fork / "sockets/r/model.sock"
        for _ in range(150):
            if sock.is_socket() and not (fork / "private/credential").exists():
                break
            if broker.poll() is not None:
                raise RuntimeError("private relay stopped")
            time.sleep(0.1)
        else:
            raise RuntimeError("private relay not ready")
        with closing(SocketConnection(sock)) as conn:
            with (fork / "sent").open("x") as marker:
                marker.write(datetime.now(UTC).isoformat())
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=gzip.decompress((fork / "request.json.gz").read_bytes()),
                headers={"Authorization": "Bearer pilot-only", "Content-Type": "application/json"},
            )
            response = conn.getresponse()
            raw = response.read()
            if response.status != 200:
                raise RuntimeError(f"provider returned HTTP {response.status}")
        data = json.loads(raw)
        calls = data["choices"][0]["message"].get("tool_calls") or []
        names = [c["function"]["name"] for c in calls]
        receipt = None
        valid = False
        if names and names[0] == "respond_interface":
            try:
                receipt = InterfaceReceipt.model_validate_json(
                    calls[0]["function"]["arguments"]
                ).model_dump()
                valid = True
            except ValueError:
                pass
        save(
            fork / "outcome.json",
            {
                "http": response.status,
                "next_tools": names,
                "receipt": receipt,
                "valid_schema": valid,
                "addressed": bool(receipt and receipt["interface_id"] == design["interface_id"]),
                "usage": data.get("usage"),
                "executed_tools": 0,
            },
        )
        print(
            "Next tools",
            names,
            "addressed",
            bool(receipt and receipt["interface_id"] == design["interface_id"]),
        )
    finally:
        (fork / "private/credential").unlink(missing_ok=True)
        (results / "stop-broker").touch()
        try:
            broker.wait(timeout=8)
        except subprocess.TimeoutExpired:
            broker.terminate()
            broker.wait(timeout=8)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "run"])
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    fork = root / "single-step-replay"
    fork.mkdir(mode=0o700, exist_ok=True)
    if args.action == "prepare":
        prepare(root, fork)
    else:
        try:
            one_response(root, fork)
        finally:
            (fork / "private/credential").unlink(missing_ok=True)
