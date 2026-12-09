# Record → Version → Files: The Exact Hierarchy

This document explains the hierarchy in InvenioRDM / CDS-RDM:

```text
Parent record
  └── Record version
        └── File entry
              └── Stored object (the actual bytes)
```

The most common mistake is to treat “a record” as one object that owns all
versions and all files. InvenioRDM separates three different things:

1. the **parent record** — the record family or concept;
2. the **record version** — one published, citable snapshot;
3. the **file entry** — one file key inside one version.

Access is split across those levels as well:

- **identity-based access** (owner, grants, secret links, communities) lives on
  the **parent** and applies across versions;
- **public/restricted protection** lives on the **record version** and applies
  only to that version;
- a file entry has only a `hidden` flag, **not** its own public/restricted ACL.

Below, “record” means one published version unless I explicitly say “parent” or
“record family”.

---

## 1. The hierarchy in one diagram

```text
PARENT RECORD  (the family / concept)
│
│  id           = P            (internal UUID, shared by every version)
│  pids         = concept DOI  (for example 10.1234/cds.12345)
│  access       = owner + grants + secret links + settings
│  communities  = CMS, ...     (parent-wide)
│
├── RECORD VERSION 1  (published)
│   │
│   │  id           = R1       (internal UUID, unique to this version)
│   │  parent_id    = P
│   │  versions.index = 1
│   │  pids         = version DOI
│   │  access.record = public
│   │  access.files  = public
│   │  files.enabled = true
│   │
│   ├── FILE ENTRY: paper.pdf
│   │     record_id = R1
│   │     key       = paper.pdf
│   │     object_version_id = O1
│   │     └── STORED OBJECT O1
│   │           └── file instance F1
│   │                 └── actual bytes in local/S3 storage
│   │
│   └── FILE ENTRY: figures.zip
│         record_id = R1
│         key       = figures.zip
│         object_version_id = O2
│
├── RECORD VERSION 2  (published, latest)
│   │
│   │  id           = R2
│   │  parent_id    = P
│   │  versions.index = 2
│   │  access.record = public
│   │  access.files  = restricted
│   │  files.enabled = true
│   │
│   ├── FILE ENTRY: paper.pdf      (separate entry from R1)
│   ├── FILE ENTRY: figures.zip    (separate entry from R1)
│   └── FILE ENTRY: appendix.pdf   (new in this version)
│
└── DRAFT FOR VERSION 3  (editable, not published)
    │
    │  id           = D3
    │  parent_id    = P
    │  versions.index = 3
    │  access.record = restricted
    │  access.files  = restricted
    │
    └── draft file entries, stored in the draft file table
```

The tree is logical. In the database, the levels are rows connected by foreign
keys; files are not literally nested inside the record JSON.

---

## 2. What each level is

### 2.1 Parent record — the family

The parent is the stable identity of the whole record family. It is what a
“concept DOI” identifies.

It owns:

- the **owner**;
- **access grants** for users, roles, or system roles;
- **secret links**;
- access **settings** (for example whether users may request access);
- **communities** the record belongs to;
- parent-level persistent identifiers (such as a concept DOI).

It does **not** own:

- the title, authors, description, or other bibliographic metadata;
- the files;
- the per-version `public` / `restricted` protection values.

Those belong to each version.

```text
Parent P
  id = 7f3c...          <- internal UUID
  concept DOI = 10.1234/cds.12345
  owner = Alice
  grant = Bob (view)
  community = CMS
```

The parent is the family. It is not itself “version 0”.

### 2.2 Record version — one citable snapshot

A record version is one published record. It has:

- its own internal UUID (`record.id`);
- a `parent_id` pointing to the family;
- a version index (`versions.index`, 1, 2, 3, ...);
- its own bibliographic metadata;
- its own PID (and usually its own version DOI);
- its own `access.record`, `access.files`, and `access.embargo`;
- its own files bucket and file entries;
- `versions.is_latest`, which says whether it is the newest published version.

Example:

```text
R1: parent_id = P, versions.index = 1, PID = 8yvd2-k8372
R2: parent_id = P, versions.index = 2, PID = 9ztw3-m9483
```

A record PID resolves **one version**, not the whole family. Version 1 remains
addressable even after version 2 becomes the latest version.

### 2.3 Draft — the editable state of one version

A draft is not another version. It is the editable state used before
publication.

A draft can be:

- the first publication of a new record;
- an edit of an already published version;
- the draft for a **new** version.

Drafts live in the draft tables and have their own files bucket. Draft files are
not public, even if the draft says `access.files: public`. Draft access requires
preview capability.

