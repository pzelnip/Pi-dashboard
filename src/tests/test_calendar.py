"""Tests for iCal parsing and same-day filtering."""

import datetime as dt
import io
import unittest
from unittest import mock
from contextlib import redirect_stderr

from tests.helpers import fixture_text

from parsers import calendar as calendar_parser


class IcsUnfoldTests(unittest.TestCase):
    def test_unfolds_continuation_lines(self):
        text = "SUMMARY:Long summary\n  continued here\nDTSTART:20260101"

        lines = calendar_parser._ics_unfold(text)

        self.assertEqual(lines, ["SUMMARY:Long summary continued here", "DTSTART:20260101"])

    def test_first_line_with_leading_space_is_kept(self):
        # If the first line starts with space and there's no previous line to fold into,
        # it should not crash.
        text = " stray\nNORMAL:value"

        lines = calendar_parser._ics_unfold(text)

        self.assertEqual(lines[-1], "NORMAL:value")


class IcsParseDtTests(unittest.TestCase):
    def test_parses_date_only(self):
        result, all_day = calendar_parser._ics_parse_dt("20260501", {"VALUE": "DATE"})

        self.assertEqual(result, dt.date(2026, 5, 1))
        self.assertTrue(all_day)

    def test_parses_date_only_without_explicit_value_param(self):
        result, all_day = calendar_parser._ics_parse_dt("20260501", {})

        self.assertEqual(result, dt.date(2026, 5, 1))
        self.assertTrue(all_day)

    def test_parses_naive_timed(self):
        result, all_day = calendar_parser._ics_parse_dt("20260501T143000", {})

        self.assertEqual(result, dt.datetime(2026, 5, 1, 14, 30, 0))
        self.assertFalse(all_day)

    def test_parses_utc_timed(self):
        # UTC value should be converted to local naive.
        result, all_day = calendar_parser._ics_parse_dt("20260501T180000Z", {})

        self.assertIsInstance(result, dt.datetime)
        self.assertIsNone(result.tzinfo)
        self.assertFalse(all_day)


class IcsUnescapeTests(unittest.TestCase):
    def test_unescape_handles_common_sequences(self):
        result = calendar_parser._ics_unescape("Has\\, comma and\\nnewline\\;semi\\\\back")

        self.assertEqual(result, "Has, comma and newline;semi\\back")

    def test_escaped_backslash_before_n_is_not_a_newline(self):
        self.assertEqual(calendar_parser._ics_unescape(r"C:\\new"), "C:\\new")

    def test_escaped_backslash_before_comma(self):
        self.assertEqual(calendar_parser._ics_unescape(r"a\\,b"), "a\\,b")

    def test_escaped_backslash_before_semicolon(self):
        self.assertEqual(calendar_parser._ics_unescape(r"a\\;b"), "a\\;b")


