"""Tests for score.py, each named for the rule it protects."""

import csv
from datetime import date

import pytest
from dateutil.relativedelta import relativedelta

import score

DIRECT = [d for d in score.WEIGHTS if d != "trigger"]
ALL_TAGS = DIRECT + [tag for tag, _ in score.TRIGGER_PARTS.values()]


def make_row(firm="Firm", sources="", unverified=None, event=0, active=0, data=0, **scores):
    row = {"firm": firm, "sources": sources,
           "trigger_event": str(event), "trigger_active_capital": str(active),
           "trigger_data_hire": str(data)}
    for dim in DIRECT:
        row[f"score_{dim}"] = str(scores.get(dim, 0))
    if unverified is None:
        zero = [d for d in DIRECT if not scores.get(d)]
        zero += [t for t, v in (("trigger_event", event), ("active_capital", active),
                                ("data_hire", data)) if not v]
        unverified = ";".join(zero)
    row["unverified"] = unverified
    return row


def test_weights_sum_to_100_so_totals_need_no_rescaling():
    assert sum(score.WEIGHTS.values()) == 100


def test_full_marks_on_every_dimension_scores_100():
    assert score.weighted_total({d: 3 for d in score.WEIGHTS}) == 100


def test_trigger_parts_add_up_and_cap_at_three():
    assert score.trigger_score(make_row(event=2, active=1)) == 3
    assert score.trigger_score(make_row(event=2, active=1, data=1)) == 3
    assert score.trigger_score(make_row(active=1)) == 1


def test_a_score_above_zero_without_a_url_is_rejected():
    row = make_row(deal_flow=2)
    assert any("deal_flow" in p for p in score.check_row(row))


@pytest.mark.parametrize("url", [
    "httpbogus", "http:/missing-host", "https://", "ftp://example.com",
    "http://[invalid", "https://has space.example", "https://user@",
    "https://example.com:notaport/report", "https://example.com:65536/path",
    "https://.", "https://example..com", "https://-example.com", "https://example.123",
    "https://localhost", "https://example.com:/path",
    "https://example.com/bad%zz", "https://example.com/bad%3", "https://example.com/<>",
    "\x00https://example.com/path", "https://example.com/bad\x00path",
    "https://example.com/?bad=%ZZ",
    'https://example.com/?bad="quote"', "https://example.com/#bad%2",
    "https://example.com/#bad{fragment}", "https://example.com/#extra#delimiter",
])
def test_invalid_links_cannot_back_scores_or_text(url):
    row = make_row(deal_flow=2, sources=f"deal_flow: {url} | first_move: {url} | systems: {url}")
    row.update(first_move="Jane Doe", systems="Example system")

    assert score.check_row(row) == [
        "deal_flow scores 2 with no source URL",
        "first_move is filled in with no source URL",
        "systems is filled in with no source URL",
    ]


def test_active_capital_needs_its_own_source():
    row = make_row(active=1, sources="trigger_event: https://example.com/a")
    assert any("active_capital" in p for p in score.check_row(row))


def test_a_zero_score_must_be_marked_unverified():
    row = make_row(unverified="segment")
    assert any("warm_path" in p for p in score.check_row(row))


def test_a_fully_sourced_row_passes():
    row = make_row(deal_flow=3, active=1,
                   sources="deal_flow: https://example.com/a | active_capital: https://example.com/b")
    assert score.check_row(row) == []


def test_a_named_first_move_needs_a_source():
    row = make_row()
    row["first_move"] = "Jane Doe, head of acquisitions."
    assert any("first_move" in p for p in score.check_row(row))


def test_ties_break_on_deal_flow_not_on_csv_order():
    busy = make_row("Busy", deal_flow=3)
    quiet = make_row("Quiet", segment=3)
    weights = {d: 0 for d in score.WEIGHTS} | {"deal_flow": 50, "segment": 50}
    ranked = score.rank([quiet, busy], weights)
    assert [r["firm"] for r in ranked] == ["Busy", "Quiet"]


def test_sources_page_lists_every_firm_and_marks_the_page_cut():
    rows = [make_row(f"Firm {i}", deal_flow=3,
                     sources=f"deal_flow: https://www.example.com/{i}") for i in range(score.PAGE_TOP_N + 2)]
    for r in rows:
        r.update(why_fit="Why.", trigger="Trigger.", first_move="", systems="")
    md = score.sources_markdown(score.rank(rows))
    assert all(f"Firm {i}" in md for i in range(score.PAGE_TOP_N + 2))
    assert "## Not on the page" in md
    assert "[example.com](https://www.example.com/0)" in md


def test_sources_page_omits_malformed_links_but_keeps_valid_citations():
    row = make_row(deal_flow=2, sources="deal_flow: httpbogus ; http://example.com/path")
    row.update(why_fit="Fit", trigger="No UK trigger found.")

    assert score.check_row(row) == []
    md = score.sources_markdown(score.rank([row]))
    assert "httpbogus" not in md
    assert "[example.com](http://example.com/path)" in md


def test_valid_dns_hostname_and_port_are_accepted():
    assert score.is_source_url("https://Sub.Example.com:8443/path")


def test_valid_escapes_and_delimiters_in_url_components_are_accepted():
    assert score.is_source_url("https://example.com/a%20b;c?ref=/a%2Fb?c#part-2")


def test_scored_triggers_have_matching_evidence_in_the_recent_window():
    snapshot = score.read_snapshot_date()
    recent_start = snapshot - relativedelta(years=1) + relativedelta(days=1)
    with open(score.ACTIVITY_CSV, encoding="utf-8", newline="") as stream:
        recent = {
            (row["firm"], basis.replace(" ", "_"), row["source_url"])
            for row in csv.DictReader(stream)
            if recent_start <= date.fromisoformat(row["evidence_date"]) <= snapshot
            for basis in row["basis"].split("; ")
        }
    with open(score.TARGETS_CSV, encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            sources = score.parse_sources(row["sources"])
            for col, (tag, _) in score.TRIGGER_PARTS.items():
                if int(row[col]) > 0:
                    assert any((row["firm"], tag, url) in recent for url in sources.get(tag, [])), (row["firm"], tag)
