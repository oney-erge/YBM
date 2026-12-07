"""Tests for `ybm check-updates` (G6): this is the one outbound request in
the codebase that isn't a deliberate, in-the-moment user action - `ybm run`'s
startup sequence (scripts/ybm.ps1) calls this same command unprompted on
every run, phoning api.github.com with no way to turn it off and no record
of the call.
"""

from __future__ import annotations

import sys

import pytest

from agent_control import cli
from agent_control.config import AppSettings
from agent_control.schemas import AuditEventType
from agent_control.storage import AuditLogger, Database, Repositories
from agent_control.updates import UpdateCheckResult


def _repos(tmp_path) -> Repositories:
    database = Database(f"sqlite:///{tmp_path / 'cli.db'}")
    database.initialize()
    return Repositories.for_database(database)


def test_check_updates_respects_the_disabled_config(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "load_settings", lambda: AppSettings(_env_file=None, updates={"check_enabled": False}))
    called = {"n": 0}
    monkeypatch.setattr(cli, "check_for_updates", lambda: called.__setitem__("n", called["n"] + 1))
    monkeypatch.setattr(sys, "argv", ["ybm", "check-updates"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 0
    assert "disabled" in capsys.readouterr().out
    assert called["n"] == 0  # no network call was made


def test_check_updates_records_a_general_audit_event_when_enabled(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    repositories = _repos(tmp_path)
    monkeypatch.setattr(cli, "build_repositories", lambda: (repositories, AuditLogger(repositories.audit)))
    monkeypatch.setattr(
        cli, "check_for_updates",
        lambda: UpdateCheckResult(status="up_to_date", current_version="0.1.0", latest_version="v0.1.0"),
    )
    monkeypatch.setattr(sys, "argv", ["ybm", "check-updates"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 0
    events = repositories.audit.list_recent(10)
    egress_events = [e for e in events if e.type == AuditEventType.EGRESS_CONTACTED]
    assert len(egress_events) == 1
    assert egress_events[0].payload["host"] == "api.github.com"
    assert egress_events[0].actor == "updates"
    # Not attributable to any task - visible in the admin console's general
    # /api/audit view (no task_id filter), not in any task's own receipt.
    assert egress_events[0].task_id is None
