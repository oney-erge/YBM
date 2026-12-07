from __future__ import annotations

import stat
import sys

import pytest

from agent_control.file_permissions import restrict_to_owner

# os.chmod on Windows only toggles the read-only attribute - it does not
# enforce owner-only access the way POSIX mode bits do - so the mode-bit
# assertions in the two tests below are only meaningful on POSIX. CI's
# ubuntu-latest and macos-latest legs exercise them; on Windows they're
# skipped rather than asserting something the platform can't actually
# provide, while the platform-agnostic no-op test below still runs everywhere.
_posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")


@_posix_only
def test_restrict_to_owner_locks_down_a_file(tmp_path) -> None:
    path = tmp_path / "vault.json"
    path.write_text("secret", encoding="utf-8")
    path.chmod(0o644)

    restrict_to_owner(path)

    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600


@_posix_only
def test_restrict_to_owner_locks_down_a_directory(tmp_path) -> None:
    directory = tmp_path / ".agent_control"
    directory.mkdir()
    directory.chmod(0o755)

    restrict_to_owner(directory, is_dir=True)

    mode = stat.S_IMODE(directory.stat().st_mode)
    assert mode == 0o700


def test_restrict_to_owner_is_a_silent_noop_for_a_missing_path(tmp_path) -> None:
    missing = tmp_path / "does-not-exist"

    restrict_to_owner(missing)  # must not raise
