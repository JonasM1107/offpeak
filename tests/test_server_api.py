"""The read-only web API (server/api.py): what each page gets, who may have it, how long it may
be kept, and what happens when a source is down. No network and no shared database: the
sources are replaced by made-up prices and weather around today."""

import contextlib
import json
import math
from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from offpeak import auth, components, db
from offpeak.markets import energy_charts
from offpeak.timeutils import day_slots, market_today
from offpeak.weather import open_meteo, price_drivers
from server import api, cache
from server.main import app

TZ = "Europe/Berlin"
SECRET = "test-secret"
EMAIL = "test@example.com"
SHARED = ["/api/prices"]
OWN = ["/api/outlook", "/api/weather", "/api/dashboard", "/api/savings"]
SITE = OWN[1:]  # about one site; the outlook is the same for every account


def down(*args, **kwargs):
    raise ConnectionError("https://source.example/secret-looking-address is down")


def fake_prices(zone, start, end) -> pd.DataFrame:
    """Hourly prices, cheap at noon. Tomorrow is out; nothing later is."""
    end = min(end, market_today() + timedelta(days=1))
    ts = pd.date_range(day_slots(start, TZ)[0], day_slots(end, TZ)[-1], freq="h")
    hour = ts.tz_convert(TZ).hour
    return pd.DataFrame(
        {
            "ts": ts,
            "eur_mwh": [90 - 60 * math.exp(-((h - 13) ** 2) / 8) for h in hour],
            "resolution_min": 60,
            "source": "energy-charts",
        }
    )


def fake_weather(ts) -> pd.DataFrame:
    sun = [max(0.0, 600 * math.sin((h - 6) / 12 * math.pi)) for h in ts.tz_convert(TZ).hour]
    return pd.DataFrame(
        {
            "ts": ts,
            "gti_wm2": sun,
            "ghi_wm2": sun,
            "precip_mm": 0.0,
            "temp_c": 12.0,
            "cloud_pct": 40.0,
            "wind_ms": 5.0,
            "weather_code": 2.0,
        }
    )


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(db, "database_url", lambda: None)
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", fake_prices)
    monkeypatch.setattr(
        open_meteo,
        "fetch_weather",
        lambda site, days=7, timeout=None: fake_weather(
            pd.date_range(day_slots(market_today(), TZ)[0], periods=days * 24, freq="h")
        ),
    )
    monkeypatch.setattr(
        open_meteo,
        "fetch_archive",
        lambda site, start, end, timeout=30: fake_weather(
            pd.date_range(day_slots(start, TZ)[0], day_slots(end, TZ)[-1], freq="h")
        ),
    )
    monkeypatch.setattr(open_meteo, "fetch_solar_check", down)
    monkeypatch.setattr(price_drivers, "fetch_drivers", down)
    monkeypatch.setenv("OFFPEAK_EDITORS", EMAIL)
    monkeypatch.setenv("OFFPEAK_AUTH_SECRET", SECRET)
    api.forget()  # nothing kept from the test before


def visitor(token: str | None = None) -> TestClient:
    return TestClient(app, cookies={"offpeak_session": token} if token else None)


def token(role: str | None = "business", email=EMAIL, secret=SECRET, now=None) -> str:
    return auth.make_token(email, now or datetime.now(UTC), secret, role=role)


def signed_in(role: str = "business") -> TestClient:
    return visitor(token(role))


# ── Who may read what ────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", OWN)
def test_a_sites_own_data_needs_a_sign_in(path):
    r = visitor().get(path)
    assert r.status_code == 401
    assert set(r.json()) == {"error"}
    assert r.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("path", OWN)
def test_a_token_that_does_not_count_is_refused(path):
    bad = {
        "made up": "not-a-token",
        "signed with another secret": token(secret="other"),
        "expired": token(now=datetime.now(UTC) - timedelta(hours=25)),
        "no longer an editor": token(email="gone@example.com"),
        "from before roles existed": token(role=None),
    }
    for why, value in bad.items():
        assert visitor(value).get(path).status_code == 401, why


