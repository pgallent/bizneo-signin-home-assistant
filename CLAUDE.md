# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A HACS custom integration for Home Assistant (≥ 2026.1, Python 3.13): `custom_components/bizneo_signin`. It works out when someone enters and leaves work from the geometry of a HA `zone` plus a `person`/`device_tracker`, keeps the workday locally, and sends **one** complete `POST` to Bizneo's `logged-times` API when they leave. On working days with no workday it generates and sends a full automatic one after the exit window closes. Before any submission it reads the user's approved absences from the same API (`https://<tenant>.bizneohr.com/api/v1`, documented at https://connect.bizneo.com/hcm/v1/). User-facing text (README, notifications, service names, error messages) is in Spanish. The `README.md` is the functional spec; read it before changing behaviour.

## Commands

```bash
python3 -m pip install -r requirements_test.txt
python3 -m pytest                                   # all tests
python3 -m pytest tests/test_schedule.py -k friday  # one file / one test
python3 -m compileall -q custom_components          # CI also runs this
ruff check . && ruff format .                       # config in pyproject.toml (line 100, py313)
```

CI ([.github/workflows/validate.yml](.github/workflows/validate.yml)) runs the HACS action, hassfest, pytest and compileall. HACS and hassfest only run there, not locally.

## Testing constraint: Home Assistant is not installed

`requirements_test.txt` does **not** include `homeassistant`. The tests only cover modules that don't import HA: `const`, `models`, `schedule` and `api` (`api` tests skip if `aiohttp` is missing). This works because of two rules:

- `__init__.py` only imports `.const` at module level. Every HA import, and every import of `manager`/`storage`/`api`, happens inside the `async_setup*` functions (HA types only under `TYPE_CHECKING`). Keep it that way, or `import custom_components.bizneo_signin.<anything>` will fail in tests.
- Pure logic belongs in `schedule.py` or `models.py` so it can be tested. `manager.py`, `storage.py`, `config_flow.py` and the entity platforms import HA and have no tests.

## Architecture

- **`manager.py` — `SigninManager`**, one per config entry, stored in `hass.data[DOMAIN][entry_id]`. It holds the state machine (`SigninState` in `const.py`): `idle → entry_pending → working → exit_pending → submitting → submitted`, plus `failed`/`uncertain`. It listens for state changes on the tracker and zone, works out whether the person is inside with `zone.in_zone()` using lat/lon and `gps_accuracy` (it never compares zone names), and confirms a crossing with an asyncio timer task after a dwell time, keeping the **original crossing time**. Pending timers are restored from storage on startup. Entities update through the dispatcher signal `SIGNAL_UPDATE`. The manager also fires `bizneo_signin_*` bus events and creates persistent notifications with IDs `bizneo_signin_<entry_id>_<suffix>`.
- **`schedule.py`**: time windows, working-day checks (the `holidays` lib: national holidays always, plus the chosen autonomous community, plus `non_working_dates`), pause creation, `complete_missing_pauses` (fills missing pauses at random inside their windows when the day ends; Mon–Thu need short and long pauses, Friday only long), and `build_payload` (work segments between pauses, or explicit `rest` segments when `pauses_as_rest`). It also holds `generate_auto_session`: it fixes the pause durations and the earliest exit (`entry + minimum + pauses`) first, then places the pauses before that exit, so the margin always holds. It also holds `blocking_absence`. Invalid input raises `ScheduleError`, which the service handlers turn into `HomeAssistantError`. Randomness goes through an injected `rng` so tests can be deterministic.
- **`models.py`**: `WorkSession`/`Pause` dataclasses with `to_dict`/`from_dict` round-tripping, so state survives restarts.
- **`storage.py`**: a private, atomic HA `Store` per entry holding `session`, `sent_dates` (the local guard against duplicate sends), `skipped_dates` (dates closed without sending: absence or time already in Bizneo) and `last_workday`. Every state change is saved immediately. Changing the shape of this data means bumping `STORAGE_VERSION` and adding a migration.
- **`api.py`**: `BizneoApiClient.async_submit` returns `ApiResult(SubmitResult.OK|ERROR|UNCERTAIN)` and raises on 401/403 (auth, which triggers reauth) and 404 (configuration). Absences come from the user's Bizneo iCal link when the `absences_ical_url` option is set (`calendar_feed.py`, a small dependency-free parser; the link is a secret, redacted like the token), otherwise from the API. API reads (`absences?state=approved` over a ±90-day window filtered locally, and `users/{id}/logged-times`, whose items wrap a `logged_time` object) raise `BizneoReadError` on any other failure. Reads are always safe to repeat. Bizneo answers 403 both to an invalid token (`{"errors":{"message":"Forbidden"}}`, which becomes `BizneoAuthError`) and to a valid token lacking an endpoint permission (`{"message":"Token does not have permission for this endpoint"}`, which becomes `BizneoPermissionError`). Only the body tells them apart. Many tokens can only POST `logged-times`; `absence-kinds` is deliberately not used.
- **Automatic workday** (`SigninManager.async_run_auto_signin`): a daily `async_track_point_in_time` fires at the end of the exit window + exit dwell + `AUTO_SIGNIN_DELAY_MINUTES`. On startup it also catches up today's run. The `generar_jornada_automatica` service runs it for any past date. Scheduled runs skip quietly when nothing is due. Manual runs raise `ScheduleError` with the reason.
- **`config_flow.py`**: the account step, then the tracking step, plus an options flow. Credentials go in `entry.data`; schedule settings go in `entry.options` (defaults in `DEFAULT_OPTIONS`). Any change to the options reloads the entry.
- **Services** are registered once in `async_setup` (`__init__.py`). They need `config_entry_id` when more than one entry is loaded. Their names are Spanish (`registrar_pausa`, `iniciar_jornada_manual`, …) and must match `services.yaml`.

