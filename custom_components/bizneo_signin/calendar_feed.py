"""Read absences from the iCal link of a Bizneo personal calendar ("Mi calendario").

Bizneo publishes one VEVENT per absence with only SUMMARY (the absence kind
name), UID, DTSTART, DTEND and DTSTAMP. Whole-day absences use ``VALUE=DATE``
with an exclusive DTEND (the iCal standard: a Monday-Friday vacation ends on
Saturday); hourly absences use UTC date-times. The feed carries no STATUS, so
every event is taken as approved; STATUS values that mean "not happening" are
still honoured in case Bizneo adds them.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, tzinfo
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import Absence

# Calendar events never carry an absence kind ID, only its name.
CALENDAR_KIND_ID = 0
_SKIPPED_STATUSES = {"CANCELLED", "TENTATIVE"}


class CalendarFeedError(ValueError):
    """The calendar link or its content is not usable."""


def normalize_ical_url(value: str | None) -> str:
    """Return a usable HTTPS link, or "" when none is set.

    ``webcal://`` links (what "subscribe" buttons usually hand out) are the same
    resource over HTTPS.
    """
    url = str(value or "").strip()
    if not url:
        return ""
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://") :]
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise CalendarFeedError("invalid_ical_url")
    return url


def parse_ical_absences(text: str, tz: tzinfo) -> list[Absence]:
    """Turn an iCal document into absences, in the ``tz`` local dates."""
    if "BEGIN:VCALENDAR" not in text[:200]:
        raise CalendarFeedError("El calendario no tiene formato iCal")
    absences: list[Absence] = []
    event: dict[str, tuple[str, str]] | None = None
    for line in _unfold(text):
        if line == "BEGIN:VEVENT":
            event = {}
        elif line == "END:VEVENT":
            if event is not None:
                absence = _event_to_absence(event, tz)
                if absence is not None:
                    absences.append(absence)
            event = None
        elif event is not None:
            head, _, value = line.partition(":")
            name, _, params = head.partition(";")
            event[name.upper()] = (params, value.strip())
    return absences


def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for line in text.splitlines():
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def _event_to_absence(event: dict[str, tuple[str, str]], tz: tzinfo) -> Absence | None:
    if event.get("STATUS", ("", ""))[1].upper() in _SKIPPED_STATUSES:
        return None
    if "DTSTART" not in event:
        return None
    start = _parse_value(*event["DTSTART"], tz)
    end = _parse_value(*event["DTEND"], tz) if "DTEND" in event else None
    if isinstance(start, date) and not isinstance(start, datetime):
        # Whole days: DTEND is exclusive; without it the event lasts one day.
        whole_day_end = isinstance(end, date) and not isinstance(end, datetime)
        last = end - timedelta(days=1) if whole_day_end and end > start else start
        return Absence(CALENDAR_KIND_ID, start, last, False, "complete_day", "approved")
    if not isinstance(start, datetime):
        return None
    finish = end if isinstance(end, datetime) and end > start else start
    last_day = finish.date()
    if finish.time() == datetime.min.time() and last_day > start.date():
        # Ends exactly at midnight: the last touched day is the previous one.
        last_day -= timedelta(days=1)
    return Absence(CALENDAR_KIND_ID, start.date(), last_day, False, "by_hours", "approved")


def _parse_value(params: str, value: str, tz: tzinfo) -> date | datetime | None:
    if "VALUE=DATE" in params.upper() and "VALUE=DATE-TIME" not in params.upper():
        return _parse_date(value)
    if re.fullmatch(r"\d{8}", value):
        return _parse_date(value)
    match = re.fullmatch(r"(\d{8})T(\d{6})(Z?)", value)
    if not match:
        return None
    moment = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    if match.group(3):
        return moment.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
    tzid = re.search(r"TZID=([^;]+)", params, re.IGNORECASE)
    if tzid:
        try:
            return moment.replace(tzinfo=ZoneInfo(tzid.group(1).strip('"'))).astimezone(tz)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    # Floating time: wall-clock time wherever the reader is.
    return moment.replace(tzinfo=tz)


def _parse_date(value: str) -> date | None:
    try:
        return datetime.strptime(value[:8], "%Y%m%d").date()
    except ValueError:
        return None
