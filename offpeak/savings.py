"""What the Offpeak plan would have saved on past days with their real prices.

The saving is only what planning adds. Both bills of a day have the same solar power, the same
battery, the same tariff and the same devices; only the hours the devices run differ (and, for
a business, which hours its battery saves its charge for). So solar power, used directly or out
of the battery, is in both bills and never counts as an Offpeak saving.

- A home with measurements (replay_measured): its real days. The bill without Offpeak is that of
  the measured grid power; the device runs are found in the measured consumption.
- A business, or a home without measurements (replay): its components, run through the energy
  model with the weather that actually happened.

What is left in a battery at midnight is passed on to the next day, for each plan its own.

Assumption, said openly on the page: the replay plans with the day's real weather and
consumption, as if the forecast had been perfect, so savings come out a little better than in
real use.
"""

from dataclasses import replace

import pandas as pd

from offpeak import components as comp
from offpeak.demo_site import Plan, QuickCost, apply_tariff, hourly_inputs, plan_day
from offpeak.load import measured
from offpeak.tariffs import bill

# What a kWh left in the battery at midnight is worth to the plan, as a share of the day's
# middle price. Without it the plan would empty the battery every evening just because the
# day's bill ends at midnight.
LEFT = 0.5


def _worth_ct(inputs: pd.DataFrame) -> float:
    return LEFT * float(inputs["import_ct"].median())


def replay_day(
    day, prices: pd.DataFrame, weather: pd.DataFrame, comps, tariff, tz: str, start_kwh=None
) -> dict:
    """One past day: both bills, the saving, and per flexible machine its usual and planned
    run hours and its own saving. start_kwh: what each plan's battery holds at midnight."""
    assets, _ = comp.site_model(comps)
    inputs = apply_tariff(hourly_inputs(prices, weather, tz, assets), tariff, day)
    result = comp.site_day(inputs, comps, tariff, start_kwh, _worth_ct(inputs))
    bill = result["bill"]
    devices = []
    for c in result["components"]:
        if c["role"] != "flexible":  # the battery has no row: storing solar power is not ours
            continue
        a = c["analytics"]
        saving = a["usual"]["cost_eur"] - a["offpeak"]["cost_eur"]
        devices.append(
            {
                "id": c["id"],
                "name": c["name"],
                "role": c["role"],
                "saving_eur": round(saving, 2),
                "usual": c["advice"].get("usual", ""),
                "plan": c["advice"].get("best", ""),
                "offpeak_kw": result["series"]["offpeak"][c["id"]],
                "usual_kw": result["series"]["usual"][c["id"]],
            }
        )
    rows = result["rows"]["offpeak"]
    gen = sum(r["pv_kw"] + r["wind_kw"] for r in rows)
    used = sum(min(r["pv_kw"] + r["wind_kw"], r["load_kw"] + max(r["battery_kw"], 0)) for r in rows)
    return {
        "date": str(day),
        "usual_eur": round(bill["usual"]["total"], 2),
        "plan_eur": round(bill["offpeak"]["total"], 2),
        "saving_eur": round(bill["usual"]["total"] - bill["offpeak"]["total"], 2),
        "own_pct": round(used / gen * 100) if gen else 0,
        "price_ct": [round(r.get("import_ct", r["price_ct"]), 2) for r in rows],
        "spot_ct": [round(r["price_ct"], 2) for r in rows],
        "devices": devices,
        "left_kwh": result["left_kwh"],
    }


def replay(prices: pd.DataFrame, weather: pd.DataFrame, comps, tariff, tz: str, days) -> list[dict]:
    """Replay every given day that has a full day of prices."""
    local = prices["ts"].dt.tz_convert(tz).dt.date
    wlocal = weather["ts"].dt.tz_convert(tz).dt.date
    out = []
    left = None  # the first day starts with a half full battery, in both plans
    for day in days:
        p = prices[local == day]
        w = weather[wlocal == day]
        if p.empty or (p["resolution_min"] / 60).sum() < 23:
            continue
        if w.empty or w["gti_wm2"].isna().mean() > 0.5:
            continue  # no measured weather for this day: skip it rather than guess
        found = replay_day(day, p, w, comps, tariff, tz, left)
        left = found.pop("left_kwh")
        out.append(found)
    return out


