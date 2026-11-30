"""Deterministic scheduling and Bizneo payload construction."""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

import holidays

from .const import (
    COMMUNITY_CODES,
    COMMUNITY_NONE,
    CONF_AUTO_EXIT_MARGIN_MINUTES,
    CONF_AUTO_MIN_WORK_HOURS,
    CONF_AUTO_MIN_WORK_HOURS_FRIDAY,
    CONF_COMMUNITY,
    CONF_FRIDAY_EXIT_WINDOW_END,
    CONF_FRIDAY_EXIT_WINDOW_START,
    CONF_LONG_PAUSE_WINDOW_END,
    CONF_LONG_PAUSE_WINDOW_START,
    CONF_LONG_REST_ID,
    CONF_NON_WORKING_DATES,
    CONF_PAUSES_AS_REST,
    CONF_RANDOM_STEP_MINUTES,
    CONF_RANDOMIZE_PAUSE_DURATIONS,
    CONF_SHORT_PAUSE_WINDOW_END,
    CONF_SHORT_PAUSE_WINDOW_START,
    CONF_SHORT_REST_ID,
    PauseType,
    SigninState,
)
from .models import Absence, Pause, WorkSession


class ScheduleError(ValueError):
    """Invalid schedule or action."""


def parse_time(value: str) -> time:
    """Parse strict HH:MM values."""
    try:
        parsed = time.fromisoformat(value)
    except (TypeError, ValueError) as err:
        raise ScheduleError(f"Hora no válida: {value!r}") from err
    if parsed.second or parsed.microsecond:
        raise ScheduleError(f"La hora debe usar HH:MM: {value!r}")
    return parsed


def in_time_window(moment: datetime, start: str, end: str) -> bool:
    """Return whether a local datetime is inside an inclusive same-day window."""
    start_time, end_time = parse_time(start), parse_time(end)
    if end_time < start_time:
        raise ScheduleError("La ventana horaria está al revés")
    return start_time <= moment.timetz().replace(tzinfo=None) <= end_time


def exit_window(options: Mapping[str, Any], work_date: date) -> tuple[str, str]:
    """Return the regular or Friday exit window."""
    if work_date.weekday() == 4:
        return (
            str(options[CONF_FRIDAY_EXIT_WINDOW_START]),
            str(options[CONF_FRIDAY_EXIT_WINDOW_END]),
        )
    return str(options["exit_window_start"]), str(options["exit_window_end"])


def parse_non_working_dates(value: str | list[str]) -> set[date]:
    """Parse comma/newline-separated dates and inclusive ranges."""
    items = value if isinstance(value, list) else value.replace("\n", ",").split(",")
    result: set[date] = set()
    for raw in items:
        item = str(raw).strip()
        if not item:
            continue
        try:
            if ".." not in item:
                result.add(date.fromisoformat(item))
                continue
            start, end = (date.fromisoformat(part.strip()) for part in item.split("..", 1))
        except ValueError as err:
            raise ScheduleError(f"Fecha no válida: {item!r}") from err
        if end < start:
            raise ScheduleError(f"Rango de fechas al revés: {item}")
        if (end - start).days > 366:
            raise ScheduleError("Un rango no laborable no puede superar un año")
        result.update(start + timedelta(days=offset) for offset in range((end - start).days + 1))
    return result


def is_working_day(day: date, options: Mapping[str, Any], holidays_module=None) -> bool:
    """Return whether a date is eligible for automatic tracking."""
    if day.weekday() >= 5:
        return False
    if day in parse_non_working_dates(options.get(CONF_NON_WORKING_DATES, "")):
        return False
    # National holidays always apply; the community only adds its regional ones.
    # An empty value is accepted for entries created before COMMUNITY_NONE existed.
    community = str(options.get(CONF_COMMUNITY) or "").strip().upper()
    kwargs: dict[str, Any] = {"years": [day.year]}
    if community and community != COMMUNITY_NONE.upper():
        if community not in COMMUNITY_CODES:
            raise ScheduleError(f"Código de comunidad autónoma no válido: {community}")
        kwargs["subdiv"] = community
    if holidays_module is None:
        holidays_module = holidays
    return day not in holidays_module.Spain(**kwargs)


