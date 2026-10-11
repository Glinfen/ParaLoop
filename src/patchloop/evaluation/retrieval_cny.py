"""CNY accounting and off-peak admission for explicitly authorized retrieval trials."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

from patchloop.evaluation.swebench import write_json
from patchloop.persistence_contracts import ProviderAttemptRecord, ProviderRequestRecord
from patchloop.providers.base import (
    ModelResponse,
    ModelUsage,
    ProviderControl,
    ProviderEvent,
    ProviderEventObserver,
    ProviderEventType,
    ProviderRequest,
)
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import (
    ProviderBinding,
    ProviderError,
    ProviderErrorKind,
    termination_details,
)

CNY_RATES = {"cache_hit": "0.02", "cache_miss": "1", "output": "4"}
PRICING_URL = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
BEIJING = timezone(timedelta(hours=8))
# Use the advertised service ceiling, not a heuristic tokenizer estimate, to reserve
# each request. This intentionally over-reserves our smaller local context window.
SERVICE_INPUT_CEILING = 1_048_576


def offpeak_window(now: datetime, seconds: float) -> bool:
    """Conservative: ordinary off-peak hours/weekends; no holiday exemption needed."""
    if now.tzinfo is None:
        raise ValueError("timezone-aware clock required")
    for offset in [*range(0, math.ceil(seconds) + 1, 60), math.ceil(seconds)]:
        local = (now + timedelta(seconds=offset)).astimezone(BEIJING)
        if local.weekday() < 5 and (9 <= local.hour < 12 or 14 <= local.hour < 18):
            return False
    return True


def usage_cny(usage: ModelUsage, *, rate_multiplier: int = 1) -> Decimal:
    if (
        usage.input_tokens_reported is not True
        or usage.output_tokens_reported is not True
        or not usage.usage_consistent
    ):
        raise ValueError("usage is unknown")
    hits = usage.cache_hit_tokens
    if hits is None or usage.cache_hit_tokens_source != "reported":
        hits = 0  # Missing cache detail is conservatively charged at cache-miss price.
    if not 0 <= hits <= usage.input_tokens:
        raise ValueError("cache usage is inconsistent")
    return (
        (
            Decimal(hits) * Decimal(CNY_RATES["cache_hit"])
            + Decimal(usage.input_tokens - hits) * Decimal(CNY_RATES["cache_miss"])
            + Decimal(usage.output_tokens) * Decimal(CNY_RATES["output"])
        )
        * rate_multiplier
        / 1_000_000
    )


class CnyTrialProvider:
    """Keep native USD Runtime diagnostics separate from authoritative CNY spend."""

    def __init__(
        self,
        delegate: Any,
        binding: ProviderBinding,
        cap: Decimal,
        receipt: Path,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        peak_upper_bound: bool = False,
        input_ceiling: int = SERVICE_INPUT_CEILING,
    ) -> None:
        if not 0 < input_ceiling <= SERVICE_INPUT_CEILING:
            raise ValueError("invalid input ceiling")
        self.input_ceiling = input_ceiling
        self.rate_multiplier = 2 if peak_upper_bound else 1
        self.delegate = delegate
        self.binding = binding
        self.cap = cap
        self.receipt = receipt
        self.clock = clock
        self.spent = Decimal(0)
        self.unknown = False
        self.blocked_reason: str | None = None
        self.requests: list[dict[str, Any]] = []
        if receipt.exists():
            prior = json.loads(receipt.read_text(encoding="utf-8"))
            if (
                prior.get("rate_multiplier", 1) != self.rate_multiplier
                or prior.get("input_ceiling", SERVICE_INPUT_CEILING) != self.input_ceiling
                or prior.get("currency") != "CNY"
                or prior.get("rates_per_million") != CNY_RATES
                or prior.get("pricing_url") != PRICING_URL
                or Decimal(prior["cap_cny"]) != cap
                or prior.get("binding_fingerprint") != binding.fingerprint
                or prior.get("trial_id") != receipt.stem
            ):
                raise ValueError("receipt protocol, binding, trial or cap mismatch; audit required")
            self.requests = prior["requests"]
            ids = [row["request_id"] for row in self.requests]
            if len(ids) != len(set(ids)):
                raise ValueError("duplicate receipt identities")

            for row in self.requests:
                if row["state"] not in {"settled", "reserved", "unknown"}:
                    raise ValueError("invalid receipt state")
                if row["state"] == "settled":
                    cost = usage_cny(
                        ModelUsage.model_validate(row["usage"]),
                        rate_multiplier=self.rate_multiplier,
                    )
                    if cost != Decimal(row["cost_cny"]):
                        raise ValueError("receipt cost mismatch")
                    self.spent += cost
                else:
                    self.unknown = True
            if self.spent != Decimal(prior["cost_cny"]) or self.spent > cap:
                raise ValueError("receipt total mismatch")
            self.unknown = self.unknown or prior["usage_unknown"]
            self.blocked_reason = prior.get("blocked_reason")

    @property
    def name(self) -> str:
        return str(getattr(self.delegate, "name", "deepseek"))

    def save(self) -> None:
        write_json(
            self.receipt,
            {
                "currency": "CNY",
                "rate_multiplier": self.rate_multiplier,
                "input_ceiling": self.input_ceiling,
                "rates_per_million": CNY_RATES,
                "trial_id": self.receipt.stem,
                "binding_fingerprint": self.binding.fingerprint,
                "pricing_url": PRICING_URL,
                "cost_cny": str(self.spent),
                "cap_cny": str(self.cap),
                "usage_unknown": self.unknown,
                "blocked_reason": self.blocked_reason,
                "requests": self.requests,
            },
        )

    def reject(self, reason: str) -> NoReturn:
        self.blocked_reason = reason
        self.save()
        raise ProviderError(
            ProviderErrorKind.BUDGET_EXCEEDED,
            reason,
            request_sent=False,
            usage_unknown=self.unknown,
        )

    def reconcile(
        self, request: ProviderRequestRecord, attempts: list[ProviderAttemptRecord]
    ) -> None:
        """Settle only new receipts matched to durable, trustworthy attempt evidence.

        This never sends a request or creates a successful response. Old receipts
        lacking an input fingerprint remain unresolved.
        """
        rows = [row for row in self.requests if row["request_id"] == request.request_id]
        if len(rows) != 1 or request.binding_fingerprint != self.binding.fingerprint:
            raise ValueError("CNY reconciliation identity mismatch")
        row = rows[0]
        if not row.get("input_digest") or row["input_digest"] != request.input_digest:
            raise ValueError("CNY reconciliation missing or conflicting frozen input")
        if len(attempts) != 1 or attempts[0].request_id != request.request_id:
            raise ValueError("CNY reconciliation attempt identities require audit")
        attempt = attempts[0]
        usage = attempt.usage
        if usage is None or attempt.usage_conflict:
            raise ValueError("CNY reconciliation has no trustworthy final usage")
        cost = usage_cny(usage, rate_multiplier=self.rate_multiplier)
        if (
            usage.input_tokens > self.input_ceiling
            or usage.output_tokens > row["maximum_output_tokens"]
            or cost > Decimal(row["maximum_cny"])
        ):
            raise ValueError("CNY reconciliation exceeds frozen ceiling")
        if row["state"] == "settled":
            if ModelUsage.model_validate(row["usage"]) != usage or Decimal(row["cost_cny"]) != cost:
                raise ValueError("CNY reconciliation settlement conflict")
            return
        if self.spent + cost > self.cap:
            raise ValueError("CNY reconciliation exceeds trial cap")
        row.update(
            state="settled",
            outcome="succeeded"
            if request.response is not None
            else "failed"
            if attempt.status.value in {"failed", "cancelled"}
            else "interrupted",
            usage=usage.model_dump(mode="json"),
            cost_cny=str(cost),
            reconciliation="sqlite_final_usage",
            finished_utc=self.clock().isoformat(),
        )
        row.update(
            termination_details(
                finish_reason=attempt.finish_reason,
                response_status=attempt.response_status,
                incomplete_reason=attempt.incomplete_reason,
            )
        )
        self.spent += cost
        self.unknown = any(item["state"] != "settled" for item in self.requests)
        self.save()

    def complete_request(
        self,
        request: ProviderRequest,
        *,
        control: ProviderControl | None = None,
        on_event: ProviderEventObserver | None = None,
    ) -> ModelResponse:
        if self.unknown:
            self.reject("prior request usage unknown; never resend")
        if self.binding.transport.max_retries != 0:
            self.reject("CNY trials require max_retries=0 before admission")
        if any(row["request_id"] == request.request_id for row in self.requests):
            self.reject("duplicate request identity")
        now = self.clock()
        duration = min(
            self.binding.transport.total_timeout_seconds,
            request.total_timeout_seconds or self.binding.transport.total_timeout_seconds,
        )
        if self.rate_multiplier == 1 and not offpeak_window(now, duration + 60):
            self.reject("offpeak window too short")
        output = request.max_output_tokens or self.binding.generation.max_output_tokens
        reserve = (
            (Decimal(self.input_ceiling) + Decimal(output) * 4) * self.rate_multiplier / 1_000_000
        )
        if self.input_ceiling != SERVICE_INPUT_CEILING:
            from patchloop.providers.context_budget import admit_context

            admission = admit_context(request, self.binding, task_input_limit=self.input_ceiling)
            if not admission.fits:
                self.reject("request exceeds frozen input/model ceiling")
        if self.spent + reserve > self.cap:
            self.reject("CNY trial allowance cannot reserve next request")
        row: dict[str, Any] = {
            "request_id": request.request_id,
            "state": "reserved",
            "started_utc": now.isoformat(),
            "maximum_cny": str(reserve),
            "maximum_output_tokens": output,
            "input_digest": ContinuationCodec.input_digest(
                request.model_dump(mode="json", exclude={"request_id", "total_timeout_seconds"})
            ),
        }
        self.requests.append(row)
        self.save()  # Crash leaves a durable reservation, never a reason to retry.
        usages: dict[str, ModelUsage] = {}
        conflicts: set[str] = set()
        active_attempt: str | None = None

        def observe(event: ProviderEvent) -> None:
            nonlocal active_attempt
            if event.request_id != request.request_id:
                raise ValueError("CNY event request identity mismatch")
            if event.type is ProviderEventType.ATTEMPT_STARTED:
                active_attempt = event.attempt_id
            if event.type is ProviderEventType.USAGE and event.attempt_id is not None:
                if event.attempt_id != active_attempt:
                    raise ValueError("CNY event attempt identity mismatch")
                if event.usage_conflict:
                    conflicts.add(event.attempt_id)
                    usages.pop(event.attempt_id, None)
                elif (
                    event.usage_final
                    and event.usage is not None
                    and event.attempt_id not in conflicts
                ):
                    prior = usages.get(event.attempt_id)
                    if prior is not None and prior != event.usage:
                        conflicts.add(event.attempt_id)
                        usages.pop(event.attempt_id, None)
                    else:
                        usages[event.attempt_id] = event.usage
            if on_event is not None:
                on_event(event)

        def settle(usage: ModelUsage, outcome: str) -> None:
            cost = usage_cny(usage, rate_multiplier=self.rate_multiplier)
            if (
                usage.input_tokens > self.input_ceiling
                or usage.output_tokens > output
                or cost > reserve
            ):
                raise ValueError("reported usage exceeds reserved service ceiling")
            if self.rate_multiplier == 1 and not offpeak_window(self.clock(), 0):
                raise ValueError("response outside admitted offpeak window")
            self.spent += cost
            row.update(
                state="settled",
                outcome=outcome,
                cost_cny=str(cost),
                usage=usage.model_dump(mode="json"),
                finished_utc=self.clock().isoformat(),
            )
            self.save()

        try:
            response: ModelResponse = self.delegate.complete_request(
                request, control=control, on_event=observe
            )
            if conflicts or len(usages) > 1:
                raise ValueError("CNY attempt accounting requires reconciliation")
            if usages and next(iter(usages.values())) != response.usage:
                raise ValueError("CNY final response usage conflict")
            settle(response.usage, "succeeded")
        except Exception as exc:
            if isinstance(exc, ProviderError):
                row.update(termination_details(**exc.details))
            if isinstance(exc, ProviderError) and len(usages) == 1 and not conflicts:
                try:
                    settle(next(iter(usages.values())), "failed")
                except ValueError:
                    pass
                else:
                    raise
            row.update(state="unknown", error_type=type(exc).__name__)
            self.unknown = True
            self.save()
            raise
        return response
