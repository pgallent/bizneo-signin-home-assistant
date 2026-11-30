"""Tests for reading absences from a Bizneo iCal link."""

from __future__ import annotations

import unittest
from datetime import date
from zoneinfo import ZoneInfo

from custom_components.bizneo_signin.calendar_feed import (
    CalendarFeedError,
    normalize_ical_url,
    parse_ical_absences,
)
from custom_components.bizneo_signin.schedule import blocking_absence

TZ = ZoneInfo("Europe/Madrid")

# Same shape Bizneo publishes: only SUMMARY, UID, DTSTART, DTEND and DTSTAMP;
# whole days with an exclusive DTEND, hourly absences in UTC.
FEED = """BEGIN:VCALENDAR\r
CALSCALE:GREGORIAN\r
VERSION:2.0\r
PRODID:-//Test//Bizneo//ES\r
BEGIN:VEVENT\r
DTEND;VALUE=DATE:20260314\r
DTSTAMP:20261130T180000Z\r
DTSTART;VALUE=DATE:20260309\r
SUMMARY:Vacaciones🏖️\r
UID:11111111-ab1cd\r
END:VEVENT\r
BEGIN:VEVENT\r
DTEND;VALUE=DATE:20260402\r
DTSTAMP:20261130T180000Z\r
DTSTART;VALUE=DATE:20260401\r
SUMMARY:Asuntos propios\r
UID:22222222-12abc\r
END:VEVENT\r
BEGIN:VEVENT\r
DTEND:20260505T143000Z\r
DTSTAMP:20261130T180000Z\r
DTSTART:20260505T080000Z\r
SUMMARY:Horas de Libre\r
  Disposición\r
UID:33333333-1ab2cd\r
END:VEVENT\r
END:VCALENDAR\r
"""


class CalendarFeedTests(unittest.TestCase):
    def test_whole_day_events_use_an_exclusive_end(self):
        absences = parse_ical_absences(FEED, TZ)
        vacation, own_day = absences[0], absences[1]
        self.assertEqual((vacation.start, vacation.end), (date(2026, 3, 9), date(2026, 3, 13)))
        self.assertTrue(vacation.is_complete_day)
        self.assertEqual((own_day.start, own_day.end), (date(2026, 4, 1), date(2026, 4, 1)))
        self.assertEqual(vacation.state, "approved")

    def test_blocks_the_vacation_week_but_not_the_saturday_after(self):
        absences = parse_ical_absences(FEED, TZ)
        for day in range(9, 14):
            self.assertIsNotNone(blocking_absence(absences, date(2026, 3, day)))
        self.assertIsNone(blocking_absence(absences, date(2026, 3, 14)))
        self.assertIsNone(blocking_absence(absences, date(2026, 3, 6)))
        self.assertIsNotNone(blocking_absence(absences, date(2026, 4, 1)))
        self.assertIsNone(blocking_absence(absences, date(2026, 4, 2)))

    def test_timed_events_are_hourly_absences_on_their_local_date(self):
        hourly = parse_ical_absences(FEED, TZ)[2]
        self.assertFalse(hourly.is_complete_day)
        self.assertEqual((hourly.start, hourly.end), (date(2026, 5, 5), date(2026, 5, 5)))
        found = blocking_absence(parse_ical_absences(FEED, TZ), date(2026, 5, 5))
        self.assertFalse(found.is_complete_day)

    def test_utc_times_are_converted_to_the_local_date(self):
        feed = (
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:20260301T233000Z\n"
            "DTEND:20260302T010000Z\nEND:VEVENT\nEND:VCALENDAR\n"
        )
        absence = parse_ical_absences(feed, TZ)[0]
        # 23:30 UTC on 1 March is 00:30 on 2 March in Madrid.
        self.assertEqual((absence.start, absence.end), (date(2026, 3, 2), date(2026, 3, 2)))

    def test_tzid_missing_end_and_skipped_statuses(self):
        feed = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;TZID=Europe/Madrid:20260601T090000\n"
            "DTEND;TZID=Europe/Madrid:20260601T110000\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260602\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260603\nDTEND;VALUE=DATE:20260604\n"
            "STATUS:CANCELLED\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260605\nDTEND;VALUE=DATE:20260606\n"
            "STATUS:TENTATIVE\nEND:VEVENT\n"
            "BEGIN:VEVENT\nSUMMARY:sin fecha\nEND:VEVENT\n"
            "END:VCALENDAR\n"
        )
        absences = parse_ical_absences(feed, TZ)
        self.assertEqual(len(absences), 2)
        self.assertEqual(absences[0].start, date(2026, 6, 1))
        self.assertFalse(absences[0].is_complete_day)
        self.assertEqual((absences[1].start, absences[1].end), (date(2026, 6, 2), date(2026, 6, 2)))

    def test_rejects_documents_that_are_not_ical(self):
        with self.assertRaises(CalendarFeedError):
            parse_ical_absences("<html>login</html>", TZ)

    def test_link_normalization(self):
        self.assertEqual(normalize_ical_url(""), "")
        self.assertEqual(normalize_ical_url(None), "")
        self.assertEqual(
            normalize_ical_url("  webcal://acme.bizneohr.com/icalendar/abc "),
            "https://acme.bizneohr.com/icalendar/abc",
        )
        self.assertEqual(
            normalize_ical_url("https://acme.bizneohr.com/icalendar/abc"),
            "https://acme.bizneohr.com/icalendar/abc",
        )
        for bad in ("http://acme.test/cal", "acme.test/cal", "ftp://acme.test/cal", "https://"):
            with self.assertRaises(CalendarFeedError):
                normalize_ical_url(bad)


if __name__ == "__main__":
    unittest.main()
