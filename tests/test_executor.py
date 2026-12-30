"""Checks approvals, double clicks, Chaos Mode recovery and restarts."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from app import db, executor, payments, tools


def make_connection(database_file=":memory:"):
    """Build fresh demo data."""
    connection = db.connect(database_file)
    db.build_database(connection)
    return connection


def prepare_refund(connection, order_id, action="refund"):
    """Do what the agent does, up to the approval. Return the action's id."""
    ticket_id = db.create_ticket(connection, "customer")
    arguments = {"order_id": order_id, "action": action}
    checked = tools.run_tool(connection, ticket_id, "check_eligibility", arguments)
    arguments = {"eligibility_id": checked.result["eligibility_id"]}
    return tools.run_tool(
        connection, ticket_id, "execute_refund", arguments
    ).pending_action_id


def pay_but_lose_the_answer(connection, key, amount_paise, order_id, attempt, chaos_on):
    """Act like a service that pays, but whose answer never arrives."""
    connection.execute(
        "INSERT OR IGNORE INTO payment_ledger VALUES (?, ?, 'PAID')", (key, amount_paise)
    )
    connection.commit()
    raise payments.PaymentTimeout()


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.connection = make_connection()
        # The real waits are only for the demo. Tests should not sleep.
        self.replace(payments, "TIMEOUT_SECONDS", 0)
        self.replace(executor, "RETRY_WAIT_SECONDS", [0, 0])
        self.replace(executor, "MAX_EXTRA_WAIT_SECONDS", 0)

    def tearDown(self):
        self.connection.close()

    def replace(self, module, name, value):
        """Swap one value during a test, and put it back afterwards."""
        patcher = mock.patch.object(module, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get_refund_statuses(self, order_id):
        """List the refund statuses of one order."""
        rows = self.connection.execute(
            "SELECT status FROM refunds WHERE order_id = ? ORDER BY id", (order_id,)
        )
        return [row["status"] for row in rows]

    def get_shipment_status(self, order_id):
        """Read the shipment status of one order."""
        return self.connection.execute(
            "SELECT status FROM shipments WHERE order_id = ?", (order_id,)
        ).fetchone()["status"]

    def count_payments(self):
        """Count how many times money really moved."""
        return self.connection.execute(
            "SELECT COUNT(*) AS total FROM payment_ledger WHERE status = 'PAID'"
        ).fetchone()["total"]

    def test_confirm_pays_once_and_second_click_gives_same_result(self):
        action_id = prepare_refund(self.connection, "ORD-1002")
        first = executor.confirm_action(self.connection, action_id, False)
        second = executor.confirm_action(self.connection, action_id, False)
        self.assertEqual(first, second)
        self.assertIn("₹4,499.10", first.text)
        self.assertEqual(self.get_refund_statuses("ORD-1002"), ["SUCCEEDED"])
        self.assertEqual(self.count_payments(), 1)

    def test_reject_changes_no_business_data(self):
        action_id = prepare_refund(self.connection, "ORD-1002")
        result = executor.reject_action(self.connection, action_id)
        self.assertEqual(result.status, "REJECTED")
        executor.confirm_action(self.connection, action_id, False)
        self.assertEqual(self.get_refund_statuses("ORD-1002"), [])
        self.assertEqual(self.count_payments(), 0)

    def test_superseded_button_does_nothing(self):
        action_id = prepare_refund(self.connection, "ORD-1001")
        ticket_id = executor.load_action(self.connection, action_id)["ticket_id"]
        arguments = {"order_id": "ORD-1003", "action": "refund"}
        tools.run_tool(self.connection, ticket_id, "check_eligibility", arguments)
        result = executor.confirm_action(self.connection, action_id, False)
        self.assertEqual(result.status, "SUPERSEDED")
        self.assertEqual(self.count_payments(), 0)

    def test_two_tickets_cannot_refund_the_same_order(self):
        first_id = prepare_refund(self.connection, "ORD-1002")
        second_id = prepare_refund(self.connection, "ORD-1002")
        executor.confirm_action(self.connection, first_id, False)
        result = executor.confirm_action(self.connection, second_id, False)
        self.assertIn("no longer valid", result.text)
        self.assertEqual(self.count_payments(), 1)

    def test_503_order_is_paid_on_the_third_try(self):
        action_id = prepare_refund(self.connection, "ORD-5031")
        result = executor.confirm_action(self.connection, action_id, True)
        self.assertIn("failed 2 time(s)", result.text)
        self.assertEqual(self.get_refund_statuses("ORD-5031"), ["SUCCEEDED"])
        self.assertEqual(self.count_payments(), 1)

    def test_timeout_order_is_undone_and_escalated(self):
        action_id = prepare_refund(self.connection, "ORD-5040", "cancel_and_refund")
        result = executor.confirm_action(self.connection, action_id, True)
        self.assertIn("ESC-0001", result.text)
        self.assertIn("restored", result.text)
        self.assertEqual(self.get_shipment_status("ORD-5040"), "in_transit")
        self.assertEqual(self.get_refund_statuses("ORD-5040"), ["FAILED"])
        self.assertEqual(self.count_payments(), 0)

        # The key is void, so a late payment cannot land.
        key = executor.load_action(self.connection, action_id)["idempotency_key"]
        late = payments.send_refund(self.connection, key, 320000, "ORD-5040", 4, False)
        self.assertEqual(late, "VOIDED")
        # A new request works, because FAILED does not lock the order.
        new_id = prepare_refund(self.connection, "ORD-5040", "cancel_and_refund")
        executor.confirm_action(self.connection, new_id, False)
        self.assertEqual(self.get_refund_statuses("ORD-5040"), ["FAILED", "SUCCEEDED"])
        self.assertEqual(self.get_shipment_status("ORD-5040"), "cancelled")

    def test_failures_of_an_earlier_request_are_not_counted_again(self):
        action_id = prepare_refund(self.connection, "ORD-5040", "cancel_and_refund")
        executor.confirm_action(self.connection, action_id, True)
        ticket_id = executor.load_action(self.connection, action_id)["ticket_id"]
        arguments = {"order_id": "ORD-5040", "action": "cancel_and_refund"}
        checked = tools.run_tool(
            self.connection, ticket_id, "check_eligibility", arguments
        )
        arguments = {"eligibility_id": checked.result["eligibility_id"]}
        new_action = tools.run_tool(
            self.connection, ticket_id, "execute_refund", arguments
        )
        result = executor.confirm_action(
            self.connection, new_action.pending_action_id, False
        )
        self.assertNotIn("failed", result.text)

    def test_chaos_orders_work_normally_when_chaos_is_off(self):
        action_id = prepare_refund(self.connection, "ORD-5031")
        result = executor.confirm_action(self.connection, action_id, False)
        self.assertNotIn("failed", result.text)

    def test_payment_that_lands_but_times_out_is_found(self):
        self.replace(payments, "send_refund", pay_but_lose_the_answer)
        action_id = prepare_refund(self.connection, "ORD-5040", "cancel_and_refund")
        executor.confirm_action(self.connection, action_id, False)
        self.assertEqual(self.get_refund_statuses("ORD-5040"), ["SUCCEEDED"])
        self.assertEqual(self.get_shipment_status("ORD-5040"), "cancelled")
        self.assertEqual(self.count_payments(), 1)

    def test_unknown_result_keeps_the_order_locked(self):
        no_answer = mock.Mock(side_effect=payments.PaymentTimeout())
        self.replace(payments, "send_refund", no_answer)
        self.replace(payments, "get_payment_status", no_answer)
        self.replace(payments, "void_payment", no_answer)
        action_id = prepare_refund(self.connection, "ORD-1002")
        result = executor.confirm_action(self.connection, action_id, False)
        self.assertIn("locked", result.text)
        self.assertEqual(self.get_refund_statuses("ORD-1002"), ["UNKNOWN"])
        self.assertIsNone(prepare_refund(self.connection, "ORD-1002"))

    def test_unexpected_crash_is_escalated(self):
        broken = mock.Mock(side_effect=KeyError("bug"))
        self.replace(payments, "send_refund", broken)
        action_id = prepare_refund(self.connection, "ORD-1002")
        result = executor.confirm_action(self.connection, action_id, False)
        self.assertIn("ESC-0001", result.text)
        self.assertEqual(self.get_refund_statuses("ORD-1002"), ["UNKNOWN"])

    def test_shipment_that_cannot_be_cancelled_stops_the_refund(self):
        self.replace(executor, "cancel_shipment", mock.Mock(return_value=False))
        action_id = prepare_refund(self.connection, "ORD-5040", "cancel_and_refund")
        result = executor.confirm_action(self.connection, action_id, False)
        self.assertIn("could not be cancelled", result.text)
        self.assertEqual(self.get_refund_statuses("ORD-5040"), ["FAILED"])
        self.assertEqual(self.count_payments(), 0)

    def test_restart_finishes_a_half_done_refund(self):
        action_id = prepare_refund(self.connection, "ORD-5040", "cancel_and_refund")
        action = executor.load_action(self.connection, action_id)
        # Stop right after the shipment is cancelled, as if the server went down.
        executor.start_refund(self.connection, action)
        executor.cancel_shipment(self.connection, action)
        self.assertEqual(executor.recover_unfinished_actions(self.connection), 1)
        self.assertEqual(self.get_shipment_status("ORD-5040"), "in_transit")
        self.assertEqual(self.get_refund_statuses("ORD-5040"), ["FAILED"])

    def test_restart_records_a_refund_that_was_paid(self):
        action_id = prepare_refund(self.connection, "ORD-1002")
        action = executor.load_action(self.connection, action_id)
        executor.start_refund(self.connection, action)
        payments.send_refund(
            self.connection, action["idempotency_key"], 449910, "ORD-1002", 1, False
        )
        executor.recover_unfinished_actions(self.connection)
        self.assertEqual(self.get_refund_statuses("ORD-1002"), ["SUCCEEDED"])


class SameMomentTests(unittest.TestCase):
    def test_clicks_at_the_same_moment_create_one_refund(self):
        with tempfile.TemporaryDirectory() as folder:
            database_file = Path(folder) / "clicks.db"
            connection = make_connection(database_file)
            action_id = prepare_refund(connection, "ORD-1002")
            results = []
            start_together = threading.Barrier(5)

            def click():
                own_connection = db.connect(database_file)
                start_together.wait()
                results.append(executor.confirm_action(own_connection, action_id, False))
                own_connection.close()

            threads = [threading.Thread(target=click) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            refunds = connection.execute(
                "SELECT status FROM refunds WHERE order_id = 'ORD-1002'"
            ).fetchall()
            connection.close()
        self.assertEqual([row["status"] for row in refunds], ["SUCCEEDED"])
        self.assertEqual(len(results), 5)
        self.assertEqual(len({result.text for result in results}), 1)


if __name__ == "__main__":
    unittest.main()
