# Full-text POC in the CDS-RDM container stack

> **Storage note (current implementation):** the `content` column has been
> removed. Extracted text is now stored as a UTF-8 `<file-key>.txt` sidecar on
> the shared `fulltext_data` volume, and Docling runs as the Compose `docling`
> service rather than being installed in the app image. See
> [`FULLTEXT_SIDECAR_ARCHITECTURE.md`](FULLTEXT_SIDECAR_ARCHITECTURE.md) for the
> canonical architecture; the Postgres-text and in-process-Docling sections
> below describe the earlier POC.

This document explains the change that makes the full-text POC run from the
development checkouts of `invenio-app-rdm` and `invenio-rdm-records` inside the
`cds-rdm` container stack. It also lists every file involved, why it exists,
and how to restart, rebuild, and verify the stack.

The goal is practical:

- edit the sibling POC repositories;
- restart the app containers;
- see those edits without rebuilding the image for every Python change;
- keep the POC isolated from the stock image and from production.

## 1. What now works

The verified stack is:

```text
cds-rdm
  ├── docker-compose.full.yml   frontend + web-ui + web-api + worker
  ├── docker-services.yml       app image and local source mounts
  └── uv.lock                   pinned Python dependencies

invenio-app-rdm (sibling)
  └── local POC route and template

invenio-rdm-records (sibling)
  └── local POC table, extraction, service, index, CLI, tasks
```

After the image was built with the `fulltext` extra, the following worked in
the containers:

| Check | Result |
|---|---|
| `invenio_app_rdm` import path | `/opt/invenio/dev-src/invenio-app-rdm/invenio_app_rdm/__init__.py` |
| `invenio_rdm_records` import path | `/opt/invenio/dev-src/invenio-rdm-records/invenio_rdm_records/__init__.py` |
| `invenio-records-resources` | `11.3.0` |
| Full-text alias | `cds-rdm-fulltext-files -> cds-rdm-fulltext-files-v1.0.0` |
| Full-text document count | `1` after backfill |
| `/search/fulltext?q=Higgs` | `200` |
| Record page | `200` |
| PDF download | `200`, 2,013,863 bytes |
| Worker | running |
| Frontend | running |

These checks were run after a normal app restart and a frontend recreation,
which is the restart sequence that actually works.

The import paths matter more than the package metadata version. The editable
development checkout is what Python imports at runtime.

## 2. The short version

The POC is still not part of the stock application image. It is wired in at
runtime:

1. The image installs the `fulltext` extra, so Docling, ONNX Runtime, and the
   CPU Torch wheels exist in the image.
2. The two sibling repositories are bind-mounted read-only into the app
   container.
3. `PYTHONPATH` puts those mounts before the package directories in the image.
4. `web-ui`, `web-api`, and `worker` therefore import the local POC code.
5. A normal container restart picks up Python and template edits.
6. A rebuild is needed only when the lock file, `pyproject.toml`, system
   packages, assets, or `cds-rdm` image files change.

## 3. Modes: do not mix them

There are several different modes in this repository. They are not
interchangeable.

| Mode | App process | Code and environment | POC present? |
|---|---|---|---|
| Infrastructure only | none | `docker-compose.yml` + `docker-services.yml` | no |
| Host POC | temporary host server, or `invenio-cli run` with the same | host `.venv`, host `PYTHONPATH`, possibly test search on 9201 | yes, if the host loads the sibling sources |
| Stock container | `web-ui`/`web-api` from the image | Compose environment, pinned packages | no |
| Container POC | `web-ui`/`web-api`/`worker` from the image | Compose environment + sibling mounts + `PYTHONPATH` | yes |
| Tests | pytest on the host | unprefixed test variables, fake extractor | test-only |

The stack described here is the **container POC** mode.

`docker-compose.yml` alone starts only:

```text
cache, db, mq, search, opensearch-dashboards, pgadmin
```

It starts no Invenio app. The app lives in `docker-compose.full.yml`.

`invenio-cli run` alone still uses the packages resolved by the lock file. It
does not automatically add the sibling POC sources. The host POC server that was
demonstrated used `PYTHONPATH` for that reason.

## 4. Files changed for the container development install

### 4.1 `docker-services.yml`

