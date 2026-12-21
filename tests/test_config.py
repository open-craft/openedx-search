"""Tests for backend selection from deployment settings."""

import pytest
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from openedx_search.config import (
    BackendConfig,
    BackendNotConfigured,
    BackendNotFound,
    get_backend_config,
    get_rebuild_cache,
    get_rebuild_window,
)

MEILISEARCH = {
    "engine": "meilisearch",
    "url": "http://localhost:7700",
    "api_key": "write-secret",
}


def test_no_default_raises() -> None:
    """An unconfigured deployment fails instead of picking an engine."""
    with override_settings(OPENEDX_SEARCH_BACKENDS={}, OPENEDX_SEARCH_DEFAULT_BACKEND=None):
        with pytest.raises(BackendNotConfigured):
            get_backend_config()


def test_resolves_default_backend() -> None:
    """The deployment default is used when there is no override."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": MEILISEARCH},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        config = get_backend_config()

    assert config.name == "default"
    assert config.engine == "meilisearch"
    assert config.url == "http://localhost:7700"
    assert config.api_key == "write-secret"


def test_use_case_override_wins() -> None:
    """A per-use-case backend overrides the deployment default."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={
            "default": MEILISEARCH,
            "typesense": {
                "engine": "typesense",
                "url": "http://typesense:8108",
                "api_key": "typesense-secret",
            },
        },
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
        OPENEDX_SEARCH_USE_CASE_BACKENDS={"forum": "typesense"},
    ):
        assert get_backend_config("forum").engine == "typesense"
        assert get_backend_config("studio_course").engine == "meilisearch"


def test_unknown_backend_raises() -> None:
    """The selected name must exist in the declared backends."""
    with override_settings(OPENEDX_SEARCH_BACKENDS={}, OPENEDX_SEARCH_DEFAULT_BACKEND="missing"):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_non_string_use_case_backend_raises() -> None:
    """A non-string override is a configuration error, not a TypeError."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": MEILISEARCH},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
        OPENEDX_SEARCH_USE_CASE_BACKENDS={"forum": ["typesense"]},
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config("forum")


def test_non_string_default_backend_raises() -> None:
    """A non-string default is a configuration error, not a TypeError."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": MEILISEARCH},
        OPENEDX_SEARCH_DEFAULT_BACKEND=["default"],
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_backend_without_engine_raises() -> None:
    """A backend entry needs an engine."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": {"url": "http://localhost", "api_key": "secret"}},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_backend_without_url_raises() -> None:
    """A backend entry needs a connection URL."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": {"engine": "meilisearch", "api_key": "secret"}},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_backend_without_api_key_raises() -> None:
    """A backend entry needs a write key."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": {"engine": "meilisearch", "url": "http://localhost:7700"}},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_unknown_backend_key_raises() -> None:
    """A typo in a key fails instead of being ignored."""
    entry = dict(MEILISEARCH, **{"api-key": "typo"})
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": entry},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        with pytest.raises(BackendNotFound, match="api-key"):
            get_backend_config()


def test_keys_are_hidden_and_settings_are_frozen() -> None:
    """Credentials are left out of the repr and the config is immutable."""
    config = BackendConfig(
        name="default",
        engine="typesense",
        url="http://typesense:8108",
        api_key="write-secret",
        search_api_key="search-secret",
    )

    assert "write-secret" not in repr(config)
    assert "search-secret" not in repr(config)
    assert "typesense:8108" in repr(config)
    with pytest.raises(AttributeError):
        config.api_key = "other"


def test_resolves_search_api_key() -> None:
    """The search key is a first-class field."""
    entry = dict(MEILISEARCH, engine="typesense", search_api_key="search-secret")
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": entry},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        config = get_backend_config()

    assert config.search_api_key == "search-secret"
    assert "search-secret" not in repr(config)


def test_search_api_key_is_optional() -> None:
    """Meilisearch mints tenant tokens from the write key."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": MEILISEARCH},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        assert get_backend_config().search_api_key is None


