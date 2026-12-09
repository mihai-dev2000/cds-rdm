# Current metadata indexing: components, services, and flow

**Scope:** current behavior in this repository and its installed Invenio dependencies. This document describes metadata/record indexing only; file-content full-text indexing is not implemented here and is out of scope.

> **Important distinction:** “Record Indexer” is a useful diagram label, not a CDS service component. In the code, RDM service actions register unit-of-work operations with a configured indexer. Service components are separate hooks for service lifecycle/business logic.

## At a glance

```text
HTTP/resource action (create, edit draft, publish, delete, restore, ...)
        │
        ▼
RDM RecordService / Draft RecordService
  - checks permissions and validates/action-processes record
  - runs configured ServiceComponents for the action
  - explicitly registers RecordCommitOp / RecordIndexOp / RecordDeleteOp
        │
        ▼
UnitOfWork
  - commits record changes to the database
  - on commit, calls the operation's configured indexer
        │
        ├── record indexer ── serializes record ──► record index alias
        └── draft indexer  ── serializes draft  ──► draft index alias
                                                   (both in OpenSearch)
```

For a record or draft index write, the configured indexer is Invenio’s `RecordIndexer`. In this deployment `invenio.cfg` sets `SEARCH_INDEX_PREFIX = "cds-rdm-"`; the record model’s index declaration and Invenio’s alias/prefix handling select the concrete index name.

## Responsibilities by layer

| Layer | Current responsibility | Source in this checkout |
|---|---|---|
| CDS application configuration | Defines the RDM service component list, record/draft classes, and OpenSearch prefix. | `invenio.cfg` (`RDM_RECORDS_SERVICE_COMPONENTS`, `RDM_RECORD_CLS`, `RDM_DRAFT_CLS`, `SEARCH_INDEX_PREFIX`) |
| CDS service components | Run hooks for RDM actions, such as subject validation, committee-approval rules, publication behavior, and identifier work. They are not the record indexer. | `site/cds_rdm/components.py`, `site/cds_rdm/clc_sync/services/components.py`, plus configured framework defaults |
| Default RDM components | Perform framework-provided metadata, access, file, PID, relation, review, and related service processing. The installed list does not itself contain a class named `RecordIndexer` or a general indexing component. | `.venv/lib/python3.14/site-packages/invenio_rdm_records/services/components/__init__.py` (`DefaultRecordsComponents`) |
| RDM record/draft services | Implement record lifecycle actions, execute configured hooks, and register explicit indexing/deletion operations as part of each action. | `.venv/lib/python3.14/site-packages/invenio_rdm_records/services/services.py` and `.venv/lib/python3.14/site-packages/invenio_drafts_resources/services/records/service.py` |
| Record/draft indexer factories | Build record and draft indexers with the right record class, queue, routing key, mapping-to-index function, and dumper. | `.venv/lib/python3.14/site-packages/invenio_records_resources/services/records/service.py` (`RecordIndexerMixin.indexer`); `.venv/lib/python3.14/site-packages/invenio_drafts_resources/services/records/service.py` (`draft_indexer`) |
| Unit of work | Commits records and invokes index/delete operations in the corresponding commit phase; schedules bulk indexing after commit. | `.venv/lib/python3.14/site-packages/invenio_records_resources/services/uow.py` |
| `RecordIndexer` | Serializes a record/draft, chooses the index, and writes/deletes record-shaped documents; supports bulk queues for reindexing. | `.venv/lib/python3.14/site-packages/invenio_indexer/api.py` |
| Record search dumper | Defines the record’s search document serialization. CDS extends the parent dumper to strip internal committee-approval state. | Invenio record dumper; CDS extension in `site/cds_rdm/api.py` |
| Search backend/configuration | Stores and searches the generated record/draft documents. | OpenSearch integration; prefix configured in `invenio.cfg`; index aliases/mappings declared by framework and record classes |

## What the configured components do—and do not do

CDS configures `RDM_RECORDS_SERVICE_COMPONENTS` in `invenio.cfg` (currently around lines 809–819). The list includes local components, the unpacked `*DefaultRecordsComponents`, and other local integrations.

A `ServiceComponent` receives service-action hooks such as `publish`, `edit`, or `delete_record`. A component can validate or update domain state, and it can register work with the unit of work. But in the installed code examined here:

- `DefaultRecordsComponents` contains metadata/access/file/PID/relation/review and similar components; it does **not** contain a general `RecordIndexer` component.
- The record/draft services themselves explicitly register `RecordCommitOp`, `RecordIndexOp`, or `RecordDeleteOp` on actions that need indexing.
- Components and index operations therefore interact through the service action and its shared unit of work, but they are not the same thing.

The unit-of-work commit operations are in the framework, not in CDS:

```python
# invenio_records_resources/services/uow.py (simplified)
class RecordCommitOp(Operation):
    def on_register(self, uow):
        self._record.commit()

    def on_commit(self, uow):
        if self._indexer is not None:
            self._indexer.index(self._record)
```

`RecordIndexOp` is the index-only variant: it skips the operation’s own record commit and calls the indexer. `RecordDeleteOp` commits a record deletion and removes it from the index; `RecordIndexDeleteOp` performs index deletion without repeating the record delete.

