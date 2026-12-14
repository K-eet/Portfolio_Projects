"""
test_pipeline.py
Unit tests for pipeline.py — date parsing and the end-to-end ranking, checked
on a small hand-built segment where the right answer is arguable in words.
"""

import json
import os
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import config
import pipeline
from get_data import is_in_segment, postcode_area
from pipeline import (parse_uk_date, score_segment,
                      group_key, collapse_corporate_groups, rank_accounts)

AS_OF = date(2026, 9, 1)


# --- Date parsing ----------------------------------------------------------

def test_parse_uk_date_day_first():
    # 03/04/2019 is 3 April, not 4 March. Getting this backwards would silently
    # mis-age a third of the register.
    assert parse_uk_date("03/04/2019") == date(2019, 4, 3)

def test_parse_uk_date_blank_variants():
    assert parse_uk_date("") is None
    assert parse_uk_date(None) is None
    assert parse_uk_date("nan") is None

def test_parse_uk_date_malformed_returns_none():
    assert parse_uk_date("not a date") is None


# --- Ranking ---------------------------------------------------------------

def _company(name, number, sic, incorporated, accounts_due="01/03/2027",
             category="FULL", conf_due="01/01/2027"):
    return {
        "CompanyName": name,
        "CompanyNumber": number,
        "RegAddress.AddressLine1": "1 Example Street",
        "RegAddress.PostCode": "SW1A 1AA",
        "RegAddress.PostTown": "LONDON",
        "IncorporationDate": incorporated,
        "Accounts.NextDueDate": accounts_due,
        "Accounts.AccountCategory": category,
        "ConfStmtNextDueDate": conf_due,
        "Mortgages.NumMortCharges": "2",
        "Mortgages.NumMortOutstanding": "1",
        "SICCode.SicText_1": sic,
        "SICCode.SicText_2": "",
        "SICCode.SicText_3": "",
        "SICCode.SicText_4": "",
    }


DEVELOPER = "41100 - Development of building projects"
LETTINGS = "68209 - Other letting of own property"


def test_ideal_prospect_outranks_the_rest():
    # Six years old, right SIC, filings clean -> should be first.
    segment = pd.DataFrame([
        _company("Too Young Ltd", "111", DEVELOPER, "01/03/2025"),
        _company("Ideal Developments Ltd", "222", DEVELOPER, "01/03/2020"),
        _company("Wrong Sector Ltd", "333", LETTINGS, "01/03/2020"),
    ])
    ranked = score_segment(segment, AS_OF)
    assert ranked.iloc[0]["CompanyName"] == "Ideal Developments Ltd"
    # FULL accounts (0.90) with one live charge (1/3): substance 0.70 -> 17.5
    # of the 25-point band. 35 + 25 + 17.5 + 15 = 92.5, not a clean 100.
    assert ranked.iloc[0]["Score"] == pytest.approx(92.5, abs=0.1)

def test_overdue_accounts_demote_an_otherwise_perfect_company():
    segment = pd.DataFrame([
        _company("Clean Ltd", "111", DEVELOPER, "01/03/2020"),
        _company("Overdue Ltd", "222", DEVELOPER, "01/03/2020",
                 accounts_due="01/03/2026"),
    ])
    ranked = score_segment(segment, AS_OF)
    assert list(ranked["CompanyName"]) == ["Clean Ltd", "Overdue Ltd"]
    # 15-point health band, 70% of it deducted -> 10.5 points lost.
    gap = ranked.iloc[0]["Score"] - ranked.iloc[1]["Score"]
    assert gap == pytest.approx(10.5, abs=0.1)

def test_company_without_incorporation_date_is_excluded():
    # A missing date is dropped, not guessed.
    segment = pd.DataFrame([
        _company("Known Ltd", "111", DEVELOPER, "01/03/2020"),
        _company("Undated Ltd", "222", DEVELOPER, ""),
    ])
    ranked = score_segment(segment, AS_OF)
    assert list(ranked["CompanyName"]) == ["Known Ltd"]

def test_company_incorporated_after_snapshot_is_excluded():
    segment = pd.DataFrame([
        _company("Existing Ltd", "111", DEVELOPER, "01/09/2026"),
        _company("Future Ltd", "222", DEVELOPER, "02/09/2026"),
    ])
    ranked = score_segment(segment, AS_OF)
    assert ranked["CompanyName"].tolist() == ["Existing Ltd"]
    assert ranked.iloc[0]["AgeYears"] == 0

