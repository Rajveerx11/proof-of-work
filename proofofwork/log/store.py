"""Signed SQLite chain. Detecting a removed suffix requires an independently saved head."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import closing, suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from ..core import budget
from .envelope import canonical

_ZERO = "0" * 64
_ROWS = "SELECT ts, prev_hash, entry_hash, envelope_json, head_sig FROM entries"
_RECOVERY = ("Restore the original log.db, log.key and log.pub together, or move them "
             "and any SQLite sidecars aside to start a new log.")


def _publish(path: Path, data: bytes, mode: int) -> None:
    """Create a complete file at once, or keep the one another writer created."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(data)
        os.chmod(temporary, mode)
        with suppress(FileExistsError):
            os.link(temporary, path)
    finally:
        os.unlink(temporary)


def _signing_key(db: Path, new: bool) -> Ed25519PrivateKey:
    # The logs of one directory share a key pair, but each has its own database lock.
    private, public = db.with_name("log.key"), db.with_name("log.pub")
    try:
        # The private key always comes first, so a public key alone means that the private one was lost.
        if new and not public.exists():
            if not private.exists():
                _publish(private, Ed25519PrivateKey.generate().private_bytes_raw(), 0o600)
            key = Ed25519PrivateKey.from_private_bytes(private.read_bytes())
            _publish(public, key.public_key().public_bytes_raw(), 0o644)
        key = Ed25519PrivateKey.from_private_bytes(private.read_bytes())
        if key.public_key().public_bytes_raw() != public.read_bytes():
            raise ValueError("key mismatch")
        return key
    except (ValueError, OSError) as exc:
        raise ValueError(f"Missing, damaged or mismatched log.key/log.pub. {_RECOVERY}") from exc


def _digest(prev: str, ts: str, data: bytes) -> str:
    return sha256(prev.encode() + b"\0v2\0" + ts.encode() + b"\0" + data).hexdigest()


def _valid(row, prev: str, pub: Ed25519PublicKey) -> bool:
    ts, link, head, payload, signature = row
    if link != prev or not all(isinstance(value, str) for value in row):
        return False
    data = canonical(json.loads(payload))
    if payload != data.decode():  # such as a repeated key, which readers resolve differently
        return False
    # v0.2.0 signed only the previous hash and canonical envelope.
    if head != _digest(prev, ts, data) and head != sha256(prev.encode() + data).hexdigest():
        return False
    try:
        pub.verify(bytes.fromhex(signature), head.encode())
    except (InvalidSignature, ValueError):
        return False
    return True


def record(envelope: dict, db_path: str) -> str:
    db = Path(db_path)
    db.parent.mkdir(parents=True, exist_ok=True)
    # SQLite creates a zero-byte file before the first writer can take its lock.
    # Give that writer time to commit, but never initialize a pre-existing empty file.
    if db.exists() and not db.stat().st_size:
        deadline = monotonic() + budget.remaining(1)
        while not db.stat().st_size:
            if monotonic() >= deadline:
                raise ValueError(f"Empty evidence log. {_RECOVERY}")
            sleep(0.01)
    with closing(sqlite3.connect(db, timeout=budget.remaining(5))) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not db.stat().st_size:
            conn.execute("CREATE TABLE entries(id INTEGER PRIMARY KEY, ts TEXT, prev_hash TEXT, "
                         "entry_hash TEXT, envelope_json TEXT, head_sig TEXT)")
            # Marks a log that never had an entry, so that a first run which stops here does not look erased.
            conn.execute("PRAGMA user_version=1")
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
        new = conn.execute("PRAGMA user_version").fetchone()[0] == 1
        key = _signing_key(db, new)
        row = conn.execute(_ROWS + " ORDER BY id DESC LIMIT 1").fetchone()
        prev = _ZERO
        if row:
            prior = conn.execute("SELECT entry_hash FROM entries ORDER BY id DESC LIMIT 1 OFFSET 1").fetchone()
            try:
                valid = _valid(row, prior[0] if prior else _ZERO, key.public_key())
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"Cannot read log head. {_RECOVERY}") from exc
            if not valid:
                raise ValueError(f"Cannot verify log head. {_RECOVERY}")
            prev = row[2]
        elif not new:
            raise ValueError(f"Empty evidence log. {_RECOVERY}")
        ts = datetime.now(UTC).isoformat()
        data = canonical(envelope)
        head = _digest(prev, ts, data)
        signature = key.sign(head.encode()).hex()
        conn.execute("INSERT INTO entries(ts, prev_hash, entry_hash, envelope_json, head_sig) "
                     "VALUES (?,?,?,?,?)", (ts, prev, head, data.decode(), signature))
        if new:
            conn.execute("PRAGMA user_version=0")
        budget.checkpoint()
        conn.commit()
        return head


def _snapshot(db: Path):
    # immutable ignores WAL and hot journals, so never accept a potentially stale view.
    # SQLite keeps them next to the real file, not next to a link to it.
    for suffix in ("-wal", "-journal"):
        try:
            if Path(os.path.realpath(db) + suffix).stat().st_size:
                raise sqlite3.OperationalError("pending SQLite journal")
        except FileNotFoundError:
            pass
    try:
        info = db.stat()
    except FileNotFoundError:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns) if info.st_size else None


def verify_log(db_path: str, expect_head: str | None = None) -> bool | None:
    """True for intact, False for erased or tampered, None for unreadable."""
    head = _verified_head(db_path)
    return head if not head else head != _ZERO and (expect_head is None or head == expect_head)


def verify_chain(db_path: str) -> bool | None:
    """Like verify_log, but only checks the entries that are there: a log that lost all of them passes.

    Kept for code that relies on this answer from v0.2.0. Use verify_log to check evidence.
    """
    head = _verified_head(db_path)
    return head if not head else True


def _verified_head(db_path: str) -> str | bool | None:
    """The hash of the newest entry, or _ZERO without entries. False for tampered, None for unreadable."""
    db = Path(db_path).absolute()
    try:
        before = _snapshot(db)
        if before is None:
            return False
        pub = Ed25519PublicKey.from_public_bytes(db.with_name("log.pub").read_bytes())
        # mode=ro alone can still create -wal and -shm files.
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            prev = _ZERO
            for row in conn.execute(_ROWS + " ORDER BY id"):
                if not _valid(row, prev, pub):
                    return False
                prev = row[2]
        if _snapshot(db) != before:
            return None
        return prev
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return None