def test_without_a_secret_on_the_server_nobody_is_signed_in(monkeypatch):
    signed = token()
    monkeypatch.delenv("OFFPEAK_AUTH_SECRET")
    assert visitor(signed).get("/api/dashboard").status_code == 401


@pytest.mark.parametrize("path", OWN)
def test_own_data_is_never_kept_on_the_way(path):
    r = signed_in().get(path)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("path", SHARED)
def test_market_data_is_open_and_kept_at_the_edge(path):
    r = visitor().get(path)
    assert r.status_code == 200
    assert "public" in r.headers["cache-control"] and "s-maxage=" in r.headers["cache-control"]
    assert "set-cookie" not in r.headers  # Vercel does not keep an answer that sets a cookie


@pytest.mark.parametrize("path", SHARED)
def test_the_open_answers_are_the_same_whoever_asks(path):
    """They are kept for everybody, so nothing about an account or its site may be in them."""
    assert visitor().get(path).json() == signed_in("home").get(path).json()


def test_the_open_endpoints_never_read_a_site(monkeypatch):
    monkeypatch.setattr(db, "read_components", down)
    monkeypatch.setattr(db, "read_machines", down)
    monkeypatch.setattr(db, "read_measurements", down)
    monkeypatch.setattr(api, "site_components", down)
    for path in SHARED:
        assert visitor().get(path).status_code == 200


@pytest.mark.parametrize("path", SHARED + OWN + ["/api/health"])
def test_nothing_can_be_written(path):
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert signed_in().request(method, path).status_code == 405, method


def test_answers_nobody_thought_about_are_not_kept():
    assert visitor().get("/api/health").headers["cache-control"] == "private, no-store"
    assert "no-store" in visitor().get("/api/nothing-here").headers["cache-control"]


def test_every_other_address_of_the_api_needs_a_sign_in():
    """A new endpoint is closed until someone decides, here in the test, that it is open."""
    open_to_all = {"/api/health", "/api/prices"}
    paths = {route.path for route in api.router.routes} | {"/api/health"}
    assert set(SHARED + OWN) | {"/api/health"} == paths
    for path in paths:
        assert (visitor().get(path).status_code == 200) == (path in open_to_all), path


def test_the_open_health_check_does_not_ask_the_database_every_time(monkeypatch):
    asked = []

    class Connection:
        def execute(self, query):
            asked.append(1)

    class Fine:
        def connect(self):
            return contextlib.nullcontext(Connection())

    monkeypatch.setattr(db, "database_url", lambda: "postgresql://somewhere/fine")
    monkeypatch.setattr(db, "get_engine", lambda url: Fine())
    for _ in range(5):
        assert visitor().get("/api/health").json()["database"] == "reachable"
    assert len(asked) == 1


@pytest.mark.parametrize(
    ("clock", "fresh", "longest"),
    [
        ("12:00:00", 300, 21600),  # an ordinary moment
        ("23:58:00", 120, 0),  # the answer must not outlive the day it calls "today"
        ("23:59:59", 1, 0),
        ("24:00:05", 1, 0),  # asked before midnight, answered after it
    ],
)
def test_the_edge_never_keeps_todays_prices_past_midnight(clock, fresh, longest):
    now = pd.Timestamp("2026-12-23", tz=TZ) + pd.Timedelta(clock)
    header = api.shared_until_midnight(date(2026, 12, 23), now)
    assert f"s-maxage={fresh}," in header
    assert header.endswith(f"stale-if-error={longest}")


# ── What the pages get ───────────────────────────────────────────────────────


def test_prices_have_two_years_and_the_published_days():
    data = visitor().get("/api/prices").json()
    assert set(data) == {"prices", "days", "today", "credits"}
    assert data["today"] == str(market_today())  # so the page can tell an answer from yesterday
    assert len(data["prices"]["t"]) == len(data["prices"]["ct"]) > 700 * 24
    today, tomorrow = data["days"]
    assert today["windows"][2]["hours"] == 3
    assert tomorrow["name"] != today["name"]


