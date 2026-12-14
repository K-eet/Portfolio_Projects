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
import os
import shutil
import tempfile

import chart
import config
import get_data
import manifest as manifest_mod
import pipeline
import publish

GENERATIONS_DIRNAME = publish.GENERATIONS_DIRNAME
RETAINED_GENERATIONS = publish.RETAINED_GENERATIONS
MAX_VOLUME_DROP_FRACTION = publish.MAX_VOLUME_DROP_FRACTION
MAX_VOLUME_JUMP_FRACTION = publish.MAX_VOLUME_JUMP_FRACTION
REQUIRED_RANKED_COLUMNS = publish.REQUIRED_RANKED_COLUMNS

_artifact_record = publish.artifact_record
_allocate_generation_dir = publish.allocate_generation_dir
_prune_old_generations = publish.prune_old_generations
_convenience_mirror_pairs = publish.convenience_mirror_pairs
_verify_convenience_mirrors = publish.verify_convenience_mirrors
_mirror_convenience_artifacts = publish.mirror_convenience_artifacts
validate_generation = publish.validate_generation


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
