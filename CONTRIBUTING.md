# Contributing to GranuleDB

Thanks for being here. This is a small, deliberately weird project: **a time-series
database small enough to read in one sitting**. Contributions are judged against that goal.

## Ground rules

1. **Zero runtime dependencies.** `src/granuledb/**` may import only the standard library.
   CI enforces this with an AST audit (`compliance` job). Development tools (pytest, ruff,
   mypy) are fine — they live in `[project.optional-dependencies].dev`.
2. **Python 3.9 is the floor.** No `match`, no PEP 604 unions evaluated at runtime, no
   `tomllib`. `from __future__ import annotations` at the top of every module.
3. **One writer, many readers.** Do not introduce a lock that blocks, a background thread in
   the library, or anything that needs a daemon.
4. **The file format is frozen at version 1.** Bump `FORMAT_VERSION` and update
   `docs/CONTRACT.md` if you must change it — and keep old files readable or documented as
   unreadable.

## Getting set up

```bash
git clone https://github.com/woaibiancheng111/granuledb.git
cd granuledb
python -m pip install -e ".[dev]"
python -m pytest -q
```

On Windows, `py -3.12 -m pytest -q` works the same way. `make check` runs exactly what CI
runs on a single interpreter.

## Before opening a pull request

```bash
python -m ruff check src tests benchmarks examples
python -m ruff format --check src tests benchmarks examples
python -m mypy --strict src/granuledb
python -m pytest -q --cov=granuledb --cov-report=term-missing
```

Coverage floor is **85%** overall, **90%** for `storage.py` and `gorilla.py`.

## What makes a good change

* **A test that fails first.** For the storage engine that usually means a recovery test:
  truncate a store at a byte offset and assert nothing raises.
* **A measured claim.** If your change is about speed or size, extend `benchmarks/bench.py`
  and paste the before/after numbers in the PR description. The README's numbers come from
  that script, not from vibes.
* **Documentation in the same commit.** `docs/ARCHITECTURE.md` explains *why*; the module
  docstrings explain *how to use it*. If your change makes either wrong, fix it there.

## What is out of scope

* Distributed anything. GranuleDB is one file on one machine.
* A general-purpose query language. The subset in `docs/QUERY.md` is the contract; the
  answer to "can it also do X" is usually "use Prometheus".
* Windows service wrappers, Docker images, Helm charts. There is a CLI and a file.

## Commit style

Conventional-commit prefixes (`feat:`, `fix:`, `perf:`, `docs:`, `test:`, `refactor:`,
`chore:`), a lower-case subject line, and a body that says *why* when the diff is not
self-explanatory.

## Reporting bugs

Include the output of

```bash
granule version
granule verify path/to/store.granule
```

and, when the store is shareable, the first 200 bytes of the file (`xxd -l 200`). Most
format bugs are visible there.