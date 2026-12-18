"""Package-level invariants: the facade, the version, and the zero-dependency promise.

These tests are the ones a reader should run first: if they pass, the package imports, the
public surface is complete, and nothing in ``src/`` dragged in a third-party module.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
import sysconfig
from pathlib import Path

import pytest

import granuledb

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC = PROJECT_ROOT / "src"
PACKAGE = SRC / "granuledb"


# --------------------------------------------------------------------------- facade


def test_version_is_a_pep440_release() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+([abc]\d+|\.(dev|post)\d+)?", granuledb.__version__)


def test_format_version_is_one() -> None:
    assert granuledb.__format_version__ == 1


def test_version_matches_pyproject() -> None:
    text = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert match is not None, "pyproject.toml has no version field"
    assert match.group(1) == granuledb.__version__


def test_documented_version_matches_changelog() -> None:
    changelog = (PROJECT_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{granuledb.__version__}]" in changelog


def test_every_export_resolves() -> None:
    missing = [name for name in granuledb.__all__ if not hasattr(granuledb, name)]
    assert missing == []


def test_no_duplicate_exports() -> None:
    assert len(granuledb.__all__) == len(set(granuledb.__all__))


def test_all_covers_every_public_name() -> None:
    """``__all__`` is grouped by module, so it is not sorted — it must simply be complete."""
    import types

    exported = set(granuledb.__all__)
    # ``from __future__ import annotations`` binds the feature name in the namespace.
    compiler_names = {"annotations"}
    public = {
        name
        for name, value in vars(granuledb).items()
        if not name.startswith("_")
        and not isinstance(value, types.ModuleType)
        and name not in compiler_names
    }
    assert public - exported == set()


@pytest.mark.parametrize(
    "name",
    [
        "Store",
        "SeriesMeta",
        "StoreStats",
        "VerifyReport",
        "CompactReport",
        "Query",
        "QueryResult",
        "Series",
        "Point",
        "Match",
        "VectorSelector",
        "GranuleError",
        "FormatError",
        "CorruptionError",
        "SchemaError",
        "LockError",
        "StoreClosedError",
        "EncodingError",
        "QueryError",
        "AggregationError",
        "TimeParseError",
    ],
)
def test_key_export_present(name: str) -> None:
    assert name in granuledb.__all__
    assert hasattr(granuledb, name)


def test_error_hierarchy_is_rooted_at_granule_error() -> None:
    for name in granuledb.__all__:
        obj = getattr(granuledb, name)
        if isinstance(obj, type) and issubclass(obj, Exception):
            assert issubclass(obj, granuledb.GranuleError), name
    assert issubclass(granuledb.AggregationError, granuledb.QueryError)
    assert issubclass(granuledb.CorruptionError, granuledb.FormatError)


def test_facade_has_docstring() -> None:
    assert granuledb.__doc__
    assert len(granuledb.__doc__) > 40


# --------------------------------------------------------------------- typing marker


def test_py_typed_marker_exists() -> None:
    assert (PACKAGE / "py.typed").is_file()


# ------------------------------------------------------------- zero-dependency audit


def _install_roots() -> tuple[Path, ...]:
    """Directories where an *installed* third-party package would live."""
    paths = sysconfig.get_paths()
    roots = {paths.get("purelib"), paths.get("platlib")}
    return tuple(Path(root).resolve() for root in roots if root)


INSTALL_ROOTS = _install_roots()

# Modules the standard library provides on only some platforms.  ``find_spec`` cannot
# resolve them on the platforms that lack them (``fcntl`` on Windows), so they must be
# allowlisted by name or the guard would reject legitimate stdlib use.
PLATFORM_STDLIB = frozenset(
    {
        "_curses",
        "_fcntl",
        "_msi",
        "_winapi",
        "crypt",
        "fcntl",
        "grp",
        "msvcrt",
        "nt",
        "ossaudiodev",
        "posix",
        "pwd",
        "resource",
        "spwd",
        "syslog",
        "termios",
        "tty",
        "winreg",
        "winsound",
    }
)

# ``_toplevel_imports`` also records these bare builtin calls, which are not modules.
BUILTIN_CALLS = frozenset({"__import__", "eval", "exec"})


def _is_stdlib(name: str) -> bool:
    """True when ``name`` is part of the standard library on some supported platform.

    ``sys.stdlib_module_names`` would be the tidy answer, but it is Python 3.10+ while
    this package supports 3.9, so using it here would make the zero-dependency guard
    itself crash the 3.9 job in CI.  Instead this asks the question that actually
    matters: does the name resolve to something *installed* alongside the package?
    Anything living in ``site-packages``/``dist-packages`` is third party; anything in
    the stdlib tree, the ``DLLs`` directory, or built into the interpreter is not.
    """
    if name in BUILTIN_CALLS or name in PLATFORM_STDLIB:
        return True
    if name in sys.builtin_module_names:
        return True
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError, AttributeError):
        return False
    if spec is None:
        return False
    if spec.origin in (None, "built-in", "frozen"):
        return True
    origin = Path(spec.origin).resolve()
    for root in INSTALL_ROOTS:
        try:
            origin.relative_to(root)
        except ValueError:
            continue
        return False  # installed next to us: a real dependency
    return True


def _python_files() -> list[Path]:
    return sorted(p for p in PACKAGE.rglob("*.py") if "__pycache__" not in p.parts)


def _toplevel_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import inside the package
                continue
            if node.module:
                found.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in {"__import__", "eval", "exec"}:
                found.add(func.id)
    return found


def test_package_has_modules() -> None:
    assert len(_python_files()) >= 10


@pytest.mark.parametrize("path", _python_files(), ids=lambda p: p.relative_to(PACKAGE).as_posix())
def test_module_imports_only_stdlib(path: Path) -> None:
    imports = _toplevel_imports(path)
    outside = {name for name in imports if name != "granuledb" and not _is_stdlib(name)}
    assert outside == set(), f"{path.name} imports third-party modules: {sorted(outside)}"


@pytest.mark.parametrize("name", ["numpy", "pytest", "requests"])
def test_stdlib_guard_rejects_known_third_party_modules(name: str) -> None:
    """The zero-dependency guard must actually fail on a real dependency.

    Without this, a guard that accidentally returns ``True`` for everything would look
    exactly like a passing guard while enforcing nothing.
    """
    assert not _is_stdlib(name)


@pytest.mark.parametrize("name", ["struct", "json", "sys", "fcntl", "msvcrt"])
def test_stdlib_guard_accepts_standard_library_modules(name: str) -> None:
    assert _is_stdlib(name)


def test_no_dynamic_code_execution() -> None:
    banned = {"eval", "exec", "__import__"}
    for path in _python_files():
        assert not (_toplevel_imports(path) & banned), f"{path.name} uses dynamic execution"


def test_package_imports_without_site_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing in the package may resolve through site-packages."""
    stdlib = sysconfig.get_paths()["stdlib"]
    assert stdlib
    import importlib

    for name in sorted(module for module in sys.modules if module.startswith("granuledb")):
        module = importlib.import_module(name)
        assert module.__file__ is not None
        assert (
            PACKAGE in Path(module.__file__).resolve().parents
            or Path(module.__file__).resolve().parent == PACKAGE
        )


