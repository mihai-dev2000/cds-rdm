# CDS-RDM's `search` service and the full-text-search issue

This note explains the Docker service shown as `cds-rdm-search-1`, what CDS-RDM currently uses it for, and how that relates to the full-text feature in issue #756. It distinguishes the **OpenSearch service/cluster** from the **indexes inside it** and from the **application code that extracts and searches content**.

## Short answer

- `cds-rdm-search-1` is the OpenSearch **container** started for this Compose project. In the Compose files, its service name is `search`; the container name is generated from the Compose project and service name.
- CDS-RDM already uses this OpenSearch service for ordinary search over indexed RDM records and other application data. OpenSearch is a search-optimized copy/index, not the authoritative record database or file storage.
- The running service can be reused for a full-text feature, but it does **not** currently extract text from uploaded files. The checked-in Docker configuration uses the standard OpenSearch image and does not configure the attachment-extraction plugin.
- Issue #756 does **not** prescribe this particular local container, nor does it prescribe putting full text in the existing record index. The evaluation compares two OpenSearch layouts: add text to the normal record index (Option A), or create a separate logical content index (Option B). Either can live in the same OpenSearch cluster; a second cluster is not automatically required.

---

## 1. What is `cds-rdm-search-1` used for?

OpenSearch stores JSON search documents and builds indexes that let the application find matching documents quickly. It can do text matching, filtering, sorting, and relevance scoring. CDS-RDM's application asks OpenSearch to index records and other data, then asks it to find matching results.

It is helpful to distinguish these three levels:

| Term | Meaning here |
|---|---|
| **OpenSearch** | The search software/engine. |
| **`search` service / `cds-rdm-search-1`** | The Docker Compose service/container running an OpenSearch node. The app connects to it at `search:9200` inside the Compose network. |
| **Index** | A logical collection of search documents inside that OpenSearch node/cluster, with a mapping and an alias. There are multiple indexes in one service. |

The running container is therefore not itself “the record index.” It hosts multiple logical indexes. In Docker Compose, the `search` service is defined in `docker-services.yml`; the development setup runs `opensearchproject/opensearch:3.2.0`. The `app` service is configured with `INVENIO_SEARCH_HOSTS=['search:9200']`; the UI/API/worker in `docker-compose.full.yml` extend that app configuration. OpenSearch Dashboards is another client that points to the same node at `http://search:9200`; Dashboards is not the search engine and is not the CDS-RDM search page.

### OpenSearch is not the source of truth

The normal roles are:

- PostgreSQL and Invenio services hold the application’s record data and metadata.
- Configured file storage holds uploaded file bytes.
- OpenSearch holds derived, search-oriented documents so queries are fast.
- Invenio’s services apply application behavior and permissions around search and returned records.

If an OpenSearch index is rebuilt, its documents should be recreated from authoritative application data and any required processing pipeline. OpenSearch does not replace PostgreSQL or read uploaded files just because they are attached to a record.

---

## 2. Does issue #756 want full text in this particular OpenSearch instance?

**The issue concerns making text from deposited files searchable; it does not require using the local `cds-rdm-search-1` container or name a specific index layout.** The issue/evaluation context is about assessing a feature and its architecture, not simply turning on a setting in this Docker service.

There are two different reuse questions:

1. **Reuse the OpenSearch technology/deployment?** Plausible. CDS-RDM already runs OpenSearch for search, so it is natural to test full-text search there rather than introducing a new search product immediately.
2. **Reuse the existing RDM record index for the extracted text?** That is specifically **Option A**, and it is only one architecture under consideration. Option B puts extracted content in a separate logical index in OpenSearch.

A separate logical index does **not** mean a second Docker container or a second OpenSearch cluster. It can be another index in the same running service, with its own mapping and lifecycle. Whether production should use the same cluster is a separate capacity, security, and operations decision; this local single-node development cluster is not evidence of production sizing.

The project’s evaluation document favors prototyping a separate full-text index in the existing OpenSearch deployment first, while comparing it with Option A. The detailed Option A plan is a plan for that comparison, not proof that Option A has been selected or that issue #756 mandates it.

---

## 3. What does CDS-RDM currently use this search service for, and should the feature reuse it?

### Current project use

The main flow is approximately:

```text
RDM record/file metadata in Invenio
                 │
                 ▼
         Invenio indexer
                 │
                 ▼
       OpenSearch record index
                 │
       RDM search service/API
                 │
                 ▼
         record search results
```

CDS-RDM’s configuration sets `SEARCH_INDEX_PREFIX = "cds-rdm-"` and extends the RDM `RDM_SEARCH` configuration. The query parser has mappings for metadata terms including `title`, `creator`, `description`, `doi`, `language`, and CERN-specific fields. The search service is also used by other application areas: OpenSearch indices in the local cluster include record/draft, vocabulary, affiliation, names, funder, community, request, audit-log, statistics, and other data. The exact set depends on modules and the current local database/index state.

This is not a claim that every application feature uses the same index. These are distinct indexes hosted by the same OpenSearch service. The `cds-rdm-` prefix is part of the project’s index naming configuration, but the running cluster also has indices using upstream/module naming conventions and older versions.

### What I observed in the running development cluster

I queried the cluster’s index and alias listings and the active RDM record mapping using read-only HTTP requests. At the time of inspection:

