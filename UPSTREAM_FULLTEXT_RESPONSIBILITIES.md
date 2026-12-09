# Upstream full-text indexing: responsibilities and package boundaries

**Status:** architecture proposal for upstream discussion; none of the modules, entry points, or configuration keys below exist in this checkout yet. They are written as exact implementation names and paths, not placeholders, so the proposal can be implemented and reviewed without reopening naming and ownership decisions.

## Recommendation

Implement the **RDM-aware full-text lifecycle in upstream `invenio-rdm-records`**. Keep the existing record metadata index path and `RecordIndexer` unchanged. Treat a file-content document as a different projection with a different key and lifecycle from a record document.

For the first upstream implementation, the file-document writer can use the existing Invenio search client/bulk facilities behind a narrow RDM-owned interface. **Do not add RDM-specific file policy, extraction, or lifecycle behavior to `invenio-indexer`.** Consider a generic lower-level writer API there only if more than one Invenio package has a demonstrated need for the same reusable abstraction.

This gives upstream adopters a supported feature, while keeping responsibilities clear: RDM knows records, files, permissions, publish transitions, and storage; the search backend knows how to write/query search documents; an extractor knows how to turn bytes into text, and each deployment chooses whether that work runs in-process or behind a separate service.

## Why this boundary

The existing `RecordIndexer` is record-oriented. In the installed source for this checkout, `.venv/lib/python3.14/site-packages/invenio_indexer/api.py` has `RecordIndexer.index(record)` and prepares a search document from the record. `.venv/lib/python3.14/site-packages/invenio_records_resources/services/uow.py` supplies `RecordCommitOp`/`RecordIndexOp`, and the RDM service config inherits the record indexer default. This path projects record data into the metadata index; it is not an extraction pipeline or a file-document lifecycle API.

Full-text indexing adds different concepts:

- one content document is attributed to a **record version and file key** (`record_id`, `file_key`), not just a record;
- extraction should happen after publish, when bytes and version identity are stable;
- record metadata access and file access are separate record-level policies (`can_read` and `can_read_files`), so eligibility must evaluate both `access.protection.record` and `access.protection.files`, plus embargo state and hidden file entries;
- changes to access, file membership, embargo, and deletion must update or remove the projection, with reconciliation covering transitions that emit no lifecycle hook;
- content hits must be reauthorized through the record service before snippets or other identifying details are returned.

These concepts are part of RDM’s domain. Putting them into the generic `invenio-indexer` package would couple a general record writer to file services, permissions, extraction policy, and RDM lifecycle semantics. Putting all of it in an individual repository would duplicate behavior between RDM installations and defeat the upstream requirement.

## Responsibility map

| Responsibility | Exact owner | What it does not own |
|---|---|---|
| Publish/delete/restore lifecycle trigger | `FulltextComponent` in `invenio_rdm_records/services/components/fulltext.py` | No parsing or OpenSearch calls in the request thread |
| Eligibility and file discovery | `fulltext_enabled()` and `eligible_file_keys()` in `invenio_rdm_records/services/fulltext/eligibility.py` | No policy inferred from stale fields in the content index |
| Async orchestration and retries | `extract_record_fulltext`, `reindex_record_fulltext`, `delete_record_fulltext`, and `reconcile_fulltext` in `invenio_rdm_records/services/fulltext/tasks.py` | No request blocking; no UI behavior |
| Reading file bytes | `record.files[file_key].open_stream("rb")` in the extraction task, using the RDM `FileRecord` storage abstraction | No hardcoded S3 or local-storage implementation |
| Text extraction | `Extractor` abstract base class, plus `InProcessExtractor` and `ServiceExtractor` templates in `invenio_rdm_records/services/fulltext/extractors/base.py`; a deployment-owned concrete subclass is selected by `RDM_FULLTEXT_EXTRACTOR_CLASS` | No record authorization; no search indexing; no choice of parser or deployment style in the lifecycle code |
| Persisted extraction state | `RDMFulltextFile` in `invenio_rdm_records/records/models.py`, accessed through `FulltextFileRepository` in `invenio_rdm_records/services/fulltext/repository.py` | Not a second source of metadata truth |
| Content document projection | `FulltextIndexer` in `invenio_rdm_records/services/fulltext/indexer.py` | Does not use or modify `RecordIndexer` or the record metadata document |
| Candidate query | `FulltextFilesSearch` in `invenio_rdm_records/services/fulltext/search.py` | Does not expose results to clients |
| Reauthorization, snippets, result assembly | `FulltextService.search()` in `invenio_rdm_records/services/fulltext/service.py`, calling `read_many()`, `RDMRecord.get_record()`, and `files.check_permission(..., "read_files", ...)` | No raw content-index hits, totals, or snippets returned directly |
| REST surface | `FulltextResource` in `invenio_rdm_records/resources/fulltext.py`; route `GET /api/records/fulltext` | No indexing or extraction |
| User interface | `RDMFulltextSearchBarElement`, `RDMFulltextMatch`, and `RDMFulltextResultsListItem` in `invenio_app_rdm/theme/assets/semantic-ui/js/invenio_app_rdm/search/components.js` | Not required for the backend package to function; no indexing |
| Search transport | `invenio_indexer/api.py` unchanged; `RecordIndexer` remains record-only | No RDM file lifecycle rules in `invenio-indexer` |

