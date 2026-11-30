"""Asynchronous Bizneo API client: one write (logged time) and safe, repeatable reads."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import date, timedelta, tzinfo
from typing import Any
from urllib.parse import quote

from aiohttp import (
    ClientConnectionError,
    ClientConnectorError,
    ClientError,
    ClientResponseError,
    ClientSession,
)

from .calendar_feed import CalendarFeedError, parse_ical_absences
from .const import SubmitResult
from .models import Absence

# Bizneo's docs leave unclear whether start_at/end_at match absences that only
# overlap the period, so a wide window is fetched and filtered locally.
ABSENCE_LOOKUP_DAYS = 90
PAGE_SIZE = 100
MAX_PAGES = 50


class BizneoAuthError(Exception):
    """Bizneo rejected the token."""


class BizneoConfigurationError(Exception):
    """Bizneo domain or user ID is invalid."""


class BizneoReadError(Exception):
    """A read request failed; nothing was written, so it is always safe to repeat."""


class BizneoPermissionError(Exception):
    """The token is valid but may not read this endpoint.

    Bizneo answers 403 both to an invalid token (``{"errors": {"message":
    "Forbidden"}}``) and to a valid one lacking a permission (``{"message":
    "Token does not have permission for this endpoint"}``); only the body
    tells them apart.
    """

    def __init__(self, endpoint: str) -> None:
        super().__init__(f"El token de Bizneo no tiene permiso para consultar {endpoint}")
        self.endpoint = endpoint


@dataclass(slots=True)
class ApiResult:
    """Safe API result without credentials or personal data."""

    result: SubmitResult
    message: str
    status: int | None = None


class BizneoApiClient:
    """Submit full workdays to Bizneo using Home Assistant's web session."""

    def __init__(
        self,
        session: ClientSession,
        domain: str,
        user_id: str,
        token: str,
        *,
        retries: int = 3,
    ) -> None:
        self._session = session
        self._domain = domain.rstrip("/")
        self._user_id = user_id
        self._token = token
        self._retries = retries

    async def async_submit(self, payload: dict[str, Any]) -> ApiResult:
        """Submit once, retrying only errors known not to have been accepted."""
        url = f"{self._domain}/api/v1/users/{quote(self._user_id, safe='')}/logged-times"
        for attempt in range(self._retries + 1):
            try:
                async with self._session.post(
                    url,
                    params={"token": self._token},
                    json=payload,
                    headers={"Accept": "application/json"},
                    timeout=30,
                ) as response:
                    status = response.status
                    if 200 <= status < 300:
                        await response.read()
                        return ApiResult(SubmitResult.OK, "Jornada registrada", status)
                    if status in (401, 403):
                        raise BizneoAuthError("Bizneo rechazó las credenciales")
                    if status == 404:
                        raise BizneoConfigurationError("Bizneo no encuentra el usuario o la ruta")
                    if status in (429, 503) and attempt < self._retries:
                        await response.read()
                        retry_after = response.headers.get("Retry-After", "")
                        delay = (
                            min(int(retry_after), 60)
                            if retry_after.isdigit()
                            else 2 ** (attempt + 1)
                        )
                        await asyncio.sleep(delay)
                        continue
                    if status >= 500:
                        await response.read()
                        return ApiResult(
                            SubmitResult.UNCERTAIN,
                            f"Respuesta dudosa de Bizneo (HTTP {status})",
                            status,
                        )
                    await response.read()
                    return ApiResult(SubmitResult.ERROR, f"Bizneo respondió HTTP {status}", status)
            except (BizneoAuthError, BizneoConfigurationError):
                raise
            except TimeoutError:
                return ApiResult(
                    SubmitResult.UNCERTAIN,
                    "Bizneo no respondió a tiempo; comprueba la jornada antes de reenviar",
                )
            except ClientConnectorError:
                # Connection establishment failures have no response and are safe to retry.
                if attempt < self._retries:
                    await asyncio.sleep(2 ** (attempt + 1))
                    continue
                return ApiResult(SubmitResult.ERROR, "No se pudo conectar con Bizneo")
            except (ClientConnectionError, ClientResponseError, ClientError):
                # Any failure after a request may have reached the server is uncertain.
                return ApiResult(
                    SubmitResult.UNCERTAIN,
                    "La conexión se cortó durante la respuesta; comprueba Bizneo",
                )
        return ApiResult(SubmitResult.ERROR, "Bizneo sigue pidiendo esperar")

    async def async_get_approved_absences(self, day: date) -> list[Absence]:
        """Return the user's approved absences around ``day``."""
        start = day - timedelta(days=ABSENCE_LOOKUP_DAYS)
        end = day + timedelta(days=ABSENCE_LOOKUP_DAYS)
        items = await self._async_get_pages(
            "/api/v1/absences",
            [
                ("user_ids[]", self._user_id),
                ("state", "approved"),
                ("start_at", start.isoformat()),
                ("end_at", end.isoformat()),
            ],
            "absences",
        )
        absences: list[Absence] = []
        for item in items:
            try:
                absence = Absence.from_api(item)
            except (KeyError, TypeError, ValueError) as err:
                raise BizneoReadError(
                    "Bizneo devolvió una ausencia con un formato inesperado"
                ) from err
            if str(item.get("user_id", self._user_id)) == str(self._user_id):
                absences.append(absence)
        return absences

    async def async_has_logged_time(self, day: date) -> bool:
        """Return whether Bizneo already holds logged time for ``day``."""
        data = await self._async_get_json(
            f"/api/v1/users/{quote(self._user_id, safe='')}/logged-times",
            [
                ("start_at", day.isoformat()),
                ("end_at", day.isoformat()),
                ("page", "1"),
                ("page_size", "10"),
            ],
        )
        # Observed shape: {"logged_times": [{"logged_time": {"id", "date", "user_id",
        # "logged_hours": [...], "total_hours"}}], "pagination": {...}}
        items = data.get("logged_times")
        if not isinstance(items, list):
            raise BizneoReadError("Bizneo devolvió los fichajes con un formato inesperado")
        target = day.isoformat()
        for item in items:
            if not isinstance(item, dict):
                continue
            record = item.get("logged_time", item)
            if not isinstance(record, dict) or str(record.get("date") or "")[:10] != target:
                # Ignore other dates in case the API ever filters the period loosely.
                continue
            if record.get("logged_hours") or float(record.get("total_hours") or 0) > 0:
                return True
        return False

    async def _async_get_pages(
        self, path: str, params: list[tuple[str, str]], key: str
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            data = await self._async_get_json(
                path, [*params, ("page", str(page)), ("page_size", str(PAGE_SIZE))]
            )
            batch = data.get(key)
            if not isinstance(batch, list):
                raise BizneoReadError("Bizneo devolvió una respuesta con un formato inesperado")
            items.extend(item for item in batch if isinstance(item, dict))
            pagination = data.get("pagination") or {}
            try:
                total_pages = int(pagination.get("total_pages", page))
            except (TypeError, ValueError):
                total_pages = page
            if page >= total_pages or not batch or page >= MAX_PAGES:
                return items
            page += 1

    async def async_get_calendar_absences(self, url: str, tz: tzinfo) -> list[Absence]:
        """Return the absences published in a Bizneo iCal calendar link.

        The link itself is a credential: it never appears in messages.
        """
        status, body = await self._async_fetch(url, None, "text/calendar")
        if status in (401, 403, 404, 410):
            raise BizneoReadError(
                "El enlace del calendario de Bizneo ya no es válido; cópialo de nuevo desde "
                "«Mi calendario» en Bizneo"
            )
        if not 200 <= status < 300:
            raise BizneoReadError(f"El calendario de Bizneo respondió HTTP {status}")
        try:
            return parse_ical_absences(body.decode("utf-8", "replace"), tz)
        except CalendarFeedError as err:
            raise BizneoReadError(str(err)) from None

    async def _async_get_json(self, path: str, params: list[tuple[str, str]]) -> dict[str, Any]:
        """GET a JSON object from the API; every failure is a typed, repeatable read error.

        Messages never include the URL, because it carries the token.
        """
        status, body = await self._async_fetch(
            f"{self._domain}{path}", [*params, ("token", self._token)], "application/json"
        )
        if status in (401, 403):
            if "permission" in body.decode("utf-8", "replace").lower():
                raise BizneoPermissionError(path.rsplit("/", 1)[-1])
            raise BizneoAuthError("Bizneo rechazó las credenciales")
        if status == 404:
            raise BizneoConfigurationError("Bizneo no encuentra el usuario o la ruta")
        if not 200 <= status < 300:
            raise BizneoReadError(f"Bizneo respondió HTTP {status} a una consulta")
        try:
            data = json.loads(body)
        except ValueError:
            raise BizneoReadError("Bizneo devolvió una respuesta que no es JSON") from None
        if not isinstance(data, dict):
            raise BizneoReadError("Bizneo devolvió una respuesta con un formato inesperado")
        return data

    async def _async_fetch(
        self, url: str, params: list[tuple[str, str]] | None, accept: str
    ) -> tuple[int, bytes]:
        """GET with the read retry policy; return the final status and body.

        429/503 and failures to connect are retried; any other network failure is
        a ``BizneoReadError``. Messages never include the URL (token or secret link).
        """
        for attempt in range(self._retries + 1):
            try:
                async with self._session.get(
                    url, params=params, headers={"Accept": accept}, timeout=30
                ) as response:
                    status = response.status
                    body = await response.read()
                    if status in (429, 503) and attempt < self._retries:
                        retry_after = response.headers.get("Retry-After", "")
                        delay = (
                            min(int(retry_after), 60)
                            if retry_after.isdigit()
                            else 2 ** (attempt + 1)
                        )
                        await asyncio.sleep(delay)
                        continue
                    return status, body
            except TimeoutError:
                raise BizneoReadError("Bizneo no respondió a tiempo a una consulta") from None
            except ClientConnectorError:
                if attempt < self._retries:
                    await asyncio.sleep(2 ** (attempt + 1))
                    continue
                raise BizneoReadError("No se pudo conectar con Bizneo") from None
            except ClientError:
                raise BizneoReadError("La consulta a Bizneo falló") from None
        raise BizneoReadError("Bizneo sigue pidiendo esperar")
