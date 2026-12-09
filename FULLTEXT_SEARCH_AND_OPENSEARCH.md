# Full-text search: concepts, algorithms, and an OpenSearch example

This guide explains what full-text search does, how common search algorithms work, and how to try a small OpenSearch example. The example demonstrates indexing text that has already been extracted from files; it does **not** implement file extraction or a production CDS-RDM feature.

## 1. What is full-text search?

Full-text search finds documents based on words and phrases in their text, rather than requiring an exact match against a structured field. For a repository, that means a user could find a record because a phrase appears inside an uploaded paper—even if it is absent from the title, abstract, and other metadata.

For example, suppose a PDF contains:

> The silicon detector was calibrated using a pulsed laser source.

A metadata search can find the record by its title or description. A full-text search can also find it with a query such as `pulsed laser source`, after the PDF's text has been extracted and indexed.

There are two distinct operations:

1. **Extract text:** obtain searchable text from the file. PDFs with selectable text may be parsed; image-only scans generally need OCR. Encrypted, corrupt, unsupported, or very large files can fail or require limits.
2. **Index and search text:** store the extracted text in a search engine such as OpenSearch, which prepares it for efficient queries.

OpenSearch performs the second operation. It does not automatically inspect CDS-RDM's uploaded files unless an extraction workflow is deliberately configured.

## 2. How full-text matching works

A typical full-text pipeline has several stages. Exact behavior depends on the field mapping and analyzer selected for an index.

### 2.1 Analysis: turn text into searchable terms

An **analyzer** prepares text at both indexing time and query time. A typical analyzer may:

1. Split text into tokens (often word-like units).
2. Normalize tokens, often by lowercasing them.
3. Optionally remove common stop words, apply stemming, or use synonyms.

For instance, the sentence `The detectors were calibrated.` might be analyzed into terms similar to `detectors`, `were`, `calibrated`, depending on the configured analyzer. The standard analyzer commonly tokenizes text and lowercases it; stemming and stop-word handling are analyzer choices, not automatic guarantees for every OpenSearch field.

Applying compatible analysis to documents and queries helps a search for `CALIBRATED` match text containing `calibrated`. Overly aggressive normalization can also blur meaningful distinctions, so language, scientific terminology, identifiers, and acronyms should be tested on representative CDS content.

### 2.2 Inverted index: find terms without scanning every file

Search engines commonly use an **inverted index**. Instead of checking every document character by character for each query, the index records which documents contain each term, often with positions and other information.

A simplified example:

```text
calibrated  → file-1, file-4
laser       → file-1, file-2
silicon     → file-1, file-3
```

OpenSearch can use those postings to quickly find candidate documents. Positions can support phrase queries; term statistics can help estimate which matches are more informative.

### 2.3 Relevance ranking: sort the matches

A query may match many documents, so OpenSearch assigns a relevance score (available as `_score`) and typically returns higher-scoring matches first. With the standard OpenSearch/Lucene setup, the default text similarity is generally BM25 unless the field or index config changes it.

BM25 is a **term-based relevance model**. In intuitive terms, it rewards:

- Query terms that occur in a document (term frequency), with diminishing reward for repeating the same word many times.
- Terms that are rare across the collection (inverse document frequency). A rare technical term can be more informative than a common word.
- Reasonable document length. A match in a short file may be more significant than the same number of matching terms buried in a very long file; BM25 uses length normalization.

The score is calculated from term-level contributions and configured parameters (commonly named `k1` and `b`). It is a ranking signal, not a probability that a result is correct. Changing the corpus or mappings can change scores, so relevance should be evaluated with representative queries and known useful results.

## 3. Common query and ranking techniques

These techniques can be combined. They are not all separate search engines or replacements for the extraction step.

