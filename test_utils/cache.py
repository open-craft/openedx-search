"""Cache backend used by the test settings."""

from __future__ import annotations

from typing import Any

from django.core.cache.backends.base import BaseCache

_MISSING = object()


class TestSharedCache(BaseCache):
    """In-memory cache that stands in for the shared rebuild cache in tests."""

    def __init__(self, location: str, params: dict[str, Any]) -> None:
        """Create an empty cache."""
        super().__init__(params)
        self._location = location
        self._values: dict[str, Any] = {}

    def add(self, key: str, value: Any, timeout: Any = None, version: int | None = None) -> bool:
        """Store ``value`` unless the key already exists."""
        cache_key = self.make_key(key, version)
        if cache_key in self._values:
            return False
        self._values[cache_key] = value
        return True

    def get(self, key: str, default: Any = None, version: int | None = None) -> Any:
        """Return the value for ``key`` or ``default``."""
        return self._values.get(self.make_key(key, version), default)

    def set(self, key: str, value: Any, timeout: Any = None, version: int | None = None) -> None:
        """Store ``value`` for ``key``."""
        self._values[self.make_key(key, version)] = value

    def touch(self, key: str, timeout: Any = None, version: int | None = None) -> bool:
        """Report whether ``key`` exists."""
        return self.make_key(key, version) in self._values

    def delete(self, key: str, version: int | None = None) -> bool:
        """Remove ``key`` and report whether it existed."""
        cache_key = self.make_key(key, version)
        return self._values.pop(cache_key, _MISSING) is not _MISSING

    def clear(self) -> None:
        """Remove every value."""
        self._values.clear()