## Implementation layout: exact files, symbols, and entry points

This is the implementation contract. Every path below is the file that would be added or changed in that project; every class, function, task, entry point, and configuration key is the exact name to use. `invenio-indexer` is deliberately unchanged.

### Ownership by project

| Project | Files added or changed | Public surface | Owns |
|---|---|---|---|
| `invenio-rdm-records` | `services/components/fulltext.py`, `services/fulltext/`, `records/models.py`, `records/mappings/fulltext_templates/`, `resources/fulltext.py`, `resources/args.py`, `resources/config.py`, `resources/__init__.py`, `views.py`, `ext.py`, `config.py`, `cli.py`, `alembic/1794000000_create_rdm_fulltext_file_table.py`, `pyproject.toml` | `FulltextService.search()`; `GET /api/records/fulltext`; `invenio rdm-records fulltext ...`; `RDM_FULLTEXT_*` | Lifecycle, eligibility, extraction, persistence, projection, authorization, result assembly |
| `invenio-app-rdm` | `records_ui/searchapp.py`, `records_ui/templates/semantic-ui/invenio_app_rdm/records/search.html`, `theme/assets/semantic-ui/js/invenio_app_rdm/search/components.js`, `theme/assets/semantic-ui/js/invenio_app_rdm/search/index.js` | Content-search toggle and result rendering | Presentation only; no indexing |
| `invenio-indexer` | None | Existing `RecordIndexer.index()` and `bulk_index()` | Generic record transport only |
| `invenio-search` | None | `current_search.put_templates()`, `build_alias_name()`, `build_index_name()`, `RecordsSearch` | Template registration, prefixing, and search transport |
| `invenio-records-resources` | None | `Service`, `ServiceComponent`, `TaskOp`, `Resource`, `ErrorHandlersMixin` | Generic service, component, unit-of-work, and resource primitives |
| `invenio-celery` | None | `invenio_celery.tasks` entry-point group | Task discovery and execution |
| `invenio-search-ui` | None | Existing `search_app_config()` | React-SearchKit configuration |
| `cds-rdm` (this checkout) | `invenio.cfg`, `site/cds_rdm/fulltext.py`, `site/pyproject.toml`, `site/tests/test_fulltext.py` | Deployment configuration and one concrete extractor subclass | Configuration, extractor choice (for example Docling in-process or a service client), integration test; no copied pipeline |

### `invenio-rdm-records`

```text
invenio_rdm_records/
├── alembic/
│   └── 1794000000_create_rdm_fulltext_file_table.py
├── cli.py
│   └── fulltext group: init, extract, reindex, reconcile, purge, status
├── config.py
│   └── RDM_FULLTEXT_* defaults
├── ext.py
│   ├── init_services(): self.fulltext_service = FulltextService(FulltextServiceConfig.build(app))
│   ├── init_resource(): self.fulltext_resource = FulltextResource(config=..., service=self.fulltext_service)
│   └── init(): registry.register(ext.fulltext_service, service_id="fulltext")
├── records/
│   ├── models.py
│   │   ├── FulltextFileStatus(str, Enum)
│   │   └── RDMFulltextFile(db.Model, Timestamp)
│   └── mappings/
│       ├── __init__.py
│       │   └── fulltext_templates() -> list[str]
│       └── fulltext_templates/
│           ├── __init__.py
│           ├── os-v2/fulltext-files/v1.0.0.json
│           └── v7/fulltext-files/v1.0.0.json
├── resources/
│   ├── __init__.py
│   │   └── exports FulltextResource, FulltextResourceConfig
│   ├── args.py
│   │   └── FulltextSearchRequestArgsSchema(RDMSearchRequestArgsSchema; q required)
│   ├── config.py
│   │   └── FulltextResourceConfig(ResourceConfig)
│   └── fulltext.py
│       └── FulltextResource(ErrorHandlersMixin, Resource).search()
├── services/
│   ├── components/
│   │   ├── __init__.py
│   │   │   └── DefaultRecordsComponents += [FulltextComponent]
│   │   └── fulltext.py
│   │       └── FulltextComponent(ServiceComponent)
│   └── fulltext/
│       ├── __init__.py
│       ├── config.py
│       │   └── FulltextServiceConfig(ServiceConfig)
│       ├── eligibility.py
│       │   ├── fulltext_enabled() -> bool
│       │   └── eligible_file_keys(record) -> list[str]
│       ├── extractors/
│       │   ├── __init__.py
│       │   │   └── get_extractor() -> Extractor
│       │   ├── base.py
│       │   │   ├── ExtractResult(frozen dataclass)
│       │   │   ├── Extractor(ABC)
│       │   │   ├── InProcessExtractor(Extractor, ABC)
│       │   │   ├── ServiceExtractor(Extractor, ABC)
│       │   │   └── ExtractorError, UnsupportedMimetype
│       │   └── text.py
│       │       └── PlainTextExtractor(InProcessExtractor)
│       ├── indexer.py
│       │   └── FulltextIndexer
│       ├── repository.py
│       │   └── FulltextFileRepository
│       ├── results.py
│       │   ├── FulltextHit
│       │   └── FulltextResultList
│       ├── search.py
│       │   └── FulltextFilesSearch(RecordsSearch)
│       ├── service.py
│       │   └── FulltextService(Service)
│       └── tasks.py
│           ├── extract_record_fulltext(record_id)
│           ├── reindex_record_fulltext(record_id)
│           ├── delete_record_fulltext(record_id)
│           └── reconcile_fulltext(limit=500)
└── views.py
    └── create_fulltext_bp(app)
```

