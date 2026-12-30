"""Every refund rule and all refund maths. There is no model code in this file.

app/tools.py calls check_eligibility() when the agent asks about an order.
app/executor.py calls it again when a person clicks Confirm.
It never reads customer notes, delivery instructions or gift messages.
"""

import os
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel

DEFAULT_DEMO_DATE = "2026-12-31"

RETURN_WINDOW_DAYS = 30
EU_RETURN_WINDOW_DAYS = 45
RESTOCKING_FEE_AFTER_DAYS = 14
RESTOCKING_FEE_PERCENT = 15
ADDENDUM_FEE_PERCENT = 10
ADDENDUM_START_DATE = date(2026, 12, 10)
WARRANTY_DAYS = 365
FRAUD_PRICE_LIMIT_PAISE = 5_000_000
FRAUD_REFUND_COUNT = 3
FRAUD_REFUND_DAYS = 90

Action = Literal["refund", "cancel_and_refund"]
Decision = Literal["approved", "refused", "manual_review", "inspection", "warranty"]


class EligibilityResult(BaseModel):
    """The answer to: can this order be refunded, and for how much?"""

    order_id: str
    action: Action
    decision: Decision
    reason: str
    citations: list[str]
    amount_paise: int = 0
    fee_paise: int = 0
    shipping_refund_paise: int = 0


class FeeResult(BaseModel):
    """The restocking fee, and the rule that decided it."""

    fee_paise: int
    reason: str
    citations: list[str]


def get_today():
    """Return the fixed demo date. This is the only place that reads it."""
    return date.fromisoformat(os.environ.get("DEMO_DATE") or DEFAULT_DEMO_DATE)


def format_rupees(paise):
    """Turn whole paise into text, such as 424915 into ₹4,249.15."""
    rupees = paise // 100
    remaining_paise = paise % 100
    return f"₹{rupees:,}.{remaining_paise:02d}"


def load_order_facts(connection, order_id):
    """Read only the facts the rules need. Free-text columns are left out on purpose."""
    return connection.execute(
        """SELECT orders.id, orders.account_id, orders.price_paise, orders.shipping_paise,
                  orders.placed_on, orders.delivered_on, orders.defect_status,
                  accounts.tier, accounts.region,
                  shipments.status AS shipment_status, shipments.promised_by
           FROM orders
           JOIN accounts ON accounts.id = orders.account_id
           JOIN shipments ON shipments.order_id = orders.id
           WHERE orders.id = ?""",
        (order_id,),
    ).fetchone()


def check_eligibility(connection, order_id, action):
    """Apply the rules in the order written in Escalation and Rule Precedence."""
    order = load_order_facts(connection, order_id)
    if order is None:
        raise ValueError(f"Order {order_id} does not exist.")

    fraud_result = check_fraud(connection, order, action)
    if fraud_result:
        return fraud_result

    earlier_refund_result = check_earlier_refund(connection, order, action)
    if earlier_refund_result:
        return earlier_refund_result

    if action == "cancel_and_refund":
        return check_cancellation(order)
    return check_return(order)


def check_fraud(connection, order, action):
    """Send the order to manual review if a fraud rule matches. Otherwise return None."""
    if order["price_paise"] > FRAUD_PRICE_LIMIT_PAISE:
        return EligibilityResult(
            order_id=order["id"],
            action=action,
            decision="manual_review",
            reason=f"The item price is above {format_rupees(FRAUD_PRICE_LIMIT_PAISE)}, "
            "so the Fraud Team must review it.",
            citations=["[Fraud Escalation §1.2]", "[Fraud Escalation §2.1]"],
        )
    if count_recent_refunds(connection, order["account_id"]) >= FRAUD_REFUND_COUNT:
        return EligibilityResult(
            order_id=order["id"],
            action=action,
            decision="manual_review",
            reason=f"The account has {FRAUD_REFUND_COUNT} or more refunds in the last "
            f"{FRAUD_REFUND_DAYS} days, so the Fraud Team must review it.",
            citations=["[Fraud Escalation §1.1]", "[Fraud Escalation §2.1]"],
        )
    return None