def test_the_power_page_may_put_the_day_into_the_address():
    """It does so to never get yesterday's kept answer; for us the day changes nothing."""
    plain = visitor().get("/api/prices")
    for day in (str(market_today()), "2020-01-01", "nonsense"):
        dated = visitor().get("/api/prices", params={"day": day})
        assert dated.status_code == 200 and dated.json() == plain.json()


def test_before_publication_tomorrow_is_null(monkeypatch):
    def only_today(zone, start, end):
        return fake_prices(zone, start, min(end, market_today()))

    monkeypatch.setattr(energy_charts, "fetch_day_ahead", only_today)
    today, tomorrow = visitor().get("/api/prices").json()["days"]
    assert today is not None and tomorrow is None


def test_the_outlook_covers_the_days_after_the_published_ones():
    data = signed_in().get("/api/outlook").json()
    assert data["forecast"]["t"][0] == data["published"]["t"][-1] + 3600
    assert data["days"][0]["why"] is None  # no weather reason: that source is down here


def test_weather_has_the_forecast_and_the_sites_own_power():
    data = signed_in().get("/api/weather").json()
    assert len(data["days"]) == 7
    assert data["meta"]["pv_kwp"] > 0
    assert max(data["series"]["pv_kw"]) > 0
    assert data["accuracy"]["days"] == []  # the solar check is down: the block stays empty


def test_a_gap_in_the_weather_is_null_not_a_crash(monkeypatch):
    def with_gap(site, days=7, timeout=None):
        week = fake_weather(
            pd.date_range(day_slots(market_today(), TZ)[0], periods=days * 24, freq="h")
        )
        week.loc[5, "temp_c"] = float("nan")
        return week

    monkeypatch.setattr(open_meteo, "fetch_weather", with_gap)
    r = signed_in().get("/api/weather")
    assert r.status_code == 200
    assert "NaN" not in r.text
    assert r.json()["series"]["temp_c"][5] is None


@pytest.mark.parametrize("role", ["home", "business"])
def test_the_dashboard_speaks_for_the_signed_in_role(role):
    data = signed_in(role).get("/api/dashboard").json()
    names = {a["name"] for a in data["actions"]}
    own = {m["name"] for m in api.live.saved_machines(None, role, components.DEFAULTS[role])[0]}
    assert names and names <= own
    assert data["site"]["name"] == ("Demo home" if role == "home" else "Demo site")
    assert data["words"]["machine"] == ("device" if role == "home" else "machine")
    assert data["now"]["level"] in ("cheap", "normal", "expensive")
    assert data["weather_missing"] is False


def test_the_address_cannot_choose_another_role():
    data = signed_in("home").get("/api/dashboard?role=business&site_id=1").json()
    assert data["site"]["name"] == "Demo home"


def test_savings_replay_the_asked_period():
    data = signed_in().get("/api/savings?days=30").json()
    assert data["summary"]["days"] == len(data["days"]) == 30
    assert data["days"][-1]["date"] == str(market_today() - timedelta(days=1))


@pytest.mark.parametrize("days", ["0", "31", "-30", "365", "100000", "abc", ""])
def test_savings_refuse_any_other_period(days):
    r = signed_in().get(f"/api/savings?days={days}")
    assert r.status_code == 422
    assert "30 or 90" in r.json()["error"]


def test_a_site_with_nothing_to_move_says_so(monkeypatch):
    nothing_moves = [
        c for c in components.DEFAULTS["business"] if not components.site_model([c])[1]
    ]
    assert nothing_moves
    monkeypatch.setattr(api, "site_components", lambda role: (nothing_moves, "database"))
    data = signed_in().get("/api/savings").json()
    assert data["days"] == [] and data["nothing_to_plan"] is True


# ── A source is down ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", SHARED + ["/api/dashboard", "/api/savings"])
def test_without_prices_there_is_a_clear_message(path, monkeypatch):
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", down)
    r = signed_in().get(path)
    assert r.status_code == 503
    assert "could not be loaded" in r.json()["error"]
    assert "source.example" not in r.text  # no internal details
    # an error is never kept; Vercel then serves the last good answer (stale-if-error)
    assert r.headers["cache-control"] == "private, no-store"