This is the central definition of the `app` service used by the full stack.

It now builds the image with all required extras:

```yaml
  app:
    build:
      context: ./
      args:
        - ENVIRONMENT=DEV
        - BUILD_EXTRAS=--extra sentry --extra xrootd --extra fulltext
```

Why `fulltext` is required:

- `pyproject.toml` defines the `fulltext` optional dependency group.
- It contains `docling-slim[standard]`, `onnxruntime`, CPU `torch`, and
  `torchvision`.
- Without that extra, the image has no Docling, and extraction fails with an
  import error when the POC task runs.
- The stock `Dockerfile` default only builds `sentry` and `xrootd`; it does not
  build `fulltext`.
- `Dockerfile` uses `UV_FROZEN=1`, so the image takes exactly what is in
  `uv.lock`.

The app service now adds the runtime source path:

```yaml
      - "PYTHONPATH=/opt/invenio/dev-src/invenio-app-rdm:/opt/invenio/dev-src/invenio-rdm-records"
```

Why `PYTHONPATH`:

- Python imports modules from the paths in `PYTHONPATH` before the installed
  package directories.
- The source mounts therefore shadow the pinned `invenio-app-rdm` and
  `invenio-rdm-records` modules.
- The container does not need a new image for every Python edit.

The app service now mounts the two sibling repositories:

```yaml
    volumes:
      - ../invenio-app-rdm:/opt/invenio/dev-src/invenio-app-rdm:ro
      - ../invenio-rdm-records:/opt/invenio/dev-src/invenio-rdm-records:ro
```

Why read-only:

- The container reads the source; it does not write to the developer checkout.
- This prevents accidental `.pyc` files, caches, or edits from changing the host
  repository.
- The mount is shared by `web-ui`, `web-api`, and `worker` because they all use
  the `app` service definition.

`docker-compose.full.yml` also merges these volumes into each service, as shown
by `docker compose config`. `web-ui`, `web-api`, and `worker` inherit the two
mounts and the `PYTHONPATH` value.

Important portability detail:

- The relative mount paths resolve from the `cds-rdm` directory.
- If either sibling directory is missing, Docker may create an empty host
  directory for a short bind mount. That would hide the problem and the app would
  fail to import the POC.
- Check both directories before starting:

```bash
test -f ../invenio-app-rdm/pyproject.toml
test -f ../invenio-rdm-records/pyproject.toml
```

### 4.2 `docker-compose.full.yml`

The full stack originally published both `web-ui` and `web-api` on host port
`5000`:

```text
web-ui  127.0.0.1:5000 -> container 5000
web-api 127.0.0.1:5000 -> container 5000
```

Those two cannot start together. The API container was changed to publish host
port `5001`:

```yaml
  web-api:
    ports:
      - "${DOCKER_SERVICES_IP_BIND:-127.0.0.1}:5001:5000"
```

The internal port stays `5000`. This matters because the nginx configuration
still proxies `/api` to:

```text
web-api:5000
```

Only the host publication moved; container-to-container networking is unchanged.

Why this was needed:

- `frontend` has an upstream named `web-api:5000`.
- Starting `frontend` without `web-api` failed with:
  `host not found in upstream "web-api:5000"`.
- Starting `web-api` then failed because host `5000` was already used by
  `web-ui`.
- Moving the host port to `5001` makes both services start together.

### 4.3 `uv.lock`

The lock file was updated for one important package:

```diff
 [[package]]
 name = "invenio-records-resources"
-version = "11.2.0"
+version = "11.3.0"
```

Why this was required:

- The local `invenio-app-rdm` checkout imports
  `ContainerNotAllowedError` from
  `invenio_records_resources.services.errors`.
- `11.2.0` does not define that class.
- `11.3.0` does. Its release notes explicitly mention the container feature and
  `ContainerNotAllowedError`.
- Without it, `web-ui` fails during app creation:

```text
ImportError: cannot import name 'ContainerNotAllowedError'
```

The upgrade command was:

```bash
uv lock --upgrade-package invenio-records-resources
```

The image was then rebuilt because `Dockerfile` uses `UV_FROZEN=1`.

Note about the lock diff:

