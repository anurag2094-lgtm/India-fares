"""
Fetch domestic India flight fares from SerpApi (Google Flights)
and save every result to the Supabase "fares" table.

Needs three secrets (set as GitHub Actions secrets or environment variables):
  SERPAPI_KEY           - your SerpApi API key
  SUPABASE_URL          - your project URL, e.g. https://abcd.supabase.co
  SUPABASE_SECRET_KEY   - Supabase secret key (or legacy service_role key)

If the Supabase values are missing, results are written to fares_local.csv
instead, so you can test without the database.
"""
import csv
import os
import sys
from datetime import date, datetime, timedelta, timezone

import requests

# ---- What to track -------------------------------------------------------
# (from, to). Goa has two airports, so both are searched together.
ROUTES = [
    ("HYD", "GOI,GOX"),   # Hyderabad -> Goa
    ("HYD", "JAI"),       # Hyderabad -> Jaipur
    ("BLR", "CCU"),       # Bengaluru -> Kolkata
    ("BLR", "JAI"),       # Bengaluru -> Jaipur
    ("MAA", "GOI,GOX"),   # Chennai   -> Goa
    ("MAA", "JAI"),       # Chennai   -> Jaipur
]

# Each run checks ONE travel date per route (6 searches a run).
# The date rotates day by day, so over a week the history covers
# trips 1, 2, 3 and 4 weeks out. 1 run a day = ~180 searches a month.
DAYS_AHEAD_CYCLE = [7, 14, 21, 30]

SERPAPI_URL = "https://serpapi.com/search.json"


def travel_date_for_today() -> date:
    today = date.today()
    offset = DAYS_AHEAD_CYCLE[today.toordinal() % len(DAYS_AHEAD_CYCLE)]
    return today + timedelta(days=offset)


def dates_to_check() -> list[date]:
    """Dates typed into the Run workflow box (YYYY-MM-DD, comma separated).
    If the box is empty (or it's the daily scheduled run), use the rotating date."""
    raw = (os.environ.get("TRAVEL_DATES") or "").strip()
    if not raw:
        return [travel_date_for_today()]
    out = []
    for part in raw.replace(" ", "").split(","):
        if not part:
            continue
        try:
            d = date.fromisoformat(part)
        except ValueError:
            raise SystemExit(f"'{part}' is not a date. Use the format 2027-01-10.")
        if d < date.today():
            raise SystemExit(f"{d} is in the past. Pick today or a later date.")
        out.append(d)
    if len(out) > 5:
        raise SystemExit("Pick at most 5 dates per run (each date uses 6 searches).")
    return out


def search(origin: str, dest: str, when: date, api_key: str) -> dict:
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": dest,
        "outbound_date": when.isoformat(),
        "type": "2",          # one way
        "currency": "INR",
        "gl": "in",
        "hl": "en",
        "api_key": api_key,
    }
    r = requests.get(SERPAPI_URL, params=params, timeout=60)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(data["error"])
    return data


def to_rows(data: dict, origin: str, when: date, checked_at: str) -> list[dict]:
    rows = []
    for option in data.get("best_flights", []) + data.get("other_flights", []):
        legs = option.get("flights") or []
        price = option.get("price")
        if not legs or price is None:
            continue
        first, last = legs[0], legs[-1]
        airlines = sorted({leg.get("airline", "") for leg in legs if leg.get("airline")})
        rows.append({
            "checked_at": checked_at,
            "travel_date": when.isoformat(),
            "origin": origin,
            "destination": last.get("arrival_airport", {}).get("id", ""),
            "airline": " / ".join(airlines),
            "flight_no": ", ".join(leg.get("flight_number", "") for leg in legs),
            "dep_time": (first.get("departure_airport", {}).get("time") or "")[-5:],
            "arr_time": (last.get("arrival_airport", {}).get("time") or "")[-5:],
            "duration_mins": option.get("total_duration"),
            "stops": len(legs) - 1,
            "price": int(price),
            "currency": "INR",
        })
    return rows


def save_to_supabase(rows: list[dict], url: str, key: str) -> None:
    headers = {
        "apikey": key,
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    if key.startswith("eyJ"):  # legacy JWT-style service_role key
        headers["Authorization"] = f"Bearer {key}"
    r = requests.post(f"{url.rstrip('/')}/rest/v1/fares", json=rows, headers=headers, timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase insert failed ({r.status_code}): {r.text}")


def save_to_csv(rows: list[dict], path: str = "fares_local.csv") -> None:
    new_file = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        if new_file:
            w.writeheader()
        w.writerows(rows)


def main() -> int:
    api_key = os.environ.get("SERPAPI_KEY")
    if not api_key:
        print("SERPAPI_KEY is not set.")
        return 1
    sb_url = os.environ.get("SUPABASE_URL")
    sb_key = os.environ.get("SUPABASE_SECRET_KEY")

    dates = dates_to_check()
    checked_at = datetime.now(timezone.utc).isoformat()
    all_rows, failures, total = [], 0, 0
    print("Checking travel dates: " + ", ".join(d.isoformat() for d in dates))

    for when in dates:
        for origin, dest in ROUTES:
            total += 1
            try:
                rows = to_rows(search(origin, dest, when, api_key), origin, when, checked_at)
                print(f"{origin} -> {dest} on {when}: {len(rows)} fares"
                      + (f", cheapest Rs {min(r['price'] for r in rows):,}" if rows else ""))
                all_rows += rows
            except Exception as e:  # keep going if one route fails
                failures += 1
                print(f"{origin} -> {dest} on {when}: FAILED - {e}")

    if not all_rows:
        print("No fares found this run.")
        return 1

    if sb_url and sb_key:
        save_to_supabase(all_rows, sb_url, sb_key)
        print(f"Saved {len(all_rows)} fares to Supabase.")
    else:
        save_to_csv(all_rows)
        print(f"Supabase not set, saved {len(all_rows)} fares to fares_local.csv.")

    return 1 if failures == total else 0


if __name__ == "__main__":
    sys.exit(main())
