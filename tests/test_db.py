from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from offpeak import db
from offpeak.markets.energy_charts import parse_prices
from offpeak.weather.open_meteo import parse_weather


def test_prices_round_trip_and_no_duplicates(engine, load_fixture):
    prices = parse_prices(load_fixture("prices_spring_forward.json"))  # 92 slots, negatives
    assert db.upsert_prices(engine, prices, "DE-LU") == 92
    db.upsert_prices(engine, prices, "DE-LU")  # second run must not duplicate
    stored = db.read_prices(engine, "DE-LU", prices["ts"].min(), prices["ts"].max() + timedelta(1))
    assert len(stored) == 92
    assert stored["eur_mwh"].min() < 0
    assert stored["ts"].tolist() == prices["ts"].tolist()
    assert str(stored["ts"].dt.tz) == "UTC"


def test_rerun_updates_a_changed_price(engine, load_fixture):
    prices = parse_prices(load_fixture("prices_sample.json"))
    db.upsert_prices(engine, prices, "DE-LU")
    prices.loc[0, "eur_mwh"] = 1.23
    db.upsert_prices(engine, prices, "DE-LU")
    stored = db.read_prices(engine, "DE-LU", prices["ts"].min(), prices["ts"].max() + timedelta(1))
    assert stored["eur_mwh"].iloc[0] == 1.23


def test_latest_weather_run_wins_and_nulls_stay_null(engine, load_fixture):
    raw = load_fixture("weather_sample.json")
    raw["hourly"]["temperature_2m"][5] = None
    old = parse_weather(raw)
    new = old.copy()
    new["temp_c"] = new["temp_c"] + 1
    t0 = datetime(2026, 11, 11, 6, tzinfo=UTC)
    db.upsert_weather(engine, old, 1, t0)
    db.upsert_weather(engine, new, 1, t0 + timedelta(hours=3))
    weather, latest = db.read_latest_weather(
        engine, 1, old["ts"].min(), old["ts"].max() + timedelta(1)
    )
    assert latest == t0 + timedelta(hours=3)
    assert len(weather) == len(old)
    assert weather["temp_c"].isna().sum() == 4  # stored as NULL, not 0
    pd.testing.assert_series_equal(
        weather["temp_c"].dropna().reset_index(drop=True),
        new["temp_c"].dropna().reset_index(drop=True),
        check_names=False,
        check_dtype=False,
        atol=1e-4,
    )


def test_job_log(engine):
    now = datetime.now(UTC)
    db.log_job(engine, "ingest_prices", now, now, "skipped", 0, "tomorrow already stored")
    runs = db.recent_job_runs(engine)
    assert runs.iloc[0]["status"] == "skipped"


def test_components_round_trip(engine):
    from offpeak.components import new_component

    pv = new_component("pv_field", "New solar", {"kwp": 55})
    row = {"id": pv.id, "kind": pv.kind, "name": pv.name, "params": pv.params}
    db.save_components(engine, 1, [row])
    db.save_components(engine, 1, [row | {"name": "Renamed"}])  # update, no duplicate
    stored = db.read_components(engine, 1)
    assert len(stored) == 1
    assert stored[0]["name"] == "Renamed" and stored[0]["params"]["kwp"] == 55
    db.delete_component(engine, pv.id)
    assert db.read_components(engine, 1) == []


def test_cockpit_machines_round_trip(engine):
    assert db.read_machines(engine, 1) is None  # nothing saved yet
    oven = {"name": "Oven", "kw": 30.0, "hours": 5, "earliest": 5, "latest_end": 22}
    db.save_machines(engine, 1, [oven])
    assert db.read_machines(engine, 1) == [oven]
    db.save_machines(engine, 1, [])  # removing every machine is kept, not reset to the demo
    assert db.read_machines(engine, 1) == []
    assert db.read_machines(engine, 2) is None


def test_outlook_is_replaced_as_a_whole(engine):
    def outlook(start: str, hours: int, p50: float) -> pd.DataFrame:
        ts = pd.date_range(start, periods=hours, freq="h", tz="UTC")
        return pd.DataFrame(
            {
                "ts": ts,
                "day": ts.tz_convert("Europe/Berlin").date,
                "lead": 1,
                "p10": p50 - 2,
                "p50": p50,
                "p90": p50 + 2,
                "miss_ct": [float("nan")] + [4.2] * (hours - 1),
            }
        )

    assert db.read_outlook(engine).empty
    based_on = datetime(2026, 11, 12, 22, tzinfo=UTC)
    assert db.save_outlook(engine, outlook("2026-11-12 23:00", 48, 10.0), based_on) == 48
    db.save_outlook(engine, outlook("2026-11-13 23:00", 24, 20.0), based_on + timedelta(days=1))
    stored = db.read_outlook(engine)
    assert len(stored) == 24 and (stored["p50"] == 20.0).all()  # the older run is gone
    assert stored["based_on"].iloc[0] == based_on + timedelta(days=1)
    assert pd.isna(stored["miss_ct"].iloc[0]) and stored["miss_ct"].iloc[1] == pytest.approx(4.2)


def test_table_status_names_missing_tables(engine):
    status = db.table_status(engine)
    assert set(status) == set(db.TABLES) and all(v["ok"] for v in status.values())
    assert status["prices_da"]["rows"] == 0  # a fresh test database is empty
    with engine.begin() as conn:
        conn.exec_driver_sql("drop table price_outlook")
    missing = db.table_status(engine)["price_outlook"]
    assert not missing["ok"] and "price_outlook" in missing["error"]


# ── Roles: accounts and the profile on every row ────────────────────────────


