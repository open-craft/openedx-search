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
      ids   = SearchAccess ids for the user     (most recently assigned first, capped)
      orgs  = orgs covered by the user's roles  (capped)
      scope = org IN [orgs] OR access_id IN [ids]

      may search the whole index -> mint with an empty scope
      has grants                 -> mint with the scope above
      neither                    -> no credential; CMS omits it

The two terms are alternatives: an org-wide role needs the org term, per-course
grants need the ids. Org names come from the roles the platform computes, both
legacy course and content library roles and authz grants.

An empty scope is reserved for global staff, a platform-wide ``course-v1:*`` grant
or an all-libraries ``lib:*`` grant: a rule naming an index with no filter
allows every document in it, and ``openedx-search`` cannot tell that case apart.
Minting checks that the scope's fields are filterable in the registered schema.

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

The frontend refreshes about hourly while the user is active, which makes expiry
failures less likely but not impossible. A refresh does not revoke the token it
replaces, so with today's seven-day lifetime reduced access stays usable in the
old scope for up to seven days.

The filter travels inside the token, so Studio includes up to 1000 org names and
up to 1000 access ids per index (``MAX_ORGS_IN_FILTER`` and
``MAX_ACCESS_IDS_IN_FILTER``). When a user has more ids than that, Studio keeps
the most recently assigned ones. Descending id only proxies recency: it does not
mean recently accessed courses or recently created content.

Open Questions
**************

* **Expiry.** Seven days ships today; the value has to balance the
  reduced-access window against refresh traffic.
* **Byte budget and overflow.** The budget, measured on both engines, and the
  overflow behaviour are unsettled. Truncation must be explicit, deterministic
  and logged, and must never widen the filter to the whole index; today's 1000
  has not been measured against that limit.
* **Frontend rollout.** How long the single-token response keeps working
  alongside the two-credential one, and which MFE release switches.
* **Real engines.** Filter size, token size and expired-key behaviour need
  checking against Meilisearch and Typesense, not estimation (ADR 0001
  Decision 10).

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
