"""Tests for deterministic schedule and payload behavior."""

from __future__ import annotations

import random
import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.bizneo_signin.const import DEFAULT_OPTIONS, PauseType, SigninState
from custom_components.bizneo_signin.models import Absence, WorkSession
from custom_components.bizneo_signin.schedule import (
    ScheduleError,
    auto_entry_candidates,
    blocking_absence,
    build_payload,
    complete_missing_pauses,
    create_pause,
    generate_auto_session,
    in_time_window,
    is_working_day,
    parse_kind_ids,
    parse_non_working_dates,
    pause_window,
)

TZ = ZoneInfo("Europe/Madrid")


def at(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ)


class FirstChoice(random.Random):
    def choice(self, values):
        return values[0]


class LastChoice(random.Random):
    def choice(self, values):
        return values[-1]


class ScheduleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.options = dict(DEFAULT_OPTIONS)
        self.options.update(
            {
                "entry_window_start": "07:50",
                "entry_window_end": "08:10",
                "exit_window_start": "16:20",
                "exit_window_end": "16:40",
                "short_pause_window_start": "10:00",
                "short_pause_window_end": "11:45",
                "long_pause_window_start": "13:30",
                "long_pause_window_end": "14:30",
            }
        )

    def test_acceptance_payload_keeps_original_crossing_times(self):
        session = WorkSession(
            work_date="2026-03-02",
            entry_at=at("2026-03-02T07:58:00"),
            exit_at=at("2026-03-02T16:32:00"),
        )
        session.pauses.append(
            create_pause(
                session, PauseType.SHORT, at("2026-03-02T11:03:00"), self.options, FirstChoice()
            )
        )
        session.pauses.append(
            create_pause(
                session, PauseType.LONG, at("2026-03-02T14:01:00"), self.options, FirstChoice()
            )
        )

        payload = build_payload(session, self.options)

        hours = payload["logged_time"]["logged_hours"]
        self.assertEqual(payload["logged_time"]["date"], "2026-03-02")
        self.assertEqual(hours[0]["start_at"], "07:58:00")
        self.assertEqual(hours[-1]["end_at"], "16:32:00")
        self.assertEqual(len(hours), 3)

    def test_missing_pauses_are_generated_deterministically(self):
        session = WorkSession(
            work_date="2026-03-02",
            entry_at=at("2026-03-02T07:58:00"),
            exit_at=at("2026-03-02T16:32:00"),
        )

        pauses = complete_missing_pauses(session, self.options, FirstChoice())

        self.assertEqual([pause.kind for pause in pauses], [PauseType.SHORT, PauseType.LONG])
        self.assertTrue(all(pause.generated for pause in pauses))
        self.assertEqual(pauses[0].start.strftime("%H:%M"), "10:00")
        self.assertEqual(pauses[1].start.strftime("%H:%M"), "13:30")

    def test_friday_requires_only_long_pause(self):
        session = WorkSession(
            work_date="2026-03-06",
            entry_at=at("2026-03-06T07:58:00"),
            exit_at=at("2026-03-06T15:02:00"),
        )

        pauses = complete_missing_pauses(session, self.options, FirstChoice())

        self.assertEqual([pause.kind for pause in pauses], [PauseType.LONG])
        with self.assertRaisesRegex(ScheduleError, "viernes"):
            create_pause(
                session,
                PauseType.SHORT,
                at("2026-03-06T11:00:00"),
                self.options,
                FirstChoice(),
            )

    def test_explicit_rests_are_added_to_one_payload(self):
        self.options.update({"pauses_as_rest": True, "short_rest_id": 101, "long_rest_id": 202})
        session = WorkSession(
            work_date="2026-03-02",
            entry_at=at("2026-03-02T08:00:00"),
            exit_at=at("2026-03-02T16:30:00"),
        )
        session.pauses = complete_missing_pauses(session, self.options, FirstChoice())

        hours = build_payload(session, self.options)["logged_time"]["logged_hours"]

        self.assertEqual(len(hours), 5)
        self.assertEqual([part["rest"] for part in hours if "rest" in part], [101, 202])

    def test_duplicate_and_out_of_window_pause_are_rejected(self):
        session = WorkSession(
            work_date="2026-03-02",
            entry_at=at("2026-03-02T08:00:00"),
            exit_at=at("2026-03-02T16:30:00"),
        )
        session.pauses.append(
            create_pause(
                session, PauseType.SHORT, at("2026-03-02T11:00:00"), self.options, FirstChoice()
            )
        )
        with self.assertRaisesRegex(ScheduleError, "ya está registrada"):
            create_pause(
                session, PauseType.SHORT, at("2026-03-02T11:10:00"), self.options, FirstChoice()
            )
        with self.assertRaisesRegex(ScheduleError, "fuera"):
            create_pause(
                session, PauseType.LONG, at("2026-03-02T12:00:00"), self.options, FirstChoice()
            )

    def test_non_working_dates_and_fake_holiday(self):
        self.options["non_working_dates"] = "2026-03-03, 2026-04-06..2026-04-10"
        self.assertEqual(len(parse_non_working_dates(self.options["non_working_dates"])), 6)
        self.assertFalse(is_working_day(at("2026-03-03T08:00:00").date(), self.options))

        class FakeHolidays:
            @staticmethod
            def Spain(**kwargs):
                return {at("2026-03-04T08:00:00").date(): "Festivo"}

        self.options["community"] = "VC"
        self.assertFalse(
            is_working_day(at("2026-03-04T08:00:00").date(), self.options, FakeHolidays)
        )

    def test_national_holidays_apply_without_community(self):
        new_year = date(2026, 1, 1)  # Thursday, national holiday
        diada = date(2026, 9, 11)  # Friday, holiday only in Catalonia
        for community in ("none", "", None):
            self.options["community"] = community
            self.assertFalse(is_working_day(new_year, self.options))
            self.assertTrue(is_working_day(diada, self.options))
        self.options["community"] = "CT"
        self.assertFalse(is_working_day(new_year, self.options))
        self.assertFalse(is_working_day(diada, self.options))
        # The options form stores lowercase codes; older entries stored uppercase.
        self.options["community"] = "ct"
        self.assertFalse(is_working_day(diada, self.options))

    def test_unknown_community_is_rejected(self):
        self.options["community"] = "XX"
        with self.assertRaisesRegex(ScheduleError, "comunidad"):
            is_working_day(date(2026, 3, 2), self.options)

    def test_reversed_non_working_range_is_rejected(self):
        with self.assertRaisesRegex(ScheduleError, "al revés"):
            parse_non_working_dates("2026-04-10..2026-04-01")

    def test_payload_rejects_an_overnight_session(self):
        session = WorkSession(
            work_date="2026-03-02",
            entry_at=at("2026-03-02T22:00:00"),
            exit_at=at("2026-03-03T06:00:00"),
        )
        with self.assertRaisesRegex(ScheduleError, "mismo día"):
            build_payload(session, self.options)