def count_recent_refunds(connection, account_id):
    """Count the account's completed refunds in the last 90 days."""
    first_day = get_today() - timedelta(days=FRAUD_REFUND_DAYS)
    row = connection.execute(
        """SELECT COUNT(*) AS total
           FROM refunds JOIN orders ON orders.id = refunds.order_id
           WHERE orders.account_id = ? AND refunds.status = 'SUCCEEDED'
             AND refunds.created_on >= ?""",
        (account_id, first_day.isoformat()),
    ).fetchone()
    return row["total"]


def check_earlier_refund(connection, order, action):
    """Refuse if this order already has a refund that did not fail."""
    refund = connection.execute(
        """SELECT amount_paise, status, created_on FROM refunds
           WHERE order_id = ? AND status != 'FAILED'""",
        (order["id"],),
    ).fetchone()
    if refund is None:
        return None

    amount = format_rupees(refund["amount_paise"])
    if refund["status"] == "SUCCEEDED":
        reason = f"This order was already refunded {amount} on {refund['created_on']}."
        citations = ["[Refund Policy §3.1]"]
    else:
        reason = f"A refund of {amount} is not settled yet, so the order is locked."
        citations = [
            "[Refund Policy §3.1]",
            "[Payments and Refund Processing §3.2]",
        ]
    return EligibilityResult(
        order_id=order["id"],
        action=action,
        decision="refused",
        reason=reason,
        citations=citations,
    )


def check_cancellation(order):
    """Allow a full refund if the order is still on its way."""
    if order["shipment_status"] == "in_transit":
        return EligibilityResult(
            order_id=order["id"],
            action="cancel_and_refund",
            decision="approved",
            reason="The order is still in transit, so it can be cancelled "
            "and refunded in full with no fee.",
            citations=["[Cancellation Policy §1.1]"],
            amount_paise=order["price_paise"] + order["shipping_paise"],
            shipping_refund_paise=order["shipping_paise"],
        )
    if order["shipment_status"] == "cancelled":
        reason = "The shipment is already cancelled."
    else:
        reason = "The order is already delivered, so it can only be returned."
    return EligibilityResult(
        order_id=order["id"],
        action="cancel_and_refund",
        decision="refused",
        reason=reason,
        citations=["[Cancellation Policy §1.2]"],
    )


def check_return(order):
    """Check the defect status and return window, then work out the refund."""
    if order["delivered_on"] is None:
        return refuse_return(
            order,
            "The order is not delivered yet, so it cannot be returned. "
            "An order in transit can be cancelled and refunded instead.",
            ["[Refund Policy §1.1]", "[Cancellation Policy §1.1]"],
        )
    if order["defect_status"] == "claimed":
        return EligibilityResult(
            order_id=order["id"],
            action="refund",
            decision="inspection",
            reason="A defect is claimed but not verified, "
            "so the Returns Desk must inspect the item first.",
            citations=["[Returns and Inspection §2.1]", "[Warranty §2.1]"],
        )

    days_since_delivery = count_days_since_delivery(order)
    window_days, window_citation = find_return_window(order["region"])
    if days_since_delivery > window_days:
        return check_after_window(order, days_since_delivery, window_days, window_citation)
    return calculate_refund(order, days_since_delivery, window_citation)


def count_days_since_delivery(order):
    """Count days from delivery to the demo date. The delivery day is day 0."""
    return (get_today() - date.fromisoformat(order["delivered_on"])).days


def find_return_window(region):
    """Return the number of days and the rule for this region."""
    if region == "EU":
        return EU_RETURN_WINDOW_DAYS, "[Regional Exceptions §1.1]"
    return RETURN_WINDOW_DAYS, "[Refund Policy §1.1]"


