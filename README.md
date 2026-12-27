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

## Caveats

This uses Fi's **unofficial, undocumented** GraphQL API — the same one the Fi
mobile app uses — via query shapes documented by the open-source projects
pytryfi, hass-tryfi, and pyficollar. Fi offers no official API or data
export. Fi has changed these queries before (e.g. the November 2026 rest-feed
change) and can break this script at any time; when that happens, the script
fails loudly instead of writing bad data.