## Invariants not to break

- **No duplicate sends.** Only HTTP 429, HTTP 503 and `ClientConnectorError` (connection never established) are retried automatically. A timeout, a connection dropped mid-response, any other 5xx, or a restart while in `SUBMITTING` must end in `UNCERTAIN`, which only the user can resolve with `resolver_envio_dudoso`. `reintentar_envio` only works from `FAILED`.
- Every submission goes through `_async_absence_blocks_submit` (except the automatic run, which checks just before and passes `absences_checked=True`). An approved full-day absence of any kind not listed in `non_blocking_absence_kind_ids` closes the day as `SKIPPED`. If Bizneo fails to answer, the session goes to `FAILED` and nothing is sent: fail closed. The one exception is `BizneoPermissionError`, a lasting setup choice: it only warns (the `*_or_warn` helpers) and signing continues, or the integration would never sign again. An automatic workday answered with 409 (overlap with logged time) is closed as `SKIPPED`; a geofence one stays `FAILED`. The automatic run never overwrites a session that is not in `NEW_SESSION_STATES` (`idle`, `submitted`, `skipped`).
- New option keys must also go in `DEFAULT_OPTIONS`. `SigninManager.options` merges the defaults under `entry.options`, so older entries pick up new keys.
- The integration never infers an entry or exit at startup. It creates a notification and leaves it to the user to act manually. An exit outside the exit window leaves the session active.
- The token and user ID must never appear in states, attributes, events, diagnostics (`async_redact_data`) or logs.
- Config-flow schemas must use only validators HA can serialize (`cv.string`, selectors). Custom validator functions cause a 500 error in the frontend, so validate inside the step instead. Selects use `SelectSelector` with `translation_key`, never `vol.In` with an empty-string option.
- Translations: a change to `strings.json` must also be made in `translations/es.json` and `translations/en.json`.
- Releases use SemVer tags `vX.Y.Z`, and `manifest.json` `version` must match without the `v`. `manifest.json` requires `holidays>=` the version Home Assistant ships (hassfest rejects an exact pin of a core dependency); `requirements_test.txt` pins that same version exactly.

## Git

Git hooks live in `.githooks` (`git config core.hooksPath ./.githooks`). `commit-msg` requires Conventional Commits (`type(scope): description`) and rejects descriptions that name where the change came from rather than what changed (e.g. "address review comments", "PR #12"). `pre-commit` blocks commits to `next`/`master`.