def test_without_weather_the_weather_page_gets_a_message_and_the_dashboard_goes_on(monkeypatch):
    monkeypatch.setattr(open_meteo, "fetch_weather", down)
    r = signed_in().get("/api/weather")
    assert r.status_code == 503 and "not available" in r.json()["error"]
    data = signed_in().get("/api/dashboard")
    assert data.status_code == 200 and data.json()["weather_missing"] is True


def test_without_the_weather_archive_savings_say_so(monkeypatch):
    monkeypatch.setattr(open_meteo, "fetch_archive", down)
    assert signed_in().get("/api/savings").status_code == 503


def test_an_error_nobody_expected_shows_no_details(monkeypatch):
    monkeypatch.setattr(api.savings, "summary", down)
    client = TestClient(app, cookies={"offpeak_session": token()}, raise_server_exceptions=False)
    r = client.get("/api/savings")
    assert r.status_code == 500
    assert "source.example" not in r.text and r.json()["error"]
    assert r.headers["cache-control"] == "private, no-store"


def test_a_source_that_is_down_is_not_asked_by_every_visitor(monkeypatch):
    asked = []

    def counted(*args):
        asked.append(1)
        down()

    monkeypatch.setattr(energy_charts, "fetch_day_ahead", counted)
    for _ in range(5):
        assert visitor().get("/api/prices").status_code == 503
    assert len(asked) == 1


def test_a_short_failure_does_not_take_the_past_away_for_hours(monkeypatch):
    """Energy-Charts answers 404 once: an empty table. Past prices are kept for hours, but not
    an empty answer."""
    clock = [0.0]
    monkeypatch.setattr(cache, "now", lambda: clock[0])
    monkeypatch.setattr(
        energy_charts, "fetch_day_ahead", lambda *args: energy_charts.empty_prices()
    )
    assert signed_in().get("/api/savings").status_code == 503
    assert visitor().get("/api/prices").status_code == 503
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", fake_prices)
    clock[0] = 400  # today's and tomorrow's prices, empty before publication, are kept 5 minutes
    assert signed_in().get("/api/savings").status_code == 200
    assert visitor().get("/api/prices").status_code == 200


def test_the_weather_reasons_come_back_soon_after_a_failure(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cache, "now", lambda: clock[0])
    assert signed_in().get("/api/outlook").json()["days"][0]["why"] is None

    def drivers(start, end, timeout=30):
        ts = pd.date_range(pd.Timestamp(start, tz="UTC"), periods=10 * 24, freq="h")
        return pd.DataFrame({"wind_1": 0.5, "sun_1": 200.0, "temp_1": 5.0}, index=ts)

    monkeypatch.setattr(price_drivers, "fetch_drivers", drivers)
    clock[0] = 31
    assert "Strong wind" in signed_in().get("/api/outlook").json()["days"][0]["why"]


def test_a_pooler_that_answers_without_its_database_is_not_reachable(monkeypatch):
    """Supabase's pooler accepts a connection even when Postgres behind it is down: only a
    query shows it."""

    class Connection:
        def execute(self, query):
            down()

    class Pooler:
        def connect(self):
            return contextlib.nullcontext(Connection())

    monkeypatch.setattr(db, "database_url", lambda: "postgresql://pooler/half-dead")
    monkeypatch.setattr(db, "get_engine", lambda url: Pooler())
    assert visitor().get("/api/health").json()["database"] == "unreachable"


def test_no_prices_for_today_is_an_error_not_an_empty_page_for_everyone(monkeypatch):
    """Kept at the edge, an answer without today would replace the last good one."""

    def no_today(zone, start, end):
        return fake_prices(zone, start, end) if end < market_today() else down()

    def empty_today(zone, start, end):
        found = fake_prices(zone, start, end)
        return found if end < market_today() else found.iloc[:0]

    for answer in (no_today, empty_today):
        api.forget()
        monkeypatch.setattr(energy_charts, "fetch_day_ahead", answer)
        r = visitor().get("/api/prices")
        assert r.status_code == 503 and "no-store" in r.headers["cache-control"]


