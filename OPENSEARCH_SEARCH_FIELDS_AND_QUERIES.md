# How search works today: fields, query types, and where the code does it

**Status:** explanatory note, 20 Nov 2026, describing the code as it is in this checkout. Companion to [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md), [`TIKA_WORKER_EXPLAINED.md`](TIKA_WORKER_EXPLAINED.md) and [`OPENSEARCH_INGEST_ATTACHMENT_OPTION.md`](OPENSEARCH_INGEST_ATTACHMENT_OPTION.md).

**Everything marked "verified" below was produced by running the actual app config against the dev cluster in this repo** — the DSL snippets are `svc._search(...).to_dict()` output, not hand-written approximations. The dev index holds 9 published records, so the hit counts are small; the *shapes* are what matter.

---

## 1. Short answer

A user typing into the search box does **not** produce a `match` query. It produces:

```json
{ "query_string": { "query": "higgs boson" } }
```

That is, the whole string is parsed by **Lucene query syntax** and sent as a single `query_string` query. `multi_match` appears only as a fallback, and everything else in the request — permissions, lifecycle state, facets — is `bool`/`term`/`terms` filtering around it.

| What the user does | Query type | Where it is built |
|---|---|---|
| Types words, `field:value`, `"phrase"`, `-exclude`, `*` wildcards | `query_string` | `QueryParser.parse` |
| Types something Luqum cannot parse | `multi_match` (fallback) over `index.query.default_field` | same method, `except` branch |
| Selects a facet value | `terms` inside `post_filter` + `terms` aggregation | `FacetsParam` |
| *(implicit)* | `bool` filter: permissions, `versions.is_latest`, `deletion_status` | permission policy + `AllVersionsParam`, `PublishedRecordsParam` |

**The search is metadata-only.** No file content, no extracted text, no full-text field exists in the record mapping — that is the gap issue #756 is about, and §8 explains why the current pipeline cannot express it.

---

## 2. The request path, end to end

```text
GET /api/records?q=higgs+boson&sort=newest&size=10&access_status=public
 │
 ├─ SearchRequestArgsSchema          q, sort, page, size typed; **unknown params → facets**
 ├─ RecordService.search             permission check, then _search()
 ├─ create_search                    index alias + permission filter + track_total_hits
 ├─ params_interpreters_cls          AllVersionsParam → QueryStrParam → PaginationParam
 │                                   → FacetsParam → sort/status/published/metrics
 └─ .to_dict() ──► OpenSearch ──► hits ──► result list/schema
```

Five code locations define the behaviour. They are short enough to read in full.

### 2.1 The query string is parsed into `query_string`

`invenio_records_resources/services/records/queryparser/query.py:115`:

```python
def parse(self, query_str):
    """Parse the query."""
    try:
        # We parse the Lucene query syntax in Python, so we know upfront
        # if the syntax is correct before executing it in the search engine
        tree = luqum_parser.parse(query_str)
        # Perform transformation on the abstract syntax tree (AST)
        if self.tree_transformer_cls is not None:
            transformer = self.tree_transformer_cls(
                mapping=self.mapping,
                allow_list=self.allow_list,
            )
            new_tree = transformer.visit(tree, context={"identity": self.identity})
            new_tree = auto_head_tail(new_tree)
            query_str = str(new_tree)
        return dsl.Q("query_string", query=query_str, **self.extra_params)
    except (ParseError, QuerystringValidationError):
        # Fallback to a multi-match query.
        if self.allow_list:
            # if there is an allow list it must overwrite a potential value
            # given by the query to include it in the fields
            kwargs = {**self.extra_params, "fields": self.fields}
            return dsl.Q("multi_match", query=query_str, **kwargs)

        # if there is no allow list we pass the parameters as default, without
        # modifying the fields, or nothing if it was not passed. This is to
        # avoid passing `fields=None`
        return dsl.Q("multi_match", query=query_str, **self.extra_params)
```

Three consequences that are easy to miss:

1. **The string is not tokenized by us.** `luqum` parses it as a Lucene expression, so `AND`, `OR`, `NOT`, `+`, `-`, `field:`, `"phrase"`, `( )`, ranges and wildcards all reach OpenSearch as syntax.
2. **Field aliases are rewritten before the query is sent.** That is what `SearchFieldTransformer` does over the AST: `title:"dark matter"` becomes `metadata.title:"dark matter"`. Negation survives: `-title:higgs` becomes `-metadata.title:higgs`.
3. **No `fields` and no `default_operator` are configured** in this app, so the unqualified terms are resolved by the *index setting* `index.query.default_field`, and bare terms are **OR**-ed (see §5.1 for the measurement).

### 2.2 The parser is attached to the search options in `invenio.cfg`

`invenio.cfg:642`:

```python
RDM_SEARCH = {
    **deepcopy(RDM_SEARCH),
    "query_parser_cls": QueryParser.factory(
        mapping={
            "accelerator": "custom_fields.cern\\:accelerators.title.en",
            "accelerator.id": "custom_fields.cern\\:accelerators.id",
            # …
            "identifier": "metadata.identifiers.identifier",
            "cdsrn": "metadata.identifiers.identifier",
            "report_number": "metadata.identifiers.identifier",
            "inspire": "metadata.related_identifiers.identifier",
            "doi": "pids.doi.identifier",
            "language": "metadata.languages.id",
            "title": "metadata.title",
            "publisher": "metadata.publisher",
            "description": "metadata.description",
            "publication_date": "metadata.publication_date",
            "creator": "metadata.creators.person_or_org.name",
            "creators": "metadata.creators.person_or_org.name",

        },
        tree_transformer_cls=SearchFieldTransformer,
    ),
}
```

This is the whole CDS-specific search vocabulary: user-friendly names on the left, real index fields on the right. Note what is *not* passed — no `fields=[...]`, no `default_operator`, no `allow_list`. The alias table is a rename map, **not** a security boundary; it does not restrict which fields can be queried.

The same file, `invenio.cfg:415`, fixes the index prefix:

```python
SEARCH_INDEX_PREFIX = "cds-rdm-"
```

so `RecordsSearch`'s `rdmrecords-records-record-v7.0.0` becomes `cds-rdm-rdmrecords-records-record-v7.0.0`, behind the alias `cds-rdm-rdmrecords`.

### 2.3 The service puts permissions in a filter, not in the query

`invenio_records_resources/services/records/service.py:144`:

```python
default_filter = permission_filter(permission)
if extra_filter is not None:
    default_filter = default_filter & extra_filter

search = search_opts.search_cls(
    using=current_search_client,
    default_filter=default_filter,
    index=record_cls.index.search_alias,
)
…
extras["track_total_hits"] = True
```

Because it is a **default filter**, it is AND-ed with whatever the parser produced, on the `bool.filter` side. A user cannot widen it with `q=` syntax — the query string is a `must` clause; the filter is a separate, non-scoring branch. Verified DSL for an anonymous request:

```json
"filter": [
  { "bool": { "should": [
      { "bool": { "should": [ … community scoping … ],
                  "must": [ { "match": { "access.record": "restricted" } } ],
                  "minimum_should_match": 1 } },
      { "match": { "access.record": "public" } }
  ] } },
  { "term": { "versions.is_latest": true } },
  { "term": { "deletion_status": "P" } }
]
```

(The community branch is empty for an anonymous, non-community-scoped search: two `terms: {parent.communities.ids: []}` clauses.)

### 2.4 Interpreters turn URL parameters into DSL

`invenio_records_resources/services/records/params/querystr.py:17`:

```python
def apply(self, identity, search, params):
    q_str = params.get("q")
    suggest_str = params.get("suggest")
    …
    query_str = q_str
    parser_cls = self.config.query_parser_cls
    if suggest_str:
        query_str = suggest_str
        parser_cls = self.config.suggest_parser_cls
        …
    if query_str:
        query = parser_cls(identity).parse(query_str)
        search = search.query(query)
    return search
```

The interpreter order in this app (verified at runtime):

```text
AllVersionsParam('versions.is_latest'), QueryStrParam, PaginationParam,
FacetsParam, VerifiedRecordsSortParam, StatusParam, PublishedRecordsParam, MetricsParam
```

Each one mutates the same search object, which is why the final DSL is a `bool` with `must` (the query string), `filter` (permissions, version, status) and `aggs`/`post_filter` (facets).