- The `uv.lock` diff is large because the earlier `fulltext` extra added
  Docling, Torch, ONNX Runtime and their transitive dependencies.
- This container change only moved `invenio-records-resources` from `11.2.0` to
  `11.3.0`; the rest was already part of the POC work.

### 4.4 `FULLTEXT_CONTAINER_DEV_INSTALL.md`

This file is the guide you are reading. It contains the runbook, the component
map, the reasons for each wiring choice, and the verification results.

### 4.5 Local database and file-store note

This is not a repository edit, but it was necessary to verify the existing POC
record in the container.

The record was created earlier by the host POC. Its `files_files.uri` pointed at
the host path:

```text
/home/mihai/projects/cds-rdm/.venv/var/instance/data/...
```

The container has a separate named volume at:

```text
/opt/invenio/var/instance/data
```

The file was absent there, so the record page rendered but the PDF download
failed with `500` and `FileNotFoundError`.

For local verification:

1. The PDF was copied from the host `.venv` data directory into the container's
   named `uploaded_data` volume.
2. The one `files_files` row was updated from the host path to the container
   path:

```sql
update files_files
set uri = '/opt/invenio/var/instance/data/54/cf/19a5-e2e9-462d-8a40-7abe896d1d8e/data'
where id = '54cf19a5-e2e9-462d-8a40-7abe896d1d8e';
```

3. The download then returned `200` with the 2,013,863-byte PDF.

This is local data plumbing, not application code. A clean environment does not
need that row; it needs its own fixture or upload. If you reuse the host POC
database with fresh container volumes, expect the same missing-file problem.

## 5. What each POC component does

The POC is split between the two sibling repositories.

### 5.1 `invenio-rdm-records`: persistence

#### Table: `invenio_rdm_records/fulltext/models.py`

`RDMFulltextFile` maps to `rdm_fulltext_files`.

It stores one row per record version and file:

```text
id, record_id, parent_id, record_pid, version_index,
file_key, file_id, content, status, error, extraction
```

It has a unique constraint on `(record_id, file_key)` and indexes on
`record_id` and `parent_id`.

Why the table exists:

- OpenSearch is only a search projection.
- Postgres is the durable source of truth for extracted text.
- The index can be rebuilt without running Docling again.
- Access changes can be projected without re-reading the file.
- Failed extractions are visible to operators.
- The extracted text is not added to the public record JSON or API.

#### Migration: `invenio_rdm_records/alembic/1794592988_create_fulltext_files_table.py`

Creates `rdm_fulltext_files`. It is applied with:

```bash
invenio alembic upgrade
```

#### Extractor: `invenio_rdm_records/fulltext/extractors.py`

`TextExtractor` is the interface. `DoclingExtractor` is the concrete
implementation. The interface guarantees two things for every engine: failures
are raised as the single `ExtractionError`, and empty text counts as a failure.

It:

- reads the file stream;
- passes the filename and mimetype to Docling;
- applies OCR and table options;
- returns Markdown through Docling's `export_to_markdown`;
- records extraction metadata such as extractor name and version.

Docling is imported lazily, so the app does not need Docling merely to import
the module.

#### Service: `invenio_rdm_records/fulltext/service.py`

`FulltextService` is the orchestrator.

Key operations:

- `enabled`: whether the POC is active.
- `index_record`: extract a record's files, store rows, index documents.
- `remove_record`: remove the projection when a record/version is removed.
- `sync_parent`: keep parent-level/version-level access in step.
- `refresh_record`: rebuild the projection from stored rows.
- `delete_file`: delete one file's text.
- `search`: query OpenSearch and re-authorize every hit.
- `is_eligible` / `eligible_files`: decide which files should be extracted.
- `_extract`: call the configured extractor.

#### Repository: `invenio_rdm_records/fulltext/repository.py`

This is the Postgres side.

It:

- converts a record's access policy into a JSON snapshot;
- converts a record and extracted row into a search document;
- upserts a row on success;
- stores a failed row with `status="failed"` and the error;
- deletes rows by record, parent, or file.

The access snapshot is used for pre-filtering, not final authorization.

#### Index: `invenio_rdm_records/fulltext/index.py`

This creates and updates the OpenSearch alias and physical index.

The names are:

```text
alias:    cds-rdm-fulltext-files
physical: cds-rdm-fulltext-files-v1.0.0
```

The alias prefix comes from `SEARCH_INDEX_PREFIX = "cds-rdm-"` and the component
name comes from `RDM_FULLTEXT_INDEX = "fulltext-files"`.

This is a separate logical index, not a separate cluster.

Why an alias:

- application code uses a stable name;
- a reindex can create a new physical index and switch the alias;
- a mapping or extractor version change does not require code changes;
- the full-text documents stay separate from metadata documents;
- a shared cluster does not have name collisions.

#### File processor: `invenio_rdm_records/records/processors/fulltext.py`

`FullTextProcessor` is a `RecordFilesProcessor` registered in
`RDM_RECORD_FILE_PROCESSORS`. On publish and on embargo lift it decides whether
there is work and registers `TaskOp(tasks.index_record, ...)` in the record unit
of work. `TaskOp` is Invenio's own post-commit operation, so the task runs only
after the transaction commits and rolled-back changes are never indexed.

Soft delete and restore are not part of the file-processor lifecycle, so
`services/components/fulltext.py` keeps a minimal `FulltextComponent` that
registers `TaskOp(tasks.remove_record, ...)` and `TaskOp(tasks.index_record, ...)`
for those two operations.

#### Celery tasks: `invenio_rdm_records/fulltext/tasks.py`

Tasks cover:

- `index_record`;
- `remove_record`;
- `sync_parent`;
- `refresh_record`;
- `delete_file`.

They call the same service methods the HTTP layer uses, so there is one
implementation and only one way to run it: through a worker.

#### CLI: `invenio_rdm_records/cli.py`

The CLI group is `invenio rdm-records fulltext`, with:

```text
backfill
search
init-index
```

- `backfill` extracts existing records.
- `search` is a diagnostic query against the content index.
- `init-index` creates the alias and physical index.

#### Integration files

These connect the new component to the existing record service:

- `invenio_rdm_records/config.py` owns the POC configuration keys;
- `invenio_rdm_records/ext.py` initializes the extension;
- `invenio_rdm_records/proxies.py` exposes the service proxy;
- `invenio_rdm_records/records/models.py` imports the model so Alembic sees it;
- `invenio_rdm_records/services/components/__init__.py` exports the component;
- `invenio_rdm_records/services/components/fulltext.py` adds the `fulltext`
  service and operation to record transactions.

### 5.2 `invenio-app-rdm`: UI

#### Route: `invenio_app_rdm/records_ui/views/fulltext.py`

Implements `/search/fulltext`.

It:

- aborts with `404` if the POC is disabled;
- reads `q`, `page`, and `size`;
- calls `current_rdm_records_fulltext_service.search(g.identity, ...)`;
- catches errors and renders an empty result instead of crashing the page.

#### Registration: `invenio_app_rdm/records_ui/views/__init__.py`

Adds the route to the records UI blueprint.

#### Template: `invenio_app_rdm/records_ui/templates/semantic-ui/invenio_app_rdm/records/fulltext_search.html`

Renders results, file links, and the query box. The route and template are loaded
at runtime from the mounted local checkout.

### 5.3 `cds-rdm`: configuration and tests

#### `invenio.cfg`

The POC settings are:

```python
RDM_FULLTEXT_ENABLED = True
RDM_FULLTEXT_EXTRACTOR_CLASS = "invenio_rdm_records.fulltext.extractors:DoclingExtractor"
RDM_FULLTEXT_EXTRACTOR_OPTIONS = {
    "ocr": True,
    "max_pages": 500,
    "table_structure": True,
}
RDM_FULLTEXT_INDEX = "fulltext-files"
```

Publishing always enqueues a Celery task; a worker must consume the `fulltext`
queue for extraction to happen.

These settings are copied into the image at build time. Changing `invenio.cfg`
requires an image rebuild, not just a restart.

#### `pyproject.toml`

The earlier POC work added:

- the CPU PyTorch index;
- the `fulltext` optional dependency group;
- the Docling and ONNX Runtime dependencies;
- the CPU Torch and Torchvision pins.

The container now builds that extra through `BUILD_EXTRAS`.

#### `site/tests/conftest.py`

