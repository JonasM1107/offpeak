"""The only module that talks to the database (Supabase Postgres).

The connection string comes from the DATABASE_URL environment variable (locally from .env,
in GitHub Actions from a secret, on Streamlit Cloud from st.secrets via app/data.py).
Every write is an upsert: running a job twice never creates duplicate rows.
"""

import json
import math
import os
from datetime import datetime, timedelta
from functools import cache

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, make_url, text


def database_url() -> str | None:
    """DATABASE_URL from the environment or .env, or None if it is not set."""
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "").strip()
    return url or None


TRANSACTION_POOLER_PORT = 6543  # Supabase's pooler in transaction mode


def connect_args(url: str) -> dict:
    """Extra connection settings for Supabase's pooler in transaction mode, which the web API
    uses (docs/VERCEL.md); nothing for any other address.

    That pooler gives every transaction to whichever server connection is free. psycopg
    prepares a query on the server after a few repeats and then only calls it by name; the
    next connection does not know that name and the query fails. (Mostly writes: after a read
    SQLAlchemy rolls back, and psycopg then forgets its names.) prepare_threshold=None turns
    preparing off. connect_timeout: a visitor waits at most 5 seconds for a database that is
    down, then the API continues without it."""
    if make_url(url).port != TRANSACTION_POOLER_PORT:
        return {}
    return {"prepare_threshold": None, "connect_timeout": 5}


@cache
def get_engine(url: str) -> Engine:
    """One connection pool per database address."""
    # Supabase shows "postgresql://..."; SQLAlchemy needs to be told to use psycopg 3.
    if url.startswith("postgresql://") or url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url.split("://", 1)[1]
    return create_engine(
        url, pool_pre_ping=True, pool_size=2, max_overflow=2, connect_args=connect_args(url)
    )


def ping(engine: Engine) -> None:
    """Raises if the database does not answer a query. Connecting alone proves nothing: a
    pooler accepts connections even while the database behind it is down."""
    with engine.connect() as conn:
        conn.execute(text("select 1"))


def _clean(value):
    """NaN becomes NULL in the database, never 0."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    return value


# ── Prices ───────────────────────────────────────────────────────────────────

UPSERT_PRICES = text("""
    insert into prices_da (ts, zone, eur_mwh, resolution_min, source)
    values (:ts, :zone, :eur_mwh, :resolution_min, :source)
    on conflict (ts, zone) do update set
        eur_mwh = excluded.eur_mwh,
        resolution_min = excluded.resolution_min,
        source = excluded.source
""")


def upsert_prices(engine: Engine, prices: pd.DataFrame, zone: str) -> int:
    """Write prices (ts, eur_mwh, resolution_min, source). Returns the number of rows."""
    rows = [
        {
            "ts": r.ts.to_pydatetime(),
            "zone": zone,
            "eur_mwh": round(float(r.eur_mwh), 2),
            "resolution_min": int(r.resolution_min),
            "source": r.source,
        }
        for r in prices.itertuples()
    ]
    if rows:
        with engine.begin() as conn:
            conn.execute(UPSERT_PRICES, rows)
    return len(rows)


def read_prices(engine: Engine, zone: str, start: datetime, end: datetime) -> pd.DataFrame:
    """Prices with start <= ts < end, oldest first."""
    query = text("""
        select ts, eur_mwh::float as eur_mwh, resolution_min::int as resolution_min, source
        from prices_da
        where zone = :zone and ts >= :start and ts < :end
        order by ts
    """)
    with engine.connect() as conn:
        df = pd.read_sql(query, conn, params={"zone": zone, "start": start, "end": end})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return df


# ── Weather ──────────────────────────────────────────────────────────────────

WEATHER_COLUMNS = [
    "gti_wm2",
    "ghi_wm2",
    "precip_mm",
    "temp_c",
    "cloud_pct",
    "wind_ms",
    "weather_code",
]

UPSERT_WEATHER = text(f"""
    insert into weather_fc (site_id, run_at, ts, {", ".join(WEATHER_COLUMNS)})
    values (:site_id, :run_at, :ts, {", ".join(":" + c for c in WEATHER_COLUMNS)})
    on conflict (site_id, run_at, ts) do update set
        {", ".join(f"{c} = excluded.{c}" for c in WEATHER_COLUMNS)}