class ParseIcsTests(unittest.TestCase):
    def _parse(self, text: str):
        # parse_ics writes informational stderr lines for skipped recurring events.
        # Silence them so test output stays clean.
        with redirect_stderr(io.StringIO()):
            return calendar_parser.parse_ics(text)

    def test_parses_events_including_recurring(self):
        text = fixture_text("calendar.ics")

        events = self._parse(text)

        recurring = next(e for e in events if e["summary"] == "Recurring weekly thing")
        self.assertEqual(recurring["rrule"], "FREQ=WEEKLY;BYDAY=FR")
        self.assertEqual(recurring["uid"], "event-recurring@example.com")
        self.assertEqual(len(recurring["exdates"]), 1)
        override = next(e for e in events if "recurrenceId" in e)
        self.assertEqual(override["recurrenceId"], dt.datetime(2026, 5, 1, 9, 0))
        cancelled = next(e for e in events if e["summary"] == "Cancelled one-off")
        self.assertEqual(cancelled["status"], "CANCELLED")
        # 7 one-offs + weekly series + daily series + its override + cancelled one-off
        self.assertEqual(len(events), 11)

    def test_fixture_events_today(self):
        events = calendar_parser.events_on(self._parse(fixture_text("calendar.ics")),
                                           dt.date(2026, 5, 1))

        summaries = sorted(e["summary"] for e in events)
        self.assertIn("Recurring weekly thing", summaries)
        self.assertIn("Daily standup (moved)", summaries)
        self.assertNotIn("Daily standup", summaries)
        self.assertNotIn("Cancelled one-off", summaries)
        self.assertNotIn("Past event", summaries)

    def test_ignores_properties_inside_valarm(self):
        text = _cal(
            "UID:a", "SUMMARY:Real", "DTSTART:20260501T090000",
            "BEGIN:VALARM", "SUMMARY:Alarm text", "ACTION:EMAIL", "END:VALARM",
        )

        events = self._parse(text)

        self.assertEqual(events[0]["summary"], "Real")

    def test_unfolds_long_summary(self):
        text = fixture_text("calendar.ics")

        events = self._parse(text)

        folded = next(e for e in events if e["summary"].startswith("Long summary"))
        self.assertIn("RFC 5545 says so", folded["summary"])

    def test_unescapes_summary(self):
        text = fixture_text("calendar.ics")

        events = self._parse(text)

        escaped = next(e for e in events if "comma" in e["summary"])
        self.assertEqual(escaped["summary"], "Has, comma and newline")


def _cal(*vevents) -> str:
    """Build a VCALENDAR from VEVENT bodies. Each argument is either a single
    property line (all lines form one VEVENT) or a tuple of lines (one VEVENT
    per tuple)."""
    if vevents and isinstance(vevents[0], str):
        vevents = (vevents,)
    body = []
    for ev in vevents:
        body += ["BEGIN:VEVENT", *ev, "END:VEVENT"]
    return "\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *body, "END:VCALENDAR"])


