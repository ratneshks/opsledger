"""The web app: every route lives here.

Uvicorn runs this file with: uvicorn app.main:app
Each browser session gets its own copy of the demo database.
"""

import json
import os
import re
import tempfile
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app import agent, db, eligibility, executor, metrics, retrieval

PROJECT_FOLDER = Path(__file__).resolve().parent.parent
PAGE_FILE = PROJECT_FOLDER / "static" / "index.html"
# The system's temp folder, because a syncing folder such as OneDrive can lock databases.
SESSION_FOLDER = Path(tempfile.gettempdir()) / "opsledger_sessions"
SESSION_COOKIE = "opsledger_session"
SESSION_MESSAGE_LIMIT = 60
DEFAULT_DAILY_MESSAGE_LIMIT = 400
MAX_MESSAGE_LENGTH = 1000

app = FastAPI(title="OpsLedger")

# Kept in memory only. A restart clears these, which is fine for a demo.
sessions = {}
messages_per_day = {}
# FastAPI runs requests in several threads, so shared things are changed one at a time.
shared_lock = threading.Lock()


class SessionState(BaseModel):
    """What we remember about one browser, besides its database."""

    chaos_on: bool = False
    message_count: int = 0


class ChatRequest(BaseModel):
    """One message from the page."""

    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)
    ticket_id: int | None = None
    requester_type: Literal["customer", "staff"] = "customer"


class ChatResponse(BaseModel):
    """The agent's answer, plus a refund that waits for approval."""

    ticket_id: int
    ticket_status: str
    reply: str
    warning: str
    basic_mode: bool
    pending_action: executor.PendingActionView | None


class ChaosRequest(BaseModel):
    """The new position of the Chaos Mode switch."""

    model_config = ConfigDict(extra="forbid")
    chaos_on: bool


# --- Sessions and limits ---


def get_session_id(request: Request, response: Response):
    """Read the session from the cookie, or start a new one."""
    session_id = request.cookies.get(SESSION_COOKIE, "")
    # The id becomes a file name, so anything we did not create ourselves is refused.
    if not re.fullmatch(r"[0-9a-f]{32}", session_id):
        session_id = uuid.uuid4().hex
        response.set_cookie(SESSION_COOKIE, session_id, httponly=True, samesite="lax")
    return session_id


def get_session(session_id):
    """Return what we remember about this session."""
    with shared_lock:
        return sessions.setdefault(session_id, SessionState())


def open_database(session_id):
    """Open this session's database, and build it on first use."""
    database_file = SESSION_FOLDER / f"{session_id}.db"
    with shared_lock:
        is_new = not database_file.exists()
        SESSION_FOLDER.mkdir(exist_ok=True)
        connection = db.connect(database_file)
        if is_new:
            db.build_database(connection)
    return connection


def count_message(session):
    """Count one message, and stop if a limit is reached."""
    daily_limit = int(os.environ.get("DAILY_MESSAGE_LIMIT") or DEFAULT_DAILY_MESSAGE_LIMIT)
    # This is the real date, not the demo date, because it protects the real quota.
    today = datetime.now(timezone.utc).date()
    with shared_lock:
        used_today = messages_per_day.get(today, 0)
        if used_today >= daily_limit:
            raise HTTPException(429, "The demo reached its message limit for today.")
        if session.message_count >= SESSION_MESSAGE_LIMIT:
            raise HTTPException(429, "This session reached its message limit.")
        messages_per_day[today] = used_today + 1
        session.message_count += 1


def recover_sessions():
    """After a restart, finish refunds that were interrupted halfway."""
    for database_file in SESSION_FOLDER.glob("*.db"):
        with closing(db.connect(database_file)) as connection:
            recovered = executor.recover_unfinished_actions(connection)
        if recovered:
            print(f"Recovered {recovered} unfinished refund(s) after a restart.")


# --- Routes ---


@app.get("/")
def show_page():
    """Send the one page of the app."""
    return FileResponse(PAGE_FILE)


@app.get("/health")
def health():
    """Tell Render and the uptime monitor that the app is running."""
    # This must never create a database, because it is called every few minutes.
    return {"status": "ok"}


