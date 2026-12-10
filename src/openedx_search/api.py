"""
Consumer-facing API for openedx-search.

ADR 0002, Decision 4: consumers use this module rather than talking to an
adapter. The functions resolve the registration, validate the input and delegate
to the adapter for the configured backend. The registry helpers in
``openedx_search.registry`` are not part of this surface.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from django.core.cache.backends.base import BaseCache
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError

from .adapters import (
    Adapter,
    AdapterError,
    CredentialScope,
    DocumentBatch,
    DriftStatus,
    FilterExpression,
    IncompatibleChange,
    IndexDrift,
    PrimaryKey,
    RebuildTarget,
    ReconcileResult,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteFailed,
    WriteReceipt,
    get_adapter,
    normalize_filter_expression,
)
from .config import (
    REBUILD_LEASE_SECONDS,
    get_backend_config,
    get_rebuild_cache,
    get_rebuild_window,
    selected_backend_name,
)
from .documents import DocumentError, validate_documents
from .filters import validate_filter_fields
from .registry import get_registration, iter_registrations
from .schema import (
    FINGERPRINT_VERSION,
    declaration_changes,
    document_id_from_key,
    validate_document_id,
)
from .state import applied_state, record_applied, touch_applied

__all__ = [
    "DEFAULT_CREDENTIAL_LIFETIME",
    "CredentialScope",
    "DocumentError",
    "DocumentSource",
    "DriftStatus",
    "IncompatibleChange",
    "IndexDrift",
    "IndexStatus",
    "RebuildInProgress",
    "RebuildResult",
    "RebuildTimeout",
    "ReconcileResult",
    "SchemaVersionMismatch",
    "SearchCredential",
    "SearchQuery",
    "SourceBatch",
    "check_write",
    "delete",
    "document_id_from_key",
    "drift",
    "indexes",
    "mint_credential",
    "rebuild",
    "reconcile",
    "reconcile_all",
    "search",
    "upsert",
]


@dataclass(frozen=True)
class SourceBatch:
    """
    One batch from a rebuild source, tagged with its consumer unit.

    ``unit`` is the consumer's identifier for the batch, such as a course id.
    It is copied onto the write receipt and into a ``WriteFailed`` raised for
    the batch, so an error names the unit even when the window holds several.
    """

    unit: str
    documents: DocumentBatch

    def __post_init__(self) -> None:
        """Validate the unit and the batch shape."""
        if not isinstance(self.unit, str):
            raise TypeError("unit must be a string")
        if not self.unit:
            raise ValueError("unit must be a non-empty string")
        if isinstance(self.documents, (str, bytes)) or not isinstance(self.documents, Sequence):
            raise TypeError("documents must be a sequence of mappings")


type DocumentSource = Callable[[], Iterable[SourceBatch]]

DEFAULT_CREDENTIAL_LIFETIME = timedelta(minutes=30)
"""The lifetime of a minted credential when the caller does not pass one."""

log = logging.getLogger(__name__)

_REBUILD_KEY_PREFIX = "openedx_search:rebuild:"
_REBUILD_POLL_INTERVAL = 0.1
_REBUILD_MAX_POLL_INTERVAL = 2.0
_REBUILD_WAIT_TIMEOUT = 5 * 60

log = logging.getLogger(__name__)


class RebuildInProgress(RuntimeError):
    """A rebuild is already running for the use case."""


class RebuildTimeout(RuntimeError):
    """A rebuild waited too long for pending writes."""


class SchemaVersionMismatch(RuntimeError):
    """A writer cannot write its documents to the recorded rebuild target."""


@dataclass(frozen=True)
class RebuildResult:
    """Summary of a completed rebuild."""

    target: RebuildTarget
    documents: int


@dataclass(frozen=True)
class IndexStatus:
    """
    One registered use case, its applied state and its active rebuild.

    ``error`` is set when the backend, the lease or the applied state cannot be
    read for this entry; the other entries are still returned. ``version`` is
    the registration's declared version; ``applied_version`` is what the last
    create or rebuild commit recorded. ``fingerprint_matches`` is ``None`` when
    no state is recorded and otherwise says whether the recorded declaration
    matches the current one.
    """

    use_case: str
    index: str
    version: int
    engine: str
    backend: str
    target: RebuildTarget | None = None
    error: str | None = None
    applied_version: int | None = None
    fingerprint_matches: bool | None = None


def _rebuild_key(use_case: str) -> str:
    """Return the cache key of the use case's rebuild lease."""
    return f"{_REBUILD_KEY_PREFIX}{use_case}"


