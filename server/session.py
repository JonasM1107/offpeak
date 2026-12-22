"""Who is asking: the signed-in account, read from the session cookie.

The cookie holds the same signed token as the Streamlit app's sign-in (offpeak/auth.py): email,
expiry and role, signed with OFFPEAK_AUTH_SECRET. It is checked on every request, so an
expired token or an email taken off the editors' list stops working at once. Signing in
(setting the cookie) comes with the pages (docs/VERCEL.md, phase 2).
"""

import os
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Cookie, Depends, HTTPException

from offpeak import auth

COOKIE = "offpeak_session"


def signed_in_role(offpeak_session: Annotated[str | None, Cookie()] = None) -> str:
    """The role ("home" or "business") of the signed-in account; 401 for anyone else. The role
    comes only from the signed token, never from the address or anything else a page sends.
    (The parameter's name is the cookie's name.)"""
    found = auth.read_session(
        offpeak_session,
        datetime.now(UTC),
        os.environ.get("OFFPEAK_AUTH_SECRET"),
        auth.editors(os.environ.get("OFFPEAK_EDITORS")),
    )
    # A token without a role is from before roles existed: sign in again, do not guess.
    if found is None or found[1] is None:
        raise HTTPException(401, "Please sign in first.")
    return found[1]


Role = Annotated[str, Depends(signed_in_role)]
