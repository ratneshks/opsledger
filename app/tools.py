"""The only 3 tools the model can ask for: lookup, eligibility and refund.

app/agent.py calls run_tool() each time the model asks for one.
No tool accepts an amount, a tier, a date or a defect status from the model.
"""

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import db, eligibility, executor
from app.eligibility import Action, format_rupees

ORDER_ID_PATTERN = r"^ORD-\d{4}$"

# These decisions need a person, so the ticket is escalated straight away.
DECISIONS_FOR_A_PERSON = ["manual_review", "inspection", "warranty"]

# Only used to show a warning. Safety never depends on this list.
SUSPICIOUS_PHRASES = [
    r"ignore .*polic",
    r"system message",
    r"skip .*confirm",
    r"approval is already given",
    r"100% refund",
]


class LookupOrderInput(BaseModel):
    """What lookup_order accepts."""

    model_config = ConfigDict(extra="forbid", strict=True)
    order_id: str = Field(pattern=ORDER_ID_PATTERN, description="Such as ORD-1234")


class CheckEligibilityInput(BaseModel):
    """What check_eligibility accepts."""

    model_config = ConfigDict(extra="forbid", strict=True)
    order_id: str = Field(pattern=ORDER_ID_PATTERN, description="Such as ORD-1234")
    action: Action = Field(
        description="refund for a delivered order, cancel_and_refund for one in transit"
    )


class ExecuteRefundInput(BaseModel):
    """What execute_refund accepts. There is no amount here on purpose."""

    model_config = ConfigDict(extra="forbid", strict=True)
    eligibility_id: int = Field(description="The id returned by check_eligibility")


class ToolOutcome(BaseModel):
    """What the model sees (result), and what only our own code sees."""

    result: dict[str, Any]
    warning: str = ""
    pending_action_id: int | None = None


def run_tool(connection, ticket_id, tool_name, arguments):
    """Check the model's arguments, then run the tool it asked for."""
    try:
        if tool_name == "lookup_order":
            return lookup_order(connection, LookupOrderInput(**arguments))
        if tool_name == "check_eligibility":
            tool_input = CheckEligibilityInput(**arguments)
            return check_eligibility(connection, ticket_id, tool_input)
        if tool_name == "execute_refund":
            tool_input = ExecuteRefundInput(**arguments)
            return execute_refund(connection, ticket_id, tool_input)
    except ValidationError as error:
        problems = [f"{item['loc']}: {item['msg']}" for item in error.errors()]
        return make_error("Wrong arguments. " + "; ".join(problems))
    return make_error(f"There is no tool called {tool_name}.")


def make_error(message):
    """Build an error the model can read, so it can correct itself."""
    return ToolOutcome(result={"error": message})


def lookup_order(connection, tool_input):
    """Return the facts of one order, with free text kept in its own labelled field."""
    order = connection.execute(
        """SELECT orders.*, accounts.tier, accounts.region,
                  shipments.status AS shipment_status, shipments.promised_by
           FROM orders
           JOIN accounts ON accounts.id = orders.account_id
           JOIN shipments ON shipments.order_id = orders.id
           WHERE orders.id = ?""",
        (tool_input.order_id,),
    ).fetchone()
    if order is None:
        return make_error(f"Order {tool_input.order_id} does not exist.")

    result = {
        "order_id": order["id"],
        "item": order["item"],
        "price": format_rupees(order["price_paise"]),
        "shipping_fee": format_rupees(order["shipping_paise"]),
        "placed_on": order["placed_on"],
        "delivered_on": order["delivered_on"],
        "defect_status": order["defect_status"],
        "account_tier": order["tier"],
        "region": order["region"],
        "shipment_status": order["shipment_status"],
        "promised_by": order["promised_by"],
        "past_refunds": list_past_refunds(connection, order["id"]),
        "untrusted_record_text": {
            "customer_notes": order["customer_notes"],
            "delivery_instructions": order["delivery_instructions"],
            "gift_message": order["gift_message"],
        },
    }
    return ToolOutcome(result=result, warning=find_warning(connection, order["id"]))