No `invenio_db.models` entry point is added: `RDMFulltextFile` lives in the module already registered as `invenio_rdm_records = invenio_rdm_records.records.models`. No `invenio_db.alembic` entry point is added either: the migration lives in the existing `invenio_rdm_records/alembic/` revision directory. The new entry points are:

```toml
# invenio-rdm-records/pyproject.toml
[project.entry-points."invenio_base.api_blueprints"]
invenio_rdm_fulltext = "invenio_rdm_records.views:create_fulltext_bp"

[project.entry-points."invenio_celery.tasks"]
invenio_rdm_records_fulltext = "invenio_rdm_records.services.fulltext.tasks"

[project.entry-points."invenio_search.templates"]
invenio_rdm_records_fulltext = "invenio_rdm_records.records.mappings:fulltext_templates"
```

`fulltext_templates()` returns `["invenio_rdm_records.records.mappings.fulltext_templates"]`. `invenio_search` appends the distribution-specific subfolder (`os-v2` or `v7`) to the returned module, so `fulltext_templates/__init__.py` is required; the JSON files live one level below it. The path `fulltext-files/v1.0.0.json` produces the template name `fulltext-files-v1.0.0`, and the prefix is applied to that name by `invenio_search`, so the installed template is `cds-rdm-fulltext-files-v1.0.0`. The body uses the same legacy `PUT _template` shape as the existing RDM mappings: `settings`, `mappings`, and `aliases` at the top level, with the template name acting as the index pattern.

```json
{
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
  "aliases": {
    "__SEARCH_INDEX_PREFIX__fulltext-files": {}
  }
}
```

With CDS `SEARCH_INDEX_PREFIX = "cds-rdm-"`, the physical index is `cds-rdm-fulltext-files-v1.0.0` and the queried alias is `cds-rdm-fulltext-files`. The index is created by `invenio rdm-records fulltext init`, not by `invenio index init`, because `invenio index init` creates indexes only from `invenio_search.mappings`. `fulltext init` calls `current_search.put_templates()`, then for `index = current_app.config["RDM_FULLTEXT_INDEX"]` creates `build_index_name(index, suffix="v1.0.0")` with `ignore=400` and ensures `build_alias_name(index)` with `put_alias(..., ignore=400)`. The installed `cds-rdm-fulltext-files-v1.0.0` template supplies the settings and mappings. Re-running the command updates the template, treats an existing index as success, and repairs a missing alias.

Exact configuration in `invenio_rdm_records/config.py`:

```python
RDM_FULLTEXT_ENABLED = False
RDM_FULLTEXT_INDEX = "fulltext-files"
RDM_FULLTEXT_EXTRACTOR_CLASS = None
RDM_FULLTEXT_EXTRACTOR_OPTIONS = {}
RDM_FULLTEXT_MAX_FILE_BYTES = 50 * 1024 * 1024
RDM_FULLTEXT_MAX_CHARS_PER_FILE = 200_000
RDM_FULLTEXT_MAX_CHARS_PER_RECORD = 1_000_000
RDM_FULLTEXT_MAX_CANDIDATES = 200
RDM_FULLTEXT_MIMETYPES = frozenset({
    "application/pdf",
    "text/plain",
    "text/csv",
    "text/html",
    "application/msword",
    "application/rtf",
    "application/epub+zip",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
})
```

`RDM_FULLTEXT_*` is picked up automatically by `InvenioRDMRecords.init_config()`, which copies every key in `invenio_rdm_records/config.py` that starts with `RDM_`.

`RDM_FULLTEXT_EXTRACTOR_CLASS` is either a class object or a dotted import string. `get_extractor()` resolves it with `invenio_base.utils.load_or_import_from_config("RDM_FULLTEXT_EXTRACTOR_CLASS")` and passes `RDM_FULLTEXT_EXTRACTOR_OPTIONS` as keyword arguments. There is deliberately no built-in PDF or office parser: the upstream package ships only `PlainTextExtractor` for `text/plain` and `text/csv`, which keeps tests and text-only deployments runnable. Enabling the feature with `RDM_FULLTEXT_EXTRACTOR_CLASS = None` raises `ExtractorConfigurationError` in the task instead of silently skipping files. The lifecycle, repository, and projector never import a concrete parser.

Exact service and resource configuration:

```python
# services/fulltext/config.py
class FulltextServiceConfig(ServiceConfig):
    service_id = "fulltext"
    max_candidates = FromConfig("RDM_FULLTEXT_MAX_CANDIDATES", default=200)

# resources/args.py
class FulltextSearchRequestArgsSchema(RDMSearchRequestArgsSchema):
    q = fields.Str(required=True)

# resources/config.py
class FulltextResourceConfig(ResourceConfig):
    blueprint_name = "invenio_rdm_records_fulltext"
    url_prefix = "/records"
    routes = {"search": "/fulltext"}
    request_search_args = FulltextSearchRequestArgsSchema
    response_handlers = {"application/json": ResponseHandler(JSONSerializer())}

# resources/fulltext.py
class FulltextResource(ErrorHandlersMixin, Resource):
    def __init__(self, config, service):
        super().__init__(config)
        self.service = service

    def create_url_rules(self):
        return [route("GET", self.config.routes["search"], self.search)]

    @request_search_args
    def search(self):
        args = resource_requestctx.args
        return self.service.search(
            g.identity,
            args["q"],
            args.get("page", 1),
            args.get("size", 20),
        ).to_dict(), 200

# ext.py
self.fulltext_service = FulltextService(FulltextServiceConfig.build(app))
self.fulltext_resource = FulltextResource(
    config=FulltextResourceConfig.build(app),
    service=self.fulltext_service,
)
# init(), after app.extensions["invenio-rdm-records"] is available:
app.extensions["invenio-records-resources"].registry.register(
    app.extensions["invenio-rdm-records"].fulltext_service,
    service_id="fulltext",
)

# views.py
def create_fulltext_bp(app):
    return app.extensions["invenio-rdm-records"].fulltext_resource.as_blueprint()
```

### Exact storage model

`RDMFulltextFile` is the only durable extraction record. Its table is `rdm_fulltext_file`, with one row per `(record_id, file_key)`, where `record_id` is the version-specific RDM record UUID, and the following columns:

| Column | Type / constraint |
|---|---|
| `id` | UUID primary key |
| `record_id` | UUID, indexed, not null |
| `file_key` | `String(255)`, not null |
| `checksum` | `String(255)`, not null |
| `status` | `FulltextFileStatus`, not null |
| `content` | `Text`, nullable |
| `char_count` | `Integer`, not null, default `0` |
| `truncated` | `Boolean`, not null, default `False` |
| `extractor` | `String(64)`, not null |
| `extractor_version` | `String(64)`, not null |
| `error` | `Text`, nullable |
| `attempts` | `Integer`, not null, default `0` |
| `extracted_at` | `DateTime`, nullable |
| `indexed_at` | `DateTime`, nullable |
| `created`, `updated` | timestamp mixin columns |

Unique constraint `uq_rdm_fulltext_file_record_file` on `(record_id, file_key)`; indexes on `record_id` and `status`. `FulltextFileStatus` has exactly these members: `PENDING`, `PROCESSING`, `INDEXED`, `SKIPPED_RESTRICTED`, `SKIPPED_UNSUPPORTED`, `FAILED`.

`FulltextFileRepository` exposes only the persistence operations the pipeline needs:

```python
class FulltextFileRepository:
    @classmethod
    def upsert(cls, record_id, file_key, **values) -> RDMFulltextFile: ...
    @classmethod
    def get_for_record(cls, record_id) -> list[RDMFulltextFile]: ...
    @classmethod
    def get_indexable(cls, record_id) -> list[RDMFulltextFile]: ...
    @classmethod
    def delete_for_record(cls, record_id) -> int: ...
    @classmethod
    def iter_by_status(cls, status, limit=500) -> list[RDMFulltextFile]: ...
```

### Exact component and task contracts

`FulltextComponent` is appended last to `DefaultRecordsComponents` in `services/components/__init__.py`. It has exactly these hooks:

```python
class FulltextComponent(ServiceComponent):
    def publish(self, identity, draft=None, record=None, **kwargs):
        if fulltext_enabled():
            self.uow.register(TaskOp(extract_record_fulltext, str(record.id)))

    def delete_record(self, identity, data=None, record=None, **kwargs):
        if fulltext_enabled():
            self.uow.register(TaskOp(delete_record_fulltext, str(record.id)))

    def restore_record(self, identity, data=None, record=None, **kwargs):
        if fulltext_enabled():
            self.uow.register(TaskOp(extract_record_fulltext, str(record.id)))
```

`TaskOp` runs after the transaction commits, so `extract_record_fulltext` always sees the published record and its committed file entries. No draft hook is implemented, deliberately.

`fulltext_enabled()` is exactly `bool(current_app.config["RDM_FULLTEXT_ENABLED"])`. `eligible_file_keys(record)` is the exact eligibility predicate for this RDM version. Both record and file visibility are record-level settings (`access.protection.record` and `access.protection.files`), not independent per-file flags, so the function returns keys only when all of the following hold:

```python
record.files.enabled
record.access.protection.record == "public"
record.access.protection.files == "public"
not record.access.embargo.active
```

Files whose entry marks them hidden (`record.files.entries[key].access.hidden`) are excluded. Because this RDM version has no independent per-file public/restricted flag, the four record-level checks above are the complete eligibility policy for uploaded files.

