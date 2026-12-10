"""Tests for the consumer API contracts."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from openedx_search.adapters import (
    AdapterError,
    CredentialScope,
    DocumentBatch,
    FilterGroup,
    FilterTerm,
    RebuildTarget,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteFailed,
    WriteReceipt,
)
from openedx_search.api import (
    DEFAULT_CREDENTIAL_LIFETIME,
    DocumentError,
    RebuildInProgress,
    RebuildTimeout,
    SchemaVersionMismatch,
    SourceBatch,
    _rebuild_key,
    check_write,
    delete,
    indexes,
    mint_credential,
    partial_update,
    rebuild,
    reconcile,
    search,
    upsert,
)
from openedx_search.config import get_rebuild_cache
from openedx_search.registry import UseCaseNotRegistered, register_use_case
from tests.fakes import FakeAdapter
from tests.fixtures import STUDIO_COURSE


def batch_source(
    *batches: Sequence[Mapping[str, Any]],
    unit: str = "simple",
) -> Callable[[], list[SourceBatch]]:
    """Return a rebuild source that tags each batch with a unit."""
    return lambda: [SourceBatch(unit, batch) for batch in batches]


MOMENT = datetime(2026, 12, 31, 12, tzinfo=UTC)


def pending_upsert(fake_adapter: FakeAdapter, task_id: int = 1) -> None:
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


def test_mint_credential_rejects_a_mismatched_expiry(
    fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An adapter that returns a different expiry would mislead the browser."""
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("org", ("openedx",)),)),))
    original = fake_adapter.mint_credential

    def mismatched(scope: CredentialScope, expires_at: datetime) -> SearchCredential:
        credential = original(scope, expires_at)
        return replace(credential, expires_at=expires_at + timedelta(seconds=1))

    monkeypatch.setattr(fake_adapter, "mint_credential", mismatched)

    with pytest.raises(AdapterError, match="different expiry"):
        mint_credential("simple", scope, timedelta(hours=1))


@pytest.mark.usefixtures("fake_adapter")
def test_mint_credential_truncates_the_expiry_to_whole_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The returned expiry is the whole-second value the engine embeds."""
    frozen = MOMENT.replace(microsecond=789000)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls: type[datetime], tz: Any = None) -> datetime:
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
    fake_adapter: FakeAdapter, scope: object, expires_in: object, error: type[Exception], message: str
) -> None:
    """Invalid input fails before the adapter is resolved."""
    with pytest.raises(error, match=message):
        mint_credential("simple", scope, expires_in)  # type: ignore[arg-type]

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_mint_credential_unknown_use_case() -> None:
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


def test_partial_update_delegates_the_batch(fake_adapter: FakeAdapter) -> None:
    """The partial batch reaches the adapter unchanged."""
    receipt = partial_update("simple", [{"id": "doc-1", "title": "B"}])

    assert receipt.complete
    assert fake_adapter.calls == [("partial_update", ({"id": "doc-1", "title": "B"},), True)]


def test_partial_update_allows_missing_required_fields(fake_adapter: FakeAdapter) -> None:
    """The stored document keeps the required fields the caller does not send."""
    partial_update("simple", [{"id": "doc-1"}])

    assert fake_adapter.calls == [("partial_update", ({"id": "doc-1"},), True)]


def test_partial_update_can_skip_the_existence_check(fake_adapter: FakeAdapter) -> None:
    """The caller can opt out of the engine's existence requirement."""
    partial_update("simple", [{"id": "doc-1"}], require_existing=False)

    assert fake_adapter.calls == [("partial_update", ({"id": "doc-1"},), False)]


def test_partial_update_rejects_a_non_bool_require_existing(fake_adapter: FakeAdapter) -> None:
    """The flag is a boolean, not a truthy string."""
    with pytest.raises(TypeError, match="require_existing"):
        partial_update("simple", [{"id": "doc-1"}], require_existing="yes")

    assert fake_adapter.calls == []


