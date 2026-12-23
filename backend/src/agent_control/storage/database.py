from __future__ import annotations

from collections import deque
from contextlib import contextmanager, suppress
import logging
from pathlib import Path
import sqlite3
from collections.abc import Iterator

from agent_control.file_permissions import restrict_to_owner
from agent_control.storage.migrations import SCHEMA_STATEMENTS, apply_additive_migrations

logger = logging.getLogger(__name__)

# Pre-P6 default location (repo root) and current default (nested under
# .agent_control/ with every other piece of runtime state - artifacts, the
# secret vault, workspaces). Only used to detect "did this install predate
# the P6 move" - never compared against a caller-customized database_url.
_LEGACY_DEFAULT_PATH = "./agent_control.db"
_CURRENT_DEFAULT_PATH = ".agent_control/agent_control.db"


def _migrate_legacy_database_file(current_path: str) -> None:
    """One-time move of a pre-P6 repo-root database into .agent_control/.

    Only acts when ``current_path`` is exactly today's default location, the
    legacy file exists, and nothing already sits at the new location -
    never touches a database_url a caller explicitly customized, and never
    overwrites an existing file at the destination (docs/archive/HISTORY.md P6)."""
    if Path(current_path) != Path(_CURRENT_DEFAULT_PATH):
        return
    legacy = Path(_LEGACY_DEFAULT_PATH)
    target = Path(current_path)
    if target.exists() or not legacy.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    legacy.replace(target)
    logger.info("moved legacy database %s -> %s (now lives under .agent_control/)", legacy, target)


class Database:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.path = self._sqlite_path(database_url)
        self._idle: deque[sqlite3.Connection] = deque()
        if self.path != ":memory:":
            _migrate_legacy_database_file(self.path)

    @staticmethod
    def _sqlite_path(database_url: str) -> str:
        if database_url == "sqlite:///:memory:":
            return ":memory:"
        if database_url.startswith("sqlite:///"):
            return database_url.removeprefix("sqlite:///")
        raise ValueError("only sqlite:/// database URLs are supported in the MVP")

    def _open(self) -> sqlite3.Connection:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # Any thread may use a connection that no other is using; ``connect`` never hands one out twice.
        connection = sqlite3.connect(self.path, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction on a connection that nobody else is using.

        A job reads and writes well over a thousand times. Opening the file for each of them cost more than all of YBM's own computing, so a connection
        goes back to be used again. One that was in use when something failed is closed instead.
        """
        try:
            connection = self._idle.pop()
        except IndexError:
            connection = self._open()
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            connection.close()
            raise
        self._idle.append(connection)

    def close(self) -> None:
        """Let go of the file, so that it can be moved or deleted. The next use opens it again."""
        while self._idle:
            self._idle.pop().close()

    def snapshot(self, destination: Path) -> None:
        """Write the database as it stands at one moment to ``destination``, while other processes go on using it.

        Copying the file itself is not enough: a write that lands in the middle leaves a copy with pages from before and after it. SQLite's own backup
        waits for a write in progress and holds off the next one until the copy is complete.
        """
        source, target = sqlite3.connect(self.path), sqlite3.connect(destination)
        try:
            source.backup(target)
            target.execute("PRAGMA journal_mode = DELETE")  # the copy is one file, complete without a second one next to it
        finally:
            target.close()
            source.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            # Kept in the file itself, so every process that opens it follows. A commit forces one short write to the disk instead of several, and
            # nobody who reads has to wait for somebody who writes. SQLite makes the switch only while no other process uses the file and does not
            # wait for that; both modes are equally safe, so whoever is not alone goes on in the old one and a later start switches.
            with suppress(sqlite3.OperationalError):
                connection.execute("PRAGMA journal_mode = WAL")
            # What is missing is looked for and added in one go. Without the lock two processes that start at once both find a column missing, and the second fails.
            connection.execute("BEGIN IMMEDIATE")
            for statement in SCHEMA_STATEMENTS:
                connection.execute(statement)
            apply_additive_migrations(connection)
        if self.path != ":memory:":
            # Every task, tool invocation, and trace lives here - restrict
            # the directory (also covers the -wal and -shm files next to the
            # database, and anything else placed under it) and the database
            # file itself. Called once,
            # not from connect(): initialize() is already the one place
            # main.py's per-database_url cache calls exactly once.
            restrict_to_owner(Path(self.path).parent, is_dir=True)
            restrict_to_owner(self.path)