- The configured `search` service was running.
- The current CDS RDM published-record alias was `cds-rdm-rdmrecords`; it pointed to a versioned record index (`cds-rdm-rdmrecords-records-record-v7.0.0-...`). That index contained 9 documents at inspection time.
- A CDS RDM draft index was also present and contained 113 documents. Draft indexing is separate from the published-record search path and is not a recommendation to extract draft-file text.
- Other indexes included vocabularies, affiliations, names, funders, communities, requests, and statistics-related data. There were also empty legacy/versioned indexes; their presence does not mean each is currently serving records through the active alias.
- The inspected published-record mapping did **not** define a `fulltext` field. The record mapping uses `dynamic: strict`, so arbitrary new fields should not be assumed to index automatically; a full-text field requires an intentional mapping and document-dumper/indexer change.

Counts and versioned index names are a snapshot of this local Docker instance and can change after test runs, migrations, or reindexing. Do not treat them as production counts.

### Is the same service a good place for the feature?

**For a prototype, reusing the current OpenSearch service is a sensible option.** It is already the application’s search backend, so Option A or Option B can be evaluated without adding a different search product. It may also reduce operational duplication in a real deployment, if capacity and security requirements permit.

But reusing the service is not the same as making the feature work. The application still needs to:

1. Read eligible published files from configured storage.
2. Extract text asynchronously (for example with a Tika worker) and handle unsupported, oversized, encrypted, or corrupt files.
3. Keep extracted text and index entries in sync with replacement, deletion, new versions, embargoes, and access changes.
4. Put the text into a deliberate index/document mapping.
5. Expose a query that returns the expected RDM results and respects permissions.

A separate index must be joined safely to authorized RDM records; a field in the existing record document avoids that cross-index join but increases record-index size and rebuild cost. Those are the important Option A versus Option B tradeoffs.

---

## 4. What exists now versus what the issue wants

| Area | What exists in CDS-RDM now | What the full-text issue is about |
|---|---|---|
| Search engine | OpenSearch is running and backs RDM/application search. | Likely reuse OpenSearch, but the specific engine/deployment is an evaluation decision, not a requirement to use this local container. |
| Searchable record data | RDM record documents include metadata such as title, description, creators, identifiers, and other configured fields. | Make words extracted from uploaded file bodies searchable as well as (or separately from) metadata. |
| File processing | Files are uploaded/managed and may have preview/metadata processing. This is not a general text-extraction-to-search pipeline. | Add a bounded, failure-tolerant extraction workflow; OCR for image-only files is a separate capability/choice. |
| Index placement | The active RDM record index contains record documents; the checked mapping has no `fulltext` field. | Compare Option A (full text in those record documents) with Option B (a separate logical content index). |
| Search query | RDM search parses metadata queries and applies its normal result/service behavior. | Add a way to opt into searching file content without unexpectedly changing default metadata relevance, unless requirements decide otherwise. |
| Permissions | RDM search and record/file services enforce existing access rules. | Ensure restricted or embargoed file text cannot leak via matches, counts, snippets, or content-index joins. |
| User-visible result | Search returns RDM records based on the fields already indexed. | Return the relevant record when a search term appears in an eligible file; decide whether to show snippets or file/page attribution. |
| Operational setup | One local OpenSearch service is configured for development, with security disabled in its development Compose configuration. | Decide extraction workers, text retention, reindexing, index size, query latency, production security/capacity, and recovery procedures. |

### Important: OpenSearch does not automatically extract file text

The current Compose `search` container uses the standard `opensearchproject/opensearch:3.2.0` image. `docker-services.yml` does not install/configure the OpenSearch `ingest-attachment` plugin or an ingest pipeline for uploaded files. Nor does the OpenSearch service know how to enumerate CDS-RDM’s file storage. The project’s evaluation found no general CDS pipeline extracting deposited file text and making it searchable.

So the current system has **search infrastructure**, but not the missing **file-to-text-to-search feature path**. OpenSearch can search text once the application has extracted it and deliberately indexed it; it will not discover PDF contents on its own.

### Conclusion

The issue wants an evaluation/solution for **searching extracted text from files**. Reusing the existing OpenSearch technology is a natural baseline, and the same local service can host a prototype index. The open architectural choice is whether content belongs in the existing RDM record index (Option A) or in a separate logical full-text index (Option B). Neither choice automatically requires another OpenSearch container. The specific running container is a development service, and deploying a complete feature requires extraction, lifecycle synchronization, permissions, mapping, query/API/UI work, and operational limits—not just a change to Docker Compose.

## Repository evidence

- [`docker-services.yml`](docker-services.yml): `search` OpenSearch 3.2.0 service, app connection at `search:9200`, and Dashboards connection.
- [`docker-compose.yml`](docker-compose.yml) and [`docker-compose.full.yml`](docker-compose.full.yml): Compose services that extend the shared service definitions.
- [`invenio.cfg`](invenio.cfg): `SEARCH_INDEX_PREFIX` and `RDM_SEARCH` query-parser configuration.
- [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md): issue #756 context and comparison of same-record-index versus separate-index options.
- [`FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md): detailed proposed plan for Option A only; it does not establish that Option A has been selected.
- Running local OpenSearch: read-only index/alias/mapping inspection performed while the Compose `search` service was running. The index counts above are a point-in-time observation.
