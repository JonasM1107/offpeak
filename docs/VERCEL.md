# Moving offpeak from Streamlit to Vercel

The live app runs on Streamlit Community Cloud. We are moving it to Vercel: faster, always on,
our own domain, servers in Frankfurt next to the database. Streamlit itself cannot run on
Vercel: it needs a server that runs all the time and keeps an open connection to every browser,
and Vercel runs short functions per request instead. So the move rebuilds the web layer; the
logic in `offpeak/` stays as it is.

## Target

| Part | Today (Streamlit) | On Vercel |
|---|---|---|
| Pages | `app/views/*.py` | Static pages in `public/`. Most views are already HTML/JS (`app/ui/web/*.html` with `kit.js` and ECharts); they fetch their data from the API instead of getting it put in |
| Server | the Streamlit process | `server/main.py`: one FastAPI app that Vercel runs as one function, region `fra1` (Frankfurt) |
| Logic | `offpeak/` | unchanged; the API only calls it, like the pages do today |
| Sign-in | token in the Streamlit session | the same signed token (`offpeak/auth.py`) in an HttpOnly cookie; every write still checks the role on the server |
| Database and jobs | Supabase, GitHub Actions, the job clock | unchanged |

## Phases

| Phase | What | State |
|---|---|---|
| 0 | Dependencies split, API skeleton, Vercel settings, size check | done |
| 1 | Read-only API: prices, outlook, weather, dashboard, savings; edge caching | done |
| 2 | Pages: landing page, sign-in, dashboard, Power, Weather, Outlook | done |
| 3 | Writing: site editor, cockpit, My data uploads (through Supabase Storage); the pages Savings, Settings and Account | next |
| 4 | Ollie (streamed) and the 3D site view | |
| 5 | API tests replace the Streamlit AppTests; both apps run side by side; then switch over | |

Both apps run until the Vercel one does everything; only then does Streamlit go.

## Phase 0: what was decided and why

**Size.** A Python function on Vercel may be at most 500 MB unpacked, and Vercel includes
every project file it can reach. Measured with the exact versions of `uv.lock`:

| Set | Size |
|---|---|
| Everything (with Streamlit) | about 690 MB: too big |
| What Vercel installs now (without the `streamlit` group, with `dev`) | about 404 MB |
| Our own files Vercel keeps (after `excludeFiles` in `vercel.json`) | under 1 MB |

So Streamlit and plotly moved into their own dependency group, `streamlit`, which no install
picks up unless asked for. pvlib (with scipy) and scikit-learn stay; they fit.

**Who installs what:**

- Locally and in CI: `uv sync --group streamlit` (everything, as before).
- Scheduled jobs: `uv sync --locked --no-dev` (no Streamlit; they never needed it).
- Streamlit Cloud: reads `app/requirements.txt` first, because it looks next to `app/main.py`
  before the repository root. That file is exported from `uv.lock`; CI fails if it differs.
  After `uv add`, refresh it with the command in its first lines.
- Vercel: `pyproject.toml` + `uv.lock`, main dependencies only. `[tool.vercel] entrypoint`
  points at `server.main:app`; without it Vercel would take `app/main.py` (the Streamlit app).

**Limits to plan around** (Vercel docs, December 2026):

- Request bodies up to 4.5 MB. A year of Fronius data is larger, so uploads will go straight to
  Supabase Storage through a signed address, and the API reads them from there (phase 3).
- Responses up to 4.5 MB unless streamed.
- Hobby (free) plan: one region and no commercial use. For customers we need Pro.
- Serverless functions open many short database connections: use Supabase's pooler in
  transaction mode (port 6543) for the API's `DATABASE_URL` (settings: phase 1 below).

## Phase 1: the read-only API

`server/api.py` has one endpoint per page. It returns the JSON the page's view draws today,
made by the same functions in `offpeak/`.

| Endpoint | Page | Who may read it | Kept at the edge |
|---|---|---|---|
| `/api/prices` | Power | everyone | 5 minutes |
| `/api/outlook` | Price outlook | signed in | never |
| `/api/weather` | Weather & solar | signed in | never |
| `/api/dashboard` | Dashboard | signed in | never |
| `/api/savings?days=30` or `90` (`365` with measurements) | Savings | signed in | never |

**Why only prices are open.** Vercel's edge keeps an answer for everybody and does not look at
cookies. So only what everyone may see can be kept there: the market prices, which are public
anyway. Everything else needs a sign-in, as in the Streamlit app, and says `private, no-store`:
weather, dashboard and savings show a site's solar and wind power, machines and bills, and the
outlook is our own forecast. An endpoint that says nothing about keeping gets
`private, no-store` too (`server/main.py`), and a test fails if a new endpoint is open.
`/api/health` is open as well; it says only whether the database can be reached.