The test fixture provides `FakeFulltextExtractor`, so tests do not need Docling.
It also sets:

```python
RDM_FULLTEXT_ENABLED = True
```

Tests set `CELERY_TASK_ALWAYS_EAGER=True`, so the enqueued task runs inline and
the behaviour is deterministic without a worker. This is test-only. It is not
the runtime container configuration.

## 6. Why the POC source is not in `pyproject.toml` as a path dependency

A Docker build context is normally the project directory:

```yaml
build:
  context: ./
```

The sibling directories are outside that context:

```text
../invenio-app-rdm
../invenio-rdm-records
```

A `path` source in `pyproject.toml` would therefore fail during the image build
unless the build context were widened and the Dockerfile paths rewritten. That
would make the image build depend on the host layout and would break CI or any
checkout without those sibling directories.

The chosen approach is:

```text
image build: pinned packages + fulltext dependencies
runtime:     host source mounts + PYTHONPATH
```

That gives fast code iteration while keeping the image build reproducible.

If a fully self-contained container POC is needed later, use one of:

- a wider build context plus path overrides;
- POC wheels pinned in `pyproject.toml`;
- a refreshed lock file and rebuilt image.

## 7. First-time startup

From the `cds-rdm` directory:

```bash
docker compose -f docker-compose.full.yml build web-ui
docker compose -f docker-compose.full.yml up -d
```

The build uses `BUILD_EXTRAS=--extra sentry --extra xrootd --extra fulltext`
from `docker-services.yml`. It installs the fulltext dependencies into the
image venv.

Then initialize the database and indices:

```bash
docker compose -f docker-compose.full.yml exec -T web-ui invenio alembic upgrade
docker compose -f docker-compose.full.yml exec -T web-ui invenio index init
docker compose -f docker-compose.full.yml exec -T web-ui invenio rdm-records fulltext init-index
```

`invenio index init` is only needed when the metadata indices do not exist yet.
If a record page was failing with a missing metadata index, this is the step that
creates it.

Backfill an existing record:

```bash
docker compose -f docker-compose.full.yml exec -T web-ui \
  invenio rdm-records fulltext backfill --pid 8yvd2-k8372
```

`backfill` can be limited or run for all versions; use `--help` for the current
options.

Open the stack through nginx:

```text
https://127.0.0.1/search/fulltext?q=Higgs
https://127.0.0.1/records/8yvd2-k8372
```

Do not use `http://127.0.0.1:5000` as an HTTP endpoint. Port `5000` is the uWSGI
socket. uWSGI expects its own protocol, not HTTP. A direct HTTP request produces
messages such as:

```text
-- unavailable modifier requested: 22 --
invalid request block size: 21573 (max 8192)...skip
```

Use the nginx frontend on `80`/`443` instead. Port `5001` is the API container's
host port, also for debugging only.

### Restart after code changes

For Python or template edits in the sibling repositories:

```bash
docker compose -f docker-compose.full.yml restart web-ui web-api worker
# nginx caches the upstream container addresses at startup; refresh it too
docker compose -f docker-compose.full.yml up -d --no-deps --force-recreate frontend
```

The containers restart and load the mounted source through `PYTHONPATH`. No image
rebuild is needed.

The frontend refresh is not optional in practice. nginx resolves `web-ui:5000` and
`web-api:5000` once, when the frontend container starts. After the app services
restart or are recreated, nginx can still hold the old addresses. In that state the
app is healthy but nginx sends `/search/fulltext` to the wrong container. The
symptoms are:

- a direct Flask test client returns `200`;
- through nginx, `/search/fulltext` returns `404`;
- the PDF URL returns a JSON file-metadata object instead of the PDF.

Recreating only `frontend` re-resolves both upstreams and fixes all three checks.
Do not rebuild the whole stack to fix this.

Rebuild the image when you change:

- `uv.lock`;
- `pyproject.toml` dependencies or extras;
- `Dockerfile`;
- `invenio.cfg`;
- the `site` package;
- static assets or webpack inputs.

```bash
docker compose -f docker-compose.full.yml build web-ui
docker compose -f docker-compose.full.yml up -d --force-recreate web-ui web-api worker
```

## 8. Why the full stack needed the port fix