def _cached_target(use_case: str) -> RebuildTarget | None:
    """Return the cached target, rejecting a corrupt cache value."""
    target = get_rebuild_cache().get(_rebuild_key(use_case))
    if target is not None and not isinstance(target, RebuildTarget):
        raise RuntimeError("the rebuild cache holds an invalid target")
    return target


def _current_target(use_case: str, version: int) -> RebuildTarget | None:
    """Return the active rebuild target, rejecting a version the writer cannot join."""
    target = _cached_target(use_case)
    if target is None:
        return None
    if target.version != version:
        raise SchemaVersionMismatch(f"rebuild target version {target.version} does not match schema version {version}")
    return target


def _refresh_lease(cache: BaseCache, key: str, target: RebuildTarget) -> None:
    """Refresh the lease, failing when another rebuild took it over."""
    if cache.get(key) != target:
        raise RebuildInProgress(f"the rebuild lease for {target.index!r} was lost")
    if not cache.touch(key, REBUILD_LEASE_SECONDS):
        raise RebuildInProgress(f"the rebuild lease for {target.index!r} was lost")


def _replace_pending(adapter: Adapter, pending: deque[WriteReceipt]) -> None:
    """Check the window once and keep the receipts that are still pending."""
    updated = adapter.check_writes(tuple(pending))
    pending.clear()
    pending.extend(receipt for receipt in updated if not receipt.complete)


def _wait_for_window(
    adapter: Adapter,
    pending: deque[WriteReceipt],
    *,
    cache: BaseCache,
    key: str,
    target: RebuildTarget,
    window: int,
) -> None:
    """Wait until the window has room for another unconfirmed batch."""
    interval = _REBUILD_POLL_INTERVAL
    deadline = time.monotonic() + _REBUILD_WAIT_TIMEOUT
    while len(pending) >= window:
        if time.monotonic() >= deadline:
            raise RebuildTimeout(f"the rebuild for {target.index!r} waited too long for pending writes")
        _refresh_lease(cache, key, target)
        _replace_pending(adapter, pending)
        if len(pending) >= window:
            time.sleep(interval)
            interval = min(interval * 2, _REBUILD_MAX_POLL_INTERVAL)


def _drain(
    adapter: Adapter,
    pending: deque[WriteReceipt],
    *,
    cache: BaseCache,
    key: str,
    target: RebuildTarget,
) -> None:
    """Wait for every pending receipt before the swap."""
    interval = _REBUILD_POLL_INTERVAL
    deadline = time.monotonic() + _REBUILD_WAIT_TIMEOUT
    while pending:
        if time.monotonic() >= deadline:
            raise RebuildTimeout(f"the rebuild for {target.index!r} waited too long for pending writes")
        _refresh_lease(cache, key, target)
        _replace_pending(adapter, pending)
        if pending:
            time.sleep(interval)
            interval = min(interval * 2, _REBUILD_MAX_POLL_INTERVAL)


def _finish_rebuild(
    adapter: Adapter,
    target: RebuildTarget,
    cache: BaseCache,
    key: str,
    *,
    committed: bool,
) -> None:
    """Abort an uncommitted target and release the lease."""
    try:
        if not committed:
            try:
                adapter.abort_rebuild(target)
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("abort_rebuild failed for %s", target.name)
    finally:
        if cache.get(key) == target:
            cache.delete(key)


