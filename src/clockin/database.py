import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import platformdirs

from clockin import APP_NAME, AUTHOR
from clockin.exceptions import (
    ActiveSessionError,
    NoActiveSessionError,
    NoSessionError,
    NoSuchSessionError,
)

SCHEMA_VERSION = "1.0"
SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    stopped_at INTEGER
)
"""
DATABASE = f"clockin.v{SCHEMA_VERSION}.db"


@dataclass(frozen=True)
class Session:
    id: str
    project: str
    started_at: datetime
    stopped_at: datetime | None


def _to_timestamp(value: datetime | timedelta | None) -> int:
    now = datetime.now(timezone.utc)

    if value is None:
        return int(now.timestamp())
    elif isinstance(value, datetime):
        raise TypeError("datetime is not supported yet")
    elif isinstance(value, timedelta):
        raise TypeError("timedelta is not supported yet")


class Connection:
    def __init__(self, close_on_exit: bool = True):
        user_data_path = platformdirs.user_data_path(
            appauthor=AUTHOR,
            appname=APP_NAME,
            ensure_exists=True,
        )
        database_path = user_data_path / DATABASE
        database_exists = database_path.exists() and database_path.is_file()
        self.__close_on_exit = close_on_exit
        self._connection = sqlite3.connect(database_path)
        if not database_exists:
            self._connection.executescript(SCHEMA)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            self._connection.commit()
        else:
            self._connection.rollback()

        if self.__close_on_exit:
            self.close()
        return False

    def close(self):
        self._connection.close()

    def _build_session(self, result) -> Session:
        session = Session(
            id=result[0],
            project=result[1],
            started_at=datetime.fromtimestamp(result[2], timezone.utc),
            stopped_at=(
                datetime.fromtimestamp(result[3], timezone.utc)
                if result[3] is not None
                else None
            ),
        )
        return session

    def get_session_by_id(self, session_id: str) -> Session | None:
        cursor = self._connection.execute(
            """
            SELECT id, project, started_at, stopped_at
            FROM sessions
            WHERE id = ?
            """,
            (session_id,),
        )
        result = cursor.fetchone()
        if result is not None:
            result = self._build_session(result)
        return result

    def get_active_session(self) -> Session | None:
        cursor = self._connection.execute(
            """
                SELECT id, project, started_at, stopped_at
                FROM sessions
                WHERE stopped_at IS NULL
                ORDER BY started_at DESC
                LIMIT 1
                """
        )
        result = cursor.fetchone()
        if result is not None:
            result = self._build_session(result)
        return result

    def get_last_session(self, project: str | None = None) -> Session | None:
        query = """
                SELECT id, project, started_at, stopped_at
                FROM sessions
                """
        parameters = ()
        if project is not None:
            query += "\nWHERE project = ?"
            parameters = (project,)
        query += "\nORDER BY started_at DESC\nLIMIT 1"
        cursor = self._connection.execute(
            query,
            parameters,
        )
        result = cursor.fetchone()
        if result is not None:
            result = self._build_session(result)
        return result

    def get_sessions(self, project: str | None = None) -> list[Session]:
        query = """
        SELECT id, project, started_at, stopped_at
        FROM sessions
        """
        parameters = ()
        if project is not None:
            query += "\nWHERE project = ?"
            parameters = (project,)
        query += "\nORDER BY started_at ASC"

        cursor = self._connection.execute(query, parameters)
        sessions = [self._build_session(row) for row in cursor.fetchall()]
        return sessions

    def start_session(
        self,
        project: str,
        datetime: datetime | timedelta | None = None,
    ) -> Session:
        active_session = self.get_active_session()
        if active_session is not None:
            raise ActiveSessionError

        cursor = self._connection.execute(
            """
            INSERT INTO sessions (id, project, started_at)
            VALUES (?, ?, ?)
            RETURNING id, project, started_at, stopped_at
            """,
            (str(uuid4()), project, _to_timestamp(datetime)),
        )
        result = cursor.fetchone()
        session = self._build_session(result)
        return session

    def add_session(
        self,
        project: str,
        started_at: datetime,
        stopped_at: datetime,
    ) -> Session:
        cursor = self._connection.execute(
            """
            INSERT INTO sessions (id, project, started_at, stopped_at)
            VALUES (?, ?, ?, ?)
            RETURNING id, project, started_at, stopped_at
            """,
            (
                str(uuid4()),
                project,
                int(started_at.timestamp()),
                int(stopped_at.timestamp()),
            ),
        )
        result = cursor.fetchone()
        return self._build_session(result)

    def update_session(self, session: Session) -> Session:
        if session.stopped_at is None:
            cursor = self._connection.execute(
                """
                SELECT id
                FROM sessions
                WHERE stopped_at IS NULL AND id != ?
                LIMIT 1
                """,
                (session.id,),
            )
            if cursor.fetchone() is not None:
                raise ActiveSessionError

        cursor = self._connection.execute(
            """
            UPDATE sessions
            SET project = ?, started_at = ?, stopped_at = ?
            WHERE id = ?
            RETURNING id, project, started_at, stopped_at
            """,
            (
                session.project,
                int(session.started_at.timestamp()),
                (
                    int(session.stopped_at.timestamp())
                    if session.stopped_at is not None
                    else None
                ),
                session.id,
            ),
        )
        result = cursor.fetchone()
        if result is None:
            raise NoSuchSessionError
        return self._build_session(result)

    def stop_session(
        self,
        datetime: datetime | timedelta | None = None,
    ) -> Session:
        session = self.get_active_session()
        if session is None:
            raise NoActiveSessionError
        cursor = self._connection.execute(
            """
            UPDATE sessions
            SET stopped_at = ?
            WHERE id = ?
            RETURNING id, project, started_at, stopped_at
            """,
            (_to_timestamp(datetime), session.id),
        )
        result = cursor.fetchone()
        session = self._build_session(result)
        return session

    def resume_session(
        self,
    ):
        last_session = self.get_last_session()
        if last_session is None:
            raise NoSessionError
        if last_session.stopped_at is None:
            raise ActiveSessionError

        cursor = self._connection.execute(
            """
            UPDATE sessions
            SET stopped_at = NULL
            WHERE id = ?
            RETURNING id, project, started_at, stopped_at
            """,
            (last_session.id,),
        )
        result = cursor.fetchone()
        session = self._build_session(result)
        return session

    def remove_session(self, session_id: str) -> Session:
        cursor = self._connection.execute(
            """
            DELETE FROM sessions
            WHERE id = ?
            RETURNING id, project, started_at, stopped_at
            """,
            (session_id,),
        )
        result = cursor.fetchone()
        if result is None:
            raise NoSuchSessionError
        session = self._build_session(result)
        return session

    def remove_project(self, project: str) -> list[Session]:
        cursor = self._connection.execute(
            """
            DELETE FROM sessions
            WHERE project = ?
            RETURNING id, project, started_at, stopped_at
            """,
            (project,),
        )
        return [self._build_session(row) for row in cursor.fetchall()]

    def discard_session(
        self,
    ):
        active_session = self.get_active_session()
        if active_session is None:
            raise NoActiveSessionError

        self._connection.execute(
            """
            DELETE FROM sessions
            WHERE id = ?
            """,
            (active_session.id,),
        )
