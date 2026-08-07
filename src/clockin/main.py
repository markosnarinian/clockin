from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from importlib.metadata import version as package_version
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
from typing import NoReturn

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
    NoSuchSessionError,
)
from clockin.helpers import (
    Period,
    _clip_sessions,
    _format_duration,
    _format_seconds,
    _format_time,
    _format_time_compact,
    _resolve_window,
    _seconds_per_day,
    _session_seconds,
    deserialize_new_session,
    deserialize_session,
    serialize_new_session,
    serialize_session,
)

HEATMAP_EMPTY = "grey23"
HEATMAP_LEVELS = ["#0e4429", "#006d32", "#26a641", "#39d353"]
PROJECT_COLORS = ["cyan", "magenta", "green", "yellow", "blue", "red"]
ALLOCATION_BAR_WIDTH = 24

app = typer.Typer()
console = Console()


def _show_version(value: bool):
    if value:
        typer.echo(f"clockin {package_version('clockin-tracker')}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_show_version,
        is_eager=True,
        help="Show the version and exit.",
    ),
):
    pass


class Feedback(Enum):
    ADD = "add"
    EDIT = "edit"
    START = "start"
    RESUME = "resume"
    DISCARD = "discard"
    REMOVE = "remove"
    STOP = "stop"
    STATUS = "status"


@app.command()
def version():
    """Show the version and exit."""
    typer.echo(f"clockin {package_version('clockin-tracker')}")


@app.command()
def help(ctx: typer.Context):
    """Show the help message and exit."""
    assert ctx.parent is not None
    typer.echo(ctx.parent.get_help())


def _show_feedback(feedback: Feedback, *, session: Session | None):
    details = Table.grid(padding=(0, 2))
    details.add_column(style="dim", justify="right")
    details.add_column()
    assert isinstance(session, Session)

    title = None
    accent = None
    status = None

    match feedback:
        case Feedback.ADD:
            title = "Added session"
            accent = "green"
            status = "Added"

        case Feedback.EDIT:
            title = "Edited session"
            accent = "cyan"
            status = "Active" if session.stopped_at is None else "Updated"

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

        case Feedback.REMOVE:
            title = "Removed session"
            accent = "red"
            status = "Removed"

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


def _abort(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


def _edit_document(contents: str) -> str:
    editor_value = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor_value:
        _abort("Set $VISUAL or $EDITOR to edit sessions.")
    try:
        editor = shlex.split(editor_value)
    except ValueError as error:
        _abort(f"Invalid editor command: {error}")
    if not editor:
        _abort("$VISUAL or $EDITOR must not be empty.")

    path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".json",
            prefix="clockin-",
            delete=False,
        ) as file:
            file.write(contents)
            path = Path(file.name)
        try:
            result = subprocess.run([*editor, str(path)], check=False)
        except OSError as error:
            _abort(f"Could not launch editor '{editor[0]}': {error}")
        if result.returncode != 0:
            _abort(
                f"Editor exited with status {result.returncode}; session was not saved."
            )
        return path.read_text(encoding="utf-8")
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


def _validate_session_times(session: Session) -> None:
    if not session.project.strip():
        raise ValueError("'project' must not be empty")
    if session.stopped_at is not None and session.stopped_at <= session.started_at:
        raise ValueError("'stopped_at' must be after 'started_at'")


@app.command()
def add(project: str = typer.Argument(help="Initial project for the new session.")):
    """Add a completed session using $VISUAL or $EDITOR."""
    now = datetime.now().astimezone().replace(microsecond=0)
    contents = serialize_new_session(project, now, now)
    edited = _edit_document(contents)
    try:
        edited_project, started_at, stopped_at = deserialize_new_session(edited)
        session = Session("", edited_project, started_at, stopped_at)
        _validate_session_times(session)
    except ValueError as error:
        _abort(f"Invalid session: {error}")

    with Connection() as connection:
        session = connection.add_session(edited_project, started_at, stopped_at)
    _show_feedback(Feedback.ADD, session=session)


@app.command()
def edit(
    session_or_project: str | None = typer.Argument(
        None,
        help="Session id or project whose most recent session should be edited.",
    ),
    last: bool = typer.Option(
        False,
        "--last",
        help="Edit the last session.",
    ),
):
    """Edit a session using $VISUAL or $EDITOR."""
    if last and session_or_project is not None:
        raise typer.BadParameter(
            "Provide either a session or project or pass the --last flag, not both."
        )
    if not last and session_or_project is None:
        raise typer.BadParameter("Missing argument 'SESSION_OR_PROJECT'.")

    with Connection() as connection:
        if last:
            original = connection.get_last_session()
        else:
            assert session_or_project is not None
            original = connection.get_session_by_id(session_or_project)
            if original is None:
                original = connection.get_last_session(session_or_project)

    if original is None:
        if last:
            console.print("[bold yellow]No session to edit.[/]")
        else:
            console.print(
                "[bold yellow]No session or project found matching "
                f"'{escape(str(session_or_project))}'.[/]"
            )
        raise typer.Exit()

    serialized = serialize_session(original)
    edited_document = _edit_document(serialized)
    try:
        edited = deserialize_session(edited_document)
        if edited.id != original.id:
            raise ValueError("'id' cannot be changed")
        _validate_session_times(edited)
    except ValueError as error:
        _abort(f"Invalid session: {error}")

    if edited == original:
        console.print("[bold yellow]No changes made.[/]")
        raise typer.Exit()

    try:
        with Connection() as connection:
            edited = connection.update_session(edited)
    except ActiveSessionError:
        _abort("Cannot make this session active while another session is active.")
    except NoSuchSessionError:
        _abort("The session no longer exists.")

    _show_feedback(Feedback.EDIT, session=edited)


