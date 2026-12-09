# SPDX-FileCopyrightText: 2026 CERN.
# SPDX-License-Identifier: MIT

"""Integration tests for the full-text POC."""

import copy
import os
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest import mock

import pytest
from flask_principal import Identity
from invenio_access.permissions import any_user, system_identity
from invenio_db import db
from invenio_rdm_records.cli import fulltext_backfill
from invenio_rdm_records.fulltext import index, repository
from invenio_rdm_records.fulltext.extractors import (
    DoclingExtractor,
    HttpDoclingExtractor,
)
from invenio_rdm_records.fulltext.index import alias_name, physical_name
from invenio_rdm_records.fulltext.storage import FulltextTextStore
from invenio_rdm_records.proxies import current_rdm_records
from invenio_search import current_search_client

from .utils import add_file_to_draft

PDF = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
BORN_DIGITAL = PDF + b"BORN_DIGITAL_QUASAR searchable born-digital article text"
SCANNED = PDF + b"SCANNED_IMAGE_ONLY_NEBULA OCR recovered scanned text"
TEXT = b"TEXT_FILE_GALAXY notes from a plain text attachment"


@pytest.fixture(scope="module")
def app_config(app_config):
    """Use a dedicated test search cluster configured through SEARCH_HOSTS."""
    # Allow an isolated prefix when the tests run against a shared cluster.
    app_config["SEARCH_INDEX_PREFIX"] = os.environ.get("SEARCH_INDEX_PREFIX", "")
    return app_config


@pytest.fixture
def anonymous_identity():
    """Identity with the same system roles as a logged-out visitor."""
    identity = Identity("anonymous")
    identity.provides.add(any_user)
    return identity


@pytest.fixture
def allowed_file_edits(running_app):
    """Allow replacing files on an already published record."""
    running_app.app.config["RDM_LOCK_EDIT_PUBLISHED_FILES"] = lambda *_, **__: False
    return running_app


@pytest.fixture(autouse=True)
def _fulltext_search(search_clear):
    """Give every test an empty content index.

    ``search_clear`` only manages the indices registered in the application's
    search configuration, so the separate full-text index has to be reset here.
    """
    current_search_client.indices.delete(index=physical_name(), ignore=[404])
    return search_clear


def _publish(identity, record_data, files):
    service = current_rdm_records.records_service
    draft = service.create(identity, record_data)
    for key, content in files.items():
        add_file_to_draft(service.draft_files, identity, draft, key, BytesIO(content))
    return service.publish(identity, draft.id)._record


def _search(identity, query, **kwargs):
    current_search_client.indices.refresh(index=alias_name())
    return current_rdm_records.fulltext_service.search(identity, q=query, **kwargs)


def test_docling_extractor_handles_text_attachments():
    """Docling configuration still accepts plain-text attachments."""
    text = DoclingExtractor().extract(
        BytesIO(TEXT),
        filename="notes.md",
        mimetype="application/octet-stream",
    )
    assert "TEXT_FILE_GALAXY" in text


def test_text_store_preserves_filename_and_rejects_traversal(tmp_path):
    """Sidecars keep the original name and never escape the configured root."""
    store = FulltextTextStore(tmp_path)
    relative = store.write(
        "11111111-2222-3333-4444-555555555555", "AI.in.Sport.pdf", "body"
    )

    assert relative.endswith("AI.in.Sport.pdf.txt")
    assert store.read(relative) == "body\n"
    with pytest.raises(ValueError):
        store.write("11111111-2222-3333-4444-555555555555", "../escape.txt", "x")


def test_http_docling_extractor_returns_text_and_authenticates():
    """The HTTP adapter sends the file to Docling Serve and returns its text."""
    response = mock.Mock(status_code=200)
    response.json.return_value = {
        "status": "success",
        "document": {"text_content": "HTTP_DOCLING_TEXT"},
    }
    extractor = HttpDoclingExtractor(
        "http://docling:5001", api_key="secret", version="test"
    )

    with mock.patch(
        "invenio_rdm_records.fulltext.extractors.requests.post",
        return_value=response,
    ) as post:
        text = extractor.extract(
            BytesIO(BORN_DIGITAL),
            filename="article.pdf",
            mimetype="application/pdf",
        )

    assert text == "HTTP_DOCLING_TEXT"
    assert post.call_args.kwargs["headers"] == {"X-Api-Key": "secret"}
    assert post.call_args.kwargs["data"]["to_formats"] == "text"