| Technique | What it does | Typical use |
|---|---|---|
| `match` | Analyzes query text and finds documents matching its terms; defaults and options determine how many terms must match. | General text search. |
| Boolean operators / `bool` query | Combines required matches (`must`), optional matches (`should`), exclusions (`must_not`), and structured filters (`filter`). | Require a topic while restricting results to a record type or publication state. |
| `match_phrase` | Looks for analyzed terms in the same order and near one another. | Exact-ish phrase intent such as `pulsed laser source`. |
| BM25 | Ranks text matches using term frequency, term rarity, and document-length normalization. | Default relevance ordering for ordinary text search. |
| Field boosts | Give matches in selected fields extra influence in ranking. | Prefer a title match over a match deep in extracted body text. |
| `multi_match` | Searches several text fields in one query, optionally with field boosts. | Search title and extracted content together. |
| Fuzzy matching | Allows a limited edit distance between terms to tolerate some typos. | User-entered text with occasional misspellings; use carefully because it can broaden and slow a query. |
| Highlighting | Returns fragments with matching terms marked, when supported by the indexed fields. | Show snippets explaining why a file/record matched. |
| Filters | Apply exact structured constraints without affecting relevance scoring in the same way as text clauses. | Limit to an indexable publication state or file/record type. Actual access authorization must still be enforced by the application. |

A useful initial CDS-RDM design would likely keep full-text opt-in (for example, via a checkbox or dedicated query mode), then combine it with metadata search deliberately. Otherwise a long body-text match could compete with a strong title match and surprise users.

## 4. OpenSearch example: search text extracted from files

The following commands use `curl` against the local development OpenSearch service from this repository. `docker-services.yml` exposes it on port 9200 and disables the security plugin for development. **Do not copy that security configuration into production.** Run this example only against a disposable local OpenSearch instance, and only if the demo index does not already exist.

The example uses the index name `cds-rdm-fulltext-demo` to resemble the repository's `cds-rdm-` index prefix. It creates a separate demo index and two documents, each representing extracted text for one file. These are sample strings—not actual CDS files.

### Step 1: create an index with mappings

```bash
curl -X PUT 'http://localhost:9200/cds-rdm-fulltext-demo' \
  -H 'Content-Type: application/json' \
  -d '{
    "mappings": {
      "properties": {
        "record_id": { "type": "keyword" },
        "file_id": { "type": "keyword" },
        "title": { "type": "text", "analyzer": "standard" },
        "content": { "type": "text", "analyzer": "standard" },
        "published": { "type": "boolean" }
      }
    }
  }'
```

`text` fields are analyzed for full-text matching. `keyword` fields are kept as exact values, which is useful for identifiers and filters. This deliberately simple mapping is for the demonstration; a production design would need to define supported analyzers, limits, lifecycle, aliases, and mappings with the actual InvenioRDM integration.

### Step 2: add two file-text documents

In a real pipeline, the extraction worker would create the `content` value. Here we enter the extracted text directly.

```bash
curl -X PUT 'http://localhost:9200/cds-rdm-fulltext-demo/_doc/file-001?refresh=wait_for' \
  -H 'Content-Type: application/json' \
  -d '{
    "record_id": "record-123",
    "file_id": "file-001",
    "title": "Detector calibration study",
    "content": "The silicon detector was calibrated using a pulsed laser source. The calibration reduced timing uncertainty.",
    "published": true
  }'

curl -X PUT 'http://localhost:9200/cds-rdm-fulltext-demo/_doc/file-002?refresh=wait_for' \
  -H 'Content-Type: application/json' \
  -d '{
    "record_id": "record-456",
    "file_id": "file-002",
    "title": "Muon tracking performance",
    "content": "This report studies track reconstruction efficiency in the muon detector under high background conditions.",
    "published": true
  }'
```

`refresh=wait_for` is convenient for a tiny interactive demo because it waits until the new document is searchable. A production ingestion flow should consider normal refresh and bulk-indexing behavior rather than forcing a refresh per file.

### Step 3: search all analyzed content

