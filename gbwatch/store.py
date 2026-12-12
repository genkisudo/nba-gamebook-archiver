"""SQLite state and the on-disk PDF tree."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path

from gbwatch.models import Game, IAUpload, Version, WaybackJob
from gbwatch.timeutil import format_utc, parse_utc, stamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY,
    date_et TEXT NOT NULL,
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    slug TEXT,
    book_url TEXT NOT NULL,
    tip_utc TEXT,
    game_status INTEGER,
    game_status_text TEXT,
    period INTEGER,
    state TEXT NOT NULL,
    final_seen_utc TEXT,
    final_end_utc TEXT,
    final_discovered_utc TEXT,
    next_box_poll_utc TEXT,
    next_book_poll_utc TEXT,
    updated_utc TEXT
);

CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY,
    game_id TEXT NOT NULL,
    url TEXT NOT NULL,
    fetched_utc TEXT NOT NULL,
    last_modified TEXT,
    etag TEXT,
    size INTEGER,
    sha256 TEXT NOT NULL,
    pdf_created TEXT,
    pdf_modified TEXT,
    pages INTEGER,
    kind TEXT,
    path TEXT,
    wayback_url TEXT,
    wayback_mismatch_url TEXT,
    source TEXT NOT NULL DEFAULT 'live',
    note TEXT,
    late_capture INTEGER NOT NULL DEFAULT 0,
    UNIQUE(game_id, sha256)
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    created_utc TEXT NOT NULL,
    type TEXT NOT NULL,
    game_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    acked_utc TEXT
);

CREATE TABLE IF NOT EXISTS wayback_jobs (
    id INTEGER PRIMARY KEY,
    version_id INTEGER NOT NULL,
    target_url TEXT NOT NULL,
    status TEXT NOT NULL,
    job_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try_utc TEXT,
    wayback_url TEXT,
    last_error TEXT,
    created_utc TEXT
);

CREATE TABLE IF NOT EXISTS ia_uploads (
    id INTEGER PRIMARY KEY,
    version_id INTEGER NOT NULL UNIQUE,
    item TEXT NOT NULL,
    filename TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try_utc TEXT,
    ia_item_url TEXT,
    ia_file_url TEXT,
    uploaded_utc TEXT,
    last_error TEXT,
    created_utc TEXT
);
"""


