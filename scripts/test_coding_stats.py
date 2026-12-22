"""Run with: python3 -m unittest discover -s scripts"""

import io
import json
import unittest
import urllib.error
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import coding_stats as cs

NOW = datetime(2026, 11, 29, 6, 58, 23, tzinfo=timezone.utc)
BERLIN = ZoneInfo("Europe/Berlin")
README = """intro
<!--TOTAL_CODING_TIME_START-->
**Total Coding Time:** 1 hr 2 mins
<!--TOTAL_CODING_TIME_END-->
<!--START_SECTION:waka-->
old stats
<!--END_SECTION:waka-->
outro
"""


def at(year, month, day, hour, minute=0):
    """UNIX time of a Berlin wall-clock time."""
    return datetime(year, month, day, hour, minute, tzinfo=BERLIN).timestamp()


class WakaGetTest(unittest.TestCase):
    def opener(self, *results):
        queue = list(results)
        self.requests = []

        def open_url(request, timeout):
            self.requests.append(request)
            result = queue.pop(0)
            if isinstance(result, Exception):
                raise result
            return io.BytesIO(json.dumps(result).encode())

        return open_url

    def http_error(self, code):
        return urllib.error.HTTPError(cs.WAKATIME_URL, code, "secret body", {}, io.BytesIO(b""))

    def test_returns_the_data_and_keeps_the_token_out_of_the_url(self):
        opener = self.opener({"data": [1, 2]})
        self.assertEqual(cs.waka_get("durations?date=2026-11-02", "secret-token", opener=opener), [1, 2])
        request = self.requests[0]
        self.assertEqual(request.full_url, cs.WAKATIME_URL + "durations?date=2026-11-02")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")

    def test_retries_after_a_server_error_or_a_broken_response(self):
        opener = self.opener(self.http_error(502), {"unexpected": True}, {"data": {"ok": 1}})
        self.assertEqual(cs.waka_get("x", "t", opener=opener, sleep=lambda _: None), {"ok": 1})

    def test_gives_up_after_every_attempt_failed(self):
        opener = self.opener(*[self.http_error(503)] * 5)
        with self.assertRaises(RuntimeError):
            cs.waka_get("x", "t", opener=opener, sleep=lambda _: None)
        self.assertEqual(len(self.requests), 5)

    def test_a_rejected_token_fails_at_once_without_leaking_the_response(self):
        opener = self.opener(self.http_error(401))
        with self.assertRaises(RuntimeError) as caught:
            cs.waka_get("x", "secret-token", opener=opener, sleep=lambda _: None)
        self.assertEqual(len(self.requests), 1)
        self.assertIn("HTTP 401", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))


class FetchTest(unittest.TestCase):
    def test_first_day_waits_until_wakatime_reports_the_range(self):
        answers = [{}, {"range": {"start_date": "2025-09-03"}}]
        self.assertEqual(cs.fetch_first_day(lambda _: answers.pop(0), sleep=lambda _: None), date(2025, 9, 3))

    def test_first_day_fails_when_it_is_never_reported(self):
        with self.assertRaises(RuntimeError):
            cs.fetch_first_day(lambda _: {}, sleep=lambda _: None)

    def test_asks_for_every_day_in_the_time_zone_of_the_charts(self):
        asked = []

        def get(path):
            asked.append(path)
            return [{"time": 100.5, "duration": 60.0, "project": "secret"}] if "11-02" in path else []

        durations = cs.fetch_durations(get, date(2026, 10, 31), date(2026, 11, 2))
        self.assertEqual(durations, [(100.5, 60.0)])
        self.assertEqual(
            sorted(asked),
            [f"durations?date={day}&timezone=Europe%2FBerlin" for day in ("2026-10-31", "2026-11-01", "2026-11-02")],
        )

    def test_one_failed_day_fails_everything(self):
        def get(path):
            if "11-01" in path:
                raise RuntimeError("WakaTime query failed (HTTP 500)")
            return []

        with self.assertRaises(RuntimeError):
            cs.fetch_durations(get, date(2026, 10, 31), date(2026, 11, 2))


