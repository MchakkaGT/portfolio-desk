from datetime import date
import json
import unittest

from robinhood_review.brief_validation import brief_date_ranges, review_briefs


MONDAY = date(2026, 11, 16)
PRIMARY = {"label": "Issuer release", "url": "https://issuer.example.com/quarter", "role": "primary",
           "finding": "The issuer confirmed the release and guidance."}
INDEPENDENT = {"label": "Independent analysis", "url": "https://publisher.example.org/analysis",
               "role": "independent", "finding": "Cash flow lagged the increase in earnings.", "stance": "mixed",
               "published_on": "2026-11-16", "horizon": "This reporting quarter"}
EARNINGS = {
    "ticker": "XYZ", "kind": "earnings", "event_id": "results", "event_date": "2026-11-16",
    "title": "Quarterly results", "summary": "Results met estimates. Cash conversion remains uncertain.",
    "evidence": ["The issuer confirmed revenue growth."], "risks": ["Cash flow could weaken."],
    "invalidation": "Management withdraws guidance.", "watch_next": ["Check working capital."],
    "sources": [PRIMARY, INDEPENDENT],
    "decision_context": {"company_name": "Example Equipment", "business": "Sells equipment to manufacturers.",
                         "expectations": "Consensus expects revenue growth.", "upside": "A stronger forecast could help.",
                         "downside": "Lower margins could disappoint.", "takeaway": "Wait for new guidance."},
}


def review(proposals, *, kind="earnings"):
    return review_briefs({"briefs": proposals}, ["XYZ"], MONDAY, expected_kind=kind)


class BriefValidationTests(unittest.TestCase):
    def test_monday_earnings_results_and_previews_have_distinct_date_windows(self):
        dates = [("results", "2026-11-06"), ("results", "2026-11-08"), ("results", "2026-11-09"),
                 ("results", "2026-11-16"), ("results", "2026-11-17"), ("preview", "2026-11-15"),
                 ("preview", "2026-11-16"), ("preview", "2026-11-19"), ("preview", "2026-11-20")]
        accepted, receipts = review([{**EARNINGS, "event_id": event, "event_date": timestamp}
                                     for event, timestamp in dates])
        self.assertEqual([(event, brief["event_date"]) for event, brief in accepted],
                         [dates[index] for index in (2, 3, 6, 7)])
        self.assertEqual([row["ordinal"] for row in receipts], list(range(1, 10)))
        self.assertEqual([row["reason"] for row in receipts if row["status"] == "rejected"],
                         ["event_out_of_window"] * 5)
        self.assertEqual(receipts[0]["detail"], "Expected 2026-11-09 through 2026-11-16 inclusive.")
        self.assertEqual(brief_date_ranges(MONDAY)["earnings_preview"],
                         {"earliest": "2026-11-16", "latest": "2026-11-19"})

    def test_source_and_decision_requirements_have_explicit_reasons(self):
        proposals = [
            {**EARNINGS, "decision_context": None},
            {**EARNINGS, "sources": []},
            {**EARNINGS, "sources": [INDEPENDENT]},
            {**EARNINGS, "sources": [PRIMARY]},
            {**EARNINGS, "sources": [PRIMARY, {**INDEPENDENT, "url": "https://investors.issuer.example.com/quarter"}]},
            {**EARNINGS, "sources": [PRIMARY, {**INDEPENDENT, "stance": None}]},
            {**EARNINGS, "sources": [PRIMARY, {**INDEPENDENT, "stance": None},
                                      {**INDEPENDENT, "url": "https://issuer.example.com/view"}]},
            {**EARNINGS, "sources": [PRIMARY, {**INDEPENDENT, "published_on": ""}]},
            {**EARNINGS, "event_date": "20261116"},
            None,
        ]
        accepted, receipts = review(proposals)
        self.assertEqual(accepted, [])
        self.assertEqual([row["reason"] for row in receipts], [
            "missing_decision_context", "missing_sources", "missing_primary_source", "missing_independent_source",
            "sources_not_distinct", "missing_independent_stance", "missing_independent_stance", "invalid_brief",
            "invalid_event_date", "invalid_proposal",
        ])
        self.assertEqual(receipts[7]["detail"], "source publication date must be nonempty text.")

    def test_rejected_receipt_preserves_bounded_evidence_and_only_safe_links(self):
        invalid = {**EARNINGS, "title": "Quarterly\nresults\x00", "summary": "D" * 1200,
                   "account_value": "unexpected input", "evidence": ["E" * 700] * 8,
                   "sources": [PRIMARY, {**INDEPENDENT, "url": "https://user:password@publisher.example.org/analysis"}]}
        accepted, receipts = review([invalid])
        self.assertEqual(accepted, [])
        receipt = json.loads(json.dumps(receipts))[0]
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["reason"], "invalid_brief")
        proposal = receipt["proposal"]
        self.assertEqual(proposal["title"], "Quarterly results")
        self.assertEqual(len(proposal["summary"]), 650)
        self.assertEqual(proposal["evidence"], ["E" * 280] * 4)
        self.assertNotIn("account_value", proposal)
        self.assertEqual(proposal["decision_context"], EARNINGS["decision_context"])
        self.assertEqual(proposal["sources"][0], PRIMARY)
        self.assertEqual(proposal["sources"][1], {k: v for k, v in INDEPENDENT.items() if k != "url"})

    def test_duplicates_keep_stable_brief_keys_and_separate_receipts(self):
        accepted, receipts = review([EARNINGS] * 13)
        key = "earnings:XYZ:2026-11-16:results"
        self.assertEqual([brief["key"] for _, brief in accepted], [key] * 12)
        self.assertEqual([row["key"] for row in receipts[:12]], [key] * 12)
        self.assertEqual([row["ordinal"] for row in receipts], list(range(1, 14)))
        self.assertEqual(receipts[-1]["reason"], "proposal_limit")

    def test_mixed_paper_research_accepts_same_day_corroborated_setup(self):
        thesis = {**EARNINGS, "kind": "thesis", "event_id": "setup"}
        news = {**EARNINGS, "kind": "news", "event_id": "board-expansion", "decision_context": None}
        moved = {**news, "ticker": "OTHER"}
        accepted, receipts = review([thesis, news, EARNINGS, {**thesis, "event_date": "2026-11-15"}, moved], kind=None)
        self.assertEqual([event for event, _ in accepted], ["setup", "board-expansion", "results"])
        self.assertEqual(accepted[0][1]["key"], "thesis:XYZ:2026-11-16:setup")
        self.assertEqual([row["reason"] for row in receipts[-2:]], ["event_out_of_window", "symbol_outside_scope"])
        self.assertEqual([row["reason"] for row in review([thesis, EARNINGS, news], kind="news")[1]],
                         ["wrong_kind", "wrong_kind", "accepted"])
        self.assertEqual(review([{**thesis, "event_id": "results"}], kind=None)[1][0]["reason"], "invalid_event_id")


if __name__ == "__main__":
    unittest.main()