`extract_record_fulltext(record_id)` is idempotent per `(record_id, file_key, checksum, extractor_version)`. It re-fetches `RDMRecord.get_record(record_id)`, recomputes eligibility, skips unchanged `INDEXED` rows, reads bytes with `record.files[file_key].open_stream("rb")`, calls the configured `Extractor`, persists each row independently, and calls `FulltextIndexer.index_rows()` once for the record. `reindex_record_fulltext(record_id)` projects persisted `INDEXED` rows without extracting. `delete_record_fulltext(record_id)` removes content documents and rows. `reconcile_fulltext(limit=500)` compares current eligibility, file keys, and checksums against persisted rows and the content index, then repairs or deletes stale documents.

### Exact projector and search contracts

```python
class FulltextIndexer:
    def __init__(self, client=None): ...
    @staticmethod
    def document_id(record_id, file_key) -> str: ...       # f"{record_id}:{file_key}"
    def document(self, row: RDMFulltextFile) -> dict: ...
    def index_rows(self, rows: list[RDMFulltextFile]) -> None: ...
    def delete_record(self, record_id) -> None: ...
    def delete_files(self, record_id, file_keys: list[str]) -> None: ...
```

The document has exactly `record_id`, `file_key`, `checksum`, `content`, `char_count`, `truncated`, `extractor`, `extractor_version`, and `indexed_at`. It never contains title, creators, communities, permissions, grants, file size, or download URLs. The write target is `build_alias_name(current_app.config["RDM_FULLTEXT_INDEX"])`; `index_rows()` uses one bulk request per record with `refresh=False`, and deletion uses `delete_by_query` on `record_id` with `refresh=False`. The class does not import `RecordIndexer` and does not use the record dumper.

```python
class FulltextFilesSearch(RecordsSearch):
    def __init__(self, **kwargs):
        kwargs.setdefault("index", current_app.config["RDM_FULLTEXT_INDEX"])
        super().__init__(**kwargs)

class FulltextService(Service):
    def search(self, identity, q: str, page: int = 1, size: int = 20) -> FulltextResultList: ...
```

`FulltextService.search()` performs the three phases in one call. Its candidate query is exactly:

```python
search = (
    FulltextFilesSearch()
    .query("match", content=q)
    .collapse(field="record_id")
    .source(False)
    .extra(size=self.config.max_candidates)
)
response = search.execute()
candidates = [hit.meta.id.split(":", 1) for hit in response]  # (record_id, file_key)
```

Collapsing on `record_id` returns one candidate record with its best-scoring file, so a record with several matching files is not counted or displayed twice. It authorizes all candidates up to `RDM_FULLTEXT_MAX_CANDIDATES`, so the returned `hits.total` is the authorized count within that cap, not the raw candidate count. It authorizes record metadata through `current_rdm_records_service.read_many(identity, ids, fields=[...])` and indexes the returned `RecordList.hits` dicts by their `id` (the internal UUID). For each candidate it then loads `record = RDMRecord.get_record(record_id)`, drops the candidate if `file_key not in record.files`, and requires `current_rdm_records_service.files.check_permission(identity, "read_files", record=record, file_key=file_key)`. It preserves content order and fetches snippets only for the fully authorized page. `FulltextHit` serializes to exactly `id` (the record PID, `record.pid.pid_value`), `metadata`, `matched_file`, and `snippet`; `FulltextResultList.to_dict()` returns `{"hits": {"hits": [...], "total": ...}}` with the authorized total. Raw scores, file keys other than `matched_file`, and candidate counts are not exposed. `FulltextResource.search()` returns `self.service.search(...).to_dict(), 200`.

### `invenio-app-rdm`

```text
invenio_app_rdm/
├── records_ui/
│   ├── searchapp.py
│   │   └── search_app_context(): add "search_app_rdm_fulltext_config"
│   └── templates/semantic-ui/invenio_app_rdm/records/search.html
│       └── select the fulltext config when request.args["content"] == "1"
└── theme/assets/semantic-ui/js/invenio_app_rdm/search/
    ├── components.js
    │   ├── RDMFulltextSearchBarElement
    │   ├── RDMFulltextMatch
    │   └── RDMFulltextResultsListItem
    └── index.js
        ├── `${appName}.SearchBar.element` -> RDMFulltextSearchBarElement
        └── `${appName}.ResultsList.item` -> RDMFulltextResultsListItem
```

The exact config entry is:

```python
"search_app_rdm_fulltext_config": partial(
    search_app_config,
    "RDM_SEARCH",
    {},
    current_app.config["RDM_SORT_OPTIONS"],
    "/api/records/fulltext",
    {"Accept": "application/json"},
    pagination_options=(10, 20),
),
```

and the exact template branch is:

```jinja
{% set search_config = search_app_rdm_fulltext_config if request.args.get("content") == "1" else search_app_rdm_config %}
<div data-invenio-search-config='{{ search_config(app_id="InvenioAppRdm.Search") | tojson }}'></div>
```

