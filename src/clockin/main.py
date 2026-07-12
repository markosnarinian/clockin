import re
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Literal

import typer
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from clockin.database import Connection, Session
from clockin.exceptions import (
    ActiveSessionError,
    NoActiveSessionError,
    NoSessionError,
)

HEATMAP_EMPTY = "grey23"
HEATMAP_LEVELS = ["#0e4429", "#006d32", "#26a641", "#39d353"]
PROJECT_COLORS = ["cyan", "magenta", "green", "yellow", "blue", "red"]
ALLOCATION_BAR_WIDTH = 24

app = typer.Typer()
console = Console()


class Feedback(Enum):
    START = "start"
    RESUME = "resume"
    DISCARD = "discard"
    STOP = "stop"
    STATUS = "status"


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
        relative = f"{distance} ago"
    else:
        local_value = datetime.now()
        relative = "now"
    return f"{local_value:%b %-d, %Y %-I:%M %p} ([dim white]{relative}[/])"


def _show_feedback(feedback: Feedback, *, session: Session | None):
    details = Table.grid(padding=(0, 2))
    details.add_column(style="dim", justify="right")
    details.add_column()
    assert isinstance(session, Session)

    title = None
    accent = None
    status = None

    match feedback:
        case Feedback.START:
            title = "Started"
            accent = "green"
            status = "Active"

        case Feedback.RESUME:
            title = "Resumed"
            accent = "yellow"
            status = "Active"

        case Feedback.DISCARD:
            title = "Discarded"
            accent = "red"
            status = "Discarded"

        case Feedback.STATUS:
            title = "Status"
            if session.stopped_at is None:
                status = "Active"
                accent = "green"
            else:
                status = "Inactive"
                accent = "blue"

        case Feedback.STOP:
            title = "Stopped"
            accent = "blue"
            status = "Inactive"

    details.add_row("Status", f"[bold {accent}]{status}[/]")
    details.add_row("Session", f"[dim white]{escape(session.id)}[/]")
    details.add_row("Project", f"[bold white]{escape(session.project)}[/]")
    details.add_row("Started", _format_time(session.started_at))
    if feedback == Feedback.DISCARD:
        details.add_row("Discarded", _format_time("now"))
        details.add_row(
            "Duration",
            f"[bold white]{_format_duration(session.started_at, None)}[/]",
        )
    elif feedback not in (Feedback.START, Feedback.RESUME):
        details.add_row("Stopped", _format_time(session.stopped_at))
        details.add_row(
            "Duration",
            f"[bold white]{_format_duration(session.started_at, session.stopped_at)}[/]",
        )

    console.print(
        Panel.fit(
            details,
            title=f"[bold {accent}]{title}[/]",
            border_style=accent,
        )
    )


@app.command()
def start(project: str = typer.Argument()):
    try:
        with Connection() as connection:
            session = connection.start_session(project)
    except ActiveSessionError:
        console.print("[bold yellow]A session is already active.[/]")
        raise typer.Exit()

    _show_feedback(Feedback.START, session=session)


@app.command()
def resume():
    try:
        with Connection() as connection:
            session = connection.resume_session()
    except NoSessionError:
        console.print("[bold yellow]No session to resume.[/]")
        raise typer.Exit()
    except ActiveSessionError:
        console.print("[bold yellow]A session is already active.[/]")
        raise typer.Exit()

    _show_feedback(Feedback.RESUME, session=session)


@app.command()
def stop():
    try:
        with Connection() as connection:
            session = connection.stop_session()
    except NoActiveSessionError:
        console.print("[bold yellow]No active session to stop.[/]")
        raise typer.Exit()

    _show_feedback(Feedback.STOP, session=session)


@app.command()
def discard():
    try:
        with Connection() as connection:
            session = connection.get_active_session()
            connection.discard_session()
    except NoActiveSessionError:
        console.print("[bold yellow]No active session to discard.[/]")
        raise typer.Exit()

    _show_feedback(Feedback.DISCARD, session=session)


LAST_PATTERN = re.compile(r"^(\d+)([dw])$")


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
) -> tuple[datetime | None, datetime | None]:
    """Translate --since/--until/--last into a [start, end) datetime window."""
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


def _render_summary(
    sessions: list[Session],
    daily: dict[date, float],
    total_seconds: float,
    window: tuple[date, date] | None = None,
) -> Table:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim", justify="right")
    grid.add_column()

    active_days = sum(1 for seconds in daily.values() if seconds > 0)
    first_started = min(session.started_at for session in sessions).astimezone()

    grid.add_row("Total", f"[bold white]{_format_seconds(total_seconds)}[/]")
    grid.add_row("Sessions", str(len(sessions)))
    grid.add_row("Active days", str(active_days))
    if active_days:
        grid.add_row(
            "Avg / active day",
            _format_seconds(total_seconds / active_days),
        )
    grid.add_row("Since", f"{first_started:%b %-d, %Y}")
    if window is not None:
        grid.add_row("Window", f"{window[0]:%b %-d, %Y} – {window[1]:%b %-d, %Y}")
    return grid