@app.post("/api/chat")
def chat(body: ChatRequest, session_id: str = Depends(get_session_id)) -> ChatResponse:
    """Answer one user message."""
    count_message(get_session(session_id))
    with closing(open_database(session_id)) as connection:
        ticket_id = body.ticket_id
        if ticket_id is None:
            ticket_id = db.create_ticket(connection, body.requester_type)
        elif agent.get_ticket(connection, ticket_id) is None:
            raise HTTPException(404, "This ticket does not exist. Please start a new one.")

        reply = agent.run_turn(connection, ticket_id, body.message)
        waiting = executor.find_waiting_action(connection, ticket_id)
        pending_action = None
        if waiting:
            pending_action = executor.describe_pending_action(connection, waiting["id"])
        return ChatResponse(
            ticket_id=ticket_id,
            ticket_status=agent.get_ticket(connection, ticket_id)["status"],
            reply=reply.text,
            warning=reply.warning,
            basic_mode=reply.basic_mode,
            pending_action=pending_action,
        )


@app.post("/api/actions/{action_id}/confirm")
def confirm(
    action_id: int, session_id: str = Depends(get_session_id)
) -> executor.ActionResult:
    """Run an approved refund. This is the only route that can move money."""
    chaos_on = get_session(session_id).chaos_on
    with closing(open_database(session_id)) as connection:
        if executor.load_action(connection, action_id) is None:
            raise HTTPException(404, "This action does not exist.")
        return executor.confirm_action(connection, action_id, chaos_on)


@app.post("/api/actions/{action_id}/reject")
def reject(
    action_id: int, session_id: str = Depends(get_session_id)
) -> executor.ActionResult:
    """Close an approval without changing any business data."""
    with closing(open_database(session_id)) as connection:
        if executor.load_action(connection, action_id) is None:
            raise HTTPException(404, "This action does not exist.")
        return executor.reject_action(connection, action_id)


@app.post("/api/chaos")
def set_chaos(body: ChaosRequest, session_id: str = Depends(get_session_id)):
    """Turn Chaos Mode on or off for this session."""
    get_session(session_id).chaos_on = body.chaos_on
    return {"chaos_on": body.chaos_on}


@app.post("/api/reset")
def reset(session_id: str = Depends(get_session_id)):
    """Put this session's demo data back to the start."""
    # The message count is kept, or a reset would get around the limit.
    get_session(session_id).chaos_on = False
    with closing(open_database(session_id)) as connection:
        db.rebuild_database(connection)
    return {"status": "reset"}


@app.get("/api/tables")
def show_tables(session_id: str = Depends(get_session_id)):
    """Return the read-only tables on the right side of the page."""
    with closing(open_database(session_id)) as connection:
        return {
            "demo_date": eligibility.get_today().isoformat(),
            "chaos_on": get_session(session_id).chaos_on,
            "orders": read_rows(connection, "orders", "id"),
            "shipments": read_rows(connection, "shipments", "id"),
            "refunds": read_rows(connection, "refunds", "id DESC"),
            "escalations": read_rows(connection, "escalations", "id DESC"),
        }


def read_rows(connection, table, sort_by):
    """Read a whole table, with money and escalation numbers as readable text."""
    # The names come only from the calls above, never from a user.
    rows = []
    for row in connection.execute(f"SELECT * FROM {table} ORDER BY {sort_by}"):
        values = dict(row)
        for name in list(values):
            if name.endswith("_paise"):
                text_name = name.replace("_paise", "_text")
                values[text_name] = eligibility.format_rupees(values[name])
        if table == "escalations":
            values["number"] = db.format_escalation_number(values["id"])
        rows.append(values)
    return rows


@app.get("/api/policies/{document}/{section}")
def show_policy(document: str, section: str) -> retrieval.PolicySection:
    """Return the policy text behind a citation."""
    policy_section = retrieval.find_section(document, section)
    if policy_section is None:
        raise HTTPException(404, "This policy section does not exist.")
    return policy_section


@app.get("/api/trace/{ticket_id}")
def show_trace(ticket_id: int, session_id: str = Depends(get_session_id)):
    """Return every recorded step of one ticket, with its speed and cost."""
    with closing(open_database(session_id)) as connection:
        rows = connection.execute(
            """SELECT id, step, detail_json, duration_ms FROM audit_log
               WHERE ticket_id = ? ORDER BY id""",
            (ticket_id,),
        ).fetchall()
        summary = metrics.summarize_session(connection, ticket_id)
    steps = []
    for row in rows:
        step = {
            "id": row["id"],
            "step": row["step"],
            "detail": json.loads(row["detail_json"]),
            "duration_ms": row["duration_ms"],
        }
        steps.append(step)
    return {"steps": steps, "summary": summary}


# These two run once, when the server starts.
agent.load_env_file()
recover_sessions()
