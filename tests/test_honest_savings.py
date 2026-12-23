"""Savings count only what planning adds: solar and battery are in both bills, and a home is
replayed on its own measurements. All data here is made up."""

import sys
from datetime import date, timedelta

import pandas as pd
import pytest

from offpeak import components as C
from offpeak import demo_site as D
from offpeak import savings
from offpeak.cockpit import Machine, job_cost, own_power, own_used, use_up
from offpeak.load import measured
from offpeak.tariffs import tariff_for
from tests.test_app import APP, offline  # noqa: F401 (offline is autouse: saved answers)
from tests.test_app_roles import signed_in

sys.path.insert(0, str(APP.parent))  # for the pages' own module, app/data.py
TZ = "Europe/Berlin"
FIRST = date(2026, 11, 2)
HOME = list(C.DEFAULT_HOME_COMPONENTS)
TARIFF = tariff_for("home", HOME)
WASHER = D.FlexLoad("washer", 1.0, hours=1, usual_start=12, earliest=7, latest_end=23)
DRYER = D.FlexLoad("dryer", 1.5, hours=1, usual_start=14, earliest=7, latest_end=23)


def house(n_days: int, load: list[float], pv: list[float] | None = None, soc=0.0):
    """`n_days` equal measured days, 15-minute slots, everything not from the sun bought."""
    start = pd.Timestamp(FIRST, tz=TZ)
    ts = pd.date_range(start, start + pd.Timedelta(days=n_days), freq="15min", inclusive="left")
    slots = pd.DataFrame({"ts": ts.tz_convert("UTC")})
    slots["load_kw"] = [load[t.hour] for t in ts]
    slots["pv_kw"] = [(pv or [0.0] * 24)[t.hour] for t in ts]
    net = slots["load_kw"] - slots["pv_kw"]
    return slots.assign(grid_in_kw=net.clip(lower=0), grid_out_kw=(-net).clip(lower=0), soc_pct=soc)


def prices(n_days: int, cheap: int = 13):
    """20 ct/kWh, and 2 ct/kWh in one hour of the day."""
    ts = pd.date_range(pd.Timestamp(FIRST, tz=TZ), periods=n_days * 24, freq="h")
    eur = [20.0 if t.hour == cheap else 200.0 for t in ts]
    return pd.DataFrame({"ts": ts.tz_convert("UTC"), "eur_mwh": eur, "resolution_min": 60})


def with_washing(at: int = 19) -> list[float]:
    return [1.3 if h == at else 0.3 for h in range(24)]


def replay(n_days, slots, comps=HOME):
    days = [FIRST + timedelta(days=i) for i in range(n_days)]
    return savings.replay_measured(prices(n_days), slots, comps, TARIFF, TZ, days)


# ── the battery works in both bills ─────────────────────────────────────────


def test_at_the_usual_times_the_battery_gives_its_power_back():
    """The old mistake: it only charged, so the plan was credited with the whole battery."""
    assets = D.Assets(pv_kwp=0, turbines=0, battery_kwh=10, battery_kw=5, cold_store_kw=1)
    inputs = D.hourly_inputs(None, None, TZ, assets)
    day = D.simulate(inputs, D.usual_plan(()), assets, ())
    assert day["battery_kw"].sum() == pytest.approx(-5)  # it started half full and is empty
    assert day["grid_kw"].sum() == pytest.approx(24 - 5)


def test_the_charge_of_the_day_before_is_used():
    assets = D.Assets(battery_kwh=10, battery_kw=5, start_kwh=0.0)
    assert assets.first_kwh == 0 and D.Assets(battery_kwh=10).first_kwh == 5
    inputs = D.hourly_inputs(None, None, TZ, assets).assign(pv_kw=0.0, wind_kw=0.0, base_kw=1.0)
    assert D.simulate(inputs, D.usual_plan(()), assets, ())["battery_kw"].abs().sum() == 0


