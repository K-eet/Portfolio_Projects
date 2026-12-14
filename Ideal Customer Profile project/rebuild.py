"""
rebuild.py
One-command rebuild of the ranked target list from the live Companies House
public register.

Discovers the latest snapshot (or fetches a specific --snapshot YYYY-MM-DD),
validates archive integrity, filters to the London property-developer segment,
scores and collapses corporate groups, renders the age distribution chart,
validates counts and volume plausibility, writes an immutable generation under
outputs/generations/<generation_id>/, and atomically switches outputs/manifest.json
with a single os.replace().

Usage:
    python rebuild.py --latest
    python rebuild.py --snapshot 2026-12-13
    python rebuild.py --latest --skip-if-unchanged
    python rebuild.py --validate-only --previous-manifest /tmp/prev_manifest.json
"""

import argparse
import json
import os
import shutil
import tempfile

import pandas as pd

import chart
import config
import get_data
import manifest as manifest_mod
import pipeline

GENERATIONS_DIRNAME = "generations"
RETAINED_GENERATIONS = 3
MAX_VOLUME_DROP_FRACTION = 0.25
MAX_VOLUME_JUMP_FRACTION = 0.50
REQUIRED_RANKED_COLUMNS = frozenset({"CompanyName", "CompanyNumber", "Score"})


def _is_unchanged_before_download(snapshot, head_info, existing_manifest):
    """Return True if the published manifest already matches the remote archive ETag."""
    if not existing_manifest:
        return False
    if existing_manifest.get("source_file") != snapshot.filename:
        return False
    remote_etag = (head_info or {}).get("etag")
    stored_etag = existing_manifest.get("source_etag")
    if remote_etag and stored_etag and remote_etag == stored_etag:
        return True
    return False


def _cached_zip_matches_remote(zip_path, snapshot, head_info, existing_manifest):
    """Return True only when a local cached ZIP is verified to match the remote ETag."""
    if not (os.path.exists(zip_path) and existing_manifest):
        return False
    remote_etag = (head_info or {}).get("etag")
    if not remote_etag:
        return False
    if existing_manifest.get("source_file") != snapshot.filename:
        return False
    if existing_manifest.get("source_etag") != remote_etag:
        return False
    return existing_manifest.get("source_sha256") == get_data.sha256_file(zip_path)


def _artifact_record(path, output_dir):
    """Return relative path, SHA-256 fingerprint, and byte size for a generated artifact."""
    rel_path = os.path.relpath(os.path.abspath(path), os.path.abspath(output_dir))
    return {
        "path": rel_path.replace(os.sep, "/"),
        "sha256": get_data.sha256_file(path),
        "size_bytes": os.path.getsize(path),
    }


def _allocate_generation_dir(output_dir, snapshot_date, source_sha256):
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


def _prune_old_generations(
    output_dir,
    active_generation,
    manifest_path=None,
    retain=RETAINED_GENERATIONS,
):
    """Remove generation directories older than the retained window after pointer switch.

    Keeps the `retain` most recent generations plus both `active_generation` and
    whatever `manifest_path` currently points to, so a reader that resolved the
    previous generation just before the switch can still open its files and an
    overlapping rebuild never loses its live generation.
    """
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


def _convenience_mirror_pairs(published_manifest, output_dir):
    """Return `(generation_src, flat_mirror_dst)` pairs for static convenience artifacts."""
    artifacts = (published_manifest or {}).get("artifacts") or {}
    pairs = []
    for key, flat_name in (
        ("top_csv", f"top_{config.TOP_N}.csv"),
        ("chart_png", os.path.basename(config.CHART_PNG)),
    ):
        record = artifacts.get(key)
        if isinstance(record, dict) and record.get("path"):
            pairs.append((
                os.path.join(output_dir, record["path"]),
                os.path.join(output_dir, flat_name),
                record.get("sha256"),
                key,
            ))
    return pairs


def _verify_convenience_mirrors(published_manifest, output_dir):
    """Verify flat convenience mirrors exist and match the active generation's SHA-256."""
    for src, dst, expected_sha, key in _convenience_mirror_pairs(published_manifest, output_dir):
        if os.path.abspath(src) == os.path.abspath(dst):
            continue
        if not os.path.isfile(dst):
            raise ValueError(f"Flat convenience mirror for {key!r} is missing at {dst}.")
        expected = expected_sha or get_data.sha256_file(src)
        if get_data.sha256_file(dst) != expected:
            raise ValueError(
                f"Flat convenience mirror for {key!r} at {dst} does not match active generation."
            )


