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
    scored_as_of=None,
    generation=None,
    artifacts=None,
):
    """Construct a schema-versioned manifest dictionary."""
    data = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_date": snapshot_date,
        "scored_as_of": scored_as_of or snapshot_date,
        "source_file": source_file,
        "source_url": source_url,
        "source_sha256": source_sha256,
        "source_etag": source_etag,
        "source_size_bytes": int(source_size_bytes),
        "refreshed_at": refreshed_at or utc_now_iso(),
        "counts": dict(counts),
    }
    if generation is not None:
        data["generation"] = generation
    if artifacts is not None:
        data["artifacts"] = dict(artifacts)
    return data


def resolve_artifact_path(manifest, artifact_key, *, output_dir=config.OUTPUT_DIR, fallback_path=None):
    """Resolve an artifact path from a manifest pointer, falling back to a flat path."""
    if manifest:
        entry = (manifest.get("artifacts") or {}).get(artifact_key)
        if isinstance(entry, dict) and entry.get("path"):
            return os.path.join(output_dir, entry["path"])
        if isinstance(entry, str) and entry:
            return os.path.join(output_dir, entry)
    return fallback_path


def load_published_generation(manifest_path=config.MANIFEST_PATH, output_dir=None):
    """Atomically read the single manifest pointer once and resolve its generation paths."""
    data = load_manifest(manifest_path)
    base_dir = output_dir or os.path.dirname(os.path.abspath(manifest_path))
    fallbacks = {
        "scored_csv": os.path.join(base_dir, config.SCORED_OUTPUT_FILENAME),
        "top_csv": os.path.join(base_dir, f"top_{config.TOP_N}.csv"),
        "chart_png": os.path.join(base_dir, os.path.basename(config.CHART_PNG)),
    }
    paths = {
        key: resolve_artifact_path(data, key, output_dir=base_dir, fallback_path=fallback)
        for key, fallback in fallbacks.items()
    }
    return data, paths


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
