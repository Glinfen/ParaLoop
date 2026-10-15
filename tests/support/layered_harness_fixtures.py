"""Explicit zero-cost Provider capacity for tests of the product creation defaults."""

from patchloop.providers import FakeProvider
from patchloop.providers.contracts import (
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderGeneration,
    ProviderPricing,
    ProviderProtocol,
)


def fixture_binding():
    return ProviderBinding(
        profile_id="fixture",
        model="fixture",
        base_url="https://fixture.invalid",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(context_window_tokens=100000, max_output_tokens=8192),
        generation=ProviderGeneration(max_output_tokens=8192),
        pricing=ProviderPricing(version="fixture", input_per_million=0, output_per_million=0),
    )


def bound_fake(responses):
    provider = FakeProvider(responses)
    provider.binding = fixture_binding()
    return provider
