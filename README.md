# fi-stats

Pulls Kona's Fi collar stats from Fi's API and writes them to a local JSON
file that Tyler's personal website can consume.

## What it does

`pull_fi_stats.py` logs in to Fi with the account in `.env`, finds the dog
named Kona, and fetches:

- **Profile** — name, breed, date of birth / age, weight, sex
- **Activity** — steps, distance, and step goal for daily / weekly / monthly
  periods (weekly and monthly include the per-day step breakdown)
- **Sleep** — sleep and nap totals for daily / weekly / monthly periods
- **Recent walks** — date, distance, duration, steps (most recent 10)
- **Device** — collar model and battery level, when the API returns them

Output lands in **`kona-stats.json`** in this directory, with a `pulled_at`
UTC timestamp. Fields the API didn't return are left out rather than filled
in with guesses.

## How it flows

```mermaid
flowchart LR
    A["Fi Series 3+ collar<br/>(on Kona)"] --> B["Fi cloud"]
    B --> C["GitHub Actions<br/>every 6 hours + on demand"]
    S["Repo secrets<br/>FI_EMAIL / FI_PASSWORD"] -.-> C
    C --> D["pull_fi_stats.py<br/>login + GraphQL queries<br/>activity stats only, no location"]
    D --> E["kona-stats.json<br/>committed back to this repo"]
    E --> F["Kona's page<br/>tyler-data.github.io/fi-stats"]
    E --> G["Summary card on Tyler's site<br/>tyler-data.github.io/Site"]
```

## Privacy rule

**No location data — ever.** The script never queries or stores GPS
coordinates, addresses, live location, or walk routes/polylines, even though
Fi's API offers them. Walks are date/distance/duration/steps only.

## Setup and run

```bash
cp .env.example .env   # then put the real Fi email/password in .env
chmod 600 .env         # credentials file: owner-read/write only, never commit
python3 pull_fi_stats.py
```

Requires Python 3 and the `requests` package. On login failure or an API
error the script stops with a clear error message and writes nothing.

## Runs in GitHub Actions

The workflow in `.github/workflows/update-fi-stats.yml` runs the pull
automatically **every 6 hours**, and can also be run on demand from the
repo's **Actions** tab ("Update Fi stats" → "Run workflow"). Each run pulls
fresh stats and commits `kona-stats.json` back to the repo if it changed.
That committed `kona-stats.json` is the data source the website reads.

**Setup (one time):** add two repository secrets under
**Settings → Secrets and variables → Actions**:

- `FI_EMAIL` — the Fi account email
- `FI_PASSWORD` — the Fi account password

The secrets are entered by the repo owner only; the script reads them from
environment variables in the workflow and never prints them.

**Caveat:** in Actions, the login comes from GitHub's datacenter IPs. If Fi
ever starts refusing logins from GitHub runners, the same script can run
locally with a `.env` file instead (see "Setup and run" above) — no code
changes needed.

## Caveats

This uses Fi's **unofficial, undocumented** GraphQL API — the same one the Fi
mobile app uses — via query shapes documented by the open-source projects
pytryfi, hass-tryfi, and pyficollar. Fi offers no official API or data
export. Fi has changed these queries before (e.g. the November 2026 rest-feed
change) and can break this script at any time; when that happens, the script
fails loudly instead of writing bad data.
