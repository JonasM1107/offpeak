"""The offpeak web API: one FastAPI app that Vercel runs as a single function (docs/VERCEL.md).

It replaces the Streamlit server step by step. Like the Streamlit pages, it only calls
functions in offpeak/ and returns their results as JSON; the pages in public/ draw them.
Vercel finds it through [tool.vercel] entrypoint in pyproject.toml.

Run it locally:  uv run uvicorn server.main:app --reload   (then open http://localhost:8000)
"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from offpeak import db

app = FastAPI(
    title="offpeak API",
    # no public schema pages: the API is for our own pages, not a product of its own
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/api/health")
def health() -> dict:
    """Is the API up, and can it reach the database? A database that is down is an answer
    here, never an error: the page shows it and the rest keeps working."""
    url = db.database_url()
    if not url:
        return {"ok": True, "database": "not configured"}
    try:
        with db.get_engine(url).connect() as conn:
            conn.execute(text("select 1"))
    except Exception as err:  # wrong password, Supabase paused, no network
        print(f"offpeak: health check cannot reach the database: {err.__class__.__name__}")
        return {"ok": True, "database": "unreachable"}
    return {"ok": True, "database": "reachable"}


# Locally, serve the pages in public/ too, so one command shows the whole site. On Vercel the
# CDN serves public/ before a request reaches this app.
PUBLIC = Path(__file__).parent.parent / "public"
if PUBLIC.is_dir():
    app.mount("/", StaticFiles(directory=PUBLIC, html=True), name="public")
