"""Tests for restart-safe serialization."""

import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

from custom_components.bizneo_signin.const import PauseType, SigninState
from custom_components.bizneo_signin.models import Absence, Pause, WorkSession


class ModelTests(unittest.TestCase):
    def test_round_trip_preserves_pending_crossings_and_payload(self):
        timezone = ZoneInfo("Europe/Madrid")
        start = datetime(2026, 3, 2, 7, 58, tzinfo=timezone)
        session = WorkSession(
            state=SigninState.EXIT_PENDING,
            work_date="2026-03-02",
            entry_at=start,
            exit_pending_at=datetime(2026, 3, 2, 16, 32, tzinfo=timezone),
            pauses=[
                Pause(PauseType.SHORT, start.replace(hour=11), start.replace(hour=11, minute=15))
            ],
            payload={"logged_time": {"date": "2026-03-02"}},
        )

        restored = WorkSession.from_dict(session.to_dict())

        self.assertEqual(restored.state, SigninState.EXIT_PENDING)
        self.assertEqual(restored.entry_at, session.entry_at)
        self.assertEqual(restored.exit_pending_at, session.exit_pending_at)
        self.assertEqual(restored.pauses[0].kind, PauseType.SHORT)
        self.assertEqual(restored.payload, session.payload)

    def test_automatic_flag_round_trips_and_defaults_to_false(self):
        session = WorkSession(state=SigninState.SKIPPED, work_date="2026-03-02", automatic=True)
        restored = WorkSession.from_dict(session.to_dict())
        self.assertTrue(restored.automatic)
        self.assertEqual(restored.state, SigninState.SKIPPED)
        legacy = session.to_dict()
        del legacy["automatic"]
        self.assertFalse(WorkSession.from_dict(legacy).automatic)

    def test_absence_from_api_documented_shapes(self):
        complete = Absence.from_api(
            {
                "id": 7,
                "state": "approved",
                "user_id": 186,
                "duration": {"total": 5, "unit": "days"},
                "start_at": "2026-03-02",
                "end_at": "2026-03-06",
                "open": False,
                "kind_id": 3,
                "request_type": "complete_day",
            }
        )
        self.assertEqual(complete.kind_id, 3)
        self.assertEqual((complete.start, complete.end), (date(2026, 3, 2), date(2026, 3, 6)))
        self.assertTrue(complete.is_complete_day)
        self.assertTrue(complete.covers(date(2026, 3, 6)))
        self.assertFalse(complete.covers(date(2026, 3, 7)))

        hourly = Absence.from_api(
            {
                "state": "approved",
                "start_at": "2026-03-04",
                "end_at": "2026-03-04",
                "kind_id": "5",
                "request_type": "by_hours",
                "time_per_day": [{"date": "2026-03-04", "start_at": "10:00:00", "minutes": 90}],
            }
        )
        self.assertEqual(hourly.kind_id, 5)
        self.assertFalse(hourly.is_complete_day)

        still_open = Absence.from_api(
            {"state": "approved", "start_at": "2026-01-10", "end_at": None, "kind_id": 9}
        )
        self.assertIsNone(still_open.end)
        self.assertTrue(still_open.covers(date(2026, 11, 30)))


if __name__ == "__main__":
    unittest.main()
