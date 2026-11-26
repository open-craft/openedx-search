"""Tests for the consumer API contracts."""

from datetime import timedelta

import pytest
from django.test import override_settings

from openedx_search.adapters import (
    CredentialScope,
    FilterGroup,
    FilterTerm,
    RebuildTarget,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteReceipt,
)
from openedx_search.api import (
    DocumentError,
    RebuildInProgress,
    SchemaVersionMismatch,
    _rebuild_key,
    check_write,
    delete,
    indexes,
    mint_credential,
    rebuild,
    reconcile,
    search,
    upsert,
)
from openedx_search.config import get_rebuild_cache
from openedx_search.registry import UseCaseNotRegistered, register_use_case
from tests.fixtures import STUDIO_COURSE


def test_mint_credential_delegates(fake_adapter):
    """The scope and lifetime reach the adapter and its credential is returned."""
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("org", ("openedx",)),)),))

    credential = mint_credential("simple", scope, timedelta(hours=1))

    assert credential == SearchCredential(url="http://fake", index_name="simple_index", api_key="key")
    assert fake_adapter.calls[-1] == ("mint_credential", scope, timedelta(hours=1))


@pytest.mark.parametrize(
    ("scope", "expires_in", "message"),
    [
        ((), timedelta(hours=1), "CredentialScope"),
        (CredentialScope(), 3600, "timedelta"),
        (CredentialScope(), timedelta(0), "must be positive"),
    ],
)
def test_mint_credential_rejects_invalid_arguments(fake_adapter, scope, expires_in, message):
    """Invalid input fails before the adapter is resolved."""
    with pytest.raises(ValueError, match=message):
        mint_credential("simple", scope, expires_in)

    assert fake_adapter.calls == []


def test_mint_credential_unknown_use_case():
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        mint_credential("missing", CredentialScope(), timedelta(hours=1))


def test_upsert_validates_and_sends_the_batch(fake_adapter):
    """A valid batch reaches the adapter and returns its receipt."""
    receipt = upsert("simple", [{"id": "doc-1", "title": "Hello"}])

    assert receipt.complete
    assert fake_adapter.calls == [("upsert", ({"id": "doc-1", "title": "Hello"},), None)]


def test_upsert_rejects_invalid_documents(fake_adapter):
    """Validation happens before the adapter call."""
    with pytest.raises(DocumentError, match="required field 'title'"):
        upsert("simple", [{"id": "doc-1"}])

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_upsert_requires_a_batch():
    """A string is not a batch, and an empty batch is rejected."""
    with pytest.raises(ValueError, match="sequence"):
        upsert("simple", "not a batch")
    with pytest.raises(ValueError, match="not be empty"):
        upsert("simple", [])


@pytest.mark.usefixtures("fake_adapter")
def test_upsert_unknown_use_case():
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
def test_delete_by_primary_keys(fake_adapter, primary_keys, expected):
    """A key or a sequence is normalized to a tuple and reaches the adapter."""
    delete("simple", primary_keys)

    assert fake_adapter.calls[-1] == ("delete", expected, None, None)


@pytest.mark.parametrize(
    ("primary_keys", "message"),
    [
        ([], "must not be empty"),
        ("a:b", "invalid document id"),
        (["valid-id", "a:b"], "invalid document id"),
        ({"doc-1": "x"}, "string or a sequence"),
        (1, "string or a sequence"),
        (b"doc-1", "string or a sequence"),
        ("a" * 469, "maximum is 468"),
    ],
)
def test_delete_rejects_invalid_primary_keys(fake_adapter, primary_keys, message):
    """Nothing reaches the adapter when a key is invalid."""
    with pytest.raises(ValueError, match=message):
        delete("simple", primary_keys)

    assert fake_adapter.calls == []


def test_delete_by_filter(fake_adapter):
    """The abstract filter expression reaches the adapter unchanged."""
    expression = (FilterGroup((FilterTerm("id", ("doc-1",)),)),)

    delete("simple", filter=expression)

    assert fake_adapter.calls[-1] == ("delete", None, expression, None)


@pytest.mark.usefixtures("fake_adapter")
def test_delete_requires_exactly_one_form():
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
def test_delete_rejects_a_string_filter():
    """A raw engine filter is not accepted."""
    with pytest.raises(ValueError, match="not a string"):
        delete("simple", filter="title = Hello")


@pytest.mark.usefixtures("fake_adapter")
def test_delete_rejects_an_empty_filter():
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
def test_filters_reject_a_field_the_schema_cannot_filter(fake_adapter, term):
    """A declared-but-unfilterable or undeclared field fails before the adapter."""
    expression = (FilterGroup((term,)),)

    with pytest.raises(ValueError, match=f"filter field {term.field!r}"):
        search("simple", SearchQuery(filters=expression))
    with pytest.raises(ValueError, match=f"filter field {term.field!r}"):
        delete("simple", filter=expression)

    assert fake_adapter.calls == []


