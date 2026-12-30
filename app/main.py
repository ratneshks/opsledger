"""The web app: every route lives here.

Uvicorn runs this file with: uvicorn app.main:app
"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

PROJECT_FOLDER = Path(__file__).resolve().parent.parent
PAGE_FILE = PROJECT_FOLDER / "static" / "index.html"

app = FastAPI(title="OpsLedger")


@app.get("/")
def show_page():
    """Send the one page of the app."""
    return FileResponse(PAGE_FILE)


@app.get("/health")
def health():
    """Tell Render and the uptime monitor that the app is running."""
    # This must never create a database, because it is called every few minutes.
    return {"status": "ok"}