class SplitTest(unittest.TestCase):
    def test_day_time_boundaries_in_berlin_time(self):
        # 2 November 2026 is a Monday. One minute at 05:59, 06:00, 12:00 and 18:00.
        starts = [at(2026, 11, 2, 5, 59), at(2026, 11, 2, 6), at(2026, 11, 2, 12), at(2026, 11, 2, 18)]
        day, week = cs.split_by_time([(start, 60) for start in starts])
        self.assertEqual(day, [60, 60, 60, 60])  # Morning, Daytime, Evening, Night
        self.assertEqual(week, [240, 0, 0, 0, 0, 0, 0])

    def test_activity_across_a_boundary_is_divided(self):
        # 11:50 to 12:20 is 10 minutes of morning and 20 minutes of daytime.
        day, _ = cs.split_by_time([(at(2026, 11, 2, 11, 50), 30 * 60)])
        self.assertEqual(day, [600, 1200, 0, 0])

    def test_activity_across_midnight_counts_for_both_days(self):
        # Monday 23:30 to Tuesday 00:30.
        day, week = cs.split_by_time([(at(2026, 11, 2, 23, 30), 60 * 60)])
        self.assertEqual(day, [0, 0, 1800, 1800])
        self.assertEqual(week, [1800, 1800, 0, 0, 0, 0, 0])

    def test_time_zone_can_move_the_weekday_and_follows_summer_time(self):
        # Sunday 23:30 UTC is Monday 00:30 in Berlin. In July, 04:30 UTC is 06:30 in Berlin.
        sunday = datetime(2026, 11, 1, 23, 30, tzinfo=timezone.utc).timestamp()
        july = datetime(2026, 7, 6, 4, 30, tzinfo=timezone.utc).timestamp()
        day, week = cs.split_by_time([(sunday, 60), (july, 60)])
        self.assertEqual(week, [120, 0, 0, 0, 0, 0, 0])
        self.assertEqual(day, [60, 0, 0, 60])

    def test_the_night_the_clocks_change_is_counted_once(self):
        # 25 October 2026, 01:00 to 04:00 on the clock, is 4 real hours: the hour from 2 to 3 happens twice.
        start = datetime(2026, 10, 24, 23, 0, tzinfo=timezone.utc).timestamp()
        day, week = cs.split_by_time([(start, 4 * 3600)])
        self.assertEqual(day, [0, 0, 0, 4 * 3600])
        self.assertEqual(sum(week), 4 * 3600)


class FormatTest(unittest.TestCase):
    def test_rounded_rows_add_up_to_the_total(self):
        # 3 x 100 seconds is 5 minutes: two rows round up, one rounds down.
        self.assertEqual(cs.whole_minutes([100.0, 100.0, 100.0], 5), [2, 2, 1])
        self.assertEqual(cs.whole_minutes([59.0, 61.0, 0.0], 2), [1, 1, 0])

    def test_time_text_follows_wakatime(self):
        self.assertEqual(cs.format_minutes(0), "0 mins")
        self.assertEqual(cs.format_minutes(1), "1 min")
        self.assertEqual(cs.format_minutes(60), "1 hr")
        self.assertEqual(cs.format_minutes(61), "1 hr 1 min")
        self.assertEqual(cs.format_minutes(74045), "1,234 hrs 5 mins")

    def test_row_layout_matches_the_previous_readme(self):
        row = cs.make_rows(["Monday"], [90])
        self.assertEqual(row, "Monday" + " " * 19 + "1 hr 30 mins" + " " * 8 + "█" * 25 + "   100.00 % ")
        self.assertIn("   00.00 % ", cs.make_rows(["Monday"], [0]))


class UpdateReadmeTest(unittest.TestCase):
    DAY = [3600.0, 5400.0, 0.0, 0.0]
    WEEK = [9000.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    def test_writes_the_total_and_both_charts(self):
        result, coding_time = cs.update_readme(README, self.DAY, self.WEEK, NOW)
        self.assertEqual(coding_time, "2 hrs 30 mins")
        self.assertIn("**Total Coding Time:** 2 hrs 30 mins\n", result)
        self.assertNotIn("1 hr 2 mins", result)
        self.assertNotIn("old stats", result)
        self.assertNotIn("commits", result)
        self.assertIn("🌞 Morning" + " " * 16 + "1 hr ", result)
        self.assertIn("🌆 Daytime" + " " * 16 + "1 hr 30 mins", result)
        self.assertIn("Monday" + " " * 19 + "2 hrs 30 mins", result)
        self.assertIn("I'm Most Productive on Monday", result)
        self.assertIn("Time Zone: Europe/Berlin", result)
        self.assertIn("Last Updated on 29/11/2026 06:58:23 UTC", result)
        self.assertTrue(result.startswith("intro\n"))
        self.assertTrue(result.endswith("outro\n"))

    def test_running_twice_gives_the_same_readme(self):
        once, _ = cs.update_readme(README, self.DAY, self.WEEK, NOW)
        self.assertEqual(cs.update_readme(once, self.DAY, self.WEEK, NOW)[0], once)

    def test_no_coding_time_or_missing_markers_fail(self):
        with self.assertRaises(ValueError):
            cs.update_readme(README, [0.0] * 4, [0.0] * 7, NOW)
        with self.assertRaises(ValueError):
            cs.update_readme("no markers here", self.DAY, self.WEEK, NOW)


if __name__ == "__main__":
    unittest.main()