On publication, the draft becomes the record version. A draft is therefore a
state, not a separate level in the published hierarchy.

### 2.4 File entry — one key inside one version

A file entry is one row in the version’s file table. It has:

- `record_id` — the version it belongs to;
- `key` — the filename or path-like key, for example `paper.pdf`;
- checksum, size, mimetype, storage class, and optional metadata;
- `object_version_id` — a pointer to the stored object version;
- `access.hidden` — a visibility flag, not a confidentiality setting.

The key is unique **inside one record version**:

```text
unique (record_id, key)
```

The same key can exist in version 1 and version 2. Those are two different file
entries, not one shared file.

### 2.5 Stored object — the bytes

The file entry points to an object version, which points to a file instance.
The file instance records where the bytes are stored, their size, and their
checksum.

```text
rdm_records_files.object_version_id
  -> files_object.version_id
       -> files_files.id
            -> local/S3 storage
```

The storage layer does not enforce `access.files`. The application permission
checks around the record and file endpoints do.

---

## 3. Where access lives

There are three different access concepts, and they must not be conflated.

| Level | Field | Values | Scope | What it controls |
|---|---|---|---|---|
| Parent | `access.owned_by` | one user | all versions | ownership |
| Parent | `access.grants` | permission + subject | all versions | user/role/system-role access |
| Parent | `access.links` | permission + link | all versions | secret-link access |
| Parent | `access.settings` | request settings | all versions | access-request behavior |
| Parent | `communities` | community IDs | all versions | community membership and roles |
| Version | `access.record` | `public` / `restricted` | this version | metadata visibility |
| Version | `access.files` | `public` / `restricted` | this version | all normal files in this version |
| Version | `access.embargo` | active/until/reason | this version | time-based restriction |
| Version | `access.status` | derived | this version | `open`, `embargoed`, `restricted`, `metadata-only` |
| Version | `files.enabled` | `true` / `false` | this version | whether files exist at all |
| File | `access.hidden` | `true` / `false` | one file | presentation/derived-file visibility, **not** an ACL |

### 3.1 Parent access is family-wide

The owner, grants, secret links, settings, and communities are stored on the
parent. A `view` grant on the parent therefore normally gives access to every
version whose files are restricted.

If you remove Bob’s parent grant, Bob loses that access to all versions at once.
If you add a grant to the parent, it applies to existing and future versions.

CDS adds one deliberate exception: committee-referee grants encode the version
index in their origin, so they are scoped to the reviewed version and later
versions created after approval. That is a CDS-specific rule on top of the
normal parent-wide grant model.

### 3.2 Version access is per version

`access.record` and `access.files` are stored on the version. That means one
family can contain:

```text
v1: access.record = public,   access.files = public
v2: access.record = public,   access.files = restricted
v3: access.record = restricted, access.files = restricted
```

Version 1 can remain publicly downloadable while version 2’s files are private.
Changing version 2’s `access.files` does not change version 1.

One rule is enforced by the protection object:

> If `access.record` is `restricted`, then `access.files` is forced to
> `restricted`.

This is therefore not a meaningful state:

```json
{
  "record": "restricted",
  "files": "public"
}
```

### 3.3 File access is not a per-file public/restricted switch

There is no standard per-file `public` / `restricted` field. All normal files in
one version share the version’s `access.files` value.

The only per-file access-shaped field is:

```json
{
  "access": {
    "hidden": false
  }
}
```

`hidden` is a presentation/derived-file flag. It is used for things such as
generated media/tile files. It does **not** make a file confidential, and it
does not replace the version’s `access.files` check.

Media files are a separate bucket with a separate policy. For normal record
files, use `access.files`; for previews/media, check the media-file policy.

### 3.4 The permission chain

The base RDM policy builds access in this order:

```text
view  <  preview  <  edit  <  manage
```

- `view`: can read restricted metadata and restricted files.
- `preview`: can see drafts and previews.
- `edit`: can edit the record and its files.
- `manage`: can manage access, grants, and links.

The important consequences:

- A `view` grant is enough for a **published** restricted version.
- A `view` grant is **not** enough to see a draft; drafts need `preview`.
- The owner is in `can_manage`, so the owner can do all of the above.
- A community member with the relevant `view` role can enter `can_view`.
- A community curator can enter `can_manage`.
- Authentication alone is not an access grant.
- Administrators and system processes are added by the permission machinery.

### 3.5 Derived status

`access.status` is computed; it is not an independent switch.

| `access.record` | `access.files` | Files enabled? | Derived status |
|---|---|---|---|
| `public` | `public` | yes | `open` |
| `public` | `restricted` | yes | `restricted` |
| `restricted` | `restricted` | yes | `restricted` |
| `public` | `public` | no | `metadata-only` |
| any | any | active embargo | `embargoed` |