def test_partial_update_rejects_invalid_documents(fake_adapter: FakeAdapter) -> None:
    """A partial document still validates the fields it sends."""
    with pytest.raises(DocumentError, match="unknown field 'nope'"):
        partial_update("simple", [{"id": "doc-1", "nope": "x"}])

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_partial_update_requires_a_batch() -> None:
    """A string is not a batch, and an empty batch is rejected."""
    with pytest.raises(TypeError, match="sequence"):
        partial_update("simple", "not a batch")
    with pytest.raises(ValueError, match="not be empty"):
        partial_update("simple", [])


def test_partial_update_rejects_a_running_rebuild(fake_adapter: FakeAdapter) -> None:
    """A partial update cannot be mirrored to a target that may lack the document."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=1, generation="gen1")
    cache.set(_rebuild_key("simple"), target, timeout=300)

    with pytest.raises(RebuildInProgress, match="partial updates"):
        partial_update("simple", [{"id": "doc-1"}])

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_partial_update_unknown_use_case() -> None:
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        partial_update("missing", [{"id": "doc-1"}])


@pytest.mark.parametrize(
    ("primary_keys", "expected"),
    [
        ("doc-1", ("doc-1",)),
        (["doc-1", "doc-2"], ("doc-1", "doc-2")),
        (("doc-1",), ("doc-1",)),
    ],
)
def test_delete_by_primary_keys(fake_adapter: FakeAdapter, primary_keys: object, expected: tuple[str, ...]) -> None:
    """A key or a sequence is normalized to a tuple and reaches the adapter."""
    delete("simple", primary_keys)  # type: ignore[arg-type]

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
def test_delete_rejects_invalid_primary_keys(
    fake_adapter: FakeAdapter, primary_keys: object, error: type[Exception], message: str
) -> None:
    """Nothing reaches the adapter when a key is invalid."""
    with pytest.raises(error, match=message):
        delete("simple", primary_keys)  # type: ignore[arg-type]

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
def test_check_write_preserves_the_unit() -> None:
    """A successful check keeps the unit the receipt carried."""
    result = check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert result.unit == "course-1"


def test_check_write_names_the_unit_when_the_engine_does_not(fake_adapter: FakeAdapter) -> None:
    """A failure without a unit borrows the receipt's unit."""

    def fail(receipt: WriteReceipt) -> NoReturn:
        raise WriteFailed("task failed")

    fake_adapter.check_write = fail

    with pytest.raises(WriteFailed) as excinfo:
        check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert excinfo.value.unit == "course-1"


def test_check_write_keeps_the_unit_the_engine_reports(fake_adapter: FakeAdapter) -> None:
    """A failure that already names a unit is not wrapped again."""

    def fail(receipt: WriteReceipt) -> NoReturn:
        raise WriteFailed("task failed", unit="from-engine")

    fake_adapter.check_write = fail

    with pytest.raises(WriteFailed) as excinfo:
        check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert excinfo.value.unit == "from-engine"


def test_check_write_keeps_a_unit_the_engine_returns(fake_adapter: FakeAdapter) -> None:
    """A successful check does not overwrite a unit the adapter already set."""
    fake_adapter.check_write = lambda receipt: WriteReceipt(complete=True, unit="from-engine")

    result = check_write("simple", WriteReceipt(task_id=7, unit="course-1"))

    assert result.unit == "from-engine"


def test_check_writes_keeps_a_unit_the_engine_returns(fake_adapter: FakeAdapter) -> None:
    """The default batch check does not overwrite the adapter's unit."""
    fake_adapter.check_write = lambda receipt: WriteReceipt(complete=True, unit="from-engine")

    result = fake_adapter.check_writes((WriteReceipt(task_id=7, unit="course-1"),))

    assert result[0].unit == "from-engine"


def test_search_delegates_the_query_to_the_adapter(fake_adapter: FakeAdapter) -> None:
    """The typed query reaches the adapter unchanged and its result is returned."""
    query = SearchQuery(text="hello", limit=5)

    result = search("simple", query)

    assert fake_adapter.calls == [("search", query)]
    assert result == SearchResult(documents=(), total=0)


def test_search_requires_a_typed_query(fake_adapter: FakeAdapter) -> None:
    """A raw mapping is not a query, so nothing reaches the adapter."""
    with pytest.raises(TypeError, match="SearchQuery"):
        search("simple", {"text": "hello"})  # type: ignore[arg-type]

    assert fake_adapter.calls == []


