"""
publish.py
Shared immutable-generation publication, retention, mirroring, and validation helpers.

Used by both `rebuild.py` (full register rebuilds) and `pipeline.py` (standalone
weight-only rescoring) without any circular dependency between them.
"""

import json
import os
import re
import shutil

import pandas as pd

import config
import get_data
import manifest as manifest_mod

GENERATIONS_DIRNAME = "generations"
RETAINED_GENERATIONS = 3
MAX_VOLUME_DROP_FRACTION = 0.25
MAX_VOLUME_JUMP_FRACTION = 0.50
REQUIRED_RANKED_COLUMNS = frozenset({"CompanyName", "CompanyNumber", "Score"})
_TOP_FILENAME_RE = re.compile(r"^top_(\d+)\.csv$")


def artifact_record(path, output_dir):
    """Return relative path, SHA-256 fingerprint, and byte size for a generated artifact."""
    rel_path = os.path.relpath(os.path.abspath(path), os.path.abspath(output_dir))
    return {
        "path": rel_path.replace(os.sep, "/"),
        "sha256": get_data.sha256_file(path),
        "size_bytes": os.path.getsize(path),
    }


def allocate_generation_dir(output_dir, snapshot_date, source_sha256):
    """Create a fresh, unique immutable directory under `<output_dir>/generations/`."""
    generations_root = os.path.join(output_dir, GENERATIONS_DIRNAME)
    os.makedirs(generations_root, exist_ok=True)
    base_id = f"{snapshot_date}-{source_sha256[:8]}"
    suffix = 0
    while True:
        gen_id = base_id if suffix == 0 else f"{base_id}-{suffix}"
        gen_dir = os.path.join(generations_root, gen_id)
        try:
            os.makedirs(gen_dir, exist_ok=False)
            return gen_id, gen_dir
        except FileExistsError:
            suffix += 1


def prune_old_generations(
    output_dir,
    active_generation,
    manifest_path=None,
    retain=RETAINED_GENERATIONS,
):
    """Remove generation directories older than the retained window after pointer switch."""
    generations_root = os.path.join(output_dir, GENERATIONS_DIRNAME)
    if not os.path.isdir(generations_root):
        return
    keep = {active_generation}
    if manifest_path:
        live = manifest_mod.load_manifest(manifest_path)
        if live and live.get("generation"):
            keep.add(live["generation"])

    entries = [
        entry
        for entry in os.listdir(generations_root)
        if os.path.isdir(os.path.join(generations_root, entry))
    ]
    entries.sort(
        key=lambda name: (os.path.getmtime(os.path.join(generations_root, name)), name),
        reverse=True,
    )
    keep.update(entries[: max(1, retain)])

    for entry in entries:
        if entry in keep:
            continue
        shutil.rmtree(os.path.join(generations_root, entry), ignore_errors=True)


def _infer_top_n(top_path, explicit_top_n=None):
    """Return the effective top-N count matching the artifact filename or explicit override."""
    if explicit_top_n is not None:
        return int(explicit_top_n)
    match = _TOP_FILENAME_RE.match(os.path.basename(top_path or ""))
    if match:
        return int(match.group(1))
    return config.TOP_N


def convenience_mirror_pairs(published_manifest, output_dir, top_n=None):
    """Return `(generation_src, flat_mirror_dst, expected_sha, key)` tuples for static mirrors."""
    artifacts = (published_manifest or {}).get("artifacts") or {}
    pairs = []
    top_record = artifacts.get("top_csv")
    if isinstance(top_record, dict) and top_record.get("path"):
        effective_top_n = _infer_top_n(top_record["path"], explicit_top_n=top_n)
        pairs.append((
            os.path.join(output_dir, top_record["path"]),
            os.path.join(output_dir, f"top_{effective_top_n}.csv"),
            top_record.get("sha256"),
            "top_csv",
        ))
    chart_record = artifacts.get("chart_png")
    if isinstance(chart_record, dict) and chart_record.get("path"):
        pairs.append((
            os.path.join(output_dir, chart_record["path"]),
            os.path.join(output_dir, os.path.basename(config.CHART_PNG)),
            chart_record.get("sha256"),
            "chart_png",
        ))
    return pairs


def verify_convenience_mirrors(published_manifest, output_dir, top_n=None):
    """Verify flat convenience mirrors exist and match the active generation's SHA-256."""
    for src, dst, expected_sha, key in convenience_mirror_pairs(
        published_manifest, output_dir, top_n=top_n
    ):
        if os.path.abspath(src) == os.path.abspath(dst):
            continue
        if not os.path.isfile(dst):
            raise ValueError(f"Flat convenience mirror for {key!r} is missing at {dst}.")
        expected = expected_sha or get_data.sha256_file(src)
        if get_data.sha256_file(dst) != expected:
            raise ValueError(
                f"Flat convenience mirror for {key!r} at {dst} does not match active generation."
            )


