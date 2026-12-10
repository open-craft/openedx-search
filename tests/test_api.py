"""Tests for the consumer API contracts."""

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django.utils import timezone

from openedx_search.adapters import (
    AdapterError,
    CredentialScope,
    DriftStatus,
    FilterGroup,
    FilterTerm,
    RebuildTarget,
    ReconcileResult,
    SearchQuery,
    SearchResult,
    UnsupportedSchema,
    WriteFailed,
    WriteReceipt,
)
from openedx_search.api import (
    DEFAULT_CREDENTIAL_LIFETIME,
    DocumentError,
    IncompatibleChange,
    RebuildInProgress,
    RebuildTimeout,
    SchemaVersionMismatch,
    SourceBatch,
    _rebuild_key,
    check_write,
    delete,
    drift,
    indexes,
    mint_credential,
    rebuild,
    reconcile,
    reconcile_all,
    search,
    upsert,
)
from openedx_search.config import BackendNotFound, get_rebuild_cache
from openedx_search.models import SearchIndexState
from openedx_search.registry import UseCaseNotRegistered, register_use_case
from openedx_search.schema import FINGERPRINT_VERSION, Field
from tests.fakes import SIMPLE_REGISTRATION, SIMPLE_SCHEMA, FakeAdapter
from tests.fixtures import STUDIO_COURSE

pytestmark = pytest.mark.django_db


def seed_applied(
    registration=SIMPLE_REGISTRATION,
    *,
    version=None,
    schema=None,
    fingerprint_version=None,
):
    """Record an applied state as a create or rebuild commit would for ``schema``."""
    applied = registration.schema if schema is None else schema
    return SearchIndexState.objects.create(
        use_case=registration.use_case,
        backend="default",
        index=registration.index,
        version=registration.schema.version if version is None else version,
        fingerprint_version=FINGERPRINT_VERSION if fingerprint_version is None else fingerprint_version,
        fingerprint=applied.fingerprint(),
        declaration=applied.canonical_declaration(),
        reconciled_at=timezone.now(),
    )


def schema_with_optional(*fields):
    """Return the simple schema with extra optional fields."""
    return replace(SIMPLE_SCHEMA, fields=SIMPLE_SCHEMA.fields + fields)


def schema_with_removed_legacy():
    """Return a previous declaration that had a field the current one removed."""
    return schema_with_optional(Field("legacy"))


def batch_source(*batches, unit="simple"):
    """Return a rebuild source that tags each batch with a unit."""
    return lambda: [SourceBatch(unit, batch) for batch in batches]


MOMENT = datetime(2026, 12, 31, 12, tzinfo=UTC)


def pending_upsert(fake_adapter, task_id=1):
    """Make the fake return an incomplete receipt so the window checks it."""
    fake_adapter.upsert = lambda documents, target=None: WriteReceipt(task_id=task_id)


def test_mint_credential_delegates(fake_adapter: FakeAdapter) -> None:
    """The absolute expiry reaches the adapter and its credential is returned."""
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("org", ("openedx",)),)),))
    before = datetime.now(UTC).replace(microsecond=0)

    credential = mint_credential("simple", scope, timedelta(hours=1))

    after = datetime.now(UTC)
    assert credential.url == "http://fake"
    assert credential.index_name == "simple_index"
    assert credential.api_key == "key"
    assert credential.engine == "fake"
    assert fake_adapter.calls[-1] == ("mint_credential", scope, credential.expires_at)
    assert before + timedelta(hours=1) <= credential.expires_at <= after + timedelta(hours=1)


def test_mint_credential_rejects_a_mismatched_expiry(fake_adapter: FakeAdapter, monkeypatch) -> None:
    """An adapter that returns a different expiry would mislead the browser."""
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("org", ("openedx",)),)),))
    original = fake_adapter.mint_credential

    def mismatched(scope, expires_at):
        credential = original(scope, expires_at)
        return replace(credential, expires_at=expires_at + timedelta(seconds=1))

    monkeypatch.setattr(fake_adapter, "mint_credential", mismatched)

    with pytest.raises(AdapterError, match="different expiry"):
        mint_credential("simple", scope, timedelta(hours=1))


@pytest.mark.usefixtures("fake_adapter")
def test_mint_credential_truncates_the_expiry_to_whole_seconds(monkeypatch) -> None:
    """The returned expiry is the whole-second value the engine embeds."""
    frozen = MOMENT.replace(microsecond=789000)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is None else frozen.astimezone(tz)

    monkeypatch.setattr("openedx_search.api.datetime", FrozenDatetime)
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("org", ("openedx",)),)),))

    credential = mint_credential("simple", scope, timedelta(hours=1))

    assert credential.expires_at == MOMENT + timedelta(hours=1)
    assert credential.expires_at.microsecond == 0


def test_mint_credential_default_lifetime(fake_adapter: FakeAdapter) -> None:
    """The lifetime defaults to a 30 minute window."""
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("org", ("openedx",)),)),))
    before = datetime.now(UTC).replace(microsecond=0)

    mint_credential("simple", scope)

    after = datetime.now(UTC)
    _, recorded_scope, expires_at = fake_adapter.calls[-1]
    assert recorded_scope == scope
    assert before + DEFAULT_CREDENTIAL_LIFETIME <= expires_at <= after + DEFAULT_CREDENTIAL_LIFETIME


