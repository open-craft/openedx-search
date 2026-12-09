"""Tests for the adapter contract types."""

from datetime import UTC, datetime
from typing import cast

import pytest

from openedx_search.adapters import (
    CredentialScope,
    FilterGroup,
    FilterTerm,
    RebuildTarget,
    SearchCredential,
    SearchQuery,
    normalize_filter_expression,
)
from openedx_search.config import BackendConfig
from tests.fakes import FakeAdapter
from tests.fixtures import STUDIO_COURSE


def test_adapter_exposes_its_registration() -> None:
    """The base class stores the registration and exposes index and schema."""
    backend = BackendConfig(name="fake", engine="meilisearch", url="http://localhost:7700", api_key="key")
    adapter = FakeAdapter(STUDIO_COURSE, backend)

    assert adapter.index == STUDIO_COURSE.index
    assert adapter.schema is STUDIO_COURSE.schema


def test_credential_scope_needs_filters_or_whole_index_access() -> None:
    """A scope with neither is refused, so a missing filter cannot mean everything."""
    with pytest.raises(ValueError, match="needs filters"):
        CredentialScope()


def test_credential_scope_holds_tenant_filters() -> None:
    """The scope carries typed filter groups, not raw engine strings."""
    group = FilterGroup((FilterTerm("org", ("openedx",)),))
    scope = CredentialScope(filters=(group,))
    assert scope.filters == (group,)


def test_credential_scope_freezes_filters() -> None:
    """A list passed at construction is frozen into a tuple."""
    group = FilterGroup((FilterTerm("org", ("openedx",)),))
    scope = CredentialScope(filters=[group])
    assert scope.filters == (group,)


def test_tenant_filter_is_one_or_group() -> None:
    """Studio's filter is org OR access_id, not two ANDed terms."""
    expression = (
        FilterGroup((
            FilterTerm("org", ("openedx",)),
            FilterTerm("access_id", ("1",)),
        )),
    )
    scope = CredentialScope(filters=expression)

    assert len(scope.filters) == 1
    assert len(scope.filters[0].terms) == 2


def test_filter_groups_are_anded() -> None:
    """Separate groups narrow the result set."""
    expression = (
        FilterGroup((FilterTerm("org", ("openedx",)),)),
        FilterGroup((FilterTerm("type", ("course_block",)),)),
    )
    assert len(CredentialScope(filters=expression).filters) == 2


def test_filter_group_rejects_a_non_sequence() -> None:
    """A scalar is not a sequence of terms."""
    with pytest.raises(TypeError, match="must be a sequence"):
        FilterGroup(1)  # type: ignore[arg-type]


def test_filter_group_needs_a_term() -> None:
    """An empty group would render as an empty OR."""
    with pytest.raises(ValueError, match="at least one term"):
        FilterGroup(())


def test_filter_group_rejects_bare_terms() -> None:
    """A group holds FilterTerm values, not tuples or strings."""
    with pytest.raises(TypeError, match="FilterTerm"):
        FilterGroup(("org",))  # type: ignore[arg-type]


def test_filter_group_rejects_a_bare_string() -> None:
    """A string would be split into characters, one per term."""
    with pytest.raises(TypeError, match="not a string"):
        FilterGroup("org")  # type: ignore[arg-type]


def test_credential_scope_rejects_filters_with_whole_index_access() -> None:
    """An unrestricted scope cannot also narrow."""
    group = FilterGroup((FilterTerm("org", ("openedx",)),))

    with pytest.raises(ValueError, match="cannot be unrestricted"):
        CredentialScope(filters=(group,), unrestricted=True)


def test_credential_scope_rejects_a_truthy_non_boolean() -> None:
    """Only True authorizes the whole index."""
    with pytest.raises(ValueError, match="needs filters"):
        CredentialScope(unrestricted=cast(bool, 1))


def test_credential_scope_rejects_a_bare_string() -> None:
    """A string would become one filter group per character."""
    with pytest.raises(TypeError, match="not a string"):
        CredentialScope(filters="org")  # type: ignore[arg-type]


def test_credential_scope_requires_filter_groups() -> None:
    """The scope holds FilterGroup values, not terms or strings."""
    with pytest.raises(TypeError, match="FilterGroup"):
        CredentialScope(filters=("org",))  # type: ignore[arg-type]


def test_normalize_filter_expression_rejects_a_non_sequence() -> None:
    """An integer is not a sequence of groups."""
    with pytest.raises(TypeError, match="sequence of FilterGroup"):
        normalize_filter_expression(1)  # type: ignore[arg-type]


def test_rebuild_target_name_includes_a_generation() -> None:
    """Two rebuilds at the same version never share a target name."""
    first = RebuildTarget(index="studio_content", version=2, generation="20261104")
    second = RebuildTarget(index="studio_content", version=2, generation="20261105")

    assert first.name == "studio_content_v2_20261104"
    assert first.name != second.name


@pytest.mark.parametrize(
    ("index", "version", "generation", "error"),
    [
        ("studio content", 2, "20261104", ValueError),
        ("studio_content", 0, "20261104", ValueError),
        ("studio_content", True, "20261104", TypeError),
        ("studio_content", 2, "", ValueError),
        ("studio_content", 2, "2026-11-04T10:00", ValueError),
        (1, 2, "20261104", TypeError),
        ("studio_content", "2", "20261104", TypeError),
        ("studio_content", 2, 20261104, TypeError),
    ],
)
def test_rebuild_target_rejects_invalid_parts(index, version, generation, error) -> None:
    """A bad part would render an index name the engine rejects."""
    with pytest.raises(error):
        RebuildTarget(index=index, version=version, generation=generation)


