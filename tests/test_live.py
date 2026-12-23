"""Loading prices, weather and the outlook (offpeak/live.py): the database first, the APIs for
what is missing. The Streamlit pages test the same functions through app/data.py; here is
what the web API needs on top: loading without ever writing, and each source failing."""

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from offpeak import components, db, live
from offpeak.markets import energy_charts
from offpeak.sites import DEMO_SITE
from offpeak.timeutils import day_slots, market_today
from offpeak.weather import open_meteo

TZ = "Europe/Berlin"


def hourly_prices(start, end) -> pd.DataFrame:
    slots = day_slots(start, TZ)[0], day_slots(end, TZ)[-1]
    ts = pd.date_range(*slots, freq="h")
    return pd.DataFrame(
        {"ts": ts, "eur_mwh": 80.0, "resolution_min": 60, "source": "energy-charts"}
    )


def week_of_weather() -> pd.DataFrame:
    ts = pd.date_range(day_slots(market_today(), TZ)[0], periods=7 * 24, freq="h")
    values = {c: 1.0 for c in db.WEATHER_COLUMNS}
    return pd.DataFrame({"ts": ts, **values})


def no_api(*args, **kwargs):
    raise AssertionError("the API must not be asked")


def test_prices_in_the_database_are_used_without_asking_the_api(engine, monkeypatch):
    today = market_today()
    db.upsert_prices(engine, hourly_prices(today, today), DEMO_SITE.zone)
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", no_api)
    table, _, source = live.load_prices(engine, today, today)
    assert source == "database" and len(table) >= 23


def test_missing_prices_come_from_the_api_and_are_stored_only_if_asked(engine, monkeypatch):
    today = market_today()
    monkeypatch.setattr(
        energy_charts, "fetch_day_ahead", lambda zone, start, end: hourly_prices(start, end)
    )
    first, after = day_slots(today, TZ)[0], day_slots(today, TZ)[-1]

    _, _, source = live.load_prices(engine, today, today, store=False)
    assert source == "API"
    assert db.read_prices(engine, DEMO_SITE.zone, first, after).empty

    live.load_prices(engine, today, today)
    assert not db.read_prices(engine, DEMO_SITE.zone, first, after).empty


def test_missing_weather_is_not_stored_when_only_reading(engine, monkeypatch):
    monkeypatch.setattr(
        open_meteo, "fetch_weather", lambda site, days=7, timeout=None: week_of_weather()
    )
    table, _, error, source = live.weather_week(engine, DEMO_SITE, store=False)
    assert source == "API" and error is None and not table.empty
    start = day_slots(market_today(), TZ)[0]
    stored, _ = db.read_latest_weather(engine, DEMO_SITE.id, start, start + timedelta(days=7))
    assert stored.empty


def test_an_old_stored_forecast_beats_none_when_the_api_is_down(engine, monkeypatch):
    old = datetime.now(UTC) - timedelta(hours=9)
    db.upsert_weather(engine, week_of_weather(), DEMO_SITE.id, old)

    def down(*args, **kwargs):
        raise ConnectionError("Open-Meteo is down")

    monkeypatch.setattr(open_meteo, "fetch_weather", down)
    table, run_at, error, source = live.weather_week(engine, DEMO_SITE, store=False)
    assert source == "database" and error is None and not table.empty
    assert abs(run_at - old) < timedelta(seconds=1)


def test_without_database_and_api_the_weather_says_why(monkeypatch):
    def down(*args, **kwargs):
        raise ConnectionError("Open-Meteo is down")

    monkeypatch.setattr(open_meteo, "fetch_weather", down)
    table, _, error, _ = live.weather_week(None, DEMO_SITE)
    assert table is None and "down" in error


def test_the_quick_outlook_leaves_out_a_day_it_knows_nothing_about():
    """Its simple rules copy an earlier day; with that day missing there was an outlook full of
    gaps, and the page crashed on it."""
    from offpeak.forecast.outlook import page_payload

    today = market_today()

    def with_gap(start, end):
        found = hourly_prices(start, min(end, today))
        found["eur_mwh"] += found["ts"].dt.hour  # not all the same, so there is a cheap block
        gap = found["ts"].dt.tz_convert(TZ).dt.date == today - timedelta(days=5)
        return found[~gap], datetime.now(UTC), "database"

    history, out = live.price_outlook(None, today, with_gap)
    assert out["p50"].notna().all()
    assert 0 < out["day"].nunique() < 6
    assert page_payload(history, out, TZ)["days"]


# ── The site of a role ───────────────────────────────────────────────────────


def test_a_site_nobody_changed_shows_the_demo_components(engine):
    comps, source = live.saved_components(engine, "home")
    assert source == "demo"
    assert [c.id for c in comps] == [c.id for c in components.DEFAULTS["home"]]


