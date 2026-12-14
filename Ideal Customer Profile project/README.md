# [WIP 11/10/26] Which 25 UK property developers should a sales team call first?

This project builds a ranked call list from the Companies House public register. It starts with
5.7 million UK companies, filters for London registrations and development-related activity codes,
and scores the results as potential sales prospects. It ends with three illustrative outbound emails.

The example client is a company selling land-sourcing and planning software to property
developers, the market that startups like [LandTech](https://land.tech), [Orbital](https://www.orbital.tech/uk) and [Searchland](https://searchland.co.uk/) are in. The scoring
choices below are made for these potential buyers and would be different for others.

There is also an interactive version where you can set the weights yourself. See
[Running it](#running-it).

> **Case study: [Acquirepad UK target accounts](case_studies/acquirepad_uk/).** An independent,
> hypothetical UK outreach exercise with manually scored public evidence. The
> [one-page shortlist](case_studies/acquirepad_uk/outputs/acquirepad_uk_targets.pdf)
> shows illustrative first moves where recorded.

## How the score works

| Component | Weight | What it measures |
|---|---|---|
| **Industry fit** | 35 | How close the company's best matching SIC code is to property development. Secondary codes are discounted. |
| **Lifecycle fit** | 25 | Company age. Zero under 2 years, full marks from 4 to 9, falling to zero at 20. |
| **Commercial substance** | 25 | Whether the company is big enough to buy: its accounts type, plus outstanding mortgage charges. |
| **Filing health** | 15 | Whether filings are up to date. Overdue filings and `DORMANT` or `NO ACCOUNTS FILED` categories lose points. |

Each component scores between 0 and 1, and the weights add up to 100, so the total is a score out
of 100.

The weights are set by hand. There is no data on which of these companies have bought software, so
there is nothing to train a model on. A hand-weighted score also has the advantage that a sales
team can see why an account ranks where it does and disagree with it.
## Results (2026-12-13 snapshot baseline)

| | |
|---|---|
| Companies scanned | 5,696,486 |
| Passed the segment filter | 157,249 (2.76%) |
| Additional legal entities matched by the grouping rule | 19,915 |
| **Accounts ranked** | **137,334** |
| Distinct scores in the committed CSV | 803 |

The segment filter requires register status `Active`, a London registration postcode, and at least
one of six relevant SIC codes in any of the four slots. `Active` is not evidence of trading: the
committed ranking contains 44,686 rows in the `DORMANT` or `NO ACCOUNTS FILED` accounts categories.
It also contains 6,601 rows with a primary SIC outside the shortlist; secondary SIC codes can
qualify an entity. Those cases are permitted by design. Industry fit is the largest single weight,
not a guarantee that one eligible company outranks another.

![Age distribution of ranked representative legal entities against the lifecycle scoring window](outputs/segment_age.png)

**Top 5 accounts (2026-12-13 baseline):**

| # | Representative legal entity | Age | Accounts | Outstanding charges | Matched entities | Score |
|---|---|---|---|---|---|---|
| 1 | DSBL HMO Portfolio Limited | 6.5 | GROUP | 4 | 32 | 100.0 |
| 2 | Sibner Group Ltd | 4.5 | GROUP | 3 | 2 | 100.0 |
| 3 | Pearl Daventry Limited | 8.8 | FULL | 3 | 9 | 98.4 |
| 4 | Get Living Group (Middlewood Locks) Developments Limited | 8.4 | FULL | 3 | 34 | 98.4 |
| 5 | Thames Plaza Plc | 8.3 | FULL | 3 | 2 | 98.4 |

The active generation is pointed to atomically by [`outputs/manifest.json`](outputs/manifest.json)
(holding compressed `scored_segment.csv.gz`, `top_25.csv`, and `segment_age.png` under
`outputs/generations/`, with [`outputs/top_25.csv`](outputs/top_25.csv) and `outputs/segment_age.png`
mirrored for static readers). Publication is designed for a single-writer monthly job: the three
latest generations are retained (not leased to readers, so a reader pinned to an older generation
survives two newer rebuilds but not a third), and the flat mirror files are copied after the pointer
switch, so an interrupted mirror copy leaves `outputs/top_25.csv` or `outputs/segment_age.png` stale
until the next run repairs them (`python rebuild.py --validate-only` checks mirror parity before
committing).

At default weights the app preserves the committed export's scores and pipeline order, including
historical ties. New rebuilds and app reweighting break ties in the one-decimal score by company
number, in ascending order.

Seven rows in the committed historical ranking had no recognized postcode area under the previous
shape check. The positional UK postcode rules reject four more, for eleven in total. All eleven
remain ranked in the unfiltered app but are excluded by area filters. New rebuilds exclude such rows
at the segment gate. Syntax checks do not verify that an address exists.

## Two problems I found in the output

**4,401 companies tied at exactly 100.** The first version scored industry, lifecycle and filing
health only. Those three say whether a company is the right kind of company, but not whether it is
big enough to have a budget, so thousands of companies got full marks and the top 25 was
effectively in alphabetical order. I added commercial substance, which uses the accounts type as a
size proxy and outstanding registered charges as a financing proxy. That cut the tie
from 4,401 companies to 2.

**Several highly ranked legal entities looked related.** `PEARL MK 340`, `PEARL MK 330` and
`PEARL LUTTERWORTH 4400` illustrate a shared name stem. The pipeline uses the first
word of the name, registered address line 1 and postcode as a heuristic key; missing fields do not
produce a match. This can miss related companies or match unrelated ones. It does not establish
ownership, identify a parent or count active schemes.

Each ranked row represents one legal entity (`CompanyNumber`), selected by score and then company
number. Identical scored rows for a company count once; conflicting scored rows stop the rebuild.
A rebuild keeps a stable `GroupID` for a matched key, the sorted member company numbers as
a JSON array of strings (`GroupMemberCompanyNumbers`), and `LinkageConfidence` (`heuristic` or
`not_linked`). `GroupCompanies` is the number of matched legal entities, including the representative.
The committed snapshot predates these fields: it keeps the representative and count but cannot
recover the omitted member numbers. Its published order is preserved.

## Outstanding charges are a financing proxy

A mortgage charge is debt secured against a company's assets. Lenders and credit agencies read a
high number of charges as a risk, and on a credit report five outstanding charges is bad news.

The score uses only the representative legal entity's outstanding registered charges, not a group
total. A charge may secure development finance, but it does not say what is being financed or
whether any site is active. No outstanding charges does not imply inactivity.

The cost of this choice is that an over-leveraged developer close to administration looks the same
as a busy one. Filing health catches the ones that have stopped filing, but a company can be in
trouble and still file on time. The score is for deciding who to call first. It should not be used
to decide whether a customer can pay.

## What I would do with it

Give the top 25 to one rep as a call order, and treat it as a list of leads to work through, not
as qualified pipeline. Open each call with the fact that put the company on the list, such as its
outstanding registered charges or the registered address shared by potentially related entities.

Then record the outcome of every call against the four component scores. After a few weeks those
outcomes are the data on who buys that the project currently lacks, and the weights can be adjusted
to match: more weight for the components that predict a meeting, less for the ones that do not.
Keep credit checks as a separate step, for the reason given above.

## What's in the repo

| File | |
|---|---|
| [`1. data_acquisition.ipynb`](1.%20data_acquisition.ipynb) | The data source, why it uses the bulk file and not the API, and the segment filter |
| [`2. scoring_model.ipynb`](2.%20scoring_model.ipynb) | Each score component, with examples and the reasoning for each boundary |
| [`3. target_list.ipynb`](3.%20target_list.ipynb) | The SPV problem, the chart and the ranked top 25 |
| [`4. outbound_emails.ipynb`](4.%20outbound_emails.ipynb) | The three emails and how each one was written |
| `config.py` | Every targeting decision: SIC codes, postcodes, age boundaries and weights |
| `scoring.py` | The four components as plain functions |
| `get_data.py` | Downloads the register and filters it to the segment |
| `pipeline.py` | Scores, merges groups and ranks |
| `chart.py` | Draws the age distribution chart |
| `app.py` | The interactive ranking |
| `test_scoring.py` · `test_pipeline.py` | Tests for scoring, selection, linkage and app/pipeline parity |

## Running it

You need Python 3.12 or later.

```bash
git clone https://github.com/K-eet/Portfolio_Projects.git
cd "Portfolio_Projects/Ideal Customer Profile project"
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### The interactive app

```bash
streamlit run app.py
```

This opens at `http://localhost:8501`. It reads the ranked list already committed in `outputs/`,
so there is nothing to download first. Custom weights use the exported component values (rounded
in the historical CSV). New exports keep full component precision and explicit ranks. In the app you can:

- move the four weights and watch the call list re-order, with each account's change in rank
  against the default weights
- narrow the list by postcode area, activity and age
- see why any account ranks where it does, and which facts an opening line could use

### Rebuilding the ranking from the register

The committed outputs are the no-download path. To rebuild from the live Companies House register
on a clean clone:

```bash
python rebuild.py --latest              # discovers the latest ZIP (~493 MB), filters, scores, charts & writes outputs/manifest.json
python rebuild.py --snapshot 2026-12-13 # rebuilds from a specific snapshot date
python -m pytest -q                     # runs the tests without a download
```

`rebuild.py --latest --skip-if-unchanged` checks the Companies House index and skips rebuilding when
the published generation is intact and matches `outputs/manifest.json` (via `HEAD` ETag before
downloading, or SHA-256 after downloading when no ETag is returned). Rows with missing or future
incorporation dates are not scored. If you only change the scoring weights in `config.py`, run
`python pipeline.py` (which publishes a new validated generation and mirrors `outputs/top_25.csv`
and `outputs/segment_age.png`).

## Using it for a different market

The SIC codes, postcode areas, age boundaries and weights are all in `config.py`. To build a target
list for another segment, such as construction technology or general SaaS, edit that file and
re-run `get_data.py`. The code does not need to change, but the reasoning behind each number does,
because the current values are argued for property developers specifically.

## Limitations

1. **No revenue data.** Companies House does not publish turnover for small companies. Size is
   estimated from the accounts type and the number of charges.
2. **Registered address is not trading address.** Many companies use a formation agent or a head
   office as their registered address, so a London registration does not establish where a company
   trades or builds.
3. **SIC codes are self-declared.** Nobody audits them, and a company that changed its business
   years ago may never have updated its entry.

These limits are acceptable for a list that puts 25 plausible names in front of a salesperson in
priority order. They would not be acceptable if the score were used to qualify customers.

---

## License

The project code is licensed under the [MIT License](LICENSE).

**Data:** [Companies House Free Company Data Product](https://download.companieshouse.gov.uk/en_output.html),
snapshot `2026-09-01`. It is public and needs no API key. Contains public sector information
licensed under the Open Government Licence v3.0.
