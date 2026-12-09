# How INSPIRE-HEP actually implements full-text search

An investigation into the `ft` / `fulltext` operator, based on INSPIRE's open-source code (`github.com/inspirehep/inspirehep` and `github.com/inspirehep/inspire-query-parser`), their public blog post of August 2022, and the OpenSearch documentation. Every claim below is tied to a file or a documented behaviour; §15 lists what the code cannot tell us and therefore what to ask INSPIRE directly.

**Written for:** the CDS-RDM full-text evaluation ([`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md)), where the open question was whether a second content index is needed and how the indexing pipeline should work.

---

## 0. The headline finding

**INSPIRE does not run a separate full-text index, and there is no join anywhere in their search path.** The extracted text lives *inside the ordinary literature record document*, in `records-hep`, at `documents[].attachment.content`. Extraction happens at **index time** by an OpenSearch **ingest pipeline** using the `ingest-attachment` plugin (Apache Tika), fed with the base64-encoded PDF that the indexer pulls from S3.

That single decision cascades into every other answer: no cross-index join, no second authorization model, no id reconciliation, one query per search, scores that are directly comparable, and a much larger index. It is, in the vocabulary of our own evaluation, **Option A/H realised in ~60 lines of pipeline config plus two serializer methods** — and it comes with a precondition that CDS does not satisfy (see §13).

| Question | INSPIRE's answer |
|---|---|
| Separate full-text index? | **No** — same `records-hep` index, same document |
| Extraction tool | OpenSearch `attachment` processor → Apache Tika |
| When extracted | **At index time**, per record, via ingest pipeline `file_content` |
| PDF source | S3, fetched by the indexer at serialisation time, base64-encoded into the document |
| OCR | **None.** Scanned PDFs are *detected and excluded* |
| Text limit | `indexed_chars: -1` — no truncation |
| Reprocessing | Only by reindexing (`inspirehep index reindex`); no cached text |
| Relevance | `match` with `operator: and` on one field; phrase via `match_phrase`; no boost vs. metadata |
| Access | Inherited from the record: `_collections` terms filter, applied by the app |
| Index size | Large: text is stored three ways (source, stored field, term vectors) |

---

## 1. Where the full text lives

The record document in `records-hep` gains a `documents` array that looks like this after ingestion:

```json
{
  "control_number": 1234567,
  "titles": [{ "title": "…" }],
  "_collections": ["Literature"],
  "documents": [
    {
      "key": "abc123…",
      "filename": "paper.pdf",
      "url": "https://…/abc123….pdf",
      "source": "arxiv",
      "fulltext": true,
      "attachment": {
        "content": "Abstract We study … (the entire extracted text)"
      }
    }
  ]
}
```

Two consequences worth internalising before the details:

1. **`ft` is a field query, not a second search.** No candidate-id round trip, no post-filtering, no ranking merge between two indexes — the same BM25 pass covers title, abstract and body, because they are the same Lucene document.
2. **Authorization is free and can't drift.** The document that carries the text is the document the record-level permission filter already admits or rejects. There is no separate index to keep in sync and no second authorization decision to get wrong.

The cost is that the extracted text becomes part of a record document — which is exactly where the index-size and leakage questions in §10 and §13 come from.

---

## 2. End-to-end lifecycle

```text
 ① SUBMISSION / HARVEST
    workflow creates literature record
    └─ LiteratureRecord.add_file(url=…, key=…)
         ├─ download (or S3 copy)
         ├─ mimetype = magic.from_buffer(...)          # real content sniffing
         ├─ reject if in FILES_RESTRICTED_MIMETYPES
         ├─ new_key = hash_data(data)                  # content-addressed
         ├─ upload to S3
         └─ if PDF and not is_document_scanned(data):  # ← scanned detection
                documents[].fulltext = true
            else:
                documents[].fulltext = false

 ② INDEXING  (any of: record edit, celery task, `index reindex`)
    InspireRecordIndexer.index(record)
    └─ FEATURE_FLAG_ENABLE_FULLTEXT and isinstance(record, LiteratureRecord)?
         YES → serialize_for_es_with_fulltext()
                └─ LiteratureFulltextElasticSearchSchema
                     └─ get_documents_with_fulltext():
                          for each eligible document:
                            get_object from S3 → base64 → documents[].text
               → ES request with  pipeline: "file_content", timeout 90s
         NO  → serialize_for_es()  (metadata only)

 ③ INGEST PIPELINE "file_content"  (runs inside OpenSearch)
    foreach documents[]:
      attachment processor:  text (base64) → attachment.content   (indexed_chars: -1)
        on_failure → _error.message = "Fulltext indexing failed with message …"
    foreach documents[]:
      remove field `text`                                  # base64 not stored

 ④ DOCUMENT INDEXED
    documents[].attachment.content: text, store:true, term_vector:with_positions_offsets

 ⑤ QUERY
    q=ft quark   →  parser → match { documents.attachment.content: {query:"quark", operator:"and"} }
    + highlight on that field (fvh, 160 chars, 1 fragment)
    + _collections terms filter for non-cataloguers
```

Note what is *not* in that diagram: any queue, cache, or side table for extracted text. The text exists only inside the search index. That is the root of the reprocessing cost in §9.

---

## 3. Extraction, step by step

### 3.1 Which documents get extracted

From `LiteratureFulltextElasticSearchSchema.get_documents_with_fulltext`:

```python
if (
    not document.get("hidden")
    and document.get("filename", "").endswith("pdf")
    and document.get("fulltext")
) or (
    document.get("source") == "arxiv"
    and document.get("fulltext") is not False
):
    # fetch from S3, require ContentType == "application/pdf",
    # base64-encode the whole object into document["text"]
```

Read the logic carefully — it encodes four policies:

| Condition | Meaning |
|---|---|
| `not hidden` | Documents marked hidden in the record are never extracted, so hidden attachments cannot leak through `ft` |
| `filename.endswith("pdf")` **and** `fulltext` | Normal uploads must be a PDF *and* pass the scanned check |
| `source == "arxiv"` **and** `fulltext is not False` | arXiv-native documents are included even if the flag is unset — but an explicit `fulltext: false` still vetoes them |
| `ContentType != application/pdf → continue` | A belt-and-braces check at read time: the S3 object's real MIME type must be PDF, regardless of its filename |

That last line matters operationally: a mislabelled `.pdf` that is actually a PostScript or HTML file is silently skipped at index time (no error, no document in `ft`), while the record itself indexes fine.

### 3.2 The PDF bytes travel inside the JSON document

`get_documents_with_fulltext` reads the object from S3 and does:

```python
encoded_file = base64.b64encode(body.read()).decode("ascii")
document["text"] = encoded_file
```

So the index request for a full-text record is *huge* relative to a metadata request: a 2 MB PDF becomes ~2.7 MB of base64 in the bulk payload. This explains the sizing knobs in §6 and why the indexer has a dedicated 90-second request timeout — a metadata-only index call finishes in milliseconds, an extraction call has to stream the PDF, decode it, and run Tika over it.

### 3.3 The pipeline

Defined verbatim in `backend/inspirehep/indexer/cli.py` as `FULLTEXT_PIPELINE_SETUP`, installed by `inspirehep index put-files-pipeline` under the name `file_content` (`ES_FULLTEXT_PIPELINE_NAME`):

```json
{
  "description": "Extract information from documents array",
  "processors": [
    {
      "foreach": {
        "field": "documents",
        "ignore_missing": true,
        "processor": {
          "attachment": {
            "field": "_ingest._value.text",
            "target_field": "_ingest._value.attachment",
            "properties": ["content"],
            "indexed_chars": -1,
            "ignore_missing": true,
            "on_failure": [
              {
                "set": {
                  "field": "_ingest._value._error.message",
                  "value": "Fulltext indexing failed with message {{ _ingest.on_failure_message }}",
                  "override": true
                }
              }
            ]
          }
        }
      }
    },
    {
      "foreach": {
        "field": "documents",
        "ignore_missing": true,
        "processor": {
          "remove": {
            "field": "_ingest._value.text",
            "ignore_missing": true
          }
        }
      }
    }
  ]
}
```

Every line is a decision:

| Element | Why it is there |
|---|---|
| `foreach` over `documents` | One record can have several PDFs (main paper, erratum, auxiliary); each is extracted independently |
| `field: _ingest._value.text` | Reads the base64 field the serializer injected |
| `target_field: _ingest._value.attachment` | Result lands next to the document metadata, not at the root |
| `properties: ["content"]` | Extract only the text; do **not** also store author, title, date, keywords from the PDF metadata |
| `indexed_chars: -1` | **No truncation.** The default would cap extraction (~100k chars); INSPIRE deliberately indexes whole papers |
| `ignore_missing: true` | A document without `text` (non-PDF, hidden, scanned) passes through untouched instead of failing the record |
| `on_failure → _error.message` | A corrupt or unparseable PDF does **not** fail the record's indexing. The failure is recorded *in the document*, so the record is still findable by metadata and the failure is inspectable |
| second `foreach` + `remove` | Deletes the base64 `text` field, so the raw PDF bytes are not persisted in `_source` — only the extracted text is |

That `on_failure` branch is the single most transferable idea in this whole design: **extraction failure must never become indexing failure.** At CERN scale, a handful of malformed PDFs per thousand is normal; making them non-indexable would be far worse than losing their full text.

The `_error.message` field is mapped (`documents._error.message: text`), which means failed extractions are *queryable* — an operator can count them, list them, and re-run just those records.

### 3.4 What Tika does and does not give you

`ingest-attachment` is the OpenSearch plugin wrapping Apache Tika. It handles PDF, DOC, DOCX, PPT, XLS, RTF, ODF, HTML, plain text, EPUB and more, and returns `content` plus metadata like `content_type` and `content_length`.

It does **not** OCR. Tika's PDF parser extracts the text layer; a scanned page has no text layer, so it contributes nothing. That single limitation drives the entire design in §4.

---

## 4. OCR: they don't — they detect and exclude

This is the part most people assume works and it doesn't. From `LiteratureRecord.add_file`:

```python
if not fulltext and mimetype == "application/pdf":
    try:
        if is_document_scanned(data):
            result["fulltext"] = False
    except PDFException:
        LOGGER.info("File supposed to be PDF but PDF reader can't read it!", filename=filename)
```

and from `backend/inspirehep/records/utils.py`:

```python
def is_document_scanned(file_data):
    byte_stream = BytesIO(file_data)
    with pdfplumber.open(byte_stream) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text()
            if page_text:
                return False
    return True
```

Three things follow.

**The rule is "any text anywhere wins".** A 40-page scan with a single born-digital cover page is classified *not scanned*, `fulltext` stays true, and the record is indexed with only that one page of text — searchable, but silently near-empty. The opposite error (a mostly-digital paper with one scanned appendix) loses only the appendix. In practice the false-positive direction is the dangerous one, because nothing downstream reports it.

**Detection costs a full parse at upload time.** `pdfplumber` extracts text from every page until it finds one, so the worst case is the entire scanned document — precisely the expensive case. This runs synchronously in the ingest path, inside a thread pool (`FILES_MAX_UPLOAD_THREADS`, default 5) with a 30-second timeout (`FILES_UPLOAD_THREAD_TIMEOUT`). A large scanned PDF can burn that budget.

**Scanned PDFs simply do not appear in full-text results.** No flag on the UI, no "text unavailable" marker — the `ft` operator just never returns them. Combined with the blog's note ("full-text search cannot be performed on records for which full-text is unavailable"), that means a meaningful fraction of older HEP literature (pre-1995 preprints, older theses, conference scans) is invisible to `ft`. INSPIRE accepted that trade rather than build an OCR pipeline.

**What OCR would have required**, and why they likely skipped it: Tesseract over every scanned page is CPU-hours per thousand documents, needs language models, produces noisier text that degrades precision, and — critically — must be re-run whenever the OCR model improves, which means re-extracting the whole back catalogue. INSPIRE's corpus is dominated by arXiv LaTeX-era PDFs, so the scanned fraction was probably small enough to ignore. **CDS's corpus is different**: legacy reports, scanned theses, photographed proceedings are a much larger share, which is why OCR has to be an explicit decision here rather than an omission.

---

## 5. The mapping: what the index actually holds

From `backend/inspirehep/search/mappings/os-v3/records/hep.json`:

```json
"documents": {
  "type": "object",
  "properties": {
    "description": { "type": "text" },
    "fulltext":    { "type": "boolean" },
    "filename":    { "type": "text" },
    "hidden":      { "type": "boolean" },
    "key":         { "type": "keyword" },
    "material":    { "type": "keyword" },
    "original_url":{ "type": "keyword" },
    "source":      { "type": "keyword" },
    "url":         { "type": "keyword" },
    "_error": {
      "type": "object",
      "properties": { "message": { "type": "text" } }
    },
    "attachment": {
      "properties": {
        "content": {
          "type": "text",
          "store": true,
          "term_vector": "with_positions_offsets"
        },
        "content_length": { "type": "long" }
      }
    }
  }
}
```

| Setting | Effect |
|---|---|
| no `analyzer` | Defaults to the **standard analyzer** — lowercase, Unicode word splitting, no stemming, no ICU folding. The rest of the index uses custom `icu_tokenizer`/`asciifolding` analyzers (`title`, `names_analyzer`, …); the body text deliberately does not |
| `store: true` | A second, separate copy of the text retrievable without parsing `_source` |
| `term_vector: with_positions_offsets` | Enables the **fast vector highlighter** (`type: "fvh"` in the search class), which needs positions and offsets precomputed. This is a large index-size multiplier |
| `_all` not updated | `attachment.content` has no `copy_to: "_all"`, so generic queries can never match body text. This is *why* `ft` exists as an operator |

That last row is the mechanism behind the public documentation's statement that leaving out the operator searches only metadata. It isn't a policy enforced in the search layer — the field simply isn't reachable through the default field.

The `content_length` mapping is declared but the pipeline requests only `properties: ["content"]`, so it is presumably a leftover from an earlier configuration rather than something the code populates today.

---

## 6. Indexing mechanics

**The indexer is overridden, not the pipeline per se.** `InspireRecordIndexer` (subclass of Invenio's `RecordIndexer`) swaps the serializer and attaches the pipeline per request:

```python
super().index(record, arguments=self._get_indexing_arguments(fulltext_enabled))
# arguments = {"pipeline": "file_content", "request_timeout": 90}
```

and in the bulk path:

```python
if current_app.config["FEATURE_FLAG_ENABLE_FULLTEXT"] and isinstance(record, LiteratureRecord):
    payload["pipeline"] = current_app.config["ES_FULLTEXT_PIPELINE_NAME"]
```

Relevant configuration, from `backend/inspirehep/config.py`:

| Setting | Value | Meaning |
|---|---|---|
| `FEATURE_FLAG_ENABLE_FULLTEXT` | `False` by default | Off in code, on per-instance; also gates the serializer and the pipeline attachment |
| `ES_FULLTEXT_PIPELINE_NAME` | `"file_content"` | Pipeline id, must be installed separately by CLI |
| `FULLLTEXT_INDEXER_REQUEST_TIMEOUT` | `90` (seconds) | Per-record timeout for the extraction call (note the triple-L typo in the shipped constant name) |
| `INDEXER_BULK_REQUEST_TIMEOUT` | `1200` | Bulk-level timeout |
| `ES_FULLTEXT_MAX_BULK_CHUNK_SIZE` | `500 * 1014 * 1024` | ~496 MiB (the `1014` is a repeated typo for `1024`; the bulk helper's own default is `100 * 1014 * 1024`) |
| `MAX_CONTENT_LENGTH` | `100 MiB` | Upload ceiling |

The pipeline is attached **only** for `LiteratureRecord` — authors, jobs, conferences etc. are indexed by the same indexer but never touch the attachment processor, so a bug in full-text extraction cannot affect the other collections.

Because the pipeline is a request parameter rather than a mapping-level setting, turning full-text on or off is a code path, not a schema change: no reindex is required to *stop* extracting, but every existing document keeps whatever text it already has until it is reindexed.

---

## 7. The query side: from `ft` to a match query

### 7.1 Syntax

`inspire_query_parser/config.py` maps the aliases onto one internal keyword:

```python
# Fulltext
"fulltext": "fulltext",
"ft":       "fulltext",
```

### 7.2 Keyword to field

`ElasticSearchVisitor.KEYWORD_TO_ES_FIELDNAME` in `inspire_query_parser/visitors/elastic_search_visitor.py`:

```python
"fulltext": "documents.attachment.content",
```

The comment above that dict is worth quoting, because it is the same coupling problem we have:

> TODO This is a temporary solution for handling the Inspire keyword to ElasticSearch fieldname mapping, since Inspire mappings aren't in their own repository. Currently using the `records-hep` mapping.

### 7.3 Query construction

`visit_value` falls through to:

```python
return generate_match_query(fieldnames, node.value, with_operator_and=True)
```

so `ft quark qcd` becomes, in effect:

```json
{ "match": { "documents.attachment.content": { "query": "quark qcd", "operator": "and" } } }
```

and a quoted phrase goes through `visit_exact_match_value`:

```json
{ "match_phrase": { "documents.attachment.content": "Chiral Symmetry Breaking" } }
```

Consequences:

- **All terms are required** (`operator: and`), consistent with INSPIRE's global `default_operator=AND` philosophy.
- **No fuzzy, no stemmed matching, no synonyms** — the field uses the standard analyzer, so `running` does not match `run`.
- **Wildcards are supported** via `query_string` on the same field (`handle_value_wildcard`), which is where `ft quark*` gets its behaviour.
- **Boolean composition is free**, because `ft` is just another leaf: `a penrose and ft twistor` becomes a `bool.must` of a nested author query and a fulltext match; `ft quark or ft qcd` becomes a `bool.should` of two fulltext matches.

### 7.4 Highlighting

`LiteratureSearch.query_by_user_role` always attaches:

```python
fulltext_highlight_options = dict(
    fragment_size=160, type="fvh", number_of_fragments=1, order="score"
)
...
.highlight("documents.attachment.content", **fulltext_highlight_options)
```

One 160-character best-scoring fragment per record. That is what produces the green highlighted paragraph in the blog screenshots. Note that it is attached for *every* query, not only when `ft` is used — harmless, but it means the highlighter is configured even on metadata-only searches.

### 7.5 Pagination and result caps

`InspireSearch.execute` enforces:

```python
max_page_size = current_app.config.get("SEARCH_MAX_SEARCH_PAGE_SIZE", 500)
if size > max_page_size: raise MaximumSearchPageSizeExceeded(max_size=max_page_size)
```

with `track_total_hits: True` always set. Total counts are therefore exact — cheap here precisely *because* there is one index. With the two-index design in Option B, an exact combined count is the part that becomes expensive.

---

## 8. Access restrictions

Full text has no access model of its own. It inherits the record's, mechanically:

```python
def query_by_user_role(self, query_string):
    if is_superuser_or_cataloger_logged_in():
        return self.query(IQ(query_string, self)).highlight(...)

    searched_collections = ["Literature"]
    if "_collections" in query_string:
        searched_collections = list(get_allowed_collections_for_user())

    user_query = Q(IQ(query_string, self))
    return (
        self.query(user_query)
        .filter("terms", _collections=searched_collections)
        .highlight(...)
    )
```

| Principal | Sees |
|---|---|
| Anonymous / normal user | `_collections` ∩ `["Literature"]`; if the query mentions `_collections`, the set widens to that user's allowed collections (`NON_PRIVATE_LITERATURE_COLLECTIONS` includes `Literature`, `CDS Hidden`, `Fermilab`, `SLAC`, …) |
| Catalogue / superuser | No collection filter — everything |
| `documents[].hidden: true` | Never extracted, so never searchable by anyone |
| `documents[].fulltext: false` | Simply absent; `ft` cannot match what isn't there |

Two observations that matter for CDS:

1. **This is a collection-level model, not a file-level one.** `_collections` is a keyword field on the record. There is no per-document or per-file ACL anywhere in the pipeline. INSPIRE can afford this because in HEP, a paper's PDF is public exactly when the paper is public.
2. **The filter is applied in the application**, the same way CDS does it — the `permission_filter` pattern. The difference is that in INSPIRE the filtered document is also the one carrying the text, so there is nothing to reconcile. In a two-index design, the content index must either duplicate the filter or trust the record service (which is precisely the Option B security argument).

---

## 9. Missing PDFs, and reprocessing

### Missing / unavailable documents

| Situation | Behaviour |
|---|---|
| Record has no PDF at all (`documents` empty, or only external links) | `ft` cannot match it; record still fully searchable by metadata. This is the guide's "only records with an available full text are searchable" |
| PDF exists but is scanned | `fulltext: false` set at upload → excluded by the serializer |
| PDF marked `hidden` | Excluded by the serializer |
| Object missing from S3 | `NoSuchKey` caught, `LOGGER.error("File was not found for the given url")`, document skipped, record indexed without it |
| S3 object is not really `application/pdf` | `continue` — skipped silently |
| Tika cannot parse the PDF | `attachment.on_failure` → `documents[]._error.message` set, record indexed, full text absent |
| Upload of a non-PDF / restricted mimetype | `UnsupportedFileError` at upload — rejected before it can ever reach the index |

The pattern across all of these: **the record is always indexed; only the text is lost.** Nothing in the pipeline can block a metadata record from existing, which is the correct failure direction for a discovery system.

### Reprocessing

There is no extraction cache and no backfill queue. The text lives only in the index, so **the only way to re-extract is to reindex**:

```bash
inspirehep index put-files-pipeline                 # (re)install the ingest pipeline
inspirehep index reindex --all                      # everything
inspirehep index reindex -p lit                     # literature only
inspirehep index reindex -id lit 123456             # one record
inspirehep index remap -i records-hep --yes-i-know  # delete + recreate mapping
```

`reindex` loads UUIDs from the DB in `db_batch_size=2000` chunks, dispatches celery tasks of `batch_size=200` to the `indexer_task` queue, waits with a progress bar, and reports successes/failures with per-record failure reasons (status code, error type). Passing `--all` also sets `skip_indexing_references=True` to avoid a reference-explosion during a full rebuild.

The practical cost follows from §3.2: **every reindex of a literature record re-downloads its PDF from S3 and re-runs Tika.** For ~700k records with PDFs that is ~700k S3 GETs and ~700k Tika invocations, plus the base64 transfer. It is why the bulk path has a 20-minute timeout, chunking near 500 MiB, and why the migration to a new mapping is a scheduled, slow operation rather than a quick one.

Implication for CDS: if you keep extracted text only in the index, **any change to the extractor (Tika upgrade, OCR added, `indexed_chars` changed) is a full re-extraction of the corpus.** Storing the text separately (or hash-keyed by file checksum) turns that into a cheap reindex. INSPIRE chose not to; that is a choice, not a necessity.

---

## 10. Index size

No public figure exists for INSPIRE's index size, so this is analysis of the mapping rather than measurement.

The extracted text is stored **three times** per document:

| Copy | Where | Rough size |
|---|---|---|
| `_source` | the `attachment.content` field as written by the processor (no `_source` exclusion is configured) | 1× text |
| Stored field | `store: true` on `content` | 1× text (compressed) |
| Postings + term vectors | inverted index with positions, plus `with_positions_offsets` vectors for `fvh` | ~0.4× + ~1× text |

For a typical HEP paper, the text layer is roughly 40–60 KB (20 pages × ~2.5 KB). That puts per-record full-text overhead in the **~120–200 KB** range before compression, and the 2022 blog quotes **710,000 records** with PDFs. A back-of-envelope total is therefore **tens of gigabytes — plausibly 60–90 GB for the 2022 corpus**, growing with the corpus and with paper length.

Two things inflate this further than a naive estimate suggests:

- `indexed_chars: -1` means long documents are indexed in full, including appendices and reference lists. Reference lists are large and are the least useful part of the text for search.
- `store: true` plus term vectors is a deliberate trade for fast highlighting; the `fvh` highlighter is what makes INSPIRE's inline snippet possible, and it is the most expensive option available.

**Verify this number before planning capacity**: ask INSPIRE for `_cat/indices?v` output for `records-hep` (index size and doc count), and for the count of documents with `documents.attachment.content` present. Everything above is arithmetic on a mapping, not a measurement.

---

## 11. Relevance

INSPIRE's relevance model is deliberately simple, and the design choices are visible in the code:

| Aspect | INSPIRE's behaviour | Implication |
|---|---|---|
| Scoring scope | One BM25 pass over one document; `attachment.content` competes on equal footing with title/abstract *when the query targets it* | Scores are comparable across metadata and body — impossible with two indexes |
| Separation | `ft` is an explicit operator; body text is unreachable from generic queries (not `copy_to: _all`) | A user never accidentally gets a body-only hit; "metadata match" and "text match" are different intents, chosen by the user |
| No cross-field boost | `ft` targets one field; there is no `multi_match` with metadata boosts | A metadata match cannot outrank a body match in the same query — they are combined with `bool.must`, not scored against each other |
| Phrase | `match_phrase` on quoted input | Exact phrase works because positions are indexed |
| Analyzer | Standard, no stemming | `superconducting` ≠ `superconductor`; precision over recall |
| Highlighting | `fvh`, one 160-char fragment, ordered by score | Cheap "why did this match" signal in the result list |
| Sorting | Same field set as metadata search (`mostrecent`, `mostcited`, …) | `ft` changes *which* records match, not how they are ordered |

There is no evidence of custom relevance tuning for full text: no field boosts, no `function_score`, no separate similarity, no reranking. The blog's framing — "include the operator to search inside the paper" — matches that: full text is a *filter with scores attached*, not a second retrieval system.

**That is the honest baseline to compare against.** If CDS wants "a title match should outrank a passing mention on page 40", that is a boost policy INSPIRE does not implement, and it is easiest to implement inside a single index (field boosts in one `multi_match`) than across two.

---

## 12. Performance

**Ingest.** The expensive part is per-document and unavoidable: S3 GET, base64 encode, JSON payload ~1.35× PDF size, Tika parse, and the resulting index writes for a text field with term vectors. INSPIRE's knobs are all about surviving this:

| Knob | Value | Reason |
|---|---|---|
| Per-record timeout | 90 s | Tika on a large PDF is slow; a metadata index call is not |
| Bulk timeout | 1200 s | Large batches of extraction calls |
| Chunk size | ~500 MiB (configured) / ~100 MiB (helper default) | Base64 payloads make batches enormous |
| Batch size | 200 records/task | Bounds memory and retry cost |
| Retries | `max_retries=5`, exponential backoff from 10 s, on 429 | Extraction bursts cause backpressure on the cluster |
| Failure isolation | `raise_on_error=False`, per-record failure capture | One bad PDF doesn't fail a batch of 200 |

**Query.** The single-index design removes the entire class of problems we documented in [`OPENSEARCH_JOIN_CAPABILITIES.md`](OPENSEARCH_JOIN_CAPABILITIES.md): no second round trip, no candidate-id set, no page-3 shrink, no cross-index score normalisation, exact `total_hits` for free. The price is paid at query time on a very large text field — postings traversal and `fvh` highlighting over tens of thousands of terms — mitigated by the `SEARCH_MAX_SEARCH_PAGE_SIZE = 500` cap and by `ft` being an explicit operator rather than a default field.

In short: **INSPIRE trades index size and reindex cost for query simplicity.** That is the correct trade when your corpus is ~700k papers and your access model is "public paper ⇒ public PDF". It is a much worse trade when files can be restricted, which is the next section.

---

## 13. What this means for CDS-RDM

### 13.1 The one precondition CDS does not satisfy

INSPIRE's design is safe **because the full text is exactly as public as the record**. The text sits inside the record document, so the record's own permission filter is the only authorization decision needed — and it is automatically correct.

CDS-RDM is not like that. In this repository, access is a pair:

```python
"access": {"record": "public", "files": "public"}     # site/cds_rdm/requests/views.py
```

Records can be **public with restricted files** — that is the normal state for embargoed or internally-reviewed material, and `RDM_LOCK_EDIT_PUBLISHED_FILES` exists precisely because files and metadata have independent lifecycles. Copying INSPIRE's design verbatim would embed the extracted text of a restricted PDF into a document that the record-level filter happily returns to anonymous users. **That is a data leak, not a relevance bug.**

So the INSPIRE lesson transfers conditionally:

| INSPIRE choice | Transferable to CDS? |
|---|---|
| Text inside the record document | **Only** if the gate is `record public AND files public` — i.e. the eligibility predicate from [`FULLTEXT_INDEXING_MOMENT.md`](FULLTEXT_INDEXING_MOMENT.md), not merely "record published" |
| Ingest-pipeline extraction with `on_failure` capture | **Yes, directly** — and it is a strong argument for doing extraction inside OpenSearch rather than in a Celery worker |
| Scanned-PDF detection instead of OCR | **Partly** — CDS's corpus has a far higher scanned share; excluding them is a product decision, not a technical one |
| No separate index | **Contingent** on the file-restriction model above |
| No extraction cache | **No** — CDS will change extractors (OCR, language, limits) more often than INSPIRE did |
| `indexed_chars: -1` | **Questionable** — appendices and reference lists dominate bytes and add noise; a cap plus per-document text storage is likely better |
| `store: true` + term vectors for `fvh` | **Only if** inline snippets are a requirement; it is the single largest index-size multiplier |

### 13.2 How INSPIRE's answers map onto our three options

| Our option | What INSPIRE proves |
|---|---|
| **A / H** (text co-located with metadata, one query) | **It works at scale** — 710k papers, one index, no join, simple pipeline. But INSPIRE's variant is only sound for CDS if restricted files are excluded at index time *and* de-indexed when access changes. Embargo activation (§5 of the indexing-moment doc) is exactly the case INSPIRE never had to solve, because a public HEP paper does not become restricted later |
| **B** (separate content index, authorised through the record service) | INSPIRE gives **no evidence against it and one piece of evidence for it**: their own `citedby:` operator uses a `terms` lookup into `records-hep` from the same index, i.e. they are comfortable with cross-document indirection where semantics demand it. Their *reason* for not splitting was simplicity at a corpus size where a single query is enough — not a claim that splitting fails |
| **OCR / extraction quality** | INSPIRE avoided the problem by excluding scans. If CDS does not exclude them, it needs an OCR stage INSPIRE cannot serve as a model for — budget it separately, and store the text so OCR can be re-run without touching S3 or the record service |

### 13.3 The three ideas worth stealing

1. **`on_failure` on the attachment processor, writing into `documents[]._error.message`.** Extraction failures become data, not incidents. Cheap to add, and it makes the failure rate measurable instead of invisible.
2. **`ignore_missing: true` at every step, plus `remove` of the base64 field.** The pipeline is idempotent-ish and never blocks a record. Their `remove` step also means the raw PDF is not duplicated in `_source`.
3. **A separate `ft` operator rather than opening body text to default queries.** It keeps precision intact and makes the cost of full-text search opt-in per query — the mechanism (don't `copy_to: _all`) is a two-line mapping decision.

### 13.4 The one idea worth rejecting

**Re-extracting on every reindex.** It is the reason INSPIRE's mapping migrations are slow and why a Tika upgrade is a corpus-wide event. Store extracted text keyed by file checksum (or in a small documents store) so that reindexing re-reads text instead of re-deriving it. This is the single highest-leverage difference between copying their design and improving on it.

---

## 14. Questions to put to INSPIRE

The code answers "how". It cannot answer "how well", "how much", or "what would you do differently". These are the questions worth asking directly, grouped by the issue's list.

**Extraction and indexing**
1. Which Tika version ships with your `ingest-attachment`, and have parser upgrades ever changed extraction output enough to require a reindex?
2. Has `indexed_chars: -1` ever caused a single-document memory or timeout problem, and is there an operational cap on PDF size before upload?
3. Does the 90 s `FULLLTEXT_INDEXER_REQUEST_TIMEOUT` get hit in practice, and what fraction of records fail extraction (i.e. how many carry `documents._error.message`)?
4. Why the `store: true` + `with_positions_offsets` combination — is it purely for `fvh`, and would you still choose it today?

**Missing / unavailable PDFs**
5. What share of literature records have no eligible PDF, and how do you communicate that in the UI (the guide says "if available" — is that surfaced per record)?
6. Which `source` values actually reach the `source == "arxiv"` branch, and does that branch ever pull in a PDF that the record body does not link?

**OCR**
7. Was OCR ever evaluated, and was the deciding factor cost, quality, or the small scanned fraction?
8. Do you have a rough figure for the scanned share of the corpus (`documents.fulltext == false`), and is it growing or shrinking?
9. For the hybrid case (a few text pages inside a scan), have you seen empty-but-"searchable" records, and would you tighten `is_document_scanned` to a page-ratio threshold?

**Reprocessing**
10. How long does a full `index reindex --all` take today, and how many S3 GETs does it issue?
11. Is there any out-of-band store of extracted text, or is the index genuinely the only copy?
12. How do you handle a mapping change that requires re-extraction — blue/green index plus alias swap, or in-place remap with downtime?

**Index size and performance**
13. What is the on-disk size of `records-hep`, and how much of it is `documents.attachment.content` (source + stored + vectors)?
14. What are your shard/replica counts, and did full text force a change to them?
15. What is p95/p99 latency for a query containing `ft` versus the same query without it?
16. What is the query rate for `ft` — is it a niche operator or widely used? Any abandonment data?

**Relevance**
17. Have you measured relevance for `ft` (any judgments, click data, or A/B)? Is `operator: and` ever too strict for long queries?
18. Have you considered boosting title/abstract over body text within an `ft` query, and rejected it for a reason?
19. Why standard analyzer rather than adding stemming or `icu_folding` to the body text?

**Access restrictions**
20. Are there records where the metadata is public but the PDF is not? If so, how is that represented — and does the full text follow the record or the file?
21. Has the "text inherits record visibility" invariant ever been challenged (e.g. publisher-embargoed PDFs, takedown requests)? What happens to the indexed text on a takedown — reindex of that record, or a delete?
22. Do you have any per-collection analytics showing `ft` usage against restricted collections?

---

## 15. Evidence, and what I could not verify

### Code read (all on the `master` branch of `inspirehep/inspirehep` unless noted)

| File | What it establishes |
|---|---|
| `backend/inspirehep/indexer/base.py` | `InspireRecordIndexer`; `serialize_for_es_with_fulltext()`; pipeline attached per request with 90 s timeout; bulk path sets `payload["pipeline"]` |
| `backend/inspirehep/indexer/cli.py` | `FULLTEXT_PIPELINE_SETUP` (verbatim above); `put-files-pipeline` / `delete-files-pipeline`; `reindex` and `remap` commands |
| `backend/inspirehep/records/api/literature.py` | `es_fulltext_serializer`; `add_file` (mimetype gate, `hash_data` key, `is_document_scanned` → `fulltext: false`); `serialize_for_es_with_fulltext` |
| `backend/inspirehep/records/marshmallow/literature/es.py` | `LiteratureFulltextElasticSearchSchema.get_documents_with_fulltext` — the eligibility condition, S3 fetch, base64 into `documents[].text` |
| `backend/inspirehep/records/utils.py` | `is_document_scanned` via `pdfplumber` |
| `backend/inspirehep/search/mappings/os-v3/records/hep.json` | `documents.attachment.content` mapping: `text`, `store: true`, `term_vector: with_positions_offsets`, no custom analyzer, no `copy_to: _all` |
| `backend/inspirehep/search/api.py` | `query_by_user_role` (`_collections` filter, cataloger bypass), `fvh` highlight options, `SEARCH_MAX_SEARCH_PAGE_SIZE`, `track_total_hits` |
| `backend/inspirehep/config.py` | `FEATURE_FLAG_ENABLE_FULLTEXT`, `ES_FULLTEXT_PIPELINE_NAME`, `FULLLTEXT_INDEXER_REQUEST_TIMEOUT`, `ES_FULLTEXT_MAX_BULK_CHUNK_SIZE`, `MAX_CONTENT_LENGTH` |
| `docker/opensearch.Dockerfile` | `opensearchproject/opensearch:3.9.0` + `repository-s3`, `analysis-icu`, `ingest-attachment` |
| `inspire-query-parser` `inspire_query_parser/config.py` | `"ft": "fulltext"` alias |
| `inspire-query-parser` `inspire_query_parser/visitors/elastic_search_visitor.py` | `"fulltext": "documents.attachment.content"`; `match` with `operator: and`; `match_phrase` for quoted values; `citedby` uses a `terms` lookup into `records-hep` |
| `blog.inspirehep.net/2022/08/full-text-search` | 710,000 records (Aug 2022); `ft`/`fulltext` operators; phrase search; only records with a PDF on INSPIRE are searchable; metadata-only search without the operator |
| `help.inspirehep.net` search-terms listing | `ft`/`fulltext` documented as "searches the fulltext, if available on INSPIRE" |

### Not verified

- **Production index size, doc counts, shard/replica layout, latency figures** — not published; §14 asks for them. Every size number in §10 is arithmetic on the mapping, labelled as such.
- **The deployed OpenSearch version in production.** The Dockerfile in the repo pins `3.9.0` for local/dev; production may differ. (For context, our own CDS docs target 3.2.0.)
- **`FILES_SIZE_LIMIT`** is referenced by `download_file_from_url` but defined outside `config.py`; its value was not read, so no claim is made about a PDF size ceiling beyond `MAX_CONTENT_LENGTH = 100 MiB`.
- **The exact JSON of `generate_match_query`** — the helper's body was truncated in the source I read; the `with_operator_and=True` call and the resulting `operator: and` semantics are inferred from the call sites and from INSPIRE's documented `default_operator=AND` behaviour, not read directly.
- **Whether `documents._error.message` is monitored** — the field is mapped and queryable, but no dashboard or alert code was found in the repo; the field's existence proves failures are recorded, not that anyone watches them.
- **Tika version** is whatever the `ingest-attachment` plugin bundles with 3.9.0; not pinned or configured by INSPIRE.
