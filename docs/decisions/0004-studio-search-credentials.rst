0004 Scoped Studio Search Credentials and Access IDs
####################################################

Status
******

**Proposed**

Context
*******

Studio uses compact access IDs to keep permission filters small enough to fit
inside search credentials. Each course or content library a user can access is
represented by a small integer, so a filter that names many grants stays much
smaller than one carrying full context keys (which are strings like
"course-v1:org+course+run"). Full context keys produce a filter of about 8.4KB
for a user with 120 course grants and 120 library grants, against about 2KB for
access IDs. The filter is embedded in the auth token, so its size matters (see
Alternatives Considered).

Studio content search (``content/search`` in ``edx-platform``) uses Meilisearch
today. The browser queries the engine directly, so the CMS session does not
limit those requests. The key must be read-only and limited to the content the
user may see. An author who is staff on one course opens Studio search. They
should find that course's content and not discover private content in courses
and content libraries they have no access to.

The mapping from a context key to a small integer lives with ``content/search``
in ``edx-platform`` (``SearchAccess``): a numeric id and a context key, nothing
else. The index stores that id next to each document's org short name as
``access_id``, so the write path creates the row before indexing. Studio
translates a user's permissions into a filter per index. For each index, Studio
collects the ``SearchAccess`` ids for contexts the user can access (most
recently created first, capped) and the orgs covered by the user's roles
(capped); a document matches when either term matches:

::

    User permissions:
      permitted org: edX
      granted access ID: 42

    Filter for one index:
      org IN ["edX"] OR access_id IN [42]

    Indexed documents                         Result
    -----------------                         ------
    org="edX", access_id=7   ------------>    visible (org matches)
    org="MIT", access_id=42  ------------>    visible (access ID matches)
    org="MIT", access_id=7   ------------>    hidden (neither)

An org-wide role needs the org term; per-course grants need the ids. Org names
come from the roles the platform computes: legacy course roles, content library
roles and authz grants.

Global staff can search all courses and libraries. A user with ``view_library``
on ``lib:*`` can search every library, but this permission grants no access to
courses.

For courses, the effect of ``view_course`` on ``course-v1:*`` depends on the
course-authoring flag (``AUTHZ_COURSE_AUTHORING_FLAG``). When the flag is on
globally, the user can search every course. When it is off globally, this grant
covers only courses where the flag is explicitly enabled for the course or its
organization.

Today, Studio generates a single Meilisearch tenant token containing two search
rules: one for courses and one for content libraries. Studio signs the token
locally, without contacting Meilisearch.

Each rule reflects the user's permissions for that index. If the user can search
the entire index, Studio omits the filter. If the user has no access to that
index, Studio sets the filter to ``org IN [] OR access_id IN []``. Neither list
contains any values, so the search returns no results.

Decisions and Consequences
**************************

Studio will request a separate credential from ``openedx-search`` for each index
the user can search, instead of generating a single Meilisearch token for both
indexes. Studio keeps deciding who can see what; the library only issues the
scoped credential. Issuance goes through ADR 0002's
``mint_credential(use_case, scope, expires_in)``, so any engine adapter can
serve the request without owning permission logic. Studio builds one
``CredentialScope`` per index from the access IDs and org roles in Context.

Scoped credentials per index
============================

``CredentialScope`` takes either a non-empty filter expression or
``unrestricted=True``. It rejects a scope that carries both and rejects
``CredentialScope()``, so a missing filter cannot grant whole-index access.
Studio passes ``CredentialScope(unrestricted=True)`` only for the whole-index
cases in Context; every other scope carries the org and access ID filters.

Studio declares ``org`` and ``access_id`` filterable. The
``mint_credential`` contract rejects any scope field that the registered schema
does not declare filterable. Studio supplies the access filter when minting;
the filter is bound into the credential, and the engine always applies it when
the browser later submits its query. Mint-time validation covers this access
filter, not query filters the browser sends.

How credentials are issued
==========================

::

    Studio
      |
      |  mint_credential(use_case, scope, expires_in)
      v
    openedx-search
      |  expires_at = now + expires_in
      |
      |  mint_credential(scope, expires_at)
      v
    Engine adapter
      |  signs scoped key with search-only parent key
      v
    SearchCredential

``expires_at`` is an absolute UTC timestamp, and ``openedx-search`` verifies
that the credential keeps the expiry it passed to the adapter. The search-only
parent key stays in the backend and is not part of the credential. Lifetime
defaults and timestamp precision are specified in ADR 0002.

What the browser receives
=========================

::

    One CMS response
    |
    +-- Course credential
    |     url         public engine URL
    |     index_name  index the key may search
    |     api_key     read-only scoped key with the filter bound in
    |     engine      backend engine name, for choosing a client
    |     expires_at  absolute UTC expiry, for refreshing the key
    |
    +-- Library credential
          url         public engine URL
          index_name  index the key may search
          api_key     read-only scoped key with the filter bound in
          engine      backend engine name, for choosing a client
          expires_at  absolute UTC expiry, for refreshing the key

``mint_credential`` returns the shared ``SearchCredential`` from
``openedx-search``, not a Studio-specific type. One CMS response carries a
credential for each accessible index; an index with no grants is omitted. The
browser picks its client from ``engine`` and refreshes the key with
``expires_at``. Credentials allow read-only direct engine queries only: the
browser cannot write or mint another credential, per ADR 0001 Decision 7.

Indexes with no grants
======================

This differs from deployed behaviour. This ADR omits the credential for an index
with no grants, including when the caps leave no grants, instead of the
match-nothing token described above. The browser then has no way to query that
index, and a user with access to no index receives no credential for it.

Credential lifetime and size
============================

Studio shortens its current seven-day lifetime to two hours by passing that
``expires_in`` to ``mint_credential`` explicitly. The library default remains
30 minutes (ADR 0002), so a consumer that omits ``expires_in`` still gets a
short-lived key. The frontend refreshes about hourly using the returned
``expires_at``. Refreshing does not revoke the old credential, so it can stay
valid for up to two hours after access is reduced.

Studio includes up to 1000 org names and up to 1000 access ids per index
(``MAX_ORGS_IN_FILTER`` and ``MAX_ACCESS_IDS_IN_FILTER``). When a user has more
ids than that, Studio keeps the ids of the most recently created
``SearchAccess`` rows. Descending id only
proxies row creation order: it says nothing about when a grant was made or
revoked, and nothing about recently accessed courses or recently created
content. The caps bound credential size; the row-order rule makes truncation
deterministic but does not track grant activity.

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
     - Using full keys takes the least code, but the filter alone can use up most of the space available in the token.
   * - ``SearchAccess`` ids
     - ~2KB
     - Studio has to maintain an extra table and create a row for each course or library before indexing its content.
   * - Catalog ``CourseRun`` ids for courses
     - ~2KB
     - - The catalog has no model for content libraries and doesn't track library permissions, so Studio still needs ``SearchAccess`` for libraries.
       - Courses missing from the catalog won't appear in search results. This happened to one course in the prototype.
       - A ``CourseRun`` ID and a ``SearchAccess`` ID can refer to different courses even if the numbers match. Studio would have to reindex the content and switch to the new IDs in search credentials in the same migration.

These figures come from a synthetic run with 120 course grants and 120 library
grants. They are not a token or header limit; they only show that full keys
leave little room for a user with many grants.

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
