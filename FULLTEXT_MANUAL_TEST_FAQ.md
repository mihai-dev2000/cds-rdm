# Full-text POC — answers to the manual-test questions

> **Storage note (current implementation):** the `content` column has been
> removed. Extracted text is now stored as a UTF-8 `<file-key>.txt` sidecar and
> PostgreSQL keeps only `text_path` plus extraction metadata. Docling runs as
> the Compose `docling` service, not in-process. See
> [`FULLTEXT_SIDECAR_ARCHITECTURE.md`](FULLTEXT_SIDECAR_ARCHITECTURE.md) for the
> canonical architecture; the Postgres-text and in-process-Docling details
> below describe the earlier POC.

This document answers the questions raised about the full-text POC and corrects the places where the earlier runbook mixed two different ways of running CDS-RDM.

## The short version

There are several modes in the earlier instructions:

| Mode | What runs | Where the app runs | Where the environment comes from |
|---|---|---|---|
| **Compose infrastructure** | Postgres, OpenSearch, RabbitMQ, Redis, optionally Dashboards | No Invenio app in the default `docker-compose.yml` | `docker-services.yml` |
| **Host-run app** | `invenio-cli run` / the temporary POC server | Python process on the host | `.invenio`, `INVENIO_*` exports, `PYTHONPATH` |
| **Container app (stock)** | `invenio-cli containers start` / `docker-compose.full.yml` | `web-ui`, `web-api`, `worker` containers | Compose environment, no manual exports; pinned packages, **no POC code** |
| **pytest** | Test process on the host | Host Python | Unprefixed test variables, `PYTHONPATH` |

`invenio-cli run` by itself also loads the pinned packages; it does not pick up the sibling POC sources. The demonstrated POC server is the one that combined `PYTHONPATH` with those sibling sources.

The POC was demonstrated with the **host-run app** pointed at a **separate test OpenSearch cluster on 9201**, because the normal dev search cluster on 9200 was unreliable in this environment. That is why there were manual environment variables and why the Compose OpenSearch Dashboards does not show the POC index.

The key fact is that **the POC code is not in the stock container image**. `pyproject.toml` pins `invenio-app-rdm[opensearch2, profiler]==v15.0.0b9.dev0` and resolves `invenio-rdm-records` from PyPI. The POC changes live in the sibling checkouts `/home/mihai/projects/invenio-app-rdm` and `/home/mihai/projects/invenio-rdm-records`. A normal `invenio-cli containers start` builds the stock app; it does not contain the `/search/fulltext` route, the `rdm_fulltext_files` table, or the `invenio rdm-records fulltext` CLI.

The demonstrated host process used `PYTHONPATH` to put those sibling POC sources ahead of the pinned packages. That is the real reason for the extra environment variables.

The important correction is:

- In the **host-run POC**, the manual `INVENIO_*` exports and `PYTHONPATH` are real and are needed when starting the app directly with `python`.
- In the **stock container mode**, no manual exports are needed, but the POC code is also absent.
- In the **containerized POC**, the POC changes must be packaged into the image (path overrides or wheels) before container commands can work.
- Do not mix the POC index on 9201 with Dashboards pointed at 9200. Pick one cluster and stay consistent.

---

## 1. What is `rdm_fulltext_files` in Postgres, and did you add it? Why?

### Did I add it?

Yes. It is not a stock InvenioRDM table. It is part of the POC changes in `invenio-rdm-records`:

- Model: `invenio_rdm_records/fulltext/models.py`
- Migration: `invenio_rdm_records/alembic/1794592988_create_fulltext_files_table.py`
- Table name: `rdm_fulltext_files`

The migration is applied with:

```bash
invenio alembic upgrade
```

Compose does not create this table. It only creates the database and the standard Invenio tables when the application applies its own migrations. A new POC table needs the new migration to be applied once.

### What is in it?

One row per **record version + file**. It stores the extracted text and the metadata needed to audit and rebuild the search projection.

The important columns are:

