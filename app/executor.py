"""Approvals and refunds: prepare, confirm, retry, undo and recover.

app/tools.py calls create_pending_action() when the agent wants a refund.
app/main.py calls confirm_action() and reject_action() when a person clicks a button.
The model can never reach confirm_action().
"""

import json
import random
import sqlite3
import time
import uuid

from pydantic import BaseModel

from app import db, payments
from app.eligibility import check_eligibility, format_rupees, get_today

MAX_PAYMENT_ATTEMPTS = 3
RETRY_WAIT_SECONDS = [0.5, 1]
MAX_EXTRA_WAIT_SECONDS = 0.2  # Random, so many retries do not all arrive together.
SECOND_CLICK_WAIT_SECONDS = 20
SECOND_CLICK_CHECK_SECONDS = 0.2

# The payment service's answers, in words for the user.
PAYMENT_STATUS_TEXT = {
    "PAID": "the money was sent",
    "VOIDED": "this payment is blocked for good",
    "NOT_FOUND": "no money was sent",
}


class PendingActionView(BaseModel):
    """Everything the approval pop-up shows."""

    id: int
    order_id: str
    action: str
    amount_text: str
    fee_text: str
    citations: list[str]
    changes: list[str]


class ActionResult(BaseModel):
    """What happened after a click."""

    status: str
    text: str
    ticket_status: str


# --- Before the click ---