def test_a_slow_weather_archive_does_not_hold_the_savings_page_for_a_minute(monkeypatch):
    waits = []

    def slow(site, start, end, timeout=30):
        waits.append(timeout)
        down()

    monkeypatch.setattr(open_meteo, "fetch_archive", slow)
    assert signed_in().get("/api/savings").status_code == 503
    assert waits == [15]


def test_extras_nobody_waits_long_for(monkeypatch):
    """The reasons and the solar check are nice to have: they get the short wait too."""
    waits = []

    def slow(*args, timeout=30):
        waits.append(timeout)
        down()

    monkeypatch.setattr(price_drivers, "fetch_drivers", slow)
    monkeypatch.setattr(open_meteo, "fetch_solar_check", slow)
    assert signed_in().get("/api/outlook").status_code == 200
    assert signed_in().get("/api/weather").status_code == 200
    assert waits == [8, 8]


def test_newly_published_prices_replace_the_estimate_at_the_same_time_everywhere(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cache, "now", lambda: clock[0])

    def only_today(zone, start, end):
        return fake_prices(zone, start, min(end, market_today()))

    monkeypatch.setattr(energy_charts, "fetch_day_ahead", only_today)
    before = signed_in().get("/api/outlook").json()["forecast"]["t"][0]
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", fake_prices)
    clock[0] = 301
    after = signed_in().get("/api/outlook").json()["forecast"]["t"][0]
    assert after > before  # tomorrow is no longer an estimate


# ── With a database ──────────────────────────────────────────────────────────


def test_reading_leaves_the_database_as_it_was(engine, monkeypatch):
    """Everything is missing in the database, so everything is fetched, and still nothing is
    written: only the jobs and the Streamlit app store data."""
    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(db, "database_url", lambda: url)
    before = db.table_status(engine)
    for path in SHARED + OWN:
        assert signed_in().get(path).status_code == 200, path
    assert db.table_status(engine) == before
    assert json.dumps(before).count('"rows": 0') == len(db.TABLES)


def test_each_role_sees_its_own_saved_machines(engine, monkeypatch):
    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(db, "database_url", lambda: url)
    mine = [{"name": "Secret kiln", "kw": 20, "hours": 3, "earliest": 0, "latest": 24}]
    db.save_machines(engine, 1, mine, "business")
    assert "Secret kiln" in signed_in("business").get("/api/dashboard").text
    assert "Secret kiln" not in signed_in("home").get("/api/dashboard").text


def test_stored_prices_are_shown_while_the_source_is_down_before_publication(engine, monkeypatch):
    """At 10:00 tomorrow is not out, so the database never has the whole range. Energy-Charts
    being down must not hide the prices that are stored."""
    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(db, "database_url", lambda: url)
    today = market_today()
    db.upsert_prices(engine, fake_prices("DE-LU", today - timedelta(days=729), today), "DE-LU")
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", down)
    data = visitor().get("/api/prices")
    assert data.status_code == 200
    assert data.json()["days"][0] is not None and data.json()["days"][1] is None
    assert signed_in().get("/api/outlook").status_code == 200
    assert signed_in().get("/api/dashboard").status_code == 200


@pytest.mark.parametrize("answer", [down, lambda *args: energy_charts.empty_prices()])
def test_one_missing_day_does_not_hide_the_stored_ones(engine, monkeypatch, answer):
    """A gap in two years of stored prices, and the source is down or answers with nothing."""
    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(db, "database_url", lambda: url)
    today = market_today()
    stored = fake_prices("DE-LU", today - timedelta(days=729), today)
    gap = stored["ts"].dt.tz_convert(TZ).dt.date == today - timedelta(days=5)
    db.upsert_prices(engine, stored[~gap], "DE-LU")
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", answer)
    r = visitor().get("/api/prices")
    assert r.status_code == 200
    assert len(r.json()["prices"]["t"]) == len(stored) - 24
    assert r.json()["days"][0] is not None
    assert signed_in().get("/api/outlook").status_code == 200
    assert signed_in().get("/api/dashboard").status_code == 200