### 2.5 Any unknown URL parameter becomes a facet filter

`invenio_records_resources/resources/records/args.py:23`:

```python
@post_load(pass_original=True)
def facets(self, data, original_data=None, **kwargs):
    """Collect all unknown values into a facets key."""
    data["facets"] = {}
    for k in set(original_data.keys()) - set(data.keys()):
        data["facets"][k] = original_data.getlist(k)
    return data
```

So `?access_status=public` is not a typed parameter — it is an unknown key, collected under `facets`, and applied by `FacetsParam` only if a facet with that name exists. Verified:

```json
"post_filter": { "terms": { "access.status": ["public"] } }
```

Note `post_filter`, not `filter`: facet filtering happens **after** aggregations are computed, so the facet counts keep showing the other values. That is the standard faceted-search behaviour, and it means filter selections do not narrow the displayed counts.

### 2.6 The CDS-specific use of the same mechanism

`site/cds_rdm/views.py:99` builds a Lucene query string by hand to find records linked to a record, and hands it to the search UI/API as a filter:

```python
def get_linked_records_search_query(record):
    """Build search query for linked records.
    …
    """
    related_identifiers = record.data["metadata"].get("related_identifiers", [])
    cds_related_ids = [
        rel_id.get("identifier")
        for rel_id in related_identifiers
        if rel_id.get("scheme") == "cds" and rel_id.get("identifier")
    ]

    query_parts = []
    for cds_id in cds_related_ids:
        if legacy_cds_pattern.match(cds_id):
            query_parts.append(
                f'(id:"{cds_id}" OR '
                f'(metadata.identifiers.scheme:cds AND metadata.identifiers.identifier:"{cds_id}"))'
            )
        else:
            query_parts.append(f'id:"{cds_id}"')
    # … reverse lookups via related_identifiers …
    return " OR ".join(query_parts) if len(query_parts) > 1 else query_parts[0]
```

This is worth reading as evidence of how the `query_string` model is actually used in CDS code: string concatenation with quoted values, `AND`/`OR` precedence, and direct internal field names (`metadata.identifiers.scheme`) rather than the friendly aliases. The unit tests at `site/tests/test_views.py:23` re-declare the alias mapping, which is a hint that it is duplicated knowledge (the app config and the test both list it).

---

## 3. The index and its fields

Alias `cds-rdm-rdmrecords` → one physical index, 1 shard, `track_total_hits` on every request. Documents are record **versions** (each version is its own document), with the parent embedded as an object.

### 3.1 Control and lifecycle fields

| Field | Type | Purpose in search |
|---|---|---|
| `id` | `keyword` | Version UUID; also in `default_field` so pasting an id works |
| `uuid`, `version_id`, `created`, `updated` | keyword/long/date | Sorting, optimistic concurrency |
| `is_published` | `boolean` | Published vs draft status |
| `deletion_status` | `keyword` | `P` = published; filtered on every public search |
| `versions.is_latest`, `versions.index`, `versions.latest_id` | boolean/int/keyword | Latest-version filter, version navigation |
| `has_draft` | `boolean` | UI state |
| `stats.this_version.*`, `stats.all_versions.*` | integer/double | `mostviewed`, `mostdownloaded` sorts |

### 3.2 Access fields

| Field | Type | Notes |
|---|---|---|
| `access.record` | `keyword` | `public` / `restricted`; part of the permission filter |
| `access.files` | `keyword` | File visibility, independent of record visibility |
| `access.status` | `keyword` | Computed visibility state (observed in this cluster: `open`, `metadata-only`); source of the `access_status` facet |
| `access.embargo.active`, `.until`, `.reason` | boolean/date/text | |
| `parent.communities.ids`, `parent.communities.default` | `keyword` | Community scoping in the permission filter |

### 3.3 Metadata fields (the searchable surface)

