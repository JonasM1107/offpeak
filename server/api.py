"""The read-only API: one endpoint per page, with what the page draws as JSON.

Two kinds of answers:

- SHARED (/api/prices): market prices, the same for everyone and public anyway. Open, and kept
  at Vercel's edge, so most visitors never reach this code.
- OWN (everything else): needs a sign-in and is never kept on the way. The edge does not look
  at cookies, so it would hand one account's answer to the next visitor. /api/weather,
  /api/dashboard and /api/savings are about the signed-in role's site. /api/outlook is the same
  for every account, but it is our own forecast, which the app shows only after signing in.

Nothing here writes to the database (store=False): only the jobs, the Streamlit app and the
sign-in (server/signin.py) do.
Results are kept in memory (server/cache.py), like the Streamlit app keeps them.
"""

import math
from datetime import date, timedelta

import pandas as pd
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from offpeak import components, dashboard, db, http, live, roles, savings
from offpeak.analysis import covers_days, day_detail, hourly_payload
from offpeak.config import (
    ENERGY_CHARTS_ATTRIBUTION,
    MARKET_TZ,
    OPEN_METEO_ATTRIBUTION,
    OPEN_METEO_MODEL,
)
from offpeak.forecast.outlook import page_payload
from offpeak.sites import DEMO_CITY, site_for
from offpeak.timeutils import day_slots, market_today
from offpeak.weather import open_meteo
from offpeak.weather.outlook import daily_outlook, generation, view_payload
from server.cache import BRIEF_SECONDS, FAILURE_SECONDS, Briefly, keep
from server.session import Role

# A visitor is waiting: one quick retry and at most 8 s per answer (like app/data.py)
http.retries = 1
http.timeout_s = 8
ARCHIVE_TIMEOUT_S = 15  # up to 90 days of hourly weather in one answer

OWN = "private, no-store"

PERIODS = (30, 90)  # days the Savings page offers
MEASURED_PERIODS = (30, 90, 365)  # and a home with measurements

NO_PRICES = "Prices could not be loaded right now. Please try again in a few minutes."
NO_WEATHER = "The weather forecast is not available right now. Please try again later."
NO_REPLAY = "Past prices or weather could not be loaded right now. Please try again later."

router = APIRouter(prefix="/api")


