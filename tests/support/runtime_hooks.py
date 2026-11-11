"""Test-only writer injection for existing crash and consistency scenarios.

The overrides attach to the real writer entry, including saves made by context
publication. Production services never call a Runtime compatibility method.
"""

from patchloop.execution.scope import RuntimeExecutionScope
from patchloop.runtime import AgentRuntime


class RuntimeHookRuntime(AgentRuntime):
    """Configure real assembly products after each entry-scoped rebuild."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        assembly = self._assembly
        new_calls = assembly.new_model_calls
        new_context = assembly.new_context_service
        new_memory = assembly.new_context_memory
        assembly.new_model_calls = lambda *a, **kw: self.configure_model_calls(new_calls(*a, **kw))
        assembly.new_context_service = lambda: self.configure_context_service(new_context())
        assembly.new_context_memory = lambda task: self.configure_context_memory(
            task, new_memory(task)
        )

    def configure_model_calls(self, calls):
        return calls

    def configure_context_service(self, service):
        return service

    def configure_context_memory(self, task, memory):
        return memory


def intercept_model_calls(runtime, intercept):
    """Wrap execute on every rebuilt service, including compression requests.

    Returns a restore function so a crash fixture can resume the same runtime.
    """
    assembly = runtime._assembly
    factory = assembly.new_model_calls

    def new_calls(*args, **kwargs):
        calls = factory(*args, **kwargs)
        execute = calls.execute
        calls.execute = lambda *a, **kw: intercept(execute, *a, **kw)
        return calls

    assembly.new_model_calls = new_calls

    def restore():
        assembly.new_model_calls = factory

    return restore


def install_scope_clock(monkeypatch, clock):
    """Inject time at the real resource-scope constructor, before service wiring."""
    initialize = RuntimeExecutionScope.__init__

    def with_clock(scope, *args, **kwargs):
        initialize(scope, *args, **{**kwargs, "clock": clock})

    monkeypatch.setattr(RuntimeExecutionScope, "__init__", with_clock)


class WriterHookRuntime(RuntimeHookRuntime):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._save_checkpoint_for_test = self._assembly.writer.save_checkpoint
        self._persist_task_for_test = self._assembly.writer.persist_task
        self._assembly.writer.save_checkpoint = self._persist_checkpoint
        self._assembly.writer.persist_task = self._persist_task

    def _persist_checkpoint(self, checkpoint):
        return self._save_checkpoint_for_test(checkpoint)

    def _persist_task(self, task):
        return self._persist_task_for_test(task)