def replay_measured(prices: pd.DataFrame, slots: pd.DataFrame, comps, tariff, tz: str, days):
    """A home's measured days, in the shape of replay(). Days without a full day of
    measurements or prices are left out.

    The day is worked out once as it was and once per device, each time with one more device at
    its planned hour. So every device gets exactly what its own move saved, and together they
    are the saving. Each of these versions keeps its own battery charge from day to day."""
    assets, loads = comp.site_model(comps)
    devices = sorted(loads, key=lambda f: -f.kw)
    names = {c.id: c.name for c in comps}
    known = set(measured.full_days(slots, tz))
    price_day = prices["ts"].dt.tz_convert(tz).dt.date
    local_day = slots["ts"].dt.tz_convert(tz).dt.date
    left: list[float] | None = None
    out = []
    for day in days:
        p = prices[price_day == day]
        if day not in known or (p["resolution_min"] / 60).sum() < 23:
            continue
        m = measured.hourly_day(slots[local_day == day], day, tz)
        if left is None:  # the first day starts with the charge the battery really had
            left = [m["soc_pct"].iloc[0] / 100 * assets.battery_kwh] * (len(devices) + 1)
        usual, rest = measured.find_runs(m["load_kw"].tolist(), loads)
        ran = [f for f in loads if f.key in usual]
        inputs = hourly_inputs(p, None, tz, assets).assign(
            pv_kw=m["pv_kw"], wind_kw=0.0, base_kw=rest
        )
        inputs = apply_tariff(inputs, tariff, day)
        planned = plan_day(
            inputs,
            tariff,
            replace(assets, start_kwh=left[-1]),
            tuple(replace(f, usual_start=usual[f.key]) for f in ran),
            _worth_ct(inputs),
            steer_battery=False,
        ).starts
        costs, sold = [], 0.0
        for i in range(len(devices) + 1):  # i = how many devices run at their planned hour
            moved = {f.key for f in devices[:i]}
            starts = {k: planned[k] if k in moved else s for k, s in usual.items()}
            day_cost = QuickCost(inputs, tariff, replace(assets, start_kwh=left[i]), tuple(ran))
            grid, left[i] = day_cost.run(Plan(starts, smart_battery=False))
            costs.append(day_cost.euros(grid))
            if i == 0:
                sold = sum(-g for g in grid if g < 0)
        saving = costs[0] - costs[-1]
        real = costs[0]  # without a measured grid (its columns are optional): the model's bill
        if "grid_in_kw" in slots and slots.loc[local_day == day, "grid_in_kw"].notna().any():
            real = bill(m["grid_kw"], inputs, tariff).total  # what the day really cost
            sold = (-m["grid_kw"]).clip(lower=0).sum()
        sun = m["pv_kw"].sum()
        out.append(
            {
                "date": str(day),
                "usual_eur": round(real, 4),
                "plan_eur": round(real - saving, 4),
                "saving_eur": round(saving, 4),
                "own_pct": round(max(0.0, 1 - sold / sun) * 100) if sun else 0,
                "price_ct": inputs["import_ct"].round(2).tolist(),
                "spot_ct": inputs["price_ct"].round(2).tolist(),
                "devices": [
                    {
                        "id": f.key,
                        "name": names[f.key],
                        "role": "flexible",
                        "saving_eur": round(costs[i] - costs[i + 1], 4),
                        "usual": _hours(f, usual),
                        "plan": _hours(f, planned),
                        "usual_kw": _run_kw(f, usual),
                        "offpeak_kw": _run_kw(f, planned),
                    }
                    for i, f in enumerate(devices)
                ],
            }
        )
    return out


def _hours(f, starts: dict[str, int]) -> str:
    """A run as text, "14:00–15:00"; empty if the device did not run."""
    if f.key not in starts:
        return ""
    return f"{starts[f.key]:02d}:00–{(starts[f.key] + f.hours) % 24:02d}:00"


def _run_kw(f, starts: dict[str, int]) -> list[float]:
    first = starts.get(f.key)
    return [f.kw if first is not None and first <= h < first + f.hours else 0.0 for h in range(24)]


def summary(days: list[dict]) -> dict:
    """Totals over the replayed days."""
    if not days:
        # the same keys the pages read, so an empty period never breaks them
        return {"days": 0, "saving_eur": 0.0, "usual_eur": 0.0, "plan_eur": 0.0, "share_pct": 0.0}
    saving = sum(d["saving_eur"] for d in days)
    usual = sum(d["usual_eur"] for d in days)
    best = max(days, key=lambda d: d["saving_eur"])
    by_device: dict[str, float] = {}
    for d in days:
        for dev in d["devices"]:
            by_device[dev["name"]] = by_device.get(dev["name"], 0.0) + dev["saving_eur"]
    return {
        "days": len(days),
        "saving_eur": round(saving, 2),
        "usual_eur": round(usual, 2),
        "plan_eur": round(sum(d["plan_eur"] for d in days), 2),
        # in summer a home earns more than it pays; a share of such a bill means nothing
        "share_pct": round(saving / usual * 100, 1) if usual > 0 else 0.0,
        "first_day": days[0]["date"],
        "last_day": days[-1]["date"],
        "per_day_eur": round(saving / len(days), 2),
        "best_day": best["date"],
        "best_day_eur": best["saving_eur"],
        "by_device": {k: round(v, 2) for k, v in sorted(by_device.items(), key=lambda x: -x[1])},
    }