class RecurrenceTests(unittest.TestCase):
    def _today(self, text: str, today: dt.date) -> list[dict]:
        with redirect_stderr(io.StringIO()):
            return calendar_parser.events_on(calendar_parser.parse_ics(text), today)

    def _starts(self, text: str, today: dt.date) -> list:
        return [e["start"] for e in self._today(text, today)]

    def test_daily_interval_two_on_and_off_days(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T090000",
                    "DTEND:20260501T100000", "RRULE:FREQ=DAILY;INTERVAL=2")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 7)),
                         [dt.datetime(2026, 5, 7, 9, 0)])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 8)), [])

    def test_instance_end_is_shifted_to_today(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T090000",
                    "DTEND:20260501T100000", "RRULE:FREQ=DAILY")

        [ev] = self._today(text, dt.date(2026, 6, 3))

        self.assertEqual(ev["end"], dt.datetime(2026, 6, 3, 10, 0))

    def test_weekly_byday(self):
        # 2026-05-04 is a Monday.
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260504T180000",
                    "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR")

        for day in (4, 6, 8, 11, 13, 15):
            self.assertEqual(len(self._starts(text, dt.date(2026, 5, day))), 1, day)
        for day in (5, 7, 9, 10, 12):
            self.assertEqual(self._starts(text, dt.date(2026, 5, day)), [], day)

    def test_weekly_interval_with_sunday_week_start(self):
        # Every other week on Sunday and Monday, weeks starting Sunday.
        # 2026-05-03 is a Sunday.
        text = _cal("UID:a", "SUMMARY:x", "DTSTART;VALUE=DATE:20260503",
                    "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=SU,MO;WKST=SU")

        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 4))), 1)
        self.assertEqual(self._starts(text, dt.date(2026, 5, 10)), [])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 11)), [])
        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 17))), 1)
        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 18))), 1)

    def test_monthly_last_friday(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260130T170000",
                    "RRULE:FREQ=MONTHLY;BYDAY=-1FR")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 29)),
                         [dt.datetime(2026, 5, 29, 17, 0)])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 22)), [])

    def test_monthly_second_tuesday(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART;VALUE=DATE:20260113",
                    "RRULE:FREQ=MONTHLY;BYDAY=2TU")

        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 12))), 1)
        self.assertEqual(self._starts(text, dt.date(2026, 5, 5)), [])

    def test_monthly_31st_skips_30_day_month(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART;VALUE=DATE:20260131",
                    "RRULE:FREQ=MONTHLY;BYMONTHDAY=31")

        self.assertEqual(self._starts(text, dt.date(2026, 4, 30)), [])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 1)), [])
        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 31))), 1)

    def test_monthly_last_day_of_month(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART;VALUE=DATE:20260131",
                    "RRULE:FREQ=MONTHLY;BYMONTHDAY=-1")

        self.assertEqual(len(self._starts(text, dt.date(2026, 4, 30))), 1)
        self.assertEqual(len(self._starts(text, dt.date(2026, 2, 28))), 1)

    def test_yearly_all_day_birthday(self):
        text = _cal("UID:a", "SUMMARY:Birthday", "DTSTART;VALUE=DATE:19900501",
                    "DTEND;VALUE=DATE:19900502", "RRULE:FREQ=YEARLY")

        [ev] = self._today(text, dt.date(2026, 5, 1))

        self.assertEqual(ev["start"], dt.date(2026, 5, 1))
        self.assertEqual(ev["end"], dt.date(2026, 5, 2))
        self.assertTrue(ev["allDay"])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 2)), [])

    def test_yearly_feb_29_only_in_leap_years(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART;VALUE=DATE:20200229",
                    "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29")

        self.assertEqual(len(self._starts(text, dt.date(2028, 2, 29))), 1)
        self.assertEqual(self._starts(text, dt.date(2027, 2, 28)), [])
        self.assertEqual(self._starts(text, dt.date(2027, 3, 1)), [])

    def test_count_exhausted(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T090000",
                    "RRULE:FREQ=DAILY;COUNT=3")

        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 3))), 1)
        self.assertEqual(self._starts(text, dt.date(2026, 5, 4)), [])

    def test_count_includes_exdated_instances(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T090000",
                    "RRULE:FREQ=DAILY;COUNT=3", "EXDATE:20260502T090000")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 2)), [])
        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 3))), 1)
        self.assertEqual(self._starts(text, dt.date(2026, 5, 4)), [])

    def test_until_utc_value_passed(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T120000",
                    "RRULE:FREQ=DAILY;UNTIL=20260503T235959Z")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 10)), [])
        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 2))), 1)

    def test_until_date_value_is_inclusive(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART;VALUE=DATE:20260501",
                    "RRULE:FREQ=DAILY;UNTIL=20260503")

        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 3))), 1)
        self.assertEqual(self._starts(text, dt.date(2026, 5, 4)), [])

    def test_exdate_comma_separated_removes_today(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T090000",
                    "RRULE:FREQ=DAILY", "EXDATE:20260505T090000,20260506T090000")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 5)), [])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 6)), [])
        self.assertEqual(len(self._starts(text, dt.date(2026, 5, 7))), 1)

    def test_exdate_with_tzid_removes_today(self):
        zone = "America/Vancouver"
        text = _cal("UID:a", "SUMMARY:x", f"DTSTART;TZID={zone}:20260501T090000",
                    "RRULE:FREQ=DAILY", f"EXDATE;TZID={zone}:20260505T090000")
        start = calendar_parser._ics_parse_dt("20260505T090000", {"TZID": zone})[0]

        self.assertNotIn(start, self._starts(text, start.date()))
        self.assertIn(start + dt.timedelta(days=1),
                      self._starts(text, start.date() + dt.timedelta(days=1)))

    def test_recurrence_id_override_moves_todays_instance(self):
        text = _cal(
            ("UID:a", "SUMMARY:Standup", "DTSTART:20260501T090000",
             "DTEND:20260501T091500", "RRULE:FREQ=DAILY"),
            ("UID:a", "RECURRENCE-ID:20260505T090000", "SUMMARY:Standup",
             "DTSTART:20260505T140000", "DTEND:20260505T141500"),
        )

        self.assertEqual(self._starts(text, dt.date(2026, 5, 5)),
                         [dt.datetime(2026, 5, 5, 14, 0)])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 6)),
                         [dt.datetime(2026, 5, 6, 9, 0)])

    def test_cancelled_override_hides_todays_instance(self):
        text = _cal(
            ("UID:a", "SUMMARY:Standup", "DTSTART:20260501T090000", "RRULE:FREQ=DAILY"),
            ("UID:a", "RECURRENCE-ID:20260505T090000", "STATUS:CANCELLED",
             "DTSTART:20260505T090000"),
        )

        self.assertEqual(self._starts(text, dt.date(2026, 5, 5)), [])

    def test_override_without_series_is_one_off(self):
        text = _cal("UID:orphan", "RECURRENCE-ID:20260505T090000", "SUMMARY:x",
                    "DTSTART:20260505T100000")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 5)),
                         [dt.datetime(2026, 5, 5, 10, 0)])

    def test_cancelled_one_off_hidden(self):
        text = _cal("UID:a", "SUMMARY:x", "STATUS:CANCELLED", "DTSTART:20260505T090000")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 5)), [])

    def test_cancelled_series_hidden(self):
        text = _cal("UID:a", "SUMMARY:x", "STATUS:CANCELLED", "DTSTART:20260501T090000",
                    "RRULE:FREQ=DAILY")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 5)), [])

    def test_two_day_weekly_event_started_yesterday_shows_today(self):
        # Thursday 2026-04-30 for two days, weekly.
        text = _cal("UID:a", "SUMMARY:x", "DTSTART;VALUE=DATE:20260430",
                    "DTEND;VALUE=DATE:20260502", "RRULE:FREQ=WEEKLY")

        self.assertEqual(self._starts(text, dt.date(2026, 5, 8)), [dt.date(2026, 5, 7)])
        self.assertEqual(self._starts(text, dt.date(2026, 5, 9)), [])

    def test_timed_overnight_instance_from_yesterday_shows_today(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T230000",
                    "DTEND:20260502T010000", "RRULE:FREQ=DAILY")

        starts = self._starts(text, dt.date(2026, 5, 5))

        self.assertEqual(starts, [dt.datetime(2026, 5, 4, 23, 0), dt.datetime(2026, 5, 5, 23, 0)])

    def test_unsupported_rules_skip_series_and_log(self):
        for extra in ("RRULE:FREQ=MONTHLY;BYDAY=MO;BYSETPOS=1",
                      "RRULE:FREQ=HOURLY",
                      "RRULE:FREQ=WEEKLY;WKST=TU",
                      "RRULE:FREQ=DAILY;INTERVAL=x"):
            with self.subTest(extra=extra):
                text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T090000", extra)
                err = io.StringIO()

                with redirect_stderr(err):
                    events = calendar_parser.events_on(
                        calendar_parser.parse_ics(text), dt.date(2026, 5, 1))

                self.assertEqual(events, [])  # not even DTSTART as a one-off
                self.assertIn("skipped 1 recurring series", err.getvalue())

    def test_rdate_series_skipped_with_override_and_logged(self):
        text = _cal(
            ("UID:a", "SUMMARY:x", "DTSTART:20260501T090000",
             "RRULE:FREQ=DAILY", "RDATE:20260510T090000"),
            ("UID:a", "RECURRENCE-ID:20260503T090000", "SUMMARY:x",
             "DTSTART:20260503T100000"),
        )
        err = io.StringIO()

        with redirect_stderr(err):
            events = calendar_parser.events_on(
                calendar_parser.parse_ics(text), dt.date(2026, 5, 3))

        self.assertEqual(events, [])
        self.assertIn("RDATE", err.getvalue())

    def test_bysetpos_logged_by_part_name(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20260501T090000",
                    "RRULE:FREQ=MONTHLY;BYDAY=MO;BYSETPOS=1")
        err = io.StringIO()

        with redirect_stderr(err):
            calendar_parser.events_on(calendar_parser.parse_ics(text), dt.date(2026, 5, 1))

        self.assertIn("BYSETPOS", err.getvalue())

    def test_old_dtstart_without_count_is_fast(self):
        text = _cal("UID:a", "SUMMARY:x", "DTSTART:20160501T090000", "RRULE:FREQ=DAILY")
        events = calendar_parser.parse_ics(text)

        with mock.patch.object(calendar_parser, "_period_dates",
                               wraps=calendar_parser._period_dates) as spy:
            starts = [e["start"] for e in calendar_parser.events_on(events, dt.date(2026, 5, 1))]

        self.assertEqual(starts, [dt.datetime(2026, 5, 1, 9, 0)])
        self.assertLess(spy.call_count, 10)