def _show_project_removed_feedback(project: str, session_count: int):
    details = Table.grid(padding=(0, 2))
    details.add_column(style="dim", justify="right")
    details.add_column()
    details.add_row("Status", "[bold red]Removed[/]")
    details.add_row("Project", f"[bold white]{escape(project)}[/]")
    details.add_row("Sessions", str(session_count))

    console.print(
        Panel.fit(
            details,
            title="[bold red]Removed project[/]",
            border_style="red",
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
def remove(
    session_or_project_id: str | None = typer.Argument(
        None,
        help="Session id or project to remove.",
    ),
    last: bool = typer.Option(
        False,
        "--last",
        help="Remove the last session.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip the confirmation prompt.",
    ),
):
    if last and session_or_project_id is not None:
        raise typer.BadParameter(
            "Provide either a session or project id or pass the --last flag, not both."
        )
    if not last and session_or_project_id is None:
        raise typer.BadParameter("Missing argument 'SESSION_OR_PROJECT_ID'.")

    try:
        with Connection() as connection:
            if last:
                last_session = connection.get_last_session()
                if last_session is None:
                    raise NoSessionError
                session_or_project_id = last_session.id
            assert session_or_project_id is not None
            target = connection.get_session_by_id(session_or_project_id)
            project_sessions = (
                connection.get_sessions(session_or_project_id) if target is None else []
            )
            if target is None and not project_sessions:
                raise NoSuchSessionError
            if not yes:
                if target is not None:
                    prompt = (
                        f"Remove session '{target.id}' "
                        f"(project '{target.project}', started {_format_time_compact(target.started_at)})?"
                    )
                else:
                    count = len(project_sessions)
                    prompt = f"Remove all {count} sessions of project '{session_or_project_id}'?"
                if not typer.confirm(prompt):
                    console.print("[bold yellow]Removal cancelled.[/]")
                    raise typer.Exit()
            if target is not None:
                removed: Session | list[Session] = connection.remove_session(
                    session_or_project_id
                )
            else:
                removed = connection.remove_project(session_or_project_id)
    except NoSessionError:
        console.print("[bold yellow]No session to remove.[/]")
        raise typer.Exit()
    except NoSuchSessionError:
        console.print(
            "[bold yellow]No session or project found matching "
            f"'{escape(str(session_or_project_id))}'.[/]"
        )
        raise typer.Exit()

    if isinstance(removed, Session):
        _show_feedback(Feedback.REMOVE, session=removed)
    else:
        _show_project_removed_feedback(session_or_project_id, len(removed))


@app.command(name="list")
def list_sessions(
    project: str | None = typer.Option(
        None,
        "--project",
        "-p",
        help="Only list sessions for this project.",
    ),
    limit: int = typer.Option(
        20,
        "--limit",
        "-n",
        min=1,
        help="Maximum number of sessions shown, most recent first.",
    ),
):
    with Connection() as connection:
        sessions = connection.get_sessions(project)

    if not sessions:
        if project is not None:
            console.print(
                f"[bold yellow]No sessions found for project '{escape(project)}'.[/]"
            )
        else:
            console.print("[bold yellow]No sessions logged yet.[/]")
        raise typer.Exit()

    table = Table(show_header=True, header_style="dim", box=None, padding=(0, 2))
    table.add_column("Session")
    table.add_column("Project")
    table.add_column("Started")
    table.add_column("Stopped")
    table.add_column("Duration")

    for session in reversed(sessions[-limit:]):
        active = session.stopped_at is None
        table.add_row(
            f"[dim white]{escape(session.id)}[/]",
            f"[bold white]{escape(session.project)}[/]",
            _format_time_compact(session.started_at),
            "[bold green]Active[/]"
            if active
            else _format_time_compact(session.stopped_at),  # pyright: ignore[reportArgumentType]
            _format_duration(session.started_at, session.stopped_at),
        )

    title = "Sessions" if project is None else f"Sessions · {escape(project)}"
    if len(sessions) > limit:
        title += f" (showing {limit} of {len(sessions)})"
    console.print(Panel.fit(table, title=f"[bold cyan]{title}[/]", border_style="cyan"))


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
    this: Period | None = typer.Option(
        None,
        "--this",
        help="Only count time from the current day, week, month, or year.",
    ),
):
    window_start, window_end = _resolve_window(since, until, last, this)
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
