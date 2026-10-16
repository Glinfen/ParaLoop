"""Test-only writer injection for existing crash and consistency scenarios.

The overrides attach to the real writer entry, including saves made by context
publication. Production services never call a Runtime compatibility method.
"""

from patchloop.runtime import AgentRuntime


class WriterHookRuntime(AgentRuntime):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._save_checkpoint_for_test = self._writer.save_checkpoint
        self._persist_task_for_test = self._writer.persist_task
        self._writer.save_checkpoint = self._persist_checkpoint
        self._writer.persist_task = self._persist_task

    def _persist_checkpoint(self, checkpoint):
        return self._save_checkpoint_for_test(checkpoint)

    def _persist_task(self, task):
        return self._persist_task_for_test(task)