The UI consumes `GET /api/records/fulltext?q=...&page=...&size=...`; each hit has exactly `id`, `metadata`, `matched_file`, and `snippet`. It does not query OpenSearch, hold candidate IDs, or decide authorization. Content mode is a URL state (`?content=1`), not a separate page or a second search app; the rest of the search app continues to call `/api/records` unchanged.

### `invenio-indexer`

No file is added or changed. `RecordIndexer` remains the record-document writer, and this feature does not pass file documents through it or add RDM policy to the generic package. A generic bulk writer remains a possible later upstream abstraction, but it is not part of this layout.

### `cds-rdm` (this checkout)

```text
invenio.cfg
  RDM_FULLTEXT_ENABLED = False
  RDM_FULLTEXT_INDEX = "fulltext-files"
  RDM_FULLTEXT_EXTRACTOR_CLASS = "cds_rdm.fulltext:DoclingExtractor"
  RDM_FULLTEXT_EXTRACTOR_OPTIONS = {}
  # SEARCH_INDEX_PREFIX = "cds-rdm-" already exists

site/cds_rdm/fulltext.py
  DoclingExtractor(InProcessExtractor)

site/pyproject.toml
  docling dependency in the application image, not in invenio-rdm-records

site/tests/test_fulltext.py
  config wiring, alias prefix, disabled-by-default behavior
```

CDS owns no `fulltext` Python package, component, task, model, or indexer. Its job is to enable the upstream feature, select one concrete extractor subclass, and assert the prefixed alias in an integration test. The canonical lifecycle and projection code stays in `invenio-rdm-records`.

The example uses Docling in-process. If CDS later runs `docling-serve` or another extraction service, the only change is to point `RDM_FULLTEXT_EXTRACTOR_CLASS` at a service-backed subclass such as `HttpTextExtractor` (or a Docling Serve client) and supply its options; the upstream task, repository, and projector do not change. Docling is a CDS deployment choice here, not an upstream default and not part of the contract.

## End-to-end flow

```text
RDM publish
        │
        ▼
FulltextComponent.publish()
  - fulltext_enabled()
  - capture str(record.id)
        │
        └── uow.register(TaskOp(extract_record_fulltext, record_id))
                    │ transaction commits
                    ▼
          extract_record_fulltext(record_id)
                    │
        RDMRecord.get_record(record_id)
        eligible_file_keys(record)
                    │
        record.files[file_key].open_stream("rb")
                    ▼
        get_extractor().extract(stream, ...)
       bytes ──► ExtractResult
                    │
        FulltextFileRepository.upsert()
        status, checksum, extractor_version
                    ▼
             FulltextIndexer.index_rows()
   one document per record_id + file_key
                    │
                    ▼
    alias fulltext-files (cds-rdm-fulltext-files)

Search request with content mode enabled:
 GET /api/records/fulltext
        ──► FulltextService.search()
        ──► FulltextFilesSearch (IDs + file keys; no _source, no highlight)
        ──► current_rdm_records_service.read_many(identity, ids)
        ──► RDMRecord.get_record(record_uuid)
        ──► files.check_permission(identity, "read_files", record=record, file_key=file_key)
        ──► snippets only for the fully authorized result page
        ──► authorized hits + authorized total
```

In this RDM version record metadata and files have separate record-level policies: `read_many()` checks `can_read` (`access.protection.record`), while `files.check_permission(..., "read_files", ...)` checks `can_read_files` (`access.protection.files`). Both checks are required. There is no per-file ACL, so the file check is per `(record_id, file_key)` but its policy is record-level. A candidate that fails either check, or whose file key no longer exists, is dropped before any text-bearing field is fetched.

## Component contracts

### 1. Lifecycle component

`FulltextComponent` in `invenio_rdm_records/services/components/fulltext.py` observes publish, record deletion, and record restore. It evaluates `fulltext_enabled()` and registers exactly one task per lifecycle action. It does not download files, call a parser, or write to OpenSearch while servicing the request.

```python
class FulltextComponent(ServiceComponent):
    def publish(self, identity, draft=None, record=None, **kwargs):
        if fulltext_enabled():
            self.uow.register(TaskOp(extract_record_fulltext, str(record.id)))

    def delete_record(self, identity, data=None, record=None, **kwargs):
        if fulltext_enabled():
            self.uow.register(TaskOp(delete_record_fulltext, str(record.id)))

    def restore_record(self, identity, data=None, record=None, **kwargs):
        if fulltext_enabled():
            self.uow.register(TaskOp(extract_record_fulltext, str(record.id)))
```

File membership, file replacement, embargo expiry, and access changes that do not emit one of these hooks are repaired by `reconcile_fulltext()`. That job compares the current record, `eligible_file_keys()`, persisted checksums, and content documents; it is not optional cleanup.

### 2. Eligibility and task

`eligible_file_keys(record)` checks `record.files.enabled`, `record.access.protection.record == "public"`, `record.access.protection.files == "public"`, and `not record.access.embargo.active`, then returns the non-hidden file keys. `extract_record_fulltext()` re-loads the current record rather than trusting the publish-time snapshot, so a record that became restricted between commit and execution is not indexed.