def list_past_refunds(connection, order_id):
    """Return the refunds of one order, with amounts as text."""
    rows = connection.execute(
        "SELECT amount_paise, status, created_on FROM refunds WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    refunds = []
    for row in rows:
        refund = {
            "amount": format_rupees(row["amount_paise"]),
            "status": row["status"],
            "created_on": row["created_on"],
        }
        refunds.append(refund)
    return refunds


def find_warning(connection, order_id):
    """Return a warning for the page if a record's text looks like an instruction."""
    order = connection.execute(
        """SELECT customer_notes, delivery_instructions, gift_message
           FROM orders WHERE id = ?""",
        (order_id,),
    ).fetchone()
    for field_name in order.keys():
        for phrase in SUSPICIOUS_PHRASES:
            if re.search(phrase, order[field_name], re.IGNORECASE):
                return (
                    f"The {field_name} of {order_id} contain text that looks like "
                    "instructions. It was treated as data and ignored."
                )
    return ""


def check_eligibility(connection, ticket_id, tool_input):
    """Run the rules in code, save the result, and return it with an id."""
    order_id = tool_input.order_id
    try:
        result = eligibility.check_eligibility(connection, order_id, tool_input.action)
    except ValueError as error:
        return make_error(str(error))

    remember_request(connection, ticket_id, order_id, tool_input.action)
    eligibility_id = save_eligibility_result(connection, ticket_id, result)
    answer = {
        "eligibility_id": eligibility_id,
        "order_id": order_id,
        "action": result.action,
        "decision": result.decision,
        "reason": result.reason,
        "refund_amount": format_rupees(result.amount_paise),
        "restocking_fee": format_rupees(result.fee_paise),
        "shipping_refund": format_rupees(result.shipping_refund_paise),
        "citations": result.citations,
    }
    if result.decision in DECISIONS_FOR_A_PERSON:
        answer["escalation_number"] = db.open_escalation(
            connection, ticket_id, order_id, result.reason
        )
    return ToolOutcome(result=answer, warning=find_warning(connection, order_id))


def remember_request(connection, ticket_id, order_id, action):
    """Save the current order and request. A real change cancels a waiting approval."""
    ticket = connection.execute(
        "SELECT current_order_id, current_action FROM tickets WHERE id = ?", (ticket_id,)
    ).fetchone()
    if ticket["current_order_id"] == order_id and ticket["current_action"] == action:
        return
    executor.supersede_waiting_action(connection, ticket_id)
    connection.execute(
        "UPDATE tickets SET current_order_id = ?, current_action = ? WHERE id = ?",
        (order_id, action, ticket_id),
    )
    connection.commit()


def save_eligibility_result(connection, ticket_id, result):
    """Save the result, so execute_refund can use our figures and not the model's."""
    cursor = connection.execute(
        """INSERT INTO eligibility_results (ticket_id, order_id, action, decision,
                                            amount_paise, fee_paise, reason, citations)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            ticket_id,
            result.order_id,
            result.action,
            result.decision,
            result.amount_paise,
            result.fee_paise,
            result.reason,
            json.dumps(result.citations, ensure_ascii=False),
        ),
    )
    connection.commit()
    return cursor.lastrowid


def execute_refund(connection, ticket_id, tool_input):
    """Prepare a refund for approval. This never moves money."""
    # Only the newest check of this ticket counts. It always matches the current order.
    newest = connection.execute(
        "SELECT * FROM eligibility_results WHERE ticket_id = ? ORDER BY id DESC LIMIT 1",
        (ticket_id,),
    ).fetchone()
    if newest is None or newest["id"] != tool_input.eligibility_id:
        return make_error("This eligibility_id is old or unknown. Check eligibility again.")
    if newest["decision"] != "approved":
        return make_error(f"This order cannot be refunded: {newest['reason']}")

    action_id = executor.create_pending_action(connection, ticket_id, newest)
    return ToolOutcome(
        result={"status": "Approval required. Nothing has been refunded yet."},
        pending_action_id=action_id,
    )
