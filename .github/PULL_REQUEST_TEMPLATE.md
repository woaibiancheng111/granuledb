## What this changes

<!-- One or two sentences. Link the issue: Fixes #123 -->

## Why

<!-- The reason, not the diff. If it changes on-disk bytes, quote the contract section. -->

## How I checked it

- [ ] `python -m pytest -q` passes locally
- [ ] `make check` passes (ruff + mypy + pytest)
- [ ] New behaviour has a test that failed before the change
- [ ] If the file format changed, `FORMAT_VERSION` and `docs/FORMAT.md` were updated

## Numbers

<!-- Fill in for perf/size changes; delete otherwise. -->

| metric | before | after |
|---|---|---|
| bits / point | | |
| write pts/s | | |
| read pts/s | | |

## Notes for the reviewer

<!-- Anything surprising: a dead end you backed out of, a tradeoff you accepted. -->