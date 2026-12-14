# Acquirepad UK: ideal customer profile

**Scenario.** An illustrative UK outreach exercise for [Acquirepad](https://www.acquirepad.com/).
The case study prioritises active UK commercial-property buyers with in-house operations.
Network proximity is one weighted dimension, not a requirement or proof that an introduction is available.

**UK terms.** The UK equivalent of the German exposé is the agent's information memorandum (IM).

## Scoring

Each firm is scored 0 to 3 on six dimensions. The weighted total is out of 100:

```
total = sum( weight[d] * score[d] / 3 )   for the six dimensions
```

A fact that cannot be verified from a public source scores 0 and is marked "unverified". So a low score
can mean "weak fit" or "no public evidence". The sources column shows which one applies.

The rubric uses the 12 months up to the supplied research snapshot (19 October 2026) as its
main activity window. Deal flow can score 1 for earlier regular UK deal activity as specified below.

**Freshness rule.** Apart from that deal-flow exception, score deal flow and triggers within the
12-month window. Slower facts
(segment, size, operating breadth, warm path, first moves and systems) need a source from the last three
years, so dated on or after 19 October 2023, or a live company or vendor page that describes the firm as it
is now. Anything older counts only if a fresh source backs it up. Otherwise the score drops to what current
evidence supports. This is a research guideline; the scorer does not check source dates or content.

The weights live in one place, `WEIGHTS` in `score.py`. Change them there and re-run `python score.py`.

| # | Dimension | Weight | Why this weight |
|---|---|---|---|
| 1 | Segment fit | 20 | The wrong type of firm cannot buy, however strong the other signals are. A UK commercial property buyer is the whole point of a UK entry. |
| 2 | Size fit | 5 | Mid-market is where a founder can reach the decision maker, but the size evidence is coarse. |
| 3 | Deal flow | 15 | More UK IMs and rent rolls mean more data to share across teams. Partly overlaps with active capital in the trigger. |
| 4 | Operating breadth | 15 | One operating system pays off when one firm runs many functions. Integrated firms feel the gaps between tools most. |
| 5 | Trigger | 35 | The strongest single signal. A new fund, owner, team or UK deal is when systems get chosen, and it gives a reason to call this month. |
| 6 | Warm path | 10 | A link to Acquirepad's network makes an intro easier, but the UK entry does not depend on it. |
| | **Total** | **100** | |

## Rubric

**1. Segment fit**
- 3: Private equity real estate investor, investment manager or asset manager whose main business is buying UK commercial real estate.
- 2: Real estate investor that buys UK commercial property as one part of a wider strategy (for example a pan-European manager, a REIT or a family office with a property arm).
- 1: Adjacent. Buys UK property, but mainly residential, development-led or lending.
- 0: Not a buyer of UK commercial property, or unverified.

**2. Size fit**
- 3: Mid-market. Roughly £1bn to £20bn real estate assets under management, or a clearly focused UK team.
- 2: Smaller (under £1bn) but active, or larger (£20bn to £50bn) with a distinct UK team.
- 1: Very small, or a large manager where the UK deal team sits inside a global platform.
- 0: Largest global managers (for example Blackstone, Brookfield) or unverified. A zero size
  score does not automatically exclude a candidate from the ranked output.

**3. Deal flow**
- 3: Three or more UK acquisitions or disposals in the last 12 months, with sources.
- 2: Two in the last 12 months.
- 1: One in the last 12 months, or regular UK deals in the prior two years.
- 0: None found, or unverified.

**4. Operating breadth** (how many of Acquirepad's functions the firm runs in-house)
- 3: Vertically integrated. Investment and asset management in-house, plus property management or letting in-house, or the firm describes itself as fully integrated.
- 2: Investment plus asset or portfolio management in-house. Property management outsourced or not evidenced.
- 1: Investment only, or an externally managed vehicle, or day-to-day management run by operating partners.
- 0: Unverified.

**5. Trigger** (last 12 months). Built from three parts, capped at 3:
- **Event, 0 to 2.**
  - 2: New UK fund, mandate or platform with capital committed, a new head of UK or UK office, first UK deals for a pan-European strategy, or a change of owner that brings new capital.
  - 1: A senior UK hire outside acquisitions, or an announced strategy or capital raise without a close.
- **Active capital, +1.** A UK acquisition, or a fund close with a confirmed UK allocation, in the last 12 months. Deals outside the UK do not count.
- **Data, digital or innovation hire, +1.** A named hire into one of those roles in the last 12 months.

**6. Warm path**
- 3: German-owned or German-backed. A German parent or owner, or a German manager itself.
- 2: A German partner, co-investor or sister company directly named, German operations, a direct link to Acquirepad's team or customers, or a parent in a market where Acquirepad already has customers (France, the Netherlands, Poland, Sweden).
- 1: Other continental European parent (for example Swiss or Belgian).
- 0: UK or non-European ownership only, or unverified.

## Unscored columns

- **why_fit:** the analyst's fit assessment.
- **trigger:** the recorded research note for the trigger, or a note that none was found.
- **first_move:** an illustrative entry point, question, or possible intro route. It does not
  establish that an intro is available, a contact is current, or the firm has the suggested need.
- **systems:** property tools recorded in the research.

`score.py` checks for a syntactically valid HTTP(S) citation on populated `first_move` and
`systems` fields. The links allow the reader to review the factual premises; they do not substantiate
the proposed outreach.

## What the score is not

It ranks a first call list. It is not a qualification decision. A firm that scores well still has to show
budget, a named owner of its data and workflow, and interest in a shared platform on a first call.
