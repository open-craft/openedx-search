"""
Engine adapter contract for openedx-search.

This module is the executable form of ADR 0002's adapter contract. An adapter
implements one engine. The abstract class exists so an engine contribution has
one place to see the full surface.
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from .config import BackendConfig, get_backend_config
from .registry import UseCaseRegistration
from .schema import FIELD_NAME_PATTERN, INDEX_NAME_PATTERN, IndexSchema

__all__ = [
    "Adapter",
    "AdapterError",
    "AdapterFactory",
    "AdapterNotRegistered",
    "CredentialScope",
    "Document",
    "DocumentBatch",
    "DriftStatus",
    "FilterExpression",
    "FilterGroup",
    "FilterOperator",
    "FilterTerm",
    "FilterValue",
    "IncompatibleChange",
    "IndexDrift",
    "PrimaryKey",
    "RebuildTarget",
    "ReconcileResult",
    "SearchCredential",
    "SearchQuery",
    "SearchResult",
    "UnsupportedSchema",
    "WriteFailed",
    "WriteReceipt",
    "clear_adapter_registry",
    "get_adapter",
    "register_adapter",
]

type Document = Mapping[str, Any]
type DocumentBatch = Sequence[Document]
type PrimaryKey = str
type FilterValue = str | int | float | bool | datetime


class AdapterError(RuntimeError):
    """An adapter could not complete an operation."""


class UnsupportedSchema(AdapterError):
    """The adapter cannot represent part of the declared schema."""


class IncompatibleChange(AdapterError):
    """
    The live index differs from the schema in a way the engine cannot change in place.

    The schema's version is unchanged, so ``reconcile`` cannot leave the
    difference for a migration. Bump the schema version and rebuild.
    """


class WriteFailed(AdapterError):
    """
    The engine reported a failed write.

    ``unit`` names the consumer batch that failed, when the write belongs to
    one. It is part of the message as well as the attribute.
    """

    def __init__(self, message: str, *, unit: str | None = None) -> None:
        """Store the unit and include it in the message."""
        self.unit = unit
        super().__init__(f"{message} (unit {unit!r})" if unit is not None else message)

    def with_unit(self, unit: str | None) -> WriteFailed:
        """
        Return this failure with ``unit`` when it does not already have one.

        The returned failure keeps the concrete class, so a subclass stays
        intact. A failure that already names a unit is returned unchanged.
        """
        if self.unit is not None or unit is None:
            return self
        wrapped = type(self)(str(self), unit=unit)
        wrapped.__cause__ = self
        return wrapped


class FilterOperator(StrEnum):
    """
    How a term compares its field to its values.

    ``IN`` matches any listed value, and ``EQ`` matches one value; both are
    exact membership, and adapters render each in their own syntax. The four
    comparisons take exactly one value and match documents whose field is
    ordered against it, for example ``start_date <= <mint time>`` for a
    release-date cutoff.
    """

    IN = "in"
    EQ = "="
    LE = "<="
    LT = "<"
    GE = ">="
    GT = ">"


_SINGLE_VALUE_OPERATORS = frozenset({
    FilterOperator.EQ,
    FilterOperator.LE,
    FilterOperator.LT,
    FilterOperator.GE,
    FilterOperator.GT,
})
_RANGE_OPERATORS = frozenset({FilterOperator.LE, FilterOperator.LT, FilterOperator.GE, FilterOperator.GT})


@dataclass(frozen=True)
class FilterTerm:
    """One filter clause: exact matches with ``IN``, or one ordered comparison."""

    field: str
    values: tuple[FilterValue, ...]
    operator: FilterOperator = FilterOperator.IN

    def __post_init__(self) -> None:
        """Validate the field path, the operator and the filter values."""
        if not isinstance(self.field, str):
            raise TypeError("filter field must be a string")
        if not FIELD_NAME_PATTERN.match(self.field):
            raise ValueError(f"invalid filter field {self.field!r}")
        try:
            operator = FilterOperator(self.operator)
        except ValueError as exc:
            raise ValueError(f"invalid filter operator {self.operator!r}") from exc
        if isinstance(self.values, (str, bytes)):
            raise TypeError("filter values must be a sequence, not a string")
        if isinstance(self.values, Mapping):
            raise TypeError("filter values must be a sequence, not a mapping")
        try:
            values = tuple(self.values)
        except TypeError as exc:
            raise TypeError("filter values must be a sequence") from exc
        if not values:
            raise ValueError("a filter term needs at least one value")

        for value in values:
            if isinstance(value, datetime):
                if value.tzinfo is None or value.utcoffset() is None:
                    raise ValueError("datetime filter values must be timezone-aware")
            elif isinstance(value, str):
                if not value:
                    raise ValueError("filter values must not be empty")
            elif not isinstance(value, (bool, int, float)):
                raise TypeError(f"invalid filter value {value!r}")

        if operator in _SINGLE_VALUE_OPERATORS:
            if len(values) != 1:
                raise ValueError(f"a {operator.value} term takes exactly one value")
        if operator in _RANGE_OPERATORS and isinstance(values[0], (str, bool)):
            raise TypeError(f"a {operator.value} term needs a number or a datetime")
        object.__setattr__(self, "values", values)
        object.__setattr__(self, "operator", operator)


@dataclass(frozen=True)
class FilterGroup:
    """Terms combined with OR; groups are combined with AND."""

    terms: tuple[FilterTerm, ...]

    def __post_init__(self) -> None:
        """Validate and freeze the group."""
        if isinstance(self.terms, (str, bytes)):
            raise TypeError("filter group terms must be a sequence, not a string")
        try:
            terms = tuple(self.terms)
        except TypeError as exc:
            raise TypeError("filter group terms must be a sequence") from exc
        if not terms:
            raise ValueError("a filter group needs at least one term")
        for term in terms:
            if not isinstance(term, FilterTerm):
                raise TypeError("filter group terms must be FilterTerm instances")
        object.__setattr__(self, "terms", terms)


type FilterExpression = tuple[FilterGroup, ...]


def normalize_filter_expression(
    filters: FilterExpression,
    *,
    raise_if_empty: bool = False,
) -> tuple[FilterGroup, ...]:
    """
    Validate and freeze a sequence of ``FilterGroup`` values.

    Raises ``TypeError`` for a string, a non-sequence or a non-group item, and
    ``ValueError`` for an empty sequence when ``raise_if_empty`` is true.
    """
    if isinstance(filters, (str, bytes)):
        raise TypeError("filters must be a sequence of FilterGroup, not a string")
    try:
        groups = tuple(filters)
    except TypeError as exc:
        raise TypeError("filters must be a sequence of FilterGroup") from exc
    if not groups and raise_if_empty:
        raise ValueError("filters must not be empty")
    for group in groups:
        if not isinstance(group, FilterGroup):
            raise TypeError("filters must contain FilterGroup instances")
    return groups


@dataclass(frozen=True)
class CredentialScope:
    """Tenant filters for a scoped frontend credential."""

    filters: FilterExpression = ()

    def __post_init__(self) -> None:
        """Validate and freeze the filter groups."""
        object.__setattr__(self, "filters", normalize_filter_expression(self.filters))


@dataclass(frozen=True)
class WriteReceipt:
    """
    Submission acknowledgment; completion is distinct from submission.

    ``unit`` is set by ``rebuild`` on the receipts it queues, so a failure can
    name the consumer batch even when the window holds several of them. An
    adapter preserves it through ``check_write`` and ``check_writes``.
    """

    task_id: int | None = None
    complete: bool = False
    unit: str | None = None


@dataclass(frozen=True)
class SearchCredential:
    """
    What the browser needs to query the engine directly.

    ``url`` is the public engine URL (``BackendConfig.public_url``), which can
    differ from the backend's connection URL. ``index_name`` is the index name
    the adapter created, not the logical index of the registration, so consumers
    never derive it. ``api_key`` is the scoped key. ``engine`` is the configured
    engine (``BackendConfig.engine``), so the browser picks the right client
    without deriving it from the key. ``expires_at`` is the absolute expiry of
    ``api_key``, normalized to UTC, so the browser can refresh before the engine
    rejects it.
    """

    url: str
    index_name: str
    api_key: str
    engine: str
    expires_at: datetime

    def __post_init__(self) -> None:
        """Validate the browser fields and normalize the expiry to UTC."""
        for name in ("url", "index_name", "api_key", "engine"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if not value:
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(self.expires_at, datetime):
            raise TypeError("expires_at must be a datetime")
        if self.expires_at.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")
        object.__setattr__(self, "expires_at", self.expires_at.astimezone(UTC))


@dataclass(frozen=True)
class RebuildTarget:
    """
    A target for one rebuild, passed to ``begin_rebuild``.

    ``generation`` is unique to one rebuild and is not the schema version, so a
    second rebuild at the same version never derives the live index's name. That
    matters on Typesense, where the alias points at a collection named for the
    index and version and a collection cannot be renamed.
    """

    index: str
    version: int
    generation: str

    def __post_init__(self) -> None:
        """Validate the parts the engines require in a collection or index name."""
        if not isinstance(self.index, str):
            raise TypeError("rebuild index must be a string")
        if not INDEX_NAME_PATTERN.match(self.index):
            raise ValueError(f"invalid rebuild index {self.index!r}")
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("rebuild version must be an integer")
        if self.version < 1:
            raise ValueError("rebuild version must be >= 1")
        if not isinstance(self.generation, str):
            raise TypeError("rebuild generation must be a string")
        if not INDEX_NAME_PATTERN.match(self.generation):
            raise ValueError(f"invalid rebuild generation {self.generation!r}")

    @property
    def name(self) -> str:
        """Return the engine-visible target name."""
        return f"{self.index}_v{self.version}_{self.generation}"


@dataclass(frozen=True)
class ReconcileResult:
    """
    What ``reconcile`` applied for one index.

    ``changed`` is false when the adapter left the index alone. ``created`` is
    true only when the index did not exist and the adapter created it, so the
    library knows when to record the applied schema state.
    """

    index: str
    version: int
    changed: bool = False
    created: bool = False


class DriftStatus(StrEnum):
    """How a live index compares with the declared schema."""

    IN_SYNC = "in_sync"
    MISSING = "missing"
    SETTINGS = "settings"
    REBUILD_REQUIRED = "rebuild_required"
    INCOMPATIBLE = "incompatible"
    UNKNOWN = "unknown"
    SCHEMA_INCOMPATIBLE = "schema_incompatible"
    SCHEMA_COMPATIBLE = "schema_compatible"


@dataclass(frozen=True)
class IndexDrift:
    """
    A read-only comparison of one live index with its declared schema.

    ``MISSING`` and ``SETTINGS`` are what ``reconcile`` fixes in place:
    ``differences`` names the settings or fields it would change.
    ``REBUILD_REQUIRED`` means the live index serves ``live_version``, another
    schema version, and only a rebuild replaces it. ``INCOMPATIBLE`` means the
    version matches but ``differences`` cannot change in place, so
    ``reconcile`` raises ``IncompatibleChange``. ``live_version`` is ``None``
    when the index is missing or the engine does not record the version.

    The library adds three statuses of its own. ``UNKNOWN`` means an index
    exists but no usable applied state is recorded, so its declaration cannot
    be trusted until an operator seeds it. ``SCHEMA_INCOMPATIBLE`` means the
    recorded version matches but the declaration changed in a way that cannot
    be applied in place; the caller must bump the schema version and rebuild,
    and ``differences`` names the incompatible edits. ``SCHEMA_COMPATIBLE``
    means the declaration changed in a document-compatible way at the same
    version and the adapter had nothing to change in place; ``reconcile``
    applies any engine changes and records the new declaration.
    """

    index: str
    version: int
    status: DriftStatus
    differences: tuple[str, ...] = ()
    live_version: int | None = None


@dataclass(frozen=True)
class SearchQuery:
    """
    One search request: text, one page and exact filters.

    ``text`` is the query string; an empty string matches every document.
    ``filters`` is the same expression ``delete`` accepts, so groups are combined
    with AND and the terms inside a group with OR. ``offset`` is the number of
    documents to skip and ``limit`` the positive number to return. The adapter
    rejects a page its engine cannot return in full, so an engine cap never
    silently truncates a page.

    A term with one value is an equality match, rendered as a one-element IN
    list (``id IN [x]``); a term with several values is an IN list
    (``id IN [x, y, z]``).
    """

    text: str = ""
    filters: FilterExpression = ()
    offset: int = 0
    limit: int = 20

    def __post_init__(self) -> None:
        """Validate the query and freeze the filter groups."""
        if not isinstance(self.text, str):
            raise TypeError("text must be a string")
        object.__setattr__(self, "filters", normalize_filter_expression(self.filters))
        if isinstance(self.offset, bool) or not isinstance(self.offset, int):
            raise TypeError("offset must be an integer")
        if self.offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if isinstance(self.limit, bool) or not isinstance(self.limit, int):
            raise TypeError("limit must be an integer")
        if self.limit < 1:
            raise ValueError("limit must be a positive integer")


@dataclass(frozen=True)
class SearchResult:
    """
    Documents and count accuracy from one search.

    ``total`` is the number of matches, and ``total_is_exact`` says whether the
    engine counted all of them. Whether the count is exact is an engine
    property, never assumed from a successful request.
    """

    documents: tuple[Document, ...]
    total: int
    total_is_exact: bool = False


class Adapter(ABC):
    """
    One engine implementation for a registered use case.

    A factory receives the registration and the resolved backend, so the
    adapter knows its logical index, schema and connection options. Lifecycle
    methods use ``self.schema``; the registration is the single source of the
    declared schema.
    """

    def __init__(self, registration: UseCaseRegistration, backend: BackendConfig) -> None:
        """Store the registration and backend configuration."""
        self.registration = registration
        self.backend = backend

    @property
    def index(self) -> str:
        """Return the logical index name."""
        return self.registration.index

    @property
    def schema(self) -> IndexSchema:
        """Return the declared schema."""
        return self.registration.schema

    @abstractmethod
    def validate_schema(self) -> None:
        """Raise ``UnsupportedSchema`` when the adapter cannot represent ``self.schema``."""

    @abstractmethod
    def drift(self) -> IndexDrift:
        """Compare the live index with ``self.schema`` without changing anything."""

    @abstractmethod
    def reconcile(self) -> ReconcileResult:
        """
        Create the index if needed and apply the differences it can fix in place.

        It never reindexes documents, so a schema version change needs
        ``rebuild``. ``changed`` is true only when it applied something. A
        difference the engine cannot change in place at the same schema
        version raises ``IncompatibleChange``.
        """

    @abstractmethod
    def begin_rebuild(self, target: RebuildTarget) -> None:
        """
        Create and configure ``target`` from ``self.schema``.

        The target is leased to one rebuild, so no other rebuild can create or
        clean a target for this use case at the same time. The adapter removes leftovers with the same index and
        version prefix, except ``target`` and the live index: a leftover would
        keep documents deleted after the crash if reused, and the live index
        must never be removed. On Typesense the live index is the collection
        the alias currently points at, and after a swap it carries the same
        prefix as the target.
        """

    @abstractmethod
    def commit_rebuild(self, target: RebuildTarget) -> None:
        """
        Wait for the target's writes, swap it in and delete the old target.

        A failure after the swap leaves the target live; ``abort_rebuild`` must
        not delete it.
        """

    @abstractmethod
    def abort_rebuild(self, target: RebuildTarget) -> None:
        """
        Discard ``target`` after a failed rebuild.

        It must be a no-op when the target is already live, which happens when
        ``commit_rebuild`` swapped it and then failed to delete the old target.
        """

    @abstractmethod
    def upsert(self, documents: DocumentBatch, target: RebuildTarget | None = None) -> WriteReceipt:
        """Submit one bounded batch of documents for upsert."""

    @abstractmethod
    def delete(
        self,
        primary_keys: Sequence[PrimaryKey] | None = None,
        *,
        filter: FilterExpression | None = None,  # pylint: disable=redefined-builtin
        target: RebuildTarget | None = None,
    ) -> WriteReceipt:
        """Submit a delete by primary key or by the abstract filter expression."""

    @abstractmethod
    def check_write(self, receipt: WriteReceipt) -> WriteReceipt:
        """Perform one status check; never sleep or retry."""

    def check_writes(self, receipts: Sequence[WriteReceipt]) -> tuple[WriteReceipt, ...]:
        """
        Check each receipt once, preserving order and the receipt's unit.

        The default polls one receipt at a time. An adapter whose engine has a
        batch task endpoint overrides this to check the batch in one request.
        A failed check raises ``WriteFailed`` with the receipt's unit.
        """
        updated = []
        for receipt in receipts:
            try:
                checked = self.check_write(receipt)
            except WriteFailed as exc:
                wrapped = exc.with_unit(receipt.unit)
                if wrapped is exc:
                    raise
                raise wrapped from exc
            if checked.unit is None:
                checked = dataclass_replace(checked, unit=receipt.unit)
            updated.append(checked)
        return tuple(updated)

    @abstractmethod
    def search(self, query: SearchQuery) -> SearchResult:
        """Run one search with the typed query model."""

    @abstractmethod
    def mint_credential(self, scope: CredentialScope, expires_at: datetime) -> SearchCredential:
        """Mint a scoped credential expiring at ``expires_at`` and its endpoint."""


type AdapterFactory = Callable[[UseCaseRegistration, BackendConfig], Adapter]

_adapter_factories: dict[str, AdapterFactory] = {}
_adapter_lock = threading.RLock()


class AdapterNotRegistered(AdapterError):
    """No adapter is registered for the backend's engine."""


