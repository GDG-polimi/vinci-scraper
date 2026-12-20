"""Content versioning (SCR-28): decide whether a page is new, unchanged or changed.

Each check of a page ends in exactly one of these outcomes:

- NEW:       the document has no versions yet -> insert the first one (is_current = 1).
- UNCHANGED: the hash equals the current version's hash -> only documents.last_seen moves.
- CHANGED:   the hash differs -> the old current row goes to 0, and the new text becomes current.

Nothing is ever deleted or overwritten. Old versions stay in the table with is_current = 0.

The hash is computed on the *normalized* text, so that noise which changes by itself
(extra spaces, letter case, "Pagina generata il ..." lines) does not create new versions.
The text stored in the row is the original extracted text, not the normalized one.
"""

import hashlib
import re
import sqlite3
from datetime import UTC, datetime
from enum import StrEnum

# Lines that change on their own without anyone editing the page. Matched after lowercasing.
_NOISE_LINES = [
    re.compile(r"^pagina generata il\b.*$"),
]
_SPACES = re.compile(r"[ \t]+")


class Outcome(StrEnum):
    NEW = "new"
    UNCHANGED = "unchanged"
    CHANGED = "changed"


def normalize(text: str) -> str:
    """The text as it is compared: lowercase, one space between words, noise lines removed."""
    lines = []
    for line in text.lower().splitlines():
        line = _SPACES.sub(" ", line).strip()
        if not line or any(noise.match(line) for noise in _NOISE_LINES):
            continue
        lines.append(line)
    return "\n".join(lines)


def content_hash(text: str) -> str:
    """SHA-256 of the normalized text: the page's fingerprint."""
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_version(
    conn: sqlite3.Connection,
    document_id: int,
    text: str,
    *,
    title: str | None = None,
    snapshot_path: str | None = None,
    now: str | None = None,
) -> Outcome:
    """Store one check of a document's extracted text and return what happened.

    The document row must already exist. All changes are made in one transaction:
    either everything is written, or nothing is.
    """
    now = now or _utc_now()
    new_hash = content_hash(text)

    with conn:  # one transaction: commit on success, rollback on error
        current = conn.execute(
            "SELECT id, content_hash FROM versions WHERE document_id = ? AND is_current = 1",
            (document_id,),
        ).fetchone()

        if current is not None and current["content_hash"] == new_hash:
            outcome = Outcome.UNCHANGED
        else:
            outcome = Outcome.NEW if current is None else Outcome.CHANGED
            if current is not None:
                # Flip the old row first: the database allows only one current row per document.
                conn.execute("UPDATE versions SET is_current = 0 WHERE id = ?", (current["id"],))

            # WARNING: if the page goes back to an older text, that old row becomes current
            # again, because UNIQUE (document_id, content_hash) refuses a second row with
            # the same hash. No text is lost, but the date the page went back is not stored,
            # so the history looks as if the old text never left. If an exact timeline is
            # needed, add a migration that drops that constraint and always insert a new row.
            revived = conn.execute(
                "UPDATE versions SET is_current = 1 WHERE document_id = ? AND content_hash = ?",
                (document_id, new_hash),
            ).rowcount
            if not revived:
                conn.execute(
                    "INSERT INTO versions"
                    " (document_id, content_hash, title, text, snapshot_path, fetched_at,"
                    " is_current)"
                    " VALUES (?, ?, ?, ?, ?, ?, 1)",
                    (document_id, new_hash, title, text, snapshot_path, now),
                )

        # In every case we found the page tonight.
        conn.execute("UPDATE documents SET last_seen = ? WHERE id = ?", (now, document_id))

    return outcome