def upsert(use_case: str, documents: DocumentBatch) -> WriteReceipt:
    """
    Submit one bounded batch of documents for upsert.

    ``documents`` is a sequence, not a one-shot iterator. Every document is
    validated against the registration's schema before it reaches the adapter,
    so both engines accept and reject the same documents.

    During a same-version reindex the batch is also submitted to the rebuild
    target. A target with a different schema version is a migration, whose
    writers are stopped; submitting to it raises ``SchemaVersionMismatch``.
    The returned receipt covers the live index; the rebuild confirms the
    target's copy before it swaps.
    """
    registration = get_registration(use_case)
    if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
        raise TypeError("documents must be a sequence of mappings")
    if not documents:
        raise ValueError("documents must not be empty")
    validate_documents(registration.schema, documents)
    adapter = get_adapter(registration)
    target = _current_target(use_case, registration.schema.version)
    receipt = adapter.upsert(documents)
    if target is not None:
        adapter.upsert(documents, target=target)
    return receipt


def _normalize_primary_keys(
    primary_keys: PrimaryKey | Sequence[PrimaryKey] | None,
) -> tuple[PrimaryKey, ...] | None:
    """Normalize one primary key or a sequence into a non-empty tuple."""
    if primary_keys is None:
        return None
    if isinstance(primary_keys, str):
        return (validate_document_id(primary_keys),)
    if isinstance(primary_keys, (bytes, bytearray)) or not isinstance(primary_keys, Sequence):
        raise TypeError("primary_keys must be a string or a sequence of strings")
    keys = tuple(primary_keys)
    if not keys:
        raise ValueError("primary_keys must not be empty")
    return tuple(validate_document_id(key) for key in keys)


def delete(
    use_case: str,
    primary_keys: PrimaryKey | Sequence[PrimaryKey] | None = None,
    *,
    filter: FilterExpression | None = None,  # pylint: disable=redefined-builtin
) -> WriteReceipt:
    """
    Submit a delete by primary key or by an abstract filter expression.

    ``primary_keys`` are values of the required string ``id`` field: one value
    for a single document, a sequence for a batch. A string is treated as one
    key, not as a sequence of characters. ``filter`` is the same abstract
    filter expression used by search, never a raw engine string.

    Exactly one of ``primary_keys`` and ``filter`` is required, and neither may
    be empty, so a bare call cannot empty an index. Every filter field must be
    declared and filterable in the registration's schema; ``id`` is always
    allowed. During a same-version reindex the delete is also submitted to the
    target; a target with a different version raises ``SchemaVersionMismatch``.
    """
    registration = get_registration(use_case)
    keys = _normalize_primary_keys(primary_keys)
    expression = None if filter is None else normalize_filter_expression(filter, raise_if_empty=True)
    if (keys is None) == (expression is None):
        raise ValueError("exactly one of primary_keys and filter is required")
    if expression is not None:
        validate_filter_fields(registration.schema, expression)
    adapter = get_adapter(registration)
    target = _current_target(use_case, registration.schema.version)
    receipt = adapter.delete(primary_keys=keys, filter=expression)
    if target is not None:
        adapter.delete(primary_keys=keys, filter=expression, target=target)
    return receipt


def check_write(use_case: str, receipt: WriteReceipt) -> WriteReceipt:
    """
    Perform one status check for a submitted write.

    This never sleeps or retries. Scheduling and backoff belong to the indexing
    worker, per ADR 0001 Decision 9. A synchronous engine returns an
    already-complete receipt without a request. The worker calls this until the
    receipt is complete and raises when the engine reports a failed write.
    It preserves ``receipt.unit`` and includes it in a ``WriteFailed``.
    """
    if not isinstance(receipt, WriteReceipt):
        raise TypeError("receipt must be a WriteReceipt")
    registration = get_registration(use_case)
    try:
        updated = get_adapter(registration).check_write(receipt)
    except WriteFailed as exc:
        wrapped = exc.with_unit(receipt.unit)
        if wrapped is exc:
            raise
        raise wrapped from exc
    if updated.unit is None:
        updated = replace(updated, unit=receipt.unit)
    return updated