`web-ui` and `web-api` both use the same application image but run different
uWSGI entry points.

Internally, nginx expects:

```text
web-ui:5000   -> UI uWSGI socket
web-api:5000  -> API uWSGI socket
```

On the host, only one service can publish `127.0.0.1:5000`. Publishing `web-api`
on `5001` leaves the internal names and nginx upstreams untouched.

This is not a POC-specific feature; it is a prerequisite for running the checked
in full stack locally.

## 9. Authorization model

The index stores an access snapshot for pre-filtering. That snapshot is not
trusted for the final decision.

For each candidate hit, `_authorized_record`:

- loads the exact record version from Postgres;
- rejects deleted records;
- rejects non-latest versions unless `all_versions=True`;
- asks the RDM records service to check `read`;
- asks it to check `read_files`;
- drops the hit if any check fails.

`total` is the number of authorized hits on the current page, not the raw index
count. This avoids disclosing how often a term appears in records the caller
cannot read.

The current POC also extracts text for restricted files and stores the access
snapshot. That is a deliberate POC choice with a security caveat: database and
index operators can read the extracted text at rest. If CERN policy requires
restricted text never to leave the file store, add a policy gate before
extraction.

## 10. Component flow

### Publish or update

```text
record service transaction
  -> RecordFilesProcessorComponent runs FullTextProcessor
  -> FullTextProcessor registers TaskOp(index_record, ...)
  -> transaction commits
  -> TaskOp.on_post_commit -> apply_async
  -> extractor reads eligible files
  -> repository upserts rdm_fulltext_files rows
  -> index writes documents to the alias
```

### Delete, replace, or embargo change

```text
record/file operation
  -> post-commit cleanup or refresh
  -> delete row/index document or rebuild the projection
```

### Search

```text
GET /search/fulltext?q=...
  -> view checks enabled
  -> service.search
  -> OpenSearch simple_query_string over content^2 and title
  -> filter is_latest unless all versions requested
  -> re-authorize every hit against Postgres
  -> render authorized hits
```

## 11. Verification performed

The image build succeeded with the fulltext dependencies. The stack was started
with:

```bash
docker compose -f docker-compose.full.yml up -d
```

The full-text migration was applied:

```bash
docker compose -f docker-compose.full.yml exec -T web-ui invenio alembic upgrade
```

The alias was created:

```bash
docker compose -f docker-compose.full.yml exec -T web-ui \
  invenio rdm-records fulltext init-index
```

The known record was backfilled:

```bash
docker compose -f docker-compose.full.yml exec -T web-ui \
  invenio rdm-records fulltext backfill --pid 8yvd2-k8372
```

The result was:

```text
cd4a02af-4295-4367-9f26-80848023f520: indexed 1 file(s)
```

Inside the container:

```text
invenio_app_rdm:   /opt/invenio/dev-src/invenio-app-rdm/invenio_app_rdm/__init__.py
invenio_rdm_records: /opt/invenio/dev-src/invenio-rdm-records/invenio_rdm_records/__init__.py
records-resources: 11.3.0
alias: cds-rdm-fulltext-files -> cds-rdm-fulltext-files-v1.0.0
count: 1
```

HTTP checks through nginx, after the final frontend recreation:

```text
GET /search/fulltext?q=Higgs  -> 200
GET /records/8yvd2-k8372       -> 200
GET /records/8yvd2-k8372/files/higgs-diphoton-mass.pdf -> 200
file size: 2,013,863 bytes, PDF 1.5, 4 pages
```

A direct Flask test client was also checked before the frontend recreation:

```text
/search/fulltext?q=Higgs                                 -> 200
/records/8yvd2-k8372                                     -> 200
/records/8yvd2-k8372/files/higgs-diphoton-mass.pdf        -> 200
```

That direct check is how the stale-nginx case was separated from an application
regression.

The response contained the indexed title:

```text
Higgs boson mass in the diphoton decay channel
```

## 12. Known environment issues

These are local environment observations, not claims about the POC design.

- After restarting `web-ui`, `web-api`, or `worker`, recreate `frontend` before
  testing through nginx. Otherwise nginx can hold stale upstream addresses and
  return misleading `404` or JSON responses even though the app routes work. A
  direct Flask test client is the quickest way to prove the app is healthy.