```bash
curl -X POST 'http://localhost:9200/cds-rdm-fulltext-demo/_search' \
  -H 'Content-Type: application/json' \
  -d '{
    "size": 10,
    "query": {
      "match": {
        "content": {
          "query": "silicon detector calibration",
          "operator": "or"
        }
      }
    },
    "_source": ["record_id", "file_id", "title"],
    "highlight": {
      "fields": {
        "content": {}
      }
    }
  }'
```

The `match` query analyzes the query words and searches the analyzed `content` field. With `operator: "or"`, a document can match if it contains one or more query terms; matching more useful/rare terms can affect its relevance score. The response includes hit documents, `_score` values, and—when OpenSearch can produce them—highlight fragments. `_source` limits the returned document fields; it does not affect which fields are searched.

### Step 4: require a phrase

```bash
curl -X POST 'http://localhost:9200/cds-rdm-fulltext-demo/_search' \
  -H 'Content-Type: application/json' \
  -d '{
    "query": {
      "match_phrase": {
        "content": "pulsed laser source"
      }
    },
    "_source": ["record_id", "file_id", "title"]
  }'
```

A `match_phrase` query analyzes the phrase and searches for its terms in order and near one another. This differs from a broad `match` query, which can find the terms in other positions.

### Step 5: search title and content, preferring title matches

```bash
curl -X POST 'http://localhost:9200/cds-rdm-fulltext-demo/_search' \
  -H 'Content-Type: application/json' \
  -d '{
    "query": {
      "multi_match": {
        "query": "detector calibration",
        "fields": ["title^3", "content"],
        "type": "best_fields"
      }
    },
    "_source": ["record_id", "file_id", "title"]
  }'
```

The `^3` is a boost: it asks OpenSearch to give a title-field match more weight than a comparable body-content match. Boosts are a starting tuning tool, not a guarantee about final ordering; evaluate them with known queries and relevant expected results.

### Optional: inspect how the analyzer tokenizes text

```bash
curl -X POST 'http://localhost:9200/cds-rdm-fulltext-demo/_analyze' \
  -H 'Content-Type: application/json' \
  -d '{
    "analyzer": "standard",
    "text": "The silicon detector was calibrated."
  }'
```

The response shows the tokens OpenSearch produced. Use this kind of check when choosing analyzers for scientific vocabulary, punctuation-heavy identifiers, multilingual text, and other CDS search needs.

## 5. What this example does not solve for CDS-RDM

The example is intentionally small. A real implementation also has to define:

- **File extraction:** which formats are supported, how errors and limits work, and whether OCR is included.
- **Index lifecycle:** reindex after file changes, remove content on deletion/unpublication, rebuild safely, and handle stale/failed extraction.
- **Search result behavior:** combine full-text hits with metadata results, deduplicate files belonging to the same record, paginate and rank consistently, and decide whether to show file-level snippets.
- **Authorization:** the `published` boolean in this demo is only an illustrative filter, **not a complete permission system**. Invenio must enforce real record and file access rules. A separate full-text index must not expose restricted or embargoed text, record IDs, hit counts, or snippets to unauthorized users; index-side flags alone should not replace the authoritative permission check.
- **Operations and scale:** size limits, worker/search capacity, index growth, backups, monitoring, and production security.

For CDS-RDM, the proposed starting point is to compare a separate full-text OpenSearch index with adding extracted text to the existing record index, using representative files and permission tests. Keep the database and file storage authoritative; treat OpenSearch as the searchable projection.

## References

- [`OPENSEARCH_GUIDE.md`](OPENSEARCH_GUIDE.md): OpenSearch's current role in CDS-RDM and its proposed role in the feature.
- [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md): alternatives, tradeoffs, and evaluation questions.
- [OpenSearch full-text queries](https://docs.opensearch.org/latest/query-dsl/full-text/).
- [OpenSearch text field type](https://docs.opensearch.org/latest/field-types/supported-field-types/text/).
- [OpenSearch analyzers](https://docs.opensearch.org/latest/analyzers/).
- [OpenSearch similarity settings](https://docs.opensearch.org/latest/search-plugins/keyword-search/).
