# `access.files` Explained

This document explains what `access.files` means in InvenioRDM / CDS-RDM,
where it is stored, how it becomes an authorization decision, and what it does
**not** do.

The short version:

> `access.files` is a single `public` / `restricted` switch on a **record
> version**. It selects the permission-policy branch used for the record's
> normal files. It is not a per-file ACL and it does not contain user names.

The detailed version matters because “restricted” does not mean “only the
owner”, and a public record can have private files.

---

## 1. The field in one record

A published record contains an access object like this:

```json
{
  "id": "abcde-12345",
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
    "enabled": true
  }
}
```

The two independent protection axes are:

| Field | Protects | Allowed values |
|---|---|---|
| `access.record` | Record metadata: title, authors, description, etc. | `public`, `restricted` |
| `access.files` | The normal files attached to that record version | `public`, `restricted` |

`access.status` is **derived**, not an independent permission switch. It is one
of `open`, `embargoed`, `restricted`, or `metadata-only`.

A useful mental model:

```text
access.record  -> may I see the record page / metadata?
access.files   -> may I see and download the files?
```

Those questions are related but not identical. A record can be public while its
files are restricted. That is the common “public metadata, private files” case.

---

## 2. What `access.files` is not

It is important to rule out several plausible but incorrect interpretations.

### It is not a per-file setting

`access.files` applies to the **whole files bucket of one record version**.
If a record has:

```text
paper.pdf
dataset.csv
appendix.pdf
```

and `access.files` is `restricted`, then all three are restricted together.
There is no standard per-file `public` / `restricted` switch.

If one file must be public and another must be private, the standard model
cannot express that directly. The usual options are:

- split the material into separate records;
- keep all files restricted;
- add a custom access layer, which is a larger design change.

### It is not a user or group list

`access.files` does not contain user IDs, email addresses, or group names.
Those live in the **parent record's access grants and secret links**, and in
roles / community membership.

### It is not “only the owner can access”

A restricted record or restricted file set can be accessed by:

- the record owner;
- users with an access grant;
- holders of a valid secret link;
- users with the right CDS role;
- community curators/managers, depending on the policy;
- administrators/superusers;
- internal system processes.

The exact list is the permission policy's job.

### It is not the storage-layer ACL

`access.files` is enforced by application permission checks around the record
and file endpoints. It does not encrypt files, and it does not by itself stop
someone who has direct access to the underlying S3 bucket, local volume, or
database.

That distinction matters for derived data such as extracted full text: copying
text out of a restricted file creates a new copy that must be protected too.

### It is not the same as `files.enabled`

`files.enabled` says whether the record has files at all. `access.files` says
who may access those files once they exist. A public record with files disabled
is “metadata-only”, not “public files”.

---

## 3. Valid combinations and what the UI calls them

The protection object enforces one important rule:

> If `access.record` is `restricted`, `access.files` is forced to `restricted`.

In other words, this is not a meaningful state:

```json
{
  "record": "restricted",
  "files": "public"
}
```

The `Protection` class sets the record first; setting a restricted record also
sets its files to restricted. A subsequent attempt to set files to public is
also forced back to restricted.

The meaningful states are:

| `access.record` | `access.files` | Files enabled? | Derived status | Typical UI label |
|---|---|---|---|---|
| `public` | `public` | yes | `open` | Public |
| `public` | `restricted` | yes | `restricted` | Public with restricted files |
| `restricted` | `restricted` | yes | `restricted` | Restricted |
| `public` | `public` | no | `metadata-only` | Metadata-only |
| either | either | — | `embargoed` while an embargo is active | Embargoed |

The `restricted` status covers both “public record, restricted files” and
“fully restricted record”. The UI distinguishes them by looking at both
`access.record` and `access.files`. Do not use `access.status` alone to decide
what a user may download.

### Embargo

An active embargo can be:

- **full-record embargo**: metadata and files are unavailable until the date;
- **files-only embargo**: metadata is public, files become public on the date.

When an embargo expires, the normal lifting path makes the protected material
public. Before that point, the permission checks still see restricted
protection values. Treat `access.files` as part of that state, not as a
replacement for embargo logic.

---

## 4. How the field becomes a permission decision

The important policy definitions are in:

```text
../invenio-rdm-records/invenio_rdm_records/services/permissions.py
```

The simplified core is:

```python
can_read = [
    IfRestricted("record", then_=SameAs("can_view"), else_=SameAs("can_all")),
]

can_read_files = [
    IfRestricted("files", then_=SameAs("can_view"), else_=SameAs("can_all")),
    ResourceAccessToken("read"),
]

can_get_content_files = [
    IfTransferType(LOCAL_TRANSFER_TYPE, SameAs("can_read_files")),
    SystemProcess(),
]
```

Read that as two branches.

### Public branch

If `access.files == "public"`, `can_read_files` delegates to `can_all`:

```text
can_all = AnyUser + SystemProcess
```

That means an anonymous visitor is allowed by the file-permission branch to
read the files. Authentication is not required for a public file. Other layers
(record visibility, community visibility, request state, or a custom policy)
can still deny the request; `access.files` is not the only gate in the system.

### Restricted branch

If `access.files == "restricted"`, `can_read_files` delegates to `can_view`.
`can_view` is an aggregate of several increasingly powerful policies:

```text
can_manage  = record owner
            + community curate role
            + AccessGrant("manage")
            + SystemProcess

can_curate  = can_manage
            + AccessGrant("edit")
            + SecretLinks("edit")

can_review  = can_curate
            + submission reviewer

can_preview = can_review
            + AccessGrant("preview")
            + SecretLinks("preview")
            + request reviewers
            + user manager

can_view    = can_preview
            + AccessGrant("view")
            + SecretLinks("view")
            + community inclusion reviewers
            + community view role
```

This is why “restricted” is not “nobody”. A user with a `view` grant, an
`edit` grant, a `manage` grant, or a valid secret link can reach the restricted
branch. So can the owner and the relevant administrators.

### CDS additions

CDS extends the base policy in:

```text
site/cds_rdm/permissions.py
```

It adds these generators to `can_read_files` and `can_get_content_files`:

- `ArchiverRead()` — the `archiver-read-all` role;
- `CommitteeRefereeVersionGrant()` — committee referees, scoped by version;
- `InspireHarvester()` — the `inspire-harvester` role.

Those roles can therefore read restricted files even without a normal grant.

### `read_files` versus `get_content_files`

`read_files` is the main file-access action. It controls the file listing and
the normal file read path. `get_content_files` is the lower-level content
retrieval action. For local storage, it delegates to `read_files`; system
processes are also allowed.

In day-to-day reasoning, start with `read_files`. When implementing a new
download or full-text path, check the content action as well, because that is
the action the file-serving layer uses.

---

## 5. Worked example: a public record with restricted files

Consider one published record version:

```text
Record PID: abcde-12345
Version:    2
Owner:      Alice

access:
  record: public
  files: restricted

Files:
  paper.pdf
  dataset.csv
  appendix.pdf
```

The parent record has:

```json
{
  "access": {
    "owned_by": {
      "user": "1"
    },
    "grants": [
      {
        "subject": {
          "type": "user",
          "id": "42"
        },
        "permission": "view",
        "origin": "api:1"
      }
    ],
    "links": []
  }
}
```

Now evaluate several identities.

### 5.1 The decision table

| Identity | Can read metadata? | Can list files? | Can download files? | Why |
|---|---|---|---|---|
| Anonymous visitor | Yes | No | No | `access.record=public`; `access.files=restricted` and no `can_view` |
| Logged-in user with no grant | Yes | No | No | Authentication alone does not enter `can_view` |
| Alice, the owner | Yes | Yes | Yes | `RecordOwners` is part of `can_manage`, which reaches `can_view` |
| Bob, user `42`, with a `view` grant | Yes | Yes | Yes | `AccessGrant("view")` reaches `can_view` |
| Carol, holder of a valid `view` secret link | Yes | Yes | Yes | `SecretLinks("view")` reaches `can_view` |
| Dave, `archiver-read-all` | Yes | Yes | Yes | CDS adds `ArchiverRead` to `read_files` |
| Erin, superuser/admin | Yes | Yes | Yes | `superuser-access` is always added by the permission machinery |
| Frank, committee referee for this version | Yes | Yes | Yes | CDS `CommitteeRefereeVersionGrant`, subject to its version rule |
| An authenticated user with no grant, link, ownership, community role, or CDS role | Yes | No | No | Authentication alone is not an access grant |

The crucial row is the first one: the record is public, but the files are not.

### 5.2 What each user sees in the API

For an anonymous request to `GET /api/records/abcde-12345`, the response can
still include the record and its `access` object:

```json
{
  "id": "abcde-12345",
  "access": {
    "record": "public",
    "files": "restricted",
    "status": "restricted"
  },
  "files": {
    "enabled": true
  }
}
```

