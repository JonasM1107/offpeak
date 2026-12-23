"""A home's measured days, hour by hour: for the Home view's "Yesterday at home", for the
savings replay (which device ran when) and for the consumption the plan of today counts with.

Input: 15-minute measurements (offpeak/load/fronius.py, or rows of site_measurements).
"""

from datetime import date

import pandas as pd

MIN_HOURS = 20  # a day with fewer measured hours is not shown


def full_days(slots: pd.DataFrame, tz: str) -> list[date]:
    """Local days with at least MIN_HOURS measured hours, oldest first."""
    if slots.empty:
        return []
    # Round to the hour in UTC, not in local time: on the night the clocks go back, 02:00-03:00
    # happens twice in local time, and rounding there cannot tell which one it is (pandas
    # raises). German offsets are whole hours, so a UTC hour is exactly one local hour.
    hours_utc = slots["ts"].dt.floor("h")
    local_day = slots["ts"].dt.tz_convert(tz).dt.date
    hours = hours_utc.groupby(local_day).nunique()
    return sorted(d for d, n in hours.items() if n >= MIN_HOURS)


def last_full_day(slots: pd.DataFrame, tz: str, before: date) -> date | None:
    """The newest full day before `before` (usually today: so yesterday if it is there)."""
    days = [d for d in full_days(slots, tz) if d < before]
    return days[-1] if days else None


def hourly_day(slots: pd.DataFrame, day: date, tz: str) -> pd.DataFrame:
    """24 rows, one per local hour 0..23 (23 or 25 on clock-change days are folded to 24 by
    hour of day): hour, pv_kw, load_kw, battery_kw (+ charging, - giving), grid_kw (+ buying,
    - selling), soc_pct. Hours without a measurement are 0 kW and keep the last charge level."""
    local = slots.assign(lt=slots["ts"].dt.tz_convert(tz))
    d = local[local["lt"].dt.date == day]
    by = d.groupby(d["lt"].dt.hour)
    out = pd.DataFrame({"hour": range(24)})

    def col(name):
        return by[name].mean().reindex(range(24)) if name in d else pd.Series(0.0, index=range(24))

    out["pv_kw"] = col("pv_kw").fillna(0).to_numpy()
    out["load_kw"] = col("load_kw").fillna(0).to_numpy()
    out["battery_kw"] = (
        col("battery_in_kw").fillna(0) - col("battery_out_kw").fillna(0)
    ).to_numpy()
    out["grid_kw"] = (col("grid_in_kw").fillna(0) - col("grid_out_kw").fillna(0)).to_numpy()
    soc = col("soc_pct").ffill().bfill()
    out["soc_pct"] = soc.fillna(0).to_numpy()
    return out


STANDS_OUT = 0.75  # an hour counts as a run if it is this share of the device's kW above normal


def find_runs(load_kw: list[float], loads) -> tuple[dict[str, int], list[float]]:
    """Which devices ran on a measured day, and what the rest of the house used.

    A meter sees the whole house, not each device. So a run is recognised by its size: hours in
    a row that stand out from the day's normal level (its median) by about the device's power.
    The clearest such hours are taken as its run, the largest device first. This is an estimate:
    an oven can look like a dryer. A device without such hours did not run that day.

    `loads`: demo_site.FlexLoad (key, kw, hours). Returns the start hour per device found, and
    the 24 hourly kW without those runs; the two always add up to the measured load."""
    rest = [float(x) for x in load_kw]
    normal = float(pd.Series(rest).median())
    starts = {}
    for f in sorted(loads, key=lambda f: -f.kw):
        needed = max(f.kw, normal + STANDS_OUT * f.kw)  # never take out more than was used
        found = [
            s
            for s in range(len(rest) - f.hours + 1)
            if all(kw >= needed for kw in rest[s : s + f.hours])
        ]
        if not found:
            continue
        start = max(found, key=lambda s: sum(rest[s : s + f.hours]))
        for h in range(start, start + f.hours):
            rest[h] -= f.kw
        starts[f.key] = start
    return starts, rest


RECENT_DAYS = 28  # four whole weeks, so every weekday counts the same


def expected_load(
    slots: pd.DataFrame, loads, tz: str, days: list[date], forecast: pd.DataFrame | None = None
) -> dict[date, list[float]] | None:
    """What the house is expected to use on each of `days`, 24 hourly kW, without its flexible
    devices (the plan adds those itself, so they must not count twice).

    From the consumption forecast (offpeak/forecast/load_model.py: day, hour, kw) for the days
    it covers, else the average of the last four measured weeks. None with less than a week."""
    recent = full_days(slots, tz)[-RECENT_DAYS:]
    if len(recent) < 7:
        return None
    local_day = slots["ts"].dt.tz_convert(tz).dt.date
    total, rest = [0.0] * 24, [0.0] * 24
    for day in recent:
        load = hourly_day(slots[local_day == day], day, tz)["load_kw"].tolist()
        without = find_runs(load, loads)[1]
        total = [a + b / len(recent) for a, b in zip(total, load, strict=True)]
        rest = [a + b / len(recent) for a, b in zip(rest, without, strict=True)]
    out = {day: rest for day in days}
    if forecast is not None:
        devices = [a - b for a, b in zip(total, rest, strict=True)]
        for day, rows in forecast.groupby("day"):
            key = pd.Timestamp(day).date()
            if key in out:
                kw = rows.sort_values("hour")["kw"].tolist()
                out[key] = [max(0.0, a - b) for a, b in zip(kw, devices, strict=True)]
    return out
