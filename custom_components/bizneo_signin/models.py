"""Serializable data models for Bizneo Signin."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .const import PauseType, SigninState


@dataclass(slots=True)
class Pause:
    """A workday pause."""

    kind: PauseType
    start: datetime
    end: datetime
    generated: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize the pause."""
        return {
            "kind": self.kind.value,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "generated": self.generated,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Pause:
        """Deserialize a pause."""
        return cls(
            kind=PauseType(value["kind"]),
            start=datetime.fromisoformat(value["start"]),
            end=datetime.fromisoformat(value["end"]),
            generated=bool(value.get("generated", False)),
        )


@dataclass(slots=True)
class WorkSession:
    """Persisted session and pending crossings."""

    state: SigninState = SigninState.IDLE
    work_date: str | None = None
    entry_at: datetime | None = None
    entry_pending_at: datetime | None = None
    exit_at: datetime | None = None
    exit_pending_at: datetime | None = None
    pauses: list[Pause] = field(default_factory=list)
    payload: dict[str, Any] | None = None
    last_error: str | None = None
    automatic: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize the session."""
        return {
            "state": self.state.value,
            "work_date": self.work_date,
            "entry_at": self.entry_at.isoformat() if self.entry_at else None,
            "entry_pending_at": (
                self.entry_pending_at.isoformat() if self.entry_pending_at else None
            ),
            "exit_at": self.exit_at.isoformat() if self.exit_at else None,
            "exit_pending_at": (self.exit_pending_at.isoformat() if self.exit_pending_at else None),
            "pauses": [pause.to_dict() for pause in self.pauses],
            "payload": self.payload,
            "last_error": self.last_error,
            "automatic": self.automatic,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any] | None) -> WorkSession:
        """Deserialize a session, returning idle for empty storage."""
        if not value:
            return cls()
        return cls(
            state=SigninState(value.get("state", SigninState.IDLE)),
            work_date=value.get("work_date"),
            entry_at=_parse_datetime(value.get("entry_at")),
            entry_pending_at=_parse_datetime(value.get("entry_pending_at")),
            exit_at=_parse_datetime(value.get("exit_at")),
            exit_pending_at=_parse_datetime(value.get("exit_pending_at")),
            pauses=[Pause.from_dict(item) for item in value.get("pauses", [])],
            payload=value.get("payload"),
            last_error=value.get("last_error"),
            automatic=bool(value.get("automatic", False)),
        )


@dataclass(slots=True, frozen=True)
class Absence:
    """An absence as returned by Bizneo, reduced to the fields the integration uses."""

    kind_id: int
    start: date
    end: date | None
    open: bool
    request_type: str
    state: str

    @property
    def is_complete_day(self) -> bool:
        """Return whether the absence covers whole days rather than some hours."""
        return self.request_type != "by_hours"

    def covers(self, day: date) -> bool:
        """Return whether the absence includes the given date."""
        if day < self.start:
            return False
        return self.open or self.end is None or day <= self.end

    @classmethod
    def from_api(cls, value: dict[str, Any]) -> Absence:
        """Build an absence from a Bizneo ``absences[]`` item."""
        start = date.fromisoformat(str(value["start_at"])[:10])
        raw_end = value.get("end_at")
        return cls(
            kind_id=int(value["kind_id"]),
            start=start,
            end=date.fromisoformat(str(raw_end)[:10]) if raw_end else None,
            open=bool(value.get("open", False)),
            request_type=str(value.get("request_type") or "complete_day"),
            state=str(value.get("state") or ""),
        )


def _parse_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