def test_search_credential_carries_browser_fields() -> None:
    """The browser needs the public URL, the physical index and the key."""
    credential = SearchCredential(
        url="https://search.example.com",
        index_name="studio_content_v2",
        api_key="scoped-key",
    )

    assert credential.url == "https://search.example.com"
    assert credential.index_name == "studio_content_v2"
    assert credential.api_key == "scoped-key"


def test_search_credential_requires_every_field() -> None:
    """A credential without an index name cannot be used by the browser."""
    with pytest.raises(ValueError, match="index_name"):
        SearchCredential(url="https://search.example.com", index_name="", api_key="scoped-key")


@pytest.mark.parametrize("field", ["url", "index_name", "api_key"])
def test_search_credential_requires_strings(field) -> None:
    """A non-string field is a type error."""
    values = {"url": "https://search.example.com", "index_name": "index", "api_key": "key"}
    values[field] = 1
    with pytest.raises(TypeError, match=field):
        SearchCredential(**values)


def test_filter_term_rejects_a_bare_string() -> None:
    """A string would be split into characters, silently changing the filter."""
    with pytest.raises(TypeError, match="not a string"):
        FilterTerm("org", "openedx")


def test_filter_term_rejects_bytes() -> None:
    """Bytes would be split into integers, silently changing the filter."""
    with pytest.raises(TypeError, match="not a string"):
        FilterTerm("org", b"openedx")


def test_filter_term_rejects_a_mapping() -> None:
    """A mapping would be split into its keys."""
    with pytest.raises(TypeError, match="not a mapping"):
        FilterTerm("org", {"openedx": 1})


def test_filter_term_rejects_a_non_string_field() -> None:
    """The field must be a string before the pattern check."""
    with pytest.raises(TypeError, match="field must be a string"):
        FilterTerm(1, ("openedx",))  # type: ignore[arg-type]


def test_filter_term_rejects_an_invalid_field() -> None:
    """The field must be a dotted path the engines can address."""
    with pytest.raises(ValueError, match="invalid filter field"):
        FilterTerm("bad field", ("openedx",))


def test_filter_term_rejects_empty_values() -> None:
    """A term with no values cannot match anything."""
    with pytest.raises(ValueError, match="at least one value"):
        FilterTerm("org", ())


def test_filter_term_rejects_an_empty_string_value() -> None:
    """An empty string is not a filter value."""
    with pytest.raises(ValueError, match="must not be empty"):
        FilterTerm("org", ("",))


def test_filter_term_rejects_a_non_sequence() -> None:
    """A scalar is not a list of values."""
    with pytest.raises(TypeError, match="must be a sequence"):
        FilterTerm("org", 1)


def test_filter_term_keeps_a_value_sequence() -> None:
    """A tuple is the supported form."""
    assert FilterTerm("org", ("openedx",)).values == ("openedx",)


def test_filter_term_accepts_bool_and_float() -> None:
    """Boolean and numeric fields are filterable, and datetimes are floats."""
    term = FilterTerm("last_published", (1680674828.0, True))
    assert term.values == (1680674828.0, True)


def test_filter_term_keeps_an_aware_datetime() -> None:
    """Rendering converts a datetime to POSIX seconds, where the field type is known."""
    moment = datetime(2023, 4, 5, 6, 7, 8, tzinfo=UTC)
    term = FilterTerm("last_published", (moment,))
    assert term.values == (moment,)


def test_filter_term_rejects_a_naive_datetime() -> None:
    """A naive datetime would use the local timezone, which is ambiguous."""
    with pytest.raises(ValueError, match="timezone-aware"):
        FilterTerm("last_published", (datetime(2023, 4, 5, 6, 7, 8),))


def test_filter_term_rejects_none() -> None:
    """Documents carry no nulls, so a null filter value has no meaning."""
    with pytest.raises(TypeError, match="invalid filter value"):
        FilterTerm("last_published", (None,))


def test_search_query_defaults_to_the_first_page():
    """An empty query matches everything and asks for the first page."""
    query = SearchQuery()

    assert (query.text, query.filters, query.offset, query.limit) == ("", (), 0, 20)


def test_search_query_freezes_filters():
    """A list of groups passed at construction is frozen into a tuple."""
    group = FilterGroup((FilterTerm("id", ("doc-1",)),))

    query = SearchQuery(text="course", filters=[group], offset=10, limit=10)

    assert query.filters == (group,)
    assert (query.text, query.offset, query.limit) == ("course", 10, 10)


@pytest.mark.parametrize(
    ("kwargs", "error", "message"),
    [
        ({"text": None}, ValueError, "text must be a string"),
        ({"filters": "id = x"}, TypeError, "not a string"),
        ({"offset": -1}, ValueError, "non-negative integer"),
        ({"limit": 0}, ValueError, "positive integer"),
        ({"limit": True}, ValueError, "positive integer"),
    ],
)
def test_search_query_rejects_invalid_parts(kwargs, error, message):
    """The query is typed and bounded before any adapter sees it."""
    with pytest.raises(error, match=message):
        SearchQuery(**kwargs)