GAME_COLS = [f.name for f in fields(Game)]
VERSION_COLS = [f.name for f in fields(Version) if f.name != "id"]
GAME_TIMES = {c for c in GAME_COLS if c.endswith("_utc")}


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.data_dir / "gbwatch.sqlite")
        self.conn.row_factory = sqlite3.Row
        # The alerts CLI can hold the database; don't crash a running shift on that.
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.executescript(SCHEMA)
        for table, name, ddl in (
            ("versions", "note", "TEXT"),
            ("versions", "late_capture", "INTEGER NOT NULL DEFAULT 0"),
            ("games", "final_end_utc", "TEXT"),
            ("games", "final_discovered_utc", "TEXT"),
            ("games", "period", "INTEGER"),
            ("wayback_jobs", "created_utc", "TEXT"),
            ("versions", "wayback_mismatch_url", "TEXT"),
        ):
            if name not in {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _one(self, cls, sql: str, args: tuple = ()):
        row = self.conn.execute(sql, args).fetchone()
        return cls(row) if row else None

    def _all(self, cls, sql: str, args: tuple = ()) -> list:
        return [cls(row) for row in self.conn.execute(sql, args).fetchall()]

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur

    # --- games -----------------------------------------------------------

    def get_game(self, game_id: str) -> Game | None:
        return self._one(_game, "SELECT * FROM games WHERE game_id = ?", (game_id,))

    def find_matchup(self, away: str, home: str, date_et: str) -> Game | None:
        return self._one(
            _game,
            "SELECT * FROM games WHERE away = ? AND home = ? AND date_et = ?",
            (away.upper(), home.upper(), date_et),
        )

    def games_on(self, date_et: str) -> list[Game]:
        return self._all(_game, "SELECT * FROM games WHERE date_et = ? ORDER BY tip_utc, game_id", (date_et,))

    def all_games(self) -> list[Game]:
        return self._all(_game, "SELECT * FROM games ORDER BY tip_utc, game_id")

    def active_games(self) -> list[Game]:
        return self._all(_game, "SELECT * FROM games WHERE state != 'DONE' ORDER BY tip_utc, game_id")

    def upsert_game(self, game: Game) -> Game:
        """Insert a new game, or refresh slate fields without touching watcher state."""
        existing = self.get_game(game.game_id)
        if existing is None:
            self.save_game(game)
            return game
        for name in ("date_et", "away", "home", "slug", "book_url", "tip_utc", "game_status", "game_status_text"):
            setattr(existing, name, getattr(game, name))
        for name in ("period", "final_end_utc"):
            if getattr(game, name) is not None:
                setattr(existing, name, getattr(game, name))
        for name in ("final_seen_utc", "final_discovered_utc"):
            if getattr(existing, name) is None:
                setattr(existing, name, getattr(game, name))
        self.save_game(existing)
        return existing

    def save_game(self, game: Game) -> None:
        if self.get_game(game.game_id) == game:
            return
        values = [_fmt(getattr(game, c)) if c in GAME_TIMES else getattr(game, c) for c in GAME_COLS]
        cols = ", ".join([*GAME_COLS, "updated_utc"])
        marks = ", ".join("?" * (len(GAME_COLS) + 1))
        sets = ", ".join(f"{c}=excluded.{c}" for c in GAME_COLS[1:] + ["updated_utc"])
        self._exec(
            f"INSERT INTO games ({cols}) VALUES ({marks}) ON CONFLICT(game_id) DO UPDATE SET {sets}",
            (*values, format_utc(datetime.now().astimezone())),
        )

    # --- versions --------------------------------------------------------

    def version_path(self, game: Game, fetched_at: datetime, sha256: str, suffix: str) -> Path:
        folder = self.data_dir / game.date_et.replace("-", "") / f"{game.away}{game.home}"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{stamp(fetched_at)}_{sha256[:8]}{suffix}"

    def pdf_path(self, game: Game, fetched_at: datetime, sha256: str) -> Path:
        return self.version_path(game, fetched_at, sha256, ".pdf")

    def version_by_hash(self, game_id: str, sha256: str) -> Version | None:
        return self._one(_version, "SELECT * FROM versions WHERE game_id = ? AND sha256 = ?", (game_id, sha256))

    def latest_version(self, game_id: str) -> Version | None:
        return self._one(
            _version, "SELECT * FROM versions WHERE game_id = ? ORDER BY fetched_utc DESC, id DESC LIMIT 1", (game_id,)
        )

    def versions(self, game_id: str) -> list[Version]:
        return self._all(_version, "SELECT * FROM versions WHERE game_id = ? ORDER BY fetched_utc, id", (game_id,))

    def all_versions(self) -> list[Version]:
        return self._all(_version, "SELECT * FROM versions ORDER BY fetched_utc, id")

    def all_wayback_jobs(self) -> list[WaybackJob]:
        return self._all(_job, "SELECT * FROM wayback_jobs ORDER BY id")

    def insert_version(self, **fields) -> Version:
        fields["source"] = fields.get("source") or "live"
        fields["late_capture"] = 1 if fields.get("late_capture") else 0
        cols = [c for c in VERSION_COLS if c in fields and c != "wayback_mismatch_url"]
        cur = self._exec(
            f"INSERT INTO versions ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            tuple(fields[c] for c in cols),
        )
        return self.get_version(cur.lastrowid)

    def update_version(self, version_id: int, **fields) -> None:
        if fields:
            columns = ", ".join(f"{key} = ?" for key in fields)
            self._exec(f"UPDATE versions SET {columns} WHERE id = ?", (*fields.values(), version_id))

    def touch_validators(self, version_id: int, last_modified, etag, size) -> None:
        self.update_version(version_id, last_modified=last_modified, etag=etag, size=size)

    def set_late_capture(self, version_id: int) -> None:
        self.update_version(version_id, late_capture=1)

    def set_wayback_url(self, version_id: int, wayback_url: str) -> None:
        self.update_version(version_id, wayback_url=wayback_url)

    def set_wayback_mismatch_url(self, version_id: int, wayback_url: str) -> None:
        self.update_version(version_id, wayback_mismatch_url=wayback_url)

    def get_version(self, version_id: int) -> Version:
        found = self._one(_version, "SELECT * FROM versions WHERE id = ?", (version_id,))
        if found is None:
            raise KeyError(version_id)
        return found

    # --- alerts ----------------------------------------------------------

    def add_alert(self, payload: dict) -> dict:
        cur = self._exec(
            "INSERT INTO alerts (created_utc, type, game_id, payload, acked_utc) VALUES (?,?,?,?,NULL)",
            (payload["created_utc"], payload["type"], payload["game_id"], "{}"),
        )
        payload = {**payload, "id": cur.lastrowid}
        encoded = json.dumps(payload, separators=(",", ":"), default=str)
        self._exec("UPDATE alerts SET payload = ? WHERE id = ?", (encoded, payload["id"]))
        with (self.data_dir / "alerts.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(encoded + "\n")
        return payload

    def unread_alerts(self, since: int = 0) -> list[dict]:
        rows = self.conn.execute(
            "SELECT payload FROM alerts WHERE id > ? AND acked_utc IS NULL ORDER BY id", (since,)
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def ack(self, alert_id: int, when: datetime) -> bool:
        cur = self._exec("UPDATE alerts SET acked_utc = ? WHERE id = ?", (format_utc(when), alert_id))
        return cur.rowcount > 0

    # --- wayback queue ---------------------------------------------------

    def enqueue_wayback(self, version_id: int, target_url: str, created_at: datetime | None = None) -> None:
        if self.conn.execute("SELECT id FROM wayback_jobs WHERE version_id = ?", (version_id,)).fetchone():
            return
        self._exec(
            "INSERT INTO wayback_jobs (version_id, target_url, status, attempts, created_utc) VALUES (?, ?, 'pending', 0, ?)",
            (version_id, target_url, format_utc(created_at or datetime.now(timezone.utc))),
        )

    def wayback_by_status(self, status: str) -> list[WaybackJob]:
        return self._all(_job, "SELECT * FROM wayback_jobs WHERE status = ? ORDER BY id", (status,))

    def wayback_submitted_due(self, now: datetime) -> list[WaybackJob]:
        """Submitted jobs whose status check is due. NULL next_try means never polled."""
        return self._all(
            _job,
            "SELECT * FROM wayback_jobs WHERE status = 'submitted' AND (next_try_utc IS NULL OR next_try_utc <= ?) ORDER BY id",
            (format_utc(now),),
        )

    def wayback_ready(self, now: datetime, limit: int) -> list[WaybackJob]:
        return self._all(
            _job,
            "SELECT * FROM wayback_jobs WHERE status = 'pending' AND (next_try_utc IS NULL OR next_try_utc <= ?) ORDER BY id LIMIT ?",
            (format_utc(now), limit),
        )

    def update_wayback_job(self, row_id: int, **fields) -> None:
        columns = ", ".join(f"{key} = ?" for key in fields)
        self._exec(f"UPDATE wayback_jobs SET {columns} WHERE id = ?", (*fields.values(), row_id))

    def progress_fingerprint(self) -> tuple:
        """Changes whenever something a reader of the published branch would see changes."""

        def one(sql: str) -> tuple:
            return tuple(self.conn.execute(sql).fetchone())

        def many(sql: str) -> tuple:
            return tuple(tuple(row) for row in self.conn.execute(sql).fetchall())

        return (
            one("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM versions"),
            one("SELECT COUNT(*) FROM games WHERE state = 'DONE'"),
            one("SELECT COUNT(*) FROM alerts"),
            many("SELECT status, COUNT(*) FROM wayback_jobs GROUP BY status ORDER BY status"),
            many("SELECT status, COUNT(*) FROM ia_uploads GROUP BY status ORDER BY status"),
            one("SELECT COUNT(*) FROM versions WHERE wayback_url IS NOT NULL OR wayback_mismatch_url IS NOT NULL"),
        )

    # --- archive.org uploads --------------------------------------------

    def enqueue_ia(self, version_id: int, item: str, filename: str, created_at: datetime | None = None) -> bool:
        """Queue one upload per version. False when it is already queued or done."""
        cur = self._exec(
            "INSERT OR IGNORE INTO ia_uploads (version_id, item, filename, status, attempts, created_utc)"
            " VALUES (?, ?, ?, 'pending', 0, ?)",
            (version_id, item, filename, format_utc(created_at or datetime.now(timezone.utc))),
        )
        return cur.rowcount > 0

    def ia_work(self, now: datetime, limit: int) -> list[IAUpload]:
        """Uploads to try now: pending, or uploaded and waiting to be seen on archive.org."""
        return self._all(
            _ia,
            "SELECT * FROM ia_uploads WHERE status IN ('pending', 'uploaded')"
            " AND (next_try_utc IS NULL OR next_try_utc <= ?) ORDER BY id LIMIT ?",
            (format_utc(now), limit),
        )

    def ia_open(self) -> list[IAUpload]:
        return self._all(_ia, "SELECT * FROM ia_uploads WHERE status IN ('pending', 'uploaded') ORDER BY id")

    def all_ia_uploads(self) -> list[IAUpload]:
        return self._all(_ia, "SELECT * FROM ia_uploads ORDER BY id")

    def requeue_failed_ia(self, row_id: int, now: datetime) -> None:
        """Put a failed upload back in the queue with a fresh 24 hour window.

        last_error stays until the next attempt replaces it.
        """
        self._exec(
            "UPDATE ia_uploads SET status = 'pending', attempts = 0, next_try_utc = NULL, created_utc = ?"
            " WHERE id = ? AND status = 'failed'",
            (format_utc(now), row_id),
        )

    def update_ia(self, row_id: int, **fields) -> None:
        columns = ", ".join(f"{key} = ?" for key in fields)
        self._exec(f"UPDATE ia_uploads SET {columns} WHERE id = ?", (*fields.values(), row_id))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fmt(moment: datetime | None) -> str | None:
    return None if moment is None else format_utc(moment)


def _parse(value: str | None) -> datetime | None:
    return parse_utc(value) if value else None


def _game(row: sqlite3.Row) -> Game:
    kw = {c: _parse(row[c]) if c in GAME_TIMES else row[c] for c in GAME_COLS}
    kw["slug"] = kw["slug"] or ""
    kw["game_status_text"] = kw["game_status_text"] or ""
    kw["tip_utc"] = kw["tip_utc"] or parse_utc("1970-01-01T00:00:00Z")
    return Game(**kw)


def _version(row: sqlite3.Row) -> Version:
    kw = {c: row[c] for c in ["id", *VERSION_COLS]}
    kw["kind"] = kw["kind"] or ""
    kw["path"] = kw["path"] or ""
    kw["late_capture"] = int(kw["late_capture"] or 0)
    return Version(**kw)


def _job(row: sqlite3.Row) -> WaybackJob:
    return WaybackJob(**{f.name: row[f.name] for f in fields(WaybackJob)})


def _ia(row: sqlite3.Row) -> IAUpload:
    return IAUpload(**{f.name: row[f.name] for f in fields(IAUpload)})
