# OpenSearch in CDS-RDM and the full-text search proposal

This guide explains OpenSearch in practical terms: what it is, what this project currently uses it for, and how it could fit into the proposed full-text search feature. The full-text design below is a recommendation to evaluate, not functionality that is already implemented or an architecture decision approved by upstream.

## 1. What is OpenSearch?

OpenSearch is a search and analytics engine. It stores searchable copies of data as JSON documents, organizes those documents into **indexes**, and answers queries over them. It is designed for fast text search, filtering, sorting, aggregations, and relevance ranking.

A useful mental model is a very capable search catalog:

- The application sends it documents containing fields, such as a record's title, creators, date, and identifiers.
- OpenSearch analyzes text (for example, splitting it into terms) and builds data structures optimized to find matching documents quickly.
- The application sends a query; OpenSearch returns matching documents and scores or other search information.

It is **not** the CDS-RDM relational database, file store, or a file reader. It does not replace PostgreSQL, where application records are stored, or the configured storage that holds uploaded files. In this design, OpenSearch is best thought of as a search-optimized, derived index of information held by the application. If the index is lost, it should generally be possible to rebuild it from the source data and processing pipeline, although rebuilding may take time.

For example, a search document might contain:

```json
{
  "id": "record-123",
  "metadata": {
    "title": "A detector calibration study",
    "description": "Calibration results for the experiment"
  }
}
```

OpenSearch can make those text fields searchable and return the record identifier when someone searches for matching words. It does not itself decide what a user is allowed to see; the application and its permission rules must control which results are returned.

## 2. What does CDS-RDM use it for today?

CDS-RDM is an InvenioRDM application, and its normal record search is backed by OpenSearch. In simplified terms:

```text
record metadata in the application
              │
              ▼
      Invenio indexer
              │
              ▼
     OpenSearch record index
              │
              ▼
 search request → matching records
```

OpenSearch holds searchable record documents, not the authoritative record itself. Invenio's search configuration defines which fields are indexed and how queries are interpreted. For example, CDS's RDM search configuration maps user-facing terms such as `title`, `creator`, and `description` to fields in the indexed record document. CERN-specific fields are mapped too.

Evidence in this checkout:

- `pyproject.toml` installs the InvenioRDM OpenSearch integration (`opensearch2` extra).
- `docker-services.yml` starts OpenSearch 3.2.0 for local development and points the application at the `search:9200` service.
- `invenio.cfg` sets `SEARCH_INDEX_PREFIX = "cds-rdm-"` and extends the upstream RDM search configuration with CDS-specific query-field mappings.
- The same development file starts OpenSearch Dashboards, a web interface for inspecting/searching the development OpenSearch service.

The existing configuration and codebase search described in `FULLTEXT_SEARCH_EVALUATION.md` indicate that this is **metadata-oriented search**. I found no general CDS pipeline that extracts text from uploaded files and indexes it. Thus, OpenSearch can find a record because its indexed title or description matches a query; that does not mean it can search words that occur only inside the record's PDF or other uploaded file.

### OpenSearch is not file extraction

These are separate jobs:

1. **Extraction:** read a file and produce text (possibly using a parser such as Apache Tika; OCR is needed for image-only scans).
2. **Indexing/search:** send that extracted text to OpenSearch so it can be queried.

OpenSearch does not automatically read the files stored by CDS-RDM. It can be configured with an attachment-ingestion plugin for some extraction workflows, but that is an optional mechanism with deployment and resource tradeoffs—not something enabled by the current CDS development configuration.

## 3. How could OpenSearch fit the full-text solution?

The proposed baseline is to keep OpenSearch as the search engine and evaluate putting extracted file text in a **separate logical OpenSearch index**. “Separate index” does not necessarily mean a new OpenSearch cluster or a new search product. It can mean another index managed by the existing OpenSearch deployment, with its own mapping and lifecycle.

A possible flow is:

