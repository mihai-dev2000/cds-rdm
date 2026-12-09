# OpenSearch Dashboards in CDS-RDM and full-text search

This guide answers two questions: what the `opensearch-dashboards` Docker service is for, and whether CDS-RDM issue #756 requires full-text search to be implemented in the local OpenSearch instance.

## 1. What is OpenSearch Dashboards used for?

**OpenSearch is the search engine; OpenSearch Dashboards is its web interface.** Dashboards is a browser-based tool for people developing or operating the search cluster. It does not replace OpenSearch and is not the CDS-RDM search page.

Typical uses include:

- **Inspecting data:** explore indexed documents, fields, and search results.
- **Testing queries:** use Discover for interactive exploration, or Dev Tools to issue OpenSearch REST requests and Query DSL queries.
- **Inspecting mappings and indexes:** check which indexes exist and how their fields are configured.
- **Visualizing and monitoring data:** create charts and dashboards, and view operational data where configured.
- **Managing search resources:** depending on permissions and configuration, inspect or manage indexes, aliases, templates, and snapshots.

In this repository, `docker-compose.yml` includes the `opensearch-dashboards` service by extending its definition from `docker-services.yml`. That definition:

- runs `opensearchproject/opensearch-dashboards:3.2.0`;
- publishes port `5601` on the host (bound to `127.0.0.1` by default, unless `DOCKER_SERVICES_IP_BIND` is changed);
- points Dashboards at `http://search:9200`, the Compose service name and port for the OpenSearch node;
- disables the Dashboards security plugin for this **development** setup. The OpenSearch service also disables its security plugin in development.

When the local services are running, the UI is normally available at `http://localhost:5601`. Dashboards and the application use the same development OpenSearch service, but Dashboards is only a client/administration interface: it does not automatically extract uploaded files or add full-text search to CDS-RDM.

### A useful developer workflow

Dashboards can help inspect the existing development indexes and experiment with a query. In Dev Tools, read-only requests such as these can help discover what is present:

```http
GET /_cat/indices?v
GET /<index-name>/_mapping
GET /<index-name>/_search
{
  "query": { "match_all": {} },
  "size": 1
}
```

Replace `<index-name>` with an index you have identified. A developer can also create a disposable test index and index sample text to check mappings and full-text queries. Treat writes and index-management commands with care: Dashboards talks to the actual OpenSearch cluster configured for this Compose project, not to a private mock copy. Avoid destructive actions against CDS indexes.

The local configuration disables security for convenience. Do not copy that development setting to a shared or production environment.

## 2. Does issue #756 require full-text search in this OpenSearch instance?

**No specific instance is mandated.** Issue #756 asks for evaluation of full-text search for CDS-RDM and points to upstream discussion #208, a request to speak with INSPIRE about its OpenSearch experience, and Tantivy as an alternative to evaluate. The upstream discussion compares putting extracted content in the record index with keeping it in a separate index. It does not instruct the assignee to implement the feature in this local Docker cluster.

It is useful to separate three things:

1. **The OpenSearch product/engine** — the search technology already backing CDS-RDM metadata search.
2. **An OpenSearch deployment or cluster** — for example, this local, single-node development service, or a separately operated production cluster.
3. **OpenSearch indexes within a cluster** — logical collections of documents. A full-text index can be separate from the metadata index while still living in the same OpenSearch cluster.

The evaluation's preliminary direction is to test whether extracted file text can use OpenSearch, potentially in a **separate logical index**, while comparing that with adding text to the existing record index. If that direction is confirmed, the existing local OpenSearch service could be convenient for a disposable prototype. A separate logical index does **not** itself require a second cluster. But the choice of index layout and module boundaries remains open, and development results do not establish production capacity, security, or architecture.

### What Dashboards can and cannot contribute

**Dashboards can help with experiments:** inspect the current metadata index, review mappings, issue sample full-text queries, and observe the contents of a disposable prototype index. Dev Tools can send OpenSearch API calls directly to the connected cluster.

**Dashboards does not implement the feature.** A working CDS-RDM full-text feature would still require decisions and application functionality for:

- extracting text from uploaded files (Dashboards does not read the files in CDS storage);
- scheduling and tracking extraction, handling failures, and updating content after file changes;
- storing and indexing extracted text in the chosen index;
- exposing a permission-safe query through the Invenio API/service layer;
- integrating the search option and results into the CDS-RDM user interface.

The current Compose definition uses the standard OpenSearch image and does not configure the OpenSearch `ingest-attachment` plugin. Therefore, do not assume the running local cluster can extract PDF or other file text just because Dashboards is running. An attachment plugin could be evaluated separately, but it requires compatible plugin installation and deliberate ingestion design; it is not enabled by this configuration.

## Bottom line

Think of Dashboards as a **developer/operator workbench for the OpenSearch cluster**. The feature under evaluation is **application-level full-text search over extracted file content**. Reusing OpenSearch is a plausible and relatively natural option because CDS-RDM already uses it for metadata search. The local Docker cluster can support a careful prototype, but issue #756 does not require that specific instance, Dashboards itself is not the feature, and no production design should be inferred from the development Compose setup.

## Sources

- Local configuration: [`docker-compose.yml`](docker-compose.yml) and [`docker-services.yml`](docker-services.yml).
- [CDS-RDM issue #756](https://github.com/CERNDocumentServer/cds-rdm/issues/756) — asks for full-text-search evaluation, cites upstream discussion and INSPIRE experience, and lists Tantivy as an alternative to evaluate.
- [Invenio product-RDM discussion #208](https://github.com/inveniosoftware/product-rdm/discussions/208) — discusses extraction, optional full-text search, record index versus separate index, persistence, and access control.
- [OpenSearch Dashboards documentation](https://docs.opensearch.org/latest/dashboards/) — UI uses including data exploration, visualization, dashboards, index management, and snapshots.
- [OpenSearch Dev Tools Console documentation](https://docs.opensearch.org/latest/dashboards/dev-tools/console/) — sending search, Query DSL, and index-management REST API requests from the browser.
