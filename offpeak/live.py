"""Loading what the pages show: the database first, the APIs for what is missing.

Shared by the Streamlit app (app/data.py) and the web API (server/api.py), so both always show
the same. Nothing is kept in memory here: each of them keeps results in its own way.

`engine` is the database (offpeak/db.py), or None without one: then the APIs are asked
directly. With `store`, what was fetched is written to the database for the next visitor (the
Streamlit app does this). The web API only reads, so it passes store=False.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pandas as pd
from sqlalchemy import Engine

from offpeak import cockpit, components, db, savings
from offpeak.analysis import covers_days, hourly
from offpeak.config import MARKET_TZ
from offpeak.forecast import load_model
from offpeak.forecast.outlook import quick_outlook, still_ahead
from offpeak.load import measured
from offpeak.markets import energy_charts
from offpeak.models import Site
from offpeak.sites import DEMO_SITE, site_for
from offpeak.tariffs import tariff_for
from offpeak.timeutils import day_slots, market_today
from offpeak.weather import open_meteo
from offpeak.weather.outlook import generation

WEATHER_MAX_AGE = timedelta(hours=6)  # older stored forecasts are refreshed from the API

MEASURED_YEARS = 4  # how far back a home's measurements are read
OUTLOOK_HISTORY_DAYS = 15  # published days price_outlook loads

Prices = tuple[pd.DataFrame, datetime, str]  # the table, when loaded, "database" or "API"


def _store_quietly(write) -> None:
    """Fetch-on-view writes are a bonus; a failed write must never break the page."""
    try:
        write()
    except Exception as err:
        print(f"offpeak: could not store fetched data: {err}")


# ── The market: the same for everyone ────────────────────────────────────────


def load_prices(
    engine: Engine | None, start: date, end: date, store: bool = True, partial: bool = False
) -> Prices:
    """Prices for market days start..end: (table, when loaded, 'database' or 'API').

    The API is asked if any day is missing in the database. With `partial`, the stored days
    are returned if it then fails or has nothing: one missing day does not hide the others."""
    stored = None
    first = day_slots(start, MARKET_TZ)[0]
    after = day_slots(end, MARKET_TZ)[-1] + timedelta(minutes=15)
    if engine is not None:
        try:
            stored = db.read_prices(engine, DEMO_SITE.zone, first, after)
        except Exception as err:
            print(f"offpeak: database read failed, using the API: {err}")
        else:
            # history before October 2025 is hourly, so count hours per day, not slots
            if covers_days(stored, start, end, MARKET_TZ):
                return stored, datetime.now(UTC), "database"
    try:
        fetched = energy_charts.fetch_day_ahead(DEMO_SITE.zone, start, end)
    except Exception as err:
        if not partial or stored is None or stored.empty:
            raise
        print(f"offpeak: only the stored prices, the source is down: {err!r}")
        return stored, datetime.now(UTC), "database"
    if partial and fetched.empty and stored is not None and not stored.empty:
        return stored, datetime.now(UTC), "database"
    if store and engine is not None and not fetched.empty:
        _store_quietly(lambda: db.upsert_prices(engine, fetched, DEMO_SITE.zone))
    return fetched, datetime.now(UTC), "API"


def price_drivers(
    engine: Engine | None,
    start: date,
    end: date,
    store: bool = True,
    timeout: float | None = None,
) -> pd.DataFrame | None:
    """Wind, sun and temperature as forecast 1..7 days before each hour, for the price model.

    From the database, which the daily job keeps up to date. If the stored days do not reach
    far enough ahead, only the recent days are fetched again; if the history is missing (the
    first time), the whole range is fetched once. None if nothing can be had: the forecast
    then runs without weather. `timeout` is for a visitor who should not wait the usual 30 s."""
    from offpeak.jobs.ingest_drivers import DAYS_BACK
    from offpeak.weather.price_drivers import fetch_drivers

    first = pd.Timestamp(start, tz="UTC")
    after = pd.Timestamp(end, tz="UTC") + timedelta(days=1)
    stored = pd.DataFrame()
    if engine is not None:
        try:
            stored = db.read_drivers(engine, first, after)
        except Exception as err:  # e.g. migration 004 not applied yet
            print(f"offpeak: cannot read weather_drivers: {err}")
    has_history = not stored.empty and stored.index.min() <= first + timedelta(days=3)
    if has_history and stored.index.max() >= after - timedelta(days=2):
        return stored
    fetch_from = market_today() - timedelta(days=DAYS_BACK) if has_history else start
    try:
        wait = {} if timeout is None else {"timeout": timeout}
        fetched = fetch_drivers(fetch_from, end, **wait)
    except Exception as err:
        print(f"offpeak: price drivers unavailable: {err}")
        return stored if has_history else None
    if store and engine is not None:
        _store_quietly(lambda: db.upsert_drivers(engine, fetched))
    if not has_history:
        return fetched
    return pd.concat([stored[stored.index < fetched.index.min()], fetched])


def price_outlook(
    engine: Engine | None, today: date, prices: Callable[[date, date], Prices]
) -> tuple[pd.Series, pd.DataFrame] | None:
    """Hourly spot history of the last two weeks (ct/kWh) and the outlook for the days after
    the published ones: the stored one from the forecast job, or a quick one from simple rules
    if none is stored. None if there are no prices or too few. `prices` loads the prices of a
    range of days; the caller gives its own, which keeps them for a while."""
    loaded, _, _ = prices(today - timedelta(days=OUTLOOK_HISTORY_DAYS), today + timedelta(days=1))
    if loaded.empty:
        return None
    history = hourly(loaded, MARKET_TZ).set_index("ts")["ct"]
    if engine is not None:
        try:
            stored = db.read_outlook(engine)
        except Exception as err:  # e.g. migration 005 not applied yet
            print(f"offpeak: cannot read price_outlook: {err}")
        else:
            ahead = still_ahead(stored, history.index.max(), MARKET_TZ)
            if not ahead.empty:
                return history, ahead
    # nothing stored: a quick outlook from ten weeks of prices, never stored (the job's is better)
    longer, _, _ = prices(today - timedelta(days=70), today + timedelta(days=1))
    try:
        out = quick_outlook(hourly(longer, MARKET_TZ).set_index("ts")["ct"], MARKET_TZ)
    except ValueError:  # too little history
        return None
    # The simple rules copy an earlier day. If that day is missing in the history, they have
    # nothing to say about the day ahead: leave it out, the pages cannot draw it.
    complete = out["p50"].notna().groupby(out["day"]).transform("all")
    out = out[complete].reset_index(drop=True)
    return None if out.empty else (history, out)


# ── A site: its weather, its components, its plan ────────────────────────────


def weather_week(
    engine: Engine | None, here: Site, days: int = 7, store: bool = True
) -> tuple[pd.DataFrame | None, datetime, str | None, str]:
    """The forecast for a site from today 00:00 (German time): (table or None, forecast time,
    error, 'database' or 'API')."""
    now = datetime.now(UTC)
    start = day_slots(market_today(), MARKET_TZ)[0]
    stored, run_at = None, None
    if engine is not None:
        try:
            stored, run_at = db.read_latest_weather(
                engine, here.id, start, start + timedelta(days=days)
            )
        except Exception as err:
            print(f"offpeak: database read failed, using the API: {err}")
        else:
            if run_at is not None and now - run_at < WEATHER_MAX_AGE:
                return stored, run_at, None, "database"
    try:
        # 15 s: Open-Meteo is sometimes slow, and this runs only when nothing fresh is stored
        fetched = open_meteo.fetch_weather(here, days=days, timeout=15)
    except Exception as err:  # shown on the page as a designed state, never as a traceback
        if stored is not None and not stored.empty:  # an older forecast beats none
            print(f"offpeak: weather API failed, using the forecast from {run_at}: {err}")
            return stored, run_at, None, "database"
        return None, now, str(err), "API"
    if store and engine is not None:
        _store_quietly(lambda: db.upsert_weather(engine, fetched, here.id, now))
    # The API's day starts at midnight UTC, one or two hours after the German day did. An
    # older stored forecast still has those first hours: keep them, so the site view does not
    # fall back to its demo curve there (it showed wind power on a calm night).
    if stored is not None and not stored.empty and not fetched.empty:
        earlier = stored[stored["ts"] < fetched["ts"].min()]
        fetched = pd.concat([earlier, fetched], ignore_index=True)
    return fetched, now, None, "API"


# The next two are for the web API. The Streamlit app has its own versions in app/data.py,
# because there a visitor's changes can also live in their browser tab.


def saved_components(engine: Engine | None, role: str) -> tuple[list[components.Component], str]:
    """The role's saved components and where they come from: 'database', 'demo' (nothing saved
    yet, or no database) or 'unavailable' (the database failed: the demo site steps in)."""
    demo = [replace(c) for c in components.DEFAULTS[role]]
    if engine is None:
        return demo, "demo"
    try:
        rows = db.read_components(engine, site_for(role).id, role)
    except Exception as err:
        print(f"offpeak: cannot read site_components: {err}")
        return demo, "unavailable"
    return ([components.Component(**r) for r in rows], "database") if rows else (demo, "demo")


def saved_machines(engine: Engine | None, role: str, comps) -> tuple[list[dict], str]:
    """The role's saved cockpit machines ('database'), or the site's flexible components if
    none were ever saved ('site') or the database failed ('unavailable')."""
    if engine is None:
        return cockpit.site_machines(comps), "site"
    try:
        saved = db.read_machines(engine, site_for(role).id, role)
    except Exception as err:
        print(f"offpeak: cannot read cockpit_machines: {err}")
        return cockpit.site_machines(comps), "unavailable"
    if saved is None:
        return cockpit.site_machines(comps), "site"
    return cockpit.clean_machines(saved), "database"


def hours_ahead(
    outlook, week: pd.DataFrame | None, comps, role: str, load: dict | None = None
) -> tuple[dict, int] | None:
    """The coming 7 days hour by hour (offpeak/cockpit.py: horizon) and the index of the
    current hour. `outlook` is what price_outlook returned, `week` the site's weather; without
    it the plan counts no own power and says so in "weather_missing". `load` is the home's own
    expected consumption (expected_load), None for the components' base load. Returns None if
    the price of this hour is not known.

    horizon counts in whole days from midnight, so there may be no gap: after one, every hour
    would get the name of an earlier day. An hour that is over gets the price before it (only
    its place matters now); at an hour to come without a price the plan ends."""
    history, forecast = outlook
    now = pd.Timestamp(datetime.now(UTC)).floor("h")
    expected = pd.date_range(day_slots(market_today(), MARKET_TZ)[0], periods=8 * 24, freq="h")
    missing = expected.difference(history.index.union(pd.DatetimeIndex(forecast["ts"])))
    if now in missing or history.empty:
        return None
    over, to_come = missing[missing < now], missing[missing > now]
    if len(over):
        filled = history.reindex(history.index.union(over)).ffill().bfill()
        history = pd.concat([history, filled[over]]).sort_index()
    if len(to_come):
        history = history[history.index < to_come[0]]
        forecast = forecast[forecast["ts"] < to_come[0]]
    assets, _ = components.site_model(comps)
    weather_missing = week is None or week.empty
    if weather_missing:
        gen = pd.DataFrame({"ts": pd.DatetimeIndex([], tz="UTC"), "pv_kw": [], "wind_kw": []})
    else:
        gen = generation(week, assets.pv_kwp, assets.turbine_kw * assets.turbines)
    hours = cockpit.horizon(
        history,
        forecast,
        gen,
        base_kw=load or assets.cold_store_kw,
        tariff=tariff_for(role, comps),
        tz=MARKET_TZ,
        today=market_today(),
        battery_kwh=assets.battery_kwh,
        battery_kw=assets.battery_kw,
    )
    hours["weather_missing"] = weather_missing
    return hours, hours["t"].index(int(now.timestamp()))


# ── A home's own measurements ────────────────────────────────────────────────


def stamp(slots: pd.DataFrame) -> tuple:
    """What a kept result based on measurements depends on: new or deleted ones change it."""
    sums = slots.select_dtypes("number").sum()  # solar, consumption, grid, battery
    return (len(slots), slots["ts"].max(), *(round(float(x), 3) for x in sums))


def has_measured_day(slots: pd.DataFrame) -> bool:
    """Whether there is a full measured day before today, so real days can be replayed."""
    return measured.last_full_day(slots, MARKET_TZ, market_today()) is not None


def read_measurements(engine: Engine, role: str, today: date) -> pd.DataFrame:
    """The measurements of the role's site (15-minute slots) of the last years."""
    end = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    start = end - timedelta(days=365 * MEASURED_YEARS)
    return db.read_measurements(engine, site_for(role).id, role, start, end)