def test_blank_accounts_category_as_read_from_csv_can_be_scored(tmp_path):
    path = tmp_path / "segment.csv"
    pd.DataFrame([_company("Unknown Ltd", "111", DEVELOPER, "01/03/2020", category="")]).to_csv(path, index=False)
    segment = pd.read_csv(path, dtype=str)
    assert pd.isna(segment.iloc[0]["Accounts.AccountCategory"])
    row = score_segment(segment, AS_OF).iloc[0]
    assert row["FilingHealth"] == 1
    assert row["CommercialSubstance"] == pytest.approx((1 - config.SUBSTANCE_SIZE_SHARE) / 3)

def test_empty_segment_retains_ranked_schema():
    scored = score_segment(pd.DataFrame(), AS_OF)
    assert scored.empty
    assert {"CompanyNumber", "Score", "Rank"}.issubset(scored.columns)
    accounts = collapse_corporate_groups(scored)
    assert accounts.empty
    assert "GroupMemberCompanyNumbers" in accounts.columns

def test_postcode_area_requires_a_complete_postcode():
    assert postcode_area("SW") == ""
    assert postcode_area(" sw1a1aa ") == "SW"

@pytest.mark.parametrize(("postcode", "area"), [
    ("SW6 5AZ. ", "SW"),
    ("E5, 9ND", "E"),
    ("E6 3 DS", "E"),
    ("EC2N4 AH", "EC"),
    ("SW. ", ""),
])
def test_postcode_area_normalizes_register_formatting(postcode, area):
    assert postcode_area(postcode) == area

@pytest.mark.parametrize("postcode", ["SW1 1CI", "W1Y 3FA", "SE1O 8EX"])
def test_segment_rejects_disallowed_postcode_letters(postcode):
    company = _company("Example Ltd", "111", DEVELOPER, "01/03/2020")
    company["CompanyStatus"] = "Active"
    assert is_in_segment(company)

    company["RegAddress.PostCode"] = postcode
    assert not is_in_segment(company)


@pytest.mark.parametrize("category", ["DORMANT", "NO ACCOUNTS FILED"])
def test_accounts_category_affects_scoring_not_segment_membership(category):
    company = _company("Example Ltd", "111", DEVELOPER, "01/03/2020", category=category)
    company["CompanyStatus"] = "Active"

    assert is_in_segment(company)
    scored = score_segment(pd.DataFrame([company]), AS_OF)
    assert scored.iloc[0]["FilingHealth"] == pytest.approx(1 - config.DORMANT_PENALTY)


def test_segment_checks_secondary_sic_slots():
    unrelated = "56101 - Licensed restaurants"
    company = _company("Example Ltd", "111", unrelated, "01/03/2020")
    company["CompanyStatus"] = "Active"
    assert not is_in_segment(company)

    company["SICCode.SicText_4"] = DEVELOPER
    assert is_in_segment(company)
    scored = score_segment(pd.DataFrame([company]), AS_OF)
    assert scored.iloc[0]["PrimarySIC"] == unrelated
    assert scored.iloc[0]["IndustryFit"] == pytest.approx(config.SECONDARY_SIC_DISCOUNT)

def test_component_columns_are_preserved_for_inspection():
    # A score a salesperson cannot decompose is a score they will not trust.
    segment = pd.DataFrame([_company("Ideal Ltd", "111", DEVELOPER, "01/03/2020")])
    ranked = score_segment(segment, AS_OF)
    for column in ("IndustryFit", "LifecycleFit", "FilingHealth", "Score"):
        assert column in ranked.columns

def test_live_charges_lift_an_otherwise_identical_company():
    # Outstanding charges raise the score as a financing proxy.
    financed = _company("Financed Ltd", "111", DEVELOPER, "01/03/2020")
    financed["Mortgages.NumMortOutstanding"] = "3"
    unfinanced = _company("Unfinanced Ltd", "222", DEVELOPER, "01/03/2020")
    unfinanced["Mortgages.NumMortOutstanding"] = "0"
    ranked = score_segment(pd.DataFrame([financed, unfinanced]), AS_OF)
    assert list(ranked["CompanyName"]) == ["Financed Ltd", "Unfinanced Ltd"]

def test_substance_column_is_preserved_for_inspection():
    segment = pd.DataFrame([_company("Ideal Ltd", "111", DEVELOPER, "01/03/2020")])
    assert "CommercialSubstance" in score_segment(segment, AS_OF).columns


