"""Bounded, streaming stdout/stderr collection for sandboxed processes."""

from __future__ import annotations

import codecs
import subprocess
import threading
from collections.abc import Callable
from time import monotonic
from typing import BinaryIO

from pydantic import BaseModel, Field


class CapturedOutput(BaseModel):
    stdout_head: str = ""
    stderr_head: str = ""
    stdout_chars: int = 0
    stderr_chars: int = 0
    stdout_tail: str = ""
    stderr_tail: str = ""
    stdout_bytes: int = Field(default=0, ge=0)
    stderr_bytes: int = Field(default=0, ge=0)
    truncated: bool = False
    stdout_history: str = ""
    stderr_history: str = ""
    history_missing_bytes: int = Field(default=0, ge=0)
    history_capture_incomplete: bool = False


class OutputCollectionError(RuntimeError):
    captured: CapturedOutput | None = None


class OutputCollectionTimeout(OutputCollectionError):
    pass


class OutputCollectionInterrupted(OutputCollectionError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _TailBuffer:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.tail = ""
        self.head = ""
        self.byte_count = 0
        self.char_count = 0
        self.lock = threading.Lock()

    def append(self, raw: bytes, decoded: str) -> None:
        with self.lock:
            self.byte_count += len(raw)
            self.char_count += len(decoded)
            if decoded:
                self.head += decoded[: max(0, self.limit - len(self.head))]
                self.tail = (self.tail + decoded)[-self.limit :]

    def finish(self, decoded: str) -> None:
        with self.lock:
            self.char_count += len(decoded)
            if decoded:
                self.head += decoded[: max(0, self.limit - len(self.head))]
                self.tail = (self.tail + decoded)[-self.limit :]

    def snapshot(self) -> tuple[str, int, int]:
        with self.lock:
            return self.tail, self.byte_count, self.char_count


class _HistoryCapture:
    def __init__(self, limit: int, first_record: threading.Event | None = None) -> None:
        self.limit = limit
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.missing_bytes = 0
        self.lock = threading.Lock()
        self.first_record = first_record

    def append(self, stream_name: str, raw: bytes) -> None:
        with self.lock:
            target = self.stdout if stream_name == "stdout" else self.stderr
            available = max(0, self.limit - len(self.stdout) - len(self.stderr))
            target.extend(raw[:available])
            self.missing_bytes += len(raw) - min(len(raw), available)
            if stream_name == "stdout" and b"\0" in raw and self.first_record is not None:
                self.first_record.set()

    def snapshot(self) -> tuple[str, str, int]:
        with self.lock:
            return (
                bytes(self.stdout).decode("utf-8", errors="replace"),
                bytes(self.stderr).decode("utf-8", errors="replace"),
                self.missing_bytes,
            )


def _read_stream(
    stream: BinaryIO,
    buffer: _TailBuffer,
    history: _HistoryCapture,
    stream_name: str,
    errors: list[BaseException],
) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while True:
            raw = getattr(stream, "read1", stream.read)(16 * 1024)
            if not raw:
                break
            history.append(stream_name, raw)
            buffer.append(raw, decoder.decode(raw, final=False))
        buffer.finish(decoder.decode(b"", final=True))
    except BaseException as exc:
        errors.append(exc)


def collect_process_output(
    process: subprocess.Popen[bytes],
    *,
    max_output_chars: int,
    deadline: float,
    interruption_probe: Callable[[], str | None] | None,
    terminate: Callable[[str], None],
    readers_started: threading.Event | None = None,
    history_limit_bytes: int = 2 * 1024 * 1024,
    first_stdout_record: threading.Event | None = None,
) -> CapturedOutput:
    """Drain both pipes with a bounded tail and 2 MiB shared history capture.

    ``terminate`` must stop the whole managed process domain and wait for it.  It is
    invoked before readers are joined so descendants cannot keep inherited pipe
    handles open indefinitely.
    """

    if max_output_chars <= 0:
        raise ValueError("max_output_chars must be positive")
    if process.stdout is None or process.stderr is None:
        raise ValueError("stdout and stderr must both be piped")

    stdout_buffer = _TailBuffer(max_output_chars)
    stderr_buffer = _TailBuffer(max_output_chars)
    history = _HistoryCapture(history_limit_bytes, first_stdout_record)
    reader_errors: list[BaseException] = []
    readers = [
        threading.Thread(
            target=_read_stream,
            args=(process.stdout, stdout_buffer, history, "stdout", reader_errors),
            name=f"sandbox-stdout-{process.pid}",
        ),
        threading.Thread(
            target=_read_stream,
            args=(process.stderr, stderr_buffer, history, "stderr", reader_errors),
            name=f"sandbox-stderr-{process.pid}",
        ),
    ]
    for reader in readers:
        reader.start()
    if readers_started is not None:
        readers_started.set()

    pending_error: OutputCollectionError | None = None
    termination_error: BaseException | None = None
    try:
        while process.poll() is None:
            if monotonic() >= deadline:
                try:
                    terminate("timeout")
                except BaseException as exc:
                    termination_error = exc
                pending_error = OutputCollectionTimeout("process output collection timed out")
                break
            reason = None if interruption_probe is None else interruption_probe()
            if reason is not None:
                try:
                    terminate(reason)
                except BaseException as exc:
                    termination_error = exc
                pending_error = OutputCollectionInterrupted(reason)
                break
            threading.Event().wait(0.1)

        join_deadline = monotonic() + 2
        for reader in readers:
            reader.join(max(0.0, join_deadline - monotonic()))
        if any(reader.is_alive() for reader in readers):
            process.stdout.close()
            process.stderr.close()
            for reader in readers:
                reader.join(0.2)
            raise OutputCollectionError("process output pipes did not reach EOF after cleanup")
        if reader_errors:
            raise OutputCollectionError("could not read managed process output") from reader_errors[
                0
            ]
        if termination_error is not None:
            raise termination_error
        stdout_tail, stdout_bytes, stdout_chars = stdout_buffer.snapshot()
        stderr_tail, stderr_bytes, stderr_chars = stderr_buffer.snapshot()
        stdout_history, stderr_history, missing_bytes = history.snapshot()
        captured = CapturedOutput(
            stdout_head=stdout_buffer.head,
            stderr_head=stderr_buffer.head,
            stdout_chars=stdout_chars,
            stderr_chars=stderr_chars,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            stdout_bytes=stdout_bytes,
            stderr_bytes=stderr_bytes,
            truncated=(stdout_chars + stderr_chars) > max_output_chars,
            stdout_history=stdout_history,
            stderr_history=stderr_history,
            history_missing_bytes=missing_bytes,
            history_capture_incomplete=missing_bytes > 0,
        )
        if pending_error is not None:
            pending_error.captured = captured
            raise pending_error
        return captured
    finally:
        if not any(reader.is_alive() for reader in readers):
            process.stdout.close()
            process.stderr.close()


def render_head_tail(captured: CapturedOutput, limit: int) -> tuple[str, bool]:
    """Allocate both streams fairly, counting labels and omission markers."""
    streams, omitted = head_tail_streams(captured, limit)
    result = "\n".join(f"[{name}]\n{text}" for name, text in streams.items())
    return result[:limit], omitted or len(result) > limit


def head_tail_streams(captured: CapturedOutput, limit: int) -> tuple[dict[str, str], bool]:
    """Keep stream identity available to later message-budget allocation."""
    streams = [
        ("stdout", captured.stdout_head, captured.stdout_tail, captured.stdout_chars),
        ("stderr", captured.stderr_head, captured.stderr_tail, captured.stderr_chars),
    ]
    streams = [item for item in streams if item[3]]
    if not streams:
        return {}, False
    labels = [f"[{name}]\n" for name, *_ in streams]
    available = max(0, limit - sum(map(len, labels)) - (len(streams) - 1))
    budgets = [available // len(streams)] * len(streams)
    budgets[-1] += available - sum(budgets)
    if len(streams) == 2:
        for index in range(2):
            spare = max(0, budgets[index] - streams[index][3])
            budgets[index] -= spare
            budgets[1 - index] += spare
    bodies = []
    omitted = False
    for (_, head, tail, count), budget in zip(streams, budgets, strict=True):
        if count <= budget:
            # A complete short stream is in the head buffer; no overlap duplication.
            bodies.append(head[:count])
        else:
            omitted = True
            marker = "\n[… omitted …]\n"
            if budget <= len(marker):
                bodies.append(marker[:budget])
            else:
                content_budget = budget - len(marker)
                front = (content_budget + 1) // 2
                back = content_budget - front
                bodies.append(head[:front] + marker + (tail[-back:] if back else ""))
    return {stream[0]: body for stream, body in zip(streams, bodies, strict=True)}, omitted


def resize_head_tail_streams(streams: dict[str, str], limit: int) -> dict[str, str]:
    """Shrink only visible text, without recovering any previously omitted bytes."""
    captured = CapturedOutput.model_validate(
        {
            f"{name}_{field}": len(text) if field == "chars" else text
            for name, text in streams.items()
            for field in ("head", "tail", "chars")
        }
    )
    return head_tail_streams(captured, limit)[0]
