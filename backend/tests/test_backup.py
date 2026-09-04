"""docs/archive/UI_UX_AUDIT.md Phase 6: back up the state that can't be
regenerated (database, config, .env, secret vault) into a timestamped
zip - not artifacts/workspaces/logs, which are task output or caches.
"""

from __future__ import annotations

import stat
import sys
import zipfile

import pytest

from agent_control.backup import run_backup


def _write(path, content: bytes = b"data") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_backup_includes_every_file_that_exists(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".agent_control" / "agent_control.db", b"sqlite bytes")
    _write(tmp_path / "config" / "config.yaml", b"server:\n  port: 8765\n")
    _write(tmp_path / ".env", b"AGENT_ADMIN_TOKEN=secret\n")
    _write(tmp_path / ".agent_control" / "secrets" / "vault.json", b"{}")
    _write(tmp_path / ".agent_control" / "secrets" / "vault.json.salt", b"\x01" * 16)

    exit_code = run_backup()

    assert exit_code == 0
    zips = list((tmp_path / ".agent_control" / "backups").glob("*.zip"))
    assert len(zips) == 1
    with zipfile.ZipFile(zips[0]) as archive:
        names = set(archive.namelist())
    # B12: the salt is required to re-derive a passphrase-based vault key
    # (storage/secrets.py's scrypt derivation) - without it, a restore onto
    # another machine generates a fresh random salt and permanently can't
    # decrypt the restored vault.json.
    assert names == {"agent_control.db", "config.yaml", ".env", "vault.json", "vault.json.salt"}


def test_backup_omits_the_salt_when_using_a_generated_key(tmp_path, monkeypatch) -> None:
    """A generated Fernet key (SecretVault.generate_key()) needs no salt -
    _normalize_fernet_key only derives one for a hand-typed passphrase. The
    salt file simply won't exist in that case, and the backup should not
    error over its absence."""
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".agent_control" / "secrets" / "vault.json", b"{}")

    exit_code = run_backup()

    assert exit_code == 0
    zips = list((tmp_path / ".agent_control" / "backups").glob("*.zip"))
    with zipfile.ZipFile(zips[0]) as archive:
        assert "vault.json.salt" not in archive.namelist()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")
def test_backup_archive_is_restricted_to_the_owner(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".agent_control" / "agent_control.db", b"sqlite bytes")

    run_backup()

    zips = list((tmp_path / ".agent_control" / "backups").glob("*.zip"))
    mode = stat.S_IMODE(zips[0].stat().st_mode)
    assert mode == 0o600


def test_backup_includes_only_what_exists(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".agent_control" / "agent_control.db", b"sqlite bytes")

    exit_code = run_backup()

    assert exit_code == 0
    zips = list((tmp_path / ".agent_control" / "backups").glob("*.zip"))
    with zipfile.ZipFile(zips[0]) as archive:
        assert archive.namelist() == ["agent_control.db"]


def test_backup_fails_cleanly_when_nothing_exists_to_back_up(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    exit_code = run_backup()

    assert exit_code == 1
    assert not (tmp_path / ".agent_control" / "backups").exists()


def test_backup_writes_to_a_custom_out_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".agent_control" / "agent_control.db", b"sqlite bytes")
    custom_out = tmp_path / "elsewhere"

    exit_code = run_backup(str(custom_out))

    assert exit_code == 0
    assert list(custom_out.glob("*.zip"))


def test_backup_warns_when_out_dir_is_outside_the_protected_tree(tmp_path, monkeypatch, capsys) -> None:
    """B13: --out can send secrets anywhere, including outside the tree S5
    already restricts. Not blocked - a real backup destination outside
    .agent_control/ is normal - but flagged, since the function's own
    printed reminder ("store it somewhere at least as protected as this
    machine") is otherwise unenforced."""
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".agent_control" / "agent_control.db", b"sqlite bytes")
    custom_out = tmp_path / "elsewhere"

    run_backup(str(custom_out))

    assert "outside .agent_control/" in capsys.readouterr().out


def test_backup_does_not_warn_for_the_default_destination(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".agent_control" / "agent_control.db", b"sqlite bytes")

    run_backup()

    assert "outside .agent_control/" not in capsys.readouterr().out
