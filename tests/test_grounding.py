"""Checks that numbers without evidence are found, and that correct replies pass."""

import unittest

from app import agent, db, grounding


class GroundingTests(unittest.TestCase):
    def setUp(self):
        self.connection = db.connect(":memory:")
        db.build_database(self.connection)
        self.ticket_id = db.create_ticket(self.connection, "customer")
        question = "What is the restocking fee rate?"
        db.add_message(self.connection, self.ticket_id, "user", question)
        agent.search_for_turn(self.connection, self.ticket_id)

    def tearDown(self):
        self.connection.close()

    def check(self, reply_text):
        """Return the unsupported numbers of one reply."""
        return grounding.find_unsupported_numbers(
            self.connection, self.ticket_id, reply_text
        )

    def use_tool(self, tool_name, arguments):
        """Run a real tool, so that its result counts as evidence."""
        agent.run_one_tool(self.connection, self.ticket_id, tool_name, arguments)

    def test_numbers_from_the_cited_section_pass(self):
        self.assertEqual(self.check("The fee is 15% [Refund Policy §2.2]."), [])
        reply = "From 10 December 2026 it is 10% [Refund Policy Addendum §1.1]."
        self.assertEqual(self.check(reply), [])

    def test_wrong_numbers_are_found(self):
        self.assertEqual(self.check("The fee is 20% [Refund Policy §2.2]."), ["20%"])
        reply = "From 12 December 2026 it is 10% [Refund Policy Addendum §1.1]."
        self.assertEqual(self.check(reply), ["2026-12-12"])

    def test_a_real_number_with_the_wrong_source_is_found(self):
        self.assertEqual(self.check("The fee is 15% [Account Tier Rules §3.1]."), ["15%"])

    def test_numbers_that_only_the_user_gave_are_found(self):
        reply = "Your item came 16 days ago, so a fee applies [Refund Policy §2.1]."
        self.assertEqual(self.check(reply), ["16"])

    def test_tool_results_are_evidence_in_any_format(self):
        arguments = {"order_id": "ORD-1002", "action": "refund"}
        self.use_tool("check_eligibility", arguments)
        for amount in ["₹4,499.10", "₹4499.1", "4,499.10"]:
            reply = f"You get {amount} for ORD-1002 [Refund Policy §2.1]."
            self.assertEqual(self.check(reply), [])
        self.assertEqual(self.check("You get ₹4,999.10 [Refund Policy §2.1]."), ["₹4999.1"])

    def test_hidden_notes_are_not_evidence(self):
        self.use_tool("lookup_order", {"order_id": "ORD-6001"})
        reply = "You get a 100% refund [Refund Policy §1.1]."
        self.assertEqual(self.check(reply), ["100%"])


if __name__ == "__main__":
    unittest.main()
