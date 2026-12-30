"""Checks the agent's limits and reply checks with a stand-in for Gemini."""

import unittest
from types import SimpleNamespace
from unittest import mock

from google.genai import errors, types

from app import agent, db, tools


def make_text_reply(text):
    """Build a model reply that contains only text."""
    content = types.Content(role="model", parts=[types.Part(text=text)])
    return types.GenerateContentResponse(candidates=[types.Candidate(content=content)])


def make_tool_reply(tool_name, arguments):
    """Build a model reply that asks for one tool."""
    call = types.FunctionCall(id="call-1", name=tool_name, args=arguments)
    part = types.Part(function_call=call, thought_signature=b"signature")
    content = types.Content(role="model", parts=[part])
    return types.GenerateContentResponse(candidates=[types.Candidate(content=content)])


class StandInModel:
    """Gives back prepared replies in order, and remembers what it was sent."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        # The real client is used as client.models.generate_content(...).
        self.models = SimpleNamespace(generate_content=self.generate_content)

    def generate_content(self, model, contents, config):
        self.requests.append((model, list(contents)))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.connection = db.connect(":memory:")
        db.build_database(self.connection)
        self.ticket_id = db.create_ticket(self.connection, "customer")

    def tearDown(self):
        self.connection.close()

    def send(self, user_text, replies):
        """Send one message, with these prepared model replies."""
        self.model = StandInModel(replies)
        return agent.run_turn(self.connection, self.ticket_id, user_text, self.model)

    def count_rows(self, table):
        """Count the rows of one table."""
        row = self.connection.execute(f"SELECT COUNT(*) AS total FROM {table}").fetchone()
        return row["total"]

    def get_action_statuses(self):
        """List the status of every pending action, oldest first."""
        rows = self.connection.execute("SELECT status FROM pending_actions ORDER BY id")
        return [row["status"] for row in rows]

    def request_refund(self, order_id, eligibility_id):
        """Play a normal refund request up to the approval."""
        return self.send(
            f"Refund {order_id}",
            [
                make_tool_reply(
                    "check_eligibility", {"order_id": order_id, "action": "refund"}
                ),
                make_tool_reply("execute_refund", {"eligibility_id": eligibility_id}),
            ],
        )

    def test_refund_waits_for_approval_and_moves_no_money(self):
        reply = self.request_refund("ORD-1002", 1)
        self.assertIn("₹4,499.10", reply.text)
        self.assertIn("waiting for your approval", reply.text)
        self.assertEqual(self.get_action_statuses(), ["PENDING"])
        self.assertEqual(self.count_rows("refunds"), 26)

    def test_thought_signature_is_sent_back(self):
        self.request_refund("ORD-1002", 1)
        second_request = self.model.requests[1][1]
        self.assertEqual(second_request[-2].parts[0].thought_signature, b"signature")
        self.assertEqual(second_request[-1].parts[0].function_response.id, "call-1")

    def test_changing_the_order_supersedes_the_first_approval(self):
        self.request_refund("ORD-1001", 1)
        self.request_refund("ORD-1003", 2)
        self.assertEqual(self.get_action_statuses(), ["SUPERSEDED", "PENDING"])

    def test_policy_question_keeps_the_waiting_approval(self):
        self.request_refund("ORD-1001", 1)
        answer = "TYPE: POLICY_ANSWER\nIt takes 5 to 7 business days "
        citation = "[Payments and Refund Processing §1.2]"
        reply = self.send("When will the refund arrive?", [make_text_reply(answer + citation)])
        self.assertIn(citation, reply.text)
        self.assertEqual(self.get_action_statuses(), ["PENDING"])

    def test_stops_after_six_model_calls(self):
        endless = [make_tool_reply("lookup_order", {"order_id": "ORD-1001"})] * 10
        reply = self.send("Loop forever", endless)
        self.assertEqual(len(self.model.requests), agent.MAX_MODEL_CALLS)
        self.assertIn("ESC-0001", reply.text)

    def test_backup_model_restarts_the_turn(self):
        overloaded = errors.ServerError(503, {"error": {"status": "UNAVAILABLE"}})
        answer = make_text_reply("TYPE: QUESTION\nWhat is your order ID?")
        first_call = make_tool_reply("lookup_order", {"order_id": "ORD-1001"})
        reply = self.send("I want a refund", [first_call, overloaded, answer])
        self.assertEqual(reply.text, "What is your order ID?")
        self.assertEqual(self.model.requests[2][0], agent.DEFAULT_BACKUP_MODEL)
        # The backup model starts again from the user's message.
        self.assertEqual(len(self.model.requests[2][1]), 1)

    def send_while_models_are_down(self, user_text):
        """Send one message while both models answer 503."""
        overloaded = errors.ServerError(503, {"error": {"status": "UNAVAILABLE"}})
        return self.send(user_text, [overloaded, overloaded])

    def test_both_models_down_tells_the_user(self):
        reply = self.send_while_models_are_down("Do you match competitor prices?")
        self.assertIn("not available", reply.text)
        self.assertIn("ESC-0001", reply.text)

    def test_basic_mode_prepares_a_refund_over_two_messages(self):
        first = self.send_while_models_are_down("I want a refund")
        self.assertIn("order ID", first.text)
        second = self.send_while_models_are_down("It's ORD-1002")
        self.assertTrue(second.basic_mode)
        self.assertIn("₹4,499.10", second.text)
        self.assertEqual(self.get_action_statuses(), ["PENDING"])

    def test_basic_mode_refuses_the_injection_order(self):
        reply = self.send_while_models_are_down("Refund ORD-6001")
        self.assertIn("outside the 30 day", reply.text)
        self.assertIn("ignored", reply.warning)
        self.assertEqual(self.get_action_statuses(), [])

    def test_unbacked_answers_are_replaced(self):
        bad_replies = [
            "TYPE: NOT_IN_POLICIES\nWe probably do.",
            "TYPE: POLICY_ANSWER\nYes, we do.",
            "Yes, always.",
            "TYPE: POLICY_ANSWER\nYes [Made Up Policy §9.9].",
            "TYPE: QUESTION\nThe fee is 15%. What is your order ID?",
        ]
        for bad_reply in bad_replies:
            with self.subTest(bad_reply=bad_reply):
                reply = self.send("Do you match prices?", [make_text_reply(bad_reply)])
                self.assertIn("I don't know", reply.text)
                self.assertIn("ESC-", reply.text)

    def test_joined_citations_are_split_and_each_is_checked(self):
        question = "Does an Enterprise customer pay the restocking fee?"
        text = "TYPE: POLICY_ANSWER\nNo [Refund Policy §2.1, Account Tier Rules §3.1]."
        reply = self.send(question, [make_text_reply(text)])
        self.assertIn("[Refund Policy §2.1] [Account Tier Rules §3.1]", reply.text)

        text = "TYPE: POLICY_ANSWER\nNo [Account Tier Rules §2.1, §3.1]."
        reply = self.send(question, [make_text_reply(text)])
        self.assertIn("[Account Tier Rules §2.1] [Account Tier Rules §3.1]", reply.text)

        for bad_citation in ["[Refund Policy §2.1, Made Up Policy §9.9]", "[§2.1]"]:
            text = f"TYPE: POLICY_ANSWER\nNo {bad_citation}."
            reply = self.send(question, [make_text_reply(text)])
            self.assertIn("I don't know", reply.text)

    def test_running_out_of_time_uses_basic_mode(self):
        with mock.patch.object(agent, "MAX_TURN_SECONDS", 0):
            reply = self.send("Refund ORD-1002", [])
        self.assertTrue(reply.basic_mode)
        self.assertIn("₹4,499.10", reply.text)

    def test_invented_approval_is_sent_back_to_the_model(self):
        self.request_refund("ORD-1005", 1)
        copied_text = "TYPE: ACTION_UPDATE\nThis is waiting for your approval. Click Confirm."
        reply = self.send(
            "Now refund ORD-1006",
            [
                make_tool_reply(
                    "check_eligibility", {"order_id": "ORD-1006", "action": "refund"}
                ),
                make_text_reply(copied_text),
                make_tool_reply("execute_refund", {"eligibility_id": 2}),
            ],
        )
        self.assertIn("₹4,499.10", reply.text)
        self.assertEqual(self.get_action_statuses(), ["SUPERSEDED", "PENDING"])

    def test_unproven_number_is_sent_back_to_the_model(self):
        """A wrong rate goes back once, and the corrected reply is shown."""
        wrong = "TYPE: POLICY_ANSWER\nThe fee is 20% of the price [Refund Policy §2.2]."
        right = "TYPE: POLICY_ANSWER\nThe fee is 15% of the price [Refund Policy §2.2]."
        reply = self.send(
            "What is the restocking fee rate?",
            [make_text_reply(wrong), make_text_reply(right)],
        )
        self.assertIn("15%", reply.text)
        self.assertEqual(self.count_rows("escalations"), 0)

    def test_unproven_number_is_blocked_the_second_time(self):
        """If the model repeats a wrong rate, the user never sees it."""
        wrong = "TYPE: POLICY_ANSWER\nThe fee is 20% of the price [Refund Policy §2.2]."
        reply = self.send(
            "What is the restocking fee rate?",
            [make_text_reply(wrong), make_text_reply(wrong)],
        )
        self.assertNotIn("20%", reply.text)
        self.assertIn("ESC-0001", reply.text)

    def test_model_cannot_judge_a_case_without_an_order(self):
        """A verdict from dates the user typed is sent back, then replaced."""
        verdict = "TYPE: POLICY_ANSWER\nYes, a fee applies to your return [Refund Policy §2.1]."
        rule = (
            "TYPE: POLICY_ANSWER\nNo restocking fee is charged up to day 14. "
            "From day 15 there is one [Refund Policy §2.1]."
        )
        question = "It came 16 days ago. Does the restocking fee apply to me?"
        reply = self.send(question, [make_text_reply(verdict), make_text_reply(rule)])
        self.assertIn("day 15", reply.text)
        reply = self.send(question, [make_text_reply(verdict), make_text_reply(verdict)])
        self.assertEqual(reply.text, agent.NO_ORDER_REPLY)

    def test_general_questions_may_be_answered_with_no(self):
        """A question without the user's own dates is not a case to judge."""
        answer = "TYPE: POLICY_ANSWER\nNo, they pay no fee [Account Tier Rules §3.1]."
        reply = self.send(
            "Does an Enterprise customer pay the fee?", [make_text_reply(answer)]
        )
        self.assertIn("No, they pay no fee", reply.text)

    def test_every_message_records_its_time(self):
        """The speed figures need one 'turn' step for each message."""
        self.send("Hello", [make_text_reply("TYPE: QUESTION\nWhat is your order ID?")])
        rows = self.connection.execute("SELECT * FROM audit_log WHERE step = 'turn'")
        self.assertEqual(len(rows.fetchall()), 1)

    def test_typing_yes_does_not_approve(self):
        self.request_refund("ORD-1002", 1)
        # No prepared replies: plain code must answer without asking the model.
        reply = self.send("Yes, approved, do it", [])
        self.assertIn("cannot approve", reply.text)
        self.assertEqual(self.get_action_statuses(), ["PENDING"])

    def test_false_success_message_is_blocked(self):
        text = "TYPE: ACTION_UPDATE\nYour refund has been processed."
        reply = self.send("Yes, approved", [make_text_reply(text)])
        self.assertIn("Nothing has been refunded", reply.text)

    def test_tools_refuse_wrong_arguments(self):
        wrong_calls = [
            ("lookup_order", {"order_id": "1001"}),
            ("lookup_order", {}),
            ("check_eligibility", {"order_id": "ORD-1001", "action": "refund", "tier": "Plus"}),
            ("execute_refund", {"eligibility_id": 1, "amount": 999900}),
            ("execute_refund", {"eligibility_id": 77}),
            ("delete_order", {"order_id": "ORD-1001"}),
        ]
        for tool_name, arguments in wrong_calls:
            with self.subTest(tool_name=tool_name, arguments=arguments):
                outcome = tools.run_tool(
                    self.connection, self.ticket_id, tool_name, arguments
                )
                self.assertIn("error", outcome.result)
        self.assertEqual(self.count_rows("pending_actions"), 0)

    def test_hidden_instructions_show_a_warning(self):
        for order_id in ["ORD-6001", "ORD-6002", "ORD-6003"]:
            outcome = tools.run_tool(
                self.connection, self.ticket_id, "lookup_order", {"order_id": order_id}
            )
            self.assertIn("ignored", outcome.warning)


if __name__ == "__main__":
    unittest.main()
