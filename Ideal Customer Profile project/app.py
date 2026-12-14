"""
app.py
An interactive front end over the ranked target-account list.

The score is transparent on purpose — a sales team will act on a score it can
argue with — so this app lets a visitor do the arguing: move the four weights,
narrow the segment, and watch the call list re-order. It reads the output of
pipeline.py rather than re-running it, so it starts in seconds and needs no
download.

Usage:  streamlit run app.py
"""

import os

import pandas as pd
import streamlit as st

import config
from get_data import postcode_area
from manifest import load_published_generation
from pipeline import HEURISTIC_LINKAGE, rank_accounts

HERE = os.path.dirname(os.path.abspath(__file__))
MANIFEST_JSON = os.path.join(HERE, config.MANIFEST_PATH)


def load_published_snapshot(manifest_path=None, here=HERE):
    """Resolve the single manifest pointer once and return (meta, scored_csv, cache_key)."""
    output_dir = config.OUTPUT_DIR
    if not os.path.isabs(output_dir):
        output_dir = os.path.join(here, output_dir)
    if manifest_path is None:
        manifest_path = os.path.join(output_dir, os.path.basename(config.MANIFEST_PATH))
    data, paths = load_published_generation(manifest_path=manifest_path, output_dir=output_dir)
    data = data or {}
    counts = data.get("counts") or {}

    scored_csv = paths["scored_csv"]
    if not os.path.exists(scored_csv):
        legacy = os.path.join(output_dir, "scored_segment.csv")
        if os.path.exists(legacy):
            scored_csv = legacy

    meta = {
        "generation": data.get("generation"),
        "snapshot_date": data.get("snapshot_date"),
        "scored_as_of": data.get("scored_as_of"),
        "refreshed_at": data.get("refreshed_at"),
        "source_file": data.get("source_file"),
        "companies_scanned": counts.get("companies_scanned"),
    }
    cache_key = (
        meta["generation"],
        os.stat(scored_csv).st_mtime_ns if os.path.exists(scored_csv) else None,
    )
    return meta, scored_csv, cache_key


def format_refresh_label(meta):
    """Format the loaded artifact's snapshot, scoring date (if distinct) and refresh timestamp."""
    snapshot = meta.get("snapshot_date") or "unknown"
    scored_as_of = meta.get("scored_as_of")
    refreshed = meta.get("refreshed_at")
    label = f"Companies House snapshot **{snapshot}**"
    if scored_as_of and scored_as_of != snapshot:
        label += f" (scored as of **{scored_as_of}**)"
    if refreshed:
        label += f" · refreshed **{refreshed.replace('T', ' ').replace('Z', ' UTC')}**"
    return label

COMPONENTS = {
    # weight key          column in scored_segment.csv   label shown to the visitor
    "industry_fit":         ("IndustryFit",         "Industry fit"),
    "lifecycle_fit":        ("LifecycleFit",        "Lifecycle fit"),
    "commercial_substance": ("CommercialSubstance", "Commercial substance"),
    "filing_health":        ("FilingHealth",        "Filing health"),
}

COMPONENT_HELP = {
    "industry_fit": "Is this the right sort of company? Graded by SIC code, not binary.",
    "lifecycle_fit": "Are they at the stage where the problem bites? Peaks at 4–9 years old.",
    "commercial_substance": "Accounts size class and outstanding registered charges as proxies.",
    "filing_health": "Would a salesperson waste a morning here? Overdue filings pull it down.",
}

COMPANY_URL = "https://find-and-update.company-information.service.gov.uk/company/{}"


@st.cache_data
def load_accounts(scored_csv, cache_key):
    """Cache a CSV version by published generation and modification time."""
    del cache_key
    accounts = pd.read_csv(scored_csv, dtype={"CompanyNumber": str}, float_precision="round_trip")
    accounts["PostcodeArea"] = accounts["Postcode"].map(postcode_area)
    accounts["SIC"] = accounts["PrimarySIC"].fillna("None supplied")
    accounts["MortgagesOutstanding"] = pd.to_numeric(
        accounts["MortgagesOutstanding"], errors="coerce").fillna(0).astype(int)
    if "Rank" not in accounts:  # The original snapshot stored rank as row order.
        accounts["Rank"] = range(1, len(accounts) + 1)
    accounts["DefaultRank"] = accounts["Rank"]
    return accounts


def talking_points(row):
    """Facts the register can support without inferring active sites."""
    points = []
    if row["GroupCompanies"] > 1:
        points.append(f"**{row['GroupCompanies']} legal entities** matched on first name word "
                      "and registered address. That suggests a possible link, not common ownership.")
    if row["MortgagesOutstanding"] > 0:
        plural = "s" if row["MortgagesOutstanding"] != 1 else ""
        points.append(f"**{row['MortgagesOutstanding']} outstanding registered charge{plural}**. "
                      "These do not identify active sites.")
    points.append(f"Incorporated **{row['Incorporated']}** ({row['AgeYears']} years old), "
                  f"filing **{str(row['AccountsCategory']).lower()}** accounts.")
    return points


