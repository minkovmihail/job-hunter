"""Collector discovery, contract, and runner utilities.

A collector lives in ``jobhunter/collectors/<name>/`` and must provide a
collector.py module exposing ``NAME`` (str, matches folder name) and
``run() -> int`` (exit code, 0 = success). Collectors are loaded as real
submodules so their imports are package-relative; the fallback path
(COLLECTORS_DIR repointed) loads from file under a synthetic name.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

COLLECTORS_DIR = Path(__file__).resolve().parent


class CollectorInfo(NamedTuple):
    name: str
    path: Path


class CollectorError(Exception):
    """Raised when a collector cannot be discovered or does not honor the
    module contract."""


def discover_collectors() -> list[CollectorInfo]:
    """Return all collectors under jobhunter/collectors/<name>/ (sorted)."""
    if not COLLECTORS_DIR.is_dir():
        return []
    return [
        CollectorInfo(entry.name, entry)
        for entry in sorted(COLLECTORS_DIR.iterdir())
        if entry.is_dir() and (entry / "collector.py").is_file()
    ]


def load_collector(name: str) -> ModuleType:
    """Import the named collector's collector.py and validate the contract."""
    known = {info.name for info in discover_collectors()}
    if name not in known:
        found = ", ".join(sorted(known)) if known else "(none)"
        raise CollectorError(
            f"Unknown collector '{name}'. Available collectors: {found}"
        )

    # Fast path: collectors inside this package are loaded as real
    # submodules so their relative imports can never shadow global names.
    try:
        module = importlib.import_module(f"{__name__}.{name}.collector")
    except (ImportError, ModuleNotFoundError) as exc:
        # Fallback (e.g. COLLECTORS_DIR repointed at a temp directory): load
        # from file under a synthetic name that does not exist on the import
        # path, so the collector's jobhunter.* imports still resolve.
        info = next(i for i in discover_collectors() if i.name == name)
        module = _load_module_from_file(info.path / "collector.py", name)

    validate_collector_module(module, expected_name=name)
    return module


def _load_module_from_file(path: Path, name: str) -> ModuleType:
    """Load a module from an arbitrary file path without touching sys.path."""
    module_name = f"jobhunter_collectors.{name}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise CollectorError(f"Cannot load collector module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_collector_module(module: ModuleType, expected_name: str | None = None) -> None:
    """Check that a collector module honors the module contract."""
    name = getattr(module, "NAME", None)
    if not isinstance(name, str) or not name:
        raise CollectorError(
            f"Collector module {getattr(module, '__name__', '?')} must define a "
            "string NAME attribute"
        )
    if expected_name is not None and name != expected_name:
        raise CollectorError(
            f"Collector module NAME {name!r} does not match its folder name "
            f"{expected_name!r}"
        )
    run = getattr(module, "run", None)
    if not callable(run):
        raise CollectorError(
            f"Collector '{name}' must define a callable run() entry point"
        )


def run_collector(module: ModuleType) -> int:
    """Run a validated collector; map exceptions to exit codes."""
    run = getattr(module, "run")
    try:
        code = run()
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        print(f"FATAL ERROR: {exc}", file=sys.stderr)
        return 1
    if not isinstance(code, int):
        raise CollectorError(
            f"Collector '{module.NAME}' must return an int exit code, "
            f"got {code!r}"
        )
    return code
