"""Who is asking: the signed-in account, read from the session cookie.

The cookie holds the same signed token as the Streamlit app's sign-in (offpeak/auth.py): email,
expiry and role, signed with OFFPEAK_AUTH_SECRET. It is checked on every request, so an
expired token or an email taken off the editors' list stops working at once. server/signin.py
sets the cookie at the sign-in and removes it at the sign-out.
"""

import os
from datetime import UTC, datetime
from typing import Annotated, NamedTuple

from fastapi import Cookie, Depends, HTTPException

from offpeak import auth

COOKIE = "offpeak_session"


class Session(NamedTuple):
    email: str
    role: str  # "home" or "business"
    until: datetime  # when the sign-in expires


def signed_in(offpeak_session: Annotated[str | None, Cookie()] = None) -> Session:
    """The signed-in account; 401 for anyone else. Email and role come only from the signed
    token, never from the address or anything else a page sends. (The parameter's name is the
    cookie's name.)"""
    found = auth.read_session(
        offpeak_session,
        datetime.now(UTC),
        os.environ.get("OFFPEAK_AUTH_SECRET"),
        auth.editors(os.environ.get("OFFPEAK_EDITORS")),
    )
    # A token without a role is from before roles existed: sign in again, do not guess.
    if found is None or found[1] is None:
        raise HTTPException(401, "Please sign in first.")
    return Session(*found, auth.expires_at(offpeak_session))


SignedIn = Annotated[Session, Depends(signed_in)]


def signed_in_role(who: SignedIn) -> str:
    """Only the role, for the endpoints about the role's site."""
    return who.role


Role = Annotated[str, Depends(signed_in_role)]
