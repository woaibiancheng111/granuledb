# GranuleDB documentation

Read in this order. Each file is short and normative: if the code disagrees with a
document, the document is the bug to fix or the specification to change deliberately.

| file | what it settles |
|---|---|
| [`../README.md`](../README.md) | What this is, why it exists, how to install it, what it costs. |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Why one append-only file, why Gorilla, why not SQLite, how it fails. |
| [`FORMAT.md`](FORMAT.md) | The byte-level file format, version 1. Header, records, block payload, reader algorithm. |
| [`CONTRACT.md`](CONTRACT.md) | The normative module API: every public signature in the package. |
| [`QUERY.md`](QUERY.md) | The exact PromQL subset that parses, and everything that raises. |
| [`CLI.md`](CLI.md) | Every `granule` subcommand, its flags, its output formats, its exit codes. |
| [`TUI.md`](TUI.md) | The curses dashboard: layout, keys, degradation rules. |

## For someone about to change the engine

1. Read `FORMAT.md` end to end. It is 5 KB and it will save you a data-loss bug.
2. Read the relevant section of `CONTRACT.md` — the signature you are about to touch is
   part of the published API, not a private helper.
3. Run `python -m pytest -q tests/test_recovery.py`. If that suite is green, you can still
   break durability, but you will know where to look.

## For someone evaluating this project

* The honest comparison table is in the README; `benchmarks/bench.py` regenerates it.
* `docs/ARCHITECTURE.md` has a "when not to use this" section. Read it before adopting.
* The format is versioned and frozen at 1. That is a promise about *reading*, not about
  features: query surface may grow, bytes will not change meaning.