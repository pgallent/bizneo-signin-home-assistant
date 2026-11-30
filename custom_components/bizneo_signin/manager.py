"""Location-driven state machine for Bizneo Signin."""

from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.components.zone import in_zone
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_LATITUDE, ATTR_LONGITUDE, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util

from .api import (
    BizneoApiClient,
    BizneoAuthError,
    BizneoConfigurationError,
    BizneoPermissionError,
    BizneoReadError,
)
from .const import (
    AUTO_SIGNIN_DELAY_MINUTES,
    CONF_ABSENCES_ICAL_URL,
    CONF_AUTO_SIGNIN,
    CONF_CHECK_ABSENCES,
    CONF_ENTRY_DWELL_MINUTES,
    CONF_ENTRY_WINDOW_END,
    CONF_ENTRY_WINDOW_START,
    CONF_EXIT_DWELL_MINUTES,
    CONF_NON_BLOCKING_KIND_IDS,
    CONF_TRACKED_ENTITY,
    CONF_WORK_ZONE,
    DEFAULT_OPTIONS,
    DOMAIN,
    EVENT_ERROR,
    EVENT_EXIT,
    EVENT_PAUSE,
    EVENT_SKIPPED,
    EVENT_STARTED,
    EVENT_SUBMITTED,
    SIGNAL_UPDATE,
    SKIP_REASON_ABSENCE,
    SKIP_REASON_EXISTING,
    PauseType,
    SigninState,
    SubmitResult,
)
from .models import Absence, WorkSession
from .schedule import (
    ScheduleError,
    blocking_absence,
    build_payload,
    complete_missing_pauses,
    create_pause,
    exit_window,
    generate_auto_session,
    in_time_window,
    is_working_day,
    parse_kind_ids,
    parse_time,
)
from .storage import SigninStorage

# States in which no workday is in progress, so a new one may start.
NEW_SESSION_STATES = (SigninState.IDLE, SigninState.SUBMITTED, SigninState.SKIPPED)


