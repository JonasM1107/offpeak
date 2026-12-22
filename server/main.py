"""The offpeak web API: one FastAPI app that Vercel runs as a single function (docs/VERCEL.md).

It replaces the Streamlit server step by step. Like the Streamlit pages, it only calls
functions in offpeak/ and returns their results as JSON; the pages in public/ draw them.
Vercel finds it through [tool.vercel] entrypoint in pyproject.toml.

Run it locally:  uv run uvicorn server.main:app --reload   (then open http://localhost:8000)
"""

from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException  # also covers addresses that do not exist

from offpeak import db
from server import api, signin

load_dotenv()  # locally the settings are in .env; on Vercel they are real ones already

app = FastAPI(
    title="offpeak API",
    # no public schema pages: the API is for our own pages, not a product of its own
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.include_router(api.router)
app.include_router(signin.router)


@app.middleware("http")
async def private_unless_said_otherwise(request: Request, call_next):
    """An answer of the API may be kept only if its endpoint says so. A new endpoint, or an
    error, that nobody thought about is so never handed to the next visitor."""
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", api.OWN)
    return response


# Written here and not in public/: on Vercel that folder is only on the CDN, and an address the
# CDN does not know ends up in this app.
NO_SUCH_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Page not found · offpeak</title>
<link rel="icon" href="/assets/icon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/assets/fonts.css">
<link rel="stylesheet" href="/assets/app.css">
</head>
<body class="alone">
<main><div class="message">
  <h2>This page does not exist</h2>
  <p>The address may be old or mistyped.</p>
  <a class="button" href="/">To the homepage</a>
</div></main>
</body>
</html>
"""


@app.exception_handler(HTTPException)
def say_what_is_wrong(request: Request, err: HTTPException) -> Response:
    """Errors we raise ourselves (not signed in, source down, wrong password), and addresses
    that do not exist: {"error"} from the API, a page everywhere else."""
    if err.status_code == 404 and not request.url.path.startswith("/api/"):
        return HTMLResponse(NO_SUCH_PAGE, 404)
    return JSONResponse({"error": err.detail}, err.status_code, headers=err.headers)


@app.exception_handler(RequestValidationError)
def not_understood(request: Request, err: RequestValidationError) -> JSONResponse:
    """A request with missing or wrong fields. FastAPI's own answer would repeat what was sent,
    and at the sign-in that is a password; so only a sentence."""
    return JSONResponse({"error": "Please check what you entered."}, 422)


@app.exception_handler(Exception)
def unexpected(request: Request, err: Exception) -> JSONResponse:
    """A mistake of ours: a plain message for the visitor, the details only in the log."""
    print(f"offpeak: {request.url.path} failed: {err!r}")
    return JSONResponse(
        {"error": "Something went wrong on our side. Please try again in a few minutes."},
        500,
        headers={"Cache-Control": api.OWN},  # this answer does not pass the middleware
    )


@app.get("/api/health")
def health() -> dict:
    """Is the API up, and can it reach the database? A database that is down is an answer
    here, never an error: the page shows it and the rest keeps working."""
    url = db.database_url()
    if not url:
        return {"ok": True, "database": "not configured"}
    try:
        api.connected(url)  # remembered for a minute: anyone may call this address
    except Exception as err:  # wrong password, Supabase paused, no network
        print(f"offpeak: health check cannot reach the database: {err.__class__.__name__}")
        return {"ok": True, "database": "unreachable"}
    return {"ok": True, "database": "reachable"}


# Locally, serve the pages in public/ too, so one command shows the whole site. On Vercel the
# CDN serves public/ before a request reaches this app.
PUBLIC = Path(__file__).parent.parent / "public"
if PUBLIC.is_dir():
    app.mount("/", StaticFiles(directory=PUBLIC, html=True), name="public")