class FetchCalendarTests(unittest.TestCase):
    EMPTY = b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n"

    def _fetch(self, bodies: dict):
        def fake_fetch_cached(url, **kwargs):
            body = bodies[url]
            if isinstance(body, Exception):
                raise body
            return body

        with mock.patch.object(calendar_parser, "fetch_cached", side_effect=fake_fetch_cached), \
                redirect_stderr(io.StringIO()):
            return calendar_parser.fetch_calendar(list(bodies))

    def test_every_source_failing_is_counted(self):
        events, failed = self._fetch({"https://a/x.ics": OSError("down"),
                                      "https://b/y.ics": ValueError("bad")})

        self.assertEqual(events, [])
        self.assertEqual(failed, 2)

    def test_one_failing_source_keeps_the_others(self):
        today = dt.date.today().strftime("%Y%m%d")
        good = _cal("UID:a", "SUMMARY:Today", f"DTSTART;VALUE=DATE:{today}").encode()

        events, failed = self._fetch({"https://a/x.ics": OSError("down"),
                                      "https://b/y.ics": good})

        self.assertEqual([e["summary"] for e in events], ["Today"])
        self.assertEqual(events[0]["source"], 1)
        self.assertEqual(failed, 1)

    def test_event_in_two_calendars_is_shown_once_from_the_first(self):
        today = dt.date.today().strftime("%Y%m%d")
        shared = ("UID:same@x", "SUMMARY:Shared", f"DTSTART:{today}T110000",
                  f"DTEND:{today}T113000")
        own = ("UID:other@x", "SUMMARY:Own", f"DTSTART:{today}T090000")

        events, _ = self._fetch({"https://a/x.ics": _cal(shared).encode(),
                                 "https://b/y.ics": _cal(own, shared).encode()})

        self.assertEqual([(e["summary"], e["source"]) for e in events],
                         [("Own", 1), ("Shared", 0)])

    def test_occurrences_sharing_a_uid_at_different_times_are_all_kept(self):
        # e.g. a series instance plus a RECURRENCE-ID override moved onto
        # the same day: one UID, two starts.
        today = dt.date.today().strftime("%Y%m%d")
        body = _cal(("UID:r@x", "SUMMARY:Pill", f"DTSTART:{today}T080000"),
                    ("UID:r@x", "SUMMARY:Pill", f"DTSTART:{today}T200000"))

        events, _ = self._fetch({"https://a/x.ics": body.encode()})

        self.assertEqual(len(events), 2)

    def test_events_without_uid_dedupe_on_summary_and_times(self):
        today = dt.date.today().strftime("%Y%m%d")
        ev = ("SUMMARY:No uid", f"DTSTART:{today}T100000", f"DTEND:{today}T110000")
        moved = ("SUMMARY:No uid", f"DTSTART:{today}T120000", f"DTEND:{today}T130000")

        events, _ = self._fetch({"https://a/x.ics": _cal(ev).encode(),
                                 "https://b/y.ics": _cal(ev, moved).encode()})

        self.assertEqual([e["start"][-8:] for e in events], ["10:00:00", "12:00:00"])

    def test_valid_empty_calendar_is_not_a_failure(self):
        events, failed = self._fetch({"https://a/x.ics": self.EMPTY})

        self.assertEqual((events, failed), ([], 0))