| Column | Meaning |
|---|---|
| `record_id` | UUID of the RDM **record version**, not the record PID |
| `parent_id` | UUID of the parent record, shared by all versions |
| `record_pid` | Human-readable record PID, for operators |
| `version_index` | Version number of the record |
| `file_key` | File key inside the record |
| `file_id` | UUID of the file instance |
| `content` | Extracted text (Docling exports Markdown), capped by `RDM_FULLTEXT_MAX_CHARS` |
| `status` | `success` or `failed` |
| `error` | Last extraction error, if any |
| `extraction` | JSON provenance: checksum, extractor, extractor version, mimetype, size, and extraction time |
| `created`, `updated` | Timestamps from the `db.Timestamp` mixin |

There is a unique constraint on `(record_id, file_key)`, so a file is extracted once per record version. A new version gets a new `record_id`, so it gets a new row even when the file key is unchanged.

### Why keep the text in Postgres as well as OpenSearch?

The OpenSearch content index is a **projection**, not the source of truth. Keeping the text in Postgres is what makes the following possible:

1. **Rebuild the search index without extracting again.**
   If the index is deleted, recreated, or moved, the text can be re-projected from the database. Re-running Docling over the whole corpus is expensive and unnecessary.

2. **Change access without re-reading the file.**
   If a file or record becomes public, restricted, or embargoed, the index document can be updated from the database row. Extraction is not repeated.

3. **Keep the record/file/version relationship explicit.**
   The search document needs the record version, parent record, file key, file ID, title, and access snapshot. The database row is where those relationships are durable.

4. **Detect stale content and failed extraction.**
   The `extraction.checksum` detects a replaced file. `extractor` and `extractor_version` detect a parser upgrade. `status` and `error` make failures visible to operators.

5. **Separate content from metadata.**
   Extracted text is not part of the record JSON. It is not returned by the record API and does not leak into exports. It belongs to a separate content lifecycle.

6. **Do not make OpenSearch the only copy.**
   Losing or rebuilding the index should not require re-parsing every PDF. The database makes the index disposable.

### Security note

The `content` column is an unencrypted text column in the database; values may contain Markdown. It is not exposed through the record API, but database operators, backups, and the index operators can read it. Treat this table as sensitive as the files themselves.

The current POC also extracts text for restricted files and stores an access snapshot in the index; the search path re-authorizes every hit against the current RDM state. That protects search results, but it does not prevent a database or OpenSearch operator from reading the text at rest. If CERN policy requires that restricted file text never leave the file store, add a policy gate in `_is_eligible()` to skip restricted files, or store the text in an access-controlled store. This is an open design decision, not something the POC has settled.

### Why not just write the text into the record index?

That is Option A in the evaluation. It is smaller to implement, but it has real costs:

- it puts large text into every record document;
- it mixes content with metadata mappings;
- it makes the record API and exports larger;
- it couples `is_latest` and access changes to the content index;
- it makes a future separate content index or chunk index harder.

The POC uses Option B: a separate logical content index, with a database source of truth.

---

## 2. Is there a synchronous extraction mode?

No. Extraction is asynchronous only. `FullTextProcessor` (a
`RecordFilesProcessor`) registers `TaskOp(tasks.index_record, ...)` on the
record unit of work when a record is published or its embargo is lifted, and
`FulltextComponent` registers the same kind of operation for delete and
restore. `TaskOp` runs after the RDM transaction commits and always calls
`apply_async()`. The publish request returns as soon as the task is enqueued; a
worker performs extraction, the sidecar write and the indexing.

Without a worker that consumes the `fulltext` queue, nothing extracts and no
index document appears. To exercise the real task code without a worker, run
Celery eagerly:

```python
app_config["CELERY_TASK_ALWAYS_EAGER"] = True
```

The integration tests do exactly that, so they cover the task path without
depending on timing.

---

## 3. How do I inspect the new index from OpenSearch Dashboards?

### First, the important distinction

There are three things called “OpenSearch” in this setup:

1. **The OpenSearch engine** used by CDS-RDM metadata search.
2. **A cluster** — this repository has a Compose cluster on 9200 and, in this environment, a separate test cluster on 9201.
3. **An index/alias inside a cluster** — the POC content index lives on the test cluster on 9201, under the alias `cds-rdm-fulltext-files`.

The Compose dashboard is configured as:

```yaml
OPENSEARCH_HOSTS=["http://search:9200"]
```

