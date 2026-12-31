#!/usr/bin/env python3
"""Pull Kona's Fi collar stats into kona-stats.json.

Uses Fi's *unofficial*, undocumented GraphQL API (the same one the Fi mobile
app uses). There is no official Fi API or data export. Query shapes and auth
handling here are copied/adapted from these open-source projects:

  - sbabcock23/pytryfi        (pytryfi/const.py, pytryfi/common/query.py,
                               pytryfi/__init__.py login)
  - sbabcock23/hass-tryfi     (custom_components/tryfi/client/queries.py,
                               custom_components/tryfi/client/client.py)
  - alexoneill/pyficollar     (pyficollar/queries.py, pyficollar/const.py,
                               pyficollar/transport.py)

PRIVACY RULE: this script never queries or stores location data — no GPS
coordinates, no addresses, no live location, no walk routes/polylines.
Several upstream fragments DO contain location fields (base positions,
ongoing-activity positions, walk map paths); they are deliberately trimmed
out of every query below.

Credentials come from the FI_EMAIL / FI_PASSWORD environment variables when
set (e.g. GitHub Actions secrets), falling back to a .env file next to this
script for local runs. They are never hardcoded, never printed, and never
written to the output JSON.

Usage:  python3 pull_fi_stats.py
Output: kona-stats.json in this directory.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
ENV_PATH = HERE / ".env"
OUT_PATH = HERE / "kona-stats.json"

API_BASE = "https://api.tryfi.com"  # pytryfi/pytryfi/const.py: API_HOST_URL_BASE
LOGIN_URL = API_BASE + "/auth/login"  # pytryfi const.py: API_LOGIN
GRAPHQL_URL = API_BASE + "/graphql"  # pytryfi const.py: API_GRAPHQL

TIMEOUT = 30  # hass-tryfi client.py uses a 30s timeout for the same reason

# Headers mirroring the Fi iOS client, from pyficollar/pyficollar/const.py
# (DEFAULT_HEADERS). The X-Api-Key is the Fi app's own published client key,
# as shipped in pyficollar's source — it is not a user credential.
GRAPHQL_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "*/*",
    "X-Api-Key": "3d5be34970274eebb103e5e9987e739e",
    "apollographql-client-name": "com.barkinglabs.fi-apollo-ios",
    "apollographql-client-version": "3.142.0-20656",
    "X-Locale-Region": "en_US",
}

TARGET_PET_NAME = "kona"
MAX_WALKS = 10

# --------------------------------------------------------------------------
# GraphQL documents.
#
# Each is the upstream operation with location-bearing fields trimmed out
# (see the privacy rule above). Sources are cited per query.
# --------------------------------------------------------------------------

# Pet discovery. Source: pytryfi common/query.py getHouseHolds(), which
# composes QUERY_CURRENT_USER_FULL_DETAIL + UserFullDetails/PetProfile
# fragments from pytryfi/const.py. Trims vs. upstream: the `bases` field is
# dropped entirely (BaseDetails carries base GPS positions), BasePetProfile
# loses `homeCityState` and `photos`, and the device fragment is pyficollar's
# DeviceApiModel (pyficollar/queries.py) trimmed to model + powerState so we
# get batteryPercent.
QUERY_PETS = """
query {
  currentUser {
    ...UserFullDetails
  }
}
fragment UserDetails on User {
  __typename
  id
}
fragment UserFullDetails on User {
  __typename
  ...UserDetails
  userHouseholds {
    __typename
    household {
      __typename
      pets {
        __typename
        ...PetProfile
      }
    }
  }
}
fragment BasePetProfile on BasePet {
  __typename
  id
  name
  yearOfBirth
  monthOfBirth
  dayOfBirth
  gender
  species
  weight
  isPurebred
  breed {
    __typename
    ...BreedDetails
  }
  stepActivityInfo {
    __typename
    currentStepGoalStreak
    longestStepGoalStreak
  }
}
fragment BreedDetails on Breed {
  __typename
  id
  name
}
fragment PetProfile on Pet {
  __typename
  ...BasePetProfile
  device {
    __typename
    moduleId
    model: currentCollarModelLongName
    powerState {
      __typename
      batteryPercent
      hasPowerSupply
    }
  }
}
"""

# Activity summaries (steps / distance / step goal) for DAILY, WEEKLY and
# MONTHLY periods. Source: pytryfi const.py QUERY_PET_ACTIVITY +
# FRAGMENT_ACTIVITY_SUMMARY_DETAILS, in the updated form pinned by
# hass-tryfi client/queries.py (adds start/end and the dailySteps breakdown).
QUERY_ACTIVITY = """
query {
  pet(id: "__PET_ID__") {
    dailyStat: currentActivitySummary(period: DAILY) {
      ...ActivitySummaryDetails
    }
    weeklyStat: currentActivitySummary(period: WEEKLY) {
      ...ActivitySummaryDetails
    }
    monthlyStat: currentActivitySummary(period: MONTHLY) {
      ...ActivitySummaryDetails
    }
  }
}
fragment ActivitySummaryDetails on ActivitySummary {
  __typename
  start
  end
  totalSteps
  stepGoal
  totalDistance
  dailySteps {
    __typename
    date
    totalSteps
    stepGoal
  }
}
"""

# Sleep / nap summaries. Source: pytryfi const.py QUERY_PET_REST +
# FRAGMENT_REST_FEED_DETAILS (restFeed replaced the removed restSummaryFeed
# in Nov 2026 — see hass-tryfi client/queries.py, which pins pytryfi#44's
# version). restSecondsTotal is added from pyficollar's
# HomescreenPetRestInfo fragment (pyficollar/queries.py).
QUERY_REST = """
query {
  pet(id: "__PET_ID__") {
    dailyStat: restFeed(cursor: null, period: DAY) {
      ...RestFeedDetails
    }
    weeklyStat: restFeed(cursor: null, period: WEEK) {
      ...RestFeedDetails
    }
    monthlyStat: restFeed(cursor: null, period: MONTH) {
      ...RestFeedDetails
    }
  }
}
fragment RestFeedDetails on RestFeed {
  __typename
  restSummary {
    __typename
    sleepSecondsTotal
    napSecondsTotal
    restSecondsTotal
  }
}
"""

# Recent walks: date, distance, duration (derived from start/end), steps.
# Source: hass-tryfi client/queries.py walk_history() (activityFeed), plus
# totalSteps, which is a field on Activity per pyficollar's ActivityApiModel
# fragment (pyficollar/queries.py, LastWalkWithMap operation). Upstream's
# full ActivityApiModel also selects mapPath/positions/place coordinates —
# those are deliberately NOT selected here (privacy rule).
QUERY_WALKS = """
query {
  pet(id: "__PET_ID__") {
    activityFeed {
      activities {
        __typename
        start
        end
        totalSteps
        ... on Walk {
          distance
        }
      }
    }
  }
}
"""

# Behavior trends (barking, licking, scratching, eating, drinking) for
# Series 3+ collars. Source: pytryfi common/query.py getPetHealthTrends()
# as pinned by hass-tryfi: the root-level getPetHealthTrendsForPet field
# returns behaviorTrends with human-readable summary strings
# (eventsSummary like "12 events", durationSummary like "1hr 5min").
# No location data exists anywhere in this response.
QUERY_BEHAVIOR = """
query {
  dailyBehaviors: getPetHealthTrendsForPet(petId: "__PET_ID__", period: DAY) {
    behaviorTrends {
      __typename
      title
      summaryComponents {
        __typename
        eventsSummary
        durationSummary
      }
    }
  }
  weeklyBehaviors: getPetHealthTrendsForPet(petId: "__PET_ID__", period: WEEK) {
    behaviorTrends {
      __typename
      title
      summaryComponents {
        __typename
        eventsSummary
        durationSummary
      }
    }
  }
  monthlyBehaviors: getPetHealthTrendsForPet(petId: "__PET_ID__", period: MONTH) {
    behaviorTrends {
      __typename
      title
      summaryComponents {
        __typename
        eventsSummary
        durationSummary
      }
    }
  }
}
"""


class FiError(Exception):
    """Fatal error with a user-readable message."""


def load_env(path: Path) -> dict:
    """Minimal .env reader (KEY=VALUE lines, # comments, optional quotes)."""
    if not path.exists():
        raise FiError(
            f"No .env file found at {path}. Copy .env.example to .env, "
            "fill in FI_EMAIL / FI_PASSWORD, and chmod 600 it."
        )
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key.strip()] = value
    return env