def load_forecast(slots: pd.DataFrame) -> tuple[pd.DataFrame, int] | None:
    """The home's consumption for the 7 days after its last measured day (kW per hour) and
    how many days it learned from. None with less than four weeks of measurements."""
    days = 0 if slots.empty else slots["ts"].dt.tz_convert(MARKET_TZ).dt.date.nunique()
    if days < load_model.MIN_DAYS + 1:
        return None
    try:
        history = load_model.hourly_load(slots)
        model = load_model.LoadModel().fit(history)
        return model.predict(history), len(load_model.daily_matrix(history))
    except ValueError as err:  # days without a consumption value do not count for the model
        print(f"offpeak: no consumption forecast: {err}")
        return None


def forecast_reaches_today(slots: pd.DataFrame) -> bool:
    """The forecast covers 7 days past the last measurement; older than that, it is useless."""
    last = slots["ts"].max().tz_convert(MARKET_TZ).date()
    return last + timedelta(days=7) >= market_today()


def expected_load(
    slots: pd.DataFrame, comps, n_days: int, forecast: pd.DataFrame | None
) -> dict[date, list[float]] | None:
    """The home's own expected consumption for the `n_days` days from today, per day 24 hourly
    kW without the devices the plan moves (offpeak/load/measured.py)."""
    days = [market_today() + timedelta(days=i) for i in range(n_days)]
    return measured.expected_load(slots, components.site_model(comps)[1], MARKET_TZ, days, forecast)