""")


def upsert_weather(engine: Engine, weather: pd.DataFrame, site_id: int, run_at: datetime) -> int:
    """Write one forecast run for one site. Returns the number of rows."""
    rows = []
    for r in weather.to_dict("records"):
        row = {"site_id": site_id, "run_at": run_at, "ts": r["ts"].to_pydatetime()}
        row |= {c: _clean(r.get(c)) for c in WEATHER_COLUMNS}
        if row["weather_code"] is not None:
            row["weather_code"] = int(row["weather_code"])
        rows.append(row)
    if rows:
        with engine.begin() as conn:
            conn.execute(UPSERT_WEATHER, rows)
    return len(rows)


def read_latest_weather(
    engine: Engine, site_id: int, start: datetime, end: datetime
) -> tuple[pd.DataFrame, datetime | None]:
    """For each slot the newest forecast we have, plus when that newest run was fetched."""
    query = text(f"""
        select distinct on (ts) ts, run_at, {", ".join(WEATHER_COLUMNS)}
        from weather_fc
        where site_id = :site_id and ts >= :start and ts < :end
        order by ts, run_at desc
    """)
    with engine.connect() as conn:
        df = pd.read_sql(query, conn, params={"site_id": site_id, "start": start, "end": end})
    if df.empty:
        return df, None
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    latest_run = pd.to_datetime(df["run_at"], utc=True).max().to_pydatetime()
    return df.drop(columns="run_at"), latest_run


# ── Job log ──────────────────────────────────────────────────────────────────


def log_job(
    engine: Engine,
    job: str,
    started_at: datetime,
    finished_at: datetime,
    status: str,
    rows_written: int = 0,
    message: str | None = None,
) -> None:
    """One row per job run, success or failure, for the status page."""
    with engine.begin() as conn:
        conn.execute(
            text("""
                insert into job_runs (job, started_at, finished_at, status, rows_written, message)
                values (:job, :started_at, :finished_at, :status, :rows_written, :message)
            """),
            {
                "job": job,
                "started_at": started_at,
                "finished_at": finished_at,
                "status": status,
                "rows_written": rows_written,
                "message": message[:1000] if message else None,
            },
        )


def recent_job_runs(engine: Engine, limit: int = 10) -> pd.DataFrame:
    query = text("""
        select job, started_at, finished_at, status, rows_written, message
        from job_runs order by started_at desc limit :limit
    """)
    with engine.connect() as conn:
        df = pd.read_sql(query, conn, params={"limit": limit})
    for col in ("started_at", "finished_at"):
        df[col] = pd.to_datetime(df[col], utc=True)
    return df


# ── Site components ──────────────────────────────────────────────────────────


def read_components(engine: Engine, site_id: int, profile: str = "business") -> list[dict]:
    """The site's components of this profile, oldest first: dicts with id, kind, name,
    params, profile."""
    query = text("""
        select id, kind, name, params, profile from site_components
        where site_id = :site_id and profile = :profile order by created_at, id
    """)
    with engine.connect() as conn:
        rows = conn.execute(query, {"site_id": site_id, "profile": profile}).mappings().all()
    return [dict(r) for r in rows]


UPSERT_COMPONENT = text("""
    insert into site_components (id, site_id, kind, name, params, profile)
    values (:id, :site_id, :kind, :name, cast(:params as jsonb), :profile)
    on conflict (id) do update set
        kind = excluded.kind, name = excluded.name, params = excluded.params
    where site_components.site_id = excluded.site_id
      and site_components.profile = excluded.profile