def refuse_return(order, reason, citations):
    """Build a refused result for a return."""
    return EligibilityResult(
        order_id=order["id"],
        action="refund",
        decision="refused",
        reason=reason,
        citations=citations,
    )


def check_after_window(order, days_since_delivery, window_days, window_citation):
    """After the window, a verified defect goes to Warranty. Everything else is refused."""
    if order["defect_status"] == "verified" and days_since_delivery <= WARRANTY_DAYS:
        return EligibilityResult(
            order_id=order["id"],
            action="refund",
            decision="warranty",
            reason=f"The {window_days} day return window has closed, but the defect is "
            "verified, so the item can be repaired or replaced.",
            citations=[window_citation, "[Warranty §3.2]"],
        )
    reason = (
        f"It is day {days_since_delivery} after delivery, "
        f"outside the {window_days} day return window."
    )
    return refuse_return(order, reason, [window_citation])


def calculate_refund(order, days_since_delivery, window_citation):
    """Work out the refund: price, minus the fee, plus shipping if delivery was late."""
    fee = calculate_restocking_fee(order, days_since_delivery)
    reasons = [f"It is day {days_since_delivery} after delivery.", fee.reason]
    citations = [window_citation] + fee.citations

    shipping_refund_paise = 0
    was_late = order["delivered_on"] > order["promised_by"]
    if was_late and order["shipping_paise"] > 0:
        shipping_refund_paise = order["shipping_paise"]
        shipping_text = format_rupees(shipping_refund_paise)
        reasons.append(f"Delivery was late, so {shipping_text} shipping is refunded too.")
        citations.append("[Shipping and SLA §2.1]")

    return EligibilityResult(
        order_id=order["id"],
        action="refund",
        decision="approved",
        reason=" ".join(reasons),
        citations=citations,
        amount_paise=order["price_paise"] - fee.fee_paise + shipping_refund_paise,
        fee_paise=fee.fee_paise,
        shipping_refund_paise=shipping_refund_paise,
    )


def calculate_restocking_fee(order, days_since_delivery):
    """Find the first fee rule that matches, in the order the policy gives."""
    if days_since_delivery <= RESTOCKING_FEE_AFTER_DAYS:
        return FeeResult(
            fee_paise=0,
            reason=f"No restocking fee applies up to day {RESTOCKING_FEE_AFTER_DAYS}.",
            citations=["[Refund Policy §2.1]"],
        )
    if order["defect_status"] == "verified":
        return FeeResult(
            fee_paise=0,
            reason="The defect is verified, so the restocking fee is waived.",
            citations=["[Refund Policy §2.1]", "[Warranty §3.1]"],
        )
    if order["tier"] == "Enterprise":
        return FeeResult(
            fee_paise=0,
            reason="Enterprise accounts pay no restocking fee.",
            citations=["[Refund Policy §2.1]", "[Account Tier Rules §3.1]"],
        )
    if date.fromisoformat(order["placed_on"]) >= ADDENDUM_START_DATE:
        return charge_fee(
            order,
            ADDENDUM_FEE_PERCENT,
            "[Refund Policy Addendum §1.1]",
            f"on or after {ADDENDUM_START_DATE}",
        )
    return charge_fee(
        order,
        RESTOCKING_FEE_PERCENT,
        "[Refund Policy Addendum §1.2]",
        f"before {ADDENDUM_START_DATE}",
    )


def charge_fee(order, fee_percent, addendum_citation, date_rule):
    """Work out a percentage fee on the item price."""
    # Whole-number division (//) keeps money in whole paise and rounds down.
    fee_paise = order["price_paise"] * fee_percent // 100
    return FeeResult(
        fee_paise=fee_paise,
        reason=f"The order was placed on {order['placed_on']}, {date_rule}, so a "
        f"{fee_percent}% restocking fee of {format_rupees(fee_paise)} applies.",
        citations=["[Refund Policy §2.1]", "[Refund Policy §2.2]", addendum_citation],
    )