So it is attached to the **Compose development cluster on 9200**, not to the test cluster on 9201. The POC index is on 9201. That is why it does not appear in the Compose Dashboards UI.

When I checked this environment:

- `http://127.0.0.1:9201` was healthy and had the POC alias;
- `http://127.0.0.1:9200` was unstable — it answered `/` once and then reset `_cat/indices`;
- `http://127.0.0.1:5601` was not reachable, so the Compose Dashboards service was not currently running.

### Option A — inspect the index with the API first

This is the most reliable check and does not depend on Dashboards:

```bash
# The alias and the physical index behind it
curl -sS 'http://127.0.0.1:9201/_cat/aliases/cds-rdm-fulltext-files?v'

# Expected:
# alias                    index                         filter routing.index routing.search is_write_index
# cds-rdm-fulltext-files   cds-rdm-fulltext-files-v1.0.0 -      -             -              -
```

```bash
# Document count
curl -sS 'http://127.0.0.1:9201/cds-rdm-fulltext-files/_count?pretty'

# Expected count: 1 for the backfilled Higgs article
```

```bash
# Search the extracted content
curl -sS 'http://127.0.0.1:9201/cds-rdm-fulltext-files/_search?pretty' \
  -H 'Content-Type: application/json' \
  -d '{
    "size": 1,
    "query": {
      "simple_query_string": {
        "query": "FCC-ee",
        "fields": ["content^2", "title"],
        "default_operator": "and"
      }
    },
    "_source": ["record_pid", "file_key", "title", "version", "is_latest"]
  }'
```

Expected: `record_pid: 8yvd2-k8372`, `file_key: higgs-diphoton-mass.pdf`, `is_latest: true`.

### Option B — use the existing Compose Dashboards

Start the defined service:

```bash
docker compose up -d opensearch-dashboards
```

Open:

```text
http://127.0.0.1:5601
```

But remember: this Dashboards instance is pointed at `search:9200`, the Compose development cluster. To confirm which cluster you are looking at, use Dev Tools:

```http
GET /
```

- If `version.number` is `3.2.0`, you are on the Compose development cluster.
- If `version.number` is `2.16.0`, you are on the test cluster that contains the POC index.

Then check:

```http
GET _cat/aliases/cds-rdm-fulltext-files?v
GET _cat/indices?v
```

If `cds-rdm-fulltext-files` is absent, you are on the wrong cluster for this POC. That is expected with the Compose dashboard, because the POC index is on 9201.

### Option C — start a disposable Dashboards pointed at the test cluster

If you want to inspect the 9201 index visually without changing the Compose dashboard, start a temporary Dashboards container on a separate port:

```bash
docker run -d --name fulltext-poc-dashboards -p 5602:5601 \
  --add-host=host.docker.internal:host-gateway \
  -e 'OPENSEARCH_HOSTS=["http://host.docker.internal:9201"]' \
  -e 'DISABLE_SECURITY_DASHBOARDS_PLUGIN=true' \
  opensearchproject/opensearch-dashboards:2.16.0
```

Open:

```text
http://127.0.0.1:5602
```

The `2.16.0` Dashboards version matches the `2.16.0` test OpenSearch cluster. A `3.2.0` Dashboards image is the better match for the Compose `3.2.0` cluster, not for the test cluster.

In Dev Tools:

```http
GET _cat/aliases/cds-rdm-fulltext-files?v
GET cds-rdm-fulltext-files/_count
GET cds-rdm-fulltext-files/_mapping
GET cds-rdm-fulltext-files/_search
{
  "query": {
    "simple_query_string": {
      "query": "FCC-ee",
      "fields": ["content^2", "title"]
    }
  }
}
```

Stop and remove the temporary container when done:

```bash
docker rm -f fulltext-poc-dashboards
```

### What not to do

Do not create, delete, or reindex CDS indices from Dashboards unless you are deliberately changing the cluster. Dashboards writes to the real cluster, not to a mock copy. The POC index is a disposable test index, but the metadata indices are not.

### If you want the POC index on 9200 instead

Then point the app and the POC commands at 9200, create the alias there, and backfill there. Do not keep writing to 9201 while expecting 9200's Dashboards to show it. Pick one cluster for both the app and the inspection tool.

---

## 4. Why was there a setup step if the project was already up?