@pytest.mark.parametrize("smart", [True, False])
def test_the_fast_pricing_agrees_with_a_measured_base_load(smart):
    assets = D.Assets(pv_kwp=8, turbines=0, battery_kwh=9.6, battery_kw=5.5, start_kwh=2.0)
    inputs = D.hourly_inputs(None, None, TZ, assets).assign(base_kw=with_washing())
    inputs = D.apply_tariff(inputs, TARIFF, FIRST)
    plan = D.Plan({"washer": 12}, smart)
    grid, left = D.QuickCost(inputs, TARIFF, assets, (WASHER,)).run(plan)
    full = D.simulate(inputs, plan, assets, (WASHER,))
    assert grid == pytest.approx(full["grid_kw"].tolist())
    assert left == pytest.approx(full["soc_pct"].iloc[-1] / 100 * 9.6)


def test_a_business_replay_passes_the_charge_on():
    """Without sun and wind the battery is empty after the first day and stays so."""
    comps = [c for c in C.DEFAULT_COMPONENTS if c.kind in ("battery", "cold_store")]
    ts = prices(3)["ts"]
    weather = pd.DataFrame({"ts": ts, "gti_wm2": 0.0, "wind_ms": 0.0})
    days = [FIRST + timedelta(days=i) for i in range(3)]
    out = savings.replay(prices(3), weather, comps, tariff_for("business", comps), TZ, days)
    assert len(out) == 3 and out[0]["usual_eur"] < out[1]["usual_eur"]
    assert out[1]["usual_eur"] == out[2]["usual_eur"] and "left_kwh" not in out[0]
    assert out[0]["devices"] == []  # the battery itself is never listed as a saving


# ── which device ran when ───────────────────────────────────────────────────


def test_a_run_is_found_by_its_size():
    load = with_washing(19)
    load[14] = 1.9
    starts, rest = measured.find_runs(load, (WASHER, DRYER))
    assert starts == {"washer": 19, "dryer": 14}
    assert rest[19] == pytest.approx(0.3) and rest[14] == pytest.approx(0.4)
    assert sum(rest) + 1.0 + 1.5 == pytest.approx(sum(load))


@pytest.mark.parametrize("load", [[0.3] * 24, [0.0] * 24, [0.6] * 12 + [0.3] * 12])
def test_a_day_without_a_run_has_nothing_to_move(load):
    assert measured.find_runs(load, (WASHER, DRYER)) == ({}, load)


# ── a home's measured days ──────────────────────────────────────────────────


def test_a_washing_day_saves_what_the_better_hour_is_cheaper():
    days = replay(2, house(2, with_washing(19)))
    d = days[0]
    # 1 kWh from 20 ct to 2 ct spot, with 19 % VAT
    assert d["saving_eur"] == pytest.approx(0.18 * 1.19, abs=1e-3)
    assert d["saving_eur"] == pytest.approx(d["usual_eur"] - d["plan_eur"], abs=1e-3)
    washer = next(x for x in d["devices"] if x["name"] == "Washing machine")
    assert (washer["usual"], washer["plan"]) == ("19:00–20:00", "13:00–14:00")
    assert washer["saving_eur"] == d["saving_eur"]
    s = savings.summary(days)
    assert (s["first_day"], s["last_day"]) == ("2026-11-02", "2026-11-03")
    assert sum(s["by_device"].values()) == pytest.approx(s["saving_eur"], abs=0.02)


def test_solar_and_battery_alone_are_no_saving():
    """A sunny home without a device run: a small bill, but nothing that Offpeak did."""
    pv = [4.0 if 10 <= h < 15 else 0.0 for h in range(24)]
    assert all(d["saving_eur"] == 0 for d in replay(3, house(3, [0.4] * 24, pv, soc=50)))


def test_a_run_the_battery_covers_saves_next_to_nothing():
    """The washing at 19:00 comes out of the battery the sun fills up every day, so moving it
    does not avoid a purchase. What remains is one kWh of feed-in (8.2 ct): the one still in the
    battery when the period ends, which no later day uses."""
    pv = [6.0 if 9 <= h < 15 else 0.0 for h in range(24)]
    total = savings.summary(replay(4, house(4, with_washing(19), pv, soc=100)))["saving_eur"]
    assert abs(total) < 0.09  # against 0.86 euros if every run were bought and moved


