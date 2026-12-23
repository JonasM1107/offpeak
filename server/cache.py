"""Keeping results in memory for a while, so not every request loads or computes them again.

Vercel serves many requests with one running copy of the API, so this helps between visitors;
a new copy starts empty. It does what st.cache_data does for the Streamlit app, with one
difference: every caller gets the same object, so nobody may change what comes back.
"""

import threading
import time
from functools import wraps

FAILURE_SECONDS = 30  # how long a failure is remembered
BRIEF_SECONDS = 300  # how long an incomplete result is kept (Briefly)
now = time.monotonic  # a clock that never jumps; the tests put in their own


class Briefly:
    """Wrap a result in this to have it kept only briefly: it can be shown, but it is
    incomplete and a better one may be there soon. The caller gets the plain result."""

    def __init__(self, result, seconds: float = BRIEF_SECONDS):
        self.result = result
        self.seconds = seconds


def keep(seconds: float, entries: int = 16):
    """Keep a function's result per set of arguments for `seconds`, at most `entries` of them
    (the oldest goes first). Requests that arrive while a result is being made wait for it
    instead of making it again. A failure is remembered for FAILURE_SECONDS only: long enough
    that a source that is down is not asked by every visitor, one after the other."""

    def decorate(function):
        # arguments -> (until when, result, error); the error is None if it worked
        kept: dict[tuple, tuple[float, object, Exception | None]] = {}
        busy: dict[tuple, threading.Lock] = {}  # one lock per arguments, so 30 days of
        guard = threading.Lock()  # savings do not wait for 90; `guard` protects both dicts

        @wraps(function)
        def wrapper(*args):
            with guard:
                lock = busy.setdefault(args, threading.Lock())
            with lock:
                with guard:
                    found = kept.get(args)
                if found and now() < found[0]:
                    if found[2] is not None:
                        raise found[2].with_traceback(None)
                    return found[1]
                result, error, lasts = None, None, seconds
                try:
                    result = function(*args)
                except Exception as err:
                    error, lasts = err, FAILURE_SECONDS
                if isinstance(result, Briefly):
                    result, lasts = result.result, min(seconds, result.seconds)
                with guard:
                    kept.pop(args, None)  # put it at the end: it is the newest now
                    kept[args] = (now() + lasts, result, error)
                    while len(kept) > entries:
                        oldest = next(iter(kept))
                        del kept[oldest]
                        busy.pop(oldest, None)
                if error is not None:
                    raise error
                return result

        def clear() -> None:
            with guard:
                kept.clear()

        wrapper.clear = clear
        return wrapper

    return decorate
