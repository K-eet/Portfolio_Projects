"""
manifest.py
Versioned metadata for the published ranking artifacts and atomic file writes.

Every rebuild writes outputs/manifest.json alongside the ranked CSVs and chart.
The app, chart and notebooks read the snapshot date, scanned company count and
refresh timestamp from this file instead of hardcoding constants.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import tempfile

import config

SCHEMA_VERSION = 1


def utc_now_iso():
    """Return the current UTC timestamp formatted as YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def atomic_output_path(destination):
    """Yield a temporary path next to `destination`, then atomically replace it.

    Writing directly to a target path leaves a truncated file if a download or
    pipeline step fails midway. Creating the temporary file in the same
    directory guarantees os.replace is an atomic rename on the same filesystem.
    """
    parent = os.path.dirname(os.path.abspath(destination))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(destination)}.",
        suffix=".tmp",
        dir=parent,
    )
    os.close(fd)
    try:
        yield tmp_path
        os.replace(tmp_path, destination)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def build_manifest(
    *,
    snapshot_date,
    source_file,
    source_url,
    source_sha256,
    source_size_bytes,
    counts,
    source_etag=None,
    refreshed_at=None,
):
    """Construct a schema-versioned manifest dictionary."""
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_date": snapshot_date,
        "source_file": source_file,
        "source_url": source_url,
        "source_sha256": source_sha256,
        "source_etag": source_etag,
        "source_size_bytes": int(source_size_bytes),
        "refreshed_at": refreshed_at or utc_now_iso(),
        "counts": dict(counts),
    }


def save_manifest(manifest, path=config.MANIFEST_PATH):
    """Write the manifest JSON atomically."""
    with atomic_output_path(path) as tmp_path:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2)
            handle.write("\n")
    return path


def load_manifest(path=config.MANIFEST_PATH):
    """Load the manifest JSON if it exists, otherwise return None."""
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)