def test_the_bill_without_offpeak_is_the_measured_one():
    slots = house(1, [0.5] * 24)
    slots["grid_in_kw"] = 0.2  # what the meter says counts, not what the model would buy
    (low,) = replay(1, slots)
    (high,) = replay(1, house(1, [0.5] * 24))
    assert low["usual_eur"] < high["usual_eur"]


@pytest.mark.parametrize("columns", ["missing", "empty"])
def test_without_grid_columns_the_bill_is_calculated(columns):
    slots = house(1, [0.5] * 24)
    (full,) = replay(1, slots)
    grid = ["grid_in_kw", "grid_out_kw"]
    slots = (
        slots.drop(columns=grid) if columns == "missing" else slots.assign(**dict.fromkeys(grid))
    )
    assert replay(1, slots)[0]["usual_eur"] == pytest.approx(full["usual_eur"], abs=1e-3)


def test_days_without_measurements_or_prices_are_left_out():
    slots = house(3, with_washing())
    gap = slots[slots["ts"].dt.tz_convert(TZ).dt.date != FIRST + timedelta(days=1)]
    assert [d["date"] for d in replay(3, gap)] == ["2026-11-02", "2026-11-04"]
    assert len(replay(1, slots)) == 1
    assert replay(3, slots.iloc[:0]) == []


def test_a_home_without_battery_or_devices_can_be_replayed():
    plain = [c for c in HOME if c.kind not in ("battery", "appliance")]
    (d,) = replay(1, house(1, with_washing()), plain)
    assert d["saving_eur"] == 0 and d["devices"] == []


def test_a_summer_bill_below_zero_has_no_share():
    day = {"date": "2026-06-01", "usual_eur": -2.0, "plan_eur": -2.1, "saving_eur": 0.1}
    assert savings.summary([{**day, "devices": []}])["share_pct"] == 0


# ── the coming days ─────────────────────────────────────────────────────────


def test_expected_load_leaves_the_devices_out():
    today = FIRST + timedelta(days=40)
    found = measured.expected_load(house(8, with_washing()), (WASHER,), TZ, [today])
    assert found[today] == pytest.approx([0.3] * 24)
    fc = pd.DataFrame({"day": today, "hour": range(24), "kw": [0.8] * 24})
    found = measured.expected_load(house(8, with_washing()), (WASHER,), TZ, [today], fc)
    assert found[today][3] == pytest.approx(0.8) and found[today][19] == 0


def test_expected_load_needs_a_week():
    assert measured.expected_load(house(6, [0.3] * 24), (), TZ, [FIRST]) is None


def test_own_power_counts_what_the_battery_can_spare():
    # evening, night, then a sunny day that sells: the evening can use the battery
    own = own_power([-0.5] * 4 + [4.0] * 4, battery_kwh=8, battery_kw=3)
    assert own.spare[0] == pytest.approx(2.0)  # 4 kWh held, 2 kWh of them needed until the sun
    # no sun ahead: the battery runs empty anyway, so a run costs bought power
    assert own_power([-0.5] * 12, 4, 3).spare == [0.0] * 12
    # without a battery it is the surplus
    none = own_power([-1.0, 2.0, -1.0], 0, 0)
    assert none.free == [0.0, 2.0, 0.0] and none.spare == [0.0] * 3
    assert own_power([], 5, 5).free == []


def test_a_long_run_uses_the_battery_only_once():
    own = own_power([-0.5] * 4 + [4.0] * 4, battery_kwh=8, battery_kw=3)
    run = Machine("m", 2.0, hours=3, earliest=0, latest_end=8, usual_start=0)
    assert sum(own_used(0, run, own)) == pytest.approx(2.0)  # not 2 kWh in every hour
    assert job_cost(0, run, [30.0] * 8, [8.0] * 8, own) == pytest.approx((2 * 8 + 4 * 30) / 100)
    use_up(0, run, own)
    assert sum(own_used(0, run, own)) == 0  # and a second machine finds none of it
    assert own.free[-1] > 0  # the sunny hours after it are still there