@pytest.mark.parametrize(
    ("scope", "expires_in", "error", "message"),
    [
        ((), timedelta(hours=1), TypeError, "CredentialScope"),
        (CredentialScope(), 3600, TypeError, "timedelta"),
        (CredentialScope(), timedelta(0), ValueError, "must be positive"),
    ],
)
def test_mint_credential_rejects_invalid_arguments(
    fake_adapter: FakeAdapter, scope, expires_in, error, message
) -> None:
    """Invalid input fails before the adapter is resolved."""
    with pytest.raises(error, match=message):
        mint_credential("simple", scope, expires_in)

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_mint_credential_unknown_use_case():
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        mint_credential("missing", CredentialScope(), timedelta(hours=1))


def test_upsert_validates_and_sends_the_batch(fake_adapter: FakeAdapter) -> None:
    """A valid batch reaches the adapter and returns its receipt."""
    receipt = upsert("simple", [{"id": "doc-1", "title": "Hello"}])

    assert receipt.complete
    assert fake_adapter.calls == [("upsert", ({"id": "doc-1", "title": "Hello"},), None)]


def test_upsert_rejects_invalid_documents(fake_adapter: FakeAdapter) -> None:
    """Validation happens before the adapter call."""
    with pytest.raises(DocumentError, match="required field 'title'"):
        upsert("simple", [{"id": "doc-1"}])

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_upsert_requires_a_batch() -> None:
    """A string is not a batch, and an empty batch is rejected."""
    with pytest.raises(TypeError, match="sequence"):
        upsert("simple", "not a batch")
    with pytest.raises(ValueError, match="not be empty"):
        upsert("simple", [])


@pytest.mark.usefixtures("fake_adapter")
def test_upsert_unknown_use_case() -> None:
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        upsert("missing", [{"id": "doc-1", "title": "Hello"}])


@pytest.mark.parametrize(
    ("primary_keys", "expected"),
    [
        ("doc-1", ("doc-1",)),
        (["doc-1", "doc-2"], ("doc-1", "doc-2")),
        (("doc-1",), ("doc-1",)),
    ],
)
def test_delete_by_primary_keys(fake_adapter: FakeAdapter, primary_keys, expected) -> None:
    """A key or a sequence is normalized to a tuple and reaches the adapter."""
    delete("simple", primary_keys)

    assert fake_adapter.calls[-1] == ("delete", expected, None, None)


@pytest.mark.parametrize(
    ("primary_keys", "error", "message"),
    [
        ([], ValueError, "must not be empty"),
        ("a:b", ValueError, "invalid document id"),
        (["valid-id", "a:b"], ValueError, "invalid document id"),
        ({"doc-1": "x"}, TypeError, "string or a sequence"),
        (1, TypeError, "string or a sequence"),
        (b"doc-1", TypeError, "string or a sequence"),
        ("a" * 469, ValueError, "maximum is 468"),
    ],
)
def test_delete_rejects_invalid_primary_keys(fake_adapter: FakeAdapter, primary_keys, error, message) -> None:
    """Nothing reaches the adapter when a key is invalid."""
    with pytest.raises(error, match=message):
        delete("simple", primary_keys)

    assert fake_adapter.calls == []


def test_delete_by_filter(fake_adapter: FakeAdapter) -> None:
    """The abstract filter expression reaches the adapter unchanged."""
    expression = (FilterGroup((FilterTerm("id", ("doc-1",)),)),)

    delete("simple", filter=expression)

    assert fake_adapter.calls[-1] == ("delete", None, expression, None)


@pytest.mark.usefixtures("fake_adapter")
def test_delete_requires_exactly_one_form() -> None:
    """A delete has keys or a filter, never both and never neither."""
    with pytest.raises(ValueError, match="exactly one"):
        delete("simple")
    with pytest.raises(ValueError, match="exactly one"):
        delete(
            "simple",
            "doc-1",
            filter=(FilterGroup((FilterTerm("title", ("Hello",)),)),),
        )


@pytest.mark.usefixtures("fake_adapter")
def test_delete_rejects_a_string_filter() -> None:
    """A raw engine filter is not accepted."""
    with pytest.raises(TypeError, match="not a string"):
        delete("simple", filter="title = Hello")


@pytest.mark.usefixtures("fake_adapter")
def test_delete_rejects_an_empty_filter() -> None:
    """An empty filter would match everything."""
    with pytest.raises(ValueError, match="not be empty"):
        delete("simple", filter=())


@pytest.mark.parametrize(
    "term",
    [
        FilterTerm("title", ("Hello",)),
        FilterTerm("nope", ("x",)),
    ],
)
def test_filters_reject_a_field_the_schema_cannot_filter(fake_adapter: FakeAdapter, term: FilterTerm) -> None:
    """A declared-but-unfilterable or undeclared field fails before the adapter."""
    expression = (FilterGroup((term,)),)

    with pytest.raises(ValueError, match=f"filter field {term.field!r}"):
        search("simple", SearchQuery(filters=expression))
    with pytest.raises(ValueError, match=f"filter field {term.field!r}"):
        delete("simple", filter=expression)

    assert fake_adapter.calls == []


def test_filters_accept_the_primary_key_and_a_filterable_nested_field(
    fake_adapter: FakeAdapter,
) -> None:
    """``id`` is always filterable and nested fields use their declared name."""
    register_use_case(STUDIO_COURSE)
    expression = (
        FilterGroup((
            FilterTerm("id", ("doc-1",)),
            FilterTerm("tags.level0", ("openedx",)),
        )),
    )

    search("studio_course", SearchQuery(filters=expression))
    delete("studio_course", filter=expression)

    assert [call[0] for call in fake_adapter.calls] == ["search", "delete"]


