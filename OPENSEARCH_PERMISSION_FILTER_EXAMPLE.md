# How a permission becomes an OpenSearch filter in today's search

**Status:** worked example, 25 Nov 2026, describing the code in this checkout.

This note follows one ordinary record-search request and shows exactly where the
user's permission policy becomes an OpenSearch filter. It is about the current
**metadata-only** record search, not a proposed full-text index.

The short version:

```text
q=pulsed laser                 →  query.bool.must      (what to match)
can_read policy for identity   →  query.bool.filter    (what may be returned)
```

The two are AND-ed by OpenSearch. The user's `q=` cannot widen the permission
filter, and the filter is applied before hits, totals and facets are calculated.

---

## 1. Where the filter is built

`RecordService.search()` first checks the separate `search` action, then builds
the search with the `read` action:

```python
# invenio_records_resources/services/records/service.py
def search(self, identity, params=None, search_preference=None, expand=False, **kwargs):
    self.require_permission(identity, "search", params=params, **kwargs)
    search = self._search("search", identity, params, search_preference, **kwargs)
    ...
```

`_search()` calls `search_request()`, which calls `create_search()`. The default
`permission_action` there is `"read"`:

```python
permission = self.permission_policy(
    action_name=permission_action, identity=identity
)

default_filter = permission_filter(permission)
if extra_filter is not None:
    default_filter = default_filter & extra_filter

search = search_opts.search_cls(
    using=current_search_client,
    default_filter=default_filter,
    index=record_cls.index.search_alias,
)
```

So there are two different policy actions in play:

| Action | Purpose | Typical result |
|---|---|---|
| `search` | May this identity use the search endpoint at all? | Almost always allowed (`AnyUser`) |
| `read` | Which records may this identity see? | The per-identity OpenSearch filter |

The `read` permission object exposes a list of `query_filters`. `permission_filter()`
ORs that list into one query:

```python
# invenio_records_permissions/api.py
def permission_filter(permission):
    query_filters = permission.query_filters if permission is not None else []
    query_filters = query_filters or [dsl.Q()]
    return reduce(lambda f1, f2: f1 | f2, query_filters)
```

That single query becomes `default_filter`. In `invenio-search`, a default filter
is placed on the `bool.filter` branch, which is non-scoring and cannot be
overridden by the user's query string.

This is **not** a per-record loop. The policy is compiled once for the request
identity, and OpenSearch decides which documents pass.

---

## 2. What `can_read` expands to today

The upstream RDM policy defines record read access as:

```python
# invenio_rdm_records/services/permissions.py
can_all = [AnyUser(), SystemProcess()]

can_read = [
    IfRestricted("record", then_=SameAs("can_view"), else_=SameAs("can_all")),
]
```

CDS extends that list:

```python
# site/cds_rdm/permissions.py
can_read = RDMRecordPermissionPolicy.can_read + [
    ArchiverRead(),
    CommitteeRefereeVersionGrant(),
    InspireHarvester(),
]
```

For an ordinary user with none of those special roles, the meaningful part is
`IfRestricted("record", ...)`. Its query filter is:

```python
q_restricted = Q("match", **{"access.record": "restricted"})
q_public     = Q("match", **{"access.record": "public"})
then_query   = <OR of every can_view generator>
else_query   = <OR of every can_all generator>

return (q_restricted & then_query) | (q_public & else_query)
```

`can_view` contains the identity-dependent ways to see a restricted record:

| Generator | Index clause it can contribute |
|---|---|
| `RecordOwners` | `terms parent.access.owned_by.user = [<user id>]` |
| `AccessGrant` | `terms parent.access.grant_tokens = [<tokens for my roles>]` |
| `SecretLinks` | `terms parent.access.links.id = [<links I presented>]` |
| `RecordCommunitiesAction` | `terms parent.communities.ids = [<communities where I have the role>]` |
| other reviewers/managers | usually no query clause for an ordinary user |

`can_all` contains `AnyUser`, whose filter is `match_all`. That is why the
public branch does not need a list of users.

In one line, for an ordinary authenticated user:

```text
(access.record = restricted AND
    (I own it OR a grant on the record covers my id/role OR I have a secret link
     OR I have a community role))
OR
(access.record = public)
```

The actual query is the same idea in OpenSearch DSL, with `bool.should` for the
ORs and `bool.must` for the ANDs.

---

## 3. Worked example

Assume this request:

```text
GET /api/records?q=pulsed+laser
Identity: authenticated user id 42
Roles: no archiver, no inspire-harvester, no committee referee
Community roles: none
Access: user 42 owns the restricted record rec-b
        no grants, no secret links
```

For this identity, the `read` policy contributes one usable `can_view` clause,
ownership:

```python
q_owner = Q("terms", **{"parent.access.owned_by.user": [42]})
q_public = Q("match", **{"access.record": "public"})
q_restricted = Q("match", **{"access.record": "restricted"})

permission = (q_restricted & q_owner) | (q_public & Q("match_all"))
```

`permission_filter()` serializes that to:

```json
{
  "bool": {
    "should": [
      {
        "bool": {
          "must": [
            { "match": { "access.record": "restricted" } },
            { "terms": { "parent.access.owned_by.user": [42] } }
          ]
        }
      },
      {
        "match": { "access.record": "public" }
      }
    ]
  }
}
```

Two details are worth noticing:

- The public branch is just `access.record: public`. The `match_all` from
  `AnyUser` is collapsed away because AND-ing it changes nothing.