def register_adapter(engine: str, factory: AdapterFactory, *, replace: bool = False) -> None:
    """
    Register the adapter factory for an engine.

    Raises ``TypeError`` for a non-string engine or a non-callable factory, and
    ``ValueError`` when the engine is empty or already has a factory, unless
    ``replace`` is true.
    """
    if not isinstance(engine, str):
        raise TypeError("engine must be a string")
    if not engine:
        raise ValueError("engine must be a non-empty string")
    if not callable(factory):
        raise TypeError("factory must be callable")
    with _adapter_lock:
        if engine in _adapter_factories and not replace:
            raise ValueError(f"an adapter is already registered for engine {engine!r}")
        _adapter_factories[engine] = factory


def get_adapter(
    registration: UseCaseRegistration,
    backend: BackendConfig | None = None,
) -> Adapter:
    """
    Build the adapter for a registration and its resolved backend.

    Raises ``AdapterNotRegistered`` when the backend's engine has no factory.
    """
    backend = backend or get_backend_config(registration.use_case)
    factory = _adapter_factories.get(backend.engine)
    if factory is None:
        raise AdapterNotRegistered(
            f"no adapter is registered for engine {backend.engine!r}; register one with register_adapter()"
        )
    return factory(registration, backend)


def clear_adapter_registry() -> None:
    """Remove every adapter factory. Intended for tests and process shutdown."""
    with _adapter_lock:
        _adapter_factories.clear()