class EventOccursTodayTests(unittest.TestCase):
    def setUp(self):
        self.today = dt.date(2026, 5, 1)

    def test_all_day_today_with_exclusive_end(self):
        ev = {
            "start": dt.date(2026, 5, 1),
            "end": dt.date(2026, 5, 2),
            "allDay": True,
            "summary": "x",
        }

        self.assertTrue(calendar_parser._event_occurs_today(ev, self.today))

    def test_all_day_yesterday_excluded(self):
        ev = {
            "start": dt.date(2026, 4, 30),
            "end": dt.date(2026, 5, 1),  # exclusive end
            "allDay": True,
            "summary": "x",
        }

        self.assertFalse(calendar_parser._event_occurs_today(ev, self.today))

    def test_all_day_multiday_spans_today(self):
        ev = {
            "start": dt.date(2026, 4, 30),
            "end": dt.date(2026, 5, 3),
            "allDay": True,
            "summary": "x",
        }

        self.assertTrue(calendar_parser._event_occurs_today(ev, self.today))

    def test_all_day_missing_end_treats_as_same_day(self):
        ev = {"start": dt.date(2026, 5, 1), "allDay": True, "summary": "x"}

        self.assertTrue(calendar_parser._event_occurs_today(ev, self.today))

    def test_timed_event_today_inclusive_end(self):
        ev = {
            "start": dt.datetime(2026, 5, 1, 18, 0),
            "end": dt.datetime(2026, 5, 1, 19, 0),
            "allDay": False,
            "summary": "x",
        }

        self.assertTrue(calendar_parser._event_occurs_today(ev, self.today))

    def _timed(self, start, end=None):
        ev = {"start": start, "allDay": False, "summary": "x"}
        if end is not None:
            ev["end"] = end
        return ev

    def test_timed_event_ending_at_midnight_excluded_next_day(self):
        ev = self._timed(dt.datetime(2026, 4, 30, 22, 0), dt.datetime(2026, 5, 1, 0, 0))

        self.assertFalse(calendar_parser._event_occurs_today(ev, self.today))

    def test_timed_event_ending_after_midnight_included(self):
        ev = self._timed(dt.datetime(2026, 4, 30, 22, 0), dt.datetime(2026, 5, 1, 0, 30))

        self.assertTrue(calendar_parser._event_occurs_today(ev, self.today))

    def test_zero_length_timed_event_today_included(self):
        ev = self._timed(dt.datetime(2026, 5, 1, 9, 0))

        self.assertTrue(calendar_parser._event_occurs_today(ev, self.today))

    def test_zero_length_timed_event_at_midnight_today_included(self):
        start = dt.datetime(2026, 5, 1, 0, 0)
        ev = self._timed(start, start)

        self.assertTrue(calendar_parser._event_occurs_today(ev, self.today))

    def test_zero_length_timed_event_at_midnight_tomorrow_excluded(self):
        ev = self._timed(dt.datetime(2026, 5, 2, 0, 0))

        self.assertFalse(calendar_parser._event_occurs_today(ev, self.today))

    def test_future_event_excluded(self):
        ev = {
            "start": dt.date(2026, 6, 1),
            "end": dt.date(2026, 6, 2),
            "allDay": True,
            "summary": "x",
        }

        self.assertFalse(calendar_parser._event_occurs_today(ev, self.today))


if __name__ == "__main__":
    unittest.main()
