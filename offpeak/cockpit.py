"""Simulation cockpit: when should each machine run in the coming days, and what does that save?

The hours ahead come with a price (published for today and tomorrow, forecast after that) and
the site's expected own surplus power (solar and wind minus the base load). For one machine,
a start time costs: for each hour it runs, the part covered by surplus at the export price
(what that power would have earned) and the rest at the all-in import price.

Machines are placed one after another, largest first; each uses up the surplus it takes, so
two machines never count the same sunshine twice. app/ui/web/cockpit.html runs the same
search in the browser, so sliders react at once; tests/test_cockpit.py pins the rules.
"""

from dataclasses import dataclass

import pandas as pd

from offpeak.components import clean_name


@dataclass
class Machine:
    name: str
    kw: float
    hours: int  # job length
    earliest: int  # earliest start, local hour
    latest_end: int  # must be done by, local hour (24 = midnight)
    usual_start: int  # when it runs today, for comparison


MAX_MACHINES = 20


def _number(value, low: float, high: float, default: float) -> float:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return default
    return default if x != x else min(high, max(low, x))  # x != x: not a number


def clean_machines(raw) -> list[dict]:
    """Check a machine list sent back by the browser before it is saved: known fields only,
    numbers inside the slider ranges, and the job fitting between earliest start and done-by."""
    if not isinstance(raw, list):
        return []
    out = []
    for m in raw[:MAX_MACHINES]:
        if not isinstance(m, dict):
            continue
        name = clean_name(m.get("name"), "Machine")  # text only, at most 60 characters
        hours = int(_number(m.get("hours"), 1, 12, 2))
        earliest = int(_number(m.get("earliest"), 0, 23, 0))
        latest_end = int(_number(m.get("latest_end"), 1, 24, 24))
        if earliest + hours > latest_end:  # same rule as the sliders
            latest_end = min(24, earliest + hours)
            earliest = latest_end - hours
        out.append(
            {
                "name": name,
                "kw": _number(m.get("kw"), 1, 100, 10),
                "hours": hours,
                "earliest": earliest,
                "latest_end": latest_end,
                "usual_start": int(_number(m.get("usual_start"), 0, 23, 8)),
            }
        )
    return out


@dataclass
class Own:
    """Own power a run can take in each hour without the site buying more later (own_power)."""

    free: list[float]  # kW that would be sold otherwise
    spare: list[float]  # kWh the battery holds and will not miss
    give: list[float]  # kW the battery can still give


def own_used(start: int, m: Machine, own: Own | list[float]) -> list[float]:
    """kW of own power the run gets in each of its hours: first what would be sold, then the
    battery. The battery's charge is shared by all hours of the run: what the first hour takes
    is gone for the second. `own` may also be a plain surplus per hour (no battery)."""
    if not isinstance(own, Own):
        return [min(m.kw, own[h]) for h in range(start, start + m.hours)]
    out, taken = [], 0.0
    for h in range(start, start + m.hours):
        free = min(m.kw, own.free[h])
        battery = max(0.0, min(m.kw - free, own.give[h], own.spare[h] - taken))
        taken += battery
        out.append(free + battery)
    return out


def use_up(start: int, m: Machine, left: Own) -> None:
    """Take what a run uses out of `left`, so that the next machine does not count it again.
    Battery charge is gone for all hours between the sunny ones before and after the run:
    surplus solar power refills it."""
    first, end = start, start + m.hours
    while first > 0 and left.free[first - 1] <= 0:
        first -= 1
    while end < len(left.free) and left.free[end] <= 0:
        end += 1
    taken = 0.0
    for h, own in enumerate(own_used(start, m, left), start):
        free = min(own, left.free[h])
        left.free[h] -= free
        left.give[h] -= own - free
        taken += own - free
    for h in range(first, end):
        left.spare[h] = max(0.0, left.spare[h] - taken)


def job_cost(
    start: int, m: Machine, buy: list[float], sell: list[float], surplus: Own | list[float]
) -> float:
    """Euros for running `m` from hour index `start` (prices in ct/kWh, surplus in kW)."""
    cost = 0.0
    for h, own in enumerate(own_used(start, m, surplus), start):
        cost += (own * sell[h] + (m.kw - own) * buy[h]) / 100
    return cost


def starts(day_start: int, m: Machine, n_hours: int, not_before: int = 0) -> range:
    """Allowed start indices on the day that begins at hour index `day_start`; never before
    `not_before` (the current hour), since a job cannot start in the past."""
    first = max(day_start + m.earliest, not_before)
    last = min(day_start + m.latest_end - m.hours, n_hours - m.hours)
    return range(first, last + 1)


def best_start(
    day_start: int, m: Machine, buy, sell, surplus, not_before: int = 0
) -> tuple[int, float] | None:
    """Cheapest allowed start on that day and its cost, or None if the job does not fit."""
    options = [
        (s, job_cost(s, m, buy, sell, surplus)) for s in starts(day_start, m, len(buy), not_before)
    ]
    return min(options, key=lambda x: x[1]) if options else None


