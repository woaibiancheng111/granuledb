# File format (version 1)

A GranuleDB store is one regular file. This document is the byte-level contract; the reader
in `format.py` and the recovery suite in `tests/test_recovery.py` are the executable
specifications.

All integers are little-endian. Timestamps are signed 64-bit nanoseconds since the Unix
epoch (UTC).

## Header — 64 bytes at offset 0

| offset | size | field | notes |
|---:|---:|---|---|
| 0 | 10 | `magic` | `b"GRANULEDB\x00"` |
| 10 | 1 | `format_version` | `1` |
| 11 | 1 | `flags` | bit 0 = clean shutdown marker |
| 12 | 4 | `header_crc32c` | CRC-32C of bytes `[0, 12)` |
| 16 | 8 | `created_ns` | i64 |
| 24 | 8 | `record_count_hint` | advisory, may be `0` |
| 32 | 32 | reserved | zero |

A reader validates the magic, the version, and the header CRC before touching anything
else. A file whose header CRC fails is rejected with `FormatError` and an offset of 0 —
there is no attempt to guess.

## Records

Every record after the header has a 14-byte frame:

| offset | size | field |
|---:|---:|---|
| 0 | 4 | `magic` = `b"RECD"` |
| 4 | 1 | `type` (see below) |
| 5 | 1 | `flags` (reserved, zero) |
| 6 | 4 | `payload_len` (u32, must be `<= 2^30`) |
| 10 | 4 | `crc32c(payload)` |
| 13 | `payload_len` | payload |

`record_total_len(payload_len) = 13 + payload_len`.

The canonical CRC is **CRC-32C** (Castagnoli polynomial `0x1EDC6F41`, reflected as
`0x82F63B78`, init `0xFFFFFFFF`, xor-out `0xFFFFFFFF`, table-driven). Reference vector:

```
crc32c(b"123456789") == 0xE3069283
```

A record whose magic, length, or CRC is wrong terminates the forward scan. Because records
are only appended, this is always a tail problem, never a hole.

### Type 1 — SCHEMA

| offset | size | field |
|---:|---:|---|
| 0 | 4 | `schema_version` = 1 |
| 4 | 2 | `block_points` |
| 6 | 2 | reserved |

Written once, immediately after the header of a fresh file.

### Type 2 — SERIES

| offset | size | field |
|---:|---:|---|
| 0 | 8 | `series_id` |
| 8 | 2 | `name_len` |
| 10 | 1 | `flags` |
| 11 | 5 | reserved |
| 16 | `name_len` | UTF-8 canonical series name |

The canonical name is `metric{k1="v1",k2="v2"}` with sorted keys, no spaces, and backslash
escaping for `\`, `"` and newline in label values. Series ids are assigned monotonically
starting at 1.

### Type 3 — BLOCK

| offset | size | field |
|---:|---:|---|
| 0 | 8 | `series_id` |
| 8 | 8 | `min_ts` |
| 16 | 8 | `max_ts` |
| 24 | 4 | `count` |
| 28 | 4 | `encoded_len` |
| 32 | `encoded_len` | Gorilla block (see below) |

`count` must equal the block's own point count; readers cross-check it as a cheap
structural assertion before decoding. `min_ts`/`max_ts` are the first and last timestamps.

### Type 4 — DELETE

| offset | size | field |
|---:|---:|---|
| 0 | 8 | `series_id` |
| 8 | 8 | `start_ns` |
| 16 | 8 | `end_ns` |
| 24 | 8 | `points_marked` |

`end_ns == 0x7FFFFFFFFFFFFFFF` means "to infinity". Deleted points remain in their blocks
until `compact()`; readers filter them out.

### Type 5 — COMMIT

| offset | size | field |
|---:|---:|---|
| 0 | 8 | `record_seq` |
| 8 | 8 | `record_count` |
| 16 | 8 | monotonic end offset |

Written by `flush()` and `close()` as a progress marker. It carries no data; it exists so a
reader can distinguish "cleanly flushed through here" from "the writer was mid-batch".

## Gorilla block payload

| offset | size | field |
|---:|---:|---|
| 0 | 4 | `count` (u32, `>= 1`) |
| 4 | 8 | `first_ts` (i64, raw) |
| 12 | 8 | `first_value` (IEEE-754 bits, raw) |
| 20 | … | timestamp delta-of-deltas, then value XORs, padded to a byte boundary |

The first timestamp is written raw. The **first delta** is also written raw as 64 bits, so
the second difference is available from the third sample onward.

Delta-of-delta buckets:

| condition | prefix | payload | bits |
|---|---|---:|---:|
| `dd == 0` | `0` | – | 1 |
| `-63 <= dd <= 64` | `10` | 7 bits, `dd + 63` | 9 |
| `-255 <= dd <= 256` | `110` | 9 bits, `dd + 255` | 12 |
| `-2047 <= dd <= 2048` | `1110` | 12 bits, `dd + 2047` | 16 |
| `-2**31 <= dd <= 2**31 - 1` | `11110` | 32 bits, two's complement | 37 |
| otherwise | `11111` | 64 bits, two's complement | 69 |

The 64-bit escape exists because GranuleDB timestamps are **nanoseconds**, not the
milliseconds Facebook's Gorilla used: a 32-bit bucket is a ±2.147 **second** window at that
resolution, and real monitoring data has scrape gaps, restarts and interval jitter far wider
than two seconds. In the original millisecond domain the same 32 bits covered ±24 days, which
is why one bucket sufficed there. Both escapes share the `1111` stem, so a decoder reads one
further bit to choose the payload width, and the four narrower buckets keep their exact bit
layout from the published Gorilla paper.

Values use the Gorilla XOR scheme with a reusable window:

* `xor == 0` → one `0` bit;
* else `1`, then `0` + `prev_width` meaningful bits when the previous window still covers
  the changed bits, else `1` + 5 bits `leading` + 6 bits width + the meaningful bits.

A width of 64 is encoded as the 6-bit value `0`.

## Reader algorithm

```
read header  -> validate magic, version, CRC
scan from 64 -> for each frame: validate magic, length, CRC, decode payload
                 stop at the first invalid frame, record it as a warning
writable open -> truncate to the last valid frame end, then append
```

Nothing in the read path raises on a damaged tail; damage is reported through
`StoreStats`/`VerifyReport`, and repaired only when the store is opened writable.

## Compatibility promises

* Version 1 files are readable by every 0.1.x release.
* Unknown record types are skipped, not fatal — that is the extension point.
* Fields marked reserved must be written as zero and ignored on read.
