"""Checks that sample questions find the right policy section."""

import unittest

from app.retrieval import (
    find_general_rule,
    find_replacing_document,
    find_section,
    make_citation,
    search_policies,
)

# question, section that must be found
SAMPLE_QUESTIONS = [
    ("How many days do I have to return an item?", "[Refund Policy §1.1]"),
    ("What restocking fee applies after 14 days?", "[Refund Policy §2.1]"),
    ("Does an Enterprise customer pay the restocking fee?", "[Account Tier Rules §3.1]"),
    ("How long is the return window in the EU?", "[Regional Exceptions §1.1]"),
    ("My parcel arrived late, is shipping refunded?", "[Shipping and SLA §2.1]"),
    ("How long is the warranty?", "[Warranty §1.1]"),
    ("Can I cancel an order that is still in transit?", "[Cancellation Policy §1.1]"),
    ("When will the refund reach me?", "[Payments and Refund Processing §1.2]"),
    ("Why was my order sent to manual review?", "[Fraud Escalation §1.2]"),
    ("Can a manager override the policy?", "[Escalation and Rule Precedence §3.1]"),
]


def find_citations_for(question):
    """Return the citations of every section the search finds."""
    return [make_citation(hit.section) for hit in search_policies(question)]


class RetrievalTests(unittest.TestCase):
    def test_sample_questions(self):
        for question, expected_citation in SAMPLE_QUESTIONS:
            with self.subTest(question=question):
                self.assertIn(expected_citation, find_citations_for(question))

    def test_old_and_new_fee_rules_always_come_together(self):
        citations = find_citations_for("What is the restocking fee rate?")
        self.assertIn("[Refund Policy §2.2]", citations)
        self.assertIn("[Refund Policy Addendum §1.1]", citations)
        self.assertIn("[Refund Policy Addendum §1.2]", citations)

    def test_nonsense_finds_nothing(self):
        self.assertEqual(search_policies("xyzzy plugh"), [])

    def test_finding_any_part_of_the_addendum_brings_all_of_it(self):
        citations = find_citations_for("I bought it 20 days ago, what's my fee?")
        self.assertIn("[Refund Policy §2.2]", citations)
        self.assertIn("[Refund Policy Addendum §1.1]", citations)
        self.assertIn("[Refund Policy Addendum §1.2]", citations)

    def test_an_exception_brings_its_general_rule(self):
        citations = find_citations_for("Does an Enterprise customer pay the fee?")
        self.assertIn("[Account Tier Rules §3.1]", citations)
        self.assertIn("[Refund Policy §2.1]", citations)
        citations = find_citations_for("How long is the return window in the EU?")
        self.assertIn("[Refund Policy §1.1]", citations)

    def test_replaced_rule_is_marked(self):
        old_rule = find_section("Refund Policy", "2.2")
        other_rule = find_section("Refund Policy", "2.1")
        self.assertIn("Refund Policy Addendum", find_replacing_document(old_rule))
        self.assertIsNone(find_replacing_document(other_rule))

    def test_exception_names_its_general_rule(self):
        exception = find_section("Account Tier Rules", "3.1")
        self.assertEqual(find_general_rule(exception), "[Refund Policy §2.1]")
        self.assertIsNone(find_general_rule(find_section("Refund Policy", "2.1")))

    def test_find_section(self):
        self.assertIn("15%", find_section("Refund Policy", "2.2").text)
        self.assertIsNone(find_section("Refund Policy", "9.9"))


if __name__ == "__main__":
    unittest.main()