**Who is asking** (`server/session.py`): the cookie `offpeak_session` holds the same signed token
as today's sign-in. The role, and with it the site, comes only from that token. Signing in sets
the cookie (phase 2 below).

**Edge caching.** `s-maxage=300, stale-while-revalidate=300, stale-if-error=21600`: fresh for 5
minutes, then the old answer once more while a new one is fetched, and for up to 6 hours if we
answer with an error. All of it ends at midnight German time, because the answer has a "today"
(the page can check its date in `today`). Tomorrow's prices appear a few minutes after they
are published.
Behind the edge, `server/cache.py` keeps results in memory for the same times as the
Streamlit app. To check after a deployment: `curl -I https://<project>.vercel.app/api/prices`
twice; `x-vercel-cache` goes from `MISS` to `HIT`.

**When a source is down.** The same fallbacks as the app (`docs/PROJECT_STANDARDS.md`, section
4), because both load through `offpeak/live.py`. If nothing can be shown, the answer is status
503 with `{"error": "<sentence for the visitor>"}`; the reason is only in the log. The failure
is remembered for 30 seconds, so a source that is down is not asked by every visitor. The same
holds for the database. The site then shows its demo components, and the answer says so:
`site.components_from` (`measurements_from`, and `machines_from` on the dashboard) is
`unavailable`, and the page must tell the visitor that these are not their own numbers.

| Status | Meaning |
|---|---|
| 401 | not signed in, or the sign-in has expired |
| 422 | a period that is not offered |
| 503 | prices, weather or past data could not be loaded |

**It only reads.** Data that is missing in the database is fetched from the source and shown, but
not stored. Storing stays with the jobs and the Streamlit app.

**Supabase's pooler in transaction mode (port 6543).** It hands each transaction to any free
server connection, so a prepared statement made on one is unknown on the next. psycopg
prepares queries on its own after a few repeats; `offpeak/db.py` (`connect_args`) turns that
off for port 6543 and waits at most 5 seconds for a connection. Port 5432 (Streamlit and the
jobs) is unchanged. Tried with PgBouncer in transaction mode on a local Postgres: without the
setting 33 of 300 transactions that end with a commit failed, with it none. Reads did not fail
either way, so this matters most for writing (phase 3). Take the address from Supabase → Connect → Transaction pooler.

**What the pages must know:**

- The dashboard answer has no 30-day saving (`saved` is null): the replay takes seconds, and
  Vercel may pause a function once it has answered, so it cannot go on in the background. The
  page asks `/api/savings?days=30` and fills that card with its `summary`.
- A missing number is `null`, never `NaN`.
- Weather gives the time of the forecast as `meta.fetched_t` (unix seconds); the page shows it
  in local time.
- A home's own consumption forecast (a dashboard card made from real measurements) has no
  endpoint yet.

**One calculation for both apps.** The hours ahead, the savings replay and a home's expected
consumption are in `offpeak/live.py`; `app/data.py` and `server/api.py` both call them, and
`tests/test_server_api.py` compares the savings of the two.

**A home with measurements.** `/api/savings` replays its real days: `"measured": true`,
`days=365` is allowed too, and `summary.first_day` and `last_day` say which days they are (they
can end before yesterday, on the last day the home uploaded). With `"measured": false` a
home's numbers are a simulated example, and the page must say so. The dashboard has the same
as `saved_measured`, and plans with the consumption learned from the measurements. A business
never gets a home's measurements: they are read only for the role in the signed token.

## Phase 2: the pages

| Address | What | Data |
|---|---|---|
| `/` | landing page | none |
| `/login/` | sign-in: role, then email and password | `/api/me`, `/api/sign-in` |
| `/dashboard/`, `/power/`, `/weather/`, `/outlook/` | the app | `/api/me` and the page's endpoint |

**One source for each view.** The charts are the same files as in the Streamlit app
(`app/ui/web/`). `scripts/build_pages.py` turns them into `public/index.html` and `public/views/`
and copies `app/static/` to `public/static/`. After a change there, run

```bash
uv run python scripts/build_pages.py
```

and commit the result; a test fails if it was forgotten. The result is in the repository, so
deploying needs no build step and what is reviewed is what goes live. When Streamlit goes
(phase 5), the views move to `public/` for good and the script goes too.

**How a page works.** `public/dashboard/index.html` and its three sisters are an empty frame.
`public/assets/app.js` asks `/api/me` who is signed in (nobody: off to `/login/`), draws the menu
and the heading, fetches the page's data and puts the view into an iframe, as Streamlit does.
So the views did not have to change. The files are public, like everything in this repository;
they hold no data. What is protected is the API.