def test_the_hours_ahead_use_the_load_of_each_hour():
    """The base load differs per hour and per day, also on the 25-hour day in October."""
    from offpeak.cockpit import horizon

    today = date(2026, 10, 24)
    start = pd.Timestamp(today, tz=TZ)
    ts = pd.date_range(start, start + pd.DateOffset(days=2), freq="h", inclusive="left")
    gen = pd.DataFrame({"ts": ts.tz_convert("UTC"), "pv_kw": 1.0, "wind_kw": 0.0})
    base = {today: [0.0] * 12 + [2.0] * 12, date(2026, 10, 25): [0.4] * 24}
    none = pd.DataFrame({"ts": gen["ts"][:0], "p10": [], "p50": [], "p90": []})
    h = horizon(pd.Series(10.0, gen["ts"]), none, gen, base, TARIFF, TZ, today, days=2)
    assert len(h["surplus"]) == 49 and h["surplus"][:12] == [1.0] * 12
    assert h["surplus"][12:24] == [0.0] * 12 and set(h["surplus"][24:]) == {0.6}
    assert h["own"]["free"] == h["surplus"]  # no battery given


# ── the page ────────────────────────────────────────────────────────────────


def test_the_savings_page_shows_measured_days(monkeypatch):
    import data

    monkeypatch.setattr(data, "past_prices", lambda a, b: (prices(8), None, "test"))
    at = signed_in("home")
    at.session_state["measurements_home"] = house(8, with_washing())
    at.switch_page("views/savings.py").run()
    assert not at.exception and not at.info
    assert "Last 365 days" in at.get("button_group")[0].proto.options.__str__()


def test_the_savings_page_says_when_a_home_is_an_example():
    at = signed_in("home")
    at.switch_page("views/savings.py").run()
    assert not at.exception and at.info


@pytest.mark.parametrize("page", ["views/site.py", "views/dashboard.py", "views/cockpit.py"])
def test_the_planning_pages_use_the_measured_consumption(page, monkeypatch):
    import data

    asked = []
    real = data.expected_load
    monkeypatch.setattr(data, "expected_load", lambda c, n: asked.append(n) or real(c, n))
    # a week of prices from today on: offline there are none for the coming days
    hours = pd.date_range(pd.Timestamp(data.market_today(), tz=TZ), periods=24 * 7, freq="h")
    hours = hours.tz_convert("UTC")
    ahead = pd.DataFrame({"ts": hours, "p10": 9.0, "p50": 10.0, "p90": 11.0})
    monkeypatch.setattr(data, "price_outlook", lambda: (pd.Series(10.0, hours[:24]), ahead))
    at = signed_in("home")
    at.session_state["measurements_home"] = house(8, with_washing())
    at.switch_page(page).run()
    assert not at.exception and asked


def test_only_a_full_measured_day_replaces_the_example(monkeypatch):
    import data

    monkeypatch.setattr(data, "market_today", lambda: FIRST + timedelta(days=5))
    day = house(1, with_washing())
    monkeypatch.setattr(data, "measurements", lambda: (day.iloc[:40], "session"))
    assert data.measured_replay() == ()  # ten hours: the simulated example stays
    monkeypatch.setattr(data, "measurements", lambda: (day, "session"))
    assert data.measured_replay()[1] is day
    # the same days with corrected grid values are worked out again
    assert data._stamp(day) != data._stamp(day.assign(grid_in_kw=9.0))


def test_days_without_a_consumption_value_stop_no_page(monkeypatch):
    """35 days of rows, but consumption on 20 only: too few to train, and still a page."""
    import data

    slots = house(35, with_washing())
    slots["ts"] += pd.Timestamp(data.market_today(), tz=TZ) - pd.Timestamp("2026-12-07", tz=TZ)
    slots.loc[slots.index < 15 * 96, "load_kw"] = None
    monkeypatch.setattr(data, "measurements", lambda: (slots, "session"))
    monkeypatch.setattr(data, "role", lambda: "home")
    assert data.load_forecast() is None