def _render_allocation(
    totals: dict[str, float],
    grand_total: float,
    project: str | None,
) -> Table:
    table = Table(show_header=True, header_style="dim", box=None, padding=(0, 2))
    table.add_column("Project")
    table.add_column("Time", justify="right")
    table.add_column("Share", justify="right")
    table.add_column("")

    items = sorted(totals.items(), key=lambda item: item[1], reverse=True)
    if project is not None:
        items = [(name, seconds) for name, seconds in items if name == project]

    for index, (name, seconds) in enumerate(items):
        fraction = seconds / grand_total if grand_total else 0.0
        color = PROJECT_COLORS[index % len(PROJECT_COLORS)]
        bar = "█" * max(1, round(fraction * ALLOCATION_BAR_WIDTH))
        table.add_row(
            f"[bold white]{escape(name)}[/]",
            _format_seconds(seconds),
            f"{fraction:.1%}",
            f"[{color}]{bar}[/]",
        )
    return table


def _render_heatmap(daily: dict[date, float], weeks: int) -> Text:
    today = date.today()
    start = today - timedelta(days=today.weekday(), weeks=weeks - 1)
    max_seconds = max(
        (seconds for day, seconds in daily.items() if start <= day <= today),
        default=0.0,
    )

    def _style(day: date) -> str:
        seconds = daily.get(day, 0.0)
        if seconds <= 0 or max_seconds <= 0:
            return HEATMAP_EMPTY
        level = min(len(HEATMAP_LEVELS) - 1, int(seconds / max_seconds * 4))
        return HEATMAP_LEVELS[level]

    months = [" "] * (weeks * 2)
    previous_month = None
    last_label_end = -1
    for week in range(weeks):
        monday = start + timedelta(weeks=week)
        if monday.month != previous_month:
            label = monday.strftime("%b")
            position = week * 2
            if position > last_label_end and position + len(label) <= len(months):
                months[position : position + len(label)] = label
                last_label_end = position + len(label)
            previous_month = monday.month

    text = Text()
    text.append(" " * 4 + "".join(months) + "\n", style="dim")
    for weekday, label in enumerate(("Mon", "", "Wed", "", "Fri", "", "")):
        text.append(f"{label:<4}", style="dim")
        for week in range(weeks):
            day = start + timedelta(weeks=week, days=weekday)
            if day > today:
                text.append("  ")
            else:
                text.append("■ ", style=_style(day))
        text.append("\n")

    text.append("    Less ", style="dim")
    for style in (HEATMAP_EMPTY, *HEATMAP_LEVELS):
        text.append("■ ", style=style)
    text.append("More", style="dim")
    return text


@app.command()
def report(
    project: str | None = typer.Option(
        None,
        "--project",
        "-p",
        help="Focus the report on a single project.",
    ),
    weeks: int = typer.Option(
        26,
        "--weeks",
        "-w",
        min=1,
        max=52,
        help="Number of weeks shown in the activity heatmap.",
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help="Only count time from this date (YYYY-MM-DD, local, inclusive).",
    ),
    until: str | None = typer.Option(
        None,
        "--until",
        help="Only count time up to this date (YYYY-MM-DD, local, inclusive).",
    ),
    last: str | None = typer.Option(
        None,
        "--last",
        help="Only count time from the last N days/weeks, e.g. 30d or 8w.",
    ),
):
    window_start, window_end = _resolve_window(since, until, last)
    window_active = window_start is not None or window_end is not None

    with Connection() as connection:
        sessions = connection.get_sessions()
        focused = connection.get_sessions(project) if project is not None else sessions

    if not sessions:
        console.print("[bold yellow]No sessions logged yet.[/]")
        raise typer.Exit()

    if project is not None and not focused:
        console.print(
            f"[bold yellow]No sessions found for project '{escape(project)}'.[/]"
        )
        raise typer.Exit()

    window = None
    if window_active:
        sessions = _clip_sessions(sessions, window_start, window_end)
        focused = (
            _clip_sessions(focused, window_start, window_end)
            if project is not None
            else sessions
        )
        if not sessions or not focused:
            console.print("[bold yellow]No sessions in the selected period.[/]")
            raise typer.Exit()
        window = (
            window_start.astimezone().date()
            if window_start is not None
            else min(s.started_at for s in sessions).astimezone().date(),
            (window_end - timedelta(microseconds=1)).astimezone().date()
            if window_end is not None
            else date.today(),
        )

    now = datetime.now(timezone.utc)
    totals: defaultdict[str, float] = defaultdict(float)
    for session in sessions:
        totals[session.project] += _session_seconds(session, now)
    grand_total = sum(totals.values())
    focused_total = totals[project] if project is not None else grand_total
    daily = _seconds_per_day(focused)

    body = Group(
        _render_summary(focused, daily, focused_total, window),
        Text(),
        _render_allocation(dict(totals), grand_total, project),
        Text(),
        Text("Activity", style="bold"),
        Text(),
        _render_heatmap(daily, weeks),
    )
    title = "Report" if project is None else f"Report · {escape(project)}"
    console.print(Panel.fit(body, title=f"[bold cyan]{title}[/]", border_style="cyan"))


@app.command()
def status():
    with Connection() as connection:
        session = connection.get_last_session()

    if session is None:
        console.print("[bold yellow]No session logged yet.[/]")
        raise typer.Exit()

    _show_feedback(Feedback.STATUS, session=session)