@pytest.mark.parametrize("legacy_csv", [False, True])
def test_app_score_and_rank_match_pipeline_export(tmp_path, monkeypatch, legacy_csv):
    segment = pd.DataFrame([
        _company(f"Company {i} Ltd", f"{i:08}", DEVELOPER, f"{i:02}/03/2023")
        for i in range(1, 25)
    ])
    ranked = collapse_corporate_groups(score_segment(
        segment.assign(**{"RegAddress.AddressLine1": segment["CompanyNumber"]}), AS_OF,
    ))
    if legacy_csv:
        exported = ranked.drop(columns=[
            "Rank", "GroupID", "GroupMemberCompanyNumbers", "LinkageConfidence",
        ]).round({"LifecycleFit": 3, "CommercialSubstance": 3})
        assert not rank_accounts(exported)["Score"].equals(ranked["Score"])
    else:
        exported = ranked.iloc[::-1]
    exported.to_csv(tmp_path / "scored_segment.csv", index=False)
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))

    st.cache_data.clear()
    app = AppTest.from_file(str(Path(__file__).with_name("app.py"))).run()
    assert not app.exception
    columns = ["CompanyName", "Score", "Rank"]
    pd.testing.assert_frame_equal(app.dataframe[0].value[columns].reset_index(drop=True), ranked[columns])


def test_app_reweighting_ranks_rounded_ties_by_company_number(tmp_path, monkeypatch):
    segment = pd.DataFrame([
        _company("ALPHA LTD", "00000001", DEVELOPER, "01/03/2020"),
        _company("BETA LTD", "00000002", DEVELOPER, "01/03/2020"),
        _company("GAMMA LTD", "00000003", DEVELOPER, "01/03/2020"),
    ])
    scored = score_segment(segment, AS_OF).assign(
        IndustryFit=[0.7, 1.0, 0.25],
        LifecycleFit=[0.5001, 0.5004, 0.8],
    )
    collapse_corporate_groups(rank_accounts(scored)).to_csv(tmp_path / "scored_segment.csv", index=False)
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))

    st.cache_data.clear()
    app = AppTest.from_file(str(Path(__file__).with_name("app.py"))).run()
    for key in config.WEIGHTS:
        app.slider(key=f"w_{key}").set_value(100 if key == "lifecycle_fit" else 0)
    app.run()

    assert not app.exception
    table = app.dataframe[0].value
    assert table["CompanyName"].tolist() == ["GAMMA LTD", "ALPHA LTD", "BETA LTD"]
    assert table["Score"].tolist() == [80.0, 50.0, 50.0]
    assert table["Rank"].tolist() == [1, 2, 3]
    assert table["Moved"].tolist() == [2, 0, -2]


def test_equal_scores_use_company_number_for_rank_and_group_representative():
    segment = pd.DataFrame([
        _company("PEARL A", "00000002", DEVELOPER, "01/03/2020"),
        _company("PEARL B", "00000001", DEVELOPER, "01/03/2020"),
    ])
    for source in (segment, segment.iloc[::-1]):
        scored = score_segment(source, AS_OF)
        assert scored["CompanyNumber"].tolist() == ["00000001", "00000002"]
        assert scored["Rank"].tolist() == [1, 2]
        assert collapse_corporate_groups(scored)["CompanyNumber"].tolist() == ["00000001"]


def test_rebuild_preserves_python_rounding_at_a_score_midpoint():
    company = _company("Midpoint Ltd", "00000001", "56101 - Licensed restaurants",
                       "01/09/2022", category="GROUP", conf_due="01/08/2026")
    company["SICCode.SicText_2"] = "68100 - Buying and selling of own real estate"
    company["Mortgages.NumMortOutstanding"] = "0"
    assert score_segment(pd.DataFrame([company]), AS_OF).iloc[0]["Score"] == 71.3