**The sign-in** (`server/signin.py`) has the rules of the Streamlit app: the team's emails, the
shared password, one role per account. What was decided for the new one:

| Danger | What we do |
|---|---|
| A script in a page steals the token | The cookie is `HttpOnly`: no script can read it. No answer contains it |
| Somebody listens in | `Secure`: only sent over https (and on `http://localhost`, except in Safari) |
| Another website uses a visitor's sign-in | `SameSite=Lax`, and requests that the browser marks as coming from elsewhere are refused (`Sec-Fetch-Site`; for old browsers: only JSON is accepted) |
| Guessing the password | 5 wrong tries pause an email for 5 minutes. Many copies of the API can run at once, so the count is in the database (migration 008), and a try is counted before it is checked |
| Finding out who has an account | A wrong email and a wrong password get the same answer and take as long |
| A link that leads to another site after the sign-in | `?next=` accepts only our own four pages |
| A script smuggled into a page, for example as a machine's name | Names are shown as text; and each page tells the browser which scripts are ours (Content-Security-Policy), so another one would not run |
| Our pages inside a foreign page | Refused (`X-Frame-Options`, `frame-ancestors` in `vercel.json`) |

If the database is down, nobody can sign in (503): the role decides whose data is shown, and it
cannot be checked then. Whoever is signed in already stays signed in. Limits we know: signing out
removes the cookie from this browser, but a copy of the token would work until its 24 hours are
over (all of them stop at once if `OFFPEAK_AUTH_SECRET` is changed); whoever knows a team email
can keep its sign-in paused with wrong passwords; and the pause is per email, so somebody sending
masses of made-up emails is not stopped by us and can slow the sign-in down. Against that helps
a rate limit in Vercel's firewall for `/api/sign-in`, set in the project, not in the code.

**Migration 008 must be run in Supabase** (SQL Editor, `db/migrations/008_login_attempts.sql`).
Until then the sign-in works, but every copy of the API counts wrong tries for itself.

**Nothing comes from other servers.** Fonts and ECharts are in `public/assets/vendor/`, so no
outage elsewhere breaks a page and no visitor's address is passed on to Google.

**The pages say what the numbers are.** While the database is down, a notice says that example
values are shown; if only the measurements cannot be read, it says just that. A home without measurements reads "Example: simulated, not measured" at its
30-day saving; one with measurements reads which days were measured. The Power page asks for
`/api/prices?day=<today>`: the API ignores `day`, but Vercel keeps one answer per address, so
yesterday's is never shown as today's. If the answer is for another day after all, a notice
names that day.

**What differs from the Streamlit app for now:**

- Pages that have not moved (site view, savings, cockpit, components, My data, settings) are in
  the menu with an arrow and open in the Streamlit app, which has a sign-in of its own.
- A home's consumption forecast is missing on the dashboard: it has no endpoint yet.
- Ollie comes in phase 4.

## Setting up the Vercel project (once)

1. vercel.com → Add New → Project → import `JonasM1107/offpeak`. Framework preset: FastAPI (or
   "Other"); root directory: the repository root.
   Jonas has to do this: Vercel only lets the owner of a personal GitHub repository import it,
   not a collaborator.
2. Settings → Environment Variables: the same names as `.env.example` (`DATABASE_URL`,
   `OFFPEAK_EDITORS`, `OFFPEAK_PASSWORD_HASH`, `OFFPEAK_AUTH_SECRET`, `ANTHROPIC_API_KEY`).
   Values from the team password manager, never in the repository. `DATABASE_URL` is the
   exception: here it is the transaction pooler's address (port 6543), not the session pooler's.
3. Deploy. `https://<project>.vercel.app/` shows the landing page, and `/api/health` says whether
   the database is reachable.

Locally: `uv run uvicorn server.main:app --reload`, then http://localhost:8000.

## Working from more than one account

Vercel's free plan blocks automatic deployments of commits by someone other than the project's
owner on private repositories. offpeak's repository is public, so this should not apply; if
Vercel does block a deployment, there are two clean ways out:

- Deploy from a GitHub Actions job with the owner's Vercel token (`vercel deploy --prod`). Then
  it does not matter who wrote the commit.
- Sign your own commits with your own name in every clone and cloud session:

  ```bash
  scripts/use_my_identity.sh "Your Name" "you@example.com"
  ```

  It sets the clone's name and email and fixes your commits that are not pushed yet. It never
  changes commits that are already on GitHub, so teammates' work keeps its author and nobody
  needs a force-push.
