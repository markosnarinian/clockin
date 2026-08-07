import json
import re
from collections import defaultdict
from dataclasses import fields, replace
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Any, Literal, get_type_hints

import typer

from clockin.database import Session

LAST_PATTERN = re.compile(r"^(\d+)([dw])$")


class Period(str, Enum):
    DAY = "day"
    WEEK = "week"
    MONTH = "month"
    QUARTER = "quarter"
    YEAR = "year"


def serialize_session(session: Session) -> str:
    """Serialize a Session into a JSON string.

    Datetimes are encoded as ISO 8601 strings; None is preserved as null.
    """
    payload: dict[str, Any] = {}
    for field in fields(Session):
        value = getattr(session, field.name)
        if isinstance(value, datetime):
            value = value.isoformat()
        payload[field.name] = value
    return json.dumps(payload, indent=2) + "\n"


def serialize_new_session(
    project: str,
    started_at: datetime,
    stopped_at: datetime,
) -> str:
    payload = {
        "project": project,
        "started_at": started_at.isoformat(),
        "stopped_at": stopped_at.isoformat(),
    }
    return json.dumps(payload, indent=2) + "\n"


def deserialize_session(data: str) -> Session:
    """Deserialize a JSON string into a Session.

    The payload is validated against the Session dataclass: it must contain
    exactly its fields, with matching types. Datetime fields must be
    timezone-aware ISO 8601 strings. Raises ValueError on invalid input.
    """
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")

    hints = get_type_hints(Session)
    if missing := hints.keys() - payload.keys():
        raise ValueError(f"Missing fields: {', '.join(sorted(missing))}")
    if extra := payload.keys() - hints.keys():
        raise ValueError(f"Unexpected fields: {', '.join(sorted(extra))}")

    values: dict[str, Any] = {}
    for name, expected in hints.items():
        value = payload[name]
        is_datetime_field = expected is datetime or expected == datetime | None
        if is_datetime_field and isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError as error:
                raise ValueError(
                    f"Invalid datetime for '{name}': {payload[name]!r}"
                ) from error
        if not isinstance(value, expected):
            raise ValueError(
                f"Invalid type for '{name}': "
                f"expected {expected}, got {type(value).__name__}"
            )
        if isinstance(value, datetime) and value.tzinfo is None:
            raise ValueError(f"Datetime for '{name}' must be timezone-aware")
        values[name] = value
    return Session(**values)


def deserialize_new_session(data: str) -> tuple[str, datetime, datetime]:
    """Deserialize the editable representation of a new completed session."""
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")

    expected = {"project", "started_at", "stopped_at"}
    if missing := expected - payload.keys():
        raise ValueError(f"Missing fields: {', '.join(sorted(missing))}")
    if extra := payload.keys() - expected:
        raise ValueError(f"Unexpected fields: {', '.join(sorted(extra))}")

    project = payload["project"]
    if not isinstance(project, str):
        raise ValueError(
            f"Invalid type for 'project': expected str, got {type(project).__name__}"
        )

    parsed_datetimes: list[datetime] = []
    for name in ("started_at", "stopped_at"):
        value = payload[name]
        if not isinstance(value, str):
            raise ValueError(
                f"Invalid type for '{name}': expected datetime, "
                f"got {type(value).__name__}"
            )
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"Invalid datetime for '{name}': {value!r}") from error
        if parsed.tzinfo is None:
            raise ValueError(f"Datetime for '{name}' must be timezone-aware")
        parsed_datetimes.append(parsed)

    return project, parsed_datetimes[0], parsed_datetimes[1]


def _format_seconds(total_seconds: float) -> str:
    total_seconds = max(0, int(total_seconds))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)

    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts:
        parts.append(f"{seconds}s")
    return "".join(parts)


def _format_duration(start: datetime, end: datetime | None = None) -> str:
    end = end or datetime.now(timezone.utc)
    return _format_seconds((end - start).total_seconds())


def _format_time(value: datetime | Literal["now"] | None) -> str:
    if value is None:
        return "—"

    if isinstance(value, datetime):
        local_value = value.astimezone()
        now = datetime.now(timezone.utc)
        distance = _format_duration(min(value, now), max(value, now))
        relative = "now" if distance == "0s" else f"{distance} ago"
    else:
        local_value = datetime.now()
        relative = "now"
    return f"{local_value:%b %-d, %Y %-I:%M %p} ([dim white]{relative}[/])"


