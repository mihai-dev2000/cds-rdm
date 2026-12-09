# Option B implementation plan — separate full-text index in OpenSearch

**Status:** proposal for a prototype, not approved architecture. Companion to [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md), where Option B is defined as keeping the RDM metadata index unchanged and putting extracted file text in its own logical OpenSearch index, joined back to authorized records at query time. It is the recommended baseline to prototype there.

**Scope:** a CDS-RDM prototype for **published files**, with an explicit, opt-in content query. The goal is evidence for the upstream decision in [issue #756](https://github.com/CERNDocumentServer/cds-rdm/issues/756): query cost, index footprint, permission safety, snippet quality, and how much independence from the record index is actually worth. It is **not** a production commitment and not a second OpenSearch service.

**Hard constraint up front:** a separate index is *outside* the RDM record service's authorization path. Every design choice below exists to make sure a content hit can never disclose an inaccessible record or restricted text — including through totals, snippets, or record IDs. If that cannot be made robust, Option B should be rejected, not shipped with a warning.

**What already exists here:** `site/cds_rdm/api.py` overrides the record/parent classes; `site/cds_rdm/components.py` has `publish` components using `TaskOp`; `invenio.cfg` sets `SEARCH_INDEX_PREFIX = "cds-rdm-"` and builds `RDM_SEARCH` with a `QueryParser.factory(mapping=...)`; `site/cds_rdm/cli.py` defines the `cds_admin` group; `site/pyproject.toml` holds the entry points; `site/run-tests.sh` starts Postgres and OpenSearch for tests.

**What is shared with Option A:** the extraction pipeline, the persisted text table, limits, retries, and reconciliation. The two options differ only in **where the text is projected** — a record document (A) versus a file document (B). Building the shared layer once is what makes an A/B comparison meaningful.

---

## 1. Design in one page

```text
publish (service component, same transaction)
   └─ TaskOp → Celery task after commit
         └─ per eligible file: download → extract (Tika) → persist rdm_fulltext_file row
               └─ bulk index a FILE document into `cds-rdm-fulltext-files` (new logical index)
                     └─ no record reindex, no change to the metadata index

search request with content opt-in
   └─ 1. content index query (record_id only, no _source, no highlight)
         └─ collapse by record_id → ordered candidate record ids + scores
   └─ 2. reauthorize: current_rdm_records_service.read_many(identity, candidate_ids)
         └─ drop anything the user cannot read; keep content order
   └─ 3. fetch highlights/titles only for the authorized ids on the current page
         └─ render record results; report an authorized count, never the raw content total
```

Four decisions shape everything else:

1. **One document per file, not per record.** Option B's advantage is file-level attribution and snippets. A document keyed by `(record version uuid, file key)` gives that for free and keeps documents small. Record-level grouping happens at query time with `collapse`, not by pre-merging text.
2. **The content index is an internal projection, not a search API.** It is queried only by CDS code, with a dedicated client and no generic `RecordsSearch` exposed through REST. It is never registered as a record search class, so no existing endpoint can accidentally return its documents.
3. **Index only text that is public on both axes.** A document is written only if the record metadata is publicly readable **and** the file is publicly downloadable. This is deliberately stricter than Option A: in A, a hit lives inside the record document and inherits record-level filtering; in B, a hit's `record_id` is itself a disclosure, so a public file on a restricted record must not be indexed.
4. **Authorize before fetching text.** The first query returns IDs and scores only. IDs are reauthorized through the record service, and only then are highlight fragments and titles fetched for the authorized page. Reconciliation keeps the window small, but correctness does not depend on it having run.

---

## 2. Index layout

### 2.1 Names, aliases, templates

| Item | Value |
|---|---|
| Alias queried by the app | `fulltext-files` → prefixed by Invenio to `cds-rdm-fulltext-files` |
| Physical index v1 | `fulltext-files-v1.0.0` → `cds-rdm-fulltext-files-v1.0.0-<suffix>` |
| Template name | `fulltext-files-v1.0.0`, registered through a new `invenio_search.templates` entry point |
| Query class | `FulltextFilesSearch(RecordsSearch)` with `INDEX = "fulltext-files"` (the `PrefixedSearchMixin` in `invenio_search.api` applies `SEARCH_INDEX_PREFIX`, so do not hardcode the prefix) |
| Write path | `invenio_search.current_search_client` `bulk`/`delete`/`delete_by_query`; not `RecordIndexer` |

`RecordIndexer` is record-oriented (it runs the record dumper and the record index pipeline). File documents should use a small dedicated indexer class instead of bending `RecordIndexer` to accept a non-record payload.

Template registration (verify the exact entry-point wiring in Phase 0; `InvenioSearch` reads the group `invenio_search.templates` by default):

```toml
# site/pyproject.toml
[project.entry-points."invenio_search.templates"]
cds_rdm = "cds_rdm.fulltext.templates"
```

```text
site/cds_rdm/fulltext/templates/fulltext/files-v1.0.0.json   → index name `fulltext-files-v1.0.0`
```

If the repo's `invenio index init` flow does not pick this up cleanly, the fallback is an idempotent `cds-admin fulltext init-index` command that creates the physical index and alias explicitly from the same JSON. Either way the JSON is the single source of truth, and CI must create the index before tests that query it.

### 2.2 Document shape

```json
{
  "record_id": "0f1e...-uuid-of-this-record-version",
  "file_key": "paper.pdf",
  "checksum": "md5:...",
  "content": "<normalized extracted text, truncated per limits>",
  "char_count": 184320,
  "truncated": false,
  "extractor": "tika",
  "extractor_version": "3.2.3.0",
  "indexed_at": "2026-11-20T10:15:00Z"
}
```

Deliberately absent: title, creators, communities, permissions, grants, file size, download URL. Display metadata is read from the record service after authorization, so it can never be stale here, and the content index stays a text projection rather than a second record store.

`record_id` is the **version-specific** record UUID (not the parent PID): it is what `read_many` and the record index use as `id`. Different versions therefore get different documents, and a version's own files are the only text that can surface for it. If product requirements later say "latest version only", that is a query-time filter decided against record metadata, not a reason to key documents by parent.

`file_key` is the bucket key. If two files with different keys contain the same bytes, they are two documents; that is intentional, because a snippet should name the file the user can open.

### 2.3 Mapping

```json
{
  "index_patterns": ["__SEARCH_INDEX_PREFIX__fulltext-files-v1.0.0*"],
  "template": {
    "settings": {
      "index": {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "refresh_interval": "5s"
      }
    },
    "mappings": {
      "dynamic": "strict",
      "properties": {
        "record_id":  { "type": "keyword" },
        "file_key":   { "type": "keyword" },
        "checksum":   { "type": "keyword" },
        "content":    { "type": "text", "analyzer": "standard", "index_options": "offsets" },
        "char_count": { "type": "integer" },
        "truncated":  { "type": "boolean" },
        "extractor":  { "type": "keyword" },
        "extractor_version": { "type": "keyword" },
        "indexed_at": { "type": "date" }
      }
    },
    "aliases": { "__SEARCH_INDEX_PREFIX__fulltext-files": {} }
  }
}
```

Notes:

- `dynamic: strict` makes an accidental field a loud indexing error instead of silently expanding the mapping. This is a projection with a known shape.
- `index_options: offsets` supports highlighting; `term_vector` stays off (space).
- `standard` analyzer is language-neutral. CERN content is multilingual; a language-specific analyzer would quietly degrade non-English files. Analyzer changes require a new physical index and alias swap, which is cheap here — that is one of Option B's claims to measure.
- Shards/replicas above are **development** values for one node. Production sizing is a measurement output, not a guess embedded in the plan.
- The alias exists from creation, so switching `fulltext-files` to a reindexed v1.0.1 is atomic and needs no application deploy.

---

## 3. Shared extraction layer

Identical to the Option A plan, restated only where Option B depends on it:

- **Table `rdm_fulltext_file`** — one row per `(record_id, file_key)` with `checksum`, `status`, `content`, `char_count`, `truncated`, `extractor`, `extractor_version`, `error`, `attempts`, `extracted_at`, `indexed_at`, timestamps. Additive Alembic migration under `site/cds_rdm/alembic/`; no changes to existing tables.
- **Extractor** — Apache Tika server over HTTP (`requests`), allowlist by MIME type, size gate before download plus a hard read cap, timeout, whitespace/control-character normalization, per-file and per-record character caps, `extractor_version` recorded for selective re-extraction.
- **Task** — `@shared_task` idempotent per `(record_id, file_key, checksum)`, per-file commit, bounded retries for transient Tika/network errors, no retries for unsupported/encrypted/corrupt files. Reads through the record's file storage interface so backends stay pluggable.
- **Trigger** — `FulltextIndexingComponent(ServiceComponent)` registered in `RDM_RECORDS_SERVICE_COMPONENTS`, registering `TaskOp(extract_and_index_record_fulltext, record_id)`. `TaskOp.on_post_commit` guarantees the worker sees the committed record and files. No draft extraction.

**Where B diverges:** the task's final step is `FulltextIndexer.index_rows(record_id)` — a bulk write of file documents — instead of `current_rdm_records_service.indexer.index(record)`. Nothing in `TaskOp` or the extraction code changes, which is exactly the comparison the evaluation wants: same text, same corpus, different projection.

---

## 4. Indexing path

### 4.1 Indexer sketch

```python
# site/cds_rdm/fulltext/indexer.py (sketch)
class FulltextIndexer:
    INDEX = "fulltext-files"          # alias; build_alias_name applies the prefix

    def doc_id(self, record_id, file_key):
        return f"{record_id}:{file_key}"

    def document(self, row):
        return {
            "record_id": str(row.record_id),
            "file_key": row.file_key,
            "checksum": row.checksum,
            "content": row.content,
            "char_count": row.char_count,
            "truncated": row.truncated,
            "extractor": row.extractor,
            "extractor_version": row.extractor_version,
            "indexed_at": isoformat_utc(row.extracted_at),
        }

    def index_rows(self, rows):        # bulk, one document per file
        ...

    def delete_record(self, record_id):  # delete_by_query on record_id
        ...
```

Deterministic document IDs make re-indexing idempotent and make a file replacement an overwrite rather than a duplicate. `delete_by_query` on `record_id` covers a record whose file set shrank without the old keys being known to the caller.

### 4.2 Write rules

- **Bulk only.** No per-file `refresh=true`. Accept a short visibility delay (seconds) after publish; document it in the prototype's UX notes rather than hiding it.
- **Index only `status="indexed"` rows** for files that pass the public-both-axes gate. A row that later fails the gate is deleted from the index, not merely flagged.
- **Never index partial text as complete.** `truncated: true` is stored and surfaced in diagnostics; it does not change matching behaviour but tells measurement how much text was lost.
- **No content in logs.** Log lengths, statuses, durations, and file keys — not extracted text.
- **`indexed_at` is the commit marker.** It is written after the bulk response confirms success, for `status` reporting and orphan detection.

### 4.3 Staleness window

The content index can lag the record index. Two consequences, both explicit:

- A newly published file may not be findable by content for a few seconds. Acceptable and measurable.
- A record that just became restricted may still have content documents until reconciliation runs. This is the dangerous direction, and it is why the query path reauthorizes IDs (`read_many`) **before** fetching any text-bearing field. A stale document can waste a round trip; it cannot return text or a record the user may not see.

---

## 5. Query path and authorization

This section is the design. Everything else is plumbing.

### 5.1 Request shape

Content search is opt-in. The first milestone exposes it at the API/service level, not by changing default search behaviour:

- `q=...` — unchanged metadata search, exactly today's code path.
- A separate parameter or prefixed field — e.g. `content="pulsed laser source"` — routed to the content path. `content:` must **not** be added to the `RDM_SEARCH` query-parser mapping: that mapping targets the record index, and mapping a content field there would either error (no such field) or, worse, silently fall back to metadata. Parsing happens in a CDS-level adapter before the record parser is invoked.

### 5.2 Phase one — candidate record IDs

```json
POST cds-rdm-fulltext-files/_search
{
  "size": 200,
  "_source": false,
  "query": { "match_phrase": { "content": "pulsed laser source" } },
  "collapse": {
    "field": "record_id",
    "inner_hits": {
      "name": "best_file",
      "size": 1,
      "_source": ["file_key"]
    }
  },
  "sort": ["_score"]
}
```

- `collapse` returns one hit per `record_id`, so a ten-file record cannot dominate the candidate window. `inner_hits` identifies the best file for attribution.
- `_source: false`, and no `highlight` here or inside `inner_hits`: phase one is not allowed to return any extracted text.
- `size` is capped by `CDS_FULLTEXT_MAX_CANDIDATES` (default 200). This is a prototype limit, stated as a limit: deep result sets need query refinement, not silent truncation presented as a total.
- A phrase query is the default for content search (users expect an exact-ish phrase to mean a phrase); a broader `match` mode can be added behind the same adapter and measured.

### 5.3 Phase two — authorization

```python
candidates = content_hits()                    # ordered, deduplicated by record_id
ids = [c.record_id for c in candidates]
authorized = current_rdm_records_service.read_many(identity, ids, fields=[...])
```

`read_many(identity, ids)` builds an `id` terms query and runs through the record service's own search and permission filters, so anything the user cannot read is simply absent. Two rules apply to what follows:

1. **Do not trust phase one's count.** User-visible totals come from the authorized intersection, and if the candidate window was exhausted, the UI says results are approximate or asks the user to refine. The raw content-index `hits.total` is never returned by any endpoint.
2. **Preserve content order.** `read_many` does not guarantee the order of `ids`; reorder the authorized records by the content scores before paginating. Dropped IDs shrink the page — expected behaviour for the prototype, and a metric to watch (authorization drop rate), because a high drop rate means sparse pages and a worse experience for users with restricted visibility.

### 5.4 Phase three — snippets, only for the page

After the authorized page is chosen, fetch highlight fragments for just those IDs:

```json
POST cds-rdm-fulltext-files/_search
{
  "size": 20,
  "_source": ["record_id", "file_key"],
  "query": { "bool": { "filter": [ { "terms": { "record_id": [ ...authorized page ids... ] } } ] } },
  "highlight": { "fields": { "content": { "fragment_size": 160, "number_of_fragments": 2 } } }
}
```

The `terms` filter is applied to already-authorized IDs, so a highlight can only ever describe text from a record the user just read. Results carry `file_key`, giving honest file-level attribution ("matched in `paper.pdf`") — the capability Option A's flattened field cannot guarantee.

Snippets must be rendered as text, not HTML, with highlights applied by escaping the fragment and then inserting `<em>` around the returned offsets/terms. Do not inject OpenSearch fragments raw.

### 5.5 Result semantics

- One result per record. Ordering comes from the best file's content score; metadata comes from `read_many` in phase two; snippets come from phase three.
- Letter of the rule: **no content result may be returned for an ID that `read_many` did not authorize in this request.**
- Facets/aggregations over content results are out of scope for v1. If added later they must be computed over authorized IDs, never over the content index.
- Empty result when the feature flag is off, with a distinguishable "content search disabled" response rather than a silent empty list.

---

## 6. Lifecycle matrix

| Event | Behaviour | Mechanism |
|---|---|---|
| Draft created/updated | Nothing extracted or indexed | no hook |
| Draft file uploaded/replaced | Nothing yet | publish handles it |
| Record published | Extract eligible files → bulk index file documents | `FulltextIndexingComponent` + `TaskOp` |
| New version published | New `record_id`, new rows, new documents; previous version keeps its own docs | same publish hook |
| Files imported from previous version | Re-extract unless a matching checksum row exists for the new `record_id` | checksum comparison |
| File replaced in place (unlock/harvester) | Old document overwritten by deterministic doc ID; stale keys deleted | reconciliation compares checksums, then `delete_by_query` for removed keys |
| File becomes public after embargo | Extract → index | reconciliation compares effective access |
| File becomes restricted | Delete its document | reconciliation |
| Record becomes restricted | Delete all documents for `record_id` | reconciliation |
| Record deleted / unpublished | Delete documents by `record_id` | reconciliation purge; also covered by a periodic orphan sweep |
| Record index rebuilt | **No effect on the content index** | the two projections are independent |
| Content index rebuilt | Bulk re-index from `rdm_fulltext_file`; no re-extraction | CLI backfill |
| Extractor upgraded | Optional selective re-extraction by `extractor_version` | CLI, opt-in |
| Content index mapping change | New physical index + alias swap; no record rebuild | template version bump |
| OpenSearch outage during indexing | Rows stay `indexed` but `indexed_at` unset → retried | reconciliation/backfill over rows without `indexed_at` |

The reconciliation job is load-bearing here in a way it is not in Option A: in A a stale document is still filtered by record permissions, while in B a stale document is only neutralized by the query-time reauthorization and deletion. Both must exist; neither is optional.

---

## 7. API and UI

- **Service layer:** `FulltextSearchService` in `site/cds_rdm/fulltext/service.py`, taking `identity`, the content query, page, and size. It owns the three phases and returns a result object shaped like the RDM search result list (hits with a `files` match hint), so a view can render it without knowing about OpenSearch.
- **Prototype endpoint:** a CDS-owned route (for example `/api/fulltext/search` or an extension of the existing search view) that accepts the content query and returns records plus `matched_files`. Keep it CDS-local while upstream ownership is undecided; the evaluation explicitly notes the UI belongs in `invenio-app-rdm` eventually.
- **UI:** a "Search file contents" affordance that switches the query mode, off by default, shows `matched in <file>` with a snippet, and labels approximate totals as approximate. Do not fork the React search app for the prototype; a small CDS template/JS addition is enough to evaluate the experience.
- **Default search unchanged:** a regression test asserts a phrase that exists only in a file is *not* returned by a plain `q=` search, exactly as in Option A.

---

## 8. Configuration, tooling, and observability

```python
CDS_FULLTEXT_ENABLED = False            # no extraction, no indexing, no content query
CDS_FULLTEXT_TIKA_URL = "http://tika:9998"
CDS_FULLTEXT_TIKA_TIMEOUT = 120
CDS_FULLTEXT_MAX_FILE_BYTES = 50 * 10**6
CDS_FULLTEXT_MAX_CHARS_PER_FILE = 200_000
CDS_FULLTEXT_MAX_CHARS_PER_RECORD = 1_000_000
CDS_FULLTEXT_MIMETYPES = {...}
CDS_FULLTEXT_ANALYZER = "standard"
CDS_FULLTEXT_INDEX_ALIAS = "fulltext-files"
CDS_FULLTEXT_MAX_CANDIDATES = 200       # phase-one cap; UX limit, not a total
```

CLI (`cds_admin` group in `site/cds_rdm/cli.py`):

```bash
invenio cds-admin fulltext init-index                      # create template/index/alias if missing
invenio cds-admin fulltext extract --recid <recid>         # one record
invenio cds-admin fulltext extract --all --since 2026-01-01 # batched backfill
invenio cds-admin fulltext index --recid <recid>           # re-project persisted text only
invenio cds-admin fulltext status --recid <recid>          # rows + index presence
invenio cds-admin fulltext reconcile --limit 500           # checksums, access, deleted records, orphans
invenio cds-admin fulltext purge --recid <recid>           # delete documents (+ rows with --with-text)
```

Observability, beyond Option A's extraction metrics:

- Content index size, document count, and documents-without-`indexed_at` (failed projection).
- Orphan count: documents whose `record_id` no longer resolves to a published public record.
- Authorization drop rate — candidates removed by `read_many`, per query.
- Query latency split into phase one, `read_many`, phase three; plus p50/p95 for the whole request.
- Sparse-page rate (authorized results fewer than page size on a non-final page).
- Indexing lag between `extracted_at` and `indexed_at`.

**Operations checklist that is easy to forget:** the new index must be included in snapshot/restore policy and in any index-lifecycle or retention tooling that currently enumerates known indices. A second index is a second thing to back up, monitor, and delete.

---

## 9. Implementation phases

Estimates assume one developer familiar with this codebase; they are sequencing, not commitments.

### Phase 0 — confirm integration points (1 day, no feature code)

- Confirm effective per-file access/embargo fields on the `invenio-rdm-records` version actually in use. Note: `uv.lock` pins 36.0.0 while the current local virtualenv has 37.0.0 installed — settle which version the prototype targets before reading field names off either.
- Confirm `collapse` + `inner_hits` behaviour and cost on the deployed OpenSearch 3.2.0.
- Confirm the `invenio_search.templates` entry-point wiring and whether `invenio index init` creates the aliased index here; otherwise plan the `init-index` command.
- Confirm the search-page extension point for the UI toggle.

**Exit:** a short note with four answers and the chosen corpus.

### Phase 1 — shared extraction + storage (2–3 days)

Table, migration, extractor client, task, Tika dev service, publish component, `extract`/`status` CLI, unit tests for caps, allowlist, idempotency.

**Exit:** publishing a `.txt` record creates an `indexed` row; a restricted file creates `skipped_restricted` and stores no text.

### Phase 2 — content index (2 days)

Template JSON, `init-index`, `FulltextIndexer`, bulk projection from the task, deterministic IDs, `delete_by_query`, `index`/`purge` CLI, index template versioning documented.

**Exit:** `GET cds-rdm-fulltext-files/_search` returns one document per file; re-running projection does not duplicate; deleting a record removes its documents.

### Phase 3 — query service and permissions (2–3 days)

`FulltextSearchService` with the three phases, `read_many` authorization, ordering, candidate cap, approximate totals, snippet escaping, flag-off behaviour. Tests: phrase found by content mode; plain metadata query unaffected; restricted record's documents never indexed; a restricted record's stale documents never returned (simulate by restricting after indexing, before reconciliation).

**Exit:** the leak tests pass — including the deliberately stale case.

### Phase 4 — UI and prototype endpoint (1–2 days)

Opt-in toggle, "matched in `<file>`" with snippet, approximate-count labelling, error/empty states.

### Phase 5 — reconciliation, backfill, measurement (2 days)

`reconcile`, batched `--all`, orphan sweep, stuck-row watchdog; run the corpus and record the numbers in §10.

Total: roughly 9–13 working days for the prototype, excluding corpus preparation and review.

---

## 10. What must be measured

Same corpus and query set as the Option A prototype, so the comparison is honest.

| Metric | How | Why |
|---|---|---|
| Content index size | `_cat/indices`, `_stats` per 1,000 records | B's main claimed benefit |
| Metadata index growth | `_cat/indices` before/after | Must be ~zero; verifies isolation |
| Record reindex duration, with/without feature | Time a rebuild | Should be unchanged — the core claim |
| Content index rebuild duration | Re-project persisted text | Independence in practice |
| Query latency | p50/p95 for phases and total | Two/three requests and `read_many` cost real time |
| Candidate cap hit rate | Queries where phase one exhausted `MAX_CANDIDATES` | Measures the pagination compromise |
| Auth drop rate / sparse pages | Candidates removed by `read_many`; pages short of size | Measures UX cost of the two-step join |
| Snippet quality | Manual review of fragments per format | File-level attribution is B's differentiator |
| Lifecycle correctness | Replace/restrict/unpublish/delete scenarios | Stale docs are B's main risk |
| Extraction quality and failures | Per-format success, truncation, failure reasons | Shared with A, needed for both |
| Operational surface | Index template count, snapshot coverage, alert count | B's main ongoing cost |

Suggested decision rule: **keep Option B as the recommendation** if it holds metadata-index growth near zero, keeps record rebuild time unchanged, keeps p95 total latency acceptable for opt-in search, holds the auth drop rate low on the test corpus, and passes every lifecycle/leak test. If the join cost or pagination compromise proves unacceptable at CDS scale, Option A becomes the pragmatic default — and that is a legitimate outcome of the evaluation, not a failure of the prototype.

---

## 11. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Stale document leaks a now-restricted record or text | **Severe** | Public-both-axes gate at index time; query-time `read_many` before any text fetch; reconciliation; periodic orphan sweep; explicit stale-case tests |
| Restricted text indexed by mistake | **Severe** | Gate checked in the task from the record's current file system field; no "index now, filter later" fallback; `skipped_restricted` stores no text |
| Raw content totals exposed | High | Counts derive only from authorized intersection; phase one is `_source: false` with no highlight |
| Sparse pages after filtering | Medium | Ordered candidates, cap, approximate label; measure drop rate; later `search_after` |
| Two/three round trips per search | Medium | Measure; cache nothing sensitive; consider a single `msearch` only if measurement justifies it |
| Complexity drift into a second record store | Medium | `dynamic: strict`, minimal fields, no display metadata, no permissions data trusted |
| Orphaned documents after failures | Medium | `indexed_at` marker, reconciliation, orphan count alert |
| New index missed by backups/lifecycle tooling | Medium | Explicit ops checklist item in Phase 2 |
| Analyzer/mapping change requires reindex | Low | New physical index + alias swap; no record rebuild — the cheap path B is meant to provide |
| Duplicate implementation with Option A | Low–medium | Shared extraction layer; difference isolated to the projection step |

---

## 12. Rollout and rollback

1. Ship with `CDS_FULLTEXT_ENABLED = False`: table, task, indexer, and service exist, no behaviour change, no documents written.
2. Enable in local/staging only; backfill the measurement corpus, never production.
3. Rollback: flag `False` (stops extraction, indexing, and the content query), then delete the alias and physical indices and, if the option is rejected, drop the table with a follow-up migration. **No record-index rebuild is required** — a concrete advantage over Option A's rollback path, and worth stating in the upstream presentation.

---

## 13. How Option B differs from Option A

| Aspect | Option A | Option B |
|---|---|---|
| Projection | field on the record document via `SearchDumperExt` | separate file documents via a dedicated indexer |
| Record index | grows with text; rebuilds get heavier | unchanged |
| Result join | none; record permissions already apply | explicit two-step join with `read_many` |
| Index-time gate | public file (record may be restricted) | public record **and** public file |
| Snippets | which words matched, file attribution unreliable | file-level attribution per document |
| Pagination | native | candidate window + authorized page |
| Mapping/analyzer change | record index rebuild | new content index + alias swap |
| New failure mode | index bloat, slower migrations | stale documents, sparse pages, join latency |
| Shared code | extraction, storage, limits, reconciliation, config | same |

---

## 14. Open questions to settle before Phase 1

- Exact effective-access fields and embargo representation on the targeted `invenio-rdm-records` version, and whether a supported helper answers "is this record public and this file publicly downloadable".
- Whether snippet rendering needs page numbers at launch; if so, the document shape needs page anchors, which changes extraction output and truncation semantics.
- Whether content search must combine with metadata filters/facets in the same request (it complicates phase one and the count model substantially), or whether a dedicated content mode is acceptable for v1.
- Acceptable visibility lag after publish, and whether the UI must say anything about it.
- Retention and purge obligations for persisted text (`purge --with-text` semantics, request-driven deletion).
- Whether the prototype must cover harvester in-place file modification or whether reconciliation evidence suffices.
- Which search-result contract upstream would accept for a feature that is not a pure `RecordsSearch` — this is the main architectural question for `invenio-app-rdm`.

---

## Bottom line

Option B is implementable without touching the metadata index: the shared post-publish extraction writes `rdm_fulltext_file` rows, a small bulk indexer projects them into `cds-rdm-fulltext-files`, and a three-phase query (IDs → `read_many` authorization → page-only highlights) returns records with file-level snippets. Its value is isolation and attribution; its cost is a join, a candidate cap, and a genuinely dangerous staleness direction that must be handled by reauthorizing before fetching text. The prototype's job is to measure that trade honestly against Option A on the same corpus — not to prove the recommendation right.
