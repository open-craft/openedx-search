0004 Studio Search Credentials and Access Filters
#################################################

Status
******

**Proposed** (draft; not final)

This draft comes from work in progress on issues `#11`_ and `#12`_.

1. The problem
**************

Studio issues Meilisearch tokens directly today. The goal is to have
``openedx-search`` issue scoped credentials for different search engines, without
changing who can see what.

An author who staffs one course opens Studio search. They should find that
course's content and not discover private content in courses and content
libraries they have no access to. Because the browser queries the engine
directly, the CMS session does not limit those requests, and a key that can
write or search everything gives it more authority than needed.

2. What the credential is
*************************

An access id
    A small integer standing for one course or content library in the search
    index.

A scoped search credential
    The public engine URL, one index name and a key that searches only that
    index and returns only documents matching the filter it carries. It expires.

3. Proposed fix
***************

ADR 0002 moves issuance into ``mint_credential(use_case, scope, expires_in)`` in
``openedx-search``, so any engine adapter can serve it. Studio still decides
visibility: those permissions belong to the platform, not to ``openedx-search``.

Studio reuses the compact ``SearchAccess`` mapping, builds one scope per index,
and ``openedx-search`` mints an expiring, read-only credential for each, which
the engine applies.

::

    CMS            decides who may see what -> scope per index
    openedx-search mints per index          -> {public URL, index, scoped key}
    browser        searches the engine with that key
    engine         returns only matching documents

4. Specification
****************

4.1 Scope and indexing
======================

The mapping from a context key to a small integer stays in ``edx-platform`` with
``content/search`` (``SearchAccess``): a numeric id and a context key, nothing
else. The index stores that id next to each document's org short name as
``access_id``, so the write path creates the row before indexing, as it does
today.

::

    per index:
      ids   = SearchAccess ids for contexts the user can access  (most recently created first, capped)
      orgs  = orgs covered by the user's roles                    (capped)
      scope = org IN [orgs] OR access_id IN [ids]

      may search the whole index -> mint with CredentialScope(unrestricted=True)
      has grants                 -> mint with the scope above
      neither                    -> no credential; CMS omits it

The two terms are alternatives: an org-wide role needs the org term, per-course
grants need the ids. Org names come from the roles the platform computes, both
legacy course and content library roles and authz grants.

Studio uses ``CredentialScope(unrestricted=True)`` only after checking
whole-index permission: global staff access, an all-libraries ``lib:*`` grant, or
a platform-wide ``course-v1:*`` grant while the global course-authoring authz
flag is on. With the flag off, that grant is not unrestricted: it expands to the
override scopes instead, so it does not get an unrestricted scope.

Under the proposed change to ADR 0002, ``CredentialScope`` takes either a
non-empty filter expression or ``unrestricted=True``. It rejects both together
and rejects ``CredentialScope()`` so a missing filter cannot grant whole-index
access.

Deployed behaviour differs from what this ADR proposes. Today, when an index
has no grants, ``content/search`` still mints one Meilisearch token, with a
filter for that index that matches nothing (confirmed live). This ADR instead
omits that index's credential, including when the caps leave no grants, so the
browser has no way to query that index.

Studio declares ``org`` and ``access_id`` filterable. This ADR adds a
requirement to ADR 0002's ``mint_credential`` contract: reject any scope field
that the registered schema does not declare filterable. Studio supplies the
access filter when minting; the filter is bound into the credential and the
engine always applies it when the browser later submits its query. The
mint-time validation covers this access filter, not query filters the browser
sends.

4.2 Credential and boundaries
=============================

``mint_credential`` returns a ``SearchCredential``: public engine URL, physical
index name and scoped search key. The key is derived from the backend's
search-only parent key (``search_api_key``), which is not returned.

Studio asks for two credentials, one per index, and one CMS response carries
both. The browser can search the index it was given, cannot write or mint
another credential, and queries the engine directly rather than through the
CMS, per ADR 0001 Decision 7. Today, ``content/search`` builds both filters and
signs a single Meilisearch tenant token locally, without a call to the engine.

4.3 Lifetime and size
=====================

Studio shortens its current seven-day lifetime to two hours by passing it to
``mint_credential`` explicitly. The library default is unchanged at 30 minutes
(``DEFAULT_CREDENTIAL_LIFETIME`` in ADR 0002), so a consumer that omits
``expires_in`` still gets a short-lived key. The frontend refreshes about
hourly while the user is active. Refreshing does not revoke the old credential,
so it can stay valid for up to two hours after access is reduced.

The filter travels inside the token, so Studio includes up to 1000 org names and
up to 1000 access ids per index (``MAX_ORGS_IN_FILTER`` and
``MAX_ACCESS_IDS_IN_FILTER``). When a user has more ids than that, Studio keeps
the ids of the most recently created ``SearchAccess`` rows. Descending id only
proxies row creation order: it says nothing about when a grant was made or
revoked, and nothing about recently accessed courses or recently created
content.

Open Questions
**************

* **Byte budget and overflow.** The count caps above still apply. Measure filter
  and token sizes on Meilisearch and Typesense before setting a byte limit
  (ADR 0001 Decision 10). The current caps have not been checked against
  token or header limits. How to handle a scope over the byte limit remains
  open, including what to drop and whether to tell users their results are
  partial. Any truncation must be explicit, deterministic and logged, and must
  never broaden access.

Alternatives Considered
***********************

.. list-table::
   :header-rows: 1
   :widths: 20 12 68

   * - Option
     - Filter bytes
     - Problem
   * - Full context keys as filter values
     - ~8.4KB
     - Least code, largest filter, leaving little room under a token limit.
   * - ``SearchAccess`` ids (proposed)
     - ~2KB
     - One more table to maintain, and its row has to exist before a document is indexed.
   * - Catalog ``CourseRun`` ids for courses
     - ~2KB
     - Content libraries still need ``SearchAccess``: the catalog has no library model or permissions. A course with no catalog row disappears from search, and the prototype dropped one. The ids are a new namespace, so the index is reindexed and minting switches in the same migration, never mixed.

The filter bytes come from a synthetic run with 120 course grants and 120
library grants. They are not a token or header limit, and only show that full
keys leave little room for a user with many grants.

References
**********

.. _#11: https://github.com/openedx/openedx-search/issues/11
.. _#12: https://github.com/openedx/openedx-search/issues/12

* Issue ``openedx/openedx-search#11``, ADR for access ids or another way to
  grant restricted tenant tokens to end users -
  https://github.com/openedx/openedx-search/issues/11
* Issue ``openedx/openedx-search#12``, Python API to get a restricted tenant
  token - https://github.com/openedx/openedx-search/issues/12
* ADR 0001, "Purpose of This Repo" -
  ``docs/decisions/0001-purpose-of-this-repo.rst``
* ADR 0002, "Use-Case Schema Declarations and Adapter Contract" -
  ``docs/decisions/0002-schema-declarations-and-adapter-contract.rst``
* ``content/search`` ADR 0001, "Studio Content Search Powered by Meilisearch" -
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/docs/decisions/0001-meilisearch.rst
* ``content/search`` ADR 0002, "Separate Meilisearch Indexes for Course and
  Library Content" -
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/docs/decisions/0002-separate-course-and-library-indexes.rst
* ``content/search`` models, API and documents -
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/models.py,
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/api.py,
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/documents.py
* ``openedx_catalog.models.CourseRun`` (the alternative above) -
  https://github.com/openedx/openedx-core/blob/main/src/openedx_catalog/models/course_run.py
