"""
pipeline.py
Score the filtered segment and write the ranked target list.

get_data.py decided *membership* — who is in the segment at all. This decides
*order*. Splitting them matters in practice: reweighting the score is a
five-second re-run, while re-filtering means re-reading two gigabytes.

Usage:  python pipeline.py
"""

import hashlib
import json
import os
from datetime import date, datetime

import pandas as pd

import config
from manifest import load_manifest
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


def resolve_snapshot_date(meta_path=config.SEGMENT_META_PATH):
    """Return the snapshot date recorded by get_data.py, falling back to config."""
    meta = load_manifest(meta_path)
    if meta and meta.get("snapshot_date"):
        return date.fromisoformat(meta["snapshot_date"])
    return date.fromisoformat(config.SNAPSHOT_DATE)


def main():
    if not os.path.exists(config.SEGMENT_CSV):
        raise SystemExit(
            f"{config.SEGMENT_CSV} not found — run `python get_data.py` first."
        )

    os.makedirs(config.OUTPUT_DIR, exist_ok=True)
    segment = pd.read_csv(config.SEGMENT_CSV, dtype=str)
    print(f"Loaded {len(segment):,} rows in segment")

    # Scored as at the snapshot date, not today. Ages and overdue flags must
    # not drift every time the script is re-run against a fixed CSV.
    as_of = resolve_snapshot_date()
    scored = score_segment(segment, as_of)

    accounts = collapse_corporate_groups(scored)
    legal_entities = accounts["GroupCompanies"].sum()
    print(f"Ranked {len(accounts):,} representatives from {legal_entities:,} legal entities "
          f"({legal_entities - len(accounts):,} additional heuristic group members)")

    full_path = os.path.join(config.OUTPUT_DIR, "scored_segment.csv")
    top_path = os.path.join(config.OUTPUT_DIR, f"top_{config.TOP_N}.csv")
    accounts.to_csv(full_path, index=False)
    accounts.head(config.TOP_N).to_csv(top_path, index=False)

    print(f"Ranked accounts -> {full_path}")
    print(f"Top {config.TOP_N} -> {top_path}")
    print()
    print(accounts.head(10)[["CompanyName", "AgeYears", "GroupCompanies", "Score"]]
          .to_string(index=False))


if __name__ == "__main__":
    main()
