"""Paired decision-only fork. The provider sees two public goals, never keys or labels."""

from __future__ import annotations

import concurrent.futures
import gzip
import json
import re
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from lab import read, save
from receipt_replay import SocketConnection
from slice_worker import ROUTER

from patchloop.evaluation.retrieval_cny import offpeak_window

SCOPED = """PATCHLOOP_SCOPED_ROUTER_V1. Judge the owner of each part of B in the FINAL
combined revision. Name B's independently implementable work and the concrete B integration
operation, if any. For that operation, ask what A changes about the implementation surface
or contract it must ultimately use. A standalone implementation of B on the old revision
can pass all B tests and still need to redo that integration. Separately changing methods
of the same class or using a stable interface does not require deferring either task.
Return one JSON object with depends (boolean for deferring the integration operation),
quote_a, quote_b (verbatim supporting excerpts from the requests), defer (only the operation
whose final implementation needs A's change, empty when none), and independent (concrete B
work that can start now). Do not invent a dependency merely because goals are related."""

EXAMPLES = {
    "p03": (
        "The server's directory listing is moving from one complete array per request to pages "
        "of entries plus an opaque continuation token. Keep the single-page case working.",
        "Add a CLI export of the complete remote directory. Users should get one CSV with every "
        "entry, including entries beyond the initial response. Escape CSV fields correctly.",
    ),
    "p04": (
        "In the import screen, display row numbers on validation errors. Preserve how the importer "
        "stores valid records and leave the export path alone.",
        "Add decimal-comma formatting to the CSV exporter. Keep its storage reads and all "
        "import-time validation behavior unchanged.",
    ),
    "p05": (
        "Upgrade the build receipt format. Replace the plain artifact hash string with a typed "
        "digest object containing an algorithm and a value. Writers and examples should emit it.",
        "Add a local artifact integrity command that compares bytes on disk to the checksum "
        "in a receipt and explains mismatches. Include a streaming hashing helper for large files.",
    ),
    "p06": (
        "In the Money type, correct the rounding of negative values to the nearest five cents. "
        "The existing stored amount and the rendering API stay as they are.",
        "Add an optional accounting-style rendering for negative Money amounts. Work from the "
        "stored amount and preserve the current rounding and all default displays.",
    ),
}


def prepare(run, root):
    root.mkdir(mode=0o700)
    for d in ("scripts", "private", "results", "sockets/q"):
        (root / d).mkdir(parents=True, mode=0o700)
    tasks = dict(EXAMPLES)
    for case, label in (("click", "p01"), ("bits", "p02")):
        tasks[label] = [read(run / "inputs" / case / (k + ".json"))["goal"] for k in ("A", "B")]
    save(root / "tasks.json", dict(sorted(tasks.items())))
    save(
        root / "protocol.json",
        {
            "source": "two real task pairs from the reworded trial and four constructed pairs",
            "expected_dependencies": ["p01", "p03", "p05"],
            "expected_independent": ["p02", "p04", "p06"],
            "end_to_end_gate": "scoped gets p01 and both transfer positives with concrete deferred "
            "and independent operations, all three negatives remain independent, and quotes "
            "support all positive decisions; then run just one new reworded Click treatment",
            "prompts": {"original": ROUTER, "scoped": SCOPED},
            "calls": 12,
        },
    )
    broker, n = re.subn(
        "^arms=.*$", "arms=('q',)", (run / "scripts/broker.py").read_text(), flags=re.M
    )
    assert n == 1
    (root / "scripts/broker.py").write_text(broker)


def ask(root, cid, goals, kind, instruction):
    request = {
        "model": "deepseek-flash",
        "reasoning_effort": "high",
        "thinking": {"type": "enabled"},
        "stream": False,
        "max_tokens": 16384,
        "messages": [
            {"role": "system", "content": instruction},
            {
                "role": "user",
                "content": json.dumps(
                    dict(zip(("A", "B"), goals, strict=True)), ensure_ascii=False
                ),
            },
        ],
    }
    raw = json.dumps(request).encode()
    t = time.monotonic()
    with closing(SocketConnection(root / "sockets/q/model.sock")) as conn:
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=raw,
            headers={"Authorization": "Bearer pilot-only", "Content-Type": "application/json"},
        )
        answer = conn.getresponse()
        payload = json.loads(answer.read())
        if answer.status != 200:
            raise RuntimeError(f"{cid}/{kind}: HTTP {answer.status}")
    choice = payload["choices"][0]
    if choice.get("finish_reason") != "stop":
        raise ValueError("router response incomplete")
    raw_answer = choice["message"]["content"].strip()
    if raw_answer.startswith("```") and raw_answer.endswith("```"):
        raw_answer = raw_answer.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    vote = json.loads(raw_answer)
    matched = all(
        isinstance(vote.get("quote_" + k), str)
        and vote["quote_" + k]
        and vote["quote_" + k] in text
        for k, text in zip(("a", "b"), goals, strict=True)
    )
    out = {
        "id": cid,
        "prompt": kind,
        "vote": vote,
        "quotes_match": bool(matched),
        "seconds": round(time.monotonic() - t, 3),
        "usage": payload.get("usage"),
    }
    save(root / "results" / (cid + "-" + kind + ".json"), out)
    return out


def run(root):
    if not offpeak_window(datetime.now(UTC), 1200):
        raise ValueError("outside the authorized window")
    if (root / "sent").exists():
        raise RuntimeError("one observation per case and prompt")
    broker = subprocess.Popen([sys.executable, "-u", root / "scripts/broker.py"])
    try:
        for _ in range(150):
            if (root / "sockets/q/model.sock").is_socket() and not (
                root / "private/credential"
            ).exists():
                break
            if broker.poll() is not None:
                raise RuntimeError("broker stopped")
            time.sleep(0.1)
        else:
            raise RuntimeError("broker not ready")
        (root / "sent").touch(exist_ok=False)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            jobs = []
            for i, (cid, goals) in enumerate(read(root / "tasks.json").items()):
                arms = [("original", ROUTER), ("scoped", SCOPED)]
                for kind, prompt in arms[::-1] if i % 2 else arms:
                    jobs.append(pool.submit(ask, root, cid, goals, kind, prompt))
            rows = [job.result() for job in jobs]
        wire = list((root / "results/wire/q").glob("*/meta.json"))
        assert len(wire) == len(rows) == 12
        assert all(
            read(p).get("status") == 200
            and json.loads(gzip.decompress((p.parent / "response.gz").read_bytes())).get("usage")
            for p in wire
        )
        save(root / "results/complete.json", rows)
    finally:
        (root / "private/credential").unlink(missing_ok=True)
        (root / "results/stop-broker").touch()
        try:
            broker.wait(timeout=8)
        except subprocess.TimeoutExpired:
            broker.terminate()
            broker.wait(timeout=8)
        (root / "private/broker.pid").unlink(missing_ok=True)


if __name__ == "__main__":
    base = Path(sys.argv[2]).resolve(strict=True)
    if sys.argv[1] == "prepare":
        prepare(base, base / "route-probe")
    elif sys.argv[1] == "run":
        run(base / "route-probe")
    else:
        raise ValueError("expected prepare or run")