def _plain(value):
    """`value` with every missing number (NaN) as null: JSON has no NaN, and a gap in the
    weather must not break the whole answer."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def answer(payload: dict, cache: str) -> JSONResponse:
    return JSONResponse(_plain(payload), headers={"Cache-Control": cache})


def shared_until_midnight(today: date, now: pd.Timestamp) -> str:
    """How long the edge may keep an open answer. Fresh for 5 minutes (s-maxage), then it hands
    out the old one while it fetches a new one (stale-while-revalidate), and for up to 6 hours
    if we answer with an error (stale-if-error). Browsers always ask again (max-age=0).
    Tomorrow's prices so show up a few minutes after they are published. All of it ends at
    midnight German time: what the answer calls "today" is then yesterday. today is the date the
    answer was made for, which can already be over if it took a while."""
    midnight = day_slots(today + timedelta(days=1), MARKET_TZ)[0]
    left = max(1, int((midnight - now).total_seconds()))
    fresh = min(300, left)
    return (
        f"public, max-age=0, s-maxage={fresh}, "
        f"stale-while-revalidate={min(300, left - fresh)}, "
        f"stale-if-error={min(21600, left - fresh)}"
    )


def unavailable(message: str, err: Exception | None = None) -> HTTPException:
    """503 with a message for the visitor. The reason goes to the log only."""
    if err is not None:
        print(f"offpeak: {message} {err!r}")
    return HTTPException(503, message)


@keep(60)
def connected(url: str):
    """The database, if it answers. If not, that is remembered (server/cache.py): one page
    reads several tables, and waiting for each of them would take half a minute."""
    found = db.get_engine(url)
    db.ping(found)
    return found


def engine():
    """The database, or None without one or while it is down: then the sources are asked."""
    url = db.database_url()
    if not url:
        return None
    try:
        return connected(url)
    except Exception as err:
        print(f"offpeak: the database does not answer: {err.__class__.__name__}")
        return None


def _database_down() -> bool:
    return bool(db.database_url()) and engine() is None


def _for_now(result) -> Briefly:
    """A stand-in for something better: kept 5 minutes, or half a minute if it is only there
    because the database is down."""
    return Briefly(result, FAILURE_SECONDS if _database_down() else BRIEF_SECONDS)


# ── Loading, kept in memory ──────────────────────────────────────────────────
# The same times as in app/data.py. Dates are arguments, so a new day is loaded at midnight.


@keep(300)
def prices(start: date, end: date) -> live.Prices:
    """Kept 5 minutes: today's and tomorrow's prices can still arrive. Until tomorrow is
    published, a range that ends tomorrow is never complete in the database, so the source is
    asked; if it is down, the stored days are still worth showing (partial)."""
    return live.load_prices(engine(), start, end, store=False, partial=True)


@keep(6 * 3600)
def past_prices(start: date, end: date) -> live.Prices:
    """Days that are over do not change, so they are kept for hours. An empty answer can only
    be a mistake of the source: it raises, so that it is tried again soon. With a day missing
    they are kept only briefly."""
    found = live.load_prices(engine(), start, end, store=False, partial=True)
    if found[0].empty:
        raise LookupError("no past prices")
    return found if covers_days(found[0], start, end, MARKET_TZ) else Briefly(found)


@keep(900)
def _price_outlook(today: date, published_until: pd.Timestamp | None):
    found = live.price_outlook(engine(), today, prices)
    # only the outlook stored by the forecast job says when it was made; without it this is the
    # quick one, and with a database the better one should be back soon
    if db.database_url() and (found is None or "made_at" not in found[1]):
        return _for_now(found)
    return found


def price_outlook(today: date):
    """The outlook, made again as soon as newer prices are out: tomorrow then has real prices
    and is no longer an estimate."""
    recent, _, _ = prices(
        today - timedelta(days=live.OUTLOOK_HISTORY_DAYS), today + timedelta(days=1)
    )
    return _price_outlook(today, None if recent.empty else recent["ts"].max())


@keep(3 * 3600)
def price_drivers(start: date, end: date) -> pd.DataFrame:
    """Raises if there is nothing, so that it is tried again soon."""
    found = live.price_drivers(engine(), start, end, store=False, timeout=http.timeout_s)
    if found is None:
        raise LookupError("no weather for the outlook")
    # stored rows that end too early are what is left when the source is down
    enough = found.index.max() >= pd.Timestamp(end, tz="UTC") - timedelta(days=1)
    return found if enough else _for_now(found)


@keep(600)
def weather_week(role: str, today: date):
    """The site's forecast and when it was made. Raises if there is none, so that it is
    tried again soon. `today` is only there to load again after midnight."""
    week, made_at, error, _ = live.weather_week(engine(), site_for(role), store=False)
    if week is None or week.empty:
        raise LookupError(error or "empty forecast")
    return week, made_at


@keep(6 * 3600)
def solar_check(role: str, today: date) -> pd.DataFrame:
    return open_meteo.fetch_solar_check(site_for(role), 7, timeout=http.timeout_s)


@keep(12 * 3600)
def archive_weather(role: str, start: date, end: date) -> pd.DataFrame:
    found = open_meteo.fetch_archive(site_for(role), start, end, timeout=ARCHIVE_TIMEOUT_S)
    if found.empty:
        raise LookupError("no past weather")
    return found


@keep(600)
def _measurements(role: str, today: date) -> pd.DataFrame:
    return live.read_measurements(engine(), role, today)


def measurements(role: str, today: date) -> tuple[pd.DataFrame, str]:
    """The home's own measurements and where they come from: 'database', 'none' (a business, or
    nothing uploaded) or 'unavailable' (they cannot be read right now). Without any the savings
    are a simulated example, and the answer says so."""
    if role != "home" or not db.database_url():
        return pd.DataFrame(), "none"
    if engine() is None:
        return pd.DataFrame(), "unavailable"
    try:
        slots = _measurements(role, today)
    except Exception as err:  # e.g. migration 007 not run yet
        print(f"offpeak: cannot read site_measurements: {err!r}")
        return pd.DataFrame(), "unavailable"
    return slots, "none" if slots.empty else "database"


def _setup(comps) -> tuple:
    """The components in a form that can be compared, for results that depend on them."""
    return tuple((c.id, c.kind, c.name, tuple(sorted(c.params.items())), c.profile) for c in comps)


def _components(setup: tuple) -> list[components.Component]:
    return [components.Component(i, k, n, dict(p), prof) for i, k, n, p, prof in setup]


@keep(12 * 3600)
def replay(role: str, today: date, n_days: int, setup: tuple, stamp: tuple | None) -> list[dict]:
    """The savings replay up to yesterday. A changed site (`setup`) or new measurements
    (`stamp`, None for a simulated site) are replayed again. Raises if no day could be
    replayed, so that it is tried again soon."""
    complete = []

    def past(start: date, end: date) -> live.Prices:
        found = past_prices(start, end)
        complete.append(covers_days(found[0], start, end, MARKET_TZ))
        return found

    days = live.savings_replay(
        past,
        lambda start, end: archive_weather(role, start, end),
        _components(setup),
        role,
        today - timedelta(days=1),
        n_days,
        None if stamp is None else measurements(role, today)[0],
    )
    if not days:
        raise LookupError("no day with full prices and weather")
    return days if all(complete) else Briefly(days)


@keep(6 * 3600)
def _expected_load(role: str, today: date, setup: tuple, stamp: tuple) -> dict | None:
    slots, _ = measurements(role, today)
    if slots.empty:  # gone since the caller looked
        return Briefly(None)
    found = live.load_forecast(slots) if live.forecast_reaches_today(slots) else None
    return live.expected_load(slots, _components(setup), 7, found[0] if found else None)


def expected_load(role: str, today: date, comps) -> dict | None:
    """What the home itself will use, hour by hour, learned from its measurements. None without
    any: the base load of its components counts then."""
    slots, _ = measurements(role, today)
    if slots.empty:
        return None
    return _expected_load(role, today, _setup(comps), live.stamp(slots))


def site_components(role: str) -> tuple[list[components.Component], str]:
    """Not kept: a change made in the Streamlit app shows at once."""
    comps, source = live.saved_components(engine(), role)
    return comps, _said_honestly(source)


def _said_honestly(source: str) -> str:
    """'unavailable' instead of 'demo' or 'site' if there is a database but it is down: the
    page must be able to say that these are not the visitor's own numbers."""
    return "unavailable" if _database_down() else source


