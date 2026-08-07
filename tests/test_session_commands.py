import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from clockin.database import Connection
from clockin.main import app


runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "clockin.database.platformdirs.user_data_path",
        lambda **kwargs: tmp_path,
    )


def use_editor(monkeypatch: pytest.MonkeyPatch, changes: dict[str, object]) -> None:
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "test-editor --wait")

    def run(command: list[str], check: bool):
        assert command[:2] == ["test-editor", "--wait"]
        assert check is False
        path = Path(command[-1])
        document = json.loads(path.read_text(encoding="utf-8"))
        document.update(changes)
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("clockin.main.subprocess.run", run)


def moment(hour: int) -> datetime:
    return datetime(2026, 8, 7, hour, tzinfo=timezone.utc)


def test_add_opens_editor_and_inserts_completed_session(
    monkeypatch: pytest.MonkeyPatch,
):
    use_editor(
        monkeypatch,
        {
            "started_at": moment(9).isoformat(),
            "stopped_at": moment(10).isoformat(),
        },
    )

    result = runner.invoke(app, ["add", "alpha"])

    assert result.exit_code == 0
    with Connection() as connection:
        session = connection.get_last_session()
    assert session is not None
    assert session.project == "alpha"
    assert session.started_at == moment(9)
    assert session.stopped_at == moment(10)


def test_edit_project_selects_that_projects_most_recent_session(
    monkeypatch: pytest.MonkeyPatch,
):
    with Connection() as connection:
        older = connection.add_session("alpha", moment(8), moment(9))
        target = connection.add_session("alpha", moment(10), moment(11))
        newest = connection.add_session("beta", moment(12), moment(13))
    use_editor(monkeypatch, {"project": "renamed"})

    result = runner.invoke(app, ["edit", "alpha"])

    assert result.exit_code == 0
    with Connection() as connection:
        assert connection.get_session_by_id(older.id).project == "alpha"  # type: ignore[union-attr]
        assert connection.get_session_by_id(target.id).project == "renamed"  # type: ignore[union-attr]
        assert connection.get_session_by_id(newest.id).project == "beta"  # type: ignore[union-attr]


def test_edit_last_selects_most_recent_session(monkeypatch: pytest.MonkeyPatch):
    with Connection() as connection:
        older = connection.add_session("alpha", moment(8), moment(9))
        newest = connection.add_session("beta", moment(10), moment(11))
    use_editor(monkeypatch, {"project": "renamed"})

    result = runner.invoke(app, ["edit", "--last"])

    assert result.exit_code == 0
    with Connection() as connection:
        assert connection.get_session_by_id(older.id).project == "alpha"  # type: ignore[union-attr]
        assert connection.get_session_by_id(newest.id).project == "renamed"  # type: ignore[union-attr]


def test_edit_rejects_changed_id(monkeypatch: pytest.MonkeyPatch):
    with Connection() as connection:
        original = connection.add_session("alpha", moment(9), moment(10))
    use_editor(monkeypatch, {"id": "changed"})

    result = runner.invoke(app, ["edit", "--last"])

    assert result.exit_code == 1
    assert "'id' cannot be changed" in result.output
    with Connection() as connection:
        assert connection.get_session_by_id(original.id) == original


def test_edit_cannot_create_a_second_active_session(
    monkeypatch: pytest.MonkeyPatch,
):
    with Connection() as connection:
        target = connection.add_session("alpha", moment(9), moment(10))
        active = connection.start_session("beta")
    use_editor(monkeypatch, {"stopped_at": None})

    result = runner.invoke(app, ["edit", target.id])

    assert result.exit_code == 1
    assert "another session is active" in result.output
    with Connection() as connection:
        assert connection.get_session_by_id(target.id) == target
        assert connection.get_session_by_id(active.id) == active