def _mirror_convenience_artifacts(generation_top_path, generation_chart_path, output_dir):
    """Atomically mirror small convenience artifacts (`top_25.csv`, `segment_age.png`) to `output_dir`.

    Programmatic readers (`app.py`, `rebuild.py`, `chart.py`, `3. target_list.ipynb`)
    resolve exclusively through the single atomic pointer `outputs/manifest.json`.
    Mirroring these two small files keeps static readers (`4. outbound_emails.ipynb`
    and `README.md`) working without duplicating the compressed full ranking.
    """
    mirrors = (
        (generation_top_path, os.path.join(output_dir, f"top_{config.TOP_N}.csv")),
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
):
    """Validate artifact integrity, count reconciliation, and volume plausibility.

    Raises ValueError with a clear message if any artifact is missing/corrupt,
    if row counts do not reconcile, or if volume changed implausibly compared
    to `previous_manifest` without `allow_volume_change=True`.
    """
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
        actual_entities = sum(group_counts)
        expected_entities = counts["scored_companies"] - exact_duplicates_dropped
        if actual_entities != expected_entities:
            raise ValueError(
                f"Scored CSV GroupCompanies total ({actual_entities:,}) != expected "
                f"legal entities ({expected_entities:,})."
            )

    top_df = pd.read_csv(resolved["top_csv"], dtype=str)
    expected_top = min(config.TOP_N, counts["accounts_ranked"])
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
        _verify_convenience_mirrors(published_manifest, output_dir)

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


def _published_generation_is_valid(existing_manifest, output_dir):
    """Return True only when the currently published generation is complete and intact."""
    if not existing_manifest:
        return False
    try:
        validate_generation(existing_manifest, output_dir=output_dir, check_mirrors=False)
        return True
    except (ValueError, KeyError, OSError) as exc:
        print(f"Existing published generation failed validation ({exc}) — rebuilding.")
        return False


def _ensure_mirrors_synced(existing_manifest, output_dir):
    """Repair missing or stale flat convenience mirrors from the active generation."""
    try:
        _verify_convenience_mirrors(existing_manifest, output_dir)
    except (ValueError, OSError) as exc:
        print(f"Repairing flat convenience mirrors ({exc}).")
        artifacts = (existing_manifest or {}).get("artifacts") or {}
        top_src = os.path.join(output_dir, artifacts["top_csv"]["path"])
        chart_src = os.path.join(output_dir, artifacts["chart_png"]["path"])
        _mirror_convenience_artifacts(top_src, chart_src, output_dir)
        _verify_convenience_mirrors(existing_manifest, output_dir)