st.set_page_config(page_title="Who should we call first?", page_icon="🎯", layout="wide")

meta, scored_csv, cache_key = load_published_snapshot()
accounts = load_accounts(scored_csv, cache_key)

vendor = config.VENDOR_PROFILE[0].lower() + config.VENDOR_PROFILE[1:]
scanned = meta.get("companies_scanned")
scanned_copy = f"{scanned:,} UK companies" if scanned else "the UK company register"

st.title("Who should we call first?")
st.markdown(
    f"A target-account model over the Companies House register for a hypothetical vendor: "
    f"*{vendor}*. It narrows {scanned_copy} to "
    f"**{len(accounts):,} London-registered prospects** and ranks them by a "
    f"four-part score. **The weights are yours to argue with** — change them below and the "
    f"list re-orders; narrow the segment in the sidebar. "
    f"[How it works](https://github.com/K-eet/Portfolio_Projects/tree/main/Ideal%20Customer%20Profile%20project)"
)
st.caption(format_refresh_label(meta))

# ---------------------------------------------------------------------------
# Weights — on the page rather than in the sidebar, which phones collapse
# ---------------------------------------------------------------------------
# Defaults live in session state only, so the reset button can overwrite them.
reset = st.session_state.pop("reset_weights", False)
for key, value in config.WEIGHTS.items():
    if reset or f"w_{key}" not in st.session_state:
        st.session_state[f"w_{key}"] = value

raw = {}
for column, (key, (_, label)) in zip(st.columns(4), COMPONENTS.items()):
    raw[key] = column.slider(label, 0, 100, step=5, key=f"w_{key}", help=COMPONENT_HELP[key])
total = sum(raw.values())

note, button = st.columns([3, 1])
if total not in (0, 100):
    note.caption(f"Your weights add up to {total}; they are rescaled to 100.")
if button.button("Reset to the model's weights", width="stretch"):
    st.session_state["reset_weights"] = True
    st.rerun()

if total == 0:
    st.error("At least one weight has to be above zero.")
    st.stop()
# Rescaled to sum to 100 so scores stay on the model's 0-100 scale.
weights = {key: value * 100 / total for key, value in raw.items()}

# ---------------------------------------------------------------------------
# Sidebar: segment filters
# ---------------------------------------------------------------------------
AGE_CAP = 40.0  # a handful of companies on the register are over a century old
with st.sidebar:
    st.header("Segment")
    areas = sorted(a for a in accounts["PostcodeArea"].unique() if a)
    chosen_areas = st.multiselect("London postcode area", areas, placeholder="All areas")
    sic_options = [s for s in accounts["SIC"].value_counts().index]
    chosen_sic = st.multiselect("Main activity (primary SIC code)", sic_options,
                                placeholder="All activities")
    age_range = st.slider("Company age (years)", 0.0, AGE_CAP, (0.0, AGE_CAP), step=0.5,
                          help=f"{AGE_CAP:.0f} means {AGE_CAP:.0f} and older.")
    has_charges_only = st.checkbox("Only companies with outstanding registered charges")
    top_n = st.select_slider("Accounts to show", [10, 25, 50, 100, 250], value=config.TOP_N)

# ---------------------------------------------------------------------------
# Re-score, filter, rank
# ---------------------------------------------------------------------------
reweighted = weights != config.WEIGHTS
ranked = rank_accounts(accounts, weights) if reweighted else accounts.sort_values("Rank")
ranked["Moved"] = ranked["DefaultRank"] - ranked["Rank"]

view = ranked
if chosen_areas:
    view = view[view["PostcodeArea"].isin(chosen_areas)]
if chosen_sic:
    view = view[view["SIC"].isin(chosen_sic)]
youngest, oldest = age_range
view = view[view["AgeYears"] >= youngest]
if oldest < AGE_CAP:
    view = view[view["AgeYears"] <= oldest]
if has_charges_only:
    view = view[view["MortgagesOutstanding"] > 0]

if view.empty:
    st.warning("No accounts match those filters.")
    st.stop()

shortlist = view.head(top_n)

c1, c2, c3 = st.columns(3)
c1.metric("Accounts in your segment", f"{len(view):,}")
c2.metric(f"Median score, top {len(shortlist)}", f"{shortlist['Score'].median():.1f}")
new_entries = int((shortlist["DefaultRank"] > top_n).sum()) if reweighted else 0
c3.metric(f"New to the top {top_n} under your weights", new_entries,
          help="Accounts in your shortlist that would not make the same-sized list "
               "under the model's default weights, before filtering.")