```text
published record and uploaded file
              │
              ▼
 asynchronous extraction worker
       (parse; OCR optional)
              │
              ▼
 normalized extracted text + file/record identifiers
              │
              ▼
 separate full-text index in OpenSearch
              │
              ▼
 content query → matching record IDs
              │
              ▼
 Invenio authorization and record-result handling
```

In practical terms:

1. When an eligible file is published or replaced, enqueue background work rather than making the user's publish request wait for parsing a potentially large document.
2. A worker retrieves the file, applies agreed type/size/time limits, and extracts text. OCR can be a separate, optional stage for scanned documents.
3. Store or otherwise manage extracted text according to an explicit retention and access policy. Index a document keyed to the record, file, and version so updates and deletions can be handled reliably.
4. Put the text in a dedicated full-text index in OpenSearch, separate from the normal metadata index. Keep useful identifiers and the minimum information needed to filter/query; do not index or retain original file bytes as search content.
5. Let a user explicitly include full-text in a search (for example, through a UI option or a dedicated query mode) so existing metadata search behavior and relevance do not silently change.
6. Resolve content matches to records through Invenio's normal service and permissions. A separate OpenSearch index does **not** automatically inherit Invenio's authorization. Do not reveal unauthorized records through results, total-hit counts, snippets, or other response details. Permission changes, embargoes, unpublication, file replacement, and deletion must update or suppress the content index promptly.

### Why consider a separate index?

Full text can be much larger than record metadata. Keeping it separate could limit its effect on ordinary metadata indexing, index migrations, and metadata-search tuning. It also lets the team use text-specific mappings and manage content rebuilds independently.

The tradeoff is additional integration work. The application must join full-text matches back to record results, deduplicate hits from multiple files, paginate and rank sensibly, and enforce permissions safely. Separate indexing is a reasonable starting hypothesis, not automatically the best choice for every corpus.

### What alternatives should be compared?

- **Add extracted text to the existing record index:** simplest result and permission path, but increases index size and can make record reindexing/migrations heavier. This is an important baseline to measure against the separate-index approach.
- **Use an OpenSearch attachment-ingestion plugin:** may offer a convenient Tika-based extraction experiment, but requires compatible plugin deployment and sends file content through the search tier. It does not provide OCR by itself, and parsing competes for search-cluster resources.
- **Use another search system:** PostgreSQL full-text search, Quickwit, or a service built around Tantivy are alternatives with different tradeoffs. Adding one would introduce another query/integration boundary; Tantivy itself is a library, not a ready-made distributed search server.

## 4. What OpenSearch should—and should not—own

**OpenSearch should own:**

- Search-optimized indexes and mappings for metadata and, if adopted, extracted text.
- Text matching, filtering, relevance scoring, and search-oriented result data.
- The query/index operations that Invenio's search integration uses.

**OpenSearch should not become:**

- The authoritative record or file store.
- A substitute for Invenio's record/file lifecycle or access-control decisions.
- The only place extracted text exists without a defined recovery/rebuild and retention policy.
- A synchronous parser for arbitrary large or untrusted files on the critical user-request path.

## 5. Bottom line

OpenSearch is already the search engine behind CDS-RDM's metadata search. For the full-text feature, the sensible initial direction is to reuse it rather than introduce a second search product: evaluate an asynchronous extraction stage and compare a separate full-text OpenSearch index with adding content to the existing record index. Keep the database and file storage authoritative, make content search opt-in initially unless requirements say otherwise, and treat authorization and index synchronization as essential correctness requirements. Confirm the choice with representative data, operational measurements, and upstream discussion before implementing it.

## References

- Local configuration: [`invenio.cfg`](invenio.cfg), [`docker-services.yml`](docker-services.yml), and [`pyproject.toml`](pyproject.toml).
- Related options and issue context: [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md).
- [OpenSearch documentation](https://docs.opensearch.org/latest/).
- [InvenioRDM search internals](https://inveniordm.docs.cern.ch/maintenance/internals/search/).
- [OpenSearch ingest-attachment plugin](https://docs.opensearch.org/latest/install-and-configure/additional-plugins/ingest-attachment-plugin/).