The file entries are normally omitted because the serializer's file fields
require `read_files`. The anonymous user may know that files exist, but does
not get the filenames or download links.

For Alice or Bob, the same record can include file entries and content links:

```json
{
  "id": "abcde-12345",
  "files": {
    "enabled": true,
    "count": 3,
    "entries": {
      "paper.pdf": {
        "key": "paper.pdf",
        "size": 2013863
      },
      "dataset.csv": {
        "key": "dataset.csv",
        "size": 48211
      },
      "appendix.pdf": {
        "key": "appendix.pdf",
        "size": 912004
      }
    }
  }
}
```

The exact response shape depends on the serializer and the endpoint version,
but the security rule is stable: file entries and file content require
`read_files`.

### 5.3 All three files move together

If Alice later changes the record to:

```json
{
  "access": {
    "record": "public",
    "files": "public"
  }
}
```

then all three files become publicly downloadable. There is no need to change
each file entry.

If Alice changes it back to `restricted`, all three become restricted again.
The files themselves did not move; the authorization decision changed.

### 5.4 Compare with a fully public record

For a record `fghij-67890` with:

```json
{
  "access": {
    "record": "public",
    "files": "public"
  }
}
```

the anonymous decision becomes:

```text
can_read       -> can_all -> allowed
can_read_files -> can_all -> allowed
```

At the file-permission layer, no login, grant, secret link, or role is
required.

### 5.5 Compare with a fully restricted record

For a record `klmno-24680` with:

```json
{
  "access": {
    "record": "restricted",
    "files": "restricted"
  }
}
```

an anonymous user cannot read the metadata either. The record does not appear
as a normal public search result. Access grants and roles again decide who can
view it.

---

## 6. Grants, links, and requests in practice

`access.files` is only one input. The parent record supplies the identities
that can enter the restricted branch.

### 6.1 Creating a user grant

The owner (or another manager) can create a grant through the access API:

```http
POST /api/records/abcde-12345/access/grants
Content-Type: application/json

{
  "grants": [
    {
      "subject": {
        "type": "user",
        "id": "42"
      },
      "permission": "view",
      "notify": true
    }
  ]
}
```

The resulting parent data is approximately:

```json
{
  "access": {
    "grants": [
      {
        "subject": {
          "type": "user",
          "id": "42"
        },
        "permission": "view",
        "origin": "api:1"
      }
    ]
  }
}
```

The `view` permission is enough to pass the restricted `access.files` branch.
`preview`, `edit`, and `manage` also reach `can_view` through the policy chain,
but they grant additional capabilities as well.

The standard permission levels used by the UI/API are:

| Grant permission | Intended meaning |
|---|---|
| `view` | Can view the record and its files |
| `preview` | Can preview the record, including drafts / workflow contexts |
| `edit` | Can edit the record |
| `manage` | Can manage the record and its access settings |

For “let this person download the restricted PDFs”, `view` is the normal
choice.

### 6.2 Group grants

The grant subject can also be a group/role:

```json
{
  "subject": {
    "type": "role",
    "id": "some-group"
  },
  "permission": "view"
}
```

In this codebase the group subject type is `role`. Group support depends on
the instance configuration (`USERS_RESOURCES_GROUPS_ENABLED`).

### 6.3 Secret links

A secret link is another parent-level way into the restricted branch:

```http
POST /api/records/abcde-12345/access/links
Content-Type: application/json

{
  "permission": "view",
  "description": "External reviewer"
}
```

The response contains a token/URL. A holder of a valid, unexpired `view` link
can read the record's files without having a user account grant.

Secret links are useful for temporary external access, but they are bearer
credentials: anyone with the URL can use them until they expire or are
revoked.

### 6.4 Access requests

A user who can see the public metadata but cannot read the restricted files can
request access:

```http
POST /api/records/abcde-12345/access/request
Content-Type: application/json

{
  "email": "bob@example.org",
  "full_name": "Bob Example",
  "message": "I need the dataset for replication.",
  "consent_to_share_personal_data": "true"
}
```

The request is normally routed to the record owner. If an authenticated
user's request is approved, the result is a `view` grant on the parent record.
If a guest request is approved, the result is a secret link instead, because a
guest has no user account to attach a grant to.

A fully restricted record is different: the user cannot read the metadata, so
the normal request flow is not reachable in the same way.

---

## 7. Where `access.files` is checked

The field is persisted in the record/draft JSON and indexed in OpenSearch. The
important checks are:

| Operation | Permission / check | Effect of `access.files=restricted` |
|---|---|---|
| Read record metadata | `can_read`, based on `access.record` | No effect; public metadata remains public |
| List files | `read_files` | Requires `can_view` |
| Download file content | content check / `read_files` | Requires `can_view` |
| Search records | `can_read` based on `access.record`, plus field-level file serialization | Public record may match; file entries/links are not exposed without `read_files` |
| Manage grants/links | `manage` | Only managers can see or change them |
| Draft file access | `can_draft_read_files` (`can_preview`) | Draft files are not public even if the intended published `access.files` is public |

### Why a draft is different

Before publication, file access is governed by `can_preview`, not by the
published `access.files` value. A draft is a work in progress and is visible
only to the owner, reviewers, and other preview-capable identities.

So this draft:

```json
{
  "access": {
    "record": "public",
    "files": "public"
  }
}
```

is still not publicly downloadable as a draft. The `public` values describe
what should happen **after publication**.

### What happens in search

OpenSearch contains `access.record` and `access.files`. Record search is
primarily filtered by `can_read`, which follows `access.record`; `access.files`
does not normally remove a public record from metadata search results. Instead,
the file fields in the result are serialized only for identities with
`read_files`.

A public record with restricted files can therefore appear in search results,
but the file entries are hidden from users who do not have `read_files`.

Do not write a new search endpoint that checks only `access.record` and then
returns file names, snippets, or links. A public record does not imply public
files, even when the record itself legitimately appears in the results.

---

## 8. Versions: what is shared and what is not

This is one of the easiest places to make a mistake.

### Per-version

`access.files` lives on the **record version** (and its draft). Each version
has its own access object. Creating a new version normally copies the previous
version's access, but the value can be changed before publishing the new
version.

Example:

```text
Parent record: abcde

Version 1: access.record=public, access.files=public
Version 2: access.record=public, access.files=restricted
```

Version 1 remains publicly downloadable (subject to its own state), while
version 2's files are restricted. The parent is the same, but the file
protection is not.

### Parent-wide

The following live on the parent and therefore apply across versions:

- `parent.access.owned_by` — the owner;
- `parent.access.grants` — user/group grants;
- `parent.access.links` — secret links.

A `view` grant on the parent normally gives that user access to every version
whose `access.files` is restricted, subject to the version being readable.

CDS's committee referee grant is a deliberate exception: its `origin` encodes a
version index, and `CommitteeRefereeVersionGrant` checks the version index of
the record before returning the grant's need. That is a CDS-specific constraint
on top of the normal parent grant model.

### Changing access after publication

For a published record, access changes go through a draft and a new publish
cycle. Do not patch the published record's JSON directly. The standard flow is:

```text
edit published record -> draft with modified access -> publish
```

That keeps the version history and the access transition consistent.

---

## 9. Scope: normal files versus media files

`access.files` applies to the record's **normal files** bucket, the one served
under endpoints such as:

```text
/api/records/<pid>/files
/api/records/<pid>/files/<key>/content
```

InvenioRDM also has a separate **media files** bucket, used for previews and
media representations. Its permission policy is separate. In the base policy,
media file reads are tied to `access.record` rather than `access.files`:

```python
can_media_read_files = [
    IfRestricted("record", then_=SameAs("can_view"), else_=SameAs("can_all")),
    ResourceAccessToken("read"),
]
```

So this guide's statements about `access.files` are about the normal files
bucket. If you are working with thumbnails, previews, or other media files,
check the media-file policy separately.

---

## 10. Common misconceptions

| Misconception | Correct statement |
|---|---|
| “`access.files=restricted` means only the owner can download.” | No. Owners, grantees, secret-link holders, relevant roles, community curators, and admins can enter the restricted branch. |
| “A public record means its files are public.” | No. `access.record` and `access.files` are independent; public metadata with restricted files is a normal state. |
| “Authentication is enough to download restricted files.” | No. A logged-in user with no grant, link, role, or ownership does not pass `can_view`. |
| “I can set access on individual files.” | No. `access.files` applies to all normal files in that version. Use separate records or a custom layer if per-file confidentiality is required. |
| “Changing `access.files` re-encrypts or moves the files.” | No. It changes the authorization decision. The bytes stay where they are unless a storage implementation explicitly moves them. |
| “The storage bucket enforces this by itself.” | No. The application endpoints enforce it. Direct storage credentials bypass the policy. |
| “I can check only `access.record` in a search or full-text implementation.” | No. A public record can have restricted files; check the current file permission too. |
| “A grant on one version only affects that version.” | Normally grants are parent-wide. CDS committee referee grants are the special version-scoped case. |
| “Draft access is public because the draft says `files: public`.” | No. Drafts require preview capability; the public value takes effect on publication. |