- The owner clause is inside the same `must` as the restricted condition, so
  ownership cannot make a public record fail; the public branch is separate.

For readability, the JSON above omits the empty `parent.communities.ids: []`
clauses that the policy still emits. They match nothing and do not change the
result.

### Other routes into the restricted branch

Ownership is only one route. The same nested branch can also contain:

| Route | Clause | Note |
|---|---|---|
| Access grant | `terms parent.access.grant_tokens` | `AccessGrant` derives a token from the identity (user id, role or system role) and compares it with tokens stored on the record. It is not a credential the caller sends. |
| Secret link | `terms parent.access.links.id` | Link IDs presented by the caller and exposed as link needs on the identity. |
| Community role | `terms parent.communities.ids` | Communities where the identity holds the curator/view role. |

Only the clauses relevant to the current identity are emitted, and the exact
set is policy-dependent. All of them are data filters sent to OpenSearch, not
per-record Python checks.

Here is a complete, simplified OpenSearch request for the example (the
permission object is the generated DSL above; empty community terms and
unrelated facet/sort parameters are omitted):

```json
{
  "query": {
    "bool": {
      "must": [
        { "query_string": { "query": "pulsed laser" } }
      ],
      "filter": [
        {
          "bool": {
            "should": [
              {
                "bool": {
                  "must": [
                    { "match": { "access.record": "restricted" } },
                    { "terms": { "parent.access.owned_by.user": [42] } }
                  ]
                }
              },
              { "match": { "access.record": "public" } }
            ]
          }
        },
        { "term": { "versions.is_latest": true } },
        { "term": { "deletion_status": "P" } }
      ]
    }
  },
  "track_total_hits": true
}
```

The last two filters are lifecycle filters added by the search parameters, not
permissions. They are in the same `filter` array because they must also be
non-scoring and non-overridable.

### What the index documents decide

Suppose the index contains three published, latest-version records:

| Record | `access.record` | Owner | Result |
|---|---|---|---|
| `rec-a` | `public` | user 99 | **match** (public branch) |
| `rec-b` | `restricted` | **user 42** | **match** (owner clause) |
| `rec-c` | `restricted` | user 99 | **no match** |

`rec-a` and `rec-b` pass the filter and can appear in the page and the total.
`rec-c` is excluded before the response is assembled, even if its metadata
contains the phrase `pulsed laser`.

If the same user later loses ownership of `rec-b`, the next request compiles a
different filter. No special permission reindex is needed: the ownership change
is written to the record document by normal indexing, and the access decision
uses the identity presented on the request plus those stored fields.

---

## 4. The anonymous baseline

For an anonymous request, the identity has no user id, grant tokens, secret
links or community roles. The identity-dependent branches disappear or reduce
to clauses that match nothing, leaving:

```text
access.record = public
```

The full anonymous DSL is more verbose because the policy still emits the empty
community clauses and the restricted branch. A verified capture is in
[`OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md`](OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md)
§2.3; its effective meaning is public records only.

This is also why the permission filter is a **filter**, not a scoring clause:
being allowed to see a record should not make it rank higher.

---

## 5. What this example does and does not cover

Covered by today's filter:

- record-level public/restricted state (`access.record`);
- ownership, access grants, secret links and community roles;
- the separate `search` endpoint gate;
- latest-version and published/deletion-state filters.

**Not** covered by this record-search filter:

- file-level visibility (`access.files`);
- whether a particular file inside a public record is restricted;
- full-text content, because no file text is indexed in the record document today.

File access is enforced by the file endpoints and their own `can_read_files` /
`can_get_content_files` checks. A record appearing in search does not imply that
every file on it is downloadable.

That distinction is the reason a separate content index is a permission problem:
an OpenSearch query sent directly to that index does not inherit the
`permission_filter(permission)` shown above. Any new index has to reproduce the
authorization decision in the application, for both the record and the exact
matched file.

### Why the user's query cannot bypass it

`q=` is parsed into `query.bool.must`. The permission filter is attached to
`query.bool.filter`. OpenSearch requires both branches to match. Adding
`OR`, `NOT`, wildcards or a `field:` expression to `q` only changes the `must`
branch; it cannot remove a `filter` clause.

The filter is also applied before pagination, total-hit counting and
aggregations, so a restricted record cannot influence the visible total or a
facet count in a normal record search.

---

## 6. Code and verification references

| What | Where |
|---|---|
| Request gate and `read` search | `.venv/.../invenio_records_resources/services/records/service.py:244` |
| `permission_filter()` attachment | `.venv/.../invenio_records_resources/services/records/service.py:144` |
| Filter list OR-ed into one query | `.venv/.../invenio_records_permissions/api.py:12` |
| Policy query filters | `.venv/.../invenio_records_permissions/policies/base.py:129` |
| RDM `can_read` / `can_all` | `.venv/.../invenio_rdm_records/services/permissions.py:96-117` |
| CDS policy extensions | [`site/cds_rdm/permissions.py`](site/cds_rdm/permissions.py) |
| `IfRestricted` filter construction | `.venv/.../invenio_rdm_records/services/generators.py:33-76` |
| Owner / grant / link filters | `.venv/.../invenio_rdm_records/services/generators.py:176-266` |
| Verified anonymous DSL | [`OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md`](OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md) §2.3 |

The JSON in §3 was produced by serializing the clauses shown above with
`invenio_search.engine.dsl`; the empty community clauses are omitted there for
readability. It is the shape those generator clauses produce, not a hand-written
approximation.