def test_a_day_missing_for_a_moment_is_back_soon(engine, monkeypatch):
    """Yesterday is not stored and the source fails once: the pages go on without it, but not
    for the hours that complete past prices and savings are kept."""
    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(db, "database_url", lambda: url)
    clock = [0.0]
    monkeypatch.setattr(cache, "now", lambda: clock[0])
    today = market_today()
    stored = fake_prices("DE-LU", today - timedelta(days=729), today)
    yesterday = stored["ts"].dt.tz_convert(TZ).dt.date == today - timedelta(days=1)
    db.upsert_prices(engine, stored[~yesterday], "DE-LU")
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", down)
    assert len(signed_in().get("/api/savings").json()["days"]) == 29
    short = len(visitor().get("/api/prices").json()["prices"]["t"])
    monkeypatch.setattr(energy_charts, "fetch_day_ahead", fake_prices)
    clock[0] = 700  # savings are made from past prices: each is kept 5 minutes
    assert len(signed_in().get("/api/savings").json()["days"]) == 30
    assert len(visitor().get("/api/prices").json()["prices"]["t"]) > short


def test_a_database_that_is_down_is_asked_once_and_the_page_can_say_so(monkeypatch):
    """The demo site steps in; without a word it would look like the visitor's own numbers."""
    asked = []

    class Down:
        def connect(self):
            asked.append(1)
            down()

    monkeypatch.setattr(db, "database_url", lambda: "postgresql://nowhere/none")
    monkeypatch.setattr(db, "get_engine", lambda url: Down())
    for path in SITE:
        r = signed_in().get(path)
        assert r.status_code == 200
        assert r.json()["site"]["components_from"] == "unavailable", path
    assert signed_in().get("/api/dashboard").json()["site"]["machines_from"] == "unavailable"
    assert len(asked) == 1


# ── A home with real measurements ────────────────────────────────────────────


def measured_house(days: int, last_day_ago: int = 1) -> pd.DataFrame:
    """Made-up 15-minute measurements: 0.3 kW all day, a washing machine at 19:00."""
    last = market_today() - timedelta(days=last_day_ago)
    slots = day_slots(last - timedelta(days=days - 1), TZ)[0], day_slots(last, TZ)[-1]
    ts = pd.date_range(*slots, freq="15min")
    load = [1.3 if h == 19 else 0.3 for h in ts.tz_convert(TZ).hour]
    still = {"pv_kw": 0.0, "grid_out_kw": 0.0, "battery_in_kw": 0.0, "battery_out_kw": 0.0}
    return pd.DataFrame({"ts": ts, "load_kw": load, "grid_in_kw": load, "soc_pct": 0.0, **still})


@pytest.fixture
def stored_house(engine, monkeypatch):
    """Stores measurements for the demo home; the API reads them from the test database."""
    url = engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(db, "database_url", lambda: url)

    def store(slots):
        db.save_measurements(engine, 2, "home", slots)
        return slots

    return store


def test_a_measured_home_sees_its_real_days(stored_house):
    slots = stored_house(measured_house(40, last_day_ago=4))
    data = signed_in("home").get("/api/savings?days=30").json()
    assert data["measured"] is True
    assert len(data["days"]) == 30
    # the last uploaded day, not yesterday
    assert data["summary"]["last_day"] == str(slots["ts"].max().tz_convert(TZ).date())
    washing = [d for d in data["days"][-1]["devices"] if d["usual"].startswith("19:00")]
    assert washing, "the run at 19:00 was not recognised"


def test_a_measured_home_may_ask_for_a_year(stored_house):
    stored_house(measured_house(40))
    data = signed_in("home").get("/api/savings?days=365").json()
    assert data["measured"] is True and len(data["days"]) == 40


def test_without_measurements_the_answer_says_it_is_an_example():
    for role in ("home", "business"):
        assert signed_in(role).get("/api/savings").json()["measured"] is False
        assert signed_in(role).get("/api/dashboard").json()["saved_measured"] is False