""")


def _component_rows(site_id: int, components: list[dict], profile: str) -> list[dict]:
    return [
        {
            "id": c["id"],
            "site_id": site_id,
            "kind": c["kind"],
            "name": c["name"],
            "params": json.dumps(c["params"]),
            "profile": profile,
        }
        for c in components
    ]


def save_components(
    engine: Engine, site_id: int, components: list[dict], profile: str = "business"
) -> None:
    """Insert or update components (dicts with id, kind, name, params). An existing row is
    only updated if it belongs to the same site and profile: an id from another site or
    profile is never taken over."""
    rows = _component_rows(site_id, components, profile)
    if rows:
        with engine.begin() as conn:
            conn.execute(UPSERT_COMPONENT, rows)


def delete_component(
    engine: Engine, component_id: str, site_id: int | None = None, profile: str | None = None
) -> None:
    """Delete a component; with site_id and profile, only if it belongs to them."""
    query = "delete from site_components where id = :id"
    if site_id is not None:
        query += " and site_id = :site_id"
    if profile is not None:
        query += " and profile = :profile"
    with engine.begin() as conn:
        conn.execute(text(query), {"id": component_id, "site_id": site_id, "profile": profile})


def replace_components(
    engine: Engine, site_id: int, components: list[dict], profile: str = "business"
) -> None:
    """Make the site's components of this profile exactly this list (the site designer's
    save).

    One transaction for the delete and the insert-or-update: if anything fails, the site
    keeps its old components instead of ending up half old, half new. Components that stay
    are updated in place, so they keep their place in the list (it is ordered by when each
    was first saved). Like save_components, it never deletes or takes over a row of another
    site or profile."""
    keep = [c["id"] for c in components]
    with engine.begin() as conn:
        conn.execute(
            text("""
                delete from site_components
                where site_id = :s and profile = :p and not (id = any(:keep))
            """),
            {"s": site_id, "p": profile, "keep": keep},
        )
        rows = _component_rows(site_id, components, profile)
        if rows:
            conn.execute(UPSERT_COMPONENT, rows)


# ── Simulation cockpit machines ─────────────────────────────────────────────


def read_machines(engine: Engine, site_id: int, profile: str = "business") -> list[dict] | None:
    """The cockpit machines saved for the site, or None if none were ever saved."""
    query = text("""
        select machines from cockpit_machines where site_id = :site_id and profile = :profile
    """)
    with engine.connect() as conn:
        row = conn.execute(query, {"site_id": site_id, "profile": profile}).first()
    return None if row is None else list(row[0])


def save_machines(
    engine: Engine, site_id: int, machines: list[dict], profile: str = "business"
) -> bool:
    """Replace the site's cockpit machines with this list (an empty list is kept as empty).
    A site saved under another profile is left alone: then False (nothing was saved)."""
    query = text("""
        insert into cockpit_machines (site_id, machines, updated_at, profile)
        values (:site_id, cast(:machines as jsonb), now(), :profile)
        on conflict (site_id) do update set
            machines = excluded.machines, updated_at = excluded.updated_at
        where cockpit_machines.profile = excluded.profile
    """)
    params = {"site_id": site_id, "machines": json.dumps(machines), "profile": profile}
    with engine.begin() as conn:
        return conn.execute(query, params).rowcount > 0


# ── Accounts: the role of each account ──────────────────────────────────────


def read_role(engine: Engine, email: str) -> str | None:
    """The role stored for this account ("home" or "business"), or None if it has none."""
    query = text("select role from accounts where email = :email")
    with engine.connect() as conn:
        row = conn.execute(query, {"email": email}).first()
    return None if row is None else row[0]


def claim_role(engine: Engine, email: str, role: str) -> str:
    """Store the role for an account that has none yet, and return the account's role. An
    account that already has a role keeps it (the database decides, so two sign-ins at
    the same moment cannot give one account two roles)."""
    query = text("""
        insert into accounts (email, role) values (:email, :role)
        on conflict (email) do nothing
    """)
    with engine.begin() as conn:
        conn.execute(query, {"email": email, "role": role})
    return read_role(engine, email)


# ── Wrong logins, counted for every copy of the web API together ─────────────


def take_login_try(engine: Engine, key: str, limit: int, pause: timedelta) -> int | None:
    """Use up one try for `key` (offpeak/auth.py: attempt_key) and return its number, or None
    if `limit` tries were already used within `pause`. The try is stored before the password
    is checked, and the lock lets only one request per key in at a time: otherwise a hundred
    guesses sent at the same moment would all be counted as the first."""
    with engine.begin() as conn:  # the lock is released at the end of this transaction
        conn.execute(text("select pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
        conn.execute(
            text("delete from login_attempts where at < clock_timestamp() - :pause"),
            {"pause": pause},
        )
        used = conn.execute(
            text("select count(*) from login_attempts where email_key = :key"), {"key": key}
        ).scalar()
        if used >= limit:
            return None
        return conn.execute(
            text(
                "insert into login_attempts (email_key, at) values (:key, clock_timestamp())"
                " returning id"
            ),
            {"key": key},
        ).scalar()


def give_back_login_try(engine: Engine, number: int) -> None:
    """The password was right: that try does not count."""
    with engine.begin() as conn:
        conn.execute(text("delete from login_attempts where id = :id"), {"id": number})


# ── Weather drivers for the price model ─────────────────────────────────────

DRIVER_COLUMNS = {"wind": "wind_share", "sun": "sun_wm2", "temp": "temp_c"}


def _clean(value) -> float | None:
    return None if value is None or (isinstance(value, float) and math.isnan(value)) else value


def upsert_drivers(engine: Engine, drivers: pd.DataFrame) -> int:
    """Write the wide table from offpeak.weather.price_drivers (index ts, columns wind_1 ..
    temp_7) as one row per hour and lead. Returns the number of rows."""
    rows = []
    for ts, r in drivers.iterrows():
        for lead in range(1, 8):
            values = {db: _clean(r.get(f"{name}_{lead}")) for name, db in DRIVER_COLUMNS.items()}
            if any(v is not None for v in values.values()):
                rows.append({"ts": ts.to_pydatetime(), "lead": lead, **values})
    query = text("""
        insert into weather_drivers (ts, lead, wind_share, sun_wm2, temp_c)
        values (:ts, :lead, :wind_share, :sun_wm2, :temp_c)
        on conflict (ts, lead) do update set wind_share = excluded.wind_share,
            sun_wm2 = excluded.sun_wm2, temp_c = excluded.temp_c
    """)
    if rows:
        with engine.begin() as conn:
            conn.execute(query, rows)
    return len(rows)


def read_drivers(engine: Engine, start: datetime, end: datetime) -> pd.DataFrame:
    """Drivers with start <= ts < end in the same wide shape as fetch_drivers returns."""
    query = text("""
        select ts, lead, wind_share, sun_wm2, temp_c from weather_drivers
        where ts >= :start and ts < :end order by ts, lead
    """)
    with engine.connect() as conn:
        long = pd.read_sql(query, conn, params={"start": start, "end": end})
    if long.empty:
        return pd.DataFrame()
    long["ts"] = pd.to_datetime(long["ts"], utc=True)
    wide = long.pivot(index="ts", columns="lead")
    short = {db_col: name for name, db_col in DRIVER_COLUMNS.items()}  # wind_share -> wind
    wide.columns = [f"{short[db_col]}_{lead}" for db_col, lead in wide.columns]
    return wide.astype(float).rename_axis(None)


# ── Offpeak Intelligence price outlook ───────────────────────────────────────


def save_outlook(engine: Engine, out: pd.DataFrame, based_on: datetime) -> int:
    """Replace the stored outlook with `out` (ts, day, lead, p10, p50, p90, miss_ct), which
    starts after the published price hour `based_on`. Returns the number of rows."""
    rows = [
        {
            "ts": r.ts.to_pydatetime(),
            "day": r.day,
            "lead": int(r.lead),
            "p10": float(r.p10),
            "p50": float(r.p50),
            "p90": float(r.p90),
            "miss_ct": _clean(float(r.miss_ct)) if hasattr(r, "miss_ct") else None,
            "based_on": based_on,
        }
        for r in out.itertuples()
    ]
    insert = text("""
        insert into price_outlook (ts, day, lead, p10, p50, p90, miss_ct, based_on, made_at)
        values (:ts, :day, :lead, :p10, :p50, :p90, :miss_ct, :based_on, now())
    """)
    with engine.begin() as conn:  # one transaction: readers never see half an outlook
        conn.execute(text("delete from price_outlook"))
        if rows:
            conn.execute(insert, rows)
    return len(rows)


def read_outlook(engine: Engine) -> pd.DataFrame:
    """The stored outlook, oldest hour first (empty if none)."""
    query = text("""
        select ts, day, lead::int as lead, p10::float as p10, p50::float as p50,
               p90::float as p90, miss_ct::float as miss_ct, based_on, made_at
        from price_outlook order by ts
    """)
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)
    for col in ("ts", "based_on", "made_at"):
        df[col] = pd.to_datetime(df[col], utc=True)
    return df


MEASURED = (
    "pv_kw",
    "load_kw",
    "grid_in_kw",
    "grid_out_kw",
    "battery_in_kw",
    "battery_out_kw",
    "soc_pct",
)


def _profile(profile: str) -> str:
    """Measurements are only ever read or written for one profile: a household's never reach a
    business's models, and the other way round."""
    from offpeak.roles import normal_role

    checked = normal_role(profile)
    if checked is None:
        raise ValueError(f"Unknown profile: {profile!r}")
    return checked


