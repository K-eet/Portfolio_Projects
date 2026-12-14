import csv
import json
from datetime import date

import pytest

import make_pdf
import score


def test_method_counts_candidates_instead_of_assuming_a_snapshot_size():
    assert "4 candidates scored" in make_pdf.method_text(4, 3)
    assert "27" not in make_pdf.method_text(4, 3)
    assert "3 shortlisted" in make_pdf.method_text(4, 3)


def test_plays_use_ranked_rows_and_recorded_scores_only():
    rows = [
        {"firm": "Event & Co", "trigger_event": "1", "score_deal_flow": "1", "score_warm_path": "0"},
        {"firm": "Repeat Buyer", "trigger_event": "0", "score_deal_flow": "2", "score_warm_path": "0"},
        {"firm": "Network Firm", "trigger_event": "0", "score_deal_flow": "3", "score_warm_path": "2"},
        {"firm": "No signal", "trigger_event": "0", "score_deal_flow": "1", "score_warm_path": "1"},
    ]

    assert list(make_pdf.suggested_plays(rows)) == [
        "<b>Recorded trigger event (score 1+):</b> Event &amp; Co.",
        "<b>UK deal flow (score 2+):</b> Repeat Buyer, Network Firm.",
        "<b>Warm-path evidence (score 2+):</b> Network Firm.",
    ]
    assert list(make_pdf.suggested_plays(rows[-1:])) == []


def test_footer_uses_the_supplied_snapshot_date():
    footer = make_pdf.footer_text(date(2025, 7, 2))
    assert "Research snapshot: 2025-07-02" in footer


@pytest.fixture
def render_paths(tmp_path, monkeypatch):
    ranked = tmp_path / "ranked.csv"
    pdf = tmp_path / "shortlist.pdf"
    snapshot = tmp_path / "snapshot.json"
    activity = tmp_path / "activity_evidence.csv"
    snapshot.write_text(json.dumps({"research_date": "2025-07-02"}), encoding="utf-8")
    activity.write_text("firm,evidence_date\nFixture Buyer,2025-07-01\n", encoding="utf-8")
    monkeypatch.setattr(score, "SNAPSHOT_JSON", snapshot)
    monkeypatch.setattr(score, "ACTIVITY_CSV", activity)
    monkeypatch.setattr(make_pdf, "RANKED_CSV", ranked)
    monkeypatch.setattr(make_pdf, "PDF_PATH", str(pdf))

    rows = [
        {"rank": "1", "research_date": "2025-07-02", "firm": "Fixture Buyer", "total_score": "80.0",
         "why_fit": "Fit", "trigger": "Capital committed", "first_move": "Ask.",
         "trigger_event": "2", "score_deal_flow": "2", "score_warm_path": "0"},
        {"rank": "15", "research_date": "2025-07-02", "firm": "Fixture Network", "total_score": "50.0",
         "why_fit": "Fit", "trigger": "No qualifying trigger found", "first_move": "",
         "trigger_event": "0", "score_deal_flow": "0", "score_warm_path": "2"},
    ]
    filler = {**rows[1], "score_warm_path": "0"}
    rows[1:1] = [
        {**filler, "rank": str(i), "firm": f"Fixture Candidate {i}", "total_score": "60.0"}
        for i in range(2, 15)
    ]
    rows.extend([
        {**filler, "rank": "16", "firm": "Fixture Tied"},
        {**filler, "rank": "17", "firm": "Fixture Below Cut", "total_score": "46.7"},
    ])
    with ranked.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return pdf, snapshot, activity


def test_main_prints_fixture_snapshot_count_and_plays(render_paths, monkeypatch):
    pdf, _, _ = render_paths
    simple_doc = make_pdf.SimpleDocTemplate
    monkeypatch.setattr(
        make_pdf, "SimpleDocTemplate", lambda *args, **kwargs: simple_doc(*args, pageCompression=0, **kwargs)
    )

    make_pdf.main([])

    content = pdf.read_bytes()
    assert b"Research snapshot: 2025-07-02" in content
    assert b"17 candidates scored; 16 shortlisted. Scores use 6 dimensions." in content
    assert rb"Recorded trigger event \(score 1+\):" in content
    assert rb"UK deal flow \(score 2+\):" in content
    assert rb"Warm-path evidence \(score 2+\):" in content
    assert content.count(b"Fixture Buyer.)") == 2
    assert content.count(b"Fixture Network.)") == 1
    assert b"(Fixture Network)" in content
    assert b"(Fixture Tied)" in content
    assert b"Fixture Below Cut" not in content


def test_main_rejects_cut_that_splits_a_tie(render_paths, monkeypatch):
    pdf, _, _ = render_paths
    monkeypatch.setattr(make_pdf, "TOP_N", 15)

    with pytest.raises(SystemExit, match="TOP_N = 15 splits a tie at 50.0"):
        make_pdf.main([])

    assert not pdf.exists()


def test_main_rejects_snapshot_older_than_evidence(render_paths):
    pdf, _, activity = render_paths
    activity.write_text("firm,evidence_date\nFixture Buyer,2025-07-03\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="evidence dated 2025-07-03 is newer"):
        make_pdf.main([])
    assert not pdf.exists()


def test_main_rejects_ranking_from_a_different_snapshot(render_paths):
    pdf, snapshot, _ = render_paths
    snapshot.write_text(json.dumps({"research_date": "2025-07-04"}), encoding="utf-8")
    with pytest.raises(SystemExit, match="Ranked CSV does not match"):
        make_pdf.main([])
    assert not pdf.exists()