def test_a_business_never_gets_the_homes_measurements(stored_house):
    stored_house(measured_house(40))
    assert signed_in("business").get("/api/savings").json()["measured"] is False
    assert signed_in("business").get("/api/savings?days=365").status_code == 422
    assert signed_in("business").get("/api/dashboard").json()["saved_measured"] is False


def test_the_dashboard_plans_with_the_homes_own_consumption(stored_house, monkeypatch):
    stored_house(measured_house(40))
    loads = []
    real = api.live.hours_ahead

    def seen(outlook, week, comps, role, load=None):
        loads.append(load)
        return real(outlook, week, comps, role, load)

    monkeypatch.setattr(api.live, "hours_ahead", seen)
    data = signed_in("home").get("/api/dashboard").json()
    assert data["saved_measured"] is True
    assert signed_in("business").get("/api/dashboard").status_code == 200
    home, business = loads
    assert len(home) == 7 and home[market_today()][3] == pytest.approx(0.3, abs=0.1)
    assert business is None


def test_measurements_that_cannot_be_read_leave_the_example_and_say_so(stored_house, monkeypatch):
    monkeypatch.setattr(db, "read_measurements", down)  # e.g. migration 007 not run yet
    data = signed_in("home").get("/api/savings").json()
    assert data["measured"] is False
    assert data["site"]["measurements_from"] == "unavailable"
    # not "choose another period": it may well be a home with a year of measurements
    assert signed_in("home").get("/api/savings?days=365").status_code == 503


def test_after_a_short_database_failure_the_real_data_is_back_soon(
    stored_house, engine, monkeypatch
):
    """Neither the missing measurements nor the simple outlook made meanwhile are kept long."""
    clock = [0.0]
    monkeypatch.setattr(cache, "now", lambda: clock[0])
    stored_house(measured_house(40))
    after = day_slots(market_today() + timedelta(days=1), TZ)[-1] + timedelta(minutes=15)
    ts = pd.date_range(after, periods=48, freq="h")
    day = ts.tz_convert(TZ).date
    ours = pd.DataFrame({"ts": ts, "day": day, "lead": 1, "p10": 1.0, "p50": 42.0, "p90": 50.0})
    db.save_outlook(engine, ours, after - timedelta(hours=1))
    with monkeypatch.context() as broken:
        broken.setattr(db, "ping", down)
        assert signed_in("home").get("/api/savings").json()["measured"] is False
        assert signed_in("home").get("/api/outlook").json()["forecast"]["p50"][0] != 42
    clock[0] = 61
    assert signed_in("home").get("/api/savings").json()["measured"] is True
    assert signed_in("home").get("/api/outlook").json()["forecast"]["p50"][0] == 42


def test_new_measurements_show_soon(stored_house, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cache, "now", lambda: clock[0])
    stored_house(measured_house(40, last_day_ago=4))
    before = signed_in("home").get("/api/savings").json()["summary"]["last_day"]
    stored_house(measured_house(3))
    clock[0] = 601
    assert signed_in("home").get("/api/savings").json()["summary"]["last_day"] > before


# ── Both apps ────────────────────────────────────────────────────────────────


def streamlit_data():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent.parent / "app"))
    import data

    data.st.cache_data.clear()
    return data


@pytest.mark.parametrize("role", ["home", "business"])
def test_the_streamlit_app_and_the_api_show_the_same_savings(role):
    data = streamlit_data()
    yesterday = market_today() - timedelta(days=1)
    setup = data.setup_key(components.DEFAULTS[role])
    streamlit = json.loads(json.dumps(data.savings_replay(yesterday, 30, setup)))
    assert signed_in(role).get("/api/savings").json()["days"] == streamlit


def test_both_show_the_same_measured_savings(stored_house):
    slots = stored_house(measured_house(40))
    # the API first: the Streamlit app stores the prices it fetched, rounded to cents
    answer = signed_in("home").get("/api/savings").json()["days"]
    data = streamlit_data()
    yesterday = market_today() - timedelta(days=1)
    setup = data.setup_key(components.DEFAULTS["home"])
    streamlit = data.savings_replay(yesterday, 30, setup, data._stamp(slots), slots)
    assert answer == json.loads(json.dumps(streamlit))