def test_rebuild_streams_batches_into_the_target(fake_adapter: FakeAdapter) -> None:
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


def test_rebuild_hides_the_target_until_begin_rebuild_returns(fake_adapter: FakeAdapter) -> None:
    """Writers see no target while begin_rebuild creates it."""
    cache = get_rebuild_cache()
    seen: dict[str, Any] = {}

    def begin_rebuild(target: RebuildTarget) -> None:
        fake_adapter.calls.append(("begin_rebuild", target))
        seen["lease"] = cache.get(_rebuild_key("simple"))
        with pytest.raises(RebuildInProgress, match="already running"):
            rebuild("simple", lambda: [])
        seen["write"] = upsert("simple", [{"id": "doc-1", "title": "A"}])

    def source() -> list[SourceBatch]:
        seen["after_begin"] = cache.get(_rebuild_key("simple"))
        return [SourceBatch("simple", [{"id": "doc-1", "title": "A"}])]

    fake_adapter.begin_rebuild = begin_rebuild
    result = rebuild("simple", source)

    assert seen["lease"] is not None
    assert seen["lease"] != result.target
    assert seen["after_begin"] == result.target
    assert seen["write"].complete
    assert ("upsert", ({"id": "doc-1", "title": "A"},), None) in fake_adapter.calls


def test_rebuild_releases_the_lease_when_begin_rebuild_fails(fake_adapter: FakeAdapter) -> None:
    """A failed setup releases the pending lease and aborts the target."""

    def fail_begin(target: RebuildTarget) -> NoReturn:
        fake_adapter.calls.append(("begin_rebuild", target))
        raise RuntimeError("engine down")

    fake_adapter.begin_rebuild = fail_begin

    with pytest.raises(RuntimeError, match="engine down"):
        rebuild("simple", lambda: [])

    assert get_rebuild_cache().get(_rebuild_key("simple")) is None
    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_rebuild_names_the_unit_of_a_failed_upsert(fake_adapter: FakeAdapter) -> None:
    """A synchronous rejection names the batch's unit."""

    def fail(documents: DocumentBatch, target: RebuildTarget | None = None) -> NoReturn:
        raise WriteFailed("engine rejected the batch")

    fake_adapter.upsert = fail

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "course-1"
    assert "course-1" in str(excinfo.value)
    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_rebuild_names_the_unit_of_a_failed_task(fake_adapter: FakeAdapter) -> None:
    """A failed window task names the batch that owns it."""

    def check_writes(receipts: Sequence[WriteReceipt]) -> tuple[WriteReceipt, ...]:
        raise WriteFailed("task failed", unit=receipts[0].unit)

    fake_adapter.check_writes = check_writes
    pending_upsert(fake_adapter)

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "course-1"
    assert fake_adapter.calls[-1][0] == "abort_rebuild"


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_names_the_unit_when_the_engine_does_not(fake_adapter: FakeAdapter) -> None:
    """The default batch check borrows the receipt's unit for the failure."""

    def fail(receipt: WriteReceipt) -> NoReturn:
        raise WriteFailed("task failed")

    fake_adapter.check_write = fail
    pending_upsert(fake_adapter)

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "course-1"


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_keeps_the_unit_the_check_reports(fake_adapter: FakeAdapter) -> None:
    """The default batch check re-raises a failure that already has a unit."""

    def fail(receipt: WriteReceipt) -> NoReturn:
        raise WriteFailed("task failed", unit="from-engine")

    fake_adapter.check_write = fail
    pending_upsert(fake_adapter)

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "from-engine"


def test_rebuild_keeps_the_unit_the_engine_reports(fake_adapter: FakeAdapter) -> None:
    """An upsert failure that already names a unit is not wrapped again."""

    def fail(documents: DocumentBatch, target: RebuildTarget | None = None) -> NoReturn:
        raise WriteFailed("engine rejected the batch", unit="from-engine")

    fake_adapter.upsert = fail

    with pytest.raises(WriteFailed) as excinfo:
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert excinfo.value.unit == "from-engine"


