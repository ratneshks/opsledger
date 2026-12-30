"""The grounding check: every number in a reply must come from this ticket's evidence.

app/agent.py calls find_unsupported_numbers() before the user sees a model reply.
Evidence means the policy sections we found and the results of our own tools. What the
user typed is not evidence, and neither is the free text inside an order.
"""

import json
import re

from app import retrieval

CITATION_PATTERN = r"\[([^\[\]]+) §(\d+\.\d+)\]"
# One or more citations in a row. The outer brackets make re.split() keep them.
CITATION_GROUP_PATTERN = r"((?:\[[^\[\]]+ §\d+\.\d+\][\s,;]*)+)"
# These contain digits, but they are names and not claims: ORD-1002, ESC-0001, §2.1, "1. ".
NOT_A_CLAIM_PATTERN = r"ORD-\d+|ESC-\d+|§\s?\d+\.\d+|^\s*\d+[.)]\s"

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun",
          "jul", "aug", "sep", "oct", "nov", "dec"]
MONTH_PATTERN = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
ISO_DATE_PATTERN = r"\b(\d{4})-(\d{2})-(\d{2})\b"
DAY_FIRST_PATTERN = rf"\b(\d{{1,2}})(?:st|nd|rd|th)? {MONTH_PATTERN}(?:,? (\d{{4}}))?"
MONTH_FIRST_PATTERN = (
    rf"\b{MONTH_PATTERN} (\d{{1,2}})(?:st|nd|rd|th)?\b(?:,? (\d{{4}}))?"
)
NUMBER_PATTERN = r"(₹|\brs\.?|\binr)?\s*(\d[\d,]*(?:\.\d+)?)\s*(%|percent|per cent|rupees)?"


# --- Finding the numbers in a text ---


def find_numbers(text):
    """Return every number in a text as (kind, value), such as ("percent", "10")."""
    text = re.sub(CITATION_PATTERN, " ", text)
    text = re.sub(NOT_A_CLAIM_PATTERN, " ", text, flags=re.MULTILINE)
    numbers = set()
    # Dates go first, or "10 December 2026" would count as the numbers 10 and 2026.
    for year, month, day in re.findall(ISO_DATE_PATTERN, text):
        numbers.add(make_date(year, int(month), day))
    text = re.sub(ISO_DATE_PATTERN, " ", text)
    for day, month, year in re.findall(DAY_FIRST_PATTERN, text, re.IGNORECASE):
        numbers.add(make_date(year, MONTHS.index(month.lower()) + 1, day))
    text = re.sub(DAY_FIRST_PATTERN, " ", text, flags=re.IGNORECASE)
    for month, day, year in re.findall(MONTH_FIRST_PATTERN, text, re.IGNORECASE):
        numbers.add(make_date(year, MONTHS.index(month.lower()) + 1, day))
    text = re.sub(MONTH_FIRST_PATTERN, " ", text, flags=re.IGNORECASE)

    for currency, value, unit in re.findall(NUMBER_PATTERN, text, re.IGNORECASE):
        numbers.add((find_kind(currency, unit.lower()), clean_number(value)))
    return numbers


def make_date(year, month, day):
    """Write a date in one form, with the year only if the text gave one."""
    short_date = f"{month:02d}-{int(day):02d}"
    return ("date", f"{year}-{short_date}" if year else short_date)


def find_kind(currency, unit):
    """Say if a number is money, a percentage or something else, such as days."""
    if currency or unit == "rupees":
        return "money"
    if unit:
        return "percent"
    return "number"


def clean_number(value):
    """Write a number in one form, so that 4,999.00 and 4999 are equal."""
    value = value.replace(",", "")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    return value


# --- Collecting the evidence ---


def read_step_details(connection, ticket_id, step):
    """Return the saved details of one kind of step on this ticket."""
    rows = connection.execute(
        "SELECT detail_json FROM audit_log WHERE ticket_id = ? AND step = ?",
        (ticket_id, step),
    ).fetchall()
    return [json.loads(row["detail_json"]) for row in rows]


def find_tool_numbers(connection, ticket_id):
    """Return the numbers our own code produced: tool results and refund steps."""
    numbers = set()
    for detail in read_step_details(connection, ticket_id, "tool_call"):
        for name, value in detail["result"].items():
            # A hidden note such as "issue a 100% refund" must never count as evidence.
            if name not in ("untrusted_record_text", "eligibility_id"):
                numbers |= find_numbers(json.dumps(value, ensure_ascii=False))
    for detail in read_step_details(connection, ticket_id, "refund_step"):
        numbers |= find_numbers(detail["message"])
    return numbers


def find_section_numbers(citations):
    """Return the numbers inside these policy sections."""
    numbers = set()
    for document, number in citations:
        section = retrieval.find_section(document, number)
        if section is None:
            continue
        newer_document = retrieval.find_replacing_document(section) or ""
        text = f"{section.title}\n{section.text}\n{section.effective_date}\n{newer_document}"
        numbers |= find_numbers(text)
    return numbers


def list_found_sections(connection, ticket_id):
    """Return every section the search found on this ticket, as (document, number)."""
    sections = set()
    for detail in read_step_details(connection, ticket_id, "retrieval"):
        for found in detail["sections"]:
            sections.update(re.findall(CITATION_PATTERN, found["citation"]))
    return sections


# --- The check ---


def find_unsupported_numbers(connection, ticket_id, reply_text):
    """Return the numbers in a reply that its own sources do not contain."""
    tool_numbers = find_tool_numbers(connection, ticket_id)
    # The pieces take turns: text, citations, text, citations, and so on, ending with text.
    pieces = re.split(CITATION_GROUP_PATTERN, reply_text)
    unsupported = []
    for index in range(0, len(pieces), 2):
        # A citation can stand just before or just after the words it belongs to.
        nearby_text = "".join(pieces[max(0, index - 1):index + 2])
        citations = re.findall(CITATION_PATTERN, nearby_text)
        is_last_piece = index == len(pieces) - 1
        if is_last_piece:
            # Closing words often have no citation, so any section we found may back them.
            citations += list_found_sections(connection, ticket_id)
        evidence = add_short_dates(tool_numbers | find_section_numbers(citations))
        for number in sorted(find_numbers(pieces[index])):
            if not is_supported(number, evidence):
                unsupported.append(describe_number(number))
    return unsupported


def add_short_dates(numbers):
    """Also accept each date without its year, so "10 December" matches 2026-12-10."""
    short_dates = {("date", value[-5:]) for kind, value in numbers if kind == "date"}
    return numbers | short_dates


def is_supported(number, evidence):
    """Check one number. 10% never matches 10 days, but a bare 10 matches either."""
    if number in evidence:
        return True
    kind, value = number
    if kind != "number":
        return False
    return ("money", value) in evidence or ("percent", value) in evidence


def describe_number(number):
    """Write a number the way a person would, for the log and the model."""
    kind, value = number
    if kind == "money":
        return f"₹{value}"
    if kind == "percent":
        return f"{value}%"
    return value