# ------------------------------------------------------------------ distribution files


@pytest.mark.parametrize(
    "relpath",
    [
        "LICENSE",
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "pyproject.toml",
        "Makefile",
        ".gitignore",
        ".github/workflows/ci.yml",
        "docs/ARCHITECTURE.md",
        "docs/CONTRACT.md",
        "docs/FORMAT.md",
        "docs/QUERY.md",
        "docs/CLI.md",
        "docs/TUI.md",
        "docs/INDEX.md",
        "examples/quickstart.py",
        "benchmarks/bench.py",
        "benchmarks/demo_store.py",
        "scripts/check_floor.py",
        ".github/workflows/release.yml",
        ".github/ISSUE_TEMPLATE/bug_report.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".gitattributes",
    ],
)
def test_project_file_present(relpath: str) -> None:
    assert (PROJECT_ROOT / relpath).exists(), relpath


def test_readme_has_no_unfilled_placeholders() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    leftovers = re.findall(r"[‹›][A-Z_]{3,}[‹›]", readme)
    assert leftovers == []


def test_readme_links_reference_existing_files() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    for target in re.findall(r"\]\((?!https?://)([^)#]+)\)", readme):
        assert (PROJECT_ROOT / target).exists(), f"README links to missing {target}"


def test_docs_have_no_unfilled_placeholders() -> None:
    """Placeholders are cheap to write and expensive to publish; catch them in CI."""
    pattern = re.compile(r"[‹›][A-Z_]{3,}[‹›]")
    offenders = []
    for path in sorted((PROJECT_ROOT / "docs").glob("*.md")):
        leftovers = pattern.findall(path.read_text(encoding="utf-8"))
        if leftovers:
            offenders.append(f"{path.name}: {leftovers}")
    assert offenders == []


def test_license_is_mit() -> None:
    text = (PROJECT_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in text
    assert "Permission is hereby granted" in text
