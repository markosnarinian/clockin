from datetime import datetime, timezone
from enum import Enum
from typing import Literal

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from clockin.database import Connection, Session
from clockin.exceptions import (
    ActiveSessionError,
    NoActiveSessionError,
    NoSessionError,
)

app = typer.Typer()
console = Console()


class Feedback(Enum):
    START = "start"
    RESUME = "resume"
    DISCARD = "discard"
    STOP = "stop"
    STATUS = "status"


def _format_duration(start: datetime, end: datetime | None = None) -> str:
    end = end or datetime.now(timezone.utc)
    total_seconds = max(0, int((end - start).total_seconds()))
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


@app.command()
def status():
    with Connection() as connection:
        session = connection.get_last_session()

    if session is None:
        console.print("[bold yellow]No session logged yet.[/]")
        raise typer.Exit()

    _show_feedback(Feedback.STATUS, session=session)