def forget() -> None:
    """Drop everything kept (the tests start each test with this)."""
    for kept in (
        connected,
        prices,
        past_prices,
        _price_outlook,
        price_drivers,
        weather_week,
        solar_check,
        archive_weather,
        _measurements,
        replay,
        _expected_load,
    ):
        kept.clear()


def _site(role: str, source: str) -> dict:
    """The site for the page's header, and where its components and measurements come from."""
    here = site_for(role)
    return {
        "name": here.name,
        "city": DEMO_CITY,
        "zone": here.zone,
        "components_from": source,
        "measurements_from": measurements(role, market_today())[1],
    }


# ── The market: prices are open, our outlook needs a sign-in ─────────────────


@router.get("/prices")
def get_prices() -> JSONResponse:
    """Power page: two years of hourly prices, and today and tomorrow slot by slot (tomorrow
    is null until about 13:00)."""
    today = market_today()
    try:
        past, _, _ = past_prices(today - timedelta(days=729), today - timedelta(days=1))
        both, _, _ = prices(today, today + timedelta(days=1))
    except Exception as err:
        raise unavailable(NO_PRICES, err) from err
    local_day = both["ts"].dt.tz_convert(MARKET_TZ).dt.date
    now, tomorrow = both[local_day == today], both[local_day > today]
    if now.empty:  # today's prices are out since yesterday: without them something is wrong
        raise unavailable(NO_PRICES)
    history = pd.concat([past, now], ignore_index=True)
    return answer(
        {
            "prices": hourly_payload(history),
            "days": [day_detail(now), day_detail(tomorrow)],
            "today": str(today),  # the date of days[0], so a page can notice an old answer
            "credits": ENERGY_CHARTS_ATTRIBUTION,
        },
        shared_until_midnight(today, pd.Timestamp.now(MARKET_TZ)),
    )


@router.get("/outlook")
def get_outlook(role: Role) -> JSONResponse:
    """Price outlook page: the days after the published prices, with a likely range. `role` is
    not used: asking for it is what makes the sign-in necessary."""
    today = market_today()
    try:
        found = price_outlook(today)
    except Exception as err:
        raise unavailable(NO_PRICES, err) from err
    if found is None:
        raise unavailable(NO_PRICES)
    history, out = found
    # the weather behind each day's short reason; without it the reason is null
    try:
        drivers = price_drivers(today, today + timedelta(days=8))
    except Exception as err:
        print(f"offpeak: outlook without weather reasons: {err!r}")
        drivers = None
    payload = page_payload(history, out, MARKET_TZ, drivers)
    payload["credits"] = f"{ENERGY_CHARTS_ATTRIBUTION} · {OPEN_METEO_ATTRIBUTION}"
    return answer(payload, OWN)