def plan(machines: list[Machine], day_start: int, buy, sell, surplus) -> list[dict]:
    """Place every machine on one day, largest first. Each result: name, start, cost, the
    usual cost and the saving (index of hours relative to the horizon)."""
    left = list(surplus)
    out = []
    for m in sorted(machines, key=lambda m: -m.kw):
        found = best_start(day_start, m, buy, sell, left)
        if found is None:
            out.append({"name": m.name, "start": None})
            continue
        start, cost = found
        usual = day_start + m.usual_start
        usual_cost = job_cost(usual, m, buy, sell, left) if usual + m.hours <= len(buy) else None
        for h in range(start, start + m.hours):
            left[h] = max(0.0, left[h] - m.kw)
        out.append(
            {
                "name": m.name,
                "start": start,
                "cost": cost,
                "usual_cost": usual_cost,
                "saving": None if usual_cost is None else usual_cost - cost,
            }
        )
    return out


def site_machines(components) -> list[dict]:
    """The flexible components of a site (offpeak.components) as cockpit machines. An EV
    charger counts once per charge point."""
    return [
        {
            "name": c.name,
            "kw": c.p("kw") * (c.p("count") if c.kind == "ev_charger" else 1),
            "hours": int(c.p("hours")),
            "earliest": int(c.p("earliest")),
            "latest_end": int(c.p("latest_end")),
            "usual_start": int(c.p("usual_start")),
        }
        for c in components
        if c.spec.role == "flexible"
    ]


def week_plan(hours: dict, machines: list[Machine], now_index: int) -> list[dict]:
    """Every machine at its cheapest start in the coming days, as the cockpit's "best day
    this week" (app/ui/web/cockpit.html, planAll): largest first, each using up the own
    surplus it takes, never starting before the current hour. Compared with the next run
    at its usual time. `hours` comes from horizon(); results are in the order of `machines`:
    name, start and end (hour index or None), cost, usual_cost, saving (euros), forecast
    (True if any hour of the run has a forecast price, not a published one)."""
    buy, sell, n = hours["buy"], hours["sell"], len(hours["buy"])
    left = own_of(hours)
    day_starts = [d["start"] for d in hours["days"]]
    out: dict[int, dict] = {}
    for i in sorted(range(len(machines)), key=lambda i: -machines[i].kw):
        m = machines[i]
        options = [
            (job_cost(s, m, buy, sell, left), s)
            for d in day_starts
            for s in starts(d, m, n, not_before=now_index)
        ]
        if not options:
            out[i] = {"name": m.name, "start": None}
            continue
        cost, start = min(options)
        usual = next(
            (
                d + m.usual_start
                for d in day_starts
                if d + m.usual_start >= now_index and d + m.usual_start + m.hours <= n
            ),
            None,
        )
        usual_cost = None if usual is None else job_cost(usual, m, buy, sell, left)
        use_up(start, m, left)
        out[i] = {
            "name": m.name,
            "start": start,
            "end": start + m.hours,
            "cost": cost,
            "usual_start": usual,
            "usual_cost": usual_cost,
            "saving": None if usual_cost is None else usual_cost - cost,
            "forecast": any(k == "forecast" for k in hours["kind"][start : start + m.hours]),
        }
    return [out[i] for i in range(len(machines))]


def when(hours: dict, start: int, length: int) -> str:
    """A run as people read it: "Fri 13 Nov · 10:00–18:00" (local time)."""
    day = [d for d in hours["days"] if d["start"] <= start][-1]
    end = (hours["hour"][start + length - 1] + 1) % 24
    return f"{day['name']} · {hours['hour'][start]:02d}:00–{end:02d}:00"


def describe_plan(hours: dict, plan: list[dict], machines: list[Machine]) -> dict:
    """The week plan for the dashboard: one row per machine (name, when, usual, saving,
    forecast, cost) and the total saving of the machines that have a usual run to compare."""
    rows = []
    for p, m in zip(plan, machines, strict=True):
        row = {"name": p["name"], "when": None, "usual": None, "saving": None}
        if p["start"] is not None:
            row |= {
                "when": when(hours, p["start"], m.hours),
                "cost": p["cost"],
                "saving": p["saving"],
                "forecast": p["forecast"],
            }
            if p["usual_start"] is not None:
                row["usual"] = when(hours, p["usual_start"], m.hours)
        rows.append(row)
    savings = [r["saving"] for r in rows if r["saving"] is not None]
    return {"rows": rows, "total": sum(max(0.0, x) for x in savings), "compared": len(savings)}


# ── The hours ahead, for the cockpit view ───────────────────────────────────