def test_invalid_search_api_key_raises() -> None:
    """An empty search key is a configuration error, not a silent None."""
    entry = dict(MEILISEARCH, engine="typesense", search_api_key="")
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": entry},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_public_url_defaults_to_connection_url() -> None:
    """A single-host deployment uses one URL for both."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": MEILISEARCH},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        assert get_backend_config().public_url == "http://localhost:7700"


def test_public_url_can_differ_from_connection_url() -> None:
    """The browser URL can be the proxied address while the backend uses the internal one."""
    entry = dict(MEILISEARCH, public_url="https://search.example.com")
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": entry},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        config = get_backend_config()

    assert config.url == "http://localhost:7700"
    assert config.public_url == "https://search.example.com"


def test_invalid_public_url_raises() -> None:
    """An empty public URL is a configuration error."""
    entry = dict(MEILISEARCH, public_url="")
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": entry},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_non_mapping_backends_raise() -> None:
    """The backends setting must be a mapping."""
    with override_settings(OPENEDX_SEARCH_BACKENDS="not-a-mapping", OPENEDX_SEARCH_DEFAULT_BACKEND="default"):
        with pytest.raises(BackendNotConfigured):
            get_backend_config()


def test_non_mapping_use_case_backends_raise() -> None:
    """The per-use-case overrides must be a mapping."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": MEILISEARCH},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
        OPENEDX_SEARCH_USE_CASE_BACKENDS="not-a-mapping",
    ):
        with pytest.raises(BackendNotConfigured):
            get_backend_config()


def test_non_mapping_backend_entry_raises() -> None:
    """Each backend entry must be a mapping."""
    with override_settings(
        OPENEDX_SEARCH_BACKENDS={"default": "meilisearch"},
        OPENEDX_SEARCH_DEFAULT_BACKEND="default",
    ):
        with pytest.raises(BackendNotFound):
            get_backend_config()


def test_rebuild_cache_defaults_to_the_default_alias() -> None:
    """The lease uses the default cache unless configured otherwise."""
    assert get_rebuild_cache() is caches["default"]


def test_rebuild_cache_rejects_an_unknown_alias() -> None:
    """A typo in the alias fails instead of silently using another cache."""
    with override_settings(OPENEDX_SEARCH_CACHE_ALIAS="missing"):
        with pytest.raises(ImproperlyConfigured, match="missing"):
            get_rebuild_cache()


@pytest.mark.parametrize(
    ("backend", "message"),
    [
        ("django.core.cache.backends.locmem.LocMemCache", "process-local"),
        ("django.core.cache.backends.dummy.DummyCache", "dummy"),
    ],
)
def test_rebuild_cache_rejects_a_process_local_cache(backend: str, message: str) -> None:
    """A cache that is not shared across writer processes cannot hold the lease."""
    with override_settings(CACHES={"default": {"BACKEND": backend}}):
        with pytest.raises(ImproperlyConfigured, match=message):
            get_rebuild_cache()


def test_rebuild_window_defaults_to_twenty() -> None:
    """The measured Studio window is the default."""
    assert get_rebuild_window() == 20


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "20"])
def test_rebuild_window_rejects_invalid_values(value: str) -> None:
    """The window is a positive integer, not a bool or a string."""
    with override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=value):
        with pytest.raises(ImproperlyConfigured, match="positive integer"):
            get_rebuild_window()


@pytest.mark.parametrize("alias", ["", None])
def test_rebuild_cache_rejects_an_empty_alias(alias: str) -> None:
    """The alias must be a non-empty string."""
    with override_settings(OPENEDX_SEARCH_CACHE_ALIAS=alias):
        with pytest.raises(ImproperlyConfigured, match="cache alias"):
            get_rebuild_cache()


@pytest.mark.parametrize("attribute", ["engine", "url", "api_key"])
def test_backend_config_rejects_an_empty_required_string(attribute: str) -> None:
    """A required connection field cannot be empty."""
    values = {"name": "default", "engine": "meilisearch", "url": "http://x", "api_key": "key"}
    values[attribute] = ""

    with pytest.raises(ValueError, match=attribute):
        BackendConfig(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("attribute", ["search_api_key", "public_url"])
def test_backend_config_rejects_a_non_string_optional(attribute: str) -> None:
    """An optional connection field is a string when set."""
    values = {"name": "default", "engine": "meilisearch", "url": "http://x", "api_key": "key"}
    values[attribute] = 1

    with pytest.raises(TypeError, match=attribute):
        BackendConfig(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("attribute", ["search_api_key", "public_url"])
def test_backend_config_rejects_an_empty_optional(attribute: str) -> None:
    """An optional connection field cannot be empty when set."""
    values = {"name": "default", "engine": "meilisearch", "url": "http://x", "api_key": "key"}
    values[attribute] = ""

    with pytest.raises(ValueError, match=attribute):
        BackendConfig(**values)  # type: ignore[arg-type]
