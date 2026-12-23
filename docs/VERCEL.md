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
| 1 | Read-only API: prices, outlook, weather, dashboard, savings; edge caching | next |
| 2 | Pages: landing page, sign-in, dashboard, Power, Weather, Outlook | |
| 3 | Writing: sign-in, site editor, cockpit, My data uploads (through Supabase Storage) | |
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
  transaction mode (port 6543) for the API's `DATABASE_URL` (phase 1 checks the settings).

## Setting up the Vercel project (once)

1. vercel.com → Add New → Project → import `JonasM1107/offpeak`. Framework preset: FastAPI (or
   "Other"); root directory: the repository root.
   Jonas has to do this: Vercel only lets the owner of a personal GitHub repository import it,
   not a collaborator.
2. Settings → Environment Variables: the same names as `.env.example` (`DATABASE_URL`,
   `OFFPEAK_EDITORS`, `OFFPEAK_PASSWORD_HASH`, `OFFPEAK_AUTH_SECRET`, `ANTHROPIC_API_KEY`).
   Values from the team password manager, never in the repository.
3. Deploy. `https://<project>.vercel.app/` shows the placeholder page; it reads
   `/api/health` and says whether the database is reachable.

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
