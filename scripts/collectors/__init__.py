"""Collector discovery, contract, and runner utilities for update_jobs.py.

A collector lives in ``scripts/collectors/<name>/`` and must provide a
``collector.py`` module that exposes:

- ``NAME``: str, the collector's name (must match its folder name)
- ``run() -> int``: entry point returning an exit code (0 = success)

The module contract is intentionally minimal so future collectors (other job
boards) can be added without touching the runner.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
ROOT = SCRIPTS_DIR.parent
COLLECTORS_DIR = Path(__file__).resolve().parent


class CollectorInfo(NamedTuple):
    name: str
    path: Path


class CollectorError(Exception):
    """Raised when a collector cannot be discovered or does not honor the
    module contract."""


def discover_collectors() -> list[CollectorInfo]:
    """Return all collectors under scripts/collectors/<name>/ (sorted)."""
    if not COLLECTORS_DIR.is_dir():
        return []
    return [
        CollectorInfo(entry.name, entry)
        for entry in sorted(COLLECTORS_DIR.iterdir())
        if entry.is_dir() and (entry / "collector.py").is_file()
    ]


def load_collector(name: str) -> ModuleType:
    """Import scripts/collectors/<name>/collector.py and validate the contract."""
    known = {info.name for info in discover_collectors()}
    if name not in known:
        found = ", ".join(sorted(known)) if known else "(none)"
        raise CollectorError(
            f"Unknown collector '{name}'. Available collectors: {found}"
        )

    collector_path = COLLECTORS_DIR / name / "collector.py"
    spec = importlib.util.spec_from_file_location(
        f"job_hunter_collectors.{name}", collector_path
    )
    if spec is None or spec.loader is None:
        raise CollectorError(f"Cannot load collector module: {collector_path}")

    module = importlib.util.module_from_spec(spec)
    # Register before exec so self-references / dataclasses work, and remove
    # on failure so a retry re-executes cleanly.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise

    validate_collector_module(module, expected_name=name)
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