def test_check_write_delegates(fake_adapter: FakeAdapter) -> None:
    """One poll reaches the adapter and returns its receipt."""
    receipt = WriteReceipt(task_id=7)

    result = check_write("simple", receipt)

    assert result.complete
    assert fake_adapter.calls[-1] == ("check_write", receipt)


@pytest.mark.usefixtures("fake_adapter")
def test_check_write_rejects_a_non_receipt() -> None:
    """The function only accepts a receipt from a write."""
    with pytest.raises(TypeError, match="WriteReceipt"):
        check_write("simple", "receipt")


@pytest.mark.usefixtures("fake_adapter")
def test_check_write_unknown_use_case() -> None:
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        check_write("missing", WriteReceipt())


@pytest.mark.usefixtures("fake_adapter")
def test_check_write_preserves_the_unit():
    """A successful check keeps the unit the receipt carried."""
    result = check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert result.unit == "course-1"


def test_check_write_names_the_unit_when_the_engine_does_not(fake_adapter):
    """A failure without a unit borrows the receipt's unit."""

    def fail(receipt):
        raise WriteFailed("task failed")

    fake_adapter.check_write = fail

    with pytest.raises(WriteFailed) as excinfo:
        check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert excinfo.value.unit == "course-1"


def test_check_write_keeps_the_unit_the_engine_reports(fake_adapter):
    """A failure that already names a unit is not wrapped again."""

    def fail(receipt):
        raise WriteFailed("task failed", unit="from-engine")

    fake_adapter.check_write = fail

    with pytest.raises(WriteFailed) as excinfo:
        check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert excinfo.value.unit == "from-engine"


def test_check_write_keeps_a_unit_the_engine_returns(fake_adapter):
    """A successful check does not overwrite a unit the adapter already set."""
    fake_adapter.check_write = lambda receipt: WriteReceipt(complete=True, unit="from-engine")

    result = check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert result.unit == "from-engine"


def test_check_writes_keeps_a_unit_the_engine_returns(fake_adapter):
    """The default batch check does not overwrite the adapter's unit."""
    fake_adapter.check_write = lambda receipt: WriteReceipt(complete=True, unit="from-engine")

    result = fake_adapter.check_writes((WriteReceipt(task_id=7, unit="course-1"),))

    assert result[0].unit == "from-engine"


def test_search_delegates_the_query_to_the_adapter(fake_adapter):
    """The typed query reaches the adapter unchanged and its result is returned."""
    query = SearchQuery(text="hello", limit=5)

    result = search("simple", query)

    assert fake_adapter.calls == [("search", query)]
    assert result == SearchResult(documents=(), total=0)


def test_search_requires_a_typed_query(fake_adapter):
    """A raw mapping is not a query, so nothing reaches the adapter."""
    with pytest.raises(TypeError, match="SearchQuery"):
        search("simple", {"text": "hello"})

    assert fake_adapter.calls == []


def test_rebuild_streams_batches_into_the_target(fake_adapter):
    """The source batches go to the target, then the target is committed."""
    result = rebuild(
        "simple",
        batch_source(
            [{"id": "doc-1", "title": "A"}],
            [{"id": "doc-2", "title": "B"}],
        ),
    )

    assert result.documents == 2
    assert ("begin_rebuild", result.target) in fake_adapter.calls
    assert ("upsert", ({"id": "doc-1", "title": "A"},), result.target) in fake_adapter.calls
    assert ("upsert", ({"id": "doc-2", "title": "B"},), result.target) in fake_adapter.calls
    assert fake_adapter.calls[-1] == ("commit_rebuild", result.target)
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


def test_rebuild_names_the_unit_of_a_failed_upsert(fake_adapter):
    """A synchronous rejection names the batch's unit."""

    def fail(documents, target=None):
        raise WriteFailed("engine rejected the batch")

    fake_adapter.upsert = fail

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "course-1"
    assert "course-1" in str(excinfo.value)
    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_rebuild_names_the_unit_of_a_failed_task(fake_adapter):
    """A failed window task names the batch that owns it."""

    def check_writes(receipts):
        raise WriteFailed("task failed", unit=receipts[0].unit)

    fake_adapter.check_writes = check_writes
    pending_upsert(fake_adapter)

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "course-1"
    assert fake_adapter.calls[-1][0] == "abort_rebuild"


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_names_the_unit_when_the_engine_does_not(fake_adapter):
    """The default batch check borrows the receipt's unit for the failure."""

    def fail(receipt):
        raise WriteFailed("task failed")

    fake_adapter.check_write = fail
    pending_upsert(fake_adapter)

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "course-1"


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_keeps_the_unit_the_check_reports(fake_adapter):
    """The default batch check re-raises a failure that already has a unit."""

    def fail(receipt):
        raise WriteFailed("task failed", unit="from-engine")

    fake_adapter.check_write = fail
    pending_upsert(fake_adapter)

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "from-engine"


def test_rebuild_keeps_the_unit_the_engine_reports(fake_adapter):
    """An upsert failure that already names a unit is not wrapped again."""

    def fail(documents, target=None):
        raise WriteFailed("engine rejected the batch", unit="from-engine")

    fake_adapter.upsert = fail

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "from-engine"