def test_each_role_reads_only_its_own_components(engine):
    pv = components.DEFAULTS["business"][0]
    row = {"id": "mine", "kind": pv.kind, "name": "Only for the business", "params": pv.params}
    db.save_components(engine, 1, [row], "business")
    comps, source = live.saved_components(engine, "business")
    assert source == "database" and [c.name for c in comps] == ["Only for the business"]
    assert "Only for the business" not in [c.name for c in live.saved_components(engine, "home")[0]]


def test_a_database_that_fails_is_said_and_the_demo_site_steps_in(monkeypatch):
    def down(*args, **kwargs):
        raise ConnectionError("no database")

    monkeypatch.setattr(db, "read_components", down)
    monkeypatch.setattr(db, "read_machines", down)
    comps, source = live.saved_components(object(), "home")
    assert source == "unavailable" and comps
    machines, source = live.saved_machines(object(), "home", comps)
    assert source == "unavailable" and machines  # the site's own devices


def test_saved_machines_are_used_and_an_empty_list_stays_empty(engine):
    comps, _ = live.saved_components(engine, "business")
    db.save_machines(engine, 1, [], "business")
    assert live.saved_machines(engine, "business", comps) == ([], "database")


# ── The hours ahead ──────────────────────────────────────────────────────────


@pytest.fixture
def outlook():
    """Prices up to today and a forecast for the two days after."""
    today = market_today()
    published = hourly_prices(today, today)
    history = published.set_index("ts")["eur_mwh"] / 10
    ts = pd.date_range(history.index.max() + timedelta(hours=1), periods=48, freq="h")
    return history, pd.DataFrame({"ts": ts, "p10": 5.0, "p50": 8.0, "p90": 11.0})


def test_without_weather_the_plan_counts_no_own_power_and_says_so(outlook):
    comps = components.DEFAULTS["business"]
    hours, now = live.hours_ahead(outlook, None, comps, "business")
    assert hours["weather_missing"] is True
    assert set(hours["surplus"]) == {0.0}
    current = int(pd.Timestamp(datetime.now(UTC)).floor("h").timestamp())
    assert hours["t"][now] == current


def test_with_weather_it_is_not_missing(outlook):
    comps = components.DEFAULTS["business"]
    hours, _ = live.hours_ahead(outlook, week_of_weather(), comps, "business")
    assert hours["weather_missing"] is False


def test_no_known_hour_ahead_is_none_not_an_empty_plan(outlook):
    history, forecast = outlook
    old = history.set_axis(history.index - timedelta(days=30))
    assert live.hours_ahead((old, forecast.iloc[:0]), None, [], "business") is None


def test_todays_prices_missing_never_show_tomorrows_as_the_price_now(outlook):
    history, forecast = outlook
    only_later = history.set_axis(history.index + timedelta(days=1))
    assert live.hours_ahead((only_later, forecast), None, [], "business") is None


def test_the_plan_ends_at_a_gap_instead_of_naming_days_wrongly(outlook):
    """offpeak/cockpit.py counts the days in whole days: with a day missing in between, every
    later day would carry the name of the one before."""
    history, forecast = outlook
    comps = components.DEFAULTS["business"]
    whole, now = live.hours_ahead(outlook, None, comps, "business")
    first_day, second_day = forecast.iloc[:24], forecast.iloc[24:]
    assert len(first_day) and len(second_day)

    hours, same_now = live.hours_ahead((history, second_day), None, comps, "business")
    assert same_now == now
    assert hours["t"] == whole["t"][: len(history)]
    assert [d["name"] for d in hours["days"]] == [whole["days"][0]["name"]]


def test_a_missing_hour_that_is_over_does_not_cost_the_plan():
    """02:00 today has no price. At 14:00 that no longer matters."""
    now = pd.Timestamp(datetime.now(UTC)).floor("h")
    first = day_slots(market_today(), TZ)[0]
    ts = pd.date_range(first - timedelta(days=1), first + timedelta(days=4), freq="h")
    forecast = pd.DataFrame({"ts": ts[-48:], "p10": 5.0, "p50": 8.0, "p90": 11.0})
    whole = pd.Series(10.0, ts[:-48])
    comps = components.DEFAULTS["business"]
    expected, index = live.hours_ahead((whole, forecast), None, comps, "business")
    for missing in ([first], list(ts[(ts >= first) & (ts < now)])):
        missing = [t for t in missing if t < now]  # right after midnight nothing is over yet
        hours, current = live.hours_ahead((whole.drop(missing), forecast), None, comps, "business")
        assert (hours["t"], hours["buy"], current) == (expected["t"], expected["buy"], index)