def rebuild(
    *,
    snapshot_date=None,
    skip_if_unchanged=False,
    allow_volume_change=False,
    raw_dir=config.RAW_DIR,
    segment_csv=config.SEGMENT_CSV,
    segment_meta_path=config.SEGMENT_META_PATH,
    output_dir=config.OUTPUT_DIR,
    manifest_path=config.MANIFEST_PATH,
    index_url=config.COMPANIES_HOUSE_INDEX_URL,
    session=None,
):
    """Run the full ingest -> score -> chart -> validate -> atomic pointer switch pipeline.

    Returns a dict with `skipped` (bool) and `manifest` (dict).
    """
    http = session or get_data.build_http_session()
    snapshot = get_data.resolve_snapshot(
        snapshot_date=snapshot_date,
        index_url=index_url,
        session=http,
    )
    print(f"Resolved snapshot {snapshot.snapshot_date}: {snapshot.url}")

    existing = manifest_mod.load_manifest(manifest_path)
    existing_valid = _published_generation_is_valid(existing, output_dir) if skip_if_unchanged else False
    os.makedirs(raw_dir, exist_ok=True)
    zip_path = os.path.join(raw_dir, snapshot.filename)

    head_info = None
    if (skip_if_unchanged and existing_valid) or os.path.exists(zip_path):
        try:
            head_info = get_data.head_snapshot(snapshot.url, session=http)
        except Exception as exc:
            print(f"HEAD check skipped ({exc}); proceeding with download/SHA-256 check.")

    if (
        skip_if_unchanged
        and existing_valid
        and _is_unchanged_before_download(snapshot, head_info, existing)
    ):
        _ensure_mirrors_synced(existing, output_dir)
        print(
            f"Snapshot {snapshot.filename} (ETag {head_info['etag']}) is already "
            f"published in {manifest_path} — nothing to do."
        )
        return {"skipped": True, "manifest": existing}

    os.makedirs(output_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".rebuild-", dir=output_dir) as stage_dir:
        # Stage the archive in a run-private directory so concurrent rebuilds of the
        # same snapshot date cannot overwrite each other's ZIP between download and filter.
        run_zip_path = os.path.join(stage_dir, snapshot.filename)
        cache_verified = _cached_zip_matches_remote(zip_path, snapshot, head_info, existing)
        download_info = None
        if cache_verified:
            try:
                shutil.copyfile(zip_path, run_zip_path)
                get_data.validate_zip_archive(run_zip_path)
                copied_sha = get_data.sha256_file(run_zip_path)
                if copied_sha == existing.get("source_sha256"):
                    download_info = get_data.DownloadInfo(
                        path=run_zip_path,
                        sha256=copied_sha,
                        size_bytes=os.path.getsize(run_zip_path),
                        etag=(head_info or {}).get("etag"),
                        cached=True,
                    )
            except get_data.ARCHIVE_CORRUPTION_ERRORS:
                download_info = None
        if download_info is None:
            download_info = get_data.download(
                snapshot.url, run_zip_path, session=http, force=True
            )
        etag = download_info.etag if not download_info.cached else (head_info or {}).get("etag")

        if (
            skip_if_unchanged
            and existing_valid
            and existing
            and existing.get("source_sha256") == download_info.sha256
        ):
            _ensure_mirrors_synced(existing, output_dir)
            print(
                f"Snapshot {snapshot.filename} (sha256={download_info.sha256[:12]}...) "
                f"matches {manifest_path} — nothing to do."
            )
            return {"skipped": True, "manifest": existing}

        generation_id, generation_dir = _allocate_generation_dir(
            output_dir, snapshot.snapshot_date, download_info.sha256
        )
        committed = False
        run_segment_csv = os.path.join(stage_dir, "segment.csv")
        run_segment_meta = os.path.join(stage_dir, "segment_meta.json")
        try:
            filter_counts = get_data.filter_archive(run_zip_path, run_segment_csv)
            if filter_counts["companies_scanned"] == 0 or filter_counts["segment_companies"] == 0:
                raise ValueError(
                    f"Archive {snapshot.filename} produced {filter_counts['segment_companies']} eligible "
                    f"companies from {filter_counts['companies_scanned']} scanned rows — refusing to publish."
                )

            segment_meta = manifest_mod.build_manifest(
                snapshot_date=snapshot.snapshot_date,
                source_file=snapshot.filename,
                source_url=snapshot.url,
                source_sha256=download_info.sha256,
                source_etag=etag,
                source_size_bytes=download_info.size_bytes,
                counts=filter_counts,
            )
            manifest_mod.save_manifest(segment_meta, run_segment_meta)

            pipeline_result = pipeline.run(
                segment_csv=run_segment_csv,
                output_dir=generation_dir,
                as_of=snapshot.snapshot_date,
                meta_path=run_segment_meta,
                manifest_path=manifest_path,
                publish_manifest=False,
            )

            chart_filename = os.path.basename(config.CHART_PNG)
            generation_chart_path = os.path.join(generation_dir, chart_filename)
            chart.build(
                pipeline_result["accounts"],
                generation_chart_path,
                snapshot_date=snapshot.snapshot_date,
            )

            counts = {
                "companies_scanned": filter_counts["companies_scanned"],
                "bad_rows_skipped": filter_counts["bad_rows_skipped"],
                "segment_companies": filter_counts["segment_companies"],
                "scored_companies": pipeline_result["scored_companies"],
                "undated_skipped": pipeline_result.get("undated_skipped", 0),
                "exact_duplicates_dropped": pipeline_result.get("exact_duplicates_dropped", 0),
                "groups_collapsed": pipeline_result["groups_collapsed"],
                "accounts_ranked": pipeline_result["accounts_ranked"],
                "distinct_scores": pipeline_result["distinct_scores"],
            }
            artifacts = {
                "scored_csv": _artifact_record(pipeline_result["scored_path"], output_dir),
                "top_csv": _artifact_record(pipeline_result["top_path"], output_dir),
                "chart_png": _artifact_record(generation_chart_path, output_dir),
            }
            published = manifest_mod.build_manifest(
                snapshot_date=snapshot.snapshot_date,
                scored_as_of=snapshot.snapshot_date,
                source_file=snapshot.filename,
                source_url=snapshot.url,
                source_sha256=download_info.sha256,
                source_etag=etag,
                source_size_bytes=download_info.size_bytes,
                counts=counts,
                generation=generation_id,
                artifacts=artifacts,
            )

            # Validate the complete immutable generation before switching the live pointer.
            validate_generation(
                published,
                output_dir=output_dir,
                previous_manifest=existing,
                allow_volume_change=allow_volume_change,
            )
            manifest_mod.save_manifest(
                published, os.path.join(generation_dir, os.path.basename(manifest_path))
            )

            # Single atomic pointer switch: readers either see the previous generation or this one.
            manifest_mod.save_manifest(published, manifest_path)
            committed = True
        finally:
            if not committed:
                shutil.rmtree(generation_dir, ignore_errors=True)

        # Publish convenience mirrors and shared caches after the atomic pointer switch.
        # Remove any stale segment metadata before replacing segment_csv so an
        # interruption between the two copies cannot pair new rows with an old snapshot date.
        _mirror_convenience_artifacts(
            pipeline_result["top_path"], generation_chart_path, output_dir
        )
        if not download_info.cached:
            with manifest_mod.atomic_output_path(zip_path) as tmp_zip:
                shutil.copyfile(run_zip_path, tmp_zip)
        if os.path.exists(segment_meta_path):
            os.unlink(segment_meta_path)
        with manifest_mod.atomic_output_path(segment_csv) as tmp_seg:
            shutil.copyfile(run_segment_csv, tmp_seg)
        with manifest_mod.atomic_output_path(segment_meta_path) as tmp_meta:
            shutil.copyfile(run_segment_meta, tmp_meta)

    _prune_old_generations(output_dir, generation_id, manifest_path=manifest_path)
    print(f"Published generation {generation_id} via {manifest_path} (snapshot {snapshot.snapshot_date})")
    return {"skipped": False, "manifest": published}


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Rebuild the ICP ranking from the live Companies House bulk register."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--latest",
        action="store_true",
        help="Discover and rebuild from the latest snapshot on the Companies House index page (default).",
    )
    group.add_argument(
        "--snapshot",
        metavar="YYYY-MM-DD",
        help="Rebuild from a specific Companies House snapshot date.",
    )
    group.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate the currently published generation without downloading or rebuilding.",
    )
    parser.add_argument(
        "--skip-if-unchanged",
        action="store_true",
        help="Exit without rebuilding when ETag/SHA-256 matches and the published generation is intact.",
    )
    parser.add_argument(
        "--allow-volume-change",
        action="store_true",
        help="Allow implausible row-count jumps/drops relative to the previous published manifest.",
    )
    parser.add_argument(
        "--previous-manifest",
        metavar="PATH",
        help="Optional baseline manifest JSON to compare volume against during --validate-only.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.validate_only:
        current = manifest_mod.load_manifest(config.MANIFEST_PATH)
        previous = None
        if args.previous_manifest:
            previous = manifest_mod.load_manifest(args.previous_manifest)
            if previous is None:
                raise FileNotFoundError(
                    f"Previous manifest not found: {args.previous_manifest}"
                )
        validate_generation(
            current,
            output_dir=config.OUTPUT_DIR,
            previous_manifest=previous,
            allow_volume_change=args.allow_volume_change,
            check_mirrors=True,
        )
        print(
            f"Validated generation {current.get('generation')} "
            f"({current['counts']['accounts_ranked']:,} ranked accounts)."
        )
        return

    rebuild(
        snapshot_date=args.snapshot,
        skip_if_unchanged=args.skip_if_unchanged,
        allow_volume_change=args.allow_volume_change,
    )


if __name__ == "__main__":
    main()
