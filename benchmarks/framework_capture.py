"""Evaluation-only snapshots around the unchanged production execution methods."""

from pathlib import Path

from benchmarks.post_stability_common import digest, read, sha
from patchloop.context.presentation import semantic_hash
from patchloop.evaluation.swebench import write_json
from patchloop.providers.continuation import ContinuationCodec
from patchloop.runtime import AgentRuntime


class AttributionRuntime(AgentRuntime):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        new_calls = self._assembly.new_model_calls
        new_context = self._assembly.new_context_service
        self._assembly.new_model_calls = lambda *a, **kw: self.configure_model_calls(
            new_calls(*a, **kw)
        )
        self._assembly.new_context_service = lambda: self.configure_context_service(new_context())

    def _capture_directory(self):
        if self.state_store is None:
            raise ValueError("attribution capture requires durable state")
        directory = self.state_store.path.parent / "context-captures"
        if directory.resolve().is_relative_to(self.gateway.context.repository.resolve()):
            raise ValueError("capture storage must be outside the model-readable corpus")
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @staticmethod
    def _save(path: Path, value):
        if path.exists():
            if read(path) != value:
                raise ValueError("frozen attribution artifact changed")
        else:
            write_json(path, value)

    def configure_model_calls(self, calls):
        original_execute = calls.execute

        def execute(policy, request, admission_policy, *, emit):
            value = request.model_dump(mode="json", exclude={"total_timeout_seconds"})
            path = (
                self._capture_directory() / "requests" / f"{digest(request.request_id)[:20]}.json"
            )
            self._save(
                path,
                {
                    "request": value,
                    "input_digest": ContinuationCodec.input_digest(
                        {k: v for k, v in value.items() if k != "request_id"}
                    ),
                    "visibility": "prepared_only_verify_receipt_before_use",
                },
            )
            return original_execute(policy, request, admission_policy, emit=emit)

        calls.execute = execute
        return calls

    def configure_context_service(self, service):
        original = service._compact_layered_window

        def _compact_layered_window(
            task,
            state,
            messages,
            specifications,
            engine,
            budget,
            builder,
            execution_state,
            notes,
            environment,
            *,
            hard,
        ):
            cache = service._require_cache()
            source_hash = semantic_hash(
                {
                    "epoch": cache.epoch_id,
                    "messages": [m.model_dump(mode="json") for m in messages],
                    "tools": [t.model_dump(mode="json") for t in specifications],
                }
            )
            label = f"step-{state.next_step_index:04}-{source_hash[:16]}"
            directory = self._capture_directory() / label
            source_path = directory / "source.json"
            projections = {
                "messages": [m.model_dump(mode="json") for m in messages],
                "tools": [t.model_dump(mode="json") for t in specifications],
                "state": execution_state.model_dump(mode="json"),
                "notes": [n.model_dump(mode="json") for n in notes],
                "environment": environment,
                "epoch_id": cache.epoch_id,
            }
            if source_path.exists():
                old = read(source_path)
                if any(old[k] != v for k, v in projections.items()):
                    raise ValueError("attribution source changed on recovery")
            else:
                self._save(
                    source_path,
                    {
                        **projections,
                        "task": self.state_store.get_task(task.id).model_dump(mode="json"),
                        "history": [
                            h.model_dump(mode="json") for h in service._tiered_source_history(task)
                        ],
                        "root_count": cache.append_only_state.root_prefix_message_count,
                        "publication": (
                            state.context_publication_state.model_dump(mode="json")
                            if state.context_publication_state
                            else None
                        ),
                        "source_fingerprint": source_hash,
                        "prior_compactions": state.context_compactions,
                        "prior_reductions": state.context_reductions,
                        "evidence_origin": "before_this_compaction; may contain earlier summaries",
                    },
                )
            updated, window = yield from original(
                task,
                state,
                messages,
                specifications,
                engine,
                budget,
                builder,
                execution_state,
                notes,
                environment,
                hard=hard,
            )
            intent = updated.last_tiered_compaction or updated.last_context_reduction
            # Select by source, not by whether an older summary happens to exist.
            if intent is None or intent.source_fingerprint != source_hash:
                intent = updated.last_context_reduction
            if intent is None or intent.source_fingerprint != source_hash:
                raise ValueError("published capture is not linked to the frozen source")
            self._save(
                directory / "publication.json",
                {
                    "source_sha256": sha(source_path),
                    "intent": intent.model_dump(mode="json"),
                    "messages": [m.model_dump(mode="json") for m in window.messages],
                    "visibility": "published_layout_verify_later_request_before_use",
                },
            )
            return updated, window

        service._compact_layered_window = _compact_layered_window
        return service
