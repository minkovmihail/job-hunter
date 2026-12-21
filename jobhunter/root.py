"""Repo-root resolution for the job-hunter pipeline.

The package is installed (editable or not) and must not infer the repo root
from its own file location. Instead, the root is provided explicitly via the
``JOB_HUNTER_ROOT`` environment variable (the user's decision: env var only).

``get_root()`` returns the resolved root; ``require_root()`` raises a clear
error when the variable is unset, so entry points can fail fast with an
actionable message.
"""
from __future__ import annotations

import os
from pathlib import Path

ENV_VAR = "JOB_HUNTER_ROOT"


class RootError(RuntimeError):
    """Raised when the repo root cannot be resolved from the environment."""


def get_root() -> Path | None:
    """Return the repo root from ``JOB_HUNTER_ROOT``, or None when unset."""
    value = os.environ.get(ENV_VAR, "").strip()
    return Path(value).resolve() if value else None


def require_root() -> Path:
    """Return the repo root, raising RootError with guidance when unset."""
    root = get_root()
    if root is None:
        raise RootError(
            f"{ENV_VAR} is not set. Point it at the job-hunter repo root "
            "(the directory containing config/ and data/), e.g.:\n"
            f"  export {ENV_VAR}=/path/to/job-hunter"
        )
    if not root.is_dir():
        raise RootError(
            f"{ENV_VAR}={root} is not an existing directory."
        )
    return root
