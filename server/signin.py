"""Signing in and out on the new pages, and who is signed in.

The rules are the same as in the Streamlit app (offpeak/auth.py, offpeak/roles.py): one of the
team's emails, the shared password, and one role per account, stored at its first sign-in.
What differs is where the proof is kept: the signed token goes into a cookie that

- no script can read (HttpOnly), so a mistake in a page cannot give it away,
- is only sent over https (Secure; browsers allow http://localhost for trying things out),
- other sites cannot make the browser send with their requests (SameSite=Lax).

These three endpoints and nothing else in server/ change something: they set or remove the
cookie, count tries, and store the role of a new account.
"""

import os
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import ProgrammingError

from offpeak import auth, db, roles
from offpeak.sites import DEMO_CITY, site_for
from server import api
from server.session import COOKIE, SignedIn

NOT_SET_UP = "Signing in is not set up on this server yet."
WRONG = "That email and password do not match."
PAUSED = "Too many wrong attempts. Please wait five minutes."
NO_DATABASE = "Signing in is not possible right now. Please try again in a few minutes."


def from_our_own_page(sec_fetch_site: Annotated[str | None, Header()] = None) -> None:
    """Refuse a request that another website made the visitor's browser send. Every current
    browser says in this header where a request comes from, and no page can change it. (A
    program without a browser sends none, and neither do browsers from before 2023. For those
    counts that both addresses take JSON only, which another site cannot send.)"""
    if sec_fetch_site not in (None, "same-origin"):
        raise HTTPException(403, "Please sign in on the offpeak page itself.")


router = APIRouter(prefix="/api")


class Login(BaseModel):
    """What the sign-in form sends. The limits keep somebody from sending megabytes."""

    email: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=200)
    role: Literal["home", "business"]  # the card picked before


def _take_try(engine, email: str, now: datetime, secret: str):
    """Count this try. Returns a function that gives it back after a right password, or raises
    429 while the email is paused (503 if the count cannot be read). The count is in the
    database, because many copies of this API can run at once; without a database, or before
    migration 008 was run, each copy counts for itself."""
    if engine is not None:
        key = auth.attempt_key(email, secret)
        try:
            number = db.take_login_try(engine, key, auth.MAX_ATTEMPTS, auth.PAUSE)
        except ProgrammingError:  # the table is not there yet: migration 008
            print("offpeak: wrong logins are only counted in memory: run migration 008")
        except Exception as err:  # the database just went away: do not hand out new tries
            print(f"offpeak: cannot count a login try: {err.__class__.__name__}")
            raise HTTPException(503, NO_DATABASE) from err
        else:
            if number is None:
                raise _paused()
            return lambda: db.give_back_login_try(engine, number)
    if not auth.take_try(email, now):
        raise _paused()
    return lambda: auth.give_back_try(email, now)


def _paused() -> HTTPException:
    return HTTPException(429, PAUSED, headers={"Retry-After": str(int(auth.PAUSE.total_seconds()))})


def _role_of(engine, email: str, chosen: str) -> str:
    """The account's role. At its first sign-in the account gets the chosen one, for good; with
    the other card it is refused (409). The role decides whose data is shown, so if the
    database cannot be asked, nobody gets in (503) instead of getting the role they say.
    Only without any database (trying things out locally) does the chosen role count."""
    if engine is None:
        return chosen
    try:
        stored = roles.normal_role(db.read_role(engine, email))
        if stored is None:
            stored = roles.normal_role(db.claim_role(engine, email, chosen))
    except Exception as err:  # the database just went away, or migration 006 is missing
        print(f"offpeak: cannot read or store the account's role: {err.__class__.__name__}")
        raise HTTPException(503, NO_DATABASE) from err
    role, problem = roles.sign_in_role(chosen, stored)
    if problem:
        raise HTTPException(409, problem)
    return role


@router.post("/sign-in", dependencies=[Depends(from_our_own_page)])
def sign_in(login: Login) -> JSONResponse:
    """Check email, password and role; if they are right, set the cookie for 24 hours."""
    allowed = auth.editors(os.environ.get("OFFPEAK_EDITORS"))
    password_hash = os.environ.get("OFFPEAK_PASSWORD_HASH")
    secret = os.environ.get("OFFPEAK_AUTH_SECRET")
    if not (allowed and password_hash and secret):
        raise HTTPException(503, NOT_SET_UP)
    engine = api.engine()
    if engine is None and db.database_url():  # there is one, but it is down
        raise HTTPException(503, NO_DATABASE)

    now = datetime.now(UTC)
    give_back = _take_try(engine, login.email, now, secret)
    email = auth.check_login(login.email, login.password, allowed, password_hash)
    if email is None:
        raise HTTPException(401, WRONG)
    try:
        give_back()
    except Exception as err:  # the try then counts as a wrong one: annoying, not harmful
        print(f"offpeak: cannot give a login try back: {err.__class__.__name__}")

    role = _role_of(engine, email, login.role)
    response = JSONResponse({"role": role})
    response.set_cookie(
        COOKIE,
        auth.make_token(email, now, secret, role=role),
        max_age=auth.SESSION_HOURS * 3600,
        httponly=True,
        secure=True,
        samesite="lax",
    )
    return response


@router.post("/sign-out", dependencies=[Depends(from_our_own_page)])
def sign_out(nothing: dict) -> JSONResponse:
    """Remove the cookie from this browser. Works for everyone, signed in or not. The page
    sends an empty JSON object, {}, only because it is JSON (see from_our_own_page)."""
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="lax")
    return response


@router.get("/me")
def me(who: SignedIn) -> JSONResponse:
    """Who is signed in, for the frame around every page: the name, the words and the site of
    the role. 401 tells the page to show the sign-in."""
    here = site_for(who.role)
    names = auth.editor_names(os.environ.get("OFFPEAK_EDITORS"))
    return api.answer(
        {
            "name": names.get(who.email, who.email),
            "email": who.email,
            "role": who.role,
            "until_t": int(who.until.timestamp()),  # the page shows it in local time
            "words": roles.words(who.role),
            "site": {"name": here.name, "city": DEMO_CITY, "zone": here.zone},
        },
        api.OWN,
    )