def test_rebuild_tags_each_receipt_with_its_unit(fake_adapter: FakeAdapter) -> None:
    """The unit travels with the receipt into the window."""
    seen = []

    def check_writes(receipts: Sequence[WriteReceipt]) -> tuple[WriteReceipt, ...]:
        seen.extend(receipts)
        return tuple(WriteReceipt(complete=True, unit=receipt.unit) for receipt in receipts)

    fake_adapter.check_writes = check_writes
    pending_upsert(fake_adapter)

    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}], unit="course-1"))

    assert [receipt.unit for receipt in seen] == ["course-1"]


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_checks_the_window(fake_adapter: FakeAdapter) -> None:
    """A full window is checked before the source produces more."""
    pending_upsert(fake_adapter)

    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert ("check_write", WriteReceipt(task_id=1, unit="simple")) in fake_adapter.calls


def test_rebuild_does_not_queue_a_complete_receipt(fake_adapter: FakeAdapter) -> None:
    """A synchronous receipt needs no later status request."""
    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert not [call for call in fake_adapter.calls if call[0] == "check_write"]


def test_rebuild_does_not_lease_when_the_window_is_invalid(fake_adapter: FakeAdapter) -> None:
    """A bad setting raises before the lease is acquired."""
    with override_settings(OPENEDX_SEARCH_REBUILD_WINDOW="20"):
        with pytest.raises(ImproperlyConfigured):
            rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert get_rebuild_cache().get(_rebuild_key("simple")) is None
    assert not [call for call in fake_adapter.calls if call[0] == "begin_rebuild"]


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_times_out_waiting_for_a_task(fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch) -> None:
    """A task that stays pending cannot hold the lease forever."""
    pending_upsert(fake_adapter)
    monkeypatch.setattr("openedx_search.api._REBUILD_WAIT_TIMEOUT", 0)

    with pytest.raises(RebuildTimeout, match="waited too long"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=20)