def choose_duration(
    kind: PauseType,
    options: Mapping[str, Any],
    rng: random.Random | random.SystemRandom,
) -> int:
    """Choose a fixed or stepped random pause duration."""
    prefix = "short" if kind is PauseType.SHORT else "long"
    low = int(options[f"{prefix}_pause_min_minutes"])
    high = int(options[f"{prefix}_pause_max_minutes"])
    if low <= 0 or high < low:
        raise ScheduleError("El rango de duración de pausa no es válido")
    if not options.get(CONF_RANDOMIZE_PAUSE_DURATIONS) or low == high:
        return low
    step = int(options.get(CONF_RANDOM_STEP_MINUTES, 1))
    if step <= 0:
        raise ScheduleError("El paso aleatorio debe ser mayor que cero")
    values = list(range(low, high + 1, step))
    if values[-1] != high:
        values.append(high)
    return rng.choice(values)


def pause_window(kind: PauseType, options: Mapping[str, Any]) -> tuple[str, str]:
    """Return a pause window."""
    if kind is PauseType.SHORT:
        return (
            str(options[CONF_SHORT_PAUSE_WINDOW_START]),
            str(options[CONF_SHORT_PAUSE_WINDOW_END]),
        )
    return (
        str(options[CONF_LONG_PAUSE_WINDOW_START]),
        str(options[CONF_LONG_PAUSE_WINDOW_END]),
    )


def create_pause(
    session: WorkSession,
    kind: PauseType,
    start: datetime,
    options: Mapping[str, Any],
    rng: random.Random | random.SystemRandom,
    *,
    generated: bool = False,
) -> Pause:
    """Validate and create a pause using the real supplied start time."""
    if session.entry_at is None:
        raise ScheduleError("No hay una jornada activa")
    if start.date() != session.entry_at.date():
        raise ScheduleError("La pausa debe pertenecer a la fecha de la jornada")
    if any(item.kind is kind for item in session.pauses):
        raise ScheduleError(f"La pausa {kind.value} ya está registrada")
    if kind is PauseType.SHORT and session.entry_at.weekday() == 4:
        raise ScheduleError("Los viernes no requieren pausa corta")
    start_window, end_window = pause_window(kind, options)
    if not in_time_window(start, start_window, end_window):
        raise ScheduleError(f"La pausa {kind.value} está fuera de su ventana")
    duration = choose_duration(kind, options, rng)
    pause = Pause(kind, start, start + timedelta(minutes=duration), generated)
    if pause.start <= session.entry_at:
        raise ScheduleError("La pausa debe ser posterior a la entrada")
    if session.exit_at and pause.end >= session.exit_at:
        raise ScheduleError("La pausa debe terminar antes de la salida")
    if any(pause.start < other.end and other.start < pause.end for other in session.pauses):
        raise ScheduleError("La pausa se solapa con otra pausa")
    return pause


def required_pause_kinds(day: date) -> list[PauseType]:
    """Return the pauses a workday needs: Fridays only the long one."""
    return [PauseType.LONG] if day.weekday() == 4 else [PauseType.SHORT, PauseType.LONG]