def rebuild(use_case: str, document_source: DocumentSource) -> RebuildResult:
    """
    Rebuild a use case's index from a streamed document source.

    ``document_source`` is a zero-argument callable returning an iterator of
    :class:`SourceBatch` values, consumed one batch at a time, so the consumer
    can page through its database without materializing the corpus. Paging
    belongs to the source; the rebuild does not resume after a crash.

    Each ``SourceBatch`` carries a ``unit`` naming the consumer's batch, such as
    a course. The unit is copied onto the queued receipt and into any
    ``WriteFailed``, so a failure names it even when the window holds several
    units. The unit is a label, not a checkpoint.

    There are two cases. A reindex keeps the schema version, so concurrent
    writes dual-write to the live index and the target and the swap is invisible
    to readers. A migration changes the version, so every writer must stop
    first: the target cannot accept the old documents, and the live index
    cannot accept the new ones.

    It mints a fresh target, acquires the rebuild lease with one atomic
    ``cache.add``, and only then calls ``begin_rebuild(target)``, so a second
    rebuild fails with ``RebuildInProgress`` before it can clean anything. It
    keeps a bounded window of unconfirmed batches, checks them with the
    adapter's ``check_writes`` when the window is full, refreshes the lease
    between batches, drains the window, and only then swaps the target in.
    ``OPENEDX_SEARCH_REBUILD_WINDOW`` sets the window and defaults to 20, the
    value measured for the Studio reindex in ADR 0003. The target name includes a
    generation unique to this rebuild. ``begin_rebuild`` removes leftovers with
    the same index and version prefix, except the new target and the live index;
    on Typesense the live index is the collection the alias points at and shares
    the prefix after a swap. A reused target would keep documents deleted after
    the crash, and the live index must never be removed. Before committing, it
    checks that the lease still holds its own target; a missing or different
    lease aborts the target. The lease is released only when the key still holds
    its own target. A failure aborts the target. A single wait for pending
    writes is bounded at five minutes; exceeding it aborts the target too.

    A reindex is not a consistent snapshot. If a write reaches the target
    before the source writes the same document from an older read, the
    source's older version wins in the target. A delete can be undone the same
    way if the source yields the deleted document afterwards. A migration has no
    such window because its writers are stopped.
    """
    if not callable(document_source):
        raise TypeError("document_source must be callable")
    registration = get_registration(use_case)
    schema = registration.schema
    backend = get_backend_config(use_case)
    adapter = get_adapter(registration, backend)
    cache = get_rebuild_cache()
    key = _rebuild_key(use_case)
    target = RebuildTarget(
        index=registration.index,
        version=schema.version,
        generation=uuid4().hex,
    )
    window = get_rebuild_window()
    if not cache.add(key, target, timeout=REBUILD_LEASE_SECONDS):
        raise RebuildInProgress(f"a rebuild is already running for {use_case!r}")

    pending: deque[WriteReceipt] = deque()
    documents = 0
    committed = False
    try:
        adapter.begin_rebuild(target)
        for batch in document_source():
            _refresh_lease(cache, key, target)
            if not isinstance(batch, SourceBatch):
                raise TypeError("the document source must yield SourceBatch values")
            if not batch.documents:
                continue
            validate_documents(schema, batch.documents)
            try:
                receipt = adapter.upsert(batch.documents, target=target)
            except WriteFailed as exc:
                wrapped = exc.with_unit(batch.unit)
                if wrapped is exc:
                    raise
                raise wrapped from exc
            receipt = replace(receipt, unit=batch.unit)
            if not receipt.complete:
                pending.append(receipt)
            documents += len(batch.documents)
            _wait_for_window(
                adapter,
                pending,
                cache=cache,
                key=key,
                target=target,
                window=window,
            )
        _drain(adapter, pending, cache=cache, key=key, target=target)
        if cache.get(key) != target:
            raise RebuildInProgress(f"the rebuild lease for {use_case!r} was taken over")
        adapter.commit_rebuild(target)
        committed = True
        record_applied(registration, backend)
        return RebuildResult(target=target, documents=documents)
    finally:
        _finish_rebuild(adapter, target, cache, key, committed=committed)