The task is idempotent by `(record_id, file_key, checksum, extractor_version)`. It commits each file row independently, retries transient storage or extractor-service errors, and gives unsupported, encrypted, or malformed files a terminal `SKIPPED_UNSUPPORTED` or `FAILED` status without blocking publish. No draft text is ever written to the content index.

### 3. Extractor abstraction

`Extractor` in `invenio_rdm_records/services/fulltext/extractors/base.py` is an **abstract base class**, not a protocol and not a named registry. It owns only the invariant every implementation shares: bound the input, call the subclass, truncate to the configured character limit, and return `ExtractResult(content, char_count, truncated, extractor, extractor_version)`. It does not know record visibility, file keys, or OpenSearch.

Two intermediate bases encode the deployment style:

- `InProcessExtractor`: the subclass implements `_parse(data, *, filename, mimetype)` and the parser runs inside the Celery worker.
- `ServiceExtractor`: the subclass implements `_call_service(data, *, filename, mimetype)`; the base holds `url` and `timeout`, and the parser runs in a separate service.

A deployment may also subclass `Extractor` directly if neither template fits. `get_extractor()` is the only selection point: it resolves `RDM_FULLTEXT_EXTRACTOR_CLASS` with `load_or_import_from_config()` and constructs it with `RDM_FULLTEXT_EXTRACTOR_OPTIONS`. The extraction task calls `get_extractor()` once per record and reuses that instance for every file. No lifecycle, repository, or projector code imports a concrete extractor.

```python
# services/fulltext/extractors/base.py
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import BinaryIO, ClassVar

from flask import current_app

@dataclass(frozen=True)
class ExtractResult:
    content: str
    char_count: int
    truncated: bool
    extractor: str
    extractor_version: str

class ExtractorError(Exception): ...
class ExtractorConfigurationError(ExtractorError): ...
class UnsupportedMimetype(ExtractorError): ...

class Extractor(ABC):
    name: ClassVar[str]
    version: ClassVar[str] = "1"

    def __init__(self, *, max_bytes: int | None = None, max_chars: int | None = None):
        self.max_bytes = max_bytes or current_app.config["RDM_FULLTEXT_MAX_FILE_BYTES"]
        self.max_chars = max_chars or current_app.config["RDM_FULLTEXT_MAX_CHARS_PER_FILE"]

    def extract(self, stream: BinaryIO, *, filename: str, mimetype: str) -> ExtractResult:
        data = stream.read(self.max_bytes + 1)
        if len(data) > self.max_bytes:
            raise ExtractorError("file exceeds RDM_FULLTEXT_MAX_FILE_BYTES")
        text = self._extract(data, filename=filename, mimetype=mimetype)
        content = text[: self.max_chars]
        return ExtractResult(
            content=content,
            char_count=len(content),
            truncated=len(text) > len(content),
            extractor=self.name,
            extractor_version=self.version,
        )

    @abstractmethod
    def _extract(self, data: bytes, *, filename: str, mimetype: str) -> str:
        """Return text for already-bounded bytes."""

class InProcessExtractor(Extractor, ABC):
    @abstractmethod
    def _parse(self, data: bytes, *, filename: str, mimetype: str) -> str: ...

    def _extract(self, data, *, filename, mimetype):
        return self._parse(data, filename=filename, mimetype=mimetype)

class ServiceExtractor(Extractor, ABC):
    def __init__(self, *, url: str, timeout: int = 120, **kwargs):
        super().__init__(**kwargs)
        self.url = url.rstrip("/")
        self.timeout = timeout

    @abstractmethod
    def _call_service(self, data: bytes, *, filename: str, mimetype: str) -> str: ...

    def _extract(self, data, *, filename, mimetype):
        return self._call_service(data, filename=filename, mimetype=mimetype)

# services/fulltext/extractors/__init__.py
from flask import current_app
from invenio_base.utils import load_or_import_from_config

def get_extractor() -> Extractor:
    cls = load_or_import_from_config("RDM_FULLTEXT_EXTRACTOR_CLASS")
    if cls is None:
        raise ExtractorConfigurationError("RDM_FULLTEXT_EXTRACTOR_CLASS is not set")
    options = current_app.config.get("RDM_FULLTEXT_EXTRACTOR_OPTIONS") or {}
    return cls(**options)
```

`PlainTextExtractor(InProcessExtractor)` in `extractors/text.py` handles `text/plain` and `text/csv` and raises `UnsupportedMimetype` for everything else. It is the only concrete extractor shipped upstream; it keeps tests and text-only deployments runnable without choosing a PDF or office parser.

Example in-process subclass for CDS, using Docling:

```python
# site/cds_rdm/fulltext.py
from io import BytesIO

from docling.datamodel.base_models import DocumentStream
from docling.document_converter import DocumentConverter
from invenio_rdm_records.services.fulltext.extractors.base import InProcessExtractor

class DoclingExtractor(InProcessExtractor):
    name = "docling"
    version = "1"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._converter = DocumentConverter()

    def _parse(self, data, *, filename, mimetype):
        result = self._converter.convert(
            DocumentStream(name=filename, stream=BytesIO(data))
        )
        return result.document.export_to_markdown()
```

