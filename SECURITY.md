# Security policy

GranuleDB reads a file an attacker could have written. The parser is therefore treated as
an **untrusted-input parser**, and the following properties are part of the contract:

* No `eval`, `exec`, `pickle`, `marshal`, or `shelve` anywhere in `src/`.
* Every record is bounds-checked before its payload is sliced; a length field is never
  trusted beyond the remaining file size.
* Every record payload is CRC-32C verified before decoding. A failing record stops the
  forward scan instead of raising.
* `decode_block` validates the point count, the delta-of-delta bucket widths, and the
  resulting timestamp ordering, raising `CorruptionError` with the byte offset.
* The HTTP server binds `127.0.0.1` by default, is read-only by default, and rejects any
  path outside its documented route table with a 404 JSON body.
* The lock file is created with `O_CREAT | O_EXCL` semantics where the platform allows it
  and never contains data.

## Reporting

Open a private security advisory on GitHub
(<https://github.com/woaibiancheng111/granuledb/security/advisories/new>) rather than a public
issue. Please include a minimal store file or the byte sequence that triggers the problem;
a `CorruptionError` message plus the offset is usually enough.

Expect an acknowledgement within a few days. This is a hobby-scale project, so there is no
formal SLA and no bug bounty.

## Supported versions

Only the latest released minor version receives fixes while the format is at version 1.

| version | supported |
|---|---|
| 0.1.x | yes |

## Hardening notes for operators

* A store file is a *data* file: do not serve it from a web root, and do not open stores
  written by people you do not trust with the HTTP server pointed at them.
* `serve()` exposes no write path today. If a future version adds one, it will be opt-in
  and documented here first.
* Running the CLI under a different user than the writer is fine — readers take no lock —
  but the `.granule-lock` file must be writable by the writer.