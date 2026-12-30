"""Finds the policy sections that match a question, using BM25 keyword search.

app/agent.py calls search_policies() before every model reply.
app/main.py calls find_section() when someone clicks a citation.
"""

import re
from pathlib import Path

from pydantic import BaseModel
from rank_bm25 import BM25Plus

POLICY_FOLDER = Path(__file__).resolve().parent.parent / "policies"
TOP_SECTION_COUNT = 5

# Words so common that matching them says nothing about the topic.
COMMON_WORDS = set(
    "a an and are be been can do does for from get got had has have how i if in is it "
    "its me my not of on or our please so that the their them there they this to was "
    "we what when which who why will with would you your".split()
)


class PolicySection(BaseModel):
    """One numbered section of one policy document."""

    document: str
    number: str
    title: str
    text: str
    effective_date: str
    replaces: str


class SearchHit(BaseModel):
    """One section found by the search, and how well it matched."""

    section: PolicySection
    score: float


def make_citation(section):
    """Write a section in the one citation format, such as [Refund Policy §2.2]."""
    return f"[{section.document} §{section.number}]"


def read_header_value(document_text, label):
    """Read one line from the top of a policy file, such as its effective date."""
    return re.search(rf"^{label}: (.+)$", document_text, re.MULTILINE).group(1)


def split_document(document_text):
    """Split one policy file into its numbered sections."""
    parts = document_text.split("\n## ")
    document_name = parts[0].splitlines()[0].removeprefix("# ")
    sections = []
    for part in parts[1:]:
        heading, body = part.split("\n", 1)
        number, title = heading.split(" ", 1)
        section = PolicySection(
            document=document_name,
            number=number,
            title=title,
            text=body.strip(),
            effective_date=read_header_value(parts[0], "Effective date"),
            replaces=read_header_value(parts[0], "Replaces"),
        )
        sections.append(section)
    return sections


def load_sections():
    """Read every policy file and return all sections in one list."""
    sections = []
    for policy_file in sorted(POLICY_FOLDER.glob("*.md")):
        sections += split_document(policy_file.read_text(encoding="utf-8"))
    return sections


def split_into_words(text):
    """Turn text into simple lowercase words, so 'Fees' and 'fee' match."""
    words = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        # Single letters are leftovers, such as the "s" in "it's".
        if word in COMMON_WORDS or len(word) == 1:
            continue
        if len(word) > 3 and word.endswith("s"):
            word = word[:-1]
        words.append(word)
    return words


def list_section_words(section):
    """Return the words of one section, including its document name and title."""
    return split_into_words(f"{section.document} {section.title} {section.text}")


# The policies never change while the app runs, so they are loaded once.
SECTIONS = load_sections()
SECTION_WORDS = [list_section_words(section) for section in SECTIONS]
# Plain BM25 gives a word zero weight when half the sections contain it, as with "refund".
# BM25Plus always gives a matching word some weight.
SEARCH_INDEX = BM25Plus(SECTION_WORDS)


def build_search_query(user_messages, order_words):
    """Join the recent messages (newest first) and the current order's details."""
    # A follow-up such as "What about ORD-1002?" finds nothing without the older ones.
    # The newest message is added twice, so that it counts the most.
    return " ".join(user_messages[:1] + user_messages + [order_words])


def search_policies(query):
    """Return the best matching sections, best first."""
    query_words = split_into_words(query)
    scores = SEARCH_INDEX.get_scores(query_words)
    hits = []
    for section, section_words, score in zip(SECTIONS, SECTION_WORDS, scores):
        # BM25Plus scores every section above zero, so skip those sharing no word.
        if set(query_words) & set(section_words):
            hits.append(SearchHit(section=section, score=round(float(score), 2)))
    hits.sort(key=lambda hit: hit.score, reverse=True)
    top_hits = add_mentioned_sections(hits[:TOP_SECTION_COUNT], hits)
    return add_replacement_pairs(top_hits, hits)


def add_mentioned_sections(top_hits, all_hits):
    """If a found section names another one, such as Refund Policy §2.1, include that too."""
    # An exception makes little sense without the general rule it belongs to.
    needed_citations = set()
    for hit in top_hits:
        for section in SECTIONS:
            if f"{section.document} §{section.number}" in hit.section.text:
                needed_citations.add(make_citation(section))
    return add_sections(top_hits, all_hits, needed_citations)


def add_replacement_pairs(top_hits, all_hits):
    """If a replaced rule or its addendum is found, include the rule and the whole addendum."""
    needed_citations = set()
    for hit in top_hits:
        for section in SECTIONS:
            old_citation = f"[{section.replaces}]"
            found_old_rule = make_citation(hit.section) == old_citation
            found_addendum = hit.section.document == section.document
            if section.replaces != "nothing" and (found_old_rule or found_addendum):
                needed_citations.update([old_citation, make_citation(section)])
    return add_sections(top_hits, all_hits, needed_citations)


def add_sections(top_hits, all_hits, needed_citations):
    """Add the needed sections to the found ones, without adding any twice."""
    scores = {make_citation(hit.section): hit.score for hit in all_hits}
    result = list(top_hits)
    already_added = {make_citation(hit.section) for hit in top_hits}
    for section in SECTIONS:
        citation = make_citation(section)
        if citation in needed_citations and citation not in already_added:
            result.append(SearchHit(section=section, score=scores.get(citation, 0)))
    return result


def find_replacing_document(section):
    """Return the name and date of a newer document that replaces part of this section."""
    for other in SECTIONS:
        if f"[{other.replaces}]" == make_citation(section):
            return f"{other.document} ({other.effective_date})"
    return None


def find_general_rule(section):
    """Return the citation of the rule this section is an exception to, or None."""
    match = re.search(r"exception to (.+ §\d+\.\d+)", section.text)
    return f"[{match.group(1)}]" if match else None


def find_section(document, number):
    """Return one section, or None if it does not exist."""
    for section in SECTIONS:
        if section.document == document and section.number == number:
            return section
    return None