# ── The signed-in role's own site ────────────────────────────────────────────


@router.get("/weather")
def get_weather(role: Role) -> JSONResponse:
    """Weather & solar page: 7 days of weather, the site's solar and wind power, and how good
    the last solar forecasts were (empty if that check is not available)."""
    today = market_today()
    try:
        week, made_at = weather_week(role, today)
    except Exception as err:
        raise unavailable(NO_WEATHER, err) from err
    try:
        check = solar_check(role, today)
    except Exception as err:
        print(f"offpeak: solar check unavailable: {err!r}")
        check = None
    comps, source = site_components(role)
    assets, _ = components.site_model(comps)
    pv_kwp, wind_kw = assets.pv_kwp, assets.turbine_kw * assets.turbines
    gen = generation(week, pv_kwp, wind_kw)
    days = daily_outlook(week, gen, MARKET_TZ)
    days = days[days["date"] >= today].head(7).reset_index(drop=True)
    payload = view_payload(week, gen, days, check, pv_kwp, MARKET_TZ)
    if payload["accuracy"] is None:  # the view needs the block; show an empty comparison
        payload["accuracy"] = {
            "days": [],
            "summary": {},
            "hourly": {"t": [], "day": [], "forecast_kw": [], "measured_kw": []},
        }
    payload["meta"] = {
        "pv_kwp": round(pv_kwp, 1),
        "wind_kw": round(wind_kw, 1),
        "model": OPEN_METEO_MODEL,
        "fetched_t": int(made_at.timestamp()),  # the page shows it in local time
    }
    payload["site"] = _site(role, source)
    payload["credits"] = OPEN_METEO_ATTRIBUTION
    return answer(payload, OWN)


@router.get("/dashboard")
def get_dashboard(role: Role) -> JSONResponse:
    """Dashboard: what to do now, what is next and what it brings.

    What the last 30 days saved is not in here ("saved" is null, "saved_state" "running"):
    replaying them takes seconds, so the page asks /api/savings for it and fills in that card."""
    today = market_today()
    try:
        found = price_outlook(today)
    except Exception as err:
        raise unavailable(NO_PRICES, err) from err
    try:
        week, _ = weather_week(role, today)
    except Exception as err:  # the plan then works on prices alone and says so
        print(f"offpeak: dashboard without weather: {err!r}")
        week = None
    comps, source = site_components(role)
    ahead = (
        live.hours_ahead(found, week, comps, role, expected_load(role, today, comps))
        if found
        else None
    )
    if ahead is None:
        raise unavailable(NO_PRICES)
    machines, machines_source = live.saved_machines(engine(), role, comps)
    payload = dashboard.payload(*ahead, machines, None)
    payload |= {
        "saved_state": "running",
        "saved_measured": live.has_measured_day(measurements(role, today)[0]),
        "words": roles.words(role),
        "shift": roles.SHIFT[role],
        "site": _site(role, source) | {"machines_from": _said_honestly(machines_source)},
        "credits": f"{ENERGY_CHARTS_ATTRIBUTION} · {OPEN_METEO_ATTRIBUTION}",
    }
    return answer(payload, OWN)


@router.get("/savings")
def get_savings(role: Role, days: str = "30") -> JSONResponse:
    """Savings page: the last 30 or 90 days replayed, day by day, and their totals. A home with
    measurements ("measured") gets its last measured days, also a whole year of them."""
    today = market_today()
    slots, slots_from = measurements(role, today)
    measured = live.has_measured_day(slots)
    periods = MEASURED_PERIODS if measured else PERIODS
    if days == "365" and slots_from == "unavailable":
        raise unavailable(NO_REPLAY)
    if days not in {str(p) for p in periods}:
        raise HTTPException(
            422, f"Choose {', '.join(map(str, periods[:-1]))} or {periods[-1]} days."
        )
    comps, source = site_components(role)
    about = {"words": roles.words(role), "site": _site(role, source), "measured": measured}
    if not components.site_model(comps)[1]:  # nothing whose start can move
        return answer(
            about | {"days": [], "summary": savings.summary([]), "nothing_to_plan": True},
            OWN,
        )
    try:
        replayed = replay(
            role, today, int(days), _setup(comps), live.stamp(slots) if measured else None
        )
    except Exception as err:
        raise unavailable(NO_REPLAY, err) from err
    return answer(
        about
        | {
            "days": replayed,
            "summary": savings.summary(replayed),
            "nothing_to_plan": False,
        },
        OWN,
    )