Do not use `access.status` alone to decide whether a file may be downloaded.
Read `access.record` and `access.files` as well.

---

## 4. Worked example

### 4.1 The family

```text
Parent P
  internal id: 7f3c2a10-...
  concept DOI: 10.1234/cds.12345
  owner: Alice
  grant: Bob -> view
  secret link: Carol -> view
  community: CMS
```

Alice owns the family. Bob has a parent-wide `view` grant. Carol has a `view`
secret link. CMS is the community.

### 4.2 Version 1

```text
Record R1
  PID: 8yvd2-k8372
  parent_id: P
  versions.index: 1
  versions.is_latest: false

  access.record: public
  access.files: public
  access.status: open

  files.enabled: true

  paper.pdf
  figures.zip
```

Anyone, including an anonymous visitor, can read the metadata and download both
files.

### 4.3 Version 2

```text
Record R2
  PID: 9ztw3-m9483
  parent_id: P
  versions.index: 2
  versions.is_latest: true

  access.record: public
  access.files: restricted
  access.status: restricted

  files.enabled: true

  paper.pdf       <- new file entry, not the same row as R1/paper.pdf
  figures.zip     <- new file entry
  appendix.pdf    <- new in this version
```

The metadata is public, but the files are restricted.

An anonymous visitor can see the record page and know that files are enabled,
but cannot list the filenames or download the content.

Alice, Bob, Carol, a CMS curator, and an administrator can list and download the
files.

### 4.4 Draft for version 3

```text
Draft D3
  id: D3
  parent_id: P
  versions.index: 3
  published: false

  access.record: restricted
  access.files: restricted
  access.status: restricted

  paper.pdf
```

The draft is visible only to identities with preview capability. A `view` grant
or `view` secret link is not enough for a draft.

When D3 is published, it becomes record version 3 with its own UUID, PID, files,
and access values.

---

## 5. The version 2 record as JSON

This is a trimmed manager-level view. Some fields are omitted for readability.

```json
{
  "id": "9ztw3-m9483",
  "pids": {
    "doi": {
      "identifier": "10.1234/cds.12345.2",
      "provider": "datacite"
    }
  },
  "parent": {
    "id": "7f3c2a10-...",
    "pids": {
      "doi": {
        "identifier": "10.1234/cds.12345",
        "provider": "datacite"
      }
    },
    "access": {
      "owned_by": {
        "user": "alice-uuid"
      },
      "grants": [
        {
          "permission": "view",
          "subject": {
            "type": "user",
            "id": "bob-uuid"
          },
          "origin": "manual"
        }
      ],
      "links": [
        {
          "id": "link-1",
          "permission": "view",
          "description": "Carol"
        }
      ],
      "settings": {
        "allow_user_requests": true,
        "allow_guest_requests": false,
        "secret_link_expiration": 30
      }
    },
    "communities": {
      "ids": ["cms-uuid"],
      "default": "cms-uuid"
    }
  },
  "versions": {
    "index": 2,
    "is_latest": true,
    "is_latest_draft": false
  },
  "access": {
    "record": "public",
    "files": "restricted",
    "embargo": {
      "active": false,
      "until": null,
      "reason": null
    },
    "status": "restricted"
  },
  "files": {
    "enabled": true,
    "count": 3,
    "entries": {
      "paper.pdf": {
        "key": "paper.pdf",
        "size": 2119432,
        "checksum": "md5:...",
        "mimetype": "application/pdf",
        "access": {
          "hidden": false
        }
      }
    }
  }
}
```

Important details about this JSON:

- `parent.access.grants` and `parent.access.links` are normally included only
  for identities with `manage` permission. Other users see the parent and its
  owner, but not the grant/link list.
- `files.entries` and `files.count` are normally included only for identities
  with `read_files`. An anonymous visitor to the restricted version may see that
  files are enabled, but not the filenames.
- `access.status` is derived. Do not send it back as if it were a protection
  switch.
- `parent.pids` is the concept identifier; `pids` on the version is the version
  identifier. PIDs are optional in general.

---

## 6. Who can see what

Using the example above:

| Identity | v1: public / public | v2: public / restricted | v3 draft: restricted |
|---|---|---|---|
| Anonymous visitor | metadata + both files | metadata only; no filenames or downloads | nothing |
| Logged-in user with no grant | metadata + both files | metadata only; no filenames or downloads | nothing |
| Bob, parent `view` grant | metadata + files | metadata + files | nothing; `view` is not `preview` |
| Carol, `view` secret link | metadata + files | metadata + files | nothing; `view` is not `preview` |
| Alice, owner | metadata + files + manage | metadata + files + manage | full access and management |
| CMS curator | metadata + files | metadata + files + curate/manage | full access and management |
| Administrator | everything | everything | everything |