def indexes() -> tuple[IndexStatus, ...]:
    """Return the registered use cases, their applied state and active rebuilds."""
    statuses = []
    for registration in iter_registrations():
        try:
            backend = get_backend_config(registration.use_case)
            target = _cached_target(registration.use_case)
            state = applied_state(registration, backend)
        except (ImproperlyConfigured, RuntimeError, DatabaseError) as exc:
            statuses.append(
                IndexStatus(
                    use_case=registration.use_case,
                    index=registration.index,
                    version=registration.schema.version,
                    engine="",
                    backend="",
                    error=str(exc),
                )
            )
            continue
        statuses.append(
            IndexStatus(
                use_case=registration.use_case,
                index=registration.index,
                version=registration.schema.version,
                engine=backend.engine,
                backend=backend.name,
                target=target,
                applied_version=None if state is None else state.version,
                fingerprint_matches=(
                    None
                    if state is None or state.fingerprint_version != FINGERPRINT_VERSION
                    else state.fingerprint == registration.schema.fingerprint()
                ),
            )
        )
    return tuple(statuses)


def drift(use_case: str) -> IndexDrift:
    """
    Compare the use case's live index with its schema without changing anything.

    The recorded declaration is checked first, so a version bump and an
    incompatible same-version edit are reported without asking the engine. A
    compatible same-version edit is applied in place by ``reconcile``; when the
    engine has nothing to change the report is ``SCHEMA_COMPATIBLE``.
    ``UNKNOWN`` means an index exists but no usable applied state is recorded;
    an operator seeds it by reconciling with ``adopt=True``. Only when the
    recorded version and declaration match does the adapter compare the live
    settings.
    """
    registration = get_registration(use_case)
    backend = get_backend_config(use_case)
    return _drift(registration, backend)


def _drift(
    registration,
    backend,
    adapter: Adapter | None = None,
) -> IndexDrift:
    """Compare one registration against its recorded and live state."""
    state = applied_state(registration, backend)
    adapter = adapter or get_adapter(registration, backend)
    return _drift_state(registration, adapter, state)


def _drift_state(registration, adapter: Adapter, state) -> IndexDrift:
    """Return the drift for one registration and its recorded applied state."""
    version = registration.schema.version
    if state is None:
        return _drift_without_state(registration, adapter)
    if state.version != version:
        return IndexDrift(
            registration.index,
            version,
            DriftStatus.REBUILD_REQUIRED,
            live_version=state.version,
        )
    if state.fingerprint_version != FINGERPRINT_VERSION:
        return _drift_without_state(registration, adapter)
    compatible = False
    if state.fingerprint != registration.schema.fingerprint():
        changes = _declaration_changes(registration, state)
        if changes is None:
            return _drift_without_state(registration, adapter)
        if changes:
            return IndexDrift(
                registration.index,
                version,
                DriftStatus.SCHEMA_INCOMPATIBLE,
                differences=changes,
            )
        compatible = True
    report = adapter.drift()
    if compatible and report.status is DriftStatus.IN_SYNC:
        return IndexDrift(registration.index, version, DriftStatus.SCHEMA_COMPATIBLE)
    return report


def _drift_without_state(registration, adapter: Adapter) -> IndexDrift:
    """Use the engine's report when the recorded state cannot be compared."""
    report = adapter.drift()
    if report.status in (
        DriftStatus.MISSING,
        DriftStatus.REBUILD_REQUIRED,
        DriftStatus.INCOMPATIBLE,
    ):
        return report
    return IndexDrift(registration.index, registration.schema.version, DriftStatus.UNKNOWN)


def _declaration_changes(registration, state) -> tuple[str, ...] | None:
    """Return incompatible edits, or ``None`` when the recorded declaration is unreadable."""
    try:
        return declaration_changes(state.declaration, registration.schema.canonical_declaration())
    except ValueError:
        return None


def _state_matches(registration, state) -> bool:
    """Return whether the recorded declaration matches the registration."""
    return (
        state is not None
        and state.version == registration.schema.version
        and state.fingerprint_version == FINGERPRINT_VERSION
        and state.fingerprint == registration.schema.fingerprint()
    )


