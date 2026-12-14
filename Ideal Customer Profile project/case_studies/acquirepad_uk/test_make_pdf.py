from datetime import date

import make_pdf


def test_method_counts_candidates_instead_of_assuming_a_snapshot_size():
    assert "4 candidates scored" in make_pdf.method_text(4)
    assert "27" not in make_pdf.method_text(4)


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
