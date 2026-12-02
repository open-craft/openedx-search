"""Shared pytest fixtures."""

from collections.abc import Iterator

import pytest
from django.core.cache import caches
from django.test import override_settings

from openedx_search.adapters import clear_adapter_registry, register_adapter
from openedx_search.config import BackendConfig
from openedx_search.registry import clear_registry, register_use_case
from tests.fakes import SIMPLE_REGISTRATION, FakeAdapter

FAKE_BACKENDS = {
    "default": {"engine": "fake", "url": "http://fake", "api_key": "secret"},
}


@pytest.fixture(autouse=True)
def isolated_registries() -> Iterator[None]:
    """Give every test empty use-case and adapter registries."""
    clear_registry()
    clear_adapter_registry()
    yield
    clear_registry()
    clear_adapter_registry()


@pytest.fixture(autouse=True)
def isolated_cache() -> Iterator[None]:
    """Keep a rebuild lease from leaking between tests."""
    caches["default"].clear()
    yield
    caches["default"].clear()


@pytest.fixture
def fake_adapter() -> Iterator[FakeAdapter]:
    """Register the simple use case and a recording adapter for it."""
    register_use_case(SIMPLE_REGISTRATION)
    adapter = FakeAdapter(
        SIMPLE_REGISTRATION,
        BackendConfig(name="default", engine="fake", url="http://fake", api_key="secret"),
    )
    register_adapter("fake", lambda registration, backend: adapter)
    with override_settings(
        OPENEDX_SEARCH_BACKENDS=FAKE_BACKENDS,
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        yield adapter
