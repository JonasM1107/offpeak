import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def load_fixture():
    def _load(name: str):
        return json.loads((FIXTURES / name).read_text())

    return _load


@pytest.fixture(autouse=True)
def fresh_server_counters():
    """Wrong logins and Ollie's questions are counted for the whole server (offpeak/auth.py,
    offpeak/assistant/agent.py). Every test starts at zero, so one test's wrong logins never
    pause the next test's sign-in."""
    from offpeak import auth
    from offpeak.assistant import agent

    auth.forget_failures()
    agent._asked.clear()


@pytest.fixture
def saved_sources(monkeypatch):
    """Prices and weather come from the saved responses in fixtures/, so a page opened in a
    test never calls a real API: the test then does not depend on whether a source is up."""
    from offpeak.markets import energy_charts
    from offpeak.weather import open_meteo, price_drivers

    prices = energy_charts.parse_prices(json.loads((FIXTURES / "prices_sample.json").read_text()))
    weather = open_meteo.parse_weather(json.loads((FIXTURES / "weather_sample.json").read_text()))
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", lambda zone, start, end: prices)
    monkeypatch.setattr(open_meteo, "fetch_weather", lambda site, days=7, timeout=None: weather)
    check = open_meteo.parse_solar_check(
        json.loads((FIXTURES / "weather_previous_runs.json").read_text()),
        json.loads((FIXTURES / "weather_satellite.json").read_text()),
    )
    monkeypatch.setattr(open_meteo, "fetch_solar_check", lambda site, past_days=7: check)
    archive = open_meteo.parse_archive(json.loads((FIXTURES / "weather_archive.json").read_text()))
    monkeypatch.setattr(open_meteo, "fetch_archive", lambda site, start, end: archive)

    def no_drivers(start, end):  # the price outlook then runs without weather, as offline
        raise price_drivers.DriverSourceError("offline in tests")

    monkeypatch.setattr(price_drivers, "fetch_drivers", no_drivers)


@pytest.fixture
def engine():
    """A clean test database. Needs TEST_DATABASE_URL (CI starts a Postgres for this);
    without it the database tests are skipped."""
    import os

    from sqlalchemy import text

    from offpeak.db import get_engine

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    eng = get_engine(url)
    migrations = sorted((Path(__file__).parent.parent / "db" / "migrations").glob("*.sql"))
    with eng.begin() as conn:
        tables = (
            "prices_da, weather_fc, job_runs, site_components, cockpit_machines, weather_drivers, "
            "price_outlook, accounts, site_measurements"
        )
        conn.execute(text(f"drop table if exists {tables}"))
        for migration in migrations:
            conn.exec_driver_sql(migration.read_text())
    return eng