def test_rebuild_times_out_draining_a_task(fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch) -> None:
    """The final drain has the same deadline as the window wait."""
    pending_upsert(fake_adapter)
    monkeypatch.setattr("openedx_search.api._REBUILD_WAIT_TIMEOUT", 0)

    with pytest.raises(RebuildTimeout, match="waited too long"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


def test_rebuild_preserves_the_source_error_when_abort_fails(fake_adapter: FakeAdapter) -> None:
    """A failing cleanup does not mask the error that caused it."""

    def fail_source() -> NoReturn:
        raise RuntimeError("database down")

    def fail_abort(target: RebuildTarget) -> NoReturn:
        fake_adapter.calls.append(("abort_rebuild", target))
        raise RuntimeError("engine unreachable")

    fake_adapter.abort_rebuild = fail_abort

    with pytest.raises(RuntimeError, match="database down"):
        rebuild("simple", fail_source)

    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


def test_rebuild_rejects_a_concurrent_rebuild(fake_adapter: FakeAdapter) -> None:
    """The lease allows one rebuild per use case."""
    cache = get_rebuild_cache()
    held = RebuildTarget(index="simple_index", version=1, generation="held")
    cache.add(_rebuild_key("simple"), held, timeout=300)

    with pytest.raises(RebuildInProgress, match="already running"):
        rebuild("simple", lambda: [])

    assert cache.get(_rebuild_key("simple")) == held
    assert not [call for call in fake_adapter.calls if call[0] == "begin_rebuild"]


def test_rebuild_aborts_when_the_source_fails(fake_adapter: FakeAdapter) -> None:
    """A source failure discards the target and releases the lease."""

    def source() -> NoReturn:
        raise RuntimeError("database down")

    with pytest.raises(RuntimeError, match="database down"):
        rebuild("simple", source)

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


def test_rebuild_aborts_on_an_invalid_document(fake_adapter: FakeAdapter) -> None:
    """Validation runs before a bad batch reaches the target."""
    with pytest.raises(DocumentError, match="required field 'title'"):
        rebuild("simple", batch_source([{"id": "doc-1"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert not [call for call in fake_adapter.calls if call[0] == "upsert"]


def test_rebuild_aborts_when_the_lease_is_lost(fake_adapter: FakeAdapter) -> None:
    """A worker that lost the lease stops before writing."""
    cache = get_rebuild_cache()

    def source() -> list[SourceBatch]:
        cache.delete(_rebuild_key("simple"))
        return [SourceBatch("simple", [{"id": "doc-1", "title": "A"}])]

    with pytest.raises(RebuildInProgress, match="lease"):
        rebuild("simple", source)

    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_rebuild_stops_when_the_lease_changes_before_commit(fake_adapter: FakeAdapter) -> None:
    """A stale worker does not swap a target that missed concurrent writes."""
    cache = get_rebuild_cache()
    other = RebuildTarget(index="simple_index", version=1, generation="other")

    def check_writes(receipts: Sequence[WriteReceipt]) -> tuple[WriteReceipt, ...]:
        cache.set(_rebuild_key("simple"), other, timeout=300)
        return tuple(WriteReceipt(complete=True) for _ in receipts)

    fake_adapter.check_writes = check_writes
    pending_upsert(fake_adapter)

    with pytest.raises(RebuildInProgress, match="taken over"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert cache.get(_rebuild_key("simple")) == other


def test_rebuild_aborts_when_the_lease_changes_during_begin_rebuild(fake_adapter: FakeAdapter) -> None:
    """A stale setup worker does not expose a target after losing its lease."""
    cache = get_rebuild_cache()
    other = RebuildTarget(index="simple_index", version=1, generation="other")

    def begin_rebuild(target: RebuildTarget) -> None:
        fake_adapter.calls.append(("begin_rebuild", target))
        cache.set(_rebuild_key("simple"), other, timeout=300)

    fake_adapter.begin_rebuild = begin_rebuild

    with pytest.raises(RebuildInProgress, match="taken over"):
        rebuild("simple", lambda: [])

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert cache.get(_rebuild_key("simple")) == other


def test_upsert_dual_writes_to_the_target(fake_adapter: FakeAdapter) -> None:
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


def test_upsert_rejects_a_version_mismatch(fake_adapter: FakeAdapter) -> None:
    """An old writer does not write a stale shape to a migration target."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=2, generation="gen2")
    cache.set(_rebuild_key("simple"), target, timeout=300)

    with pytest.raises(SchemaVersionMismatch, match="version 2"):
        upsert("simple", [{"id": "doc-1", "title": "A"}])

    assert fake_adapter.calls == []


def test_delete_dual_writes_to_the_target(fake_adapter: FakeAdapter) -> None:
    """A delete reaches the live index and the matching target."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=1, generation="gen1")
    cache.set(_rebuild_key("simple"), target, timeout=300)

    delete("simple", ["doc-1"])

    assert fake_adapter.calls == [
        ("delete", ("doc-1",), None, None),
        ("delete", ("doc-1",), None, target),
    ]


def test_delete_rejects_a_version_mismatch(fake_adapter: FakeAdapter) -> None:
    """An old writer does not delete from a migration target."""
    cache = get_rebuild_cache()
    target = RebuildTarget(index="simple_index", version=2, generation="gen2")
    cache.set(_rebuild_key("simple"), target, timeout=300)

    with pytest.raises(SchemaVersionMismatch, match="version 2"):
        delete("simple", ["doc-1"])

    assert fake_adapter.calls == []


def test_rebuild_rejects_a_non_callable_source() -> None:
    """The source is a callable, not an iterable."""
    with pytest.raises(TypeError, match="callable"):
        rebuild("simple", "not callable")  # type: ignore[arg-type]


def test_rebuild_rejects_a_plain_batch(fake_adapter: FakeAdapter) -> None:
    """The source yields SourceBatch values, not bare document sequences."""
    with pytest.raises(TypeError, match="SourceBatch"):
        rebuild("simple", lambda: ["not a batch"])  # type: ignore[arg-type]

    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_source_batch_rejects_non_sequence_documents() -> None:
    """A batch's documents must be a sequence, not a string."""
    with pytest.raises(TypeError, match="sequence"):
        SourceBatch("course-1", "not a batch")  # type: ignore[arg-type]


def test_source_batch_rejects_a_non_string_unit() -> None:
    """The unit is a string."""
    with pytest.raises(TypeError, match="unit"):
        SourceBatch(1, [{"id": "doc-1", "title": "A"}])  # type: ignore[arg-type]


def test_source_batch_rejects_an_empty_unit() -> None:
    """The unit has to name the batch."""
    with pytest.raises(ValueError, match="unit"):
        SourceBatch("", [{"id": "doc-1", "title": "A"}])


def test_rebuild_skips_an_empty_batch(fake_adapter: FakeAdapter) -> None:
    """An empty page is not sent to the engine."""
    result = rebuild("simple", batch_source([], [{"id": "doc-1", "title": "A"}]))

    assert result.documents == 1
    assert [call for call in fake_adapter.calls if call[0] == "upsert"] == [
        ("upsert", ({"id": "doc-1", "title": "A"},), result.target)
    ]


def test_rebuild_stops_when_the_lease_expires(fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lease that cannot be refreshed stops the worker."""
    cache = get_rebuild_cache()
    monkeypatch.setattr(cache, "touch", lambda *args, **kwargs: False)

    with pytest.raises(RebuildInProgress, match="lease"):
        rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert fake_adapter.calls[-1][0] == "abort_rebuild"


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_waits_when_the_window_is_full(fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_rebuild_drains_a_pending_window(fake_adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch) -> None:
    """The final drain sleeps until the last task completes."""
    sleeps = []
    monkeypatch.setattr("openedx_search.api.time.sleep", sleeps.append)
    pending = WriteReceipt(task_id=1)
    checks = iter([(pending,), (WriteReceipt(task_id=1, complete=True),)])
    fake_adapter.upsert = lambda documents, target=None: pending
    fake_adapter.check_writes = lambda receipts: next(checks)

    rebuild("simple", batch_source([{"id": "doc-1", "title": "A"}]))

    assert sleeps == [0.1]


def test_upsert_rejects_an_invalid_cached_target(fake_adapter: FakeAdapter) -> None:
    """A corrupt cache value fails instead of being treated as no rebuild."""
    get_rebuild_cache().set(_rebuild_key("simple"), "not a target", timeout=300)

    with pytest.raises(RuntimeError, match="invalid target"):
        upsert("simple", [{"id": "doc-1", "title": "A"}])

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_lists_the_registration() -> None:
    """The status carries the registration and the configured backend."""
    statuses = indexes()

    assert len(statuses) == 1
    status = statuses[0]
    assert (status.use_case, status.index, status.version) == ("simple", "simple_index", 1)
    assert (status.engine, status.backend) == ("fake", "default")
    assert status.target is None


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_reports_the_active_target() -> None:
    """A running rebuild shows up in the use case's status."""
    target = RebuildTarget(index="simple_index", version=1, generation="gen1")
    get_rebuild_cache().set(_rebuild_key("simple"), target, timeout=300)

    assert indexes()[0].target == target


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_reports_a_backend_error() -> None:
    """One unconfigured backend does not fail the whole listing."""
    with override_settings(OPENEDX_SEARCH_USE_CASE_BACKENDS={"simple": "missing"}):
        statuses = indexes()

    assert len(statuses) == 1
    assert statuses[0].error
    assert (statuses[0].engine, statuses[0].backend) == ("", "")


@pytest.mark.usefixtures("fake_adapter")
def test_indexes_reports_a_corrupt_lease() -> None:
    """A corrupt lease entry is reported without hiding the use case."""
    get_rebuild_cache().set(_rebuild_key("simple"), "not a target", timeout=300)

    statuses = indexes()

    assert len(statuses) == 1
    assert statuses[0].error
    assert statuses[0].target is None


def test_indexes_without_registrations() -> None:
    """An empty registry produces no statuses."""
    assert not indexes()


def test_reconcile_delegates(fake_adapter: FakeAdapter) -> None:
    """The use case resolves the adapter and its result is returned."""
    result = reconcile("simple")

    assert not result.changed
    assert fake_adapter.calls[-1] == ("reconcile",)


def test_reconcile_unknown_use_case() -> None:
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        reconcile("missing")