def own_of(hours: dict) -> Own:
    """The own power in the hours ahead (horizon), as a copy that a plan may use up."""
    if "own" in hours:
        return Own(**{k: list(v) for k, v in hours["own"].items()})
    none = [0.0] * len(hours["surplus"])
    return Own(list(hours["surplus"]), none, list(none))


def own_power(net_kw: list[float], battery_kwh: float, battery_kw: float) -> Own:
    """What a machine can take in each hour without the site buying more later: it costs only
    the feed-in payment lost. That is the power that would be sold, plus what the battery
    can give and get back from solar power that would be sold later. Without this, a run in the
    evening would look expensive although the battery covers it, and moving it would count as a
    saving that solar and battery already make.

    net_kw: own power minus base load per hour (negative: the site needs more than it makes).
    ponytail: the battery starts half full (its real charge is not known live)."""
    kwh = battery_kwh / 2
    flow, held, sold = [], [], []
    for x in net_kw:
        if x > 0:
            f = min(x, battery_kw, battery_kwh - kwh)
        else:
            f = -min(-x, battery_kw, kwh)
        kwh += f
        flow.append(f)
        held.append(kwh)
        sold.append(max(0.0, x - f))
    # backwards: charge can be spared if it is never missing before sold power refills it. What
    # is held at the end counts as needed, because nothing is known about the time after.
    out = [0.0] * len(net_kw)  # kWh to spare in each hour
    spare = 0.0
    for i in range(len(net_kw) - 1, -1, -1):
        if i + 1 < len(net_kw):
            spare = min(held[i], sold[i + 1] + spare)
        out[i] = spare
    return Own(sold, out, [battery_kw + f for f in flow])


def horizon(
    published: pd.Series,
    forecast: pd.DataFrame,
    gen: pd.DataFrame,
    base_kw: float | dict,
    tariff,
    tz: str,
    today,
    days: int = 7,
    battery_kwh: float = 0.0,
    battery_kw: float = 0.0,
) -> dict:
    """Hour by hour from today 00:00 (local) for `days` days: all-in buy price and export
    price (ct/kWh), a likely range on forecast days, the site's surplus own power (kW) and
    whether the price is published or forecast.

    published: hourly spot ct/kWh by UTC hour; forecast: ts, p10, p50, p90 (spot ct/kWh);
    gen: ts, pv_kw, wind_kw (any resolution). base_kw: one number, or per local date the 24
    hourly kW the site is expected to use. "surplus" is solar and wind minus that load; "own"
    also counts what the battery can spare (own_power) and is what a run's cost is based on."""

    from offpeak.forecast.outlook import local_day_hours
    from offpeak.tariffs import slot_prices

    day_list = [today + pd.Timedelta(days=i) for i in range(days)]
    hours = pd.DatetimeIndex([]).tz_localize("UTC")
    day_starts = []
    for d in day_list:
        day_starts.append(len(hours))
        hours = hours.append(local_day_hours(d, tz))

    fc = forecast.set_index("ts")
    spot = published.reindex(hours)
    kind = pd.Series("published", index=hours).where(spot.notna(), "forecast")
    p50 = spot.fillna(fc["p50"].reindex(hours))
    p10 = spot.fillna(fc["p10"].reindex(hours))
    p90 = spot.fillna(fc["p90"].reindex(hours))
    known = p50.notna()
    hours, p50, p10, p90, kind = hours[known], p50[known], p10[known], p90[known], kind[known]

    priced = slot_prices(pd.DataFrame({"ts": hours, "eur_mwh": p50.values * 10}), tariff)
    fees = priced["import_ct"].values - p50.values  # grid fees, levies and tax on top of spot
    g = gen.set_index("ts").resample("h").mean().reindex(hours)
    own = (g["pv_kw"].fillna(0) + g["wind_kw"].fillna(0)).values
    local = hours.tz_convert(tz)
    if isinstance(base_kw, dict):
        base = [base_kw[t.date()][t.hour] for t in local]
    else:
        base = [base_kw] * len(local)
    net = [float(x - b) for x, b in zip(own, base, strict=True)]
    power = own_power(net, battery_kwh, battery_kw)
    return {
        "t": ((hours - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(seconds=1)).tolist(),
        "hour": local.hour.tolist(),
        "buy": (p50.values + fees).round(2).tolist(),
        "buy_lo": (p10.values + fees).round(2).tolist(),
        "buy_hi": (p90.values + fees).round(2).tolist(),
        "sell": priced["export_ct"].round(2).tolist(),
        "surplus": [round(max(0.0, x), 2) for x in net],
        "own": {k: [round(x, 2) for x in v] for k, v in vars(power).items()},
        "kind": kind.tolist(),
        "days": [
            {"name": f"{pd.Timestamp(d):%a %-d %b}", "start": s}
            for d, s in zip(day_list, day_starts, strict=True)
            if s < len(hours)
        ],
    }