def reconcile(use_case: str, *, adopt: bool = False) -> ReconcileResult:
    """
    Create the index if needed and apply the differences it can change in place.

    It does not reindex documents; a schema version change needs ``rebuild``.
    A same-version declaration change is applied when it is document-compatible
    (new optional fields or changed capabilities) and recorded; an incompatible
    edit raises ``IncompatibleChange`` naming what changed and asking for a
    version bump and rebuild. A difference the engine cannot change in place
    raises ``IncompatibleChange`` too.

    ``adopt=True`` seeds the recorded state for an index that has none, or for a
    row written by an older fingerprint format. It refuses an engine that
    reports another version. Do not use it to hide a pending migration or an
    incompatible declaration change.
    """
    registration = get_registration(use_case)
    backend = get_backend_config(use_case)
    adapter = get_adapter(registration, backend)
    state = applied_state(registration, backend)
    version = registration.schema.version
    if state is not None and state.version != version:
        raise IncompatibleChange(
            f"index {registration.index!r} serves schema version {state.version}; rebuild it to apply version {version}"
        )
    current = registration.schema.fingerprint()
    unusable = state is not None and (
        state.fingerprint_version != FINGERPRINT_VERSION
        or (state.fingerprint != current and _declaration_changes(registration, state) is None)
    )
    if state is None or unusable:
        report = adapter.drift()
        if adopt:
            if report.live_version is not None and report.live_version != version:
                raise IncompatibleChange(
                    f"index {registration.index!r} serves schema version {report.live_version}; "
                    f"version {version} cannot be adopted without a rebuild"
                )
        elif report.status is not DriftStatus.MISSING:
            raise IncompatibleChange(
                f"index {registration.index!r} has no usable recorded schema state; "
                "reconcile it with adopt=True to seed it"
            )
        result = adapter.reconcile()
        record_applied(registration, backend)
        return result
    if state.fingerprint != current:
        changes = _declaration_changes(registration, state)
        if changes:
            raise IncompatibleChange(
                f"index {registration.index!r} changed incompatibly at schema version {version}: "
                f"{'; '.join(changes)}; bump the schema version and rebuild"
            )
        result = adapter.reconcile()
        record_applied(registration, backend)
        return result
    result = adapter.reconcile()
    if result.created:
        record_applied(registration, backend)
    else:
        touch_applied(registration, backend)
    return result


def reconcile_all() -> tuple[IndexDrift, ...]:
    """
    Reconcile every registered use case, as a deploy does after ``migrate``.

    Each schema is checked with ``validate_schema`` first. An index that is
    missing or has drifted settings is reconciled, and a create records the
    applied version and declaration. A same-version declaration change that is
    document-compatible (new optional fields or changed capabilities) is applied
    in place and recorded. An incompatible one fails the deploy and asks for a
    version bump and rebuild. A version bump is left for its migration's rebuild
    and logged, because the deploy that ships the new version has to succeed
    before that rebuild can run. An index with no usable recorded state, from a
    deployment that predates the record or with an older fingerprint format, is
    logged and left alone until an operator seeds it with
    ``reconcile(adopt=True)``. An incompatible index goes to ``reconcile`` too,
    which refuses it before changing anything and says why, where the drift
    report only names what differs. A refused change does not stop the others;
    once every index has been handled, ``IncompatibleChange`` names all of them,
    so a deploy fails instead of leaving them divergent.

    A use case that selects no backend (no per-use-case override and no
    default) has search turned off, so it is logged and skipped. A selection
    that names an undeclared backend still raises, because that is a typo
    rather than a choice.

    Returns each index's drift as found before reconciling, for the use cases
    that select a backend.
    """
    reports = []
    failures = []
    for registration in iter_registrations():
        if selected_backend_name(registration.use_case) is None:
            log.info(
                "Use case %s selects no search backend; not reconciling index %s",
                registration.use_case,
                registration.index,
            )
            continue
        backend = get_backend_config(registration.use_case)
        adapter = get_adapter(registration, backend)
        adapter.validate_schema()
        state = applied_state(registration, backend)
        report = _drift_state(registration, adapter, state)
        reports.append(report)
        if report.status is DriftStatus.SCHEMA_INCOMPATIBLE:
            failures.append(
                f"{report.index} changed incompatibly at schema version {report.version} "
                f"({'; '.join(report.differences)}); bump the schema version and rebuild"
            )
        elif report.status is DriftStatus.REBUILD_REQUIRED:
            log.warning(
                "Index %s serves schema version %s; rebuild it to apply version %s",
                report.index,
                report.live_version,
                report.version,
            )
        elif report.status is DriftStatus.UNKNOWN:
            log.warning(
                "Index %s has no usable recorded schema state; reconcile it with adopt=True to seed it",
                report.index,
            )
        elif report.status is DriftStatus.IN_SYNC:
            touch_applied(registration, backend)
        else:
            try:
                result = adapter.reconcile()
            except IncompatibleChange as error:
                failures.append(str(error))
                continue
            if result.created or not _state_matches(registration, state):
                record_applied(registration, backend)
            else:
                touch_applied(registration, backend)
            log.info("Reconciled index %s (%s): %s", report.index, report.status, ", ".join(report.differences))
    if failures:
        raise IncompatibleChange("; ".join(failures))
    return tuple(reports)