def login(session: requests.Session, email: str, password: str) -> None:
    """POST /auth/login with form fields {email, password}.

    Mirrors pytryfi/__init__.py login() and hass-tryfi client.py
    async_login(): the session cookie is carried by the session, the JSON
    body carries userId/sessionId, and Fi answers bad credentials with an
    `error` key (sometimes on an HTTP 200).
    """
    try:
        resp = session.post(
            LOGIN_URL, data={"email": email, "password": password}, timeout=TIMEOUT
        )
    except requests.RequestException as exc:
        raise FiError(f"Login request failed (network): {exc}") from exc
    try:
        body = resp.json()
    except ValueError:
        raise FiError(
            f"Login failed: Fi returned a non-JSON response (HTTP {resp.status_code})."
        ) from None
    if not resp.ok or (isinstance(body, dict) and body.get("error")):
        detail = ""
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            detail = body["error"].get("message") or ""
        raise FiError(
            "Login failed: Fi rejected the credentials or the login request"
            + (f" ({detail})" if detail else "")
            + f" [HTTP {resp.status_code}]. Check FI_EMAIL / FI_PASSWORD (environment or .env)."
        )
    session_id = body.get("sessionId") if isinstance(body, dict) else None
    if session_id:
        # pyficollar transport.set_session() sends the session id back as a
        # header alongside the cookie; do the same.
        session.headers["X-Session-Id"] = session_id