def complete_missing_pauses(
    session: WorkSession,
    options: Mapping[str, Any],
    rng: random.Random | random.SystemRandom,
    durations: Mapping[PauseType, int] | None = None,
) -> list[Pause]:
    """Generate any required pauses that were not registered.

    ``durations`` fixes the length of some pauses; the rest are drawn as usual.
    """
    if session.entry_at is None or session.exit_at is None:
        raise ScheduleError("La jornada necesita entrada y salida")
    pauses = list(session.pauses)
    for kind in required_pause_kinds(session.entry_at.date()):
        if any(pause.kind is kind for pause in pauses):
            continue
        start_text, end_text = pause_window(kind, options)
        day = session.entry_at.date()
        window_start = datetime.combine(day, parse_time(start_text), session.entry_at.tzinfo)
        window_end = datetime.combine(day, parse_time(end_text), session.entry_at.tzinfo)
        if durations and kind in durations:
            duration = durations[kind]
        else:
            duration = choose_duration(kind, options, rng)
        step = max(1, int(options.get(CONF_RANDOM_STEP_MINUTES, 1)))
        candidates: list[datetime] = []
        candidate = window_start
        while candidate <= window_end:
            end = candidate + timedelta(minutes=duration)
            if (
                session.entry_at < candidate
                and end < session.exit_at
                and not any(candidate < pause.end and pause.start < end for pause in pauses)
            ):
                candidates.append(candidate)
            candidate += timedelta(minutes=step)
        if not candidates:
            raise ScheduleError(f"No cabe una pausa {kind.value} válida en la jornada")
        start = rng.choice(candidates)
        pauses.append(Pause(kind, start, start + timedelta(minutes=duration), True))
    return sorted(pauses, key=lambda pause: pause.start)


def build_payload(session: WorkSession, options: Mapping[str, Any]) -> dict[str, Any]:
    """Build the single complete Bizneo logged-time payload."""
    if session.entry_at is None or session.exit_at is None or session.work_date is None:
        raise ScheduleError("La jornada está incompleta")
    if session.entry_at.date() != session.exit_at.date():
        raise ScheduleError("La entrada y la salida deben pertenecer al mismo día")
    pauses = sorted(session.pauses, key=lambda pause: pause.start)
    cursor = session.entry_at
    hours: list[dict[str, Any]] = []
    for pause in pauses:
        if pause.start <= cursor or pause.end >= session.exit_at:
            raise ScheduleError("Las pausas no caben dentro de la jornada")
        hours.append({"start_at": _api_time(cursor), "end_at": _api_time(pause.start)})
        if options.get(CONF_PAUSES_AS_REST):
            rest_id = int(
                options[CONF_SHORT_REST_ID]
                if pause.kind is PauseType.SHORT
                else options[CONF_LONG_REST_ID]
            )
            if rest_id <= 0:
                raise ScheduleError(f"Falta el ID de descanso para la pausa {pause.kind.value}")
            hours.append(
                {
                    "start_at": _api_time(pause.start),
                    "end_at": _api_time(pause.end),
                    "rest": rest_id,
                }
            )
        cursor = pause.end
    hours.append({"start_at": _api_time(cursor), "end_at": _api_time(session.exit_at)})
    return {"logged_time": {"date": session.work_date, "logged_hours": hours}}


def _step_minutes(options: Mapping[str, Any]) -> int:
    return max(1, int(options.get(CONF_RANDOM_STEP_MINUTES, 1)))


def _at(day: date, value: str, tz: tzinfo | None) -> datetime:
    return datetime.combine(day, parse_time(value), tz)


def _min_work_minutes(day: date, options: Mapping[str, Any]) -> int:
    key = CONF_AUTO_MIN_WORK_HOURS_FRIDAY if day.weekday() == 4 else CONF_AUTO_MIN_WORK_HOURS
    hours = float(options[key])
    if hours < 0:
        raise ScheduleError("Las horas mínimas no pueden ser negativas")
    return round(hours * 60)


def _max_pause_minutes(kind: PauseType, options: Mapping[str, Any]) -> int:
    prefix = "short" if kind is PauseType.SHORT else "long"
    low = int(options[f"{prefix}_pause_min_minutes"])
    if not options.get(CONF_RANDOMIZE_PAUSE_DURATIONS):
        return low
    return max(low, int(options[f"{prefix}_pause_max_minutes"]))