Because “the project is up” meant the **infrastructure containers** were up, not that the POC's database table and content index existed.

The default `docker-compose.yml` contains only:

```text
cache
db
mq
search
opensearch-dashboards
pgadmin
```

It does **not** contain an Invenio application service. `docker compose up -d` starts the database, search engine, broker, and cache. It does not start the web application and does not apply the POC's new migration.

The setup step was needed for three separate reasons:

1. **The database table did not exist.**
   The POC adds `rdm_fulltext_files` through an Alembic migration. A running Postgres container with an existing `cds-rdm` database does not gain that table by itself.

2. **The content index did not exist.**
   The POC adds a new logical index and alias. A running OpenSearch container does not create application-specific indices on its own. `invenio rdm-records fulltext init-index` creates them.

3. **The normal metadata indices were missing on the test cluster.**
   The full-text search page worked, but clicking a record returned 500 because the users/records indices were absent on the test cluster. `invenio index init` created them. That is a separate one-time step, not part of the full-text feature.

So the setup is **one-time bootstrap**, not something to run on every start:

- fresh database or fresh search cluster: run it;
- existing database and existing indices: skip it;
- code change only: no database migration needed unless the model changed.

The earlier environment also used a **separate test cluster on 9201** because the Compose dev search on 9200 was unreliable. That is why it looked like an extra manual setup rather than the normal Compose environment.

### Containerized sequence — only after packaging the POC

The stock container image does not contain the POC. `pyproject.toml` pins `invenio-app-rdm==v15.0.0b9.dev0` and resolves `invenio-rdm-records` from PyPI. Those packages do not have the `/search/fulltext` route, the `rdm_fulltext_files` table, or the `invenio rdm-records fulltext` CLI.

So `invenio-cli containers start` alone starts a stock app, not the POC. The commands below only work after the POC is packaged into the image — for example with local path overrides for both sibling projects, or with POC wheels pinned in `pyproject.toml`, followed by `uv lock` and an image rebuild.

```bash
# after the image contains the POC code
invenio-cli containers start
```

Then:

```bash
docker compose -f docker-compose.full.yml exec web-ui invenio alembic upgrade
docker compose -f docker-compose.full.yml exec web-ui invenio index init
docker compose -f docker-compose.full.yml exec web-ui invenio rdm-records fulltext init-index
docker compose -f docker-compose.full.yml exec web-ui invenio rdm-records fulltext backfill --pid 8yvd2-k8372
```

Those commands use the container's Compose environment, not the host shell exports. The app container already has the database and search service names.

If you stay with the host-run POC (the temporary server, or `invenio-cli run` with the same `PYTHONPATH`), the host exports are required because that process is outside the Compose network and is loading the sibling POC sources through `PYTHONPATH`.

### What I would change in the instructions

I would present the modes as alternatives, not as one sequence:

- **Host-run POC:** the temporary server (or `invenio-cli run` with `PYTHONPATH`), plus explicit host variables when using the test cluster on 9201.
- **Stock container:** `invenio-cli containers start`, no host exports, but no POC code either.
- **Containerized POC:** package the sibling POC changes into the image first, then use the Compose environment.

The earlier runbook mixed the host-run mode with Compose infrastructure. That was the source of most of the confusion.

---

## 5. What is the separate full-text alias, and why should I have it?

### Alias versus index versus cluster

- A **cluster** is the OpenSearch server. Both 9200 and 9201 are clusters in this environment, even though they are both single-node development instances.
- An **index** is a collection of documents inside a cluster. The POC's concrete index is `cds-rdm-fulltext-files-v1.0.0`.
- An **alias** is a stable name that points to one or more indices. The POC's alias is `cds-rdm-fulltext-files`.

The application writes to and searches the alias, not the concrete index name:

```text
cds-rdm-fulltext-files  ->  cds-rdm-fulltext-files-v1.0.0
```

The alias is verified in this environment:

```bash
curl -sS 'http://127.0.0.1:9201/_cat/aliases/cds-rdm-fulltext-files?v'
```

The alias prefix comes from the application configuration:

```python
SEARCH_INDEX_PREFIX = "cds-rdm-"
RDM_FULLTEXT_INDEX = "fulltext-files"
```