def graphql(session: requests.Session, query: str, label: str) -> dict:
    """POST a GraphQL document; payload shape per pyficollar transport.py
    execute_graphql() ({"query": ..., "variables": {}})."""
    try:
        resp = session.post(
            GRAPHQL_URL,
            json={"query": query, "variables": {}},
            headers=GRAPHQL_HEADERS,
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise FiError(f"{label}: GraphQL request failed (network): {exc}") from exc
    try:
        body = resp.json()
    except ValueError:
        raise FiError(
            f"{label}: Fi returned a non-JSON GraphQL response (HTTP {resp.status_code})."
        ) from None
    if not resp.ok:
        raise FiError(f"{label}: GraphQL HTTP error {resp.status_code}: {body}")
    if body.get("errors"):
        messages = "; ".join(
            str(e.get("message", e)) for e in body["errors"] if isinstance(e, dict)
        )
        raise FiError(f"{label}: GraphQL errors: {messages}")
    data = body.get("data")
    if data is None:
        raise FiError(f"{label}: GraphQL response had no data: {body}")
    return data


def find_pets(pets_data: dict) -> list:
    pets = []
    current_user = pets_data.get("currentUser") or {}
    for user_household in current_user.get("userHouseholds") or []:
        household = (user_household or {}).get("household") or {}
        for pet in household.get("pets") or []:
            if pet:
                pets.append(pet)
    return pets


def build_profile(pet: dict) -> dict:
    profile = {"name": pet.get("name")}
    breed = pet.get("breed") or {}
    if breed.get("name"):
        profile["breed"] = breed["name"]
    year, month, day = (
        pet.get("yearOfBirth"),
        pet.get("monthOfBirth"),
        pet.get("dayOfBirth"),
    )
    if year:
        try:
            dob = date(int(year), int(month or 1), int(day or 1))
            profile["date_of_birth"] = dob.isoformat()
            today = date.today()
            profile["age_years"] = (
                today.year
                - dob.year
                - ((today.month, today.day) < (dob.month, dob.day))
            )
        except (TypeError, ValueError):
            pass
    if pet.get("weight") is not None:
        profile["weight"] = pet["weight"]
    if pet.get("gender"):
        profile["sex"] = pet["gender"]
    if pet.get("species"):
        profile["species"] = pet["species"]
    if pet.get("isPurebred") is not None:
        profile["is_purebred"] = pet["isPurebred"]
    streaks = pet.get("stepActivityInfo") or {}
    streak_out = {}
    if streaks.get("currentStepGoalStreak") is not None:
        streak_out["current_step_goal_streak"] = streaks["currentStepGoalStreak"]
    if streaks.get("longestStepGoalStreak") is not None:
        streak_out["longest_step_goal_streak"] = streaks["longestStepGoalStreak"]
    if streak_out:
        profile["step_goal_streaks"] = streak_out
    return profile


def clean_activity_summary(summary):
    if not summary:
        return None
    out = {}
    for key in ("start", "end", "totalSteps", "stepGoal", "totalDistance"):
        if summary.get(key) is not None:
            out[key] = summary[key]
    daily = summary.get("dailySteps")
    if daily:
        out["dailySteps"] = [
            {
                k: entry[k]
                for k in ("date", "totalSteps", "stepGoal")
                if entry.get(k) is not None
            }
            for entry in daily
            if entry
        ]
    return out or None


def clean_rest_summary(feed):
    if not feed:
        return None
    summary = feed.get("restSummary") or {}
    out = {}
    for key in ("sleepSecondsTotal", "napSecondsTotal", "restSecondsTotal"):
        if summary.get(key) is not None:
            out[key] = summary[key]
    return out or None


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def build_walks(pet_data: dict) -> list:
    feed = pet_data.get("activityFeed") or {}
    walks = []
    for activity in feed.get("activities") or []:
        if not activity or activity.get("__typename") != "Walk":
            continue
        walk = {}
        if activity.get("start"):
            walk["start"] = activity["start"]
        if activity.get("end"):
            walk["end"] = activity["end"]
        start_dt, end_dt = parse_iso(activity.get("start")), parse_iso(
            activity.get("end")
        )
        if start_dt and end_dt:
            walk["duration_seconds"] = int((end_dt - start_dt).total_seconds())
        if activity.get("distance") is not None:
            walk["distance"] = activity["distance"]
        if activity.get("totalSteps") is not None:
            walk["total_steps"] = activity["totalSteps"]
        walks.append(walk)
    # Most recent first when timestamps parse; keep API order otherwise.
    walks.sort(key=lambda w: parse_iso(w.get("start")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return walks[:MAX_WALKS]


# Canonical behavior names, keyed by the API's trend title (lowercased).
# "cleaning_self" is the older API title for licking (per hass-tryfi's
# BEHAVIOR_MAP). Unknown titles are kept under their own name so new
# behaviors Fi adds are never silently dropped.
BEHAVIOR_TITLES = {
    "barking": "Barking",
    "licking": "Licking",
    "cleaning_self": "Licking",
    "scratching": "Scratching",
    "eating": "Eating",
    "drinking": "Drinking",
}
BEHAVIOR_ORDER = ["Licking", "Scratching", "Barking", "Eating", "Drinking"]


def parse_behavior_events(text):
    """'12 events' -> 12. None when unparseable."""
    if not text:
        return None
    try:
        return round(float(str(text).split()[0]))
    except (ValueError, IndexError):
        return None


def parse_behavior_duration(text):
    """'1hr 5min' / '46min' / '1.5hr' / '<1min' / '10.1' -> minutes (int).

    Mirrors the formats hass-tryfi's _parseBehaviorDuration handles.
    """
    if not text:
        return None
    t = str(text).strip()
    if t.startswith("<"):
        return 0
    total = 0.0
    matched = False
    for part in t.split():
        if part.endswith("hr"):
            try:
                total += float(part[:-2]) * 60
                matched = True
            except ValueError:
                pass
        elif part.endswith("min"):
            try:
                total += float(part[:-3])
                matched = True
            except ValueError:
                pass
    if matched:
        return round(total)
    try:
        return round(float(t))
    except ValueError:
        return None


def clean_behaviors(root: dict) -> dict:
    """Shape the health-trends response into per-period behavior rows."""
    out = {}
    for key, period in (
        ("dailyBehaviors", "daily"),
        ("weeklyBehaviors", "weekly"),
        ("monthlyBehaviors", "monthly"),
    ):
        node = root.get(key) or {}
        rows = {}
        for trend in node.get("behaviorTrends") or []:
            if not isinstance(trend, dict):
                continue
            summary = trend.get("summaryComponents") or {}
            if summary.get("eventsSummary") is None:
                # The collar doesn't support this stat; Fi returns null.
                continue
            raw_title = (trend.get("title") or "").strip()
            name = BEHAVIOR_TITLES.get(raw_title.lower()) or raw_title
            if not name or name in rows:
                continue
            rows[name] = {
                "behavior": name,
                "events": parse_behavior_events(summary.get("eventsSummary")),
                "duration_minutes": parse_behavior_duration(
                    summary.get("durationSummary")
                ),
            }
        ordered = [rows[n] for n in BEHAVIOR_ORDER if n in rows]
        ordered += [r for n, r in rows.items() if n not in BEHAVIOR_ORDER]
        out[period] = ordered
    return out


def main() -> int:
    try:
        # Real environment variables win (GitHub Actions secrets); the
        # sibling .env file is the fallback for local runs.
        email = os.environ.get("FI_EMAIL", "").strip()
        password = os.environ.get("FI_PASSWORD", "")
        if not email or not password:
            env = load_env(ENV_PATH)
            email = email or env.get("FI_EMAIL", "").strip()
            password = password or env.get("FI_PASSWORD", "")
        if not email or not password:
            raise FiError(
                "FI_EMAIL and FI_PASSWORD must both be set — either as "
                "environment variables or in .env."
            )

        session = requests.Session()
        login(session, email, password)

        pets = find_pets(graphql(session, QUERY_PETS, "Pet list"))
        if not pets:
            raise FiError("Login worked, but the account lists no pets.")
        pet = next(
            (p for p in pets if (p.get("name") or "").strip().lower() == TARGET_PET_NAME),
            None,
        )
        if pet is None:
            names = ", ".join(repr(p.get("name")) for p in pets)
            raise FiError(
                f"No pet named 'Kona' on this account. Pets found: {names}. "
                "Refusing to guess — check the account in .env."
            )
        pet_id = pet.get("id")
        if not pet_id:
            raise FiError("Kona's pet record came back without an id.")

        activity_data = graphql(
            session, QUERY_ACTIVITY.replace("__PET_ID__", pet_id), "Activity"
        ).get("pet") or {}
        rest_data = graphql(
            session, QUERY_REST.replace("__PET_ID__", pet_id), "Rest"
        ).get("pet") or {}
        walks_data = graphql(
            session, QUERY_WALKS.replace("__PET_ID__", pet_id), "Walks"
        ).get("pet") or {}
        # Behavior trends are best-effort: Fi can refuse this call for
        # some collars/accounts, and that must never sink the main pull.
        behaviors = None
        try:
            behavior_data = graphql(
                session, QUERY_BEHAVIOR.replace("__PET_ID__", pet_id), "Behaviors"
            )
            behaviors = clean_behaviors(behavior_data)
        except FiError as exc:
            print(f"WARNING: behavior trends unavailable: {exc}", file=sys.stderr)

        device = pet.get("device") or {}
        power = device.get("powerState") or {}
        device_out = {}
        if device.get("model"):
            device_out["model"] = device["model"]
        if power.get("batteryPercent") is not None:
            device_out["battery_percent"] = power["batteryPercent"]
        if power.get("hasPowerSupply") is not None:
            device_out["has_power_supply"] = power["hasPowerSupply"]

        output = {
            "pulled_at": datetime.now(timezone.utc).isoformat(),
            "profile": build_profile(pet),
            "activity": {
                "daily": clean_activity_summary(activity_data.get("dailyStat")),
                "weekly": clean_activity_summary(activity_data.get("weeklyStat")),
                "monthly": clean_activity_summary(activity_data.get("monthlyStat")),
            },
            "sleep": {
                "daily": clean_rest_summary(rest_data.get("dailyStat")),
                "weekly": clean_rest_summary(rest_data.get("weeklyStat")),
                "monthly": clean_rest_summary(rest_data.get("monthlyStat")),
            },
            "behaviors": behaviors,
            "behavior_history": update_behavior_history(behaviors),
            "walks": merge_walk_history(build_walks(walks_data)),
            "device": device_out or None,
        }
        OUT_PATH.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        render_card(output)
    except FiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Wrote {OUT_PATH}")
    return 0


MAX_BEHAVIOR_DAYS = 30


def update_behavior_history(behaviors: dict | None) -> dict:
    """Record each day's behavior totals (America/New_York date) into a
    rolling history so the page can chart behaviors day by day. Fi reports
    behaviors as daily totals only — no timestamps — so days are the finest
    honest grain. Merges with the previously written file; newest pull of a
    day wins; capped at MAX_BEHAVIOR_DAYS days."""
    history = {}
    try:
        if OUT_PATH.exists():
            prev = json.loads(OUT_PATH.read_text(encoding="utf-8"))
            if isinstance(prev.get("behavior_history"), dict):
                history = prev["behavior_history"]
    except Exception:
        pass
    if behaviors and behaviors.get("daily"):
        try:
            from zoneinfo import ZoneInfo
            today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        except Exception:
            today = datetime.now(timezone.utc).date().isoformat()
        history[today] = behaviors["daily"]
    keys = sorted(history.keys())[-MAX_BEHAVIOR_DAYS:]
    return {k: history[k] for k in keys}


MAX_WALKS_KEPT = 60


def merge_walk_history(fresh: list) -> list:
    """Merge fresh walks with the previously written kona-stats.json so the
    walk history (and the page's day timeline) accumulates across runs even
    though Fi's activity feed only returns a recent window. Dedupe by start
    timestamp; newest first; capped at MAX_WALKS_KEPT."""
    merged = {}
    try:
        if OUT_PATH.exists():
            prev = json.loads(OUT_PATH.read_text(encoding="utf-8"))
            for w in prev.get("walks") or []:
                if w.get("start"):
                    merged[w["start"]] = w
    except Exception:
        pass
    for w in fresh or []:
        if w.get("start"):
            merged[w["start"]] = w
    out = sorted(
        merged.values(),
        key=lambda w: parse_iso(w.get("start")) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return out[:MAX_WALKS_KEPT]


CARD_PATH = Path(__file__).with_name("kona-card.svg")


def render_card(output):
    """Render a GitHub-style live stats card (SVG) next to kona-stats.json.

    Consumed by Tyler's GitHub profile README. Stats only — never location.
    """
    from datetime import datetime, timezone
    try:
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
    except Exception:
        et = timezone.utc

    daily = (output.get("activity") or {}).get("daily") or {}
    weekly = (output.get("activity") or {}).get("weekly") or {}
    sleep_d = (output.get("sleep") or {}).get("daily") or {}
    device = output.get("device") or {}
    profile = output.get("profile") or {}

    steps = int(daily.get("totalSteps") or 0)
    goal = int(daily.get("stepGoal") or 0) or 1
    pct = max(0.0, min(100.0, steps / goal * 100))
    week_steps = int(weekly.get("totalSteps") or 0)
    sleep_h = (sleep_d.get("sleepSecondsTotal") or 0) / 3600
    battery = device.get("battery_percent")
    battery = int(battery) if battery is not None else None
    name = profile.get("name") or "Kona"
    breed = profile.get("breed") or "Shiba Inu"

    try:
        pulled = datetime.fromisoformat(output.get("pulled_at", ""))
        updated = pulled.astimezone(et).strftime("%b %-d, %-I:%M %p ET")
    except Exception:
        updated = "recently"

    batt_color = "#3fb950" if (battery or 0) >= 50 else ("#d29922" if (battery or 0) >= 20 else "#f85149")
    batt_fill = 0 if battery is None else max(0, min(14, round(14 * battery / 100)))
    batt_text = f"{battery}%" if battery is not None else "—"
    bar_fill = round(416 * pct / 100)

    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="480" height="236" viewBox="0 0 480 236" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif">
  <rect x="0.5" y="0.5" width="479" height="235" rx="6" fill="#0d1117" stroke="#30363d"/>
  <g fill="#58a6ff">
    <circle cx="34" cy="30" r="5.5"/>
    <circle cx="24" cy="38" r="4"/>
    <circle cx="44" cy="38" r="4"/>
    <ellipse cx="34" cy="45" rx="7" ry="5.5"/>
  </g>
  <text x="56" y="38" font-size="16" font-weight="600" fill="#c9d1d9">{name} <tspan fill="#8b949e" font-weight="400" font-size="13">· {breed}</tspan></text>
  <rect x="404" y="24" width="52" height="18" rx="9" fill="none" stroke="#238636"/>
  <circle cx="416" cy="33" r="3" fill="#3fb950"/>
  <text x="424" y="37" font-size="10" fill="#3fb950" font-weight="600">LIVE</text>
  <text x="24" y="66" font-size="12" fill="#58a6ff" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">tyler-data/fi-stats</text>
  <text x="456" y="66" font-size="11" fill="#8b949e" text-anchor="end">Fi Series 3+</text>
  <text x="24" y="98" font-size="12" fill="#8b949e">Steps today</text>
  <text x="456" y="98" font-size="12" fill="#c9d1d9" text-anchor="end"><tspan font-weight="600">{steps:,}</tspan> / {goal:,}</text>
  <rect x="24" y="108" width="432" height="8" rx="4" fill="#21262d"/>
  <rect x="24" y="108" width="{bar_fill}" height="8" rx="4" fill="#3fb950"/>
  <text x="24" y="146" font-size="11" fill="#8b949e">THIS WEEK</text>
  <text x="24" y="168" font-size="15" font-weight="600" fill="#c9d1d9">{week_steps:,} steps</text>
  <text x="184" y="146" font-size="11" fill="#8b949e">SLEEP LAST NIGHT</text>
  <text x="184" y="168" font-size="15" font-weight="600" fill="#c9d1d9">{sleep_h:.1f} hrs</text>
  <text x="344" y="146" font-size="11" fill="#8b949e">COLLAR BATTERY</text>
  <g>
    <rect x="344" y="156" width="18" height="10" rx="2" fill="none" stroke="#8b949e"/>
    <rect x="346" y="158" width="{batt_fill}" height="6" fill="{batt_color}"/>
    <rect x="363" y="159" width="2.5" height="4" fill="#8b949e"/>
    <text x="372" y="168" font-size="15" font-weight="600" fill="#c9d1d9">{batt_text}</text>
  </g>
  <line x1="24" y1="192" x2="456" y2="192" stroke="#21262d"/>
  <text x="24" y="214" font-size="10.5" fill="#8b949e">Updated {updated} · refreshes every 6h via GitHub Actions</text>
</svg>
'''
    CARD_PATH.write_text(svg, encoding="utf-8")
    print(f"Wrote {CARD_PATH}")


if __name__ == "__main__":
    sys.exit(main())