“Full access” here means metadata, file listing, and file content.

If version 2’s `access.files` is changed to `public`, all three version 2 files
become public together. There is no need to change each file entry. Version 1 is
unaffected.

If Alice removes Bob’s parent grant, Bob loses restricted-file access to every
version. Public version 1 files remain public because their protection is
public, not because Bob has a grant.

---

## 7. Version vs revision vs draft

These three terms are easy to mix up.

### Version

A new citable snapshot with:

- a new record UUID;
- a new version index;
- a new record PID/DOI;
- its own metadata, access, files bucket, and file entries.

Created explicitly with the “new version” operation.

### Revision

An edit of an existing version. The record keeps:

- the same record UUID;
- the same version index;
- the same record PID;
- the same place in the version history.

Publishing the edit updates that version. The `revision` counter is an
optimistic-concurrency/edit counter, not the version number.

### Draft

The editable state used to prepare either:

- a first publication;
- a revision of an existing version;
- a new version.

A draft is not public and does not become citable until it is published.

```text
version index 1  ->  R1  (published)
version index 2  ->  R2  (published)
version index 3  ->  D3  (draft, not yet a record)
```

---

## 8. What happens when a new version is created

When a new version is created:

1. A new draft is created with a new UUID and the next version index.
2. The draft copies the previous version’s **access protection and embargo**.
3. The draft does **not** automatically copy the previous version’s files.
4. The user imports or uploads the files for the new version.
5. On publication, the draft becomes a new record version with its own bucket,
   file entries, PID, and metadata.
6. Parent-level owner, grants, links, settings, and communities are shared; they
   are not copied per version.

The “files are not copied” point is important:

```text
v1/paper.pdf  and  v2/paper.pdf
```

are two different file entries with two different `record_id` values. They may
have the same bytes, different bytes, the same checksum, or a different
checksum. The model treats them as independent files belonging to independent
versions.

This is also why the full-text table uses `(record_id, file_key)` as its unique
key rather than just `file_key`.

---

## 9. File identity and file-level details

### 9.1 One key per version

Within one record version, a file key is unique:

```text
unique (record_id, key)
```

The same key in another version is allowed:

```text
rdm_records_files:
  record_id = R1, key = paper.pdf, object_version_id = O1
  record_id = R2, key = paper.pdf, object_version_id = O3
```

Those are different file entries. They can point to different object versions
and different bytes.

### 9.2 `files.enabled` is not a permission

`files.enabled` says whether the version has normal files at all.

```text
files.enabled = false
access.record = public
access.files = public
status = metadata-only
```

A metadata-only record has no normal files to download. This is separate from
`access.files = restricted`, which means files exist but are protected.

### 9.3 `access.hidden` is not confidentiality

`access.hidden` is a per-file flag used for presentation and derived files. It
is not a public/restricted switch.

For normal files, the real read check is the version’s `access.files`.
For media files, a separate media-file policy applies.

The full-text eligibility code also excludes hidden files, but that is an
indexing rule, not a confidentiality rule.

### 9.4 Draft files are separate

Draft files live in the draft file table and draft bucket. They are not the
published version’s files until publication.

A draft can therefore say:

```json
{
  "access": {
    "record": "public",
    "files": "public"
  }
}
```

and still be inaccessible to the public, because drafts require preview
capability.

---

## 10. Database map

The main tables are:

| Table | What it stores |
|---|---|
| `rdm_parents_metadata` | parent UUID and parent JSON, including parent access and PIDs |
| `rdm_parents_community` | parent-to-community relationships |
| `rdm_records_metadata` | published record versions: UUID, parent UUID, version index, bucket, JSON |
| `rdm_versions_state` | latest published version and next draft for a parent |
| `rdm_records_files` | normal file entries for published versions |
| `rdm_drafts_metadata` | draft metadata |
| `rdm_drafts_files` | draft file entries |
| `files_bucket` | file buckets |
| `files_object` | object versions |
| `files_files` | file instances and storage locations |

For the example:

```text
rdm_parents_metadata
  id = P
  json.access = owner Alice, grant Bob, link Carol, settings
  json.pids   = concept DOI

rdm_parents_community
  parent_id = P, community_id = CMS

rdm_records_metadata
  id = R1, parent_id = P, index = 1, bucket_id = B1
  id = R2, parent_id = P, index = 2, bucket_id = B2

rdm_versions_state
  parent_id   = P
  latest_id   = R2
  latest_index = 2
  next_draft_id = D3

rdm_records_files
  record_id = R1, key = paper.pdf,    object_version_id = O1
  record_id = R1, key = figures.zip,  object_version_id = O2
  record_id = R2, key = paper.pdf,    object_version_id = O3
  record_id = R2, key = figures.zip,  object_version_id = O4
  record_id = R2, key = appendix.pdf, object_version_id = O5

rdm_drafts_metadata
  id = D3, parent_id = P, index = 3

rdm_drafts_files
  record_id = D3, key = paper.pdf, object_version_id = O6

files_object
  version_id = O1 ... O6
  file_id    = F1 ... F6
  bucket_id  = B1 or B2

files_files
  id = F1 ... F6
  uri, size, checksum, storage class
```

The actual bytes are not stored in these database rows. They live in the
configured local or S3-backed storage.

---

## 11. How the full-text POC maps onto this hierarchy

The full-text table follows the same shape:

```text
one row per (record version, file key)
```

It stores:

- `record_id` — the version UUID;
- `parent_id` — the family UUID;
- `version_index` — the version number;
- `file_key` — the key inside that version;
- `file_id` — the stored file instance;
- extracted text and extraction metadata.

Its unique key is:

```text
(record_id, file_key)
```

So these are different rows:

```text
(R1, paper.pdf)
(R2, paper.pdf)
```

That is correct: version 2’s `paper.pdf` is a different file entry and may have
different bytes or different access.

The access decision for full text must use the **current record version**:

```text
record.files.enabled
record.access.protection.record
record.access.protection.files
record.access.embargo.active
record.files.entries[key].access.hidden
```

The current public-text eligibility rule is deliberately strict:

```text
files enabled
record metadata public
files public
no active embargo
file not hidden
```

A public record with restricted files is therefore not eligible for the public
content index. If access changes later, the content documents must be
re-projected or deleted; the stored extracted text must not remain searchable
under the old access assumption.

---

## 12. Rules to remember

1. **Parent = family.** It holds owner, grants, links, settings, communities,
   and concept identifiers. It does not hold files or bibliographic metadata.
2. **Record version = one citable snapshot.** It has its own UUID, index, PID,
   metadata, access, and file set.
3. **File entry = one key in one version.** The same key in two versions is two
   different files.
4. **Parent access is family-wide.** Owner/grants/links/communities apply across
   versions, with CDS committee-referee grants as a version-scoped exception.
5. **Version protection is per version.** One version can be public while
   another is restricted.
6. **`access.record` controls metadata; `access.files` controls all normal files
   in that version.**
7. **There is no per-file public/restricted ACL.** `access.hidden` is a
   presentation flag, not confidentiality.
8. **A restricted record forces restricted files.**
9. **A draft is not public.** A `view` grant is not enough for a draft; drafts
   need preview capability.
10. **A new version does not copy files.** It copies access, but files must be
    imported into the new version.
11. **Editing an existing version does not create a new version.** It updates the
    same version through a draft.
12. **Storage does not enforce this.** Application permission checks do. Direct
    access to S3, the local volume, or the database bypasses `access.files`.

---

## 13. Source of truth

The main implementation references are:

- `invenio_rdm_records/records/api.py` — `RDMParent`, `RDMRecord`,
  `RDMFileRecord`;
- `invenio_rdm_records/records/models.py` — `RDMParentMetadata`,
  `RDMRecordMetadata`, `RDMFileRecordMetadata`, `RDMVersionsState`;
- `invenio_drafts_resources/records/models.py` — `ParentRecordMixin`,
  `ParentRecordStateMixin`, draft metadata;
- `invenio_records_resources/records/api.py` — `FileRecord`, `FileAccess`;
- `invenio_rdm_records/records/systemfields/access/` — parent/record access
  objects and protection rules;
- `invenio_rdm_records/services/permissions.py` — `can_read`,
  `can_read_files`, `can_view`, `can_manage`;
- `invenio_rdm_records/services/components/access.py` — access copying on
  create, edit, publish, and new version;
- `site/cds_rdm/permissions.py` — CDS additions such as archiver and committee
  access;
- `site/cds_rdm/generators.py` — `CommitteeRefereeVersionGrant` and other
  version-scoped rules.

The short version to carry away:

> The parent is the family, the record version is the citable snapshot, and each
> file belongs to exactly one version. Identity access is shared at the parent
> level; public/restricted protection is decided per version; file entries
> themselves do not carry a public/restricted ACL.