# ── What the plan would have saved ───────────────────────────────────────────


def savings_replay(
    prices: Callable[[date, date], Prices],
    archive: Callable[[date, date], pd.DataFrame],
    comps,
    role: str,
    end: date,
    n_days: int,
    slots: pd.DataFrame | None = None,
) -> list[dict]:
    """Replay the last `n_days` days up to `end` with their real prices: what the usual times
    cost and what the plan would have cost (offpeak/savings.py).

    With measurements (`slots`) a home's last `n_days` measured days are replayed, with their
    real consumption, solar power and battery. These can end before `end`, on the last day the
    home uploaded. Else the site is simulated with the weather that was measured. `prices` and
    `archive` (that weather) load a range of days; the caller gives its own, which keep them."""
    tariff = tariff_for(role, comps)
    if slots is not None:
        days = [d for d in measured.full_days(slots, MARKET_TZ) if d <= end][-n_days:]
        if not days:
            return []
        loaded, _, _ = prices(days[0], days[-1])
        return savings.replay_measured(loaded, slots, comps, tariff, MARKET_TZ, days)
    days = [end - timedelta(days=i) for i in reversed(range(n_days))]
    loaded, _, _ = prices(days[0], end)
    return savings.replay(loaded, archive(days[0], end), comps, tariff, MARKET_TZ, days)