def test_rebuild_tags_each_receipt_with_its_unit(fake_adapter):
    """The unit travels with the receipt into the window."""
    seen = []

    def check_writes(receipts):
        seen.extend(receipts)
        return tuple(WriteReceipt(complete=True, unit=receipt.unit) for receipt in receipts)

    fake_adapter.check_writes = check_writes
    pending_upsert(fake_adapter)

    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert [receipt.unit for receipt in seen] == ["course-1"]


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_checks_the_window(fake_adapter):
    """A full window is checked before the source produces more."""
    pending_upsert(fake_adapter)

    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert ("check_write", WriteReceipt(task_id=1, unit="simple")) in fake_adapter.calls


def test_rebuild_does_not_queue_a_complete_receipt(fake_adapter):
    """A synchronous receipt needs no later status request."""
    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert not [call for call in fake_adapter.calls if call[0] == "check_write"]


def test_rebuild_does_not_lease_when_the_window_is_invalid(fake_adapter):
    """A bad setting raises before the lease is acquired."""
    with override_settings(OPENEDX_SEARCH_REBUILD_WINDOW="20"):
        with pytest.raises(ImproperlyConfigured):
            rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert get_rebuild_cache().get(_rebuild_key("simple")) is None
    assert not [call for call in fake_adapter.calls if call[0] == "begin_rebuild"]


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_times_out_waiting_for_a_task(fake_adapter, monkeypatch):
    """A task that stays pending cannot hold the lease forever."""
    pending_upsert(fake_adapter)
    monkeypatch.setattr("openedx_search.api._REBUILD_WAIT_TIMEOUT", 0)

    with pytest.raises(RebuildTimeout, match="waited too long"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=20)
