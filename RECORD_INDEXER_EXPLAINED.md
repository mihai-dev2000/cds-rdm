# What is the “Record Indexer” in the indexing flow?

In the indexing-flow PowerPoint (`FULLTEXT_SEARCH_INVESTIGATION.pptx`, slide 3), **Record Indexer** is the stage that turns an RDM record into a search document and writes that document to OpenSearch. The document contains the record’s indexed metadata; it is not a PDF/text extraction service, and it does not currently put file-body text into the record index.

## Where it is

There is no CDS source file defining a class literally named `RecordIndexer`. CDS uses the Invenio framework’s implementation and configures the RDM records service to use it:

- **CDS configuration:** [`invenio.cfg`](invenio.cfg#L809-L820) registers `*DefaultRecordsComponents` in `RDM_RECORDS_SERVICE_COMPONENTS`. The framework’s default RDM service configuration specifies `indexer_cls = RecordIndexer`.
- **Service-to-indexer wiring:** `.venv/lib/python3.14/site-packages/invenio_records_resources/services/records/service.py` (`RecordIndexerMixin.indexer`) creates the configured indexer. `RDMRecordServiceConfig` in `.venv/lib/python3.14/site-packages/invenio_rdm_records/services/config.py` inherits the `RecordIndexer` default from `RecordServiceConfig` in `.venv/lib/python3.14/site-packages/invenio_drafts_resources/services/records/config.py`.
- **Actual indexer implementation:** `.venv/lib/python3.14/site-packages/invenio_indexer/api.py` (`RecordIndexer.index`, `_prepare_record`). This is the installed dependency source in this project’s virtual environment—not a CDS-owned file.
- **Index operation in the service transaction:** `.venv/lib/python3.14/site-packages/invenio_records_resources/services/uow.py` (`RecordCommitOp` / `RecordIndexOp`) calls the indexer as part of the unit of work.
- **CDS record-dump adjustment:** [`site/cds_rdm/api.py`](site/cds_rdm/api.py) defines `CDSRDMParent` and adds `_StripCommitteeApprovalDumperExt`, so committee-approval workflow state is removed from the parent search document.

The framework’s `DefaultRecordsComponents` list is in `.venv/lib/python3.14/site-packages/invenio_rdm_records/services/components/__init__.py`. That list handles record-service lifecycle behavior; the actual index write is performed by the configured indexer through the service’s unit-of-work operation, rather than by a CDS component named “Record Indexer.”

## Simplified code path

The flow is: a record-service action registers an index operation; the operation calls `indexer.index(record)`; `RecordIndexer` serializes the record using its dumper and indexes the resulting document under the record’s search index.

```python
# Framework code: invenio_records_resources/services/uow.py
class RecordCommitOp(Operation):
    def on_commit(self, uow):
        if self._indexer is not None:
            self._indexer.index(self._record)


# Framework code: invenio_indexer/api.py
class RecordIndexer:
    def index(self, record, arguments=None, **kwargs):
        index = self.record_to_index(record)
        body = self._prepare_record(record, index, arguments, **kwargs)
        return self.client.index(
            id=str(record.id),
            version=record.revision_id,
            version_type=self._version_type,
            index=self._prepare_index(index),
            body=body,
        )

    def _prepare_record(self, record, index, arguments=None, **kwargs):
        # For new-style records this uses the record's configured dumper.
        return record.dumps(dumper=self.record_dumper)
```

The snippet is abbreviated to show the core path; the installed implementation also handles index aliases, version checks, and backward-compatible record serialization.

## How this relates to proposed full-text indexing

The Record Indexer is the **existing metadata indexing path**. The full-text proposal adds extraction and a content projection (for example, one content document per `(record_id, file_key)` for Option B). That new file-document write should not be confused with this record-oriented indexer; the Option B plan explicitly uses a dedicated writer for the content index.

## Source paths at a glance

| Purpose | Source |
|---|---|
| CDS service-component registration | `invenio.cfg` (`RDM_RECORDS_SERVICE_COMPONENTS`) |
| RDM service creates the configured indexer | `.venv/lib/python3.14/site-packages/invenio_records_resources/services/records/service.py` |
| RDM config inherits default indexer class | `.venv/lib/python3.14/site-packages/invenio_rdm_records/services/config.py` and `.venv/lib/python3.14/site-packages/invenio_drafts_resources/services/records/config.py` |
| Record-to-search-document implementation | `.venv/lib/python3.14/site-packages/invenio_indexer/api.py` |
| Unit-of-work indexing operation | `.venv/lib/python3.14/site-packages/invenio_records_resources/services/uow.py` |
| CDS-specific search dumper extension | `site/cds_rdm/api.py` |
