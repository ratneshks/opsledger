"""Prepares refunds for approval.

app/tools.py calls create_pending_action() when the agent wants a refund.
Nothing in this file is ever started by the model alone.
"""

import json
import uuid

from pydantic import BaseModel

from app import db
from app.eligibility import format_rupees


class PendingActionView(BaseModel):
    """Everything the approval pop-up shows."""

    id: int
    order_id: str
    action: str
    amount_text: str
    fee_text: str
    citations: list[str]
    changes: list[str]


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
