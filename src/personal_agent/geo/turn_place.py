"""The place of one chat turn (FRE-1883).

A ``TurnPlace`` is built once, at request ingress, from what the client sent with the turn.
It holds the time zone and, when the user shares a position, the town and the position.
Every model call of the turn, and every sub-agent, renders the same value.

This module holds the value and its validators only. The ingress code that fills it
(consent check, town lookup, ``CURRENTLY_AT`` write) is in ``service/turn_place_ingress.py``.

Coordinates are private (FRE-230). They are left out of ``repr`` and of :meth:`TurnPlace.log_fields`.
Log the town, never the position.
"""

from __future__ import annotations

import json
import math
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Final, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

#: The zone of last resort. FRE-1298 fixed it for every turn. Now only a turn without a usable
#: time zone from the request or the stored position falls back to it.
DEFAULT_TIMEZONE: Final = "Europe/Paris"

#: The longest ``client_position`` text that the gateway parses. A real value is under 150.
MAX_POSITION_JSON_CHARS: Final = 512

_TIMEZONE_NAME: Final = re.compile(r"^[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+){0,2}$")

TimezoneSource = Literal["request", "stored", "default"]


def valid_timezone(name: object) -> str | None:
    """Return the name when it is a known IANA time zone, else ``None``. It never raises.

    Args:
        name: A value from the client or from the store.

    Returns:
        The name, or ``None`` when it is missing, malformed or unknown.
    """
    if not isinstance(name, str):
        return None
    candidate = name.strip()
    if not candidate or len(candidate) > 64 or not _TIMEZONE_NAME.match(candidate):
        return None
    try:
        ZoneInfo(candidate)
    except Exception:  # unknown key, a directory name, a damaged file: all mean "not usable"
        return None
    return candidate


class ClientPosition(BaseModel):
    """A position that the client sent with one chat request.

    Args:
        latitude: Degrees, -90 to 90.
        longitude: Degrees, -180 to 180.
        accuracy_m: Reported accuracy in metres, when the device gives one.
        captured_at: When the device took the fix, when the client says so.
    """

    model_config = ConfigDict(frozen=True)

    latitude: float = Field(ge=-90.0, le=90.0, repr=False)
    longitude: float = Field(ge=-180.0, le=180.0, repr=False)
    accuracy_m: float | None = Field(default=None, ge=0.0, repr=False)
    captured_at: datetime | None = None

    @field_validator("latitude", "longitude", "accuracy_m")
    @classmethod
    def _finite(cls, value: float | None) -> float | None:
        """Refuse NaN and infinity, which pass a range check."""
        if value is not None and not math.isfinite(value):
            raise ValueError("not finite")
        return value

    @field_validator("captured_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        """Treat a time without a zone as UTC."""
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


def parse_client_position(raw: str | None) -> ClientPosition | None:
    """Parse the ``client_position`` form field. It never raises.

    Args:
        raw: The JSON text from the client, or ``None``.

    Returns:
        The position, or ``None`` when the field is missing, too long or invalid.
    """
    if not raw or len(raw) > MAX_POSITION_JSON_CHARS:
        return None
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return None
        return ClientPosition.model_validate(payload)
    except ValueError, ValidationError:
        return None


class TurnPlace(BaseModel):
    """Where one turn takes place. Frozen: built once, read by every model call of the turn.

    The default value is the unknown place with the fallback zone. A turn that carries no
    position has ``position_known`` false. It never takes the stored position as its own.

    Args:
        timezone: IANA zone that the prompt renders local time in.
        timezone_source: Where the zone came from: the request, the stored position, or the
            default.
        town: Town name, when the position was named. ``None`` when no name is available.
        country: Country name, when known.
        town_distance_km: Distance to ``town`` when the name is the nearest place of a table
            (not the commune that contains the position). ``None`` otherwise.
        latitude: Position latitude. Private.
        longitude: Position longitude. Private.
        accuracy_m: Reported accuracy in metres. Private.
        captured_at: When the device took the fix, when the client said so.
    """

    model_config = ConfigDict(frozen=True)

    timezone: str = DEFAULT_TIMEZONE
    timezone_source: TimezoneSource = "default"
    town: str | None = None
    country: str | None = None
    town_distance_km: float | None = None
    latitude: float | None = Field(default=None, repr=False)
    longitude: float | None = Field(default=None, repr=False)
    accuracy_m: float | None = Field(default=None, repr=False)
    captured_at: datetime | None = None

    @property
    def position_known(self) -> bool:
        """True when this turn carried a position."""
        return self.latitude is not None and self.longitude is not None

    def log_fields(self) -> dict[str, object]:
        """Return the fields that may go in a log record: the town, never the position.

        Returns:
            Time zone, town, country and whether a position was present.
        """
        return {
            "place_timezone": self.timezone,
            "place_timezone_source": self.timezone_source,
            "place_town": self.town,
            "place_country": self.country,
            "place_position_known": self.position_known,
        }


#: The place of the turn that is running, for code that has no ``ExecutionContext`` (a tool
#: executor). The orchestrator sets it at the start of a turn.
current_turn_place: ContextVar[TurnPlace | None] = ContextVar("current_turn_place", default=None)