def save_measurements(
    engine: Engine, site_id: int, profile: str, slots: pd.DataFrame, source: str = "import"
) -> int:
    """Upsert 15-minute measurements (offpeak/load: ts and the MEASURED columns) of one site.
    A slot already stored for this site is replaced. Refuses to write over another profile's
    rows of the same site. Returns the number of rows."""
    profile = _profile(profile)
    with engine.connect() as conn:
        other = conn.execute(
            text("select 1 from site_measurements where site_id = :s and profile <> :p limit 1"),
            {"s": site_id, "p": profile},
        ).first()
    if other:
        raise ValueError(f"Site {site_id} already has measurements of another profile")
    rows = [
        {
            "site_id": site_id,
            "profile": profile,
            "ts": r.ts.to_pydatetime(),
            "source": source,
            **{c: _clean(getattr(r, c, None)) for c in MEASURED},
        }
        for r in slots.itertuples()
    ]
    cols = ", ".join(MEASURED)
    query = text(f"""
        insert into site_measurements (site_id, profile, ts, source, {cols})
        values (:site_id, :profile, :ts, :source, {", ".join(":" + c for c in MEASURED)})
        on conflict (site_id, ts) do update set source = excluded.source,
            {", ".join(f"{c} = excluded.{c}" for c in MEASURED)}
    """)
    if rows:
        with engine.begin() as conn:
            conn.execute(query, rows)
    return len(rows)


