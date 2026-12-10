"""Shared pytest fixtures."""

from collections.abc import Iterator
from dataclasses import replace

import pytest
from django.core.cache import caches
from django.test import override_settings
from django.utils import timezone

from openedx_search.adapters import DriftStatus, clear_adapter_registry, register_adapter
from openedx_search.config import BackendConfig
from openedx_search.models import SearchIndexState
from openedx_search.registry import clear_registry, register_use_case
from openedx_search.schema import FINGERPRINT_VERSION
from tests.fakes import SIMPLE_REGISTRATION, FakeAdapter

# The library adds UNKNOWN and SCHEMA_CHANGED itself; these are the statuses an
# adapter reports.
ADAPTER_DRIFT_STATUSES = (
    DriftStatus.IN_SYNC,
    DriftStatus.MISSING,
    DriftStatus.SETTINGS,
    DriftStatus.REBUILD_REQUIRED,
    DriftStatus.INCOMPATIBLE,
)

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
def isolated_cache():
    """Keep a rebuild lease from leaking between tests."""
    caches["default"].clear()
    yield
    caches["default"].clear()


@pytest.fixture
def fake_adapter():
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


@pytest.fixture
def fake_adapters():
    """Register one use case per adapter drift status, each with a recording adapter."""
    adapters = {}
    for status in ADAPTER_DRIFT_STATUSES:
        registration = replace(SIMPLE_REGISTRATION, use_case=f"uc_{status}", index=f"index_{status}")
        register_use_case(registration)
        if status is not DriftStatus.MISSING:
            SearchIndexState.objects.create(
                use_case=registration.use_case,
                backend="default",
                index=registration.index,
                version=registration.schema.version,
                fingerprint_version=FINGERPRINT_VERSION,
                fingerprint=registration.schema.fingerprint(),
                declaration=registration.schema.canonical_declaration(),
                reconciled_at=timezone.now(),
            )

    def factory(registration, backend):
        adapter = adapters[registration.use_case] = FakeAdapter(registration, backend)
        adapter.drift_status = DriftStatus(registration.use_case.removeprefix("uc_"))
        return adapter

    register_adapter("fake", factory)
    with override_settings(
        OPENEDX_SEARCH_BACKENDS=FAKE_BACKENDS,
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        yield adapters