MONDAY = date(2026, 3, 2)
FRIDAY = date(2026, 3, 6)


def worked(session: WorkSession) -> timedelta:
    paused = sum((pause.end - pause.start for pause in session.pauses), timedelta())
    return session.exit_at - session.entry_at - paused


class AutoSigninTests(unittest.TestCase):
    def setUp(self) -> None:
        # Tight windows: with 8h + 15 + 30 min of pauses only 07:50-07:55 can reach 16:40.
        self.options = dict(DEFAULT_OPTIONS)
        self.options.update(
            {
                "entry_window_start": "07:50",
                "entry_window_end": "08:10",
                "exit_window_start": "16:20",
                "exit_window_end": "16:40",
            }
        )

    def test_entry_candidates_leave_room_for_minimum_and_pauses(self):
        candidates = auto_entry_candidates(MONDAY, self.options)
        self.assertEqual(
            [moment.strftime("%H:%M") for moment in candidates],
            ["07:50", "07:51", "07:52", "07:53", "07:54", "07:55"],
        )

    def test_first_and_last_choices_reach_eight_effective_hours(self):
        for rng, entry in ((FirstChoice(), "07:50"), (LastChoice(), "07:55")):
            session = generate_auto_session(MONDAY, self.options, rng, TZ)
            self.assertEqual(session.state, SigninState.WORKING)
            self.assertTrue(session.automatic)
            self.assertEqual(session.work_date, "2026-03-02")
            self.assertEqual(session.entry_at.strftime("%H:%M"), entry)
            self.assertEqual(session.entry_at.tzinfo, TZ)
            self.assertEqual(
                [pause.kind for pause in session.pauses], [PauseType.SHORT, PauseType.LONG]
            )
            self.assertTrue(all(pause.generated for pause in session.pauses))
            self.assertEqual(worked(session), timedelta(hours=8))
            self.assertTrue(in_time_window(session.exit_at, "16:20", "16:40"))
            build_payload(session, self.options)

    def test_exit_stays_within_margin_of_the_minimum(self):
        self.options.update({"exit_window_end": "19:00", "auto_exit_margin_minutes": 15})
        session = generate_auto_session(MONDAY, self.options, LastChoice(), TZ)
        self.assertEqual(worked(session), timedelta(hours=8, minutes=15))

    def test_friday_uses_its_own_minimum_and_only_the_long_pause(self):
        options = dict(DEFAULT_OPTIONS)
        options["auto_min_work_hours_friday"] = 6
        session = generate_auto_session(FRIDAY, options, FirstChoice(), TZ)
        self.assertEqual([pause.kind for pause in session.pauses], [PauseType.LONG])
        # The long pause cannot start before 13:30, so it ends at 14:00 at the earliest
        # and the exit must come after it: 07:00-07:30 entries cannot reach 6h exactly.
        self.assertEqual(session.entry_at.strftime("%H:%M"), "07:31")
        self.assertEqual(session.pauses[0].start.strftime("%H:%M"), "13:30")
        self.assertEqual(session.exit_at.strftime("%H:%M"), "14:01")
        self.assertEqual(worked(session), timedelta(hours=6))

    def test_minimum_that_does_not_fit_is_rejected(self):
        self.options["auto_min_work_hours"] = 9
        self.assertEqual(auto_entry_candidates(MONDAY, self.options), [])
        with self.assertRaisesRegex(ScheduleError, "jornada automática"):
            generate_auto_session(MONDAY, self.options, FirstChoice(), TZ)

    def test_random_sessions_always_respect_windows_and_minimum(self):
        options = dict(DEFAULT_OPTIONS)
        options.update(
            {
                "randomize_pause_durations": True,
                "short_pause_min_minutes": 10,
                "short_pause_max_minutes": 20,
                "long_pause_min_minutes": 30,
                "long_pause_max_minutes": 60,
                "random_step_minutes": 5,
            }
        )
        margin = timedelta(minutes=options["auto_exit_margin_minutes"])
        for seed in range(200):
            for day, minimum, exit_window in (
                (MONDAY, timedelta(hours=8), ("15:30", "19:00")),
                (FRIDAY, timedelta(hours=6, minutes=30), ("13:30", "17:00")),
            ):
                session = generate_auto_session(day, options, random.Random(seed), TZ)
                with self.subTest(seed=seed, day=day):
                    self.assertTrue(in_time_window(session.entry_at, "07:00", "10:00"))
                    self.assertTrue(in_time_window(session.exit_at, *exit_window))
                    self.assertGreaterEqual(worked(session), minimum)
                    self.assertLessEqual(worked(session), minimum + margin)
                    previous_end = session.entry_at
                    for pause in session.pauses:
                        self.assertTrue(
                            in_time_window(pause.start, *pause_window(pause.kind, options))
                        )
                        self.assertLess(previous_end, pause.start)
                        previous_end = pause.end
                    self.assertLess(previous_end, session.exit_at)
                    payload = build_payload(session, options)
                    self.assertEqual(payload["logged_time"]["date"], day.isoformat())