def test_app_labels_the_historical_score_breakdown_as_approximate(tmp_path, monkeypatch):
    # A company whose rounded component contributions sum to 95.4 while the
    # unrounded weighted total rounds to 95.5 (same midpoint effect as the
    # historical HE4 CREWE 1 GP LIMITED row).
    row = pd.DataFrame([{
        "CompanyName": "APPROXIMATE BREAKDOWN LTD",
        "CompanyNumber": "00000099",
        "AddressLine1": "10 Hanover Square",
        "Postcode": "W1S 1BJ",
        "PostTown": "LONDON",
        "Incorporated": "2020-03-01",
        "AgeYears": 6.5,
        "PrimarySIC": DEVELOPER,
        "AccountsCategory": "FULL",
        "MortgageCharges": 3,
        "MortgagesOutstanding": 3,
        "IndustryFit": 1.0,
        "CommercialSubstance": 0.935,
        "LifecycleFit": 0.946,
        "FilingHealth": 0.896,
        "Score": 95.5,
        "Rank": 1,
        "GroupCompanies": 1,
    }])
    row.to_csv(tmp_path / "scored_segment.csv", index=False)
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))

    st.cache_data.clear()
    app = AppTest.from_file(str(Path(__file__).with_name("app.py"))).run()
    app.selectbox[0].set_value("APPROXIMATE BREAKDOWN LTD").run()

    assert not app.exception
    assert app.dataframe[1].value["Approx. points"].sum() == pytest.approx(95.4)
    assert any("95.5 points in total" in item.value for item in app.caption)
    assert any("may not add up to the total" in item.value for item in app.caption)


# --- Corporate group collapsing --------------------------------------------

def test_group_key_matches_spv_siblings():
    # Same developer, one company per scheme, one registered office.
    a = group_key("PEARL MK 340 LIMITED", "10 Hanover Square", "W1S 1BJ")
    b = group_key("PEARL LUTTERWORTH 4400 LIMITED", "10 Hanover Square", "W1S 1BJ")
    assert a == b

def test_group_key_separates_unrelated_companies_at_one_address():
    # Formation agents are the registered office for thousands of unrelated
    # companies. Address alone would merge genuinely distinct prospects.
    a = group_key("ALPHA DEVELOPMENTS LTD", "1 Agent House", "EC1A 1AA")
    b = group_key("BETA HOMES LTD", "1 Agent House", "EC1A 1AA")
    assert a != b

def test_group_key_separates_same_stem_at_different_addresses():
    a = group_key("PEARL MK 340 LIMITED", "10 Hanover Square", "W1S 1BJ")
    b = group_key("PEARL HOMES LIMITED", "99 Other Road", "SE1 2AA")
    assert a != b

def test_collapse_keeps_the_best_scoring_sibling_and_counts_the_family():
    spv_a = _company("PEARL MK 340 LIMITED", "111", DEVELOPER, "01/03/2020")
    spv_b = _company("PEARL MK 330 LIMITED", "222", DEVELOPER, "01/03/2020")
    # Give the second SPV overdue accounts so the ranking is unambiguous.
    spv_b["Accounts.NextDueDate"] = "01/03/2026"
    other = _company("SOLO DEVELOPMENTS LTD", "333", DEVELOPER, "01/03/2020")
    other["RegAddress.AddressLine1"] = "99 Other Road"

    ranked = score_segment(pd.DataFrame([spv_a, spv_b, other]), AS_OF)
    accounts = collapse_corporate_groups(ranked)

    names = list(accounts["CompanyName"])
    assert "PEARL MK 340 LIMITED" in names
    assert "PEARL MK 330 LIMITED" not in names   # folded into its sibling
    assert "SOLO DEVELOPMENTS LTD" in names
    assert len(accounts) == 2

def test_collapse_reports_count_of_matched_legal_entities():
    spvs = [_company(f"PEARL SITE {i} LIMITED", str(i), DEVELOPER, "01/03/2020")
            for i in range(12)]
    accounts = collapse_corporate_groups(score_segment(pd.DataFrame(spvs), AS_OF))
    assert len(accounts) == 1
    assert accounts.iloc[0]["GroupCompanies"] == 12


def test_group_linkage_preserves_member_strings_and_holds_when_representative_changes():
    segment = pd.DataFrame([
        _company("PEARL A", "00000002", DEVELOPER, "01/03/2020"),
        _company("pearl B", "SC000001", DEVELOPER, "01/03/2020"),
    ])
    segment.loc[1, "RegAddress.PostCode"] = "sw1a1aa"
    scored = score_segment(segment, AS_OF)
    first = collapse_corporate_groups(scored).iloc[0]
    scored.loc[scored["CompanyNumber"] == "SC000001", "Score"] = 100
    second = collapse_corporate_groups(scored.iloc[::-1]).iloc[0]

    assert first["CompanyNumber"] == "00000002"
    assert second["CompanyNumber"] == "SC000001"
    assert first["GroupID"] and first["GroupID"] == second["GroupID"]
    assert second["LinkageConfidence"] == "heuristic"
    assert json.loads(second["GroupMemberCompanyNumbers"]) == ["00000002", "SC000001"]