def search(use_case: str, query: SearchQuery) -> SearchResult:
    """
    Run one query through the adapter for the use case's backend.

    ``query`` is a :class:`SearchQuery`: the text, one page and the exact
    filters. Every filter field must be declared and filterable in the
    registration's schema; ``id`` is always allowed. This is for maintenance
    and conformance, not the frontend search path. The browser queries the
    engine directly with a scoped credential, so this does not proxy the
    frontend's searches. Whether ``total`` is exact is the engine's
    property, reported in ``SearchResult.total_is_exact``. An adapter may reject
    a page window beyond its engine's limit even when ``total`` reports more
    matches. The request uses the backend's ``api_key``: on Meilisearch
    that key needs the ``search`` action as well as the ``settings.get`` read
    the adapter already performs for reconcile.
    """
    if not isinstance(query, SearchQuery):
        raise TypeError("query must be a SearchQuery")
    registration = get_registration(use_case)
    validate_filter_fields(registration.schema, query.filters)
    return get_adapter(registration).search(query)


def mint_credential(
    use_case: str,
    scope: CredentialScope,
    expires_in: timedelta = DEFAULT_CREDENTIAL_LIFETIME,
) -> SearchCredential:
    """
    Mint a scoped, expiring credential for direct frontend queries.

    ``scope`` is a :class:`CredentialScope` carrying the tenant filters.
    ``expires_in`` is the positive lifetime of the credential; it defaults to
    ``DEFAULT_CREDENTIAL_LIFETIME``, a 30 minute window. The library computes
    the absolute expiry once, at whole-second precision, and passes it to the
    adapter, so the returned ``expires_at`` is the expiry embedded in the key.
    The API fails if the adapter returns a different expiry.
    The credential is derived locally; no request is proxied through Django.

    Returns a :class:`SearchCredential` with the engine, the public engine URL,
    the index name, the scoped key and its absolute expiry. The URL can
    differ from the backend's connection URL, the index name is not
    derivable, and the engine chooses the browser client, so the browser needs
    all of them rather than a bare key.
    """
    if not isinstance(scope, CredentialScope):
        raise TypeError("scope must be a CredentialScope")
    if not isinstance(expires_in, timedelta):
        raise TypeError("expires_in must be a timedelta")
    if expires_in <= timedelta(0):
        raise ValueError("expires_in must be positive")
    registration = get_registration(use_case)
    expires_at = (datetime.now(UTC) + expires_in).replace(microsecond=0)
    credential = get_adapter(registration).mint_credential(scope, expires_at)
    if credential.expires_at != expires_at:
        raise AdapterError("adapter returned a credential with a different expiry")
    return credential
