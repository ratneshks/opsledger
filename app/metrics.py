"""Speed, tokens and cost, worked out from the steps that were already recorded.

app/main.py calls summarize_session() for the trace view.
evals/run.py uses the same functions, so the README and the page count the same way.
"""

import json
import math

# US cents per million tokens, from ai.google.dev/gemini-api/docs/pricing on 31 Dec 2026.
# This is the paid price, even if the key we use is on the free tier.
PRICES_IN_CENTS = {
    "gemini-3.5-flash-lite": {"input": 30, "output": 250},
    "gemini-3.1-flash-lite": {"input": 25, "output": 150},
}
TOKENS_PER_PRICE = 1_000_000
CENTS_PER_DOLLAR = 100


def find_percentile(values, percent):
    """Return the value that this percent of all values do not go above."""
    if not values:
        return 0
    position = math.ceil(len(values) * percent / 100)
    return sorted(values)[position - 1]


def add_up_calls(model_calls):
    """Add up the tokens and the cost in dollars of some model calls."""
    input_tokens = 0
    output_tokens = 0
    cost = 0
    for call in model_calls:
        # Google bills thinking tokens as output.
        call_output = call["output_tokens"] + call["thinking_tokens"]
        input_tokens += call["input_tokens"]
        output_tokens += call_output
        # A model without a known price counts as 0, and the page says so.
        price = PRICES_IN_CENTS.get(call["model"], {"input": 0, "output": 0})
        cost += call["input_tokens"] * price["input"] + call_output * price["output"]
    return {
        "model_calls": len(model_calls),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(cost / TOKENS_PER_PRICE / CENTS_PER_DOLLAR, 6),
    }


def read_model_calls(connection, ticket_id=None):
    """Return the model calls of one ticket, or of all tickets."""
    rows = connection.execute(
        """SELECT detail_json FROM audit_log
           WHERE step = 'model_call' AND (? IS NULL OR ticket_id = ?)""",
        (ticket_id, ticket_id),
    ).fetchall()
    return [json.loads(row["detail_json"]) for row in rows]


def read_reply_times(connection):
    """Return how long each message took, in milliseconds, over all tickets."""
    rows = connection.execute(
        "SELECT duration_ms FROM audit_log WHERE step = 'turn'"
    ).fetchall()
    return [row["duration_ms"] for row in rows]


def summarize_session(connection, ticket_id):
    """Return the cost of one ticket, and the speed of every message in this session."""
    reply_times = read_reply_times(connection)
    return {
        "ticket": add_up_calls(read_model_calls(connection, ticket_id)),
        "messages": len(reply_times),
        "p50_ms": find_percentile(reply_times, 50),
        "p95_ms": find_percentile(reply_times, 95),
    }
