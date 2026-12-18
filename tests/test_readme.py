"""The README's code blocks must actually run.

A README is the only documentation most people read, and it is also the part of a project
nobody tests -- so it drifts.  Every fenced `python` block in `README.md` is executed here
in a scratch directory, and the terminal output it claims to produce is checked against
what really came out.

This test found several real defects when it was written: ``Store.append`` was documented
with a ``labels`` argument it does not take, ``Query.query`` was documented without its
required ``start``/``end``, ``series_sparkline`` was never exported, and the sample
sparkline did not match the sample data.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
README = PROJECT_ROOT / "README.md"
SRC = PROJECT_ROOT / "src"

PYTHON_BLOCK = re.compile(r"```python\n(.*?)```", re.DOTALL)


def _python_blocks() -> List[str]:
    return PYTHON_BLOCK.findall(README.read_text(encoding="utf-8"))


def test_readme_has_at_least_one_python_block() -> None:
    assert _python_blocks(), "README.md has no ```python block to verify"


def test_readme_python_blocks_are_valid_syntax() -> None:
    for index, block in enumerate(_python_blocks()):
        try:
            compile(block, f"<README block {index}>", "exec")
        except SyntaxError as exc:  # pragma: no cover - the assertion carries the detail
            pytest.fail(f"README python block {index} does not compile: {exc}")


@pytest.mark.parametrize("index", range(len(_python_blocks())))
def test_readme_python_block_runs(index: int, tmp_path: Path) -> None:
    """Run the block exactly as written, in an empty directory, and require exit 0.

    ``subprocess`` rather than ``exec`` so that the block's own imports, its file writes
    and any ``SystemExit`` behave the way a reader copying it would experience.
    """
    block = _python_blocks()[index]
    script = tmp_path / "readme_block.py"
    script.write_text(block, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(script)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, "README block %d failed:\n%s\n%s" % (
        index,
        result.stdout,
        result.stderr,
    )


def test_readme_sparkline_sample_matches_its_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sparkline printed in the README must be the one its own data produces.

    Checked against the block's real stdout rather than reimplementing it, so the two can
    never disagree: this is the assertion that caught a fabricated chart.
    """
    block = next(
        (text for text in _python_blocks() if "sparkline" in text),
        None,
    )
    assert block is not None, "no README python block demonstrates a sparkline"
    documented = re.search(r"#\s*([▁▂▃▄▅▆▇█]+)", block)
    assert documented is not None, "the sparkline line lost its expected-output comment"

    import io
    from contextlib import redirect_stdout

    # The block writes ``metrics.granule`` into the working directory: give it a scratch
    # one so the test never touches the repository.
    monkeypatch.chdir(tmp_path)
    namespace: dict[str, object] = {}
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        exec(compile(block, "<README sparkline block>", "exec"), namespace)
    printed = [line for line in buffer.getvalue().splitlines() if line.startswith("▁")]
    assert printed, "the block printed no sparkline"
    assert printed[0] == documented.group(1), (
        "README sparkline does not match its own data: documented %r, got %r"
        % (documented.group(1), printed[0])
    )