| Field | Type | Analyzer |
|---|---|---|
| `metadata.title` | `text` + `.keyword` (ignore_above 256) + `.original` | `accent_analyzer` |
| `metadata.description` | `text` | `accent_analyzer` |
| `metadata.creators.person_or_org.name` / `.family_name` / `.given_name` | `text` | default |
| `metadata.contributors.person_or_org.*` | `text` | default |
| `metadata.publisher` | `text` + `.keyword` | |
| `metadata.publication_date` | `keyword` | exact string, not a date |
| `metadata.resource_type.id`, `.props.type`, `.props.subtype` | `keyword` | drives `resource_type` facet |
| `metadata.subjects.subject` | `text` + `.keyword` | |
| `metadata.identifiers.identifier` | `text` | full-text-ish match |
| `metadata.identifiers.scheme` | `keyword` | |
| `metadata.related_identifiers.identifier` | `keyword` | **exact only** — note the asymmetry with the line above |
| `metadata.languages.id` | `keyword` | |
| `metadata.funding.*` | mixed | award numbers are `text` + `keyword` |
| `metadata.rights.*`, `metadata.dates.*`, `metadata.locations.*` | mixed | `geo_point` / `geo_shape` for locations |
| `custom_fields.cern:accelerators.*`, `:experiments.*`, `:departments.*`, `:programmes.*`, `:projects`, `:studies`, `:committees.*` | `text` + `.keyword` | only reachable through the alias table (§2.2) |

### 3.4 File fields — metadata about files, not their contents

| Field | Type |
|---|---|
| `files.enabled` | `boolean` |
| `files.count`, `files.totalbytes` | integer/long |
| `files.types`, `files.mimetypes` | `keyword` (drives the `file_type` facet) |
| `files.entries.key`, `.mimetype`, `.size`, `.checksum`, `.access.hidden` | keyword/long/boolean |
| `media_files.*` | same shape, for previews |

There is **no** `fulltext`, `content`, `attachment` or `text` field anywhere in the mapping, and the mapping is `dynamic: strict`, so a document containing one would be rejected rather than silently accepted.

### 3.5 The analyzer

The index defines one custom analyzer, applied to title/description:

```json
"accent_analyzer": {
  "type": "custom",
  "tokenizer": "standard",
  "char_filter": ["strip_special_chars"],
  "filter": ["lowercase", "asciifolding"]
},
"strip_special_chars": { "type": "pattern_replace", "pattern": "[\\p{Punct}\\p{S}]", "replacement": "" }
```

Practically: punctuation is deleted *before* tokenization, accents are folded, everything is lowercased. Verified with `_analyze` on this index:

```text
"CERN-EP/2024-01 Müller"  →  ["cernep202401", "muller"]
```

Because the separator characters are removed rather than replaced with spaces, `CERN-EP/2024-01` becomes **one** token — so it matches only if typed as a whole, which is worth remembering for report numbers. Fields not listed above (e.g. `metadata.creators…name`) use the standard analyzer, so analysis is not uniform across fields — a detail that matters when comparing `title:` and `description:` matching.

### 3.6 What an unqualified word actually searches

`index.query.default_field` is configured on the index (not in app config), and it is the list that resolves bare terms and the `multi_match` fallback:

```text
id, metadata.title, metadata.title.original, metadata.contact,
metadata.contributors.affiliations.name, metadata.contributors.person_or_org.{name,family_name,given_name},
metadata.creators.affiliations.name, metadata.creators.person_or_org.{name,family_name,given_name},
metadata.description, metadata.formats, metadata.funding.award.identifiers.identifier,
metadata.funding.award.acronym.text, metadata.funding.award.number, metadata.funding.funder.name,
metadata.identifiers.identifier, metadata.locations.features.{place,description},
metadata.publication_date, metadata.publisher, metadata.subjects.subject, metadata.version,
metadata.dates.description, metadata.additional_descriptions.description,
metadata.references.reference, metadata.additional_titles.title
```

Note what is missing: **`custom_fields.*`**. A bare `LHC` does not search the accelerator field; only `accelerator:LHC` (via the alias) reaches it. That is a real user-facing behaviour difference between "typing a word" and "using a field".

---

## 4. Query types: what is used, and what is not

| Query type | Used today? | Where |
|---|---|---|
| `query_string` | **Yes — the main query** | `QueryParser.parse` |
| `multi_match` | Yes, fallback only | same, on `ParseError` / `QuerystringValidationError` |
| `bool` (`must`, `filter`, `should`, `minimum_should_match`) | Yes | service filter + permission policy |
| `term` | Yes | `versions.is_latest`, `deletion_status`, `access.*` |
| `terms` | Yes | community ids, facet `post_filter` |
| `match` | Yes (filters only) | `access.record: public/restricted` |
| `match_phrase` | **No** | — |
| `multi_match` with explicit `fields`/boosts | **No** (no `fields` configured) | — |
| `range` | Only via user syntax (`publication_date:[2020 TO 2024]`) | `query_string` grammar |
| `wildcard` / `prefix` | Only via user syntax (`Smith*`) | `query_string` grammar |
| `function_score`, `knn`, `neural`, `more_like_this` | **No** | — |
| `aggs` (`terms`) | Yes | 4 facets |
| `highlight` | **No** | no highlighter configured anywhere |
| `collapse`, `search_after`, `scroll` | No (REST pagination only) | — |

Read that table as the baseline for full-text: **there is no highlighting, no phrase query, and no relevance tuning beyond `_score`.** Any full-text design has to add those, not reuse them.

### 4.1 Sorting

| Name | DSL |
|---|---|
| `bestmatch` (default with a query) | `[{"_score": {"order": "desc"}}]` |
| `newest` | `[{"created": {"order": "desc"}}]` |
| `oldest` | `[{"created": {"order": "asc"}}]` |
| `mostviewed` | `[{"stats.all_versions.unique_views": {"order": "desc"}}]` |
| `mostdownloaded` | `[{"stats.all_versions.unique_downloads": {"order": "desc"}}]` |

With no `q`, the default flips to `newest` (`sort_default = bestmatch`, `sort_default_no_query = newest`). Pagination: `size` defaults to **25**, `from = (page - 1) * size`, `track_total_hits: true` so totals are exact.

---

## 5. Behaviour worth knowing (all measured)

### 5.1 Bare terms are OR-ed, not AND-ed

No `default_operator` is configured, so Lucene's default applies. Measured on the dev index (9 records, two matching `higgs`):

| Query | Hits |
|---|---|
| `higgs` | 2 |
| `higgs diphoton` | **2** (OR) |
| `higgs AND diphoton` | **1** |

Two records contain "higgs"; only one contains "diphoton". The first query returns both — that is OR semantics, and it is why `q=higgs diphoton` feels "loose" compared with what users expect from a search box.

### 5.2 Unknown fields fail silently

```text
q=unknown_field:higgs  →  0 hits, HTTP 200, no warning
```

`luqum` parses `unknown_field:higgs` fine, the transformer has no mapping for it, the allow list is empty, so it is sent as-is; OpenSearch's `query_string` treats the unmapped field as matching nothing. A typo therefore looks like "no results", not "bad query".

### 5.3 Unparsable input becomes `multi_match` over the default fields

| Input | DSL |
|---|---|
| `title:"unclosed` | `{"multi_match": {"query": "title:\"unclosed\""}}` |
| `higgs AND (` | `{"multi_match": {"query": "higgs AND ("}}` |

With no `fields` argument, `multi_match` uses `index.query.default_field` (§3.6). So a broken query does not 400 — it becomes a broad search that includes the broken syntax as terms. Worth knowing before writing tests that assume an error.

### 5.4 Aliases work exactly as the table says

| `q` | Sent to OpenSearch |
|---|---|
| `title:"dark matter"` | `metadata.title:"dark matter"` |
| `creators:Smith AND accelerator:LHC` | `metadata.creators.person_or_org.name:Smith AND custom_fields.cern\:accelerators.title.en:LHC` |
| `title:(higgs boson)` | `metadata.title:(higgs boson)` |
| `-title:higgs` | `-metadata.title:higgs` |
| `creator:Smith*` | `metadata.creators.person_or_org.name:Smith*` |

Note the escaped colon in `custom_fields.cern\:accelerators…` — a literal in the field name that must be escaped in Lucene syntax. Any code that builds query strings against custom fields has to remember it.

### 5.5 A real request, executed

```python
res = svc.search(anonymous_identity, params={"q": "higgs"})
# TOTAL: 2
#  - Search for dark matter produced in association with a Higgs boson
#  - Measurement of the Higgs boson mass in the diphoton decay channel
```

and the DSL that produced it (abridged):

