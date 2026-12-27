"""
Star catalogs for the seiza plate solver: status and on-demand download.

Two files are needed, side by side in SEIZA_DIR: the deep Gaia star catalog and the
whole-sky pattern index for blind solves. `seiza.fetch_catalogs` downloads and
SHA-256-checks them, but its cache keeps each file in a directory of its own, where
the solver doesn't find the index — so they are moved together once verified.

Only the web process needs internet access; workers just read the files.
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
from importlib import metadata

logger = logging.getLogger(__name__)

CATALOG_FILES = ("stars-deep-gaia17.bin", "blind-gaia16.idx")
DOWNLOAD_MB = 2356    # compressed transfer
INSTALLED_MB = 3028
# Verified files and their compressed originals can be on disk at the same time
NEEDED_FREE_MB = INSTALLED_MB + DOWNLOAD_MB

_lock = threading.Lock()
_job: "_Download | None" = None


def package_version() -> str | None:
    """Installed seiza version, or None when the package is missing."""
    try:
        return metadata.version("seiza")
    except metadata.PackageNotFoundError:
        return None


def catalog_ready(catalog_dir) -> bool:
    return all(os.path.isfile(os.path.join(str(catalog_dir), f)) for f in CATALOG_FILES)


def status(catalog_dir) -> dict:
    version, ready = package_version(), catalog_ready(catalog_dir)
    return {
        "version": version,
        "catalog_ready": ready,
        "available": version is not None and ready,
        "download_mb": DOWNLOAD_MB,
        "installed_mb": INSTALLED_MB,
        "downloading": _job is not None and _job.is_alive(),
    }


def _tree_mb(path) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass    # moved or finished between listing and stat
    return total / 1024 / 1024


class _Download(threading.Thread):
    """Fetches in the background, so closing the browser tab doesn't abandon it."""

    def __init__(self, catalog_dir):
        super().__init__(daemon=True, name="seiza-download")
        self.dir = str(catalog_dir)
        self.cache = os.path.join(self.dir, ".download")
        self.error: str | None = None

    def run(self):
        try:
            import seiza
            os.makedirs(self.cache, exist_ok=True)
            free_mb = shutil.disk_usage(self.dir).free / 1024 / 1024
            if free_mb + _tree_mb(self.cache) < NEEDED_FREE_MB:
                raise RuntimeError(f"Needs about {NEEDED_FREE_MB / 1024:.1f} GB free, "
                                   f"only {free_mb / 1024:.1f} GB available.")
            paths = seiza.fetch_catalogs(list(CATALOG_FILES), cache_dir=self.cache)
            for name in CATALOG_FILES:
                os.replace(paths[name], os.path.join(self.dir, name))
            shutil.rmtree(self.cache, ignore_errors=True)
        except Exception as e:
            logger.error("seiza catalog download failed: %s", e)
            self.error = str(e)


def download_stream(catalog_dir, poll_s: float = 1.0):
    """Generator yielding progress dicts; joins a download that is already running."""
    global _job
    if package_version() is None:
        yield {"type": "error", "message": "The seiza Python package is not installed."}
        return
    with _lock:
        if _job is None or not _job.is_alive():
            os.makedirs(str(catalog_dir), exist_ok=True)
            _job = _Download(catalog_dir)
            _job.start()
        job = _job
    yield {"type": "start"}
    while job.is_alive():
        job.join(poll_s)
        yield {"type": "progress", "phase": "download", "mb": round(_tree_mb(job.cache), 1)}
    if job.error:
        yield {"type": "error", "message": job.error}
    else:
        yield {"type": "done", "ready": catalog_ready(catalog_dir)}
