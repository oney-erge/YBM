"""Restrict filesystem permissions on files/directories holding secrets.

Nothing in this codebase called ``chmod`` anywhere before this existed.
``.env`` (admin token, Telegram token, provider API keys), the secret vault
and its salt, the SQLite database (every task, tool output, and trace), logs,
and screenshots were all created under the process umask - typically 0644 on
a stock Linux/macOS install, meaning any other local account can read them.
The scrypt/Fernet envelope around the vault, and the redaction pipeline
around the database, are undercut if the files themselves are world-readable.

Best-effort and silent on failure: a permission call that can't complete
(read-only filesystem, a filesystem that doesn't support POSIX bits, a
Windows ACL that predates this code) must never block the write it is
protecting. This is defense in depth on top of the "keep these private"
README guidance, not a replacement for it - it does nothing for a
multi-writable filesystem export or a backup taken before this ran.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_FILE_MODE = 0o600
_DIR_MODE = 0o700


def restrict_to_owner(path: Path | str, *, is_dir: bool = False) -> None:
    """chmod ``path`` to owner-only. No-op if ``path`` doesn't exist.

    On Windows, ``os.chmod`` only toggles the read-only attribute - it does
    not enforce a real per-user ACL the way POSIX mode bits do - so this is
    a meaningful boundary on Linux/macOS and a harmless best-effort gesture
    on Windows, not a claim of equivalent protection there.
    """
    target = Path(path)
    try:
        if not target.exists():
            return
        target.chmod(_DIR_MODE if is_dir else _FILE_MODE)
    except OSError:
        logger.debug("could not restrict permissions on %s", target, exc_info=True)
