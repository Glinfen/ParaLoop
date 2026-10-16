"""Synchronous trace adapter; callers retain event and transaction ordering.

The sink reads task identity/configuration, annotates fragment prompt versions,
and appends through the existing EventLogger. Logger errors propagate. No
business state or independent event queue is retained.
"""

from patchloop.domain import Task
from patchloop.events import Event, EventLogger


class RuntimeEvents:
    def __init__(self, logger: EventLogger | None) -> None:
        self.logger = logger

    def __call__(self, event_type: str, task: Task, data: dict[str, object]) -> None:
        if self.logger is not None:
            config = task.execution.tiered_compaction
            if config is not None and config.prompt_version == "fragment_compaction_v1":
                data = {**data, "prompt_version": config.prompt_version}
            self.logger.emit(Event(type=event_type, task_id=task.id, data=data))
