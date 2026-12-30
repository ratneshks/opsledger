"""A fake payment service, including the failures of Chaos Mode.

Only app/executor.py calls it. Think of it as another company's server: it keeps its own
record in payment_ledger, and no other file may touch that table.
"""

import time

# The two fixed chaos orders. They behave normally when Chaos Mode is off.
CHAOS_503_ORDER = "ORD-5031"
CHAOS_503_FAILURES = 2
CHAOS_TIMEOUT_ORDER = "ORD-5040"
TIMEOUT_SECONDS = 2


class PaymentUnavailable(Exception):
    """The service answered 503: try again later."""


class PaymentTimeout(Exception):
    """No answer came back. The money may or may not have moved."""


def send_refund(connection, idempotency_key, amount_paise, order_id, attempt, chaos_on):
    """Pay a refund once per key, and return PAID or VOIDED."""
    if chaos_on:
        fail_on_purpose(order_id, attempt)
    # A repeated key changes nothing, so retrying can never pay twice.
    connection.execute(
        """INSERT OR IGNORE INTO payment_ledger (idempotency_key, amount_paise, status)
           VALUES (?, ?, 'PAID')""",
        (idempotency_key, amount_paise),
    )
    connection.commit()
    return get_payment_status(connection, idempotency_key)


def fail_on_purpose(order_id, attempt):
    """Raise the planned failure for the two chaos orders."""
    if order_id == CHAOS_503_ORDER and attempt <= CHAOS_503_FAILURES:
        raise PaymentUnavailable()
    if order_id == CHAOS_TIMEOUT_ORDER:
        time.sleep(TIMEOUT_SECONDS)
        raise PaymentTimeout()


def get_payment_status(connection, idempotency_key):
    """Say what happened to a key: PAID, VOIDED or NOT_FOUND."""
    row = connection.execute(
        "SELECT status FROM payment_ledger WHERE idempotency_key = ?", (idempotency_key,)
    ).fetchone()
    return row["status"] if row else "NOT_FOUND"


def void_payment(connection, idempotency_key):
    """Block a key for good, unless it was already paid. Return its final status."""
    connection.execute(
        """INSERT OR IGNORE INTO payment_ledger (idempotency_key, amount_paise, status)
           VALUES (?, 0, 'VOIDED')""",
        (idempotency_key,),
    )
    connection.commit()
    return get_payment_status(connection, idempotency_key)
