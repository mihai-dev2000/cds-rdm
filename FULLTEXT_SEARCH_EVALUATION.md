# Full-text search for InvenioRDM: evaluation for issue #756

**Prepared:** 2026-11-19  
**Purpose:** First-subtask evaluation for [CDS-RDM issue #756](https://github.com/CERNDocumentServer/cds-rdm/issues/756). This is a decision document, not an implementation proposal already approved by InvenioRDM.

## Executive summary

The assigned task is to **evaluate and present viable ways for InvenioRDM to search the contents of deposited files**, then discuss the options with upstream maintainers and stakeholders before anyone commits to implementation. The manager’s clarification is decisive: this is expected to become a **core upstream enhancement**, the solution is unsettled, and the immediate deliverable is pros and cons—not a CDS-RDM-only feature or a production code change.

Today, CDS-RDM search indexes and queries record metadata (titles, creators, descriptions, identifiers, custom fields, etc.); I found no tracked CDS implementation that extracts uploaded-file text and makes it searchable. A user searching for a phrase found only in the body of a PDF, for example, should not expect the current metadata search to find that record. This matters because record metadata is incomplete by nature: a scientific paper, report, or dataset file can contain useful concepts and names absent from its title, abstract, or structured fields. The upstream discussion says this is a frequently requested capability.

**Preliminary recommendation for upstream evaluation:** first prototype an **asynchronous extraction pipeline feeding a logically separate full-text index in the existing OpenSearch deployment**, joined back to authorized published records for normal record results. Reuse OpenSearch for retrieval, ranking, and existing operational knowledge; keep large extracted bodies out of the main metadata index; keep extraction replaceable (Tika initially, OCR optional). Compare this against a simpler same-record-index field using representative data and actual access-control behavior. Do not select Tantivy alone as the proposed service: it is an embeddable Rust library, not a drop-in search server. Quickwit is the relevant service-level alternative if a separate distributed search platform is desired, but it adds an integration and operations boundary.

This is a hypothesis for a focused prototype, not a final architecture decision or a decision about which Invenio repository owns each part. Key unknowns include module boundaries, real file volume and formats, public/restricted-file policies, extraction cost and quality, expected query latency, snippets/page-level hit UX, and deployment requirements.

## 1. What exactly is the assignment?

The issue is titled **“Fulltext search: implement indexing of text documents for searching”** and links to the InvenioRDM [full-text search discussion #208](https://github.com/inveniosoftware/product-rdm/discussions/208), a request to speak with INSPIRE about its OpenSearch experience, and [Tantivy](https://github.com/quickwit-oss/tantivy) as an alternative to evaluate.

Given the manager’s response, the assignment is the **discovery and evaluation subtask**:

1. Explain the gap in current record search and the user problem it causes.
2. Identify where full-text concerns belong in the shared InvenioRDM architecture (file lifecycle, extraction, persistence, indexing, query/API/UI, permissions), rather than implementing them as CDS-only custom behavior.
3. Compare practical architectures and spell out costs, risks, and unanswered questions.
4. Present a recommendation and a small evidence-gathering plan for upstream discussion. Any implementation should follow that decision.

The task is **not** currently “add a Tika dependency to CDS,” “switch CDS search engines,” or “index every file synchronously.” It is also not yet a request to build a benchmark or deploy a prototype; those are proposed next steps to resolve the decision.

### Why search file contents?

Metadata search is useful but cannot cover every important term inside an uploaded document. The upstream discussion’s Rogue Scholar example makes the limitation concrete: blog posts have useful information in their bodies but no predictable structure, so metadata-only search misses it. For CDS, plausible examples include searching a paper or technical report by a phrase that only occurs in its body. A text-extraction/search feature expands discoverability, but it does not guarantee that every upload is searchable: scanned images require OCR, unsupported/encrypted/corrupt files may fail, and extraction can be truncated or noisy.

A clear user-facing model is important. The upstream discussion says full-text should **not necessarily be part of every default query**. It could instead be enabled explicitly by a toggle, a dedicated query field (e.g. `content:<terms>`), or a separately configured default. That avoids changing established metadata relevance and keeps expensive broad searches optional.

## 2. Current situation in CDS-RDM and its upstream stack

### Repository evidence

- The project identifies itself as an InvenioRDM-based instance (`README.md`). The root `pyproject.toml` pins `invenio-app-rdm[opensearch2, profiler]==v15.0.0b6.dev0`.
- The committed `uv.lock` resolves `invenio-rdm-records` **36.0.0**, `invenio-records-resources` **11.1.2**, `invenio-indexer` **6.0.1**, `invenio-search` **3.1.3**, and `invenio-files-rest` **6.1.0**. This lockfile is the correct version reference for this checkout; do not infer its behavior from a different local virtual environment.
- `docker-services.yml` runs OpenSearch **3.2.0** as the development search service. `invenio.cfg` sets the instance index prefix to `cds-rdm-` and builds its `RDM_SEARCH` configuration by extending the upstream default. Its query parser maps terms such as `title`, `creator`, `description`, `doi`, `language`, and CERN-specific aliases to metadata/custom-field paths. There is no file-content query alias in that configuration.
- CDS custom fields can define OpenSearch mappings (`site/cds_rdm/custom_fields/meeting.py` is one example). CDS also overrides record dumpers in `site/cds_rdm/api.py`. These are extension points for indexed record documents, not evidence of an existing file-content extraction pipeline.
- The repository includes ordinary Invenio file storage and previewer dependencies. Previewing (e.g. showing a PDF or CSV) is not equivalent to extracting, persisting, and indexing its text. I found no tracked CDS pipeline that parses uploaded documents into searchable content.
- Some INSPIRE harvester fixtures contain `fulltext` flags or extracted-content fragments from INSPIRE responses. This is upstream source metadata/test fixture data, not a general extractor for files deposited into CDS-RDM.

### Existing request/index path (simplified)

InvenioRDM records and drafts are stored in the database; files are managed through Invenio’s records/files integration. Record changes flow through the Invenio indexer (asynchronous bulk work is supported via Celery/RabbitMQ) to the OpenSearch metadata index; Invenio’s record services apply search configuration and permission rules when returning record results. At a high level:

```text
record + file lifecycle -> record indexer -> OpenSearch record document
metadata query         -> RDM search service -> authorized record results
```

What is missing for this feature is the distinct processing path:

```text
published file -> extraction (possibly OCR) -> extracted text -> full-text index
```

and its lifecycle/query contract: re-extract after file replacement, remove stale text on deletion/unpublication, honor embargoes and restricted-file permissions, and present a record result with a meaningful match indication.

The `invenio-rdm-records` v36 record API uses search dumpers and record/file system fields, while `invenio-indexer` handles record indexing. The key design question is whether full text should be folded into that standard record dump/index or handled through a separate projection. A custom RDM field could prove the query experience cheaply, but it is not by itself a robust automatic extraction/lifecycle design.

### Preliminary ownership hypothesis (not a module decision)

The upstream project guide describes `invenio-app-rdm` as the core application and frontend, including the search page; `invenio-rdm-records` as the concrete RDM records API/model/mappings/permissions; and `invenio-requests` as generic request workflows that other modules extend with request types. On that basis, full-text search is likely a cross-repository feature, not something that should automatically be assigned wholesale to one package. A reasonable starting responsibility split for discussion is:

- **Extraction and text processing:** If useful across Invenio applications, keep parser orchestration, limits, status, retries, and optional extracted-text persistence in a reusable processing capability. The upstream discussion must determine whether an existing module is an appropriate home or whether a new abstraction is justified. Do not assume generic parsing belongs in `invenio-rdm-records` just because it is the first consumer.
- **RDM file/record lifecycle and policy:** Connect extraction to published record/file creation, replacement, deletion, versioning, and visibility. This integration belongs with RDM record/file domain behavior—likely `invenio-rdm-records` or a closely related RDM service component—because it must honor record and file access rules. That does not make the underlying parser RDM-specific.
- **Indexing and query/service integration:** If text becomes a field on the normal record document, RDM record mappings/dumpers are a natural integration point. A separate content index may need its own indexer/projection and then a permission-aware RDM service query/join. The architecture should not force file-level documents through record-oriented indexing APIs without checking lifecycle and consistency semantics; the precise package boundary is open.
- **API and user interface:** Keep domain and authorization behavior in services; expose/configure the user-facing search affordance in `invenio-app-rdm`. The generic REST/resource layer is a candidate only for reusable API mechanics, not for RDM-specific search policy.
- **Requests:** `invenio-requests` should not own extraction or full-text indexing. It could participate only if a defined request workflow (such as review or access change) needs to trigger or gate an RDM lifecycle action; that is integration, not search ownership.

This split is a hypothesis grounded in the documented repository roles, not a proposed final package layout. Decide ownership by asking which behavior is generic and reusable versus RDM-specific, and keep extraction, index placement, result authorization, and UI as related but distinct design decisions. A CDS-local prototype can test search/index tradeoffs, but it cannot by itself establish the right upstream module boundary.

### Upstream’s explicitly identified requirements and tensions

Discussion #208 identifies the following as open design inputs:

- Search core record content but do not necessarily include it by default; allow admin and user configuration.
- Include formats beyond PDFs/plain text, with CSV named explicitly.
- Evaluate Apache Tika for extraction; make OCR configurable because it can be slow; keep future integration of other processing tools possible.
- Decide between reusing the record index and a separate index. Large bodies in the main index can inflate it and slow index migrations. Separate indexes isolate schema/mapping changes, but require access control to prevent restricted-file text leaking.
- Consider persisting extracted text so reindexing does not force costly re-extraction, particularly where cleaning/normalization is applied. Existing media-bucket use may need refactoring for first-class support.
- Process published files first; drafts are ephemeral and draft extraction can be a later capability for suggestions/autocomplete.
- Page-aware hits/snippets are desirable, but OpenSearch parent/child per-page documents were considered and were not thought performant for the discussed use case.

The Rogue Scholar reply is a useful but limited precedent: it had around 24K documents, already possessed full-text HTML/Markdown, and populated content through a custom field via REST API. It did not validate automatic extraction from uploaded files, permissions on private content, or a generic InvenioRDM file lifecycle integration.

## 3. Approaches to compare

### Option A — Put extracted content in the normal RDM record index

**How it works:** extract text asynchronously when a file is published, then add a field such as `files.content` or a system/custom field to the record search document. Search the field only when the user enables full-text search (or according to an admin setting). A simpler REST-fed content custom field is a quick prototype, as shown by Rogue Scholar, but a general solution needs core extraction and file lifecycle hooks.

**Advantages**
- One search engine, one result document, one main query and pagination path. Existing record-service filters and permission behavior can apply to the matching record.
- Easy to combine metadata and content matches and to keep one result per record; no cross-index result merge is needed.
- Least additional infrastructure. It follows Invenio’s existing record dumper/index mapping model.
- An explicit query field can keep full text opt-in and avoid changing normal metadata-only behavior.

**Disadvantages / risks**
- Extracted content can be much larger than metadata. Index/storage/replica size, record indexing work, reindex duration, snapshot/restore time, and live index migrations all increase.
- Every metadata index rebuild may need content available in the database/storage or an expensive re-extraction step. Content changes can also trigger a larger record reindex than necessary.
- Full-text relevance competes with title/abstract relevance unless carefully separated/boosted. Multi-file content and duplicate versions complicate field modeling.
- File-level/page-level matches and snippets are less natural if everything is flattened into one record document.

**Best use:** simplest first experiment, small/moderate extracted corpus, and where avoiding multiple-query/result-join complexity is more important than index footprint. Measure index growth and rebuild cost before accepting as the core default.

### Option B — Separate full-text index, still in OpenSearch (recommended baseline to prototype)

**How it works:** keep existing RDM metadata index unchanged. A worker creates documents in a dedicated OpenSearch index (or indices) keyed by record/file/version, containing searchable extracted text plus enough identifiers and access metadata. A content query returns matching record IDs; the application resolves those against the authorized record search/service and merges/ranks the results. The exact result architecture must be designed so that inaccessible records are never disclosed, including through hit counts or snippets.

**Advantages**
- Keeps large text away from routine metadata operations and separates full-text mappings, analyzers, and rebuilds from record-index migrations.
- Uses OpenSearch already deployed and familiar to Invenio operations; avoids introducing a second search technology.
- Makes it possible to index per file (and potentially preserve page offsets) while returning record-level results.
- Extraction/re-indexing can be run independently of record indexing; it can be introduced opt-in.

**Disadvantages / risks**
- A second index is not automatically covered by the RDM record service’s authorization. Permissions are the critical design requirement, not an implementation detail. Filter before exposing totals/snippets, recheck hits against record access rules, and handle visibility/embargo changes promptly.
- Search results must be joined, deduplicated across files/versions, paginated, and ranked coherently with metadata matches. Naively fetching a fixed number of content hits can produce sparse pages after permission filtering.
- Requires its own lifecycle consistency, aliases/migrations, retention/cleanup, health monitoring, reindex tooling, and recovery procedures.
- Existing `invenio-indexer` is record-oriented; a core extension may need a separate content-indexer abstraction rather than trying to force file documents through record indexing APIs.

**Best use:** likely best balance for a general RDM capability if full texts are large and remain relatively separate, provided access-filtering and query merging can be solved robustly.

### Option C — OpenSearch ingest-attachment plugin (Tika in the search cluster)

**How it works:** send Base64-encoded file bytes through an OpenSearch ingest pipeline using the `ingest-attachment` plugin. The plugin uses Apache Tika and can extract text/metadata, then index extracted content. OpenSearch documents a default extraction limit of 100,000 characters; the limit is configurable.

**Advantages**
- Tika-based extraction of common formats lives near the search engine; less custom parser code is required for a prototype.
- Has a straightforward demo path and can write into either the main or a separate index.
- The documented `indexed_chars` limit helps prevent unbounded extraction/index payloads.

**Disadvantages / risks**
- This is not just “turn on a pipeline”: OpenSearch requires the plugin to be installed and compatible on every relevant node. CDS’s current development compose file shows a plain OpenSearch image and no attachment plugin configuration; production compatibility/deployment must be verified.
- Files must be Base64-encoded and sent to ingest, creating payload/CPU/memory pressure in the search cluster. OpenSearch is the search tier; making it parse large documents competes with query service capacity. Parsing failures, timeouts, size limits, encrypted PDFs, and malicious inputs require operational safeguards.
- Tika extraction does not perform OCR on image-only scans by itself. It should not be presented as searchable OCR without another component.
- Reprocessing and extracted-text persistence/cleaning are less explicitly controlled than an application-owned extraction stage. Large file bytes should not be retained in the indexed source unnecessarily.
- Plugin/engine/version coupling is a core upstream support burden.

**Best use:** an experimental baseline where supported file types are modest and operational plugin compatibility is proven. Compare against application-side extraction under representative load; do not assume plugin extraction is the universal solution.

### Option D — Extract outside OpenSearch (Tika or pluggable parser workers), then index text

**How it works:** after publication, a background worker streams a file from configured storage, extracts/normalizes text using Apache Tika or a pluggable parser, stores the extraction (optional but likely valuable), then sends only text/metadata to Option A or B’s search index. OCR is a separate optional processing stage. Celery already exists in this stack, though upstream would need to define a supported task abstraction, retries, limits, and state tracking.

**Advantages**
- Separates CPU- and memory-heavy parsing from user-facing search nodes. Extraction is independently scalable, bounded, retryable, observable, and replaceable.
- Can persist cleaned text and extractor/version/status metadata so reindexing is cheap and reproducible; permits later OCR and other enrichment without binding to the search engine.
- Can enforce format, size, timeout, malware/security, and publication-policy checks before indexing.
- The same output can feed OpenSearch, Quickwit, or future search engines. Tika is a useful format parser, not a search engine.

**Disadvantages / risks**
- Adds an asynchronous processing state and failure modes: queue backlog, extraction retries, stale content, deletion and permission synchronization, and observability/admin repair tooling.
- Storage policy must be chosen: extracted text may itself be sensitive or copyrighted; storing a duplicate creates retention, access, backup, and data-governance implications. Re-extract-on-demand avoids persistence but makes rebuilds expensive.
- Tika deployment/library lifecycle and version support must be maintained. OCR requires additional infrastructure/cost and introduces accuracy/latency tradeoffs.
- This option still needs a query/index design (A, B, or another engine); extraction does not answer where or how search results are returned.

**Best use:** likely the most maintainable extraction boundary for a core feature, regardless of the selected index. Prototype a narrow published-file flow with clear limits and extraction-status metrics.

### Option E — PostgreSQL full-text search

**How it works:** persist extracted text or a `tsvector` representation in PostgreSQL and query it with `tsquery`; PostgreSQL supports GIN/GiST indexes and ranked results.

**Advantages**
- No new external search service, and it can be a useful small-corpus baseline or a low-complexity proof of concept.
- Transactional proximity to record/file metadata can simplify some lifecycle consistency questions.
- Built-in tokenization, normalization, stop words, phrase matching, and ranking are meaningful full-text features, not merely SQL `LIKE` matching.

**Disadvantages / risks**
- CDS already relies on OpenSearch for RDM search; a second query engine in PostgreSQL means merging/pagination/ranking with existing OpenSearch results anyway.
- Long, numerous extracted documents enlarge database tables/indexes and compete with transactional workloads, backups, replication, and migrations. It is not automatically cheaper because PostgreSQL is already running.
- Language/analyzer behavior, multilingual research text, highlighting, and file/page-oriented hits need validation against the use case. File bytes still require extraction.
- Scaling/operations and result permission semantics still need design. It does not eliminate the need for an extraction worker.

**Best use:** a baseline when data volume is small or when stakeholders explicitly prefer fewer services and accept the limits. Benchmark with representative text and query mixes; avoid deciding based only on “we already have Postgres.”

### Option F — Tantivy directly (embedded Rust library)

**How it works:** build and operate an application-specific search service around Tantivy, or embed its Rust engine through language bindings. Tantivy provides Lucene-inspired full-text indexing/search, BM25, tokenizers, phrase queries, incremental indexing, and facets.

**Advantages**
- High-performance search primitives and a compact Rust implementation; it can be attractive for a specialized, isolated corpus or tightly controlled single-node service.
- Fine control over schema and behavior; avoids some general-purpose OpenSearch overhead if the team builds the required layer itself.

**Disadvantages / risks**
- **Tantivy is a library, not a drop-in distributed search server.** The project explicitly says distributed search is out of scope. CDS/Invenio would have to build/maintain service APIs, persistence, replication/high availability, monitoring, backups, permissions, index lifecycle, pagination, query compatibility, and operational tooling—or embed Rust in a Python application via less-established bindings.
- Integrating it into Invenio’s OpenSearch-oriented search service/query parser and deployment conventions is a major core architecture change, not a small file-indexing feature.
- Index updates are effectively delete-and-reindex; visibility follows writer commits and reader refreshes. Those semantics must be coordinated with record/file lifecycle.
- Tantivy’s own benchmarks are workload-dependent and are not evidence of a CDS speedup; any performance claim needs a controlled benchmark.

**Best use:** evaluate only if upstream has a strategic reason to replace or decouple from its existing search backend. For this feature alone, direct Tantivy appears high-cost relative to an OpenSearch-based design.

### Option G — Quickwit (service based on Tantivy)

**How it works:** deploy Quickwit as an external search service. Quickwit uses Tantivy for indexing and querying and adds indexers/searchers, a metastore, control plane, and janitor. Its documented architecture uses object storage for index data in distributed deployments and supports REST-based ingestion/search. It is a more realistic operational candidate than Tantivy itself.

**Advantages**
- Provides the distributed service that bare Tantivy does not. Its architecture separates index and search services and is designed around immutable splits and object storage.
- Could isolate very large, mostly immutable extracted content from the existing OpenSearch metadata index and may be attractive where corpus size/storage economics dominate.
- A separate content-only service can preserve the existing Invenio/OpenSearch metadata path.

**Disadvantages / risks**
- Adds another search system, cluster/service lifecycle, API integration, authorization layer, monitoring, backup/recovery, and operational expertise. Quickwit’s architecture has multiple logical services and a metastore, even if nodes can run multiple roles.
- Full-text results still need safe joins with Invenio records and permission checks. Quickwit does not solve the repository’s record/file policy by itself.
- Existing RDM query parsing, facets, aggregations, ranking, and result serializers are OpenSearch-oriented. A cross-engine API/query adapter and UI semantics would be required.
- Quickwit documentation describes a search engine particularly suited to immutable/high-volume log, trace, and event data; whether its query/relevance and change lifecycle fit mutable repository files must be proven.
- Storage assumptions (usually object storage in clustered deployments), deployment model, and current project/support roadmap must be checked with upstream before recommending production adoption.

**Best use:** compare only if large-scale/separate-index needs justify a second service. Prototype ingestion, updates/deletes, permissions, relevance, and real deployment costs against OpenSearch before considering it.

## 4. Comparison at a glance

| Approach | Integration fit with current InvenioRDM | Keeps main metadata index small | Main added complexity | Initial assessment |
|---|---:|---:|---|---|
| A. Text field in RDM index | High | No | Index size/rebuilds and relevance | Easiest baseline; measure before adopting |
| B. Separate OpenSearch content index | Medium-high | Yes | Secure join, lifecycle, result merge | Best initial architecture to prototype |
| C. OpenSearch ingest-attachment | Medium | Depends on index choice | Plugin, ingest capacity, parsing limits | Useful extraction experiment, not full design |
| D. External Tika/parser workers | High as processing boundary | Depends on index choice | Worker lifecycle, persisted-text policy | Likely reusable extraction layer |
| E. PostgreSQL FTS | Low-medium | Yes (separate DB structures) | Second query path and DB load | Baseline for small corpus, not assumed winner |
| F. Tantivy embedded/library | Low | Yes | Build a search service/integration | Not a drop-in; lowest near-term fit |
| G. Quickwit service | Medium-low | Yes | New service, API and permissions | Serious alternative only if scale justifies it |

**Important distinction:** text extraction and search indexing are separate decisions. Tika (or OCR) turns files into text; OpenSearch/PostgreSQL/Tantivy/Quickwit make that text searchable. Selecting an extractor does not decide index placement, permissions, or user experience.

## 5. Suggested evaluation plan for upstream discussion

Keep this as a small, decision-driven investigation rather than starting implementation:

1. **Agree on acceptance/use cases:** searchable file types, languages, published-only scope, whether content is opt-in, expected private/embargo behavior, snippet/page-hit needs, and what “full text” means for images, scans, CSV, and very large files.
2. **Get INSPIRE’s operational lessons:** the issue explicitly requests this. Ask what their `ft`/`fulltext` syntax and OpenSearch solution actually use for extraction and indexing; how they handle missing/unavailable PDFs, OCR, reprocessing, index size, relevance, performance, and access restrictions. INSPIRE’s public user guide confirms a prefix syntax and says only records with an available full text are searchable, but it does not describe implementation internals.
3. **Build a representative corpus, not a production feature:** anonymized/synthetic PDFs (born-digital and scanned), text, CSV, HTML/Markdown, large files, restricted files, and malformed/encrypted examples. Record extraction success, quality, size, CPU/memory/time, index growth, update/delete correctness, and rebuild time.
4. **Compare two OpenSearch placements first:** Option A vs B, with identical extracted text and query set. Test metadata-only behavior, explicit full-text search, combined results/relevance, pagination, access-control filtering, and rebuilds. Use C only as a testable extraction implementation against the external-worker boundary.
5. **Use PostgreSQL and Quickwit as scoped alternatives:** estimate/benchmark only if the OpenSearch options fail an agreed constraint (e.g. index growth/cost/operability). Evaluate Tantivy directly only if upstream is considering a broader search-engine strategy; distinguish it from Quickwit in the presentation.
6. **Present decision criteria and recommendation:** avoid declaring a winner without measurements. Include required upstream abstractions, operational work, risks, open decisions, evidence gathered, and a go/no-go/prototype recommendation. The manager has stated discussion/presentation precedes implementation.

### Minimum decision questions

- Are draft files explicitly out of scope for the first release? (The upstream discussion suggests published records first.)
- Can full-text results appear by default, or only with opt-in? Can administrators decide?
- Which access rules apply to record metadata versus file bytes? Does embargoed content become searchable, and when must its extracted text be removed or suppressed?
- Is extracted text persisted? Where, for how long, and under what ACL/retention policy? Who may inspect it?
- What are file-size, extraction-time, character, and retry limits? How are extraction errors surfaced and repaired?
- Which languages and formats are required at launch? Is OCR a later opt-in stage or a launch requirement?
- Are results one per record or one per file/page? Is highlighting/snippet generation required? What is the behavior across versions and duplicate files?
- What corpus size, growth, query rate, latency target, and index rebuild window must be supported?

## 6. Source material

### Direct task / upstream context

- [CDS-RDM issue #756: Fulltext search](https://github.com/CERNDocumentServer/cds-rdm/issues/756) — feature statement, related INSPIRE conversation, and Tantivy evaluation suggestion.
- [Invenio product-RDM discussion #208: Full-text search](https://github.com/inveniosoftware/product-rdm/discussions/208) — use cases and explicit tradeoffs: optional/default search, formats, Tika/OCR, same vs separate index, persistence, published files, page hints, and Rogue Scholar custom-field example.
- [InvenioRDM search internals](https://inveniordm.docs.cern.ch/maintenance/internals/search/) — mappings, field size, analyzers, ranking/boosting.
- [InvenioRDM source-code repository guide](https://inveniordm.docs.cern.ch/community/code/source-code/) — stated responsibilities of `invenio-app-rdm`, `invenio-rdm-records`, and `invenio-requests`.
- [InvenioRDM software architecture](https://inveniordm.docs.cern.ch/maintenance/architecture/software/) — presentation, service, and data-layer boundaries and their responsibilities.

### Invenio source and this checkout

- [InvenioRDM `invenio-rdm-records` v36.0.0 record API](https://github.com/inveniosoftware/invenio-rdm-records/blob/v36.0.0/invenio_rdm_records/records/api.py) — record dumpers and file/record system-field definitions.
- [Invenio Indexer documentation](https://invenio-indexer.readthedocs.io/en/latest/) — record indexing and customization concepts.
- Local evidence: root `pyproject.toml`, `uv.lock`, `docker-services.yml`, `invenio.cfg`, `site/cds_rdm/api.py`, `site/cds_rdm/custom_fields/meeting.py`, and harvester fixtures.

### Search and extraction alternatives

- [OpenSearch ingest-attachment plugin](https://docs.opensearch.org/latest/install-and-configure/additional-plugins/ingest-attachment-plugin/) — Tika-backed formats, Base64 input, output fields, extraction character limit, and pipeline setup.
- [INSPIRE full-text search user announcement](https://blog.inspirehep.net/2022/08/full-text-search/) and [search guide](https://help.inspirehep.net/knowledge-base/inspire-paper-search) — visible query syntax/use case; contact INSPIRE directly for implementation and operations lessons.
- [Tantivy project](https://github.com/quickwit-oss/tantivy) — Rust full-text library capabilities and explicit note that distributed search is out of scope.
- [Quickwit architecture](https://quickwit.io/docs/overview/architecture) and [querying](https://quickwit.io/docs/overview/concepts/querying) — distributed search service model, storage, splits, and query execution.
- [PostgreSQL text-search introduction](https://www.postgresql.org/docs/current/textsearch-intro.html) — `tsvector`/`tsquery`, linguistic normalization, matching, and ranking fundamentals.

## Bottom line

Your immediate deliverable is a **comparative upstream evaluation and presentation**. The most grounded starting point is an async, pluggable extraction stage and a controlled comparison between content in the existing record index and a separate OpenSearch content index. That targets the real tradeoff surfaced by upstream—simplicity and integrated permissions versus index size/migration isolation—without prematurely introducing another search engine. Tantivy is worth explaining, but Quickwit is the relevant deployable alternative; neither should be recommended solely from benchmark claims. The remaining decisions include module ownership and boundaries, and depend especially on generic-versus-RDM-specific responsibilities, INSPIRE’s experience, permission guarantees, and measurements on representative CDS-like files.
