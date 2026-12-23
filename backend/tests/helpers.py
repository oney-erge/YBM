"""Shared test helpers.

Eight test files each carried a byte-identical private `_repos(tmp_path)`
before 2026-07-29 - flagged as friction in the original audit
(docs/archive/HISTORY.md Part 2 §2.5) and left open until now. One definition here
means a change to how a test database is built (a new repository, a
migration, different redaction settings) is a one-line edit rather than
eight, with no risk of the copies drifting apart.

A plain function rather than a pytest fixture deliberately: the call sites
already destructure a tuple inside the test body, so a function keeps them
unchanged, whereas a fixture would require editing every test's signature.
"""

from __future__ import annotations

from agent_control.storage import AuditLogger, Database, Repositories


def make_repos(tmp_path) -> tuple[Repositories, AuditLogger]:
    """A real, initialized SQLite database in a temp dir, plus its audit logger.

    Real storage rather than a mock on purpose: these tests exercise the
    worker/policy/executor stack against actual persistence.
    """
    database = Database(f"sqlite:///{tmp_path / 'agent.db'}")
    database.initialize()
    repositories = Repositories.for_database(database)
    return repositories, AuditLogger(repositories.audit)


def text_pdf(text: str) -> bytes:
    """A real PDF of one page with this line of text."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
    objects = [
        "1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        "2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        "3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        "4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream.encode('latin-1'))} >> stream\n{stream}\nendstream endobj\n",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(output))
        output.extend(obj.encode("latin-1"))
    xref_at = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))
    output.extend(f"trailer << /Root 1 0 R /Size {len(objects) + 1} >>\nstartxref\n{xref_at}\n%%EOF\n".encode("latin-1"))
    return bytes(output)