Invenio's `build_alias_name()` combines the prefix and the logical name, producing `cds-rdm-fulltext-files`. The physical name adds `RDM_FULLTEXT_INDEX_SUFFIX`, producing `cds-rdm-fulltext-files-v1.0.0`.

### Why have an alias instead of writing the concrete index directly?

1. **Stable name in the application code.**
   The code always uses `cds-rdm-fulltext-files`. The physical index can be replaced without changing application code.

2. **Safer rebuilds and mapping changes.**
   Create a new physical index, backfill it, then atomically move the alias. The old index can be removed after verification. A direct concrete-index name makes that a code change or downtime.

3. **Versioned mapping and extractor changes.**
   A new mapping or a new extractor can produce `-v1.0.1`. The alias switch is the controlled cutover. The `extractor_version` stored per row makes selective re-extraction possible.

4. **Separation from the metadata index.**
   The POC's content index is separate from the metadata record index (`cds-rdm-records-*`). The alias makes that separation explicit. It prevents content mappings from colliding with metadata mappings and prevents large text from entering the record index.

5. **One logical target, independent of physical layout.**
   The alias can point to one index now and to a different index later. The application does not need to know which physical index is current.

6. **The prefix avoids collisions.**
   `SEARCH_INDEX_PREFIX = "cds-rdm-"` ensures the alias is namespaced for this deployment. Without it, a local cluster shared by several applications could have ambiguous index names.

### Is the alias a separate cluster?

No. An alias is not a cluster and not an index. It is a name pointing at `cds-rdm-fulltext-files-v1.0.0`, a separate **logical index** in the same cluster. That is a deliberate design choice:

- separate index: yes;
- separate cluster: not required.

The POC uses OpenSearch on 9201 because that is the stable test cluster in this environment. Production can put the content index in the same cluster as metadata search, as long as it is a separate index/alias.

### Do I strictly need the alias for a demo?

No. A one-off demo could write a single concrete index and query it by name. But then:

- changing the index name requires a code change;
- rebuilding the index requires downtime or an application change;
- mapping changes are harder to roll out;
- the content index is harder to distinguish from metadata indices.

The alias costs almost nothing and is the standard Invenio pattern. For a realistic POC, it is the right choice.

---

## 6. Why so many environment variables if the project is already running and containerized?

Because the POC was demonstrated with the **host-run application**, not with the containerized application.

The variables I listed were for this process:

```text
host Python process
  -> dev Postgres on localhost:5432
  -> test OpenSearch on localhost:9201
  -> local source trees through PYTHONPATH
```

In that mode, the process is outside Compose. It cannot resolve `db` or `search` as container DNS names, so it needs:

```text
INVENIO_SQLALCHEMY_DATABASE_URI=postgresql+psycopg2://...@localhost/cds-rdm
INVENIO_SEARCH_HOSTS='[{"host":"localhost","port":9201}]'
PYTHONPATH=/path/to/invenio-rdm-records
```

That is why those exports exist. They are not a requirement of the containerized project.

### In the containerized project

`docker-services.yml` already sets the important values for the Compose app:

```yaml
INVENIO_SEARCH_HOSTS=['search:9200']
INVENIO_SQLALCHEMY_DATABASE_URI=postgresql+psycopg2://cds-rdm:cds-rdm@db/cds-rdm
INVENIO_BROKER_URL=amqp://guest:guest@mq:5672/
INVENIO_CACHE_REDIS_URL=redis://cache:6379/0
```

In that mode you do not export them by hand. But the container image built from the current `pyproject.toml` is a **stock** image: it has the Compose environment, not the POC code. `invenio rdm-records fulltext` will be an unknown command in that image, because the POC CLI, model, and service come from the sibling checkouts.

For the POC, either:

1. package the sibling POC changes into the image with path overrides or POC wheels, then run commands through `web-ui`; or
2. keep using the host-run POC with the explicit `PYTHONPATH` and `INVENIO_*` variables.

Once the POC is packaged, the command is:

```bash
docker compose -f docker-compose.full.yml exec web-ui invenio rdm-records fulltext search 'FCC-ee'
```

The container then has both the environment and the POC code.

### Why `PYTHONPATH`?