def test_publish_extracts_representative_files(
    running_app, uploader, minimal_record_with_files, search_clear
):
    """Born-digital PDF, scanned PDF and a text file are searchable."""
    record = _publish(
        uploader.identity,
        minimal_record_with_files,
        {
            "born-digital.pdf": BORN_DIGITAL,
            "scanned.pdf": SCANNED,
            "notes.txt": TEXT,
        },
    )

    rows = repository.list_for_record(record.id)
    assert {row.file_key for row in rows} == {
        "born-digital.pdf",
        "scanned.pdf",
        "notes.txt",
    }
    assert all(row.status == "success" for row in rows)

    result = _search(uploader.identity, "BORN_DIGITAL_QUASAR")
    assert result["hits"][0]["record_pid"] == record.pid.pid_value
    assert result["hits"][0]["file_key"] == "born-digital.pdf"

    result = _search(uploader.identity, "SCANNED_IMAGE_ONLY_NEBULA")
    assert [hit["file_key"] for hit in result["hits"]] == ["scanned.pdf"]

    result = _search(uploader.identity, "TEXT_FILE_GALAXY")
    assert [hit["file_key"] for hit in result["hits"]] == ["notes.txt"]


def test_extracted_text_is_stored_as_txt_sidecars(
    running_app, uploader, minimal_record_with_files, search_clear
):
    """PostgreSQL keeps metadata only; the text is a named .txt sidecar."""
    record = _publish(
        uploader.identity,
        minimal_record_with_files,
        {"AI.in.Sport.pdf": BORN_DIGITAL, "notes.txt": TEXT},
    )

    columns = db.metadata.tables["rdm_fulltext_files"].columns
    assert "content" not in columns
    assert "text_path" in columns

    root = Path(running_app.app.config["RDM_FULLTEXT_TEXT_PATH"])
    rows = repository.list_for_record(record.id)
    assert {row.file_key for row in rows} == {"AI.in.Sport.pdf", "notes.txt"}
    for row in rows:
        sidecar = root / row.text_path
        assert sidecar.name == f"{row.file_key}.txt"
        assert sidecar.is_file()
        assert not hasattr(row, "content")

    pdf_row = next(row for row in rows if row.file_key == "AI.in.Sport.pdf")
    assert "BORN_DIGITAL_QUASAR" in (root / pdf_row.text_path).read_text()


def test_missing_sidecar_is_re_extracted(
    running_app, uploader, minimal_record_with_files, search_clear
):
    """A lost sidecar is treated as a cache miss and rebuilt from the record."""
    record = _publish(
        uploader.identity,
        minimal_record_with_files,
        {"notes.txt": TEXT},
    )
    row = repository.list_for_record(record.id)[0]
    sidecar = Path(running_app.app.config["RDM_FULLTEXT_TEXT_PATH"]) / row.text_path
    sidecar.unlink()

    current_rdm_records.fulltext_service.index_record(str(record.id), sync_parent=False)

    assert sidecar.is_file()
    result = _search(uploader.identity, "TEXT_FILE_GALAXY")
    assert [hit["file_key"] for hit in result["hits"]] == ["notes.txt"]


def test_restricted_files_are_authorized_at_query_time(
    running_app, uploader, minimal_record_with_files, search_clear, anonymous_identity
):
    """Restricted file text is visible to the owner but not anonymously."""
    minimal_record_with_files["access"]["files"] = "restricted"
    record = _publish(
        uploader.identity,
        minimal_record_with_files,
        {"restricted.pdf": BORN_DIGITAL},
    )

    owner_result = _search(uploader.identity, "BORN_DIGITAL_QUASAR")
    assert [hit["record_pid"] for hit in owner_result["hits"]] == [record.pid.pid_value]

    anonymous_result = _search(anonymous_identity, "BORN_DIGITAL_QUASAR")
    assert anonymous_result["hits"] == []
    # The raw index count must not disclose restricted matching content.
    assert anonymous_result["total"] == 0
    assert anonymous_result["has_more"] is False


def test_cli_backfills_existing_records(
    running_app, uploader, minimal_record_with_files, search_clear, cli_runner
):
    """A representative backfill set is re-extracted from stored files."""
    records = []
    for title, key, content in [
        ("Legacy born-digital", "legacy.pdf", BORN_DIGITAL),
        ("Legacy text", "legacy.txt", TEXT),
    ]:
        data = copy.deepcopy(minimal_record_with_files)
        data["metadata"]["title"] = title
        records.append(_publish(uploader.identity, data, {key: content}))

    # Simulate records that predate the full-text feature.
    for record in records:
        repository.delete_for_record(record.id)
        db.session.commit()
        index.delete_by_record(record.id, refresh=True)
    assert _search(uploader.identity, "BORN_DIGITAL_QUASAR")["hits"] == []

    result = cli_runner(
        fulltext_backfill,
        None,
        "--pid",
        records[0].pid.pid_value,
        "--pid",
        records[1].pid.pid_value,
    )
    assert result.exit_code == 0, result.output
    assert result.output.count("indexed 1 file(s)") == 2

    assert _search(uploader.identity, "BORN_DIGITAL_QUASAR")["hits"]
    assert _search(uploader.identity, "TEXT_FILE_GALAXY")["hits"]