def auto_entry_candidates(
    day: date, options: Mapping[str, Any], tz: tzinfo | None = None
) -> list[datetime]:
    """Return entry times that leave room for the minimum work time and every pause.

    The longest possible pauses are assumed, so any candidate still reaches the
    minimum before the exit window closes whatever durations are drawn later.
    """
    kinds = required_pause_kinds(day)
    reserved = _min_work_minutes(day, options) + sum(
        _max_pause_minutes(kind, options) for kind in kinds
    )
    exit_end = _at(day, exit_window(options, day)[1], tz)
    pause_ends = [_at(day, pause_window(kind, options)[1], tz) for kind in kinds]
    step = timedelta(minutes=_step_minutes(options))
    candidate = _at(day, str(options["entry_window_start"]), tz)
    window_end = _at(day, str(options["entry_window_end"]), tz)
    result: list[datetime] = []
    while candidate <= window_end:
        if candidate + timedelta(minutes=reserved) <= exit_end and all(
            candidate < end for end in pause_ends
        ):
            result.append(candidate)
        candidate += step
    return result


def generate_auto_session(
    day: date,
    options: Mapping[str, Any],
    rng: random.Random | random.SystemRandom,
    tz: tzinfo | None = None,
) -> WorkSession:
    """Generate a full workday inside the configured windows.

    The effective work time (exit minus entry minus pauses) reaches the minimum
    for the weekday, and the exit lands at most the configured margin later
    (or later only when the exit window opens after that). Pause lengths and the
    earliest exit are fixed first, and the pauses are placed to end before it, so
    a late pause can never push the exit past the margin.
    """
    candidates = auto_entry_candidates(day, options, tz)
    exit_start_text, exit_end_text = exit_window(options, day)
    exit_start, exit_end = _at(day, exit_start_text, tz), _at(day, exit_end_text, tz)
    min_work = timedelta(minutes=_min_work_minutes(day, options))
    margin = timedelta(minutes=max(0, int(options.get(CONF_AUTO_EXIT_MARGIN_MINUTES, 0))))
    step = timedelta(minutes=_step_minutes(options))
    while candidates:
        entry = rng.choice(candidates)
        durations = {
            kind: choose_duration(kind, options, rng) for kind in required_pause_kinds(day)
        }
        paused = timedelta(minutes=sum(durations.values()))
        earliest = max(exit_start, entry + min_work + paused)
        if earliest > exit_end:
            candidates.remove(entry)
            continue
        draft = WorkSession(work_date=day.isoformat(), entry_at=entry, exit_at=earliest)
        try:
            pauses = complete_missing_pauses(draft, options, rng, durations)
        except ScheduleError:
            # The pause windows leave no room between this entry and its exit.
            candidates.remove(entry)
            continue
        latest = min(exit_end, earliest + margin)
        exits: list[datetime] = []
        moment = earliest
        while moment <= latest:
            exits.append(moment)
            moment += step
        return WorkSession(
            state=SigninState.WORKING,
            work_date=day.isoformat(),
            entry_at=entry,
            exit_at=rng.choice(exits),
            pauses=pauses,
            automatic=True,
        )
    raise ScheduleError(
        "Las ventanas configuradas no permiten generar una jornada automática con las horas mínimas"
    )


def parse_kind_ids(value: str | None) -> set[int]:
    """Parse comma/newline-separated Bizneo absence kind IDs."""
    result: set[int] = set()
    for raw in str(value or "").replace("\n", ",").split(","):
        item = raw.strip()
        if not item:
            continue
        try:
            kind_id = int(item)
        except ValueError as err:
            raise ScheduleError(f"ID de tipo de ausencia no válido: {item!r}") from err
        if kind_id <= 0:
            raise ScheduleError(f"ID de tipo de ausencia no válido: {item!r}")
        result.add(kind_id)
    return result


def blocking_absence(
    absences: Iterable[Absence], day: date, ignored_kind_ids: set[int] | None = None
) -> Absence | None:
    """Return the approved absence covering ``day``, if any.

    Every absence kind blocks except ``ignored_kind_ids`` (kinds where people
    still work, such as telework). A complete-day absence is preferred over an
    hourly one so callers can tell "the whole day is off" from "part of it is".
    """
    ignored = ignored_kind_ids or set()
    matches = [
        absence
        for absence in absences
        if absence.state == "approved" and absence.kind_id not in ignored and absence.covers(day)
    ]
    for absence in matches:
        if absence.is_complete_day:
            return absence
    return matches[0] if matches else None


def _api_time(value: datetime) -> str:
    return value.strftime("%H:%M:%S")