class SigninManager:
    """Coordinate geofencing, persisted timers, actions and submission."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: BizneoApiClient,
        storage: SigninStorage,
        *,
        rng: random.Random | random.SystemRandom | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.storage = storage
        self.rng = rng or random.SystemRandom()
        self._inside: bool | None = None
        self._timer_task: asyncio.Task[None] | None = None
        self._submit_lock = asyncio.Lock()
        self._unsub_state = None
        self._unsub_auto = None

    @property
    def session(self) -> WorkSession:
        """Return the active persisted session."""
        return self.storage.session

    @property
    def options(self) -> dict[str, Any]:
        """Return entry options, with defaults for keys added after the entry was created."""
        return {**DEFAULT_OPTIONS, **self.entry.options}

    async def async_start(self) -> None:
        """Load state, restore pending work and start location listeners."""
        await self.storage.async_load()
        tracker = self.hass.states.get(self.entry.data[CONF_TRACKED_ENTITY])
        self._inside = self._state_inside(tracker)
        self._unsub_state = async_track_state_change_event(
            self.hass,
            [self.entry.data[CONF_TRACKED_ENTITY], self.entry.data[CONF_WORK_ZONE]],
            self._async_state_changed,
        )

        if self.session.state is SigninState.SUBMITTING:
            self.session.state = SigninState.UNCERTAIN
            self.session.last_error = (
                "Home Assistant se reinició durante el envío; comprueba Bizneo"
            )
            await self.storage.async_save()
            self._notify(
                "envio_dudoso",
                "El reinicio ocurrió durante un envío. Comprueba Bizneo y usa "
                "resolver_envio_dudoso; no se reenviará automáticamente.",
            )
        elif self.session.state is SigninState.ENTRY_PENDING:
            if self._inside is True:
                self._restore_timer("entry")
            else:
                self.storage.session = WorkSession()
                await self.storage.async_save()
        elif self.session.state is SigninState.EXIT_PENDING:
            if self._inside is False:
                self._restore_timer("exit")
            else:
                self.session.state = SigninState.WORKING
                self.session.exit_pending_at = None
                await self.storage.async_save()
        elif self._inside and self.session.state in NEW_SESSION_STATES:
            self._notify(
                "inicio_manual",
                "Home Assistant ha arrancado con la persona dentro de la zona. "
                "No se ha inferido una entrada; usa iniciar_jornada_manual si corresponde.",
            )
        elif self._inside is False and self.session.state is SigninState.WORKING:
            self._notify(
                "salida_manual",
                "Home Assistant ha arrancado con una jornada activa y la persona fuera "
                "de la zona. No se ha inferido la salida; usa finalizar_jornada_manual.",
            )
        self._signal_update()
        self._schedule_auto_signin(catch_up=True)

    async def async_stop(self) -> None:
        """Unload listeners and timers."""
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None
        if self._unsub_auto:
            self._unsub_auto()
            self._unsub_auto = None
        self._cancel_timer()

    @callback
    def _async_state_changed(self, event: Event) -> None:
        """Handle tracker or zone changes using zone geometry."""
        tracker = self.hass.states.get(self.entry.data[CONF_TRACKED_ENTITY])
        current = self._state_inside(tracker)
        if current is None or current == self._inside:
            return
        previous = self._inside
        self._inside = current
        crossed_at = dt_util.as_local(event.time_fired)
        if current and previous is False:
            self.hass.async_create_task(self._async_entered(crossed_at))
        elif not current and previous is True:
            self.hass.async_create_task(self._async_exited(crossed_at))

    def _state_inside(self, tracker: State | None) -> bool | None:
        zone = self.hass.states.get(self.entry.data[CONF_WORK_ZONE])
        if tracker is None or zone is None:
            return None
        if zone.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        latitude = tracker.attributes.get(ATTR_LATITUDE)
        longitude = tracker.attributes.get(ATTR_LONGITUDE)
        if latitude is None or longitude is None:
            return None
        radius = float(tracker.attributes.get("gps_accuracy", 0) or 0)
        try:
            return in_zone(zone, float(latitude), float(longitude), radius)
        except (KeyError, TypeError, ValueError):
            return None

    async def _async_entered(self, crossed_at: datetime) -> None:
        if self.session.state is SigninState.EXIT_PENDING:
            self._cancel_timer()
            self.session.state = SigninState.WORKING
            self.session.exit_pending_at = None
            await self.storage.async_save()
            self._signal_update()
            return
        if self.session.state not in NEW_SESSION_STATES:
            return
        options = self.options
        try:
            if not is_working_day(crossed_at.date(), options):
                return
            day_key = crossed_at.date().isoformat()
            if day_key in self.storage.sent_dates or day_key in self.storage.skipped_dates:
                return
            if not in_time_window(
                crossed_at,
                options[CONF_ENTRY_WINDOW_START],
                options[CONF_ENTRY_WINDOW_END],
            ):
                self._notify(
                    "entrada_fuera_ventana",
                    "Se detectó una entrada fuera de la ventana configurada. "
                    "Usa iniciar_jornada_manual si corresponde.",
                )
                return
        except ScheduleError as err:
            await self._async_error(str(err))
            return
        self.storage.session = WorkSession(
            state=SigninState.ENTRY_PENDING,
            entry_pending_at=crossed_at,
        )
        await self.storage.async_save()
        self._schedule_timer(
            "entry", crossed_at + timedelta(minutes=int(options[CONF_ENTRY_DWELL_MINUTES]))
        )
        self._signal_update()

    async def _async_exited(self, crossed_at: datetime) -> None:
        if self.session.state is SigninState.ENTRY_PENDING:
            self._cancel_timer()
            self.storage.session = WorkSession()
            await self.storage.async_save()
            self._signal_update()
            return
        if self.session.state is not SigninState.WORKING or not self.session.entry_at:
            return
        if crossed_at.date() != self.session.entry_at.date():
            self._notify(
                "salida_fuera_fecha",
                "La salida detectada no pertenece a la fecha de la jornada activa. "
                "Revisa la sesión y usa una acción manual.",
            )
            return
        try:
            start, end = exit_window(self.options, self.session.entry_at.date())
            if not in_time_window(crossed_at, start, end):
                self._notify(
                    "salida_fuera_ventana",
                    "Se detectó una salida fuera de la ventana configurada. La jornada "
                    "sigue activa y requiere finalizar_jornada_manual.",
                )
                return
        except ScheduleError as err:
            await self._async_error(str(err))
            return
        self.session.state = SigninState.EXIT_PENDING
        self.session.exit_pending_at = crossed_at
        await self.storage.async_save()
        self._schedule_timer(
            "exit",
            crossed_at + timedelta(minutes=int(self.options[CONF_EXIT_DWELL_MINUTES])),
        )
        self._signal_update()

    def _restore_timer(self, kind: str) -> None:
        crossed_at = (
            self.session.entry_pending_at if kind == "entry" else self.session.exit_pending_at
        )
        if crossed_at is None:
            return
        minutes = int(
            self.options[CONF_ENTRY_DWELL_MINUTES if kind == "entry" else CONF_EXIT_DWELL_MINUTES]
        )
        self._schedule_timer(kind, crossed_at + timedelta(minutes=minutes))

    def _schedule_timer(self, kind: str, target: datetime) -> None:
        self._cancel_timer()
        self._timer_task = self.hass.async_create_task(
            self._async_timer(kind, target), f"{DOMAIN}_{self.entry.entry_id}_{kind}"
        )

    async def _async_timer(self, kind: str, target: datetime) -> None:
        try:
            await asyncio.sleep(max(0.0, (target - dt_util.now()).total_seconds()))
            if kind == "entry":
                if self.session.state is SigninState.ENTRY_PENDING and self._inside:
                    await self._async_confirm_entry()
            elif self.session.state is SigninState.EXIT_PENDING and self._inside is False:
                await self._async_confirm_exit()
        except asyncio.CancelledError:
            return
        finally:
            if self._timer_task is asyncio.current_task():
                self._timer_task = None

    async def _async_confirm_entry(self) -> None:
        crossed_at = self.session.entry_pending_at
        if crossed_at is None:
            return
        self.session.state = SigninState.WORKING
        self.session.entry_at = crossed_at
        self.session.work_date = crossed_at.date().isoformat()
        self.session.entry_pending_at = None
        await self.storage.async_save()
        self._dismiss("inicio_manual")
        self._fire(EVENT_STARTED, {"date": self.session.work_date, "entry": crossed_at.isoformat()})
        self._signal_update()

    async def _async_confirm_exit(self) -> None:
        crossed_at = self.session.exit_pending_at
        if crossed_at is None:
            return
        self.session.exit_at = crossed_at
        self.session.exit_pending_at = None
        try:
            previous_kinds = {pause.kind for pause in self.session.pauses}
            self.session.pauses = complete_missing_pauses(self.session, self.options, self.rng)
            self.session.payload = build_payload(self.session, self.options)
        except ScheduleError as err:
            await self._async_error(str(err))
            return
        self._fire_generated_pause_events(previous_kinds)
        self._fire(EVENT_EXIT, {"date": self.session.work_date, "exit": crossed_at.isoformat()})
        await self._async_submit()

    def _auto_signin_at(self, day: date) -> datetime:
        """Return when the automatic workday for ``day`` runs: after its exit window."""
        _, end = exit_window(self.options, day)
        closes = datetime.combine(day, parse_time(end), dt_util.get_default_time_zone())
        return closes + timedelta(
            minutes=int(self.options[CONF_EXIT_DWELL_MINUTES]) + AUTO_SIGNIN_DELAY_MINUTES
        )

    @callback
    def _schedule_auto_signin(self, *, catch_up: bool = False) -> None:
        """Schedule the next automatic run; on start, also catch up today's if it was missed."""
        if self._unsub_auto:
            self._unsub_auto()
            self._unsub_auto = None
        if not self.options.get(CONF_AUTO_SIGNIN):
            return
        now = dt_util.now()
        today = now.date()
        try:
            due_today = self._auto_signin_at(today)
            if catch_up and now >= due_today:
                self.hass.async_create_task(
                    self.async_run_auto_signin(today),
                    f"{DOMAIN}_{self.entry.entry_id}_auto_catch_up",
                )
            day = today if now < due_today else today + timedelta(days=1)
            target = self._auto_signin_at(day)
        except ScheduleError as err:
            self._notify("fichaje_automatico", f"No se pudo programar la jornada automática: {err}")
            return
        self._unsub_auto = async_track_point_in_time(self.hass, self._async_auto_signin_due, target)

    async def _async_auto_signin_due(self, _now: datetime) -> None:
        self._unsub_auto = None
        try:
            await self.async_run_auto_signin(dt_util.now().date())
        finally:
            self._schedule_auto_signin()

    def _auto_abort(self, manual: bool, message: str) -> None:
        """Explain why a manual run did nothing; scheduled runs stay silent."""
        if manual:
            raise ScheduleError(message)

    async def async_run_auto_signin(self, day: date, *, manual: bool = False) -> None:
        """Generate and submit a full workday for a working date that has none.

        Scheduled runs (``manual=False``) skip quietly when nothing is due and
        notify only real problems; a manual run reports every reason it stops.
        """
        options = self.options
        if not manual and not options.get(CONF_AUTO_SIGNIN):
            return
        key = day.isoformat()
        now = dt_util.now()
        if day > now.date():
            return self._auto_abort(manual, "La fecha no puede estar en el futuro")
        if day == now.date() and now < datetime.combine(
            day, parse_time(exit_window(options, day)[1]), dt_util.get_default_time_zone()
        ):
            return self._auto_abort(manual, "La ventana de salida de ese día aún no ha terminado")
        if key in self.storage.sent_dates:
            return self._auto_abort(manual, "La jornada de esa fecha ya figura como enviada")
        if key in self.storage.skipped_dates:
            return self._auto_abort(manual, "La fecha ya se cerró sin fichar")
        try:
            working = is_working_day(day, options)
        except ScheduleError as err:
            self._notify("fichaje_automatico", f"No se pudo generar la jornada automática: {err}")
            return self._auto_abort(manual, str(err))
        if not working:
            return self._auto_abort(manual, "La fecha no es laborable")
        if self.session.state not in NEW_SESSION_STATES:
            if self.session.state in (SigninState.FAILED, SigninState.UNCERTAIN):
                self._notify(
                    "fichaje_automatico",
                    f"No se generó la jornada automática del {key} porque hay otra jornada "
                    "pendiente de resolver. Resuélvela y usa generar_jornada_automatica.",
                )
            return self._auto_abort(manual, "Ya existe una jornada activa o pendiente")

        try:
            absence = await self._async_find_absence_or_warn(day)
            if absence is not None and absence.is_complete_day:
                await self._async_mark_skipped(day, SKIP_REASON_ABSENCE)
                return None
            if absence is not None:
                message = (
                    f"El {key} tiene una ausencia aprobada por horas; no se genera la jornada "
                    "automática. Usa las acciones manuales si corresponde."
                )
                self._notify("fichaje_automatico", message)
                return self._auto_abort(manual, message)
            if await self._async_has_logged_time_or_warn(day):
                await self._async_mark_skipped(day, SKIP_REASON_EXISTING)
                return None
        except BizneoReadError as err:
            message = (
                f"No se pudo consultar Bizneo para la jornada automática del {key} ({err}). "
                "No se ha fichado; usa generar_jornada_automatica para reintentarlo."
            )
            self._notify("fichaje_automatico", message)
            self._fire(EVENT_ERROR, {"date": key, "reason": "read_failed"})
            return self._auto_abort(manual, message)
        except BizneoAuthError:
            self._start_reauth()
            self._fire(EVENT_ERROR, {"date": key, "reason": "authentication"})
            return self._auto_abort(manual, "Bizneo rechazó el token")
        except BizneoConfigurationError:
            self._notify("configuracion", "Revisa el dominio de Bizneo y el ID de usuario.")
            return self._auto_abort(manual, "Bizneo no encuentra el usuario o la ruta")

        # The checks above awaited the network; a crossing or action may have won.
        if self.session.state not in NEW_SESSION_STATES or key in self.storage.sent_dates:
            return self._auto_abort(manual, "Ya existe una jornada activa o pendiente")
        try:
            session = generate_auto_session(day, options, self.rng, dt_util.get_default_time_zone())
            session.payload = build_payload(session, options)
        except ScheduleError as err:
            message = f"No se pudo generar la jornada automática del {key}: {err}"
            self._notify("fichaje_automatico", message)
            self._fire(EVENT_ERROR, {"date": key, "reason": str(err)})
            return self._auto_abort(manual, message)
        self.storage.session = session
        await self.storage.async_save()
        self._dismiss("inicio_manual")
        self._dismiss("fichaje_automatico")
        entry = session.entry_at.isoformat() if session.entry_at else None
        exit_ = session.exit_at.isoformat() if session.exit_at else None
        self._fire(EVENT_STARTED, {"date": key, "entry": entry, "automatic": True})
        self._fire_generated_pause_events(set())
        self._fire(EVENT_EXIT, {"date": key, "exit": exit_, "automatic": True})
        self._signal_update()
        await self._async_submit(absences_checked=True)
        return None

    async def async_register_pause(self, kind: PauseType, now: datetime | None = None) -> None:
        """Register a pause action at the real call time."""
        if self.session.state is not SigninState.WORKING:
            raise ScheduleError("No hay una jornada activa")
        moment = now or dt_util.now()
        pause = create_pause(self.session, kind, moment, self.options, self.rng)
        self.session.pauses.append(pause)
        self.session.pauses.sort(key=lambda item: item.start)
        await self.storage.async_save()
        self._fire(
            EVENT_PAUSE,
            {
                "date": self.session.work_date,
                "type": kind.value,
                "start": pause.start.isoformat(),
                "end": pause.end.isoformat(),
                "generated": False,
            },
        )
        self._signal_update()

    async def async_manual_start(self, moment: datetime | None = None) -> None:
        """Start a missed session explicitly."""
        if self.session.state not in NEW_SESSION_STATES:
            raise ScheduleError("Ya existe una jornada activa o pendiente")
        started = moment or dt_util.now()
        if started > dt_util.now() + timedelta(seconds=1):
            raise ScheduleError("La entrada no puede estar en el futuro")
        if started.date().isoformat() in self.storage.sent_dates:
            raise ScheduleError("La jornada de esa fecha ya figura como enviada")
        if not is_working_day(started.date(), self.options):
            raise ScheduleError("La fecha no es laborable")
        self.storage.session = WorkSession(
            state=SigninState.WORKING,
            work_date=started.date().isoformat(),
            entry_at=started,
        )
        await self.storage.async_save()
        self._dismiss("inicio_manual")
        self._dismiss("entrada_fuera_ventana")
        self._fire(
            EVENT_STARTED,
            {"date": self.session.work_date, "entry": started.isoformat(), "manual": True},
        )
        self._signal_update()

    async def async_manual_finish(self, moment: datetime | None = None) -> None:
        """Finish an active session explicitly and submit it."""
        if self.session.state not in (SigninState.WORKING, SigninState.EXIT_PENDING):
            raise ScheduleError("No hay una jornada activa")
        finished = moment or dt_util.now()
        if not self.session.entry_at or finished <= self.session.entry_at:
            raise ScheduleError("La salida debe ser posterior a la entrada")
        if finished.date() != self.session.entry_at.date():
            raise ScheduleError("La entrada y la salida deben pertenecer al mismo día")
        self._cancel_timer()
        previous_exit = self.session.exit_at
        previous_pending = self.session.exit_pending_at
        self.session.exit_at = finished
        self.session.exit_pending_at = None
        try:
            previous_kinds = {pause.kind for pause in self.session.pauses}
            pauses = complete_missing_pauses(self.session, self.options, self.rng)
            self.session.pauses = pauses
            self.session.payload = build_payload(self.session, self.options)
        except ScheduleError:
            self.session.exit_at = previous_exit
            self.session.exit_pending_at = previous_pending
            raise
        self._fire_generated_pause_events(previous_kinds)
        self._dismiss("salida_fuera_ventana")
        self._dismiss("salida_fuera_fecha")
        self._fire(
            EVENT_EXIT,
            {"date": self.session.work_date, "exit": finished.isoformat(), "manual": True},
        )
        await self._async_submit()

    async def _async_submit(
        self, *, explicit_retry: bool = False, absences_checked: bool = False
    ) -> None:
        async with self._submit_lock:
            eligible = {SigninState.WORKING, SigninState.EXIT_PENDING}
            if explicit_retry:
                eligible.add(SigninState.FAILED)
            if not self.session.payload or self.session.state not in eligible:
                return
            if not absences_checked and await self._async_absence_blocks_submit():
                return
            self.session.state = SigninState.SUBMITTING
            self.session.last_error = None
            await self.storage.async_save()
            self._signal_update()
            try:
                result = await self.client.async_submit(self.session.payload)
            except BizneoAuthError as err:
                await self._async_auth_failed(str(err))
                return
            except BizneoConfigurationError as err:
                await self._async_error(str(err))
                self._notify("configuracion", "Revisa el dominio de Bizneo y el ID de usuario.")
                return
            if result.result is SubmitResult.OK:
                await self._async_mark_submitted()
            elif result.result is SubmitResult.UNCERTAIN:
                self.session.state = SigninState.UNCERTAIN
                self.session.last_error = result.message
                await self.storage.async_save()
                self._notify(
                    "envio_dudoso",
                    "No se sabe si Bizneo creó la jornada. Compruébalo y usa "
                    "resolver_envio_dudoso; no se reenviará automáticamente.",
                )
                self._fire(EVENT_ERROR, {"date": self.session.work_date, "reason": "uncertain"})
                self._signal_update()
            elif result.status == 409 and self.session.automatic and self.session.work_date:
                # Bizneo rejects hours overlapping time already logged: the day is covered.
                await self._async_mark_skipped(
                    date.fromisoformat(self.session.work_date), SKIP_REASON_EXISTING
                )
            else:
                await self._async_error(result.message)

    async def _async_auth_failed(self, message: str) -> None:
        self.session.state = SigninState.FAILED
        self.session.last_error = message
        await self.storage.async_save()
        self._start_reauth()
        self._fire(EVENT_ERROR, {"date": self.session.work_date, "reason": "authentication"})
        self._signal_update()

    def _start_reauth(self) -> None:
        self.entry.async_start_reauth(self.hass)
        self._notify("reautenticacion", "Bizneo rechazó el token. Reautentica la integración.")

    async def _async_find_absence(self, day: date) -> Absence | None:
        """Return the approved absence covering ``day``, if any."""
        if not self.options.get(CONF_CHECK_ABSENCES):
            return None
        calendar_url = self.options.get(CONF_ABSENCES_ICAL_URL)
        if calendar_url:
            # The user's own calendar link replaces the API, which many tokens may not read.
            absences = await self.client.async_get_calendar_absences(
                calendar_url, dt_util.get_default_time_zone()
            )
        else:
            absences = await self.client.async_get_approved_absences(day)
        ignored = parse_kind_ids(self.options.get(CONF_NON_BLOCKING_KIND_IDS))
        return blocking_absence(absences, day, ignored)

    async def _async_find_absence_or_warn(self, day: date) -> Absence | None:
        """Like ``_async_find_absence``, but a token without read permission only warns.

        Lacking permission is a lasting setup choice, not an outage: failing closed
        would stop every sign-in for good, so the day goes ahead and the user is told
        to record vacations as non-working dates instead.
        """
        try:
            return await self._async_find_absence(day)
        except BizneoPermissionError as err:
            self._notify(
                "permiso_ausencias",
                f"{err}, así que no puede comprobar tus vacaciones y ausencias antes de "
                "fichar. Pega en las opciones el «Enlace del calendario de ausencias de "
                "Bizneo (iCal)» de «Mi calendario», o pide a quien administre la API permiso "
                "de lectura sobre absences. También puedes desactivar «Omitir días con "
                "ausencias aprobadas» para quitar este aviso.",
            )
            return None

    async def _async_has_logged_time_or_warn(self, day: date) -> bool:
        """Check for time already in Bizneo; without read permission, assume none.

        That is still safe: Bizneo answers 409 to hours overlapping logged time,
        and an automatic workday that gets a 409 is closed as already logged.
        """
        try:
            return await self.client.async_has_logged_time(day)
        except BizneoPermissionError as err:
            self._notify(
                "permiso_fichajes",
                f"{err}, así que no puede comprobar antes de la jornada automática si ya "
                "fichaste ese día. Si ya hay horas, Bizneo rechazará el envío y el día se "
                "cerrará sin duplicar nada.",
            )
            return False

    async def _async_absence_blocks_submit(self) -> bool:
        """Check Bizneo before sending; never submit when the check cannot be made."""
        if self.session.work_date is None:
            return False
        day = date.fromisoformat(self.session.work_date)
        try:
            absence = await self._async_find_absence_or_warn(day)
        except BizneoReadError as err:
            await self._async_error(f"No se pudo comprobar las ausencias en Bizneo: {err}")
            self._notify(
                "comprobacion_ausencias",
                "No se pudo comprobar en Bizneo si el día tiene una ausencia aprobada, así "
                "que la jornada no se ha enviado. Usa reintentar_envio cuando Bizneo responda.",
            )
            return True
        except BizneoAuthError as err:
            await self._async_auth_failed(str(err))
            return True
        except BizneoConfigurationError as err:
            await self._async_error(str(err))
            self._notify("configuracion", "Revisa el dominio de Bizneo y el ID de usuario.")
            return True
        if absence is not None and absence.is_complete_day:
            await self._async_mark_skipped(day, SKIP_REASON_ABSENCE)
            return True
        return False

    async def _async_mark_skipped(self, day: date, reason: str) -> None:
        """Close a date without submitting it to Bizneo."""
        key = day.isoformat()
        self.storage.skipped_dates[key] = {"reason": reason, "at": dt_util.now().isoformat()}
        if self.session.work_date != key:
            self.storage.session = WorkSession(work_date=key)
        self.session.state = SigninState.SKIPPED
        self.session.payload = None
        self.session.last_error = None
        await self.storage.async_save()
        if reason == SKIP_REASON_ABSENCE:
            message = (
                f"El {key} tiene una ausencia aprobada en Bizneo (vacaciones, baja…), "
                "así que no se ha fichado."
            )
        else:
            message = f"Bizneo ya tiene fichajes el {key}; no se genera la jornada automática."
        self._notify("jornada_omitida", message)
        self._dismiss("comprobacion_ausencias")
        self._dismiss("fichaje_automatico")
        self._fire(EVENT_SKIPPED, {"date": key, "reason": reason})
        self._signal_update()

    async def _async_mark_submitted(self) -> None:
        work_date = self.session.work_date
        if work_date is None:
            return
        summary = {
            "date": work_date,
            "entry": self.session.entry_at.isoformat() if self.session.entry_at else None,
            "exit": self.session.exit_at.isoformat() if self.session.exit_at else None,
            "pauses": [pause.to_dict() for pause in self.session.pauses],
            "automatic": self.session.automatic,
            "submitted_at": dt_util.now().isoformat(),
        }
        self.storage.sent_dates[work_date] = {"submitted_at": summary["submitted_at"]}
        self.storage.last_workday = summary
        self.session.state = SigninState.SUBMITTED
        self.session.last_error = None
        self.session.payload = None
        await self.storage.async_save()
        self._dismiss("envio_dudoso")
        self._dismiss("comprobacion_ausencias")
        self._dismiss("fichaje_automatico")
        self._fire(EVENT_SUBMITTED, {"date": work_date})
        self._signal_update()

    async def async_retry(self) -> None:
        """Retry only a definitely failed submission."""
        if self.session.state is not SigninState.FAILED or not self.session.payload:
            raise ScheduleError("No hay un envío fallido que se pueda reintentar")
        await self._async_submit(explicit_retry=True)

    async def async_resolve_uncertain(self, created: bool) -> None:
        """Resolve an uncertain result after the user checks Bizneo."""
        if self.session.state is not SigninState.UNCERTAIN:
            raise ScheduleError("No hay un envío dudoso pendiente")
        if created:
            await self._async_mark_submitted()
            return
        self.session.state = SigninState.FAILED
        self.session.last_error = "El usuario confirmó que Bizneo no creó la jornada"
        await self.storage.async_save()
        self._dismiss("envio_dudoso")
        self._signal_update()

    async def async_discard(self) -> None:
        """Discard the current local session without touching Bizneo."""
        self._cancel_timer()
        self.storage.session = WorkSession()
        await self.storage.async_save()
        for suffix in (
            "inicio_manual",
            "salida_manual",
            "salida_fuera_ventana",
            "salida_fuera_fecha",
            "envio_dudoso",
            "comprobacion_ausencias",
            "fichaje_automatico",
        ):
            self._dismiss(suffix)
        self._signal_update()

    async def _async_error(self, message: str) -> None:
        self.session.state = SigninState.FAILED
        self.session.last_error = message
        await self.storage.async_save()
        self._fire(EVENT_ERROR, {"date": self.session.work_date, "reason": message})
        self._signal_update()

    def _fire(self, event_type: str, data: dict[str, Any]) -> None:
        self.hass.bus.async_fire(event_type, {"entry_id": self.entry.entry_id, **data})

    def _fire_generated_pause_events(self, previous_kinds: set[PauseType]) -> None:
        for pause in self.session.pauses:
            if not pause.generated or pause.kind in previous_kinds:
                continue
            self._fire(
                EVENT_PAUSE,
                {
                    "date": self.session.work_date,
                    "type": pause.kind.value,
                    "start": pause.start.isoformat(),
                    "end": pause.end.isoformat(),
                    "generated": True,
                    "automatic": self.session.automatic,
                },
            )

    def _signal_update(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE, self.entry.entry_id)

    def _notification_id(self, suffix: str) -> str:
        return f"{DOMAIN}_{self.entry.entry_id}_{suffix}"

    def _notify(self, suffix: str, message: str) -> None:
        persistent_notification.async_create(
            self.hass,
            message,
            title="Bizneo Signin",
            notification_id=self._notification_id(suffix),
        )

    def _dismiss(self, suffix: str) -> None:
        persistent_notification.async_dismiss(self.hass, self._notification_id(suffix))

    def _cancel_timer(self) -> None:
        if self._timer_task and not self._timer_task.done():
            self._timer_task.cancel()
        self._timer_task = None
