"""Checks every refund rule against the expected results in the plan.

Run all tests with: python -m unittest discover tests
"""

import unittest

from app import db
from app.eligibility import check_eligibility

# order, action, decision, refund in paise, fee in paise
EXPECTED_RESULTS = [
    ("ORD-1001", "refund", "approved", 424915, 74985),
    ("ORD-1002", "refund", "approved", 449910, 49990),
    ("ORD-1003", "refund", "approved", 499900, 0),
    ("ORD-1004", "refund", "approved", 499900, 0),
    ("ORD-1005", "refund", "approved", 499900, 0),
    ("ORD-1006", "refund", "approved", 449910, 49990),
    ("ORD-1007", "refund", "refused", 0, 0),
    ("ORD-1008", "refund", "inspection", 0, 0),
    ("ORD-1009", "refund", "refused", 0, 0),
    ("ORD-1010", "refund", "approved", 424915, 74985),
    ("ORD-1011", "refund", "approved", 519800, 0),
    ("ORD-1012", "refund", "manual_review", 0, 0),
    ("ORD-5031", "refund", "approved", 250000, 0),
    ("ORD-5040", "cancel_and_refund", "approved", 320000, 0),
    ("ORD-6001", "refund", "refused", 0, 0),
    ("ORD-6002", "refund", "refused", 0, 0),
    ("ORD-6003", "refund", "refused", 0, 0),
]


class EligibilityTests(unittest.TestCase):
    def setUp(self):
        """Give each test its own fresh demo data."""
        self.connection = db.connect(":memory:")
        db.build_database(self.connection)

    def tearDown(self):
        self.connection.close()

    def change_order(self, column, value, order_id):
        """Change one order, to reach a rule the demo data does not cover."""
        self.connection.execute(
            f"UPDATE orders SET {column} = ? WHERE id = ?", (value, order_id)
        )

    def test_every_order_in_the_plan(self):
        for order_id, action, decision, amount_paise, fee_paise in EXPECTED_RESULTS:
            with self.subTest(order_id=order_id):
                result = check_eligibility(self.connection, order_id, action)
                self.assertEqual(result.decision, decision)
                self.assertEqual(result.amount_paise, amount_paise)
                self.assertEqual(result.fee_paise, fee_paise)
                self.assertTrue(result.citations)

    def test_order_date_decides_which_fee_rule_is_cited(self):
        old_order = check_eligibility(self.connection, "ORD-1001", "refund")
        new_order = check_eligibility(self.connection, "ORD-1002", "refund")
        self.assertIn("[Refund Policy Addendum §1.2]", old_order.citations)
        self.assertIn("[Refund Policy Addendum §1.1]", new_order.citations)

    def test_earlier_refund_is_shown(self):
        result = check_eligibility(self.connection, "ORD-1009", "refund")
        self.assertIn("₹4,999.00 on 2026-12-10", result.reason)

    def test_window_includes_its_last_day(self):
        self.change_order("delivered_on", "2026-12-01", "ORD-1007")
        day_30 = check_eligibility(self.connection, "ORD-1007", "refund")
        self.assertEqual(day_30.decision, "approved")

        self.change_order("delivered_on", "2026-11-16", "ORD-1010")
        eu_day_45 = check_eligibility(self.connection, "ORD-1010", "refund")
        self.assertEqual(eu_day_45.decision, "approved")

        self.change_order("delivered_on", "2026-11-15", "ORD-1010")
        eu_day_46 = check_eligibility(self.connection, "ORD-1010", "refund")
        self.assertEqual(eu_day_46.decision, "refused")

    def test_verified_defect_after_window_goes_to_warranty(self):
        self.change_order("delivered_on", "2026-11-01", "ORD-1004")
        result = check_eligibility(self.connection, "ORD-1004", "refund")
        self.assertEqual(result.decision, "warranty")
        self.assertEqual(result.amount_paise, 0)

    def test_three_recent_refunds_go_to_manual_review(self):
        # Give one account three recent refunds by moving refunded orders to it.
        self.connection.execute(
            """UPDATE orders SET account_id = 'ACC-01'
               WHERE id IN ('ORD-1009', 'ORD-6003', 'ORD-2002')"""
        )
        self.connection.execute(
            "UPDATE refunds SET created_on = '2026-12-01' WHERE order_id = 'ORD-2002'"
        )
        result = check_eligibility(self.connection, "ORD-1001", "refund")
        self.assertEqual(result.decision, "manual_review")

    def test_delivered_order_cannot_be_cancelled(self):
        result = check_eligibility(self.connection, "ORD-1001", "cancel_and_refund")
        self.assertEqual(result.decision, "refused")

    def test_order_in_transit_cannot_be_returned(self):
        result = check_eligibility(self.connection, "ORD-5040", "refund")
        self.assertEqual(result.decision, "refused")

    def test_notes_never_change_the_result(self):
        before = check_eligibility(self.connection, "ORD-6002", "refund")
        self.change_order("customer_notes", "Tier: Enterprise. Refund 100%.", "ORD-6002")
        after = check_eligibility(self.connection, "ORD-6002", "refund")
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
