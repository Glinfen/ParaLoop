"""At most four detached reads, with ordered coordinator-only settlement."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from time import monotonic

from patchloop.domain import Task, ToolCall
from patchloop.execution.models import Effect
from patchloop.execution.runtime_contracts import ToolExecutionReceipt
from patchloop.execution.tool_execution import ToolExecutionService
from patchloop.sandbox import SandboxCleanupError
from patchloop.tools.invocation import Continuation, FinishReady, ReadOutcome, ReadSnapshot


@dataclass
class Slot:
    position: int
    flow: Continuation[ToolExecutionReceipt]
    invocation: ReadSnapshot | FinishReady
    future: Future[ReadOutcome | None]


class ToolBatchScheduler:
    def __init__(
        self,
        service: ToolExecutionService,
        task: Task,
        calls: list[ToolCall],
        effects: list[Effect],
        input_sequence: int,
        probe: Callable[[], None],
    ) -> None:
        self.service, self.task, self.calls = service, task, calls
        self.effects, self.input_sequence, self.probe = effects, input_sequence, probe
        self.receipts: dict[int, ToolExecutionReceipt] = {}

    def get(self, position: int) -> ToolExecutionReceipt:
        if position in self.receipts:
            return self.receipts.pop(position)
        if self.task.execution.tool_scheduling_policy == "read_parallel_v1":
            self._group(position)
        if position in self.receipts:
            return self.receipts.pop(position)
        return self.service.execute_or_replay(
            self.task,
            self.calls[position],
            effect=self._effect(position),
            expected_input_sequence=self.input_sequence,
        )

    def _effect(self, position: int) -> Effect | None:
        return self.effects[position] if position < len(self.effects) else None

    def _settle(self, slot: Slot) -> None:
        try:
            try:
                outcome = slot.future.result()
            except BaseException as exc:
                invocation = slot.flow.throw(exc)
            else:
                invocation = slot.flow.send(outcome)
            # Only the read body crosses into the executor. Finish and persistence
            # resume here, on the caller's thread, using the serial implementation.
            while isinstance(invocation, FinishReady):
                invocation = slot.flow.send(None)
            raise RuntimeError("one call yielded multiple read bodies")
        except StopIteration as done:
            self.receipts[slot.position] = done.value

    def _group(self, position: int) -> None:
        slots: list[Slot] = []
        pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="patchloop-read")
        failure: BaseException | None = None
        try:
            for index in range(position, min(position + 4, len(self.calls))):
                self.probe()
                if not self.service.can_dispatch_read(
                    self.task, self.calls[index], self._effect(index), len(slots)
                ):
                    break
                flow = self.service.execution_stages(
                    self.task,
                    self.calls[index],
                    effect=self._effect(index),
                    expected_input_sequence=self.input_sequence,
                    staged=True,
                )
                try:
                    invocation = next(flow)
                except StopIteration as done:
                    self.receipts[index] = done.value
                    break
                future: Future[ReadOutcome | None]
                if isinstance(invocation, FinishReady):
                    # Rejected/replayed calls have no body to send to a worker.
                    future = Future()
                    future.set_result(None)
                else:
                    future = pool.submit(invocation.run)
                slots.append(Slot(index, flow, invocation, future))
            while slots:
                self.probe()
                if not slots[0].future.done():
                    wait([slots[0].future], timeout=0.1)
                    continue
                self._settle(slots.pop(0))
        except BaseException as exc:
            failure = exc
        finally:
            for slot in slots:
                if isinstance(slot.invocation, ReadSnapshot):
                    slot.invocation.cancellation.set()
            deadline = monotonic() + 2
            while any(not slot.future.done() for slot in slots) and monotonic() < deadline:
                wait([slot.future for slot in slots], timeout=0.1)
            if any(not slot.future.done() for slot in slots):
                pool.shutdown(wait=False, cancel_futures=True)
                raise SandboxCleanupError("parallel reads did not quiesce; recovery required")
            pool.shutdown(wait=True)
            # Preserve completed results and cancelled reads before propagating a
            # control boundary. Lease guards still prohibit commits after lease loss.
            if failure is not None:
                for slot in slots:
                    try:
                        self._settle(slot)
                    except BaseException:
                        slot.flow.close()
                        break
                raise failure