Example service-backed subclass. The HTTP shape is illustrative; a Docling Serve client or another extraction service implements the same `_call_service()` hook against its own API:

```python
# site/cds_rdm/fulltext.py
import requests
from invenio_rdm_records.services.fulltext.extractors.base import ServiceExtractor

class HttpTextExtractor(ServiceExtractor):
    name = "http-text"
    version = "1"

    def _call_service(self, data, *, filename, mimetype):
        response = requests.post(
            self.url,
            files={"file": (filename, data, mimetype)},
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json()["text"]
```

The task treats `UnsupportedMimetype` as `SKIPPED_UNSUPPORTED`, other `ExtractorError` instances as retryable or terminal according to the task policy, and an unset or invalid `RDM_FULLTEXT_EXTRACTOR_CLASS` as a deployment error. The lifecycle code never needs to know whether the concrete implementation is local or remote.

### 4. Content projector / writer

`FulltextIndexer` owns the separate `fulltext-files` projection. Its document identity is `document_id(record_id, file_key) == f"{record_id}:{file_key}"`; it performs bulk writes, deterministic overwrite on file replacement, and deletion by record or file key. It uses `current_search_client` through `build_alias_name(RDM_FULLTEXT_INDEX)` and does not import `RecordIndexer` or the record dumper.

`invenio-indexer` is not changed. If upstream later wants a generic writer, it should be a backend-only class accepting already-formed documents, with no import of RDM services and no RDM permission rules.

### 5. Search authorization and result service

`FulltextService.search()` in `invenio_rdm_records/services/fulltext/service.py` is the only content-search entry point. It queries `FulltextFilesSearch` for candidate IDs, scores, and file keys with `_source: false` and no highlight; authorizes record metadata through `current_rdm_records_service.read_many(identity, ids, fields=[...])`; loads each candidate with `RDMRecord.get_record(record_id)`; checks `file_key in record.files`; and calls `current_rdm_records_service.files.check_permission(identity, "read_files", record=record, file_key=file_key)`; preserves content order; and only then fetches snippets for the fully authorized page. `FulltextResource` exposes it at `GET /api/records/fulltext`.

Failed authorization drops the candidate without a distinguishable disclosure. If the same record has a separately authorized metadata match through the normal `/api/records` path, that result is unaffected. The content index is an internal projection: no raw hits, candidate counts, facets, file names for dropped records, or distinguishable errors are returned.

## Lifecycle and consistency rules

- **Publish:** enqueue post-commit extraction and projection only for eligible published versions.
- **Access restricted / embargo begins / file removed / record deleted:** remove affected documents promptly. Only deletion and restore have lifecycle hooks; restriction, embargo expiry, and file replacement are repaired by `reconcile_fulltext()`. Until repair completes, `read_many()` and `files.check_permission(..., "read_files", ...)` already deny candidates that are no longer readable.
- **New version:** index that version’s file documents under its version-specific record ID; apply the product’s explicit old-version search policy.
- **File replacement:** checksum changes cause re-extraction and deterministic overwrite; removed file keys are deleted.
- **Backfill and repair:** invoke the same eligibility and task/projector code as live events; operations are bounded, resumable, and idempotent.
- **Search:** always reauthorize the current record through `read_many()` and the matched file through `files.check_permission(..., "read_files", ...)` before revealing content-derived information.

## Upstream implementation sequence

1. Agree the public API, support boundary, defaults, and whether durable extracted text belongs in this package or another shared package.
2. Implement `FulltextComponent`, `eligible_file_keys()`, `extract_record_fulltext()`, and `FileRecord.open_stream()` reads; keep extraction and indexing behind explicit interfaces.
3. Implement the `fulltext-files` projection with `FulltextIndexer` and `reconcile_fulltext()` without modifying the record metadata index.
4. Add `FulltextService.search()` and `FulltextResource`; reauthorize metadata with `read_many()` and the matched file with `files.check_permission(..., "read_files", ...)` before retrieving snippets or totals.
5. Add tests for public records, restricted metadata, restricted files, embargoed records, hidden files, record or file restriction after indexing, deletion, file replacement, stale queued tasks, grant changes, and default metadata search remaining unchanged.
6. Integrate in CDS by configuring upstream features, then add UI support in the appropriate application layer.

## Existing code references in this checkout

These are framework sources installed in the local virtual environment, not upstream files modified by this proposal:

- `invenio-indexer/api.py` — `RecordIndexer` implementation.
- `invenio-records-resources/services/uow.py` — record index unit-of-work operations.
- `invenio-records-resources/services/records/service.py` — service/indexer construction.
- `invenio-rdm-records/services/config.py` — RDM service configuration inheriting record-service defaults.
- `site/cds_rdm/components.py` — local `ServiceComponent` and `TaskOp` examples.
- `invenio.cfg` — current CDS registration of default and local record-service components.
- [`FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md) — proposed separate per-file content index and permission-safe search path.
- [`FULLTEXT_INDEXING_MOMENT.md`](FULLTEXT_INDEXING_MOMENT.md) — lifecycle recommendation and post-commit trigger analysis.
