"""Card storage: one SQLite file per repo.

This is only a cache. A corrupt file is replaced by an empty one, and a file
that cannot be written still serves reads.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import scout.parser
from scout.config import repo_dir

_BUSY_SECONDS = 10

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS cards (
        rel_path TEXT PRIMARY KEY,
        source_hash TEXT,
        mtime_ns INTEGER,
        size INTEGER,
        body TEXT
    )""",
    "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)",
)


@dataclass
class Card:
    rel_path: str
    language: str
    lines: int
    source_hash: str
    generated_at: float
    purpose: str = ""
    imports: list[str] = field(default_factory=list)
    exports: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    constants: list[str] = field(default_factory=list)


class CardStore:
    """Cards of one repo, plus a few key/value strings about them.

    write_error says why nothing can be saved. It is None while writes work.
    """

    _conn: sqlite3.Connection | None = None
    _inode: int | None = None

    def __init__(self, slug: str):
        self.slug = slug
        self.path = repo_dir(slug) / "cards.db"
        self.write_error: str | None = None
        try:
            self._conn = self._connect()
        except (OSError, sqlite3.OperationalError) as e:
            self.write_error = str(e)
            self._conn = self._connect_readonly()
        except sqlite3.DatabaseError as e:
            self._replace(e)

    def __enter__(self) -> CardStore:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()

    def all(self) -> list[Card]:
        return self._cards("SELECT body FROM cards ORDER BY rel_path")

    def get(self, rel_path: str) -> Card | None:
        cards = self._cards("SELECT body FROM cards WHERE rel_path = ?", _key(rel_path))
        return cards[0] if cards else None

    def mentioning(self, texts: list[str]) -> tuple[list[Card], int]:
        """Cards that hold any of the texts, ignoring case, and the number of all cards."""
        patterns = [f"%{json.dumps(t)[1:-1]}%" for t in texts]
        where = " OR ".join(["body LIKE ?"] * len(patterns))
        rows = self._rows("SELECT count(*) FROM cards")
        return self._cards(f"SELECT body FROM cards WHERE {where}", *patterns), rows[0][0] if rows else 0

    def stamps(self, rel_paths: Iterable[str] | None = None) -> dict[str, tuple]:
        """rel_path -> (mtime_ns, size, source_hash), for some cards or for all."""
        sql = "SELECT rel_path, mtime_ns, size, source_hash FROM cards"
        if rel_paths is None:
            rows = self._rows(sql)
        else:
            rows = [r for p in rel_paths for r in self._rows(sql + " WHERE rel_path = ?", _key(p))]
        return {os.fsdecode(row[0]): row[1:] for row in rows}

    def write(
        self,
        cards: Iterable[tuple[Card, tuple]] = (),
        touched: Iterable[tuple[str, tuple]] = (),
        deleted: Iterable[str] = (),
    ) -> bool:
        """Save one batch in one transaction.

        cards are (card, (mtime_ns, size)) pairs. touched are the same with a
        rel_path, for files that have a new stamp but the content of their card.

        False when nothing was saved: either write_error is set, or the file was
        corrupt and has been replaced, so earlier batches are gone as well.
        """
        return self._write(
            ("INSERT OR REPLACE INTO cards VALUES (?, ?, ?, ?, ?)", [
                (_key(card.rel_path), card.source_hash, *stamp,
                 json.dumps(vars(card), separators=(",", ":")))
                for card, stamp in cards
            ]),
            ("UPDATE cards SET mtime_ns = ?, size = ? WHERE rel_path = ?",
             [(*stamp, _key(rel_path)) for rel_path, stamp in touched]),
            ("DELETE FROM cards WHERE rel_path = ?",
             [(_key(rel_path),) for rel_path in deleted]),
        )

    def get_state(self, key: str) -> str | None:
        rows = self._rows("SELECT value FROM state WHERE key = ?", key)
        return rows[0][0] if rows else None

    def set_state(self, key: str, value: str) -> None:
        self._write(("INSERT OR REPLACE INTO state VALUES (?, ?)", [(key, value)]))

    def _cards(self, sql: str, *params) -> list[Card]:
        rows = self._rows(sql, *params)
        try:
            bodies = ",".join(body for (body,) in rows)
            return [Card(**fields) for fields in json.loads(f"[{bodies}]")]
        except (ValueError, TypeError) as e:
            self._replace(e)
            return []

    def _rows(self, sql: str, *params) -> list[tuple]:
        for _ in range(2):  # again when a corrupt file was replaced
            if self._conn is None:
                break
            try:
                return self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError as e:
                warn_once(self.slug, f"cannot read {self.path}: {e}")
                break
            except sqlite3.DatabaseError as e:
                self._replace(e)
        return []

    def _write(self, *batches: tuple[str, list[tuple]]) -> bool:
        if self.write_error is None:
            try:
                with self._conn:
                    self._conn.execute("BEGIN IMMEDIATE")
                    for sql, rows in batches:
                        self._conn.executemany(sql, rows)
                return True
            except sqlite3.OperationalError as e:
                self.write_error = str(e)
            except sqlite3.DatabaseError as e:
                self._replace(e)
        if self.write_error is not None:
            warn_once(self.slug, f"cannot write {self.path}: {self.write_error}")
        return False

    def _replace(self, error: Exception) -> None:
        """Swap a corrupt file for an empty one, unless another process just did."""
        # SQLite reports corruption as a plain DatabaseError. A subclass means that
        # the connection was misused, a closed one for example. The file is fine.
        if isinstance(error, sqlite3.Error) and type(error) is not sqlite3.DatabaseError:
            raise error
        still_there = self._conn is None or self._inode == _file_inode(self.path)
        self.close()
        self._conn = None
        if self.write_error is not None:
            return
        try:
            if still_there:
                sys.stderr.write(
                    f"scout: {self.path} was corrupt ({error}), so its cards have to be made again\n"
                )
                for suffix in ("-wal", "-shm", ""):
                    Path(f"{self.path}{suffix}").unlink(missing_ok=True)
            self._conn = self._connect()
        except (OSError, sqlite3.Error) as e:
            self.write_error = str(e)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=_BUSY_SECONDS, isolation_level=None)
        try:
            _use_wal(conn)
            conn.execute("PRAGMA synchronous = NORMAL")
            for statement in _SCHEMA:
                conn.execute(statement)
            _match_parser(conn)
        except BaseException:
            conn.close()
            raise
        self._inode = _file_inode(self.path)
        return conn

    def _connect_readonly(self) -> sqlite3.Connection | None:
        # SQLite needs to create files next to a WAL database to read it. Where
        # it may not, the database only opens when declared immutable.
        for options in ("mode=ro", "mode=ro&immutable=1"):
            conn = None
            try:
                conn = sqlite3.connect(f"{self.path.as_uri()}?{options}", uri=True, timeout=_BUSY_SECONDS)
                conn.execute("SELECT 1 FROM cards LIMIT 1").fetchall()
                return conn
            except sqlite3.Error:
                if conn is not None:
                    conn.close()
        return None