## Service responsibilities and examples

### RDM published-record service

`RDMRecordService` in the installed `invenio_rdm_records/services/services.py` implements RDM-specific actions and composes file/access/PID/review subservices. In its delete and restore flows it registers operations such as:

```python
uow.register(RecordCommitOp(record, indexer=self.indexer))
uow.register(RecordIndexDeleteOp(draft, indexer=self.draft_indexer))
```

The exact operations vary by action. For example, a record delete updates the record document/tombstone and removes the associated draft document; restore can reindex the restored record, its draft, and the version that becomes latest.

### Draft record service

The base draft/record service in `invenio_drafts_resources/services/records/service.py` registers index operations while editing or publishing. In the publish path it registers the published record write and draft removal with the unit of work. Draft changes use the draft indexer. This is why “published-record index” and “draft index” should be drawn as distinct destinations, even though both are handled by `RecordIndexer` and the same search cluster.

### Other RDM subservices

Community, review, PID, access, and request operations can also trigger record/draft/parent index updates when data represented in a search document changes. Parent updates use `ParentRecordCommitOp` and an indexer context. This means the write path is not limited to one publish hook: different service actions register indexing when their state changes require the search projection to be refreshed.

## Indexer construction and document creation

The record-service `RecordIndexerMixin.indexer` property builds the configured class (`indexer_cls`) with the record class, dumper, queue, routing key, and `record_to_index` function. The draft service has a parallel `draft_indexer` factory configured for the draft class and its queue.

The RDM record-service configuration inherits the normal `RecordIndexer` class from its base service configuration. The relevant installed source paths are:

- `.venv/lib/python3.14/site-packages/invenio_records_resources/services/records/config.py` — base `RecordServiceConfig.indexer_cls = RecordIndexer`.
- `.venv/lib/python3.14/site-packages/invenio_rdm_records/services/config.py` — `RDMRecordServiceConfig` specializes the base configuration for RDM.
- `.venv/lib/python3.14/site-packages/invenio_drafts_resources/services/records/config.py` — record/draft service config and draft indexer defaults.
- `.venv/lib/python3.14/site-packages/invenio_records_resources/services/records/service.py` — creates the record indexer.
- `.venv/lib/python3.14/site-packages/invenio_drafts_resources/services/records/service.py` — creates the draft indexer.
- `.venv/lib/python3.14/site-packages/invenio_indexer/api.py` — `RecordIndexer.index`, bulk queue processing, alias preparation, and record document serialization.

Conceptually, the single-record path is:

```python
# framework service action
uow.register(RecordCommitOp(record, indexer=self.indexer))

# framework unit-of-work callback, after the record commit
self._indexer.index(record)

# invenio_indexer/api.py
index = self.record_to_index(record)
body = self._prepare_record(record, index)
self.client.index(
    id=str(record.id),
    version=record.revision_id,
    index=self._prepare_index(index),
    body=body,
)
```

`_prepare_record` serializes the record through its configured dumper (with backward-compatible paths for older record dumping). The indexer then sends the document to the search client. Exact index/alias naming is resolved through the record’s index definition and Invenio prefix utilities.

For bulk work, `RecordBulkIndexOp` invokes `indexer.bulk_index(...)` after commit. The indexer enqueues record IDs, and the indexer worker loads/serializes them and submits bulk actions. Thus there are two related write modes: direct indexing for individual service operations and queued/bulk indexing for reindex operations.

## CDS-specific search-document behavior

`site/cds_rdm/api.py` overrides the parent record class dumper. `_StripCommitteeApprovalDumperExt` removes `permission_flags.committee_approval` from the parent’s search document because that state is internal workflow data and should not be exposed or dynamically mapped in OpenSearch. `CDSRDMParent.dumper` extends the upstream dumper with this extension. `RDM_RECORD_CLS` and `RDM_DRAFT_CLS` in `invenio.cfg` select the CDS record/draft classes, so the override participates in serialization where those classes are indexed.

This is a serialization customization; it does not replace `RecordIndexer`, register a new service component, or create a separate search service.

## Current flow diagram in words

```text
Service/resource action
  ├─ checks and mutates RDM state
  ├─ runs configured components (validation/domain hooks)
  └─ registers UoW index/commit/delete operations
                │
                ▼
         UnitOfWork commit
          ├─ commit record/parent state
          └─ invoke configured indexer operation
                │
       ┌────────┴─────────┐
       ▼                  ▼
record indexer       draft indexer
record class         draft class
record dumper        draft dumper
       └────────┬─────────┘
                ▼
        RecordIndexer
  choose target + serialize + write
                │
                ▼
       OpenSearch document
```

The diagram separates the responsibilities conceptually. In actual code, record and draft service properties construct configured indexer instances, and each operation is passed the appropriate instance.

## Limits of this “current state” description

- It documents metadata/record indexing, not full-text extraction or a separate file-content index.
- It describes source in the repository’s installed `.venv`; those dependency files are evidence of the versions available in this checkout, not CDS-owned source files.
- Individual service actions have their own indexing choices. The examples above show representative paths, not every operation in every RDM subservice.
- A component may register asynchronous work of its own, but the normal record index operation is not itself a single `RecordIndexer` service component.