def _format_time_compact(value: datetime) -> str:
    local_value = value.astimezone()
    if local_value.year == datetime.now().year:
        return f"{local_value:%b %-d, %-I:%M %p}"
    return f"{local_value:%b %-d, %Y %-I:%M %p}"


def _parse_iso_date(value: str, flag: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise typer.BadParameter(
            f"Invalid date '{value}' for {flag}; expected YYYY-MM-DD."
        )


def _local_midnight(day: date) -> datetime:
    return datetime.combine(day, time()).astimezone()


def _resolve_window(
    since: str | None,
    until: str | None,
    last: str | None,
    this: Period | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Translate --since/--until/--last/--this into a [start, end) datetime
    window."""
    if this is not None:
        if since is not None or until is not None or last is not None:
            raise typer.BadParameter(
                "--this cannot be combined with --since/--until/--last"
            )
        today = date.today()
        match this:
            case Period.DAY:
                start_day = today
            case Period.WEEK:
                start_day = today - timedelta(days=today.weekday())
            case Period.MONTH:
                start_day = today.replace(day=1)
            case Period.QUARTER:
                quarter_month = today.month - (today.month - 1) % 3
                start_day = today.replace(month=quarter_month, day=1)
            case Period.YEAR:
                start_day = today.replace(month=1, day=1)
        return _local_midnight(start_day), datetime.now(timezone.utc)

    if last is not None:
        if since is not None or until is not None:
            raise typer.BadParameter("--last cannot be combined with --since/--until")
        match = LAST_PATTERN.match(last)
        if match is None or int(match.group(1)) < 1:
            raise typer.BadParameter(
                f"Invalid duration '{last}' for --last; expected e.g. 30d or 8w."
            )
        count, unit = int(match.group(1)), match.group(2)
        days = count * 7 if unit == "w" else count
        start_day = date.today() - timedelta(days=days - 1)
        return _local_midnight(start_day), datetime.now(timezone.utc)

    since_day = _parse_iso_date(since, "--since") if since is not None else None
    until_day = _parse_iso_date(until, "--until") if until is not None else None
    if since_day is not None and until_day is not None and since_day > until_day:
        raise typer.BadParameter(
            f"--since ({since_day}) must not be after --until ({until_day})."
        )
    start = _local_midnight(since_day) if since_day is not None else None
    end = (
        _local_midnight(until_day + timedelta(days=1))
        if until_day is not None
        else None
    )
    return start, end


def _clip_sessions(
    sessions: list[Session],
    start: datetime | None,
    end: datetime | None,
) -> list[Session]:
    """Drop sessions outside [start, end) and clamp partially overlapping ones."""
    now = datetime.now(timezone.utc)
    clipped: list[Session] = []
    for session in sessions:
        stopped_at = session.stopped_at
        if stopped_at is None:
            stopped_at = now if end is None else min(now, end)
        if (start is not None and stopped_at <= start) or (
            end is not None and session.started_at >= end
        ):
            continue
        started_at = session.started_at
        if start is not None and started_at < start:
            started_at = start
        if end is not None and stopped_at > end:
            stopped_at = end
        if started_at == session.started_at and stopped_at == session.stopped_at:
            clipped.append(session)
        else:
            clipped.append(
                replace(session, started_at=started_at, stopped_at=stopped_at)
            )
    return clipped


def _session_seconds(session: Session, now: datetime) -> float:
    end = session.stopped_at or now
    return max(0.0, (end - session.started_at).total_seconds())


def _seconds_per_day(sessions: list[Session]) -> dict[date, float]:
    """Bucket session time into local-time calendar days, splitting sessions
    that span midnight."""
    now = datetime.now(timezone.utc)
    buckets: defaultdict[date, float] = defaultdict(float)
    for session in sessions:
        cursor = session.started_at.astimezone()
        end = (session.stopped_at or now).astimezone()
        while cursor < end:
            next_midnight = (cursor + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            chunk_end = min(end, next_midnight)
            buckets[cursor.date()] += (chunk_end - cursor).total_seconds()
            cursor = chunk_end
    return buckets