Because the app was started from the local source checkout, not from an installed package in an image. `PYTHONPATH` tells Python where that source is. A built image that packages the POC already contains the code, so it does not need `PYTHONPATH`; a stock image does not contain the POC at all.

### Why the `INVENIO_` prefix?

- The **application** reads prefixed variables such as `INVENIO_SEARCH_HOSTS`.
- The test harness reads unprefixed variables such as `SEARCH_HOSTS`.
- That is a pytest convention, not a second application configuration.

### Why 9201 and not 9200?

Because the normal Compose dev search on 9200 was unreliable in this environment, and the test cluster on 9201 was stable. The POC was deliberately isolated there. The cost is that the Compose Dashboards, which points at 9200, cannot see it. That is a test-environment choice, not a design requirement.

### The corrected rule

Use one of these modes, not a mixture:

1. **Host-run POC:** export the host variables, use 9201 if that is the chosen cluster, and start the temporary server with `PYTHONPATH` pointing at the sibling sources.
2. **Stock container:** use `invenio-cli containers start`; no host exports, but no POC code either.
3. **Containerized POC:** first package the POC sources into the image; then use `invenio-cli containers start` and run CLI commands through `web-ui`. The Compose environment points at `search:9200`.
4. **Tests:** use the unprefixed test variables and the test database, not the app's prefixed variables.

---

## 7. Why create a new user when existing users already exist?

You are right: a new user is not required. The POC does not need a new account.

There are existing users in the local database:

```text
admin@demo.org
user@demo.org
mihaicojocaru0@outlook.com
mihaicojocaru2@outlook.com
```

Passwords are not stored in the repository, so I cannot tell you the password for those accounts. If you created `admin@demo.org` with the README command, its password is the one from that command (`123456` in the README example). But that is only true if it was created that way.

### What to do

- **If you know an existing password:** use that account. No new user.
- **If you do not know the password:** create a local throwaway user with a known password. Do not reset a shared demo account just to get into the POC.
- **Do not run `invenio-cli services setup` just to get a user.** That setup can recreate services and demo data; it is not a password-reset tool.

A local throwaway user can be created with:

```bash
docker compose -f docker-compose.full.yml exec web-ui \
  invenio users create poc@example.org \
  --password 'PocTest123!' --active --confirm
```

Granting superuser is optional and only needed for admin actions. Normal uploading, publishing, and searching need a login, not a superuser:

```bash
# only if you actually need admin actions
docker compose -f docker-compose.full.yml exec web-ui \
  invenio access allow superuser-access user poc@example.org
```

For the host-run mode, the equivalent commands need the host database environment:

```bash
PYTHONPATH=/home/mihai/projects/invenio-rdm-records \
INVENIO_SQLALCHEMY_DATABASE_URI='postgresql+psycopg2://cds-rdm:cds-rdm@localhost/cds-rdm' \
.venv/bin/invenio users create poc@example.org \
  --password 'PocTest123!' --active --confirm
```

But the simpler answer is: **use an existing login if you have it; create a throwaway only if you do not.**

---

## 8. Corrected manual flow

This is the clean version of the flow, without mixing host-run and container modes.

### Mode A — host-run POC (what was demonstrated)

1. Start the Compose infrastructure:

```bash
docker compose up -d
```

2. Apply the POC migration and create the content index once:

```bash
PYTHONPATH=/home/mihai/projects/invenio-rdm-records \
INVENIO_SQLALCHEMY_DATABASE_URI='postgresql+psycopg2://cds-rdm:cds-rdm@localhost/cds-rdm' \
INVENIO_SEARCH_HOSTS='[{"host":"localhost","port":9201}]' \
.venv/bin/invenio alembic upgrade
```

```bash
PYTHONPATH=/home/mihai/projects/invenio-rdm-records \
INVENIO_SQLALCHEMY_DATABASE_URI='postgresql+psycopg2://cds-rdm:cds-rdm@localhost/cds-rdm' \
INVENIO_SEARCH_HOSTS='[{"host":"localhost","port":9201}]' \
.venv/bin/invenio rdm-records fulltext init-index
```

Only if record links return 500 on that search cluster, initialize the normal metadata indices once as well:

```bash
PYTHONPATH=/home/mihai/projects/invenio-rdm-records \
INVENIO_SQLALCHEMY_DATABASE_URI='postgresql+psycopg2://cds-rdm:cds-rdm@localhost/cds-rdm' \
INVENIO_SEARCH_HOSTS='[{"host":"localhost","port":9201}]' \
.venv/bin/invenio index init
```

3. Backfill an existing record:

```bash
PYTHONPATH=/home/mihai/projects/invenio-rdm-records \
INVENIO_SQLALCHEMY_DATABASE_URI='postgresql+psycopg2://cds-rdm:cds-rdm@localhost/cds-rdm' \
INVENIO_SEARCH_HOSTS='[{"host":"localhost","port":9201}]' \
.venv/bin/invenio rdm-records fulltext backfill --pid 8yvd2-k8372
```

4. Start the host app:

```bash
INVENIO_SQLALCHEMY_DATABASE_URI='postgresql+psycopg2://cds-rdm:cds-rdm@localhost/cds-rdm' \
INVENIO_SEARCH_HOSTS='[{"host":"localhost","port":9201}]' \
PYTHONPATH=/home/mihai/projects/invenio-app-rdm:/home/mihai/projects/invenio-rdm-records \
.venv/bin/python /tmp/cds_fulltext_poc_server.py
```

If `/tmp/cds_fulltext_poc_server.py` is missing, recreate it with:

```python
import invenio_records_resources.services.errors as errors

if not hasattr(errors, "ContainerNotAllowedError"):
    class ContainerNotAllowedError(Exception):
        pass
    errors.ContainerNotAllowedError = ContainerNotAllowedError

from invenio_app.wsgi import application

application.run(
    host="127.0.0.1",
    port=5000,
    debug=False,
    ssl_context="adhoc",
)
```

This shim is only for the local source/dependency mismatch; it is not part of the POC feature.

5. Open:

```text
https://127.0.0.1:5000/search/fulltext?q=FCC-ee
```

6. Log in and upload a text file with a unique token, publish, and search for the token. Then upload a PDF and search for a phrase from it.

### Mode B — stock container versus containerized POC

`invenio-cli containers start` builds the stock app from the pinned dependencies. It does not include the POC changes, so it cannot run `fulltext init-index`, `fulltext backfill`, or the `/search/fulltext` route.

1. For the stock app, start it with:

```bash
invenio-cli containers setup   # first time only
invenio-cli containers start
```

But expect the POC commands to be unknown in that image.

2. To make it a containerized POC, package the sibling changes first:
   - add local path sources for `invenio-app-rdm` and `invenio-rdm-records` in `pyproject.toml`, or pin POC wheels;
   - run `uv lock`;
   - rebuild the image;
   - then start the stack.

3. After the image contains the POC code, run the one-time setup through the app container:

```bash
docker compose -f docker-compose.full.yml exec web-ui \
  invenio alembic upgrade

docker compose -f docker-compose.full.yml exec web-ui \
  invenio index init

docker compose -f docker-compose.full.yml exec web-ui \
  invenio rdm-records fulltext init-index

docker compose -f docker-compose.full.yml exec web-ui \
  invenio rdm-records fulltext backfill --pid 8yvd2-k8372
```

4. The containerized app uses the Compose search service at `search:9200`. If you want Dashboards to inspect it, the Compose `opensearch-dashboards` service is already pointed there.

5. Do not use the 9201 host variables in this mode. Do not export `PYTHONPATH`.

### Mode C — tests

```bash
cd /home/mihai/projects/cds-rdm/site

SEARCH_HOSTS='[{"host":"localhost","port":9201}]' \
SQLALCHEMY_DATABASE_URI='postgresql+psycopg2://cds-rdm:cds-rdm@localhost/cds-rdm-test' \
PYTHONPATH=/home/mihai/projects/invenio-rdm-records:/home/mihai/projects/cds-rdm/site \
.venv/bin/python -m pytest tests/test_fulltext.py -q
```

The suite covers:

- publish and extraction;
- restricted files and query-time authorization;
- CLI backfill;
- delete and restore;
- replacement;
- embargo lift;
- new versions.

It uses the deterministic fake extractor, so it does not prove Docling output quality. The real Docling extraction was verified separately on a born-digital article and a scanned poster.

---