def create_pending_action(connection, ticket_id, eligibility):
    """Save a refund that waits for a click, with its amount and key frozen."""
    waiting = find_waiting_action(connection, ticket_id)
    if waiting:
        same_order = waiting["order_id"] == eligibility["order_id"]
        if same_order and waiting["action"] == eligibility["action"]:
            return waiting["id"]
        supersede_waiting_action(connection, ticket_id)

    cursor = connection.execute(
        """INSERT INTO pending_actions (ticket_id, order_id, action, eligibility_id,
                                        amount_paise, fee_paise, idempotency_key, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
        (
            ticket_id,
            eligibility["order_id"],
            eligibility["action"],
            eligibility["id"],
            eligibility["amount_paise"],
            eligibility["fee_paise"],
            uuid.uuid4().hex,
        ),
    )
    connection.commit()
    db.set_ticket_status(connection, ticket_id, "awaiting_approval")
    return cursor.lastrowid


def find_waiting_action(connection, ticket_id):
    """Return the ticket's action that is waiting for a click, or None."""
    return connection.execute(
        "SELECT * FROM pending_actions WHERE ticket_id = ? AND status = 'PENDING'",
        (ticket_id,),
    ).fetchone()


def supersede_waiting_action(connection, ticket_id):
    """Cancel the waiting approval because the user changed the request."""
    connection.execute(
        """UPDATE pending_actions
           SET status = 'SUPERSEDED',
               result_text = 'This request was replaced by a newer one. Nothing was changed.'
           WHERE ticket_id = ? AND status = 'PENDING'""",
        (ticket_id,),
    )
    connection.execute("UPDATE tickets SET status = 'open' WHERE id = ?", (ticket_id,))
    connection.commit()


def load_action(connection, action_id):
    """Read one pending action with the rules that were used for it."""
    return connection.execute(
        """SELECT pending_actions.*, eligibility_results.citations,
                  eligibility_results.reason
           FROM pending_actions
           JOIN eligibility_results
             ON eligibility_results.id = pending_actions.eligibility_id
           WHERE pending_actions.id = ?""",
        (action_id,),
    ).fetchone()


def describe_pending_action(connection, action_id):
    """List what the pop-up must show before anyone clicks Confirm."""
    action = load_action(connection, action_id)
    amount_text = format_rupees(action["amount_paise"])
    changes = [f"Refund {amount_text} to the customer"]
    if action["action"] == "cancel_and_refund":
        changes.insert(0, "Cancel the shipment")
        changes.append("If the refund fails, the shipment is restored")
    return PendingActionView(
        id=action["id"],
        order_id=action["order_id"],
        action=action["action"],
        amount_text=amount_text,
        fee_text=format_rupees(action["fee_paise"]),
        citations=json.loads(action["citations"]),
        changes=changes,
    )


def write_waiting_message(connection, action_id):
    """Write the 'waiting for approval' reply from our own figures, not the model's."""
    action = load_action(connection, action_id)
    citations = " ".join(json.loads(action["citations"]))
    return (
        f"{action['order_id']} can be refunded {format_rupees(action['amount_paise'])}. "
        f"Restocking fee: {format_rupees(action['fee_paise'])}.\n"
        f"Why: {action['reason']} {citations}\n"
        "This is waiting for your approval. No money has moved yet. "
        "Click Confirm to go ahead or Reject to stop."
    )


# --- The click ---


def reject_action(connection, action_id):
    """Close a waiting action without changing any business data."""
    action = load_action(connection, action_id)
    text = f"You rejected the refund for {action['order_id']}. Nothing was changed."
    cursor = connection.execute(
        """UPDATE pending_actions SET status = 'REJECTED', result_text = ?
           WHERE id = ? AND status = 'PENDING'""",
        (text, action_id),
    )
    connection.commit()
    if cursor.rowcount == 1:
        db.set_ticket_status(connection, action["ticket_id"], "resolved")
        db.add_message(connection, action["ticket_id"], "model", text)
    return read_action_result(connection, action_id)


def confirm_action(connection, action_id, chaos_on):
    """Run a refund after a click. A second click returns the first result."""
    action = load_action(connection, action_id)
    if action["status"] != "PENDING":
        return wait_for_first_click(connection, action_id)

    # Things may have changed between the check and the click, so check again.
    result = check_eligibility(connection, action["order_id"], action["action"])
    if not matches_approval(result, action):
        close_outdated_action(connection, action_id, result.reason)
        return wait_for_first_click(connection, action_id)

    if not start_refund(connection, action):
        return wait_for_first_click(connection, action_id)

    try:
        run_refund(connection, action, chaos_on)
    except Exception as error:
        # An unexpected crash must not leave a half-finished refund nobody knows about.
        connection.rollback()
        detail = {"error": type(error).__name__}
        db.log_step(connection, action["ticket_id"], "refund_error", detail)
        finish_unknown(connection, action)
    return read_action_result(connection, action_id)


def matches_approval(result, action):
    """Check that the rules still give exactly what the person approved."""
    return (
        result.decision == "approved"
        and result.amount_paise == action["amount_paise"]
        and result.fee_paise == action["fee_paise"]
    )


def close_outdated_action(connection, action_id, reason):
    """Close an approval that is no longer correct, if no other click has used it."""
    connection.execute(
        """UPDATE pending_actions SET status = 'SUPERSEDED', result_text = ?
           WHERE id = ? AND status = 'PENDING'""",
        (f"This approval is no longer valid. {reason} Nothing was changed.", action_id),
    )
    connection.commit()


def start_refund(connection, action):
    """Claim the action and reserve the refund. Return False if another click was first."""
    try:
        cursor = connection.execute(
            """UPDATE pending_actions SET status = 'EXECUTING'
               WHERE id = ? AND status = 'PENDING'""",
            (action["id"],),
        )
        if cursor.rowcount == 0:
            connection.rollback()
            return False
        connection.execute(
            """INSERT INTO refunds (order_id, ticket_id, amount_paise, fee_paise, status,
                                    idempotency_key, created_on)
               VALUES (?, ?, ?, ?, 'PROCESSING', ?, ?)""",
            (
                action["order_id"],
                action["ticket_id"],
                action["amount_paise"],
                action["fee_paise"],
                action["idempotency_key"],
                get_today().isoformat(),
            ),
        )
    except sqlite3.IntegrityError:
        # The database allows one live refund per order, and another one was faster.
        connection.rollback()
        close_outdated_action(
            connection, action["id"], "This order already has a refund."
        )
        return False
    # Saved before any payment call, so a second attempt is blocked from here on.
    connection.commit()
    return True


def wait_for_first_click(connection, action_id):
    """Wait until the first click is finished, then return its result."""
    give_up_at = time.monotonic() + SECOND_CLICK_WAIT_SECONDS
    while time.monotonic() < give_up_at:
        if load_action(connection, action_id)["status"] != "EXECUTING":
            break
        time.sleep(SECOND_CLICK_CHECK_SECONDS)
    return read_action_result(connection, action_id)


def read_action_result(connection, action_id):
    """Read the saved result of an action."""
    action = load_action(connection, action_id)
    text = action["result_text"] or "This refund is still running. Please wait."
    ticket = connection.execute(
        "SELECT status FROM tickets WHERE id = ?", (action["ticket_id"],)
    ).fetchone()
    return ActionResult(
        status=action["status"], text=text, ticket_status=ticket["status"]
    )


# --- Moving the money ---


def run_refund(connection, action, chaos_on):
    """Cancel the shipment if needed, pay, then record how it ended."""
    if action["action"] == "cancel_and_refund":
        if not cancel_shipment(connection, action):
            finish_cancel_failed(connection, action)
            return
    outcome = pay_with_retries(connection, action, chaos_on)
    finish_refund(connection, action, outcome)


def cancel_shipment(connection, action):
    """Cancel the shipment. Return False if it was not in transit any more."""
    started = time.monotonic()
    cursor = connection.execute(
        """UPDATE shipments SET status = 'cancelled'
           WHERE order_id = ? AND status = 'in_transit'""",
        (action["order_id"],),
    )
    connection.commit()
    if cursor.rowcount == 0:
        return False
    log_progress(connection, action, "Shipment cancelled.", started)
    return True


def log_progress(connection, action, message, started):
    """Record one refund step and its time. The page shows these while it waits."""
    detail = {"action_id": action["id"], "message": message}
    duration_ms = int((time.monotonic() - started) * 1000)
    db.log_step(connection, action["ticket_id"], "refund_step", detail, duration_ms)


def pay_with_retries(connection, action, chaos_on):
    """Try to pay up to 3 times. Return PAID, NOT_PAID or UNKNOWN."""
    for attempt in range(1, MAX_PAYMENT_ATTEMPTS + 1):
        if try_payment(connection, action, attempt, chaos_on):
            return "PAID"
        if attempt < MAX_PAYMENT_ATTEMPTS:
            wait_before_retry(connection, action, attempt)
    return stop_payment(connection, action)


def wait_before_retry(connection, action, attempt):
    """Wait a little longer after each failure, and record the wait."""
    wait_seconds = RETRY_WAIT_SECONDS[attempt - 1]
    wait_seconds += random.uniform(0, MAX_EXTRA_WAIT_SECONDS)
    time.sleep(wait_seconds)
    detail = {"action_id": action["id"], "after_attempt": attempt}
    wait_ms = int(wait_seconds * 1000)
    db.log_step(connection, action["ticket_id"], "retry_wait", detail, wait_ms)


def try_payment(connection, action, attempt, chaos_on):
    """Make one payment call. Return True only if we know the money was sent."""
    started = time.monotonic()
    name = f"Payment attempt {attempt} of {MAX_PAYMENT_ATTEMPTS}"
    try:
        status = payments.send_refund(
            connection,
            action["idempotency_key"],
            action["amount_paise"],
            action["order_id"],
            attempt,
            chaos_on,
        )
    except payments.PaymentUnavailable:
        log_progress(connection, action, f"{name}: service unavailable (503).", started)
    except payments.PaymentTimeout:
        log_progress(connection, action, f"{name}: timed out.", started)
    else:
        log_progress(connection, action, f"{name}: {PAYMENT_STATUS_TEXT[status]}.", started)
        return status == "PAID"
    # A failed call proves nothing, so ask the service what really happened.
    return was_payment_made(connection, action)


def was_payment_made(connection, action):
    """Ask the payment service if this key was paid."""
    started = time.monotonic()
    try:
        status = payments.get_payment_status(connection, action["idempotency_key"])
    except (payments.PaymentUnavailable, payments.PaymentTimeout):
        # Still not known. Trying again with the same key is safe.
        return False
    message = f"Asked the payment service: {PAYMENT_STATUS_TEXT[status]}."
    log_progress(connection, action, message, started)
    return status == "PAID"


def stop_payment(connection, action):
    """Void the key, so a late payment can never arrive after we undo the order."""
    started = time.monotonic()
    try:
        status = payments.void_payment(connection, action["idempotency_key"])
    except (payments.PaymentUnavailable, payments.PaymentTimeout):
        return "UNKNOWN"
    message = f"Stopped trying: {PAYMENT_STATUS_TEXT[status]}."
    log_progress(connection, action, message, started)
    return "PAID" if status == "PAID" else "NOT_PAID"


# --- Recording how it ended ---


def finish_refund(connection, action, outcome):
    """Record a refund as fully done, fully undone, or locked for a person."""
    if outcome == "PAID":
        finish_paid(connection, action)
    elif outcome == "NOT_PAID" and restore_shipment(connection, action):
        finish_undone(connection, action)
    else:
        finish_unknown(connection, action)


def restore_shipment(connection, action):
    """Undo the cancellation. Return True if the shipment is on its way again."""
    if action["action"] != "cancel_and_refund":
        return True  # Nothing was cancelled, so there is nothing to undo.
    started = time.monotonic()
    connection.execute(
        """UPDATE shipments SET status = 'in_transit'
           WHERE order_id = ? AND status = 'cancelled'""",
        (action["order_id"],),
    )
    connection.commit()
    shipment = connection.execute(
        "SELECT status FROM shipments WHERE order_id = ?", (action["order_id"],)
    ).fetchone()
    if shipment["status"] != "in_transit":
        return False
    log_progress(connection, action, "Shipment restored.", started)
    return True


def finish_paid(connection, action):
    """Record a refund that went through."""
    text = f"Done. {format_rupees(action['amount_paise'])} was refunded for {action['order_id']}."
    if action["action"] == "cancel_and_refund":
        text += " The shipment was cancelled."
    failed_attempts = count_failed_attempts(connection, action)
    if failed_attempts:
        text += (
            f" The payment service failed {failed_attempts} time(s) first, so I tried "
            "again with the same key. The money was sent only once."
        )
    close_action(connection, action, "SUCCEEDED", "resolved", text)


def count_failed_attempts(connection, action):
    """Count the failed payment calls of this one action."""
    row = connection.execute(
        """SELECT COUNT(*) AS total FROM audit_log
           WHERE ticket_id = ? AND step = 'refund_step'
             AND json_extract(detail_json, '$.action_id') = ?
             AND (detail_json LIKE '%(503)%' OR detail_json LIKE '%timed out%')""",
        (action["ticket_id"], action["id"]),
    ).fetchone()
    return row["total"]


def finish_undone(connection, action):
    """Record a refund that did not happen, with everything put back."""
    number = escalate(connection, action, "Refund did not go through")
    text = (
        f"The refund of {format_rupees(action['amount_paise'])} for "
        f"{action['order_id']} did not go through. No money was moved."
    )
    failed_attempts = count_failed_attempts(connection, action)
    if failed_attempts:
        text += f" The payment service failed {failed_attempts} times."
    if action["action"] == "cancel_and_refund":
        text += " I had cancelled the shipment, and it is now restored."
    text += f" A person will follow up. Your reference is {number}."
    close_action(connection, action, "FAILED", "escalated", text)


def finish_cancel_failed(connection, action):
    """Record that we stopped before paying, because the shipment was not cancelled."""
    number = escalate(connection, action, "Shipment could not be cancelled")
    text = (
        f"The shipment of {action['order_id']} could not be cancelled, so I stopped. "
        f"No money was moved. A person will follow up. Your reference is {number}."
    )
    close_action(connection, action, "FAILED", "escalated", text)


def finish_unknown(connection, action):
    """Keep the order locked, because we cannot prove what happened."""
    number = escalate(connection, action, "Refund result unknown, order locked")
    text = (
        f"I could not confirm if the refund for {action['order_id']} went through. "
        "The order is locked, so it cannot be refunded twice. "
        f"A person will check it. Your reference is {number}."
    )
    close_action(connection, action, "UNKNOWN", "escalated", text)


def escalate(connection, action, reason):
    """Open an escalation for this action and return its number."""
    return db.open_escalation(
        connection, action["ticket_id"], action["order_id"], reason
    )


def close_action(connection, action, refund_status, ticket_status, text):
    """Save the final result everywhere in one step, including the chat history."""
    connection.execute(
        "UPDATE refunds SET status = ? WHERE idempotency_key = ?",
        (refund_status, action["idempotency_key"]),
    )
    connection.execute(
        "UPDATE pending_actions SET status = 'DONE', result_text = ? WHERE id = ?",
        (text, action["id"]),
    )
    connection.execute(
        "UPDATE tickets SET status = ? WHERE id = ?", (ticket_status, action["ticket_id"])
    )
    # The click happens outside the model, so this is how the model learns the result.
    db.add_message(connection, action["ticket_id"], "model", text)


# --- After a restart ---


def recover_unfinished_actions(connection):
    """Finish refunds that were running when the server stopped. Return how many."""
    rows = connection.execute(
        "SELECT id FROM pending_actions WHERE status = 'EXECUTING'"
    ).fetchall()
    for row in rows:
        action = load_action(connection, row["id"])
        # Voiding tells us the truth: either it was paid, or it never will be.
        outcome = stop_payment(connection, action)
        finish_refund(connection, action, outcome)
    return len(rows)
