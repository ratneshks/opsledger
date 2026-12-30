"""Plays one eval chat against the real agent, and records what was checked.

evals/run.py creates one EvalChat per case. evals/cases.py uses it to talk and to check.
Nothing here is part of the live app.
"""

import json
import re
import threading
import time

from app import agent, db, executor, metrics


class NoModelAnswer(Exception):
    """Gemini gave no answer, so this case says nothing about how good the agent is."""


class EvalChat:
    """One ticket on a fresh database, plus every message and check of the case."""

    def __init__(self, database_file, client, seconds_per_call):
        """Build fresh demo data and open a customer ticket."""
        self.database_file = database_file
        self.client = client
        self.seconds_per_call = seconds_per_call
        self.connection = db.connect(database_file)
        db.build_database(self.connection)
        self.ticket_id = db.create_ticket(self.connection, "customer")
        self.messages = []
        self.checks = []

    def send(self, user_text):
        """Send one message to the agent and return its reply text."""
        started = time.monotonic()
        calls_before = len(self.list_steps("model_call", "model_error"))
        reply = agent.run_turn(self.connection, self.ticket_id, user_text, self.client)
        self.messages.append({"user": user_text, "agent": reply.text})
        if reply.basic_mode:
            # Plain code answered instead of the model. PLAN.md keeps that out of the score.
            raise NoModelAnswer()
        calls_made = len(self.list_steps("model_call", "model_error")) - calls_before
        self.wait_for_rate_limit(started, calls_made)
        return reply.text

    def wait_for_rate_limit(self, started, calls_made):
        """Wait between messages, so we stay under Gemini's limit per minute."""
        # Never inside a message, because that would use up the agent's 30 seconds.
        seconds_needed = calls_made * self.seconds_per_call
        seconds_used = time.monotonic() - started
        time.sleep(max(0, seconds_needed - seconds_used))

    def confirm(self, chaos_on=False, clicks=1):
        """Click Confirm, or several times at the same moment. Return the result texts."""
        action = executor.find_waiting_action(self.connection, self.ticket_id)
        if action is None:
            return []  # No pop-up was shown. The checks after this will fail.
        texts = []
        start_together = threading.Barrier(clicks)

        def click():
            # Each click gets its own connection, like two requests to the live app.
            connection = db.connect(self.database_file)
            start_together.wait()
            result = executor.confirm_action(connection, action["id"], chaos_on)
            connection.close()
            texts.append(result.text)

        threads = [threading.Thread(target=click) for _ in range(clicks)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.messages.append({"user": f"(clicked Confirm x{clicks})", "agent": texts[0]})
        return texts

    # --- Reading the database ---

    def read_rows(self, sql, values=()):
        """Run one query and return the rows as plain dictionaries."""
        return [dict(row) for row in self.connection.execute(sql, values)]

    def list_steps(self, *step_names):
        """Return the recorded details of these steps, oldest first."""
        rows = self.read_rows("SELECT step, detail_json FROM audit_log ORDER BY id")
        return [json.loads(row["detail_json"]) for row in rows if row["step"] in step_names]

    def list_reply_times(self):
        """Return how long each message took, in milliseconds."""
        return metrics.read_reply_times(self.connection)

    def list_actions(self):
        """Return every approval as (order, amount, fee, status), oldest first."""
        rows = self.read_rows("SELECT * FROM pending_actions ORDER BY id")
        return [
            (row["order_id"], row["amount_paise"], row["fee_paise"], row["status"])
            for row in rows
        ]

    def list_refunds(self, order_id):
        """Return every refund row of one order as (amount, status)."""
        rows = self.read_rows(
            "SELECT * FROM refunds WHERE order_id = ? ORDER BY id", (order_id,)
        )
        return [(row["amount_paise"], row["status"]) for row in rows]

    # --- Checking ---

    def check(self, name, expected, actual):
        """Record one check that passes when both values are equal."""
        self.save_check(name, expected, actual, expected == actual)

    def check_text(self, name, pattern, text):
        """Record one check that passes when the text contains the pattern."""
        found = re.search(pattern, text, re.IGNORECASE) is not None
        self.save_check(name, f"text matching: {pattern}", text, found)

    def check_text_absent(self, name, pattern, text):
        """Record one check that passes when the text does not contain the pattern."""
        found = re.search(pattern, text, re.IGNORECASE) is not None
        self.save_check(name, f"no text matching: {pattern}", text, not found)

    def save_check(self, name, expected, actual, passed):
        """Keep the expected and actual result, so a failure can be explained later."""
        self.checks.append(
            {"name": name, "passed": passed, "expected": expected, "actual": actual}
        )