- The Compose OpenSearch on host port `9200` has been unstable from the host
  shell: connections are sometimes reset. The application container can reach
  `search:9200` and the POC index works there. If the host curl fails, use the
  Python client inside `web-ui` or the Dashboards service.
- The Compose OpenSearch Dashboards points at `search:9200`. It does not show the
  old test cluster on `9201`.
- The worker has emitted an unrelated stale users-index mapping error from the
  old metadata index:

```text
mapper [domaininfo.status] cannot be changed from type [long] to [text]
```

  That is a metadata-index mapping mismatch, not a full-text indexing failure.
  It does not stop the worker from running. Recreating the metadata index is a
  separate operation and was not done here.
- The existing POC record came from the host file store. The container's fresh
  named volume needed a local file copy and one local `files_files.uri` update
  before the PDF download worked.

## 13. Safety and scope

This is a development setup:

- the source mounts are read-only;
- `PYTHONPATH` is a local development override;
- the host port `5001` is only a local publication detail;
- do not use `PYTHONPATH` source mounts in production;
- do not use the POC extraction policy for restricted production data without
  the policy gate described above;
- do not grant superuser merely to run the POC.

The stock image still does not contain the POC. The stock container is useful
for infrastructure checks and for production packaging, not for this POC.

## 14. Files summary

### Files changed in this step

| File | Change |
|---|---|
| `docker-services.yml` | Build `fulltext`; add `PYTHONPATH`; mount sibling sources |
| `docker-compose.full.yml` | Move `web-api` host port from `5000` to `5001` |
| `uv.lock` | Upgrade `invenio-records-resources` from `11.2.0` to `11.3.0` |
| `FULLTEXT_CONTAINER_DEV_INSTALL.md` | This guide |

### Pre-existing POC files, now mounted into the container

| Repository | File or area | Purpose |
|---|---|---|
| `invenio-rdm-records` | `fulltext/models.py` | Durable extracted-text table |
| | `alembic/1794592988_create_fulltext_files_table.py` | Creates the table |
| | `fulltext/extractors.py` | Extractor interface and Docling implementation |
| | `fulltext/service.py` | Extraction, persistence, search, authorization |
| | `fulltext/repository.py` | Postgres upsert/delete and access snapshots |
| | `fulltext/index.py` | Alias and physical index operations |
| | `records/processors/fulltext.py` | `FullTextProcessor` scheduling extraction on publish |
| | `fulltext/tasks.py` | Celery tasks |
| | `cli.py` | `fulltext backfill/search/init-index` |
| | `config.py`, `ext.py`, `proxies.py` | Extension configuration and service proxy |
| | `records/models.py`, `services/components/__init__.py` | Model/component registration |
| | `services/components/fulltext.py` | Removes/restores content on delete and restore |
| `invenio-app-rdm` | `records_ui/views/fulltext.py` | `/search/fulltext` view |
| | `records_ui/views/__init__.py` | Registers the route |
| | `records_ui/templates/.../fulltext_search.html` | Renders search results |
| `cds-rdm` | `invenio.cfg` | Enables and configures the POC |
| | `pyproject.toml` | Defines the `fulltext` extra and CPU Torch index |
| | `site/tests/conftest.py` | Fake extractor for tests |
| | `site/tests/test_fulltext.py` | Full-text integration tests |

### Local state, not a repository file

| Item | Change |
|---|---|
| `files_files` row | URI changed from the host `.venv` path to the container instance path |
| Container `uploaded_data` volume | The existing POC PDF was copied in for verification |

## 15. What I would do next

If you want this to be more than a POC:

1. Decide whether restricted files should be extractable at all.
2. Add a policy gate or an operator-only extraction path.
3. Package the POC into a proper image instead of runtime source mounts.
4. Add a migration test for `rdm_fulltext_files`.
5. Add an index mapping/version upgrade path for the alias.
6. Make the worker consume the `fulltext` queue explicitly.
7. Add an authenticated UI filter and pagination tests.

For development today, the important boundary is clear:

```text
stock image       = no POC
container POC     = fulltext extras + local source mounts + PYTHONPATH
host POC          = host .venv + host PYTHONPATH
production        = not this setup
```
