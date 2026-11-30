"""Tests for safe Bizneo response classification."""

from __future__ import annotations

import importlib.util
import json
import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

if importlib.util.find_spec("aiohttp") is None:
    raise unittest.SkipTest("aiohttp no está instalado en el entorno local")

from aiohttp import ServerDisconnectedError

from custom_components.bizneo_signin.api import (
    BizneoApiClient,
    BizneoAuthError,
    BizneoConfigurationError,
    BizneoPermissionError,
    BizneoReadError,
)
from custom_components.bizneo_signin.const import SubmitResult


class FakeResponse:
    def __init__(self, status: int, headers=None, body=None) -> None:
        self.status = status
        self.headers = headers or {}
        self.body = {} if body is None else body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def read(self):
        if isinstance(self.body, bytes):
            return self.body
        return json.dumps(self.body).encode()

    async def json(self, content_type=None):
        return self.body


class RaisingContext:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __aenter__(self):
        raise self.error

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.responses.pop(0)

    def get(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.responses.pop(0)


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_and_client_error(self):
        success = BizneoApiClient(
            FakeSession(FakeResponse(201)), "https://acme.test", "42", "secret"
        )
        result = await success.async_submit({"logged_time": {}})
        self.assertEqual(result.result, SubmitResult.OK)

        bad_request = BizneoApiClient(
            FakeSession(FakeResponse(400)), "https://acme.test", "42", "secret"
        )
        result = await bad_request.async_submit({"logged_time": {}})
        self.assertEqual(result.result, SubmitResult.ERROR)

    async def test_auth_and_not_found_have_specific_exceptions(self):
        with self.assertRaises(BizneoAuthError):
            await BizneoApiClient(
                FakeSession(FakeResponse(401)), "https://acme.test", "42", "secret"
            ).async_submit({})
        with self.assertRaises(BizneoConfigurationError):
            await BizneoApiClient(
                FakeSession(FakeResponse(404)), "https://acme.test", "42", "secret"
            ).async_submit({})

    async def test_503_is_retried_but_other_5xx_is_uncertain(self):
        session = FakeSession(FakeResponse(503), FakeResponse(201))
        with patch("custom_components.bizneo_signin.api.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await BizneoApiClient(
                session, "https://acme.test", "42", "secret"
            ).async_submit({})
        self.assertEqual(result.result, SubmitResult.OK)
        self.assertEqual(len(session.calls), 2)
        sleep.assert_awaited_once()

        result = await BizneoApiClient(
            FakeSession(FakeResponse(500)), "https://acme.test", "42", "secret"
        ).async_submit({})
        self.assertEqual(result.result, SubmitResult.UNCERTAIN)

    async def test_429_is_retried_using_retry_after(self):
        session = FakeSession(FakeResponse(429, {"Retry-After": "1"}), FakeResponse(201))
        with patch("custom_components.bizneo_signin.api.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await BizneoApiClient(
                session, "https://acme.test", "42", "secret"
            ).async_submit({})
        self.assertEqual(result.result, SubmitResult.OK)
        sleep.assert_awaited_once_with(1)

    async def test_timeout_and_disconnect_are_uncertain_and_not_retried(self):
        for error in (TimeoutError(), ServerDisconnectedError()):
            session = FakeSession(RaisingContext(error))
            result = await BizneoApiClient(
                session, "https://acme.test", "42", "secret"
            ).async_submit({})
            self.assertEqual(result.result, SubmitResult.UNCERTAIN)
            self.assertEqual(len(session.calls), 1)


def client(*responses) -> tuple[BizneoApiClient, FakeSession]:
    session = FakeSession(*responses)
    return BizneoApiClient(session, "https://acme.test", "42", "secret"), session


class ReadApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_absences_follow_pagination(self):
        item = {"state": "approved", "start_at": "2026-03-02", "end_at": "2026-03-02"}
        api, session = client(
            FakeResponse(
                200,
                body={
                    "absences": [{**item, "kind_id": 1}],
                    "pagination": {"page_number": 1, "total_pages": 2},
                },
            ),
            FakeResponse(
                200, body={"absences": [{**item, "kind_id": 2}], "pagination": {"total_pages": 2}}
            ),
        )

        absences = await api.async_get_approved_absences(date(2026, 3, 2))

        self.assertEqual([absence.kind_id for absence in absences], [1, 2])
        self.assertEqual(len(session.calls), 2)
        (url,), kwargs = session.calls[1]
        self.assertEqual(url, "https://acme.test/api/v1/absences")
        self.assertIn(("page", "2"), kwargs["params"])
        self.assertIn(("token", "secret"), kwargs["params"])
        self.assertEqual(kwargs["headers"], {"Accept": "application/json"})

    async def test_approved_absences_filter_by_user_and_state(self):
        api, session = client(
            FakeResponse(
                200,
                body={
                    "absences": [
                        {
                            "user_id": 42,
                            "state": "approved",
                            "start_at": "2026-03-02",
                            "end_at": "2026-03-06",
                            "kind_id": 3,
                            "request_type": "complete_day",
                        },
                        {
                            "user_id": 7,
                            "state": "approved",
                            "start_at": "2026-03-02",
                            "end_at": "2026-03-02",
                            "kind_id": 3,
                        },
                    ],
                    "pagination": {"total_pages": 1},
                },
            )
        )

        absences = await api.async_get_approved_absences(date(2026, 3, 4))

        self.assertEqual(len(absences), 1)
        self.assertEqual(absences[0].start, date(2026, 3, 2))
        (url,), kwargs = session.calls[0]
        self.assertEqual(url, "https://acme.test/api/v1/absences")
        self.assertIn(("user_ids[]", "42"), kwargs["params"])
        self.assertIn(("state", "approved"), kwargs["params"])
        self.assertIn(("start_at", "2025-12-04"), kwargs["params"])
        self.assertIn(("end_at", "2026-06-02"), kwargs["params"])

    async def test_logged_time_only_counts_entries_of_that_day(self):
        day = date(2026, 3, 2)

        def logged(date_text, hours):
            # Shape observed from Bizneo: each item wraps a "logged_time" object.
            return {
                "logged_time": {
                    "id": 1,
                    "date": date_text,
                    "user_id": 42,
                    "logged_hours": hours,
                    "total_hours": 8.0 if hours else 0.0,
                }
            }

        segment = {"date": "2026-03-02", "start_at": "08:00:00", "end_at": "16:00:00"}
        api, session = client(
            FakeResponse(200, body={"logged_times": [], "pagination": {"total_pages": 1}}),
            FakeResponse(200, body={"logged_times": [logged("2026-03-02", [segment])]}),
            FakeResponse(200, body={"logged_times": [logged("2026-03-03", [segment])]}),
            FakeResponse(200, body={"logged_times": [logged("2026-03-02", [])]}),
            FakeResponse(200, body={"unexpected": []}),
        )
        self.assertFalse(await api.async_has_logged_time(day))
        self.assertTrue(await api.async_has_logged_time(day))
        self.assertFalse(await api.async_has_logged_time(day))
        self.assertFalse(await api.async_has_logged_time(day))
        with self.assertRaises(BizneoReadError):
            await api.async_has_logged_time(day)
        (url,), kwargs = session.calls[0]
        self.assertEqual(url, "https://acme.test/api/v1/users/42/logged-times")
        self.assertIn(("start_at", "2026-03-02"), kwargs["params"])
        self.assertIn(("end_at", "2026-03-02"), kwargs["params"])

    async def test_read_errors_are_typed_and_never_leak_the_token(self):
        api, _ = client(FakeResponse(401))
        with self.assertRaises(BizneoAuthError):
            await api.async_get_approved_absences(date(2026, 3, 2))

        api, _ = client(FakeResponse(404))
        with self.assertRaises(BizneoConfigurationError):
            await api.async_has_logged_time(date(2026, 3, 2))

        for response in (
            FakeResponse(500),
            RaisingContext(TimeoutError()),
            RaisingContext(ServerDisconnectedError()),
            FakeResponse(200, body=["not", "an", "object"]),
            FakeResponse(200, body={"unexpected": True}),
        ):
            api, _ = client(response)
            with self.assertRaises(BizneoReadError) as caught:
                await api.async_get_approved_absences(date(2026, 3, 2))
            self.assertNotIn("secret", str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)

    async def test_403_tells_missing_permission_from_invalid_token(self):
        # Bodies observed from Bizneo for each case.
        no_permission = (
            b'{"message":"Token does not have permission for this endpoint","status":"error"}'
        )
        api, _ = client(FakeResponse(403, body=no_permission))
        with self.assertRaises(BizneoPermissionError) as caught:
            await api.async_get_approved_absences(date(2026, 3, 2))
        self.assertEqual(caught.exception.endpoint, "absences")
        self.assertNotIn("secret", str(caught.exception))

        api, _ = client(FakeResponse(403, body=no_permission))
        with self.assertRaises(BizneoPermissionError) as caught:
            await api.async_has_logged_time(date(2026, 3, 2))
        self.assertEqual(caught.exception.endpoint, "logged-times")

        api, _ = client(FakeResponse(403, body={"errors": {"message": "Forbidden"}}))
        with self.assertRaises(BizneoAuthError):
            await api.async_get_approved_absences(date(2026, 3, 2))

    async def test_calendar_link_is_fetched_parsed_and_never_leaked(self):
        from zoneinfo import ZoneInfo

        link = "https://acme.test/icalendar/SECRET-LINK"
        feed = (
            b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260309\r\n"
            b"DTEND;VALUE=DATE:20260314\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        api, session = client(FakeResponse(200, body=feed))
        absences = await api.async_get_calendar_absences(link, ZoneInfo("Europe/Madrid"))
        self.assertEqual(len(absences), 1)
        self.assertEqual(absences[0].end, date(2026, 3, 13))
        (url,), kwargs = session.calls[0]
        self.assertEqual(url, link)
        self.assertIsNone(kwargs["params"])
        self.assertEqual(kwargs["headers"], {"Accept": "text/calendar"})

        for response in (
            FakeResponse(404),
            FakeResponse(403),
            FakeResponse(500),
            FakeResponse(200, body=b"<html>login</html>"),
            RaisingContext(TimeoutError()),
        ):
            api, _ = client(response)
            with self.assertRaises(BizneoReadError) as caught:
                await api.async_get_calendar_absences(link, ZoneInfo("Europe/Madrid"))
            self.assertNotIn("SECRET", str(caught.exception))

    async def test_read_503_is_retried(self):
        api, session = client(FakeResponse(503), FakeResponse(200, body={"logged_times": []}))
        with patch("custom_components.bizneo_signin.api.asyncio.sleep", new=AsyncMock()):
            self.assertFalse(await api.async_has_logged_time(date(2026, 3, 2)))
        self.assertEqual(len(session.calls), 2)


if __name__ == "__main__":
    unittest.main()