def warn_once(slug: str, text: str) -> None:
    """Print the first problem with a repo's data, not one per file."""
    if slug not in _warned:
        _warned.add(slug)
        sys.stderr.write(f"scout: {text}\n")


_warned: set[str] = set()


def _use_wal(conn: sqlite3.Connection) -> None:
    # While another process creates the same file this fails at once, whatever
    # the busy timeout says.
    deadline = time.monotonic() + _BUSY_SECONDS
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def _match_parser(conn: sqlite3.Connection) -> None:
    """Empty the store when another parser version filled it."""
    current = [(str(scout.parser.PARSER_VERSION),)]

    def stored() -> list[tuple]:
        return conn.execute("SELECT value FROM state WHERE key = 'parser_version'").fetchall()

    if stored() == current:
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # Look again now that we hold the lock: another process may have done
        # this and saved its first cards while we waited.
        if stored() != current:
            conn.execute("DELETE FROM cards")
            conn.execute("DELETE FROM state")
            conn.execute("INSERT INTO state VALUES ('parser_version', ?)", current[0])


def _file_inode(path: Path) -> int | None:
    try:
        return path.stat().st_ino
    except OSError:
        return None


def _key(rel_path: str) -> str | bytes:
    """rel_path as SQLite can hold it: file names need not be valid UTF-8."""
    try:
        rel_path.encode()
        return rel_path
    except UnicodeEncodeError:
        return os.fsencode(rel_path)