## 9. Current state of this workspace

What I verified:

- `rdm_fulltext_files` exists and contains one row for `8yvd2-k8372` / `higgs-diphoton-mass.pdf`;
- the row has about 74,795 characters, `docling`, and version `1+docling-slim-2.155.0`;
- the alias `cds-rdm-fulltext-files` points to `cds-rdm-fulltext-files-v1.0.0` on 9201;
- CLI search for `FCC-ee` returns the record and file;
- `/search/fulltext?q=FCC-ee` returns 200 with the record title and file link;
- the record page and file download return 200 after initializing the metadata indices;
- the integration suite reports `8 passed, 1 skipped`.

What is not true in this workspace:

- the Compose Dashboards on 5601 was not running when checked;
- the Compose dev search on 9200 was unstable and not the cluster with the POC index;
- the POC index is on 9201, so the Compose Dashboards cannot show it without being pointed there;
- the POC table and index are not created by `docker compose up` alone;
- the stock container image does not contain the POC code, so `invenio-cli containers start` alone is not the POC;
- the POC code lives in the sibling source checkouts and was loaded with `PYTHONPATH`, not through the pinned packages;
- the host-run server uses a temporary compatibility shim because the local `invenio-app-rdm` source expects a newer `invenio-records-resources` than the installed one;
- the extracted text is unencrypted in the database and index.

The temporary server was running when this document was written. If it has stopped, start it with the Mode A command and use the same URLs.

---

## 10. Troubleshooting by symptom

| Symptom | Likely cause | Check or fix |
|---|---|---|
| `/search/fulltext` returns 404 | Feature disabled or route missing | Check `RDM_FULLTEXT_ENABLED=True`; run the local `invenio-app-rdm` source that contains the view |
| Search page returns no hits after publish | No worker consuming the `fulltext` queue, or extraction failed | Start a `fulltext` worker; inspect `status` and `error` |
| `relation "rdm_fulltext_files" does not exist` | Migration not applied | Run `invenio alembic upgrade` in the app environment |
| `index_not_found_exception` for `cds-rdm-fulltext-files` | Content alias not created | Run `invenio rdm-records fulltext init-index` |
| Record page returns 500 after clicking a search hit | Metadata indices missing on that cluster | Run `invenio index init` on the same cluster |
| Dashboards on 5601 shows no POC index | Dashboards points at 9200; POC index is on 9201 | Point Dashboards at 9201, or put the POC index on 9200 and use that cluster consistently |
| Dashboards on 5601 is unreachable | Dashboards service not started | Run `docker compose up -d opensearch-dashboards` |
| `9200` connection reset | Dev search cluster unstable | Use the stable test cluster on 9201, or repair/restart the 9200 service |
| `PYTHONPATH` import error | Running host code without the source paths | Add the source trees to `PYTHONPATH`; a built image that already packages the POC does not need it |
| `ContainerNotAllowedError` on app startup | Local app source and installed `invenio-records-resources` mismatch | Use the local-only shim for manual testing, or align the installed dependency versions |
| Restricted file appears in search for anonymous | Query-time re-authorization failed or the identity is wrong | Check the search identity and current RDM permissions; do not use the CLI `fulltext search` for access-control testing because it uses `system_identity` |

---

## 11. The two design points I would settle before calling this production-ready

1. **Should restricted file text be extracted at all?**
   The current POC stores an access snapshot and re-authorizes hits. That is correct for search results, but it stores restricted text in Postgres and OpenSearch. If CERN policy says restricted text must not leave the file store, add a policy gate that skips restricted files during extraction. This is a product/security decision, not a code detail.

2. **Which cluster owns the content index?**
   The POC demonstrated the feature on the isolated test cluster on 9201, while the normal Compose cluster is on 9200. Production should use one deliberate cluster and one deliberate alias. The current split is a test-environment convenience, not an architecture.

3. **How does the POC reach a container build?**
   The POC currently depends on sibling source checkouts through `PYTHONPATH`; it is not in the pinned `invenio-app-rdm` or `invenio-rdm-records` packages. A real containerized test needs path overrides or POC wheels, a refreshed lock file, and a rebuilt image. `invenio-cli containers start` alone builds the stock app, not the POC.

No commit or push was made.
