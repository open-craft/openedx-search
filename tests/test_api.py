"""Tests for the consumer API contracts."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from django.test import override_settings

from openedx_search.adapters import (
    AdapterError,
    CredentialScope,
    FilterGroup,
    FilterTerm,
    SearchQuery,
    SearchResult,
    WriteReceipt,
    register_adapter,
)
from openedx_search.api import (
    DEFAULT_CREDENTIAL_LIFETIME,
    DocumentError,
    check_write,
    delete,
    mint_credential,
    search,
    upsert,
)
from openedx_search.config import BackendConfig
from openedx_search.registry import UseCaseNotRegistered, register_use_case
from tests.fakes import SIMPLE_REGISTRATION, FakeAdapter
from tests.fixtures import STUDIO_COURSE

FAKE_BACKENDS = {
    "default": {"engine": "fake", "url": "http://fake", "api_key": "secret"},
}

MOMENT = datetime(2026, 12, 31, 12, tzinfo=UTC)


@pytest.fixture(name="fake_adapter")
def _fake_adapter() -> Iterator[FakeAdapter]:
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


def test_mint_credential_delegates(fake_adapter: FakeAdapter) -> None:
    """The absolute expiry reaches the adapter and its credential is returned."""
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("id", ("doc-1",)),)),))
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
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("id", ("doc-1",)),)),))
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
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("id", ("doc-1",)),)),))

    credential = mint_credential("simple", scope, timedelta(hours=1))

    assert credential.expires_at == MOMENT + timedelta(hours=1)
    assert credential.expires_at.microsecond == 0


def test_mint_credential_default_lifetime(fake_adapter: FakeAdapter) -> None:
    """The lifetime defaults to a 30 minute window."""
    scope = CredentialScope(filters=(FilterGroup((FilterTerm("id", ("doc-1",)),)),))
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
        (CredentialScope(unrestricted=True), 3600, TypeError, "timedelta"),
    ],
)
def test_mint_credential_rejects_malformed_arguments(
    fake_adapter: FakeAdapter, scope, expires_in, error, message
) -> None:
    """Wrong types fail before the adapter is resolved."""
    with pytest.raises(error, match=message):
        mint_credential("simple", scope, expires_in)

    assert fake_adapter.calls == []


def test_mint_credential_rejects_a_nonpositive_lifetime(fake_adapter: FakeAdapter) -> None:
    """Invalid input fails before the adapter is resolved."""
    with pytest.raises(ValueError, match="must be positive"):
        mint_credential("simple", CredentialScope(unrestricted=True), timedelta(0))

    assert fake_adapter.calls == []


@pytest.mark.usefixtures("fake_adapter")
def test_mint_credential_unknown_use_case():
    """The registration must exist."""
    with pytest.raises(UseCaseNotRegistered):
        mint_credential("missing", CredentialScope(unrestricted=True), timedelta(hours=1))


@pytest.mark.parametrize(
    "term",
    [
        FilterTerm("title", ("Hello",)),
        FilterTerm("nope", ("x",)),
    ],
)
def test_mint_credential_rejects_a_field_the_schema_cannot_filter(fake_adapter: FakeAdapter, term: FilterTerm) -> None:
    """A declared-but-unfilterable or undeclared field fails before the adapter."""
    scope = CredentialScope(filters=(FilterGroup((term,)),))

    with pytest.raises(ValueError, match=f"filter field {term.field!r}"):
        mint_credential("simple", scope)

    assert fake_adapter.calls == []


def test_mint_credential_accepts_whole_index_access(fake_adapter: FakeAdapter) -> None:
    """An unrestricted scope reaches the adapter unchanged, with the default lifetime."""
    scope = CredentialScope(unrestricted=True)

    before = datetime.now(UTC).replace(microsecond=0)

    mint_credential("simple", scope)

    after = datetime.now(UTC)
    _, recorded_scope, expires_at = fake_adapter.calls[-1]
    assert recorded_scope == scope
    assert before + DEFAULT_CREDENTIAL_LIFETIME <= expires_at <= after + DEFAULT_CREDENTIAL_LIFETIME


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