def test_grouping_rejects_conflicting_rows_for_one_legal_entity():
    segment = pd.DataFrame([
        _company("ALPHA A", "00000001", DEVELOPER, "01/03/2020"),
        _company("BETA A", "00000001", DEVELOPER, "01/03/2020"),
        _company("BETA B", "00000002", DEVELOPER, "01/03/2020"),
    ])
    with pytest.raises(ValueError, match="Conflicting records for company number '00000001'"):
        collapse_corporate_groups(score_segment(segment, AS_OF))


def test_grouping_counts_identical_duplicate_rows_once():
    first = _company("PEARL A", "00000001", DEVELOPER, "01/03/2020")
    second = _company("PEARL B", "00000002", DEVELOPER, "01/03/2020")
    segment = pd.DataFrame([first, first, second])
    accounts = collapse_corporate_groups(score_segment(segment, AS_OF))

    assert accounts["CompanyNumber"].tolist() == ["00000001"]
    assert accounts["GroupCompanies"].tolist() == [2]
    assert json.loads(accounts.iloc[0]["GroupMemberCompanyNumbers"]) == ["00000001", "00000002"]


def test_pipeline_summary_excludes_duplicate_rows_from_linkage_counts(tmp_path, monkeypatch, capsys):
    first = _company("PEARL A", "00000001", DEVELOPER, "01/03/2020")
    second = _company("PEARL B", "00000002", DEVELOPER, "01/03/2020")
    segment_path = tmp_path / "segment.csv"
    pd.DataFrame([first, first, second]).to_csv(segment_path, index=False)
    monkeypatch.setattr(config, "SEGMENT_CSV", segment_path)
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)

    pipeline.main()

    output = capsys.readouterr().out
    assert "Loaded 3 rows in segment" in output
    assert "Ranked 1 representatives from 2 legal entities (1 additional heuristic group members)" in output


@pytest.mark.parametrize("missing", [None, "", float("nan")])
def test_missing_address_does_not_link_unrelated_entities(missing):
    segment = pd.DataFrame([
        _company("PEARL A", "00000002", DEVELOPER, "01/03/2020"),
        _company("PEARL B", "00000001", DEVELOPER, "01/03/2020"),
    ])
    segment["RegAddress.AddressLine1"] = missing
    accounts = collapse_corporate_groups(score_segment(segment, AS_OF))
    assert accounts["LinkageConfidence"].tolist() == ["not_linked", "not_linked"]
    assert accounts["GroupID"].isna().all()
    assert accounts["GroupMemberCompanyNumbers"].map(json.loads).tolist() == [["00000001"], ["00000002"]]


def test_app_describes_groups_and_charges_without_inferring_sites(tmp_path, monkeypatch):
    segment = pd.DataFrame([
        _company("PEARL A", "00000001", DEVELOPER, "01/03/2020"),
        _company("PEARL B", "00000002", DEVELOPER, "01/03/2020"),
    ])
    collapse_corporate_groups(score_segment(segment, AS_OF)).to_csv(
        tmp_path / "scored_segment.csv", index=False,
    )
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))

    app = AppTest.from_file(str(Path(__file__).with_name("app.py"))).run()
    assert not app.exception
    assert any("not common ownership" in item.value for item in app.markdown)
    assert any("do not identify active sites" in item.value for item in app.markdown)
    assert any("00000001" in item.value and "00000002" in item.value for item in app.caption)


def test_app_loads_rebuilt_linkage_when_the_export_path_stays_the_same(tmp_path, monkeypatch):
    segment = pd.DataFrame([
        _company("PEARL A", "00000001", DEVELOPER, "01/03/2020"),
        _company("PEARL B", "00000002", DEVELOPER, "01/03/2020"),
    ])
    rebuilt = collapse_corporate_groups(score_segment(segment, AS_OF))
    path = tmp_path / "scored_segment.csv"
    rebuilt.drop(columns=["GroupID", "GroupMemberCompanyNumbers", "LinkageConfidence"]).to_csv(path, index=False)
    initial = path.stat()
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))
    app_path = str(Path(__file__).with_name("app.py"))

    historical = AppTest.from_file(app_path).run()
    assert not historical.exception
    assert any("did not retain" in item.value for item in historical.caption)

    rebuilt.to_csv(path, index=False)
    os.utime(path, ns=(initial.st_atime_ns, initial.st_mtime_ns + 1_000_000_000))
    current = AppTest.from_file(app_path).run()
    assert not current.exception
    assert any('["00000001", "00000002"]' in item.value for item in current.caption)
    assert not any("did not retain" in item.value for item in current.caption)