def test_rebuild_times_out_draining_a_task(fake_adapter, monkeypatch):
    """The final drain has the same deadline as the window wait."""
    pending_upsert(fake_adapter)
    monkeypatch.setattr("openedx_search.api._REBUILD_WAIT_TIMEOUT", 0)

    with pytest.raises(RebuildTimeout, match="waited too long"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


def test_rebuild_preserves_the_source_error_when_abort_fails(fake_adapter):
    """A failing cleanup does not mask the error that caused it."""

    def fail_source():
        raise RuntimeError("database down")

    def fail_abort(target):
        fake_adapter.calls.append(("abort_rebuild", target))
        raise RuntimeError("engine unreachable")

    fake_adapter.abort_rebuild = fail_abort

    with pytest.raises(RuntimeError, match="database down"):
        rebuild("simple", fail_source)

    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


def test_rebuild_rejects_a_concurrent_rebuild(fake_adapter):
    """The lease allows one rebuild per use case."""
    cache = get_rebuild_cache()
    held = RebuildTarget(index="simple_index", version=1, generation="held")
    cache.add(_rebuild_key("simple"), held, timeout=300)

    with pytest.raises(RebuildInProgress, match="already running"):
        rebuild("simple", lambda: [])

    assert cache.get(_rebuild_key("simple")) == held
    assert not [call for call in fake_adapter.calls if call[0] == "begin_rebuild"]


def test_rebuild_aborts_when_the_source_fails(fake_adapter):
    """A source failure discards the target and releases the lease."""

    def source():
        raise RuntimeError("database down")

    with pytest.raises(RuntimeError, match="database down"):
        rebuild("simple", source)

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


def test_rebuild_aborts_on_an_invalid_document(fake_adapter):
    """Validation runs before a bad batch reaches the target."""
    with pytest.raises(DocumentError, match="required field 'title'"):
        rebuild("simple", batch_source([{"id": "doc-1"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert not [call for call in fake_adapter.calls if call[0] == "upsert"]


def test_rebuild_aborts_when_the_lease_is_lost(fake_adapter):
    """A worker that lost the lease stops before writing."""
    cache = get_rebuild_cache()

    def source():
        cache.delete(_rebuild_key("simple"))
        return [SourceBatch("simple", [{"id": "doc-1", "title": "A"}])]

    with pytest.raises(RebuildInProgress, match="lease"):
        rebuild("simple", source)

    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_rebuild_stops_when_the_lease_changes_before_commit(fake_adapter):
    """A stale worker does not swap a target that missed concurrent writes."""
    cache = get_rebuild_cache()
    other = RebuildTarget(index="simple_index", version=1, generation="other")

    def check_writes(receipts):
        cache.set(_rebuild_key("simple"), other, timeout=300)
        return tuple(WriteReceipt(complete=True) for _ in receipts)

    fake_adapter.check_writes = check_writes
    pending_upsert(fake_adapter)

    with pytest.raises(RebuildInProgress, match="taken over"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert cache.get(_rebuild_key("simple")) == other


def test_upsert_dual_writes_to_the_target(fake_adapter):
    """A matching rebuild target receives the same batch."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=1, generation="gen1")
    cache.set(_rebuild_key("simple"), target, timeout=300)
    document = {"id": "doc-1", "title": "A"}

    receipt = upsert("simple", [document])

    assert receipt.complete
    assert fake_adapter.calls == [
        ("upsert", (document,), None),
        ("upsert", (document,), target),
    ]


def test_upsert_rejects_a_version_mismatch(fake_adapter):
    """An old writer does not write a stale shape to a migration target."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=2, generation="gen2")
    cache.set(_rebuild_key("simple"), target, timeout=300)

    with pytest.raises(SchemaVersionMismatch, match="version 2"):
        upsert("simple", [{"id": "doc-1", "title": "A"}])

    assert fake_adapter.calls == []


def test_delete_dual_writes_to_the_target(fake_adapter):
    """A delete reaches the live index and the matching target."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=1, generation="gen1")
    cache.set(_rebuild_key("simple"), target, timeout=300)

    delete("simple", ["doc-1"])

    assert fake_adapter.calls == [
        ("delete", ("doc-1",), None, None),
        ("delete", ("doc-1",), None, target),
    ]


def test_delete_rejects_a_version_mismatch(fake_adapter):
    """An old writer does not delete from a migration target."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=2, generation="gen2")
    cache.set(_rebuild_key("simple"), target, timeout=300)

    with pytest.raises(SchemaVersionMismatch, match="version 2"):
        delete("simple", ["doc-1"])

    assert fake_adapter.calls == []


def test_rebuild_rejects_a_non_callable_source():
    """The source is a callable, not an iterable."""
    with pytest.raises(TypeError, match="callable"):
        rebuild("simple", "not callable")


def test_rebuild_rejects_a_plain_batch(fake_adapter):
    """The source yields SourceBatch values, not bare document sequences."""
    with pytest.raises(TypeError, match="SourceBatch"):
        rebuild("simple", lambda: ["not a batch"])

    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_source_batch_rejects_non_sequence_documents():
    """A batch's documents must be a sequence, not a string."""
    with pytest.raises(TypeError, match="sequence"):
        SourceBatch("course-1", "not a batch")


def test_source_batch_rejects_a_non_string_unit():
    """The unit is a string."""
    with pytest.raises(TypeError, match="unit"):
        SourceBatch(1, [{"id": "doc-1", "title": "A"}])


def test_source_batch_rejects_an_empty_unit():
    """The unit has to name the batch."""
    with pytest.raises(ValueError, match="unit"):
        SourceBatch("", [{"id": "doc-1", "title": "A"}])


def test_rebuild_skips_an_empty_batch(fake_adapter):
    """An empty page is not sent to the engine."""
    result = rebuild("simple", batch_source([], [{"id": "doc-1", "title": "A"}]))

    assert result.documents == 1
    assert [call for call in fake_adapter.calls if call[0] == "upsert"] == [
        ("upsert", ({"id": "doc-1", "title": "A"},), result.target)
    ]


def test_rebuild_stops_when_the_lease_expires(fake_adapter, monkeypatch):
    """A lease that cannot be refreshed stops the worker."""
    cache = get_rebuild_cache()
    monkeypatch.setattr(cache, "touch", lambda *args, **kwargs: False)

    with pytest.raises(RebuildInProgress, match="lease"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_waits_when_the_window_is_full(fake_adapter, monkeypatch):
    """A full window sleeps until a task completes."""
    sleeps = []
    monkeypatch.setattr("openedx_search.api.time.sleep", sleeps.append)
    pending = WriteReceipt(task_id=1)
    checks = iter([(pending,), (WriteReceipt(task_id=1, complete=True),)])
    fake_adapter.upsert = lambda documents, target=None: pending
    fake_adapter.check_writes = lambda receipts: next(checks)

    result = rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert result.documents == 1
    assert sleeps == [0.1]


def test_rebuild_drains_a_pending_window(fake_adapter, monkeypatch):
    """The final drain sleeps until the last task completes."""
    sleeps = []
    monkeypatch.setattr("openedx_search.api.time.sleep", sleeps.append)
    pending = WriteReceipt(task_id=1)
    checks = iter([(pending,), (WriteReceipt(task_id=1, complete=True),)])
    fake_adapter.upsert = lambda documents, target=None: pending
    fake_adapter.check_writes = lambda receipts: next(checks)

    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert sleeps == [0.1]


def test_upsert_rejects_an_invalid_cached_target(fake_adapter):
    """A corrupt cache value fails instead of being treated as no rebuild."""
    get_rebuild_cache().set(_rebuild_key("simple"), "not a target", timeout=300)

    with pytest.raises(RuntimeError, match="invalid target"):
        upsert("simple", [{"id": "doc-1", "title": "A"}])

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_lists_the_registration():
    """The status carries the registration and the configured backend."""
    statuses = indexes()

    assert len(statuses) == 1
    status = statuses[0]
    assert (status.use_case, status.index, status.version) == ("simple", "simple_index", 1)
    assert (status.engine, status.backend) == ("fake", "default")
    assert status.target is None


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_reports_the_active_target():
    """A running rebuild shows up in the use case's status."""
    target = RebuildTarget(index="simple_index", version=1, generation="gen1")
    get_rebuild_cache().set(_rebuild_key("simple"), target, timeout=300)

    assert indexes()[0].target == target


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_reports_a_backend_error():
    """One unconfigured backend does not fail the whole listing."""
    with override_settings(OPENEDX_SEARCH_USE_CASE_BACKENDS={"simple": "missing"}):
        statuses = indexes()

    assert len(statuses) == 1
    assert statuses[0].error
    assert (statuses[0].engine, statuses[0].backend) == ("", "")


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_reports_a_corrupt_lease():
    """A corrupt lease entry is reported without hiding the use case."""
    get_rebuild_cache().set(_rebuild_key("simple"), "not a target", timeout=300)

    statuses = indexes()

    assert len(statuses) == 1
    assert statuses[0].error
    assert statuses[0].target is None


def test_indexes_without_registrations():
    """An empty registry produces no statuses."""
    assert not indexes()


def test_reconcile_delegates(fake_adapter):
    """The use case resolves the adapter and its result is returned."""
    seed_applied()

    result = reconcile("simple")

    assert not result.changed
    assert fake_adapter.calls[-1] == ("reconcile",)


def test_reconcile_unknown_use_case():
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        reconcile("missing")


def test_drift_delegates(fake_adapter):
    """With matching applied state the report comes from the adapter."""
    seed_applied()
    fake_adapter.drift_status = DriftStatus.SETTINGS

    report = drift("simple")

    assert (report.index, report.version, report.status) == ("simple_index", 1, DriftStatus.SETTINGS)
    assert fake_adapter.calls == [("drift",)]


def test_drift_unknown_use_case():
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        drift("missing")


def test_drift_reports_unknown_without_recorded_state(fake_adapter):
    """An existing index with no record cannot claim a version."""
    fake_adapter.drift_status = DriftStatus.SETTINGS

    report = drift("simple")

    assert report.status is DriftStatus.UNKNOWN
    assert fake_adapter.calls == [("drift",)]


def test_drift_uses_the_recorded_version_before_the_engine(fake_adapter):
    """A version mismatch is known from the row, so no engine read is needed."""
    seed_applied(version=2)

    report = drift("simple")

    assert report.status is DriftStatus.REBUILD_REQUIRED
    assert report.live_version == 2
    assert fake_adapter.calls == []


def test_drift_reports_a_schema_changed_without_a_version_bump(fake_adapter):
    """An incompatible declaration edit at the same version is reported from the row."""
    seed_applied(schema=schema_with_removed_legacy())

    report = drift("simple")

    assert report.status is DriftStatus.SCHEMA_INCOMPATIBLE
    assert report.differences == ("field 'legacy' was removed",)
    assert fake_adapter.calls == []


def test_drift_trusts_the_engine_when_no_state_is_recorded(fake_adapter):
    """An engine that knows the live version can still report a rebuild."""
    fake_adapter.drift_status = DriftStatus.REBUILD_REQUIRED
    fake_adapter.drift_live_version = 2

    report = drift("simple")

    assert report.status is DriftStatus.REBUILD_REQUIRED
    assert report.live_version == 2


def test_reconcile_records_a_created_index(fake_adapter):
    """A create records the version, declaration and fingerprint the index now serves."""
    fake_adapter.drift_status = DriftStatus.MISSING
    fake_adapter.reconcile_created = True

    reconcile("simple")

    state = SearchIndexState.objects.get()
    assert (state.use_case, state.backend, state.index) == ("simple", "default", "simple_index")
    assert (state.version, state.fingerprint_version) == (1, FINGERPRINT_VERSION)
    assert state.fingerprint == SIMPLE_REGISTRATION.schema.fingerprint()
    assert state.declaration == SIMPLE_REGISTRATION.schema.canonical_declaration()


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_does_not_record_a_settings_only_patch():
    """A settings patch keeps the applied declaration and only refreshes its time."""
    state = seed_applied()

    reconcile("simple")

    state.refresh_from_db()
    assert (state.version, state.fingerprint) == (1, SIMPLE_REGISTRATION.schema.fingerprint())


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_adopts_an_existing_index():
    """An operator can seed the state for an index that predates the record."""
    reconcile("simple", adopt=True)

    assert SearchIndexState.objects.get().version == 1


def test_reconcile_refuses_to_adopt_another_version(fake_adapter):
    """Adoption cannot hide a pending migration."""
    fake_adapter.drift_live_version = 2

    with pytest.raises(IncompatibleChange, match="cannot be adopted"):
        reconcile("simple", adopt=True)

    assert not SearchIndexState.objects.exists()


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_only_touches_the_recorded_time():
    """A settings-only reconcile leaves version and fingerprint alone."""
    state = seed_applied()
    SearchIndexState.objects.filter(pk=state.pk).update(reconciled_at=timezone.now() - timedelta(days=1))

    reconcile("simple")

    state.refresh_from_db()
    assert (state.version, state.fingerprint) == (1, SIMPLE_REGISTRATION.schema.fingerprint())
    assert state.reconciled_at > timezone.now() - timedelta(hours=1)


def test_reconcile_all_records_a_created_index(fake_adapter):
    """The deploy records a fresh index after creating it."""
    fake_adapter.drift_status = DriftStatus.MISSING
    fake_adapter.reconcile_created = True

    reconcile_all()

    assert SearchIndexState.objects.get().version == 1


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_all_fails_on_a_schema_changed_without_a_version_bump():
    """An incompatibly edited declaration at the same version stops the deploy."""
    seed_applied(schema=schema_with_removed_legacy())

    with pytest.raises(IncompatibleChange, match="changed incompatibly") as error:
        reconcile_all()

    assert "field 'legacy' was removed" in str(error.value)
    assert "bump the schema version and rebuild" in str(error.value)


def test_reconcile_all_leaves_an_unrecorded_index_alone(fake_adapter, caplog):
    """A rollout does not patch an index whose version it cannot trust."""
    fake_adapter.drift_status = DriftStatus.SETTINGS

    with caplog.at_level(logging.WARNING, logger="openedx_search.api"):
        reports = reconcile_all()

    assert reports[0].status is DriftStatus.UNKNOWN
    assert fake_adapter.calls == [("drift",)]
    assert "adopt=True" in caplog.text


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_reports_the_applied_state():
    """The operator API shows what the last create or commit recorded."""
    seed_applied()

    status = indexes()[0]

    assert status.applied_version == 1
    assert status.fingerprint_matches is True


def test_search_index_state_names_the_use_case_and_version():
    """The record has a readable representation for operators."""
    state = seed_applied()

    assert str(state) == "simple on default: version 1"


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_flags_a_schema_change():
    """A declaration mismatch is visible without an engine call."""
    seed_applied(schema=schema_with_removed_legacy())

    status = indexes()[0]

    assert status.applied_version == 1
    assert status.fingerprint_matches is False


@pytest.mark.usefixtures("fake_adapter")
def test_rebuild_records_the_committed_version():
    """A successful swap records the version the live index now serves."""
    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert SearchIndexState.objects.get().version == 1


def test_drift_reports_a_compatible_declaration_change(fake_adapter):
    """An added optional field at the same version is applied in place."""
    evolved = replace(SIMPLE_REGISTRATION, schema=schema_with_optional(Field("note")))
    register_use_case(evolved, replace=True)
    seed_applied()

    report = drift("simple")

    assert report.status is DriftStatus.SCHEMA_COMPATIBLE
    assert fake_adapter.calls == [("drift",)]


def test_drift_keeps_settings_status_on_a_compatible_change(fake_adapter):
    """A settings patch also applying a compatible declaration change stays SETTINGS."""
    evolved = replace(SIMPLE_REGISTRATION, schema=schema_with_optional(Field("note")))
    register_use_case(evolved, replace=True)
    seed_applied()
    fake_adapter.drift_status = DriftStatus.SETTINGS

    report = drift("simple")

    assert report.status is DriftStatus.SETTINGS


def test_drift_reports_an_engine_refusal_on_a_compatible_change(fake_adapter):
    """The adapter can still refuse a document-compatible edit at the engine."""
    evolved = replace(SIMPLE_REGISTRATION, schema=schema_with_optional(Field("note")))
    register_use_case(evolved, replace=True)
    seed_applied()
    fake_adapter.drift_status = DriftStatus.INCOMPATIBLE

    report = drift("simple")

    assert report.status is DriftStatus.INCOMPATIBLE


def test_drift_treats_an_older_fingerprint_format_as_unknown(fake_adapter):
    """A row from an older canonical format cannot be compared, so it is unknown."""
    seed_applied(fingerprint_version=FINGERPRINT_VERSION - 1)

    report = drift("simple")

    assert report.status is DriftStatus.UNKNOWN
    assert fake_adapter.calls == [("drift",)]


@pytest.mark.usefixtures("fake_adapter")
def test_drift_treats_an_unreadable_declaration_as_unknown():
    """A corrupt saved declaration cannot be classified, so it is unknown."""
    state = seed_applied(schema=schema_with_removed_legacy())
    SearchIndexState.objects.filter(pk=state.pk).update(declaration="not json")

    report = drift("simple")

    assert report.status is DriftStatus.UNKNOWN


def test_reconcile_applies_a_compatible_declaration_change(fake_adapter):
    """A compatible edit is applied and its declaration recorded at the same version."""
    evolved = replace(SIMPLE_REGISTRATION, schema=schema_with_optional(Field("note")))
    register_use_case(evolved, replace=True)
    seed_applied()

    reconcile("simple")

    state = SearchIndexState.objects.get()
    assert (state.version, state.fingerprint_version) == (1, FINGERPRINT_VERSION)
    assert state.fingerprint == evolved.schema.fingerprint()
    assert state.fingerprint != SIMPLE_REGISTRATION.schema.fingerprint()
    assert state.declaration == evolved.schema.canonical_declaration()
    assert fake_adapter.calls == [("reconcile",)]


def test_reconcile_refuses_an_incompatible_declaration_change(fake_adapter):
    """A removed field at the same version needs a version bump and rebuild."""
    seed_applied(schema=schema_with_removed_legacy())

    with pytest.raises(IncompatibleChange, match="field 'legacy' was removed") as error:
        reconcile("simple")

    assert "bump the schema version and rebuild" in str(error.value)
    assert fake_adapter.calls == []
    assert SearchIndexState.objects.get().fingerprint == schema_with_removed_legacy().fingerprint()


def test_reconcile_does_not_record_an_engine_refusal(fake_adapter):
    """When the engine refuses a compatible edit, the recorded declaration stays."""
    evolved = replace(SIMPLE_REGISTRATION, schema=schema_with_optional(Field("note")))
    register_use_case(evolved, replace=True)
    seed_applied()
    fake_adapter.drift_status = DriftStatus.INCOMPATIBLE

    with pytest.raises(IncompatibleChange, match="fake index"):
        reconcile("simple")

    assert SearchIndexState.objects.get().fingerprint == SIMPLE_REGISTRATION.schema.fingerprint()


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_refuses_a_pending_migration():
    """A recorded version behind the registration is left for a rebuild."""
    seed_applied(version=2)

    with pytest.raises(IncompatibleChange, match="serves schema version 2"):
        reconcile("simple")


def test_reconcile_refuses_an_unrecorded_index_without_adopt(fake_adapter):
    """An existing index with no state is not patched before the operator seeds it."""
    fake_adapter.drift_status = DriftStatus.SETTINGS

    with pytest.raises(IncompatibleChange, match="no usable recorded schema state"):
        reconcile("simple")

    assert fake_adapter.calls == [("drift",)]


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_reseeds_an_older_fingerprint_format():
    """An older canonical format is reseeded explicitly."""
    seed_applied(fingerprint_version=FINGERPRINT_VERSION - 1)

    reconcile("simple", adopt=True)

    state = SearchIndexState.objects.get()
    assert state.fingerprint_version == FINGERPRINT_VERSION
    assert state.fingerprint == SIMPLE_REGISTRATION.schema.fingerprint()


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_refuses_an_older_fingerprint_format():
    """An older canonical format is not reseeded implicitly."""
    seed_applied(fingerprint_version=FINGERPRINT_VERSION - 1)

    with pytest.raises(IncompatibleChange, match="no usable recorded schema state"):
        reconcile("simple")


@pytest.mark.usefixtures("fake_adapter")
def test_reconcile_reseeds_an_unreadable_declaration():
    """A corrupt declaration can be reseeded explicitly."""
    state = seed_applied(schema=schema_with_removed_legacy())
    SearchIndexState.objects.filter(pk=state.pk).update(declaration="not json")

    reconcile("simple", adopt=True)

    assert SearchIndexState.objects.get().declaration == SIMPLE_SCHEMA.canonical_declaration()


def test_reconcile_records_a_recreated_index(fake_adapter):
    """A matching state is refreshed when the adapter creates a missing index again."""
    seed_applied()
    fake_adapter.reconcile_created = True

    reconcile("simple")

    assert SearchIndexState.objects.get().version == 1


def test_reconcile_all_applies_a_compatible_declaration_change(fake_adapter):
    """The deploy applies and records a compatible edit rather than failing."""
    evolved = replace(SIMPLE_REGISTRATION, schema=schema_with_optional(Field("note")))
    register_use_case(evolved, replace=True)
    seed_applied()

    reports = reconcile_all()

    assert reports[0].status is DriftStatus.SCHEMA_COMPATIBLE
    assert ("reconcile",) in fake_adapter.calls
    assert SearchIndexState.objects.get().fingerprint == evolved.schema.fingerprint()


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_does_not_compare_an_older_fingerprint_format():
    """An applied row whose format is older does not report a fingerprint match."""
    seed_applied(fingerprint_version=FINGERPRINT_VERSION - 1)

    assert indexes()[0].fingerprint_matches is None


def test_reconcile_all_applies_what_changes_in_place_and_fails_on_the_rest(fake_adapters, caplog):
    """Every index is handled before the incompatible ones fail the call."""
    with caplog.at_level(logging.INFO, logger="openedx_search.api"):
        with pytest.raises(IncompatibleChange, match="fake index 'index_incompatible' cannot change"):
            reconcile_all()

    reconciled = sorted(name for name, adapter in fake_adapters.items() if ("reconcile",) in adapter.calls)
    assert reconciled == ["uc_incompatible", "uc_missing", "uc_settings"]
    assert all(("drift",) in adapter.calls for adapter in fake_adapters.values())
    assert "Index index_rebuild_required serves schema version" in caplog.text


def test_reconcile_all_returns_the_reports(fake_adapter):
    """Without an incompatible index every report comes back."""
    second = replace(SIMPLE_REGISTRATION, use_case="second", index="second_index")
    register_use_case(second)
    seed_applied(SIMPLE_REGISTRATION)
    seed_applied(second)
    fake_adapter.drift_status = DriftStatus.SETTINGS

    reports = reconcile_all()

    assert [report.status for report in reports] == [DriftStatus.SETTINGS] * 2
    assert [call for call in fake_adapter.calls if call == ("reconcile",)] == [("reconcile",)] * 2


def test_reconcile_all_continues_past_a_refused_change(fake_adapter, monkeypatch):
    """A change the engine refuses while reconciling does not stop the next index."""
    second = replace(SIMPLE_REGISTRATION, use_case="second", index="second_index")
    register_use_case(second)
    seed_applied(SIMPLE_REGISTRATION)
    seed_applied(second)
    fake_adapter.drift_status = DriftStatus.SETTINGS
    outcomes = iter([IncompatibleChange("engine refused title"), None])

    def reconcile_once():
        fake_adapter.calls.append(("reconcile",))
        outcome = next(outcomes)
        if outcome is not None:
            raise outcome
        return ReconcileResult(index=fake_adapter.index, version=fake_adapter.schema.version)

    monkeypatch.setattr(fake_adapter, "reconcile", reconcile_once)

    with pytest.raises(IncompatibleChange, match="engine refused title"):
        reconcile_all()

    assert fake_adapter.calls.count(("reconcile",)) == 2


def test_reconcile_all_skips_a_use_case_that_selects_no_backend(fake_adapter, caplog):
    """A use case with no override and no default has search turned off, so its index is left alone."""
    register_use_case(replace(SIMPLE_REGISTRATION, use_case="second", index="second_index"))
    fake_adapter.drift_status = DriftStatus.MISSING

    with override_settings(OPENEDX_SEARCH_DEFAULT_BACKEND=None, OPENEDX_SEARCH_USE_CASE_BACKENDS={"second": "default"}):
        with caplog.at_level(logging.INFO, logger="openedx_search.api"):
            reports = reconcile_all()

    assert len(reports) == 1
    assert fake_adapter.calls.count(("drift",)) == 1
    assert "Use case simple selects no search backend; not reconciling index simple_index" in caplog.text


def test_reconcile_all_fails_on_an_undeclared_backend(fake_adapter):
    """Naming a backend that is not declared is a mistake, not a choice to turn search off."""
    with override_settings(OPENEDX_SEARCH_DEFAULT_BACKEND="typo"):
        with pytest.raises(BackendNotFound, match="'typo' is not declared"):
            reconcile_all()

    assert fake_adapter.calls == []


def test_reconcile_all_rejects_an_unsupported_schema(fake_adapter, monkeypatch):
    """A schema the adapter cannot represent stops the deploy before any engine request."""

    def unsupported():
        raise UnsupportedSchema("fake cannot represent: everything")

    monkeypatch.setattr(fake_adapter, "validate_schema", unsupported)

    with pytest.raises(UnsupportedSchema):
        reconcile_all()

    assert fake_adapter.calls == []
