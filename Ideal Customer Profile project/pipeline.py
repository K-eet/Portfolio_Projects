"""
pipeline.py
Score the filtered segment and write the ranked target list.

get_data.py decided *membership* — who is in the segment at all. This decides
*order*. Splitting them matters in practice: reweighting the score is a
five-second re-run, while re-filtering means re-reading two gigabytes.

Usage:  python pipeline.py
"""

import argparse
import hashlib
import json
import os
import shutil
from datetime import date, datetime

import pandas as pd

import chart
import config
import get_data
from manifest import atomic_output_path, build_manifest, load_manifest, save_manifest
import scoring
from get_data import SIC_COLUMNS

HEURISTIC_LINKAGE = "heuristic"

SCORED_COLUMNS = [
    "CompanyName", "CompanyNumber", "AddressLine1", "Postcode", "PostTown", "Incorporated",
    "AgeYears", "PrimarySIC", "AccountsCategory", "MortgageCharges", "MortgagesOutstanding",
    "IndustryFit", "CommercialSubstance", "LifecycleFit", "FilingHealth",
]


def parse_uk_date(value):
    """Companies House publishes dates as DD/MM/YYYY. Blanks are common and
    meaningful — see the note on missing due dates in scoring.filing_health."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    if not text or text.lower() == "nan":
        return None
    try:
        return datetime.strptime(text, "%d/%m/%Y").date()
    except ValueError:
        return None


def score_segment(segment, as_of):
    """Attach the four components and the total score to every row.

    Returned sorted by score descending. The component columns are kept rather
    than dropped: a salesperson who cannot see *why* a company ranks third will
    not trust the company ranked first.
    """
    rows = []
    for _, company in segment.iterrows():
        incorporated = parse_uk_date(company.get("IncorporationDate"))
        if incorporated is None or incorporated > as_of:
            continue

        fit = scoring.industry_fit([company.get(c) for c in SIC_COLUMNS])
        age = scoring.company_age_years(incorporated, as_of)
        lifecycle = scoring.lifecycle_fit(age)
        health = scoring.filing_health(
            parse_uk_date(company.get("Accounts.NextDueDate")),
            company.get("Accounts.AccountCategory"),
            parse_uk_date(company.get("ConfStmtNextDueDate")),
            as_of,
        )

        substance = scoring.commercial_substance(
            company.get("Accounts.AccountCategory"),
            company.get("Mortgages.NumMortOutstanding"),
        )

        rows.append({
            "CompanyName": company["CompanyName"],
            "CompanyNumber": str(company["CompanyNumber"]),
            "AddressLine1": company.get("RegAddress.AddressLine1"),
            "Postcode": company.get("RegAddress.PostCode"),
            "PostTown": company.get("RegAddress.PostTown"),
            "Incorporated": incorporated,
            "AgeYears": round(age, 1),
            "PrimarySIC": company.get(SIC_COLUMNS[0]),
            "AccountsCategory": company.get("Accounts.AccountCategory"),
            "MortgageCharges": company.get("Mortgages.NumMortCharges"),
            "MortgagesOutstanding": company.get("Mortgages.NumMortOutstanding"),
            "IndustryFit": fit,
            "CommercialSubstance": substance,
            "LifecycleFit": lifecycle,
            "FilingHealth": health,
        })

    return rank_accounts(pd.DataFrame(rows, columns=SCORED_COLUMNS))


def rank_accounts(accounts, weights=None):
    """Rank by the displayed score, breaking ties by company number."""
    if accounts.empty:
        return accounts.assign(Score=pd.Series(dtype=float), Rank=pd.Series(dtype=int))
    scores = scoring.total_score(
        accounts["IndustryFit"], accounts["LifecycleFit"],
        accounts["CommercialSubstance"], accounts["FilingHealth"],
        weights=weights,
    ).map(lambda score: round(float(score), 1))
    ranked = sort_by_score(accounts.assign(Score=scores))
    ranked["Rank"] = range(1, len(ranked) + 1)
    return ranked


def sort_by_score(accounts):
    return accounts.sort_values(
        ["Score", "CompanyNumber"], ascending=[False, True], ignore_index=True,
    )


def group_key(name, address_line_1, postcode):
    """Return the heuristic linkage key, or None when any input is missing."""
    parts = [str(value).upper().split() if pd.notna(value) else []
             for value in (name, address_line_1, postcode)]
    if not all(parts):
        return None
    name_words, address_words, postcode_parts = parts
    return name_words[0], " ".join(address_words), "".join(postcode_parts)


def group_id_for(key):
    digest = hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()
    return f"name-address-v1:{digest}"


def collapse_corporate_groups(scored):
    """Select a representative legal entity per possible group; keep all IDs."""
    entity_fields = scored.columns.drop("Rank", errors="ignore")
    entities = scored.drop_duplicates(subset=entity_fields)
    conflicting = entities.loc[entities["CompanyNumber"].duplicated(), "CompanyNumber"]
    if not conflicting.empty:
        raise ValueError(
            f"Conflicting records for company number {conflicting.iloc[0]!r}; "
            "correct the duplicate in the input segment and rerun the pipeline."
        )

    ordered = sort_by_score(entities)
    members_by_key = {}
    for company in ordered.itertuples(index=False):
        key = group_key(company.CompanyName, company.AddressLine1, company.Postcode)
        if key is None:
            key = (company.CompanyNumber,)
        members_by_key.setdefault(key, []).append(company.CompanyNumber)

    records = []
    for key, company_numbers in members_by_key.items():
        members = sorted(set(company_numbers))
        linked = len(members) > 1
        records.append((
            company_numbers[0], group_id_for(key) if linked else None, json.dumps(members),
            HEURISTIC_LINKAGE if linked else "not_linked", len(members),
        ))

    linkage = pd.DataFrame(records, columns=[
        "CompanyNumber", "GroupID", "GroupMemberCompanyNumbers", "LinkageConfidence", "GroupCompanies",
    ])
    collapsed = ordered.merge(linkage, on="CompanyNumber")
    collapsed["Rank"] = range(1, len(collapsed) + 1)
    return collapsed


def resolve_snapshot_date(
    meta_path=config.SEGMENT_META_PATH,
    manifest_path=config.MANIFEST_PATH,
):
    """Return the snapshot date from segment_meta.json, outputs/manifest.json, or today."""
    for candidate in (meta_path, manifest_path):
        meta = load_manifest(candidate)
        if meta and meta.get("snapshot_date"):
            return date.fromisoformat(meta["snapshot_date"])
    return date.today()


def _resolve_as_of(
    as_of=None,
    meta_path=config.SEGMENT_META_PATH,
    manifest_path=config.MANIFEST_PATH,
):
    if isinstance(as_of, date):
        return as_of
    if isinstance(as_of, str):
        return date.fromisoformat(as_of)
    return resolve_snapshot_date(meta_path=meta_path, manifest_path=manifest_path)


def _allocate_standalone_generation(output_dir, snapshot_date, segment_sha256):
    generations_root = os.path.join(output_dir, "generations")
    os.makedirs(generations_root, exist_ok=True)
    base_id = f"{snapshot_date}-{segment_sha256[:8]}"
    suffix = 0
    while True:
        gen_id = base_id if suffix == 0 else f"{base_id}-{suffix}"
        gen_dir = os.path.join(generations_root, gen_id)
        try:
            os.makedirs(gen_dir, exist_ok=False)
            return gen_id, gen_dir
        except FileExistsError:
            suffix += 1


def _artifact_record(path, output_dir):
    rel_path = os.path.relpath(os.path.abspath(path), os.path.abspath(output_dir))
    return {
        "path": rel_path.replace(os.sep, "/"),
        "sha256": get_data.sha256_file(path),
        "size_bytes": os.path.getsize(path),
    }


def _publish_standalone_generation(
    *,
    accounts,
    reference_date,
    scoring_counts,
    segment_csv,
    output_dir,
    top_n,
    meta_path,
    manifest_path,
):
    """Publish standalone `python pipeline.py` outputs as a validated immutable generation."""
    segment_meta = load_manifest(meta_path)
    existing = load_manifest(manifest_path)
    base = segment_meta or existing
    if not base:
        full_path = os.path.join(output_dir, config.SCORED_OUTPUT_FILENAME)
        top_path = os.path.join(output_dir, f"top_{top_n}.csv")
        with atomic_output_path(full_path) as tmp_full:
            accounts.to_csv(tmp_full, index=False, compression="gzip")
        with atomic_output_path(top_path) as tmp_top:
            accounts.head(top_n).to_csv(tmp_top, index=False)
        return full_path, top_path

    source_snapshot = base.get("snapshot_date") or reference_date.isoformat()
    base_counts = base.get("counts") or {}
    counts = {
        "companies_scanned": base_counts.get("companies_scanned", scoring_counts["segment_companies"]),
        "bad_rows_skipped": base_counts.get("bad_rows_skipped", 0),
        **scoring_counts,
    }
    seg_sha = get_data.sha256_file(segment_csv)
    generation_id, generation_dir = _allocate_standalone_generation(
        output_dir, source_snapshot, seg_sha
    )
    committed = False
    try:
        full_path = os.path.join(generation_dir, config.SCORED_OUTPUT_FILENAME)
        top_path = os.path.join(generation_dir, f"top_{top_n}.csv")
        chart_path = os.path.join(generation_dir, os.path.basename(config.CHART_PNG))
        with atomic_output_path(full_path) as tmp_full:
            accounts.to_csv(tmp_full, index=False, compression="gzip")
        with atomic_output_path(top_path) as tmp_top:
            accounts.head(top_n).to_csv(tmp_top, index=False)
        chart.build(accounts, chart_path, snapshot_date=source_snapshot)

        artifacts = {
            "scored_csv": _artifact_record(full_path, output_dir),
            "top_csv": _artifact_record(top_path, output_dir),
            "chart_png": _artifact_record(chart_path, output_dir),
        }
        updated = build_manifest(
            snapshot_date=source_snapshot,
            scored_as_of=reference_date.isoformat(),
            source_file=base.get("source_file"),
            source_url=base.get("source_url"),
            source_sha256=None,
            source_etag=None,
            source_size_bytes=base.get("source_size_bytes") or 0,
            counts=counts,
            generation=generation_id,
            artifacts=artifacts,
        )
        save_manifest(updated, os.path.join(generation_dir, os.path.basename(manifest_path)))
        save_manifest(updated, manifest_path)
        committed = True
    finally:
        if not committed:
            shutil.rmtree(generation_dir, ignore_errors=True)

    for src, flat_name in (
        (top_path, f"top_{top_n}.csv"),
        (chart_path, os.path.basename(config.CHART_PNG)),
    ):
        dst = os.path.join(output_dir, flat_name)
        if os.path.abspath(src) != os.path.abspath(dst):
            with atomic_output_path(dst) as tmp_dst:
                shutil.copyfile(src, tmp_dst)

    _prune_standalone_generations(
        output_dir,
        active_generation=generation_id,
        manifest_path=manifest_path,
    )
    return full_path, top_path


def _prune_standalone_generations(output_dir, *, active_generation, manifest_path, keep=3):
    generations_root = os.path.join(output_dir, "generations")
    if not os.path.isdir(generations_root):
        return
    keep_set = {active_generation}
    live = load_manifest(manifest_path)
    if live and live.get("generation"):
        keep_set.add(live["generation"])
    entries = [
        name for name in os.listdir(generations_root)
        if os.path.isdir(os.path.join(generations_root, name))
    ]
    entries.sort(
        key=lambda name: (os.path.getmtime(os.path.join(generations_root, name)), name),
        reverse=True,
    )
    for name in entries:
        if len(keep_set) >= keep:
            break
        keep_set.add(name)
    for name in entries:
        if name not in keep_set:
            shutil.rmtree(os.path.join(generations_root, name), ignore_errors=True)


def run(
    segment_csv=None,
    output_dir=None,
    as_of=None,
    top_n=None,
    meta_path=None,
    manifest_path=None,
    publish_manifest=True,
):
    """Score `segment_csv`, collapse corporate groups, and atomically publish outputs."""
    segment_csv = str(segment_csv if segment_csv is not None else config.SEGMENT_CSV)
    output_dir = str(output_dir if output_dir is not None else config.OUTPUT_DIR)
    top_n = config.TOP_N if top_n is None else top_n
    meta_path = str(meta_path if meta_path is not None else config.SEGMENT_META_PATH)
    manifest_path = str(
        manifest_path
        if manifest_path is not None
        else os.path.join(output_dir, os.path.basename(config.MANIFEST_PATH))
    )
    if not os.path.exists(segment_csv):
        raise SystemExit(
            f"{segment_csv} not found — run `python rebuild.py --latest` or `python get_data.py` first."
        )

    os.makedirs(output_dir, exist_ok=True)
    segment = pd.read_csv(segment_csv, dtype=str)
    if segment.empty:
        raise ValueError(
            f"{segment_csv} contains 0 eligible companies — refusing to score an empty segment."
        )
    print(f"Loaded {len(segment):,} rows in segment")

    # Scored as at the snapshot date, not today. Ages and overdue flags must
    # not drift every time the script is re-run against a fixed CSV.
    if publish_manifest and as_of is None and load_manifest(meta_path) is None and load_manifest(manifest_path) is not None:
        raise ValueError(
            f"Segment metadata {meta_path} is missing while {manifest_path} exists — "
            "run `python rebuild.py --latest` or pass `--as-of YYYY-MM-DD` explicitly."
        )
    reference_date = _resolve_as_of(as_of, meta_path=meta_path, manifest_path=manifest_path)
    scored = score_segment(segment, reference_date)

    accounts = collapse_corporate_groups(scored)
    undated_skipped = len(segment) - len(scored)
    legal_entities = int(accounts["GroupCompanies"].sum()) if not accounts.empty else 0
    exact_duplicates_dropped = len(scored) - legal_entities
    groups_collapsed = legal_entities - len(accounts)
    print(f"Ranked {len(accounts):,} representatives from {legal_entities:,} legal entities "
          f"({legal_entities - len(accounts):,} additional heuristic group members)")

    scoring_counts = {
        "segment_companies": len(segment),
        "scored_companies": len(scored),
        "undated_skipped": undated_skipped,
        "exact_duplicates_dropped": exact_duplicates_dropped,
        "groups_collapsed": groups_collapsed,
        "accounts_ranked": len(accounts),
        "distinct_scores": int(accounts["Score"].nunique()) if not accounts.empty else 0,
    }
    if publish_manifest:
        full_path, top_path = _publish_standalone_generation(
            accounts=accounts,
            reference_date=reference_date,
            scoring_counts=scoring_counts,
            segment_csv=segment_csv,
            output_dir=output_dir,
            top_n=top_n,
            meta_path=meta_path,
            manifest_path=manifest_path,
        )
    else:
        full_path = os.path.join(output_dir, config.SCORED_OUTPUT_FILENAME)
        top_path = os.path.join(output_dir, f"top_{top_n}.csv")
        with atomic_output_path(full_path) as tmp_full:
            accounts.to_csv(tmp_full, index=False, compression="gzip")
        with atomic_output_path(top_path) as tmp_top:
            accounts.head(top_n).to_csv(tmp_top, index=False)

    print(f"Ranked accounts -> {full_path}")
    print(f"Top {top_n} -> {top_path}")
    return {
        "accounts": accounts,
        "as_of": reference_date.isoformat(),
        **scoring_counts,
        "scored_path": full_path,
        "top_path": top_path,
    }


def main(argv=()):
    parser = argparse.ArgumentParser(description="Score the filtered segment and rank accounts.")
    parser.add_argument(
        "--as-of",
        metavar="YYYY-MM-DD",
        default=None,
        help="Reference date for company age and overdue checks (defaults to outputs/manifest.json).",
    )
    args = parser.parse_args(list(argv))
    result = run(as_of=args.as_of)
    accounts = result["accounts"]
    print()
    print(accounts.head(10)[["CompanyName", "AgeYears", "GroupCompanies", "Score"]]
          .to_string(index=False))


if __name__ == "__main__":
    import sys
    main(sys.argv[1:])