def test_filters_accept_the_primary_key_and_a_filterable_nested_field(fake_adapter):
    """``id`` is always filterable and nested fields use their declared name."""
    register_use_case(STUDIO_COURSE)
    expression = (
        FilterGroup(
            (
                FilterTerm("id", ("doc-1",)),
                FilterTerm("tags.level0", ("openedx",)),
            )
        ),
    )

    search("studio_course", SearchQuery(filters=expression))
    delete("studio_course", filter=expression)

    assert [call[0] for call in fake_adapter.calls] == ["search", "delete"]


def test_check_write_delegates(fake_adapter):
    """One poll reaches the adapter and returns its receipt."""
    receipt = WriteReceipt(task_id=7)

    result = check_write("simple", receipt)

    assert result.complete
    assert fake_adapter.calls[-1] == ("check_write", receipt)


@pytest.mark.usefixtures("fake_adapter")
def test_check_write_rejects_a_non_receipt():
    """The function only accepts a receipt from a write."""
    with pytest.raises(ValueError, match="WriteReceipt"):
        check_write("simple", "receipt")


@pytest.mark.usefixtures("fake_adapter")
def test_check_write_unknown_use_case():
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        check_write("missing", WriteReceipt())


def test_rebuild_streams_batches_into_the_target(fake_adapter):
    """The source batches go to the target, then the target is committed."""
    result = rebuild(
        "simple",
        lambda: [
            [{"id": "doc-1", "title": "A"}],
            [{"id": "doc-2", "title": "B"}],
        ],
    )

    assert result.documents == 2
    assert ("begin_rebuild", result.target) in fake_adapter.calls
    assert ("upsert", ({"id": "doc-1", "title": "A"},), result.target) in fake_adapter.calls
    assert ("upsert", ({"id": "doc-2", "title": "B"},), result.target) in fake_adapter.calls
    assert fake_adapter.calls[-1] == ("commit_rebuild", result.target)
    assert get_rebuild_cache().get(_rebuild_key("simple")) is None


@override_settings(OPENEDX_SEARCH_REBUILD_WINDOW=1)
def test_rebuild_checks_the_window(fake_adapter):
    """A full window is checked before the source produces more."""
    rebuild("simple", lambda: [[{"id": "doc-1", "title": "A"}]])

    assert ("check_write", WriteReceipt(complete=True)) in fake_adapter.calls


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
        rebuild("simple", lambda: [[{"id": "doc-1"}]])

    assert fake_adapter.calls[-1][0] == "abort_rebuild"
    assert not [call for call in fake_adapter.calls if call[0] == "upsert"]


def test_rebuild_aborts_when_the_lease_is_lost(fake_adapter):
    """A worker that lost the lease stops before writing."""
    cache = get_rebuild_cache()

    def source():
        cache.delete(_rebuild_key("simple"))
        return [[{"id": "doc-1", "title": "A"}]]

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

    with pytest.raises(RebuildInProgress, match="taken over"):
        rebuild("simple", lambda: [[{"id": "doc-1", "title": "A"}]])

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
    with pytest.raises(ValueError, match="callable"):
        rebuild("simple", "not callable")


def test_rebuild_rejects_a_non_sequence_batch(fake_adapter):
    """Every yielded batch is a sequence of mappings."""
    with pytest.raises(ValueError, match="sequences"):
        rebuild("simple", lambda: ["not a batch"])

    assert fake_adapter.calls[-1][0] == "abort_rebuild"


def test_rebuild_skips_an_empty_batch(fake_adapter):
    """An empty page is not sent to the engine."""
    result = rebuild("simple", lambda: [[], [{"id": "doc-1", "title": "A"}]])

    assert result.documents == 1
    assert [call for call in fake_adapter.calls if call[0] == "upsert"] == [
        ("upsert", ({"id": "doc-1", "title": "A"},), result.target)
    ]


def test_rebuild_stops_when_the_lease_expires(fake_adapter, monkeypatch):
    """A lease that cannot be refreshed stops the worker."""
    cache = get_rebuild_cache()
    monkeypatch.setattr(cache, "touch", lambda *args, **kwargs: False)

    with pytest.raises(RebuildInProgress, match="lease"):
        rebuild("simple", lambda: [[{"id": "doc-1", "title": "A"}]])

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

    result = rebuild("simple", lambda: [[{"id": "doc-1", "title": "A"}]])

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

    rebuild("simple", lambda: [[{"id": "doc-1", "title": "A"}]])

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


def test_indexes_without_registrations():
    """An empty registry produces no statuses."""
    assert not indexes()


def test_reconcile_delegates(fake_adapter):
    """The use case resolves the adapter and its result is returned."""
    result = reconcile("simple")

    assert not result.changed
    assert fake_adapter.calls[-1] == ("reconcile",)


def test_reconcile_unknown_use_case():
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        reconcile("missing")


def test_search_delegates_the_query_to_the_adapter(fake_adapter):
    """The typed query reaches the adapter unchanged and its result is returned."""
    query = SearchQuery(text="hello", limit=5)

    result = search("simple", query)

    assert fake_adapter.calls == [("search", query)]
    assert result == SearchResult(documents=(), total=0)


def test_search_requires_a_typed_query(fake_adapter):
    """A raw mapping is not a query, so nothing reaches the adapter."""
    with pytest.raises(ValueError, match="SearchQuery"):
        search("simple", {"text": "hello"})

    assert fake_adapter.calls == []