def mirror_convenience_artifacts(
    generation_top_path,
    generation_chart_path,
    output_dir,
    top_n=None,
):
    """Atomically mirror small convenience artifacts (`top_<N>.csv`, `segment_age.png`) to `output_dir`."""
    effective_top_n = _infer_top_n(generation_top_path, explicit_top_n=top_n)
    mirrors = (
        (generation_top_path, os.path.join(output_dir, f"top_{effective_top_n}.csv")),
        (generation_chart_path, os.path.join(output_dir, os.path.basename(config.CHART_PNG))),
    )
    for src, dst in mirrors:
        if os.path.abspath(src) == os.path.abspath(dst):
            continue
        with manifest_mod.atomic_output_path(dst) as tmp_dst:
            shutil.copyfile(src, tmp_dst)


def validate_generation(
    published_manifest,
    *,
    output_dir=config.OUTPUT_DIR,
    previous_manifest=None,
    allow_volume_change=False,
    check_mirrors=False,
    top_n=None,
):
    """Validate artifact integrity, count reconciliation, and volume plausibility."""
    if not isinstance(published_manifest, dict):
        raise ValueError("Published manifest is missing or malformed.")

    counts = published_manifest.get("counts") or {}
    required_counts = (
        "companies_scanned",
        "segment_companies",
        "scored_companies",
        "groups_collapsed",
        "accounts_ranked",
    )
    for key in required_counts:
        value = counts.get(key)
        if not isinstance(value, int) or value < 0:
            raise ValueError(f"Manifest count {key!r} is missing or invalid: {value!r}.")

    if counts["companies_scanned"] == 0:
        raise ValueError("Source register contained 0 valid rows — refusing to publish.")
    if counts["segment_companies"] == 0 or counts["accounts_ranked"] == 0:
        raise ValueError("Filtered segment produced 0 ranked accounts — refusing to publish.")
    undated_skipped = counts.get("undated_skipped", 0)
    if not isinstance(undated_skipped, int) or undated_skipped < 0:
        raise ValueError(
            f"Manifest count 'undated_skipped' is invalid: {undated_skipped!r}."
        )
    if counts["scored_companies"] + undated_skipped != counts["segment_companies"]:
        raise ValueError(
            f"Count mismatch: scored_companies ({counts['scored_companies']:,}) + "
            f"undated_skipped ({undated_skipped:,}) "
            f"!= segment_companies ({counts['segment_companies']:,})."
        )
    exact_duplicates_dropped = counts.get("exact_duplicates_dropped", 0)
    if not isinstance(exact_duplicates_dropped, int) or exact_duplicates_dropped < 0:
        raise ValueError(
            f"Manifest count 'exact_duplicates_dropped' is invalid: {exact_duplicates_dropped!r}."
        )
    if counts["accounts_ranked"] + counts["groups_collapsed"] + exact_duplicates_dropped != counts["scored_companies"]:
        raise ValueError(
            f"Count mismatch: accounts_ranked ({counts['accounts_ranked']:,}) + "
            f"groups_collapsed ({counts['groups_collapsed']:,}) + "
            f"exact_duplicates_dropped ({exact_duplicates_dropped:,}) "
            f"!= scored_companies ({counts['scored_companies']:,})."
        )

    artifacts = published_manifest.get("artifacts") or {}
    resolved = {}
    for key in ("scored_csv", "top_csv", "chart_png"):
        record = artifacts.get(key)
        if not isinstance(record, dict) or not record.get("path"):
            raise ValueError(f"Manifest is missing artifact entry {key!r}.")
        full_path = os.path.join(output_dir, record["path"])
        if not os.path.isfile(full_path):
            raise ValueError(f"Published artifact {key!r} is missing at {full_path}.")
        actual_size = os.path.getsize(full_path)
        if actual_size == 0:
            raise ValueError(f"Published artifact {key!r} is empty at {full_path}.")
        if record.get("size_bytes") is not None and actual_size != record["size_bytes"]:
            raise ValueError(
                f"Published artifact {key!r} size mismatch: {actual_size} != {record['size_bytes']}."
            )
        if record.get("sha256") and get_data.sha256_file(full_path) != record["sha256"]:
            raise ValueError(f"Published artifact {key!r} failed SHA-256 integrity check.")
        resolved[key] = full_path

    scored_df = pd.read_csv(resolved["scored_csv"], dtype=str)
    missing_cols = REQUIRED_RANKED_COLUMNS - set(scored_df.columns)
    if missing_cols:
        raise ValueError(f"Scored ranking is missing required columns: {sorted(missing_cols)}.")
    if len(scored_df) != counts["accounts_ranked"]:
        raise ValueError(
            f"Scored CSV row count ({len(scored_df):,}) != manifest accounts_ranked "
            f"({counts['accounts_ranked']:,})."
        )

    if "distinct_scores" in counts:
        actual_distinct = int(pd.to_numeric(scored_df["Score"], errors="raise").nunique())
        if counts["distinct_scores"] != actual_distinct:
            raise ValueError(
                f"Manifest distinct_scores ({counts['distinct_scores']:,}) "
                f"!= scored CSV distinct scores ({actual_distinct:,})."
            )
    if "GroupCompanies" in scored_df.columns:
        group_counts = []
        for comp_no, raw_n in zip(scored_df["CompanyNumber"], scored_df["GroupCompanies"]):
            text = "" if pd.isna(raw_n) else str(raw_n).strip()
            try:
                parsed_n = int(text)
            except ValueError as exc:
                raise ValueError(
                    f"GroupCompanies must be an integer for company {comp_no!r}, got {raw_n!r}."
                ) from exc
            if parsed_n < 1:
                raise ValueError(
                    f"GroupCompanies must be >= 1 for company {comp_no!r}, got {parsed_n}."
                )
            group_counts.append(parsed_n)
        if "GroupMemberCompanyNumbers" in scored_df.columns:
            seen_members = set()
            for comp_no, expected_n, raw_members in zip(
                scored_df["CompanyNumber"], group_counts, scored_df["GroupMemberCompanyNumbers"]
            ):
                members = json.loads(raw_members)
                if (
                    not isinstance(members, list)
                    or not all(isinstance(m, str) and m.strip() for m in members)
                    or len(set(members)) != len(members)
                    or len(members) != expected_n
                    or comp_no not in members
                ):
                    raise ValueError(
                        f"GroupCompanies ({expected_n}) does not reconcile with "
                        f"unique GroupMemberCompanyNumbers for company {comp_no!r}."
                    )
                overlap = seen_members.intersection(members)
                if overlap:
                    raise ValueError(
                        f"Duplicate member company number(s) across groups: {sorted(overlap)}."
                    )
                seen_members.update(members)
        actual_entities = sum(group_counts)
        expected_entities = counts["scored_companies"] - exact_duplicates_dropped
        if actual_entities != expected_entities:
            raise ValueError(
                f"Scored CSV GroupCompanies total ({actual_entities:,}) != expected "
                f"legal entities ({expected_entities:,})."
            )

    top_df = pd.read_csv(resolved["top_csv"], dtype=str)
    effective_top_n = _infer_top_n(resolved["top_csv"], explicit_top_n=top_n)
    expected_top = min(effective_top_n, counts["accounts_ranked"])
    if len(top_df) != expected_top:
        raise ValueError(
            f"Top-N CSV row count ({len(top_df):,}) != expected ({expected_top:,})."
        )
    expected_top_df = scored_df.head(expected_top).reset_index(drop=True)
    if list(top_df.columns) != list(expected_top_df.columns) or not top_df.fillna("").equals(
        expected_top_df.fillna("")
    ):
        raise ValueError(
            "Top-N CSV rows do not match the first N rows of the scored ranking."
        )

    if check_mirrors:
        verify_convenience_mirrors(published_manifest, output_dir, top_n=effective_top_n)

    if previous_manifest is not None and not allow_volume_change:
        if not isinstance(previous_manifest, dict):
            raise ValueError("Previous baseline manifest is malformed.")
        prev_counts = previous_manifest.get("counts")
        if not isinstance(prev_counts, dict):
            raise ValueError("Previous baseline manifest is missing 'counts'.")
        for metric in ("companies_scanned", "accounts_ranked"):
            prev_val = prev_counts.get(metric)
            curr_val = counts[metric]
            if not isinstance(prev_val, int) or prev_val <= 0:
                raise ValueError(
                    f"Previous baseline manifest is missing valid positive count {metric!r}: {prev_val!r}."
                )
            min_allowed = prev_val * (1.0 - MAX_VOLUME_DROP_FRACTION)
            max_allowed = prev_val * (1.0 + MAX_VOLUME_JUMP_FRACTION)
            if curr_val < min_allowed or curr_val > max_allowed:
                raise ValueError(
                    f"Implausible volume change in {metric}: {curr_val:,} vs previous "
                    f"{prev_val:,} (allowed range {int(min_allowed):,}–{int(max_allowed):,}). "
                    f"Pass --allow-volume-change to override intentionally."
                )