```json
{
  "query": {
    "bool": {
      "must":   [ { "query_string": { "query": "higgs" } } ],
      "filter": [ { "bool": { "should": [ …access… ] } },
                  { "term": { "versions.is_latest": true } },
                  { "term": { "deletion_status": "P" } } ],
      "minimum_should_match": "0<1"
    }
  },
  "aggs": { "publication_date": …, "access_status": { "terms": { "field": "access.status" } },
            "file_type": { "terms": { "field": "files.types" } }, "resource_type": … },
  "sort": ["_score"],
  "size": 25,
  "track_total_hits": true
}
```

Facets configured in this app: `publication_date`, `access_status`, `file_type`, `resource_type`.

---

## 6. What this means when you change search

- **Adding a friendly field name** is a one-line change to `RDM_SEARCH["query_parser_cls"]` in `invenio.cfg` — no migration, no reindex. `site/tests/test_views.py` duplicates the mapping; keep both in sync or the tests will pass on a stale table.
- **Making a field searchable by bare words** is *not* an app-config change: it means editing `index.query.default_field` in the index template from `invenio-rdm-records` and reindexing.
- **Changing relevance** today means changing `query_string` parameters (`default_operator`, `boost`, `fuzziness`) or moving to explicit `multi_match` with `fields=[...^2]`. There is no relevance-tuning layer to hook into.
- **Adding filtering** should be a `filter` (cacheable, non-scoring) rather than part of `q`, both for correctness and for performance.
- **The permission filter is the only thing standing between a query and restricted records.** Anything new that queries OpenSearch directly — a second index, a client-side `search()` — does not inherit it. That is the whole subject of the Option B plan.

---

## 7. Where to look in the code

| Concern | File |
|---|---|
| Alias table, index prefix | `invenio.cfg:642`, `invenio.cfg:415` |
| Query-string → DSL, `multi_match` fallback | `.venv/…/invenio_records_resources/services/records/queryparser/query.py:115` |
| Alias rewriting over the AST | `.venv/…/queryparser/transformer.py` |
| `q` / `suggest` handling | `.venv/…/services/records/params/querystr.py:17` |
| Permission filter, `track_total_hits` | `.venv/…/services/records/service.py:144` |
| Facet filters from unknown URL args | `.venv/…/resources/records/args.py:23`, `.venv/…/params/facets.py` |
| CDS query-string construction | `site/cds_rdm/views.py:99` |
| Mapping/settings | live index `cds-rdm-rdmrecords-records-record-v7.0.0-*` (template comes from `invenio-rdm-records`) |

---

## 8. Why full-text cannot reuse this path

Three concrete reasons, each visible in the code above:

1. **`query_string` targets the record index.** A `content:` field in `q` would be rewritten by the transformer only if `RDM_SEARCH` mapped it, and the record index has no such field (`dynamic: strict`, §3.4). Mapping it there means putting extracted text into the metadata document — that is Option A, with its own size and reindex consequences.
2. **The parser is index-agnostic, but the search class is not.** `QueryStrParam` applies whatever the parser returns to *whichever* search object it was given, but the service always builds that object against `record_cls.index.search_alias`. A second index needs its own search class and its own adapter, not a new alias entry.
3. **There is no highlighter and no phrase path.** `match_phrase` is absent, `highlight` is absent, and the only relevance signal is BM25 `_score` over metadata. Snippets ("matched in `paper.pdf`") have to be built, which is why both option plans make highlighting a phase of their own.

The short version: today's search is a **single `query_string` over curated metadata fields, wrapped in a permission `bool` filter, with `terms` aggregations for facets**. Everything full-text needs — a second index, phrase matching, highlighting, and a second authorization pass — sits outside that path, which is exactly why the evaluation treats extraction and indexing as separate decisions.

## References

- Lucene query parser syntax (what `query_string` accepts) — <https://docs.opensearch.org/latest/query-dsl/full-text/query-string/>
- `multi_match` — <https://docs.opensearch.org/latest/query-dsl/full-text/multi-match/>
- `post_filter` and aggregations — <https://docs.opensearch.org/latest/aggregations/>
- Index time vs query time analyzers — <https://docs.opensearch.org/latest/analyzers/>
