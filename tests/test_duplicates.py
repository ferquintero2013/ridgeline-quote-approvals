from app.duplicates import find_duplicate
from tests.conftest import make_draft


def test_sample_resubmission_is_a_duplicate(drafts):
    # DQ-24110: same RFQ-1010 and same lines as DQ-24102, 74 minutes later.
    assert find_duplicate(drafts["DQ-24110"], [drafts["DQ-24102"]], 24) == "DQ-24102"


def test_a_draft_never_duplicates_itself(drafts):
    assert find_duplicate(drafts["DQ-24102"], [drafts["DQ-24102"]], 24) is None


def test_only_earlier_drafts_count(drafts):
    assert find_duplicate(drafts["DQ-24102"], [drafts["DQ-24110"]], 24) is None


def test_outside_the_window_is_not_a_duplicate():
    first = make_draft([("RL1", 5)], draft_id="A", created_at="2026-10-11T09:00:00-05:00")
    within = make_draft([("RL1", 5)], draft_id="B", created_at="2026-10-12T09:00:00-05:00")  # 24h exactly
    after = make_draft([("RL1", 5)], draft_id="C", created_at="2026-10-12T09:01:00-05:00")
    assert find_duplicate(within, [first], 24) == "A"
    assert find_duplicate(after, [first], 24) is None


def test_different_rfq_or_lines_are_not_duplicates():
    base = make_draft([("RL1", 5), ("RL2", 1)], draft_id="A", created_at="2026-10-12T08:00:00-05:00")
    other_rfq = make_draft([("RL1", 5), ("RL2", 1)], draft_id="B", rfq_id="RFQ-OTHER")
    other_qty = make_draft([("RL1", 6), ("RL2", 1)], draft_id="C")
    extra_line = make_draft([("RL1", 5), ("RL2", 1), ("RL3", 1)], draft_id="D")
    for d in (other_rfq, other_qty, extra_line):
        assert find_duplicate(d, [base], 24) is None


def test_line_order_and_description_do_not_matter():
    base = make_draft([("RL1", 5), ("RL2", 1)], draft_id="A", created_at="2026-10-12T08:00:00-05:00")
    reordered = make_draft([("rl2", 1), ("RL1", 5)], draft_id="B")
    reordered["lines"][0]["description"] = "re-extracted text"
    assert find_duplicate(reordered, [base], 24) == "A"


def test_points_at_the_earliest_original():
    a = make_draft([("RL1", 5)], draft_id="A", created_at="2026-10-12T07:00:00-05:00")
    b = make_draft([("RL1", 5)], draft_id="B", created_at="2026-10-12T08:00:00-05:00")
    c = make_draft([("RL1", 5)], draft_id="C")
    assert find_duplicate(c, [b, a], 24) == "A"
