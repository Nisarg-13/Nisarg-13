"""Update the coding stats in the profile README.

All figures come from WakaTime: the total coding time, and the same time split
by time of day and by weekday. The script downloads your activity for each day
since your first day on WakaTime, and adds it up. The total is the sum of the
charts, so the rows of each chart always add up to the total.

Needs WAKATIME_TOKEN: your personal OAuth token from https://wakatime.com/oauth.
A WakaTime API key does not work, because API keys can only send activity.

Workflow logs in this repository are public, so this script never prints
project names or API response bodies.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TIME_ZONE = "Europe/Berlin"

WAKATIME_URL = "https://wakatime.com/api/v1/users/current/"

DAY_TIMES = [("🌞", "Morning"), ("🌆", "Daytime"), ("🌃", "Evening"), ("🌙", "Night")]
WEEK_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def waka_get(path, token, opener=urllib.request.urlopen, sleep=time.sleep, attempts=5):
    """Return the "data" of one WakaTime resource. Any error fails the run, so partial totals are never published."""
    # The token goes in a header, never in the URL, so it cannot end up in a log.
    request = urllib.request.Request(WAKATIME_URL + path, headers={"Authorization": f"Bearer {token}"})
    reason = "no response"
    for attempt in range(1, attempts + 1):
        try:
            with opener(request, timeout=90) as response:
                return json.load(response)["data"]
        except urllib.error.HTTPError as error:
            reason = f"HTTP {error.code}"
            if error.code in (400, 401, 402, 403, 404):  # these will not recover
                break
        except (OSError, ValueError, KeyError, TypeError) as error:
            reason = type(error).__name__
        if attempt < attempts:
            sleep(5 * attempt)
    # Only the reason is reported: the response body is never printed.
    raise RuntimeError(f"WakaTime query failed ({reason})")


def fetch_first_day(get, sleep=time.sleep, attempts=5):
    """Return the date of your first day on WakaTime."""
    for attempt in range(1, attempts + 1):
        start = (get("all_time_since_today").get("range") or {}).get("start_date")
        if start:
            return datetime.strptime(start, "%Y-%m-%d").date()
        if attempt < attempts:
            sleep(10 * attempt)  # WakaTime leaves the range out while it recalculates
    raise RuntimeError("WakaTime did not report your first day")


def fetch_durations(get, first_day, last_day, time_zone=TIME_ZONE, workers=4):
    """Return [(start as UNIX time, length in seconds)] for all activity from first_day to last_day."""
    zone = urllib.parse.quote(time_zone, safe="")
    days = [first_day + timedelta(days=number) for number in range((last_day - first_day).days + 1)]

    def fetch(day):
        return [(item["time"], item["duration"]) for item in get(f"durations?date={day}&timezone={zone}")]

    with ThreadPoolExecutor(workers) as pool:
        return [duration for day in pool.map(fetch, days) for duration in day]


def split_by_time(durations, time_zone=TIME_ZONE):
    """Return seconds for (Morning, Daytime, Evening, Night) and for Monday to Sunday."""
    zone = ZoneInfo(time_zone)
    quarters = [0.0] * 4  # 0-6, 6-12, 12-18, 18-24
    week = [0.0] * 7
    for start, seconds in durations:
        end = start + seconds
        while start < end:
            local = datetime.fromtimestamp(start, zone)
            # Activity that crosses 0:00, 6:00, 12:00 or 18:00 is divided at that time.
            boundary = local.replace(hour=local.hour // 6 * 6, minute=0, second=0, microsecond=0) + timedelta(hours=6)
            stop = min(end, boundary.timestamp())
            if stop <= start:
                stop = end
            quarters[local.hour // 6] += stop - start
            week[local.weekday()] += stop - start
            start = stop
    return quarters[1:] + quarters[:1], week


def whole_minutes(seconds, total_minutes):
    """Round each value to whole minutes so that together they are exactly total_minutes."""
    minutes = [int(value // 60) for value in seconds]
    by_remainder = sorted(range(len(seconds)), key=lambda index: seconds[index] % 60, reverse=True)
    for index in by_remainder[: max(0, total_minutes - sum(minutes))]:
        minutes[index] += 1
    return minutes


def format_minutes(minutes):
    """Format minutes in the style of WakaTime, such as "1,234 hrs 5 mins"."""
    hours, rest = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours:,} hr{'' if hours == 1 else 's'}")
    if rest or not hours:
        parts.append(f"{rest} min{'' if rest == 1 else 's'}")
    return " ".join(parts)


def make_rows(names, minutes):
    total = sum(minutes)
    rows = []
    for name, value in zip(names, minutes):
        percent = round(value / total * 100, 2) if total else 0
        filled = round(percent / 4)
        rows.append(f"{name:<25}{format_minutes(value):<20}{'█' * filled}{'░' * (25 - filled)}   {percent:05.2f} % ")
    return "\n".join(rows)


def render_section(day_minutes, week_minutes, now, time_zone=TIME_ZONE):
    best_day = WEEK_DAYS[week_minutes.index(max(week_minutes))]
    day_rows = make_rows([f"{emoji} {name}" for emoji, name in DAY_TIMES], day_minutes)
    return "\n".join(
        [
            "",
            "```text",
            day_rows,
            "```",
            f"📅 **I'm Most Productive on {best_day}** ",
            "",
            "```text",
            make_rows(WEEK_DAYS, week_minutes),
            "```",
            "",
            "```text",
            f"🕑︎ Time Zone: {time_zone}",
            "```",
            "",
            f" Last Updated on {now.strftime('%d/%m/%Y %H:%M:%S')} UTC",
        ]
    )


def replace_between(text, start, end, content):
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise ValueError(f"README must contain {start} followed by {end}, once each")
    pattern = re.compile(f"{re.escape(start)}.*?{re.escape(end)}", re.DOTALL)
    return pattern.sub(lambda _: f"{start}\n{content}\n{end}", text)


def update_readme(readme, day_seconds, week_seconds, now):
    """Write the total and both charts. Returns (new README, total coding time as text)."""
    total_minutes = round(sum(day_seconds) / 60)
    if not total_minutes:
        raise ValueError("No coding time found, so the README was left unchanged")
    coding_time = format_minutes(total_minutes)
    readme = replace_between(
        readme, "<!--TOTAL_CODING_TIME_START-->", "<!--TOTAL_CODING_TIME_END-->", f"**Total Coding Time:** {coding_time}"
    )
    section = render_section(whole_minutes(day_seconds, total_minutes), whole_minutes(week_seconds, total_minutes), now)
    return replace_between(readme, "<!--START_SECTION:waka-->", "<!--END_SECTION:waka-->", section), coding_time


def main(argv):
    path = Path(argv[1] if len(argv) > 1 else "README.md")
    token = os.environ.get("WAKATIME_TOKEN", "").strip()
    if not token:
        raise RuntimeError("WAKATIME_TOKEN is not set")

    def get(resource):
        return waka_get(resource, token)

    first_day = fetch_first_day(get)
    today = datetime.now(ZoneInfo(TIME_ZONE)).date()
    day_seconds, week_seconds = split_by_time(fetch_durations(get, first_day, today))
    updated, coding_time = update_readme(path.read_text(encoding="utf-8"), day_seconds, week_seconds, datetime.now(timezone.utc))
    path.write_text(updated, encoding="utf-8")
    print(f"Total coding time: {coding_time}, from {(today - first_day).days + 1} days of activity.")


if __name__ == "__main__":
    main(sys.argv)