def test_an_account_keeps_the_role_of_its_first_sign_in(engine):
    assert db.read_role(engine, "ann@example.com") is None
    assert db.claim_role(engine, "ann@example.com", "home") == "home"
    assert db.claim_role(engine, "ann@example.com", "business") == "home"  # not changed
    assert db.read_role(engine, "ann@example.com") == "home"


def test_the_database_refuses_an_unknown_role(engine):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        db.claim_role(engine, "bob@example.com", "admin")


def test_components_of_one_profile_stay_apart_from_the_other(engine):
    from offpeak.components import new_component

    wallbox = new_component("ev_charger", "Wallbox", profile="home")
    row = {"id": wallbox.id, "kind": "ev_charger", "name": "Wallbox", "params": wallbox.params}
    db.save_components(engine, 2, [row], profile="home")
    assert [r["id"] for r in db.read_components(engine, 2, "home")] == [wallbox.id]
    assert db.read_components(engine, 2, "business") == []
    assert db.read_components(engine, 1, "home") == []
    # the same id sent for the business site does not take the home's row over ...
    db.save_components(engine, 1, [row | {"name": "Taken"}], profile="business")
    assert db.read_components(engine, 2, "home")[0]["name"] == "Wallbox"
    # ... and deleting it from the business side leaves it where it is
    db.delete_component(engine, wallbox.id, site_id=1, profile="business")
    assert len(db.read_components(engine, 2, "home")) == 1
    db.delete_component(engine, wallbox.id, site_id=2, profile="home")
    assert db.read_components(engine, 2, "home") == []


def test_cockpit_machines_of_one_profile_stay_apart(engine):
    db.save_machines(engine, 2, [{"name": "Washer"}], profile="home")
    assert db.read_machines(engine, 2, "home") == [{"name": "Washer"}]
    assert db.read_machines(engine, 2, "business") is None
    db.save_machines(engine, 2, [{"name": "Furnace"}], profile="business")  # refused
    assert db.read_machines(engine, 2, "home") == [{"name": "Washer"}]


def test_the_database_refuses_an_unknown_profile(engine):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        db.save_machines(engine, 3, [], profile="admin")


def test_saving_machines_says_whether_it_saved(engine):
    assert db.save_machines(engine, 2, [{"name": "Washer"}], profile="home") is True
    assert db.save_machines(engine, 2, [{"name": "Furnace"}], profile="business") is False


def test_replace_components_makes_the_site_exactly_the_new_list(engine):
    from offpeak.components import new_component

    def row(c):
        return {"id": c.id, "kind": c.kind, "name": c.name, "params": c.params}

    keep, drop = new_component("pv_roof", "Roof"), new_component("battery", "Old battery")
    db.save_components(engine, 1, [row(keep), row(drop)])
    added = new_component("heat_pump", "New heat pump")
    db.replace_components(engine, 1, [row(keep) | {"name": "Roof east"}, row(added)])
    stored = db.read_components(engine, 1)
    assert [c["name"] for c in stored] == ["Roof east", "New heat pump"]  # kept first
    assert drop.id not in {c["id"] for c in stored}
    db.replace_components(engine, 1, [])  # an empty list clears the site
    assert db.read_components(engine, 1) == []


def test_replace_components_never_changes_another_sites_component(engine):
    from offpeak.components import new_component

    other = new_component("battery", "Their battery")
    row = {"id": other.id, "kind": other.kind, "name": other.name, "params": other.params}
    db.save_components(engine, 2, [row])
    db.replace_components(engine, 1, [row | {"name": "Taken over"}])  # same id, site 1
    assert [c["name"] for c in db.read_components(engine, 2)] == ["Their battery"]


def test_replace_components_keeps_the_old_site_when_saving_fails(engine):
    """Delete and save are one transaction: a failed save deletes nothing."""
    from offpeak.components import new_component

    old = new_component("battery", "Old battery")
    db.save_components(
        engine, 1, [{"id": old.id, "kind": old.kind, "name": old.name, "params": old.params}]
    )
    broken = {"id": "x", "kind": "battery", "name": None, "params": {}}  # name is required
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        db.replace_components(engine, 1, [broken])
    assert [c["name"] for c in db.read_components(engine, 1)] == ["Old battery"]


# ── Supabase's transaction pooler (port 6543), which the Vercel API uses ─────


def test_the_transaction_pooler_gets_no_prepared_statements():
    pooler = "postgresql://u:pw@region.pooler.supabase.com:6543/postgres"
    assert db.connect_args(pooler) == {"prepare_threshold": None, "connect_timeout": 5}


def test_other_database_addresses_keep_the_usual_settings():
    # the session pooler (jobs, Streamlit) and a local database, with and without a port
    for url in (
        "postgresql+psycopg://u:pw@region.pooler.supabase.com:5432/postgres",
        "postgresql://u:pw@localhost/postgres",
    ):
        assert db.connect_args(url) == {}, url


def test_a_query_repeated_often_is_never_prepared_with_the_pooler_settings(engine):
    """psycopg prepares a query on the server after a few repeats. The transaction pooler
    gives the next query to another server connection, where that name is unknown."""
    from sqlalchemy import create_engine, text

    pooled = create_engine(
        engine.url, connect_args=db.connect_args("postgresql://u:pw@pooler:6543/postgres")
    )
    with pooled.connect() as conn:
        for _ in range(12):
            conn.execute(text("select count(*) from prices_da")).scalar()
        assert conn.execute(text("select count(*) from pg_prepared_statements")).scalar() == 0
    pooled.dispose()
