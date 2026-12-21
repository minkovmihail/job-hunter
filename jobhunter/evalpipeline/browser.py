"""Optional headless-browser fallback (only for JS-rendered pages).

Uses an already-installed browser binary (chromium/google-chrome/...) via
subprocess — no Python driver and no new dependency is required. It is a
LAST RESORT: only invoked when plain fetching + extraction fails and the
page looks like it is rendered client-side. Browsers are never used to
bypass logins, paywalls, CAPTCHAs or other access restrictions.
"""
from __future__ import annotations

import os
import shutil
import subprocess

from jobhunter.common.http import USER_AGENT

BROWSER_RENDER_TIMEOUT = 60
BROWSER_RENDER_ENABLED = os.environ.get("JOB_HUNTER_BROWSER_RENDER", "1") != "0"


_BROWSER_BIN_CANDIDATES = (
    "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
    "chrome", "headless_shell",
)


def find_browser_binary() -> str | None:
    for name in _BROWSER_BIN_CANDIDATES:
        path = shutil.which(name)
        if path:
            return path
    return None


def render_with_headless_browser(url: str) -> str | None:
    """Return the fully-rendered HTML of `url`, or None if unavailable.

    Runs the browser headless with a virtual time budget so client-side
    rendering finishes, then dumps the DOM. Never raises."""
    binary = find_browser_binary()
    if binary is None or not BROWSER_RENDER_ENABLED:
        return None
    cmd = [
        binary,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        f"--virtual-time-budget={BROWSER_RENDER_TIMEOUT * 1000}",
        f"--user-agent={USER_AGENT}",
        "--dump-dom",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=BROWSER_RENDER_TIMEOUT + 20,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    html = proc.stdout.decode("utf-8", errors="replace")
    return html if html.strip() else None