---

## 11. How to inspect effective access

At the API level, read the record and then let the service evaluate the
permission. Do not infer the result from JSON alone.

A Python sketch:

```python
from invenio_rdm_records.proxies import current_rdm_records_service

record_item = current_rdm_records_service.read(identity, "abcde-12345")
record = record_item._record

can_read_metadata = current_rdm_records_service.check_permission(
    identity, "read", record=record
)
can_read_files = current_rdm_records_service.check_permission(
    identity, "read_files", record=record
)
can_get_content = current_rdm_records_service.check_permission(
    identity, "get_content_files", record=record
)
```

The exact service method can vary by version, but the important part is the
action names:

```text
read              -> metadata
read_files        -> file listing / normal file access
get_content_files -> content retrieval path
```

Use the same identity object that the request would use. An `Identity` is not
just a user ID; it carries the user's roles, group needs, community needs, and
secret-link needs.

At the command line, the ordinary API is usually the easiest check:

```bash
curl -i http://localhost:5000/api/records/abcde-12345
curl -i http://localhost:5000/api/records/abcde-12345/files
curl -i http://localhost:5000/api/records/abcde-12345/files/paper.pdf/content
```

Run those as an anonymous client, as the owner, and as a granted user. The
difference between “metadata 200” and “files 403” is the practical meaning of
`access.files=restricted`.

---

## 12. A compact decision diagram

```text
Request for a record file
        |
        v
Is access.record readable?
        |
        +-- no --> deny metadata and files (unless a role/grant/link applies)
        |
        +-- yes
              |
              v
        Is access.files public?
              |
              +-- yes --> allow (can_all; anonymous included)
              |
              +-- no
                    |
                    v
              Does the identity satisfy can_view?
                    |
                    +-- owner / grant / secret link / role /
                    |   community curator / admin / system process
                    |       --> allow
                    |
                    +-- otherwise --> deny file list and content
```

The second branch is the one people forget: a public record can still deny the
file request.

---

## 13. Code map

If you need to trace or change this behavior, start here:

| Path | What it does |
|---|---|
| `../invenio-rdm-records/invenio_rdm_records/records/systemfields/access/protection.py` | Defines `Visibility`, `Protection`, and the record/files coercion rule |
| `../invenio-rdm-records/invenio_rdm_records/records/systemfields/access/field/record.py` | Defines `RecordAccess`, `access.status`, dump/load behavior |
| `../invenio-rdm-records/invenio_rdm_records/services/permissions.py` | Defines `can_read`, `can_read_files`, `can_get_content_files`, and the `can_view` chain |
| `../invenio-rdm-records/invenio_rdm_records/services/access/service.py` | Creates/reads/updates grants, links, access requests, and access settings |
| `../invenio-rdm-records/invenio_rdm_records/records/systemfields/access/grants.py` | Grant subjects, needs, tokens, and grant serialization |
| `../invenio-rdm-records/invenio_rdm_records/records/systemfields/access/links.py` | Secret-link handling |
| `../invenio-rdm-records/invenio_rdm_records/records/api.py` | Record/draft `access` field, file entries dumping, and the public-record/restricted-files special case |
| `../invenio-rdm-records/invenio_rdm_records/services/schemas/files.py` | File-field permissions; `entries` requires `read_files` |
| `site/cds_rdm/permissions.py` | CDS additions to `read_files` and `get_content_files` |
| `site/cds_rdm/generators.py` | CDS-specific generators, including committee referee and archiver roles |

---

## 14. The one-paragraph summary

`access.files` is a per-version `public`/`restricted` switch for the record's
normal files. When it is `public`, the policy uses `can_all`, so anonymous users
can read the files. When it is `restricted`, the policy uses `can_view`, which
includes the owner, access grantees, secret-link holders, relevant community
roles, reviewers/managers, administrators, system processes, and CDS-specific
roles such as archivers, harvesters, and committee referees. It does not create
per-file permissions, does not hide public metadata, does not move or encrypt
the bytes, and does not replace the current permission check in a search or
full-text pipeline. The safe rule is: **use `access.record` for metadata, use
`access.files` for the normal files, and always evaluate the current
`read_files`/content permission for the actual identity instead of inferring
access from the JSON alone.**