def test_delete_and_restore_update_content_index(
    running_app, uploader, minimal_record_with_files, search_clear
):
    """Soft deletion removes content and restore re-extracts it."""
    service = current_rdm_records.records_service
    record = _publish(
        uploader.identity,
        minimal_record_with_files,
        {"notes.txt": TEXT},
    )
    assert repository.list_for_record(record.id)
    assert _search(uploader.identity, "TEXT_FILE_GALAXY")["hits"]

    row = repository.list_for_record(record.id)[0]
    sidecar = Path(running_app.app.config["RDM_FULLTEXT_TEXT_PATH"]) / row.text_path
    assert sidecar.is_file()

    service.delete_record(
        system_identity,
        record.pid.pid_value,
        data={"citation_text": "Full-text lifecycle test"},
    )
    assert _search(uploader.identity, "TEXT_FILE_GALAXY")["hits"] == []
    assert repository.list_for_record(record.id) == []
    assert not sidecar.exists()

    service.restore_record(system_identity, record.pid.pid_value)
    assert _search(uploader.identity, "TEXT_FILE_GALAXY")["hits"]


def test_update_replaces_extracted_content(
    running_app, uploader, minimal_record_with_files, search_clear, allowed_file_edits
):
    """Replacing a file updates its content document without a reindex gap."""
    service = current_rdm_records.records_service
    record = _publish(
        uploader.identity,
        minimal_record_with_files,
        {"notes.txt": TEXT},
    )
    assert _search(uploader.identity, "TEXT_FILE_GALAXY")["hits"]

    draft = service.edit(uploader.identity, record.pid.pid_value)
    service.draft_files.delete_file(uploader.identity, draft.id, "notes.txt")
    add_file_to_draft(
        service.draft_files,
        uploader.identity,
        draft,
        "notes.txt",
        BytesIO(b"UPDATED_SUPERNOVA revised attachment text"),
    )
    service.publish(uploader.identity, draft.id)

    assert _search(uploader.identity, "TEXT_FILE_GALAXY")["hits"] == []
    updated = _search(uploader.identity, "UPDATED_SUPERNOVA")
    assert len(updated["hits"]) == 1
    assert updated["hits"][0]["file_key"] == "notes.txt"
    assert updated["hits"][0]["record_pid"] == record.pid.pid_value


def test_embargo_lift_opens_content_to_anonymous_users(
    running_app, uploader, minimal_record_with_files, search_clear, anonymous_identity
):
    """Lifting an embargo re-projects access without re-extracting the text."""
    today = datetime.now(timezone.utc).date().isoformat()
    minimal_record_with_files["access"]["files"] = "restricted"
    minimal_record_with_files["access"]["status"] = "embargoed"
    minimal_record_with_files["access"]["embargo"] = {
        "active": True,
        "until": today,
        "reason": None,
    }

    # Pretend the publication date is before the embargo end so the record can
    # be published, then restore the real clock for the lift operation.
    with mock.patch(
        "invenio_rdm_records.records.systemfields.access.embargo.datetime"
    ) as record_clock, mock.patch(
        "invenio_rdm_records.services.schemas.access.datetime"
    ) as schema_clock:
        past = datetime(1954, 9, 29, tzinfo=timezone.utc)
        record_clock.now.return_value = past
        schema_clock.now.return_value = past
        record = _publish(
            uploader.identity,
            minimal_record_with_files,
            {"notes.txt": TEXT},
        )

    assert _search(anonymous_identity, "TEXT_FILE_GALAXY")["hits"] == []

    service = current_rdm_records.records_service
    # Datacite is not configured for this test app; the PID update is unrelated
    # to the access re-projection under test.
    with mock.patch.object(service.pids, "register_or_update"):
        service.lift_embargo(system_identity, _id=record.pid.pid_value)

    anonymous = _search(anonymous_identity, "TEXT_FILE_GALAXY")
    assert len(anonymous["hits"]) == 1
    assert anonymous["hits"][0]["record_pid"] == record.pid.pid_value
    assert anonymous["hits"][0]["file_key"] == "notes.txt"


def test_new_version_supersedes_previous_content(
    running_app, uploader, minimal_record_with_files, search_clear
):
    """The default query returns only the latest authorized version."""
    service = current_rdm_records.records_service
    record = _publish(
        uploader.identity,
        minimal_record_with_files,
        {"notes.txt": TEXT},
    )

    draft_v2 = service.new_version(uploader.identity, record.pid.pid_value)
    # A new version starts without files.  Add content that differs from v1 so
    # the latest-version filter can be asserted independently of extraction.
    add_file_to_draft(
        service.draft_files,
        uploader.identity,
        draft_v2,
        "v2-notes.txt",
        BytesIO(b"VERSION_TWO_PULSAR replacement text"),
    )
    record_v2 = service.publish(uploader.identity, draft_v2.id)._record

    latest = _search(uploader.identity, "TEXT_FILE_GALAXY")
    assert latest["hits"] == []

    all_versions = _search(uploader.identity, "TEXT_FILE_GALAXY", all_versions=True)
    assert len(all_versions["hits"]) == 1
    assert all_versions["hits"][0]["version"] == 1

    v2 = _search(uploader.identity, "VERSION_TWO_PULSAR")
    assert len(v2["hits"]) == 1
    assert v2["hits"][0]["record_pid"] == record_v2.pid.pid_value
    assert v2["hits"][0]["version"] == 2