def absence(kind_id=1, start="2026-03-02", end="2026-03-06", **extra) -> Absence:
    return Absence(
        kind_id=kind_id,
        start=date.fromisoformat(start),
        end=date.fromisoformat(end) if end else None,
        open=extra.get("open", False),
        request_type=extra.get("request_type", "complete_day"),
        state=extra.get("state", "approved"),
    )


class BlockingAbsenceTests(unittest.TestCase):
    def test_any_approved_absence_covering_the_day_blocks(self):
        found = blocking_absence([absence()], date(2026, 3, 4))
        self.assertIsNotNone(found)
        self.assertTrue(found.is_complete_day)

    def test_ignored_kind_pending_state_and_other_days_do_not_block(self):
        day = date(2026, 3, 4)
        self.assertIsNone(blocking_absence([absence(kind_id=2)], day, {2}))
        self.assertIsNotNone(blocking_absence([absence(kind_id=2)], day, {3}))
        self.assertIsNone(blocking_absence([absence(state="pending")], day))
        self.assertIsNone(blocking_absence([absence()], date(2026, 3, 9)))
        self.assertIsNone(blocking_absence([absence()], date(2026, 2, 27)))

    def test_open_absence_blocks_every_day_from_its_start(self):
        found = blocking_absence([absence(end=None, open=True)], date(2026, 6, 1))
        self.assertIsNotNone(found)

    def test_complete_day_is_preferred_over_hourly(self):
        hourly = absence(start="2026-03-04", end="2026-03-04", request_type="by_hours")
        self.assertFalse(blocking_absence([hourly], date(2026, 3, 4)).is_complete_day)
        found = blocking_absence([hourly, absence()], date(2026, 3, 4))
        self.assertTrue(found.is_complete_day)

    def test_kind_ids_are_parsed_from_commas_and_lines(self):
        self.assertEqual(parse_kind_ids(""), set())
        self.assertEqual(parse_kind_ids(None), set())
        self.assertEqual(
            parse_kind_ids("15627207, 15627200\n15627201,"), {15627207, 15627200, 15627201}
        )
        for bad in ("abc", "0", "-3", "1.5"):
            with self.assertRaisesRegex(ScheduleError, "tipo de ausencia"):
                parse_kind_ids(bad)


if __name__ == "__main__":
    unittest.main()