def read_measurements(
    engine: Engine, site_id: int, profile: str, start: datetime, end: datetime
) -> pd.DataFrame:
    """One site's measurements with start <= ts < end, only rows of `profile`."""
    profile = _profile(profile)
    query = text(f"""
        select ts, {", ".join(MEASURED)} from site_measurements
        where profile = :profile and site_id = :site_id and ts >= :start and ts < :end
        order by ts
    """)
    with engine.connect() as conn:
        out = pd.read_sql(
            query, conn, params={"profile": profile, "site_id": site_id, "start": start, "end": end}
        )
    out["ts"] = pd.to_datetime(out["ts"], utc=True)
    return out


def delete_measurements(engine: Engine, site_id: int, profile: str) -> int:
    """Remove every measurement of one site and profile (the owner's "delete my data")."""
    profile = _profile(profile)
    with engine.begin() as conn:
        result = conn.execute(
            text("delete from site_measurements where site_id = :s and profile = :p"),
            {"s": site_id, "p": profile},
        )
    return result.rowcount


TABLES = (
    "prices_da",
    "weather_fc",
    "job_runs",
    "site_components",
    "cockpit_machines",
    "weather_drivers",
    "price_outlook",
    "site_measurements",
)


def table_status(engine: Engine) -> dict[str, dict]:
    """For each table of db/migrations: {"ok": bool, "rows": count or None, "error": text or
    None}. Shown on the Account page, to see at a glance whether every part of the data is
    connected and filled (a missing table usually means a migration was not run)."""
    out = {}
    for table in TABLES:
        try:
            with engine.connect() as conn:  # table names come from TABLES only, never input
                rows = conn.execute(text(f"select count(*) from {table}")).scalar()
            out[table] = {"ok": True, "rows": int(rows), "error": None}
        except Exception as err:
            out[table] = {"ok": False, "rows": None, "error": str(err).splitlines()[0][:160]}
    return out