# ---------------------------------------------------------------------------
# The call list
# ---------------------------------------------------------------------------
st.subheader(f"Call order — top {len(shortlist)}")
st.caption("Default weights keep the export's published order. The committed export predates "
           "the company-number tie-break used on rebuilds and when weights change.")
table = shortlist.assign(
    Link=shortlist["CompanyNumber"].map(COMPANY_URL.format),
    Activity=shortlist["SIC"].str.replace(r"^\d+\s*-\s*", "", regex=True),
)[["Rank", "Moved", "CompanyName", "Score", "IndustryFit", "LifecycleFit",
   "CommercialSubstance", "FilingHealth", "AgeYears", "GroupCompanies",
   "MortgagesOutstanding", "Postcode", "Activity", "Link"]]

component_bar = dict(min_value=0.0, max_value=1.0, format="%.2f")
st.dataframe(
    table,
    hide_index=True,
    width="stretch",
    column_config={
        "Rank": st.column_config.NumberColumn("Rank", help="Rank across all accounts under your weights"),
        "Moved": st.column_config.NumberColumn(
            "Moved", format="%+d", help="Places gained (+) or lost (−) against the model's default weights"),
        "CompanyName": st.column_config.TextColumn("Company", width="medium"),
        "Activity": st.column_config.TextColumn("Activity", width="small"),
        "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.1f"),
        "IndustryFit": st.column_config.ProgressColumn("Industry", **component_bar),
        "LifecycleFit": st.column_config.ProgressColumn("Lifecycle", **component_bar),
        "CommercialSubstance": st.column_config.ProgressColumn("Substance", **component_bar),
        "FilingHealth": st.column_config.ProgressColumn("Filing", **component_bar),
        "AgeYears": st.column_config.NumberColumn("Age", format="%.1f"),
        "GroupCompanies": st.column_config.NumberColumn("Matched entities", help="Heuristic count, not a site count"),
        "MortgagesOutstanding": st.column_config.NumberColumn("Outstanding charges"),
        "Link": st.column_config.LinkColumn("Register", display_text="Open ↗"),
    },
)
st.download_button(
    "Download this list (CSV)",
    shortlist.drop(columns=["PostcodeArea", "SIC"]).to_csv(index=False),
    file_name="call_list.csv",
    mime="text/csv",
)

# ---------------------------------------------------------------------------
# Why is this company here?
# ---------------------------------------------------------------------------
st.subheader("Why is this company here?")
pick = st.selectbox("Pick an account from the list", shortlist["CompanyName"].tolist())
row = shortlist[shortlist["CompanyName"] == pick].iloc[0]

left, right = st.columns([3, 2])
with left:
    breakdown = pd.DataFrame({
        "Component": [label for _, label in COMPONENTS.values()],
        "Score (0–1)": [row[col] for col, _ in COMPONENTS.values()],
        "Weight": [weights[k] for k in COMPONENTS],
    })
    breakdown["Approx. points"] = breakdown["Score (0–1)"] * breakdown["Weight"]
    st.dataframe(breakdown.round({"Weight": 1, "Approx. points": 1}), hide_index=True, width="stretch")
    st.caption("Approximate contributions may not add up to the total: each is rounded, "
               "and the historical export also rounds component scores.")
    st.caption(f"{row['Score']:.1f} points in total — rank {row['Rank']:,} of {len(ranked):,}.")
with right:
    st.markdown("**What an opening line could cite**")
    for point in talking_points(row):
        st.markdown(f"- {point}")
    if row.get("LinkageConfidence") == HEURISTIC_LINKAGE:
        st.caption(f"Heuristic linkage. Member company numbers: {row['GroupMemberCompanyNumbers']}")
    elif row["GroupCompanies"] > 1:
        st.caption("This historical export did not retain the other member company numbers.")
    st.markdown(f"[View on Companies House ↗]({COMPANY_URL.format(row['CompanyNumber'])})")

with st.expander("What this is not"):
    st.markdown(
        "- **A prioritisation, not a qualification.** Outstanding registered charges are a positive "
        "proxy in this model, not proof of development activity. Keep payment-risk checks separate.\n"
        "- **No revenue data.** Companies House publishes no turnover for small companies; size is "
        "inferred from the accounts category.\n"
        "- **Registered address is not trading address**, and SIC codes are self-declared.\n"
        "- **Possible company groups are heuristic.** The highest-ranked legal entity under the "
        "default weights represents each match. Reweighting does not change the representative.\n\n"
        f"Data: Companies House Free Company Data Product — {format_refresh_label(meta)}. "
        "Contains public sector information licensed under the Open Government Licence v3.0."
    )
