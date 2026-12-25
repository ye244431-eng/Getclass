from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

from .config import CourseTarget
from .eams import CourseRow


RESERVED_SELECTION_STATUSES = frozenset(
    {
        "SELECTION_PENDING",
        "SELECTION_SUBMITTING",
        "SELECTION_SUBMITTED",
        "SELECTION_OUTCOME_UNKNOWN",
        "SELECTION_UNVERIFIED",
        "VERIFICATION_REQUIRED",
        "SELECTION_SUCCESS",
    }
)
INCOMPLETE_SELECTION_STATUSES = RESERVED_SELECTION_STATUSES - {"SELECTION_SUCCESS"}


@dataclass(frozen=True)
class StatusRecord:
    course_serial: str
    status: str
    selected: int | None
    capacity: int | None
    detail: str


@dataclass(frozen=True)
class SelectionAttempt:
    id: int
    course_serial: str
    attempted_at: str
    updated_at: str
    status: str
    detail: str
    attempt_count: int = 1
    cooldown_until: str | None = None
    failure_code: str = ""


class StatusStore:
    def __init__(self, path: Path) -> None:
        self.quota_policy = "conservative"
        self.quota_grace_seconds = 30.0
        self._connection = sqlite3.connect(path)
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA busy_timeout=5000")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS status_history (
                id INTEGER PRIMARY KEY,
                observed_at TEXT NOT NULL,
                course_serial TEXT NOT NULL,
                status TEXT NOT NULL,
                selected_count INTEGER,
                capacity INTEGER,
                detail TEXT NOT NULL
            )
            """
        )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS current_status (
                course_serial TEXT PRIMARY KEY,
                observed_at TEXT NOT NULL,
                status TEXT NOT NULL,
                selected_count INTEGER,
                capacity INTEGER,
                detail TEXT NOT NULL
            )
            """
        )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS selection_attempts (
                id INTEGER PRIMARY KEY,
                course_serial TEXT NOT NULL,
                attempted_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL
            )
            """
        )
        # Additive migrations keep existing status databases usable.
        columns = {row[1] for row in self._connection.execute("PRAGMA table_info(selection_attempts)")}
        if "attempt_count" not in columns:
            self._connection.execute("ALTER TABLE selection_attempts ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 1")
        if "cooldown_until" not in columns:
            self._connection.execute("ALTER TABLE selection_attempts ADD COLUMN cooldown_until TEXT")
        if "failure_code" not in columns:
            self._connection.execute("ALTER TABLE selection_attempts ADD COLUMN failure_code TEXT NOT NULL DEFAULT ''")
        self._connection.execute("CREATE TABLE IF NOT EXISTS target_state (course_serial TEXT PRIMARY KEY, last_non_open_at TEXT)")
        self._connection.execute("CREATE TABLE IF NOT EXISTS notification_state (event TEXT, course_serial TEXT, sent_at TEXT, PRIMARY KEY(event, course_serial))")
        self._connection.execute("PRAGMA wal_autocheckpoint=1000")
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_selection_attempts_course ON selection_attempts (course_serial, id DESC)"
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_status_history_observed ON status_history (observed_at)"
        )
        self._connection.commit()
        self._read_connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        self._read_connection.execute("PRAGMA busy_timeout=5000")

    @staticmethod
    def build_records(targets: tuple[CourseTarget, ...], rows: list[CourseRow], detail: str = "") -> list[StatusRecord]:
        by_serial = {row.course_serial: row for row in rows}
        records: list[StatusRecord] = []
        for target in targets:
            if not target.enabled:
                continue
            row = by_serial.get(target.course_serial)
            if row is None:
                record = StatusRecord(target.course_serial, "NOT_FOUND", None, None, detail or "Course serial not found in the current list.")
            elif not row.counts_known:
                record = StatusRecord(row.course_serial, "UNKNOWN", None, None, "实时人数缺失，等待下次查询。")
            elif row.available:
                record = StatusRecord(row.course_serial, "OPEN", row.selected, row.capacity, row.course_name)
            else:
                record = StatusRecord(row.course_serial, "FULL", row.selected, row.capacity, row.course_name)
            records.append(record)
        return records

    def record_check(self, targets: tuple[CourseTarget, ...], rows: list[CourseRow], detail: str = "") -> list[StatusRecord]:
        records = self.build_records(targets, rows, detail)
        self.record_observations(records)
        return records

    def record_observations(self, records: list[StatusRecord]) -> None:
        self._record_observations(datetime.now(timezone.utc).isoformat(), records)

    def record_unavailable(self, targets: tuple[CourseTarget, ...], status: str, detail: str) -> list[StatusRecord]:
        records = [StatusRecord(target.course_serial, status, None, None, detail) for target in targets if target.enabled]
        observed_at = datetime.now(timezone.utc).isoformat()
        self._record_observations(observed_at, records)
        return records

    def _record_observations(self, observed_at: str, records: list[StatusRecord]) -> None:
        try:
            self._connection.executemany(
                "INSERT INTO target_state VALUES (?, ?) ON CONFLICT(course_serial) DO UPDATE SET last_non_open_at=excluded.last_non_open_at",
                [(record.course_serial, observed_at) for record in records if record.status in {"FULL", "NOT_FOUND"}],
            )
            existing = {
                row[0]: row[1:]
                for row in self._connection.execute(
                    "SELECT course_serial, status, selected_count, capacity, detail FROM current_status"
                )
            }
            changed = [
                record
                for record in records
                if existing.get(record.course_serial) != (record.status, record.selected, record.capacity, record.detail)
            ]
            if changed:
                self._connection.executemany(
                    "INSERT INTO status_history (observed_at, course_serial, status, selected_count, capacity, detail) VALUES (?, ?, ?, ?, ?, ?)",
                    [(observed_at, record.course_serial, record.status, record.selected, record.capacity, record.detail) for record in changed],
                )
            self._connection.executemany(
                """
                INSERT INTO current_status (course_serial, observed_at, status, selected_count, capacity, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(course_serial) DO UPDATE SET
                    observed_at = excluded.observed_at,
                    status = excluded.status,
                    selected_count = excluded.selected_count,
                    capacity = excluded.capacity,
                    detail = excluded.detail
                """,
                [(record.course_serial, observed_at, record.status, record.selected, record.capacity, record.detail) for record in records],
            )
            self._connection.commit()
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise

    def record_event(self, course_serial: str, status: str, detail: str) -> StatusRecord:
        record = StatusRecord(course_serial, status, None, None, detail)
        try:
            self._connection.execute(
                "INSERT INTO status_history (observed_at, course_serial, status, selected_count, capacity, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), record.course_serial, record.status, None, None, record.detail),
            )
            self._connection.commit()
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise
        return record

    def recent_history(
        self,
        limit: int = 100,
        course_serial: str | None = None,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        """Return recent observations for the local dashboard without exposing SQL details.

        ``course_serial`` filters the timeline for one teaching class and ``offset``
        backs the dashboard's "load more" button. Defaults keep the previous behaviour.
        """
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        serial = (course_serial or "").strip()
        where = "WHERE course_serial = ?" if serial else ""
        filters: tuple[object, ...] = (serial,) if serial else ()
        rows = self._read_connection.execute(
            f"""
            SELECT observed_at, course_serial, status, selected_count, capacity, detail
            FROM status_history
            {where}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (*filters, safe_limit, safe_offset),
        ).fetchall()
        return [
            {
                "observed_at": row[0],
                "course_serial": row[1],
                "status": row[2],
                "selected": row[3],
                "capacity": row[4],
                "detail": row[5],
            }
            for row in rows
        ]

    def count_history(self, course_serial: str | None = None) -> int:
        """Count stored observations, optionally limited to one teaching class."""
        serial = (course_serial or "").strip()
        if serial:
            row = self._read_connection.execute(
                "SELECT COUNT(*) FROM status_history WHERE course_serial = ?", (serial,)
            ).fetchone()
        else:
            row = self._read_connection.execute("SELECT COUNT(*) FROM status_history").fetchone()
        return int(row[0]) if row else 0

    def selection_reservation_summary(
        self,
        max_successes: int,
        eligible_course_serials: tuple[str, ...] | None = None,
    ) -> dict[str, int]:
        reserved = len(self._occupied_serials(eligible_course_serials))
        succeeded = self.successful_selection_count(eligible_course_serials)
        return {
            "successful": succeeded,
            "reserved": max(0, reserved - succeeded),
            "available": max(0, max_successes - reserved),
        }

    def incomplete_selection_attempts(self) -> list[SelectionAttempt]:
        placeholders = ", ".join("?" for _ in INCOMPLETE_SELECTION_STATUSES)
        rows = self._connection.execute(
            f"SELECT id, course_serial, attempted_at, updated_at, status, detail, attempt_count, cooldown_until, failure_code "
            f"FROM selection_attempts WHERE status IN ({placeholders}) ORDER BY id",
            tuple(INCOMPLETE_SELECTION_STATUSES),
        ).fetchall()
        return [SelectionAttempt(*row) for row in rows]

    def reserve_selection_attempt(
        self,
        course_serial: str,
        max_successes: int,
        detail: str = "Preparing one selection request.",
        eligible_course_serials: tuple[str, ...] | None = None,
    ) -> SelectionAttempt | None:
        placeholders = ", ".join("?" for _ in RESERVED_SELECTION_STATUSES)
        if eligible_course_serials is not None and course_serial not in eligible_course_serials:
            return None
        now = datetime.now(timezone.utc).isoformat()
        try:
            if self._connection.in_transaction:
                self._connection.rollback()
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self._connection.execute(
                f"SELECT 1 FROM selection_attempts WHERE course_serial = ? AND status IN ({placeholders}) LIMIT 1",
                (course_serial, *RESERVED_SELECTION_STATUSES),
            ).fetchone()
            if existing is not None or len(self._occupied_serials(eligible_course_serials)) >= max_successes:
                self._connection.rollback()
                return None
            cursor = self._connection.execute(
                "INSERT INTO selection_attempts (course_serial, attempted_at, updated_at, status, detail) VALUES (?, ?, ?, ?, ?)",
                (course_serial, now, now, "SELECTION_PENDING", detail),
            )
            self._connection.commit()
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise
        return SelectionAttempt(int(cursor.lastrowid), course_serial, now, now, "SELECTION_PENDING", detail)

    def begin_selection_attempt(self, course_serial: str, detail: str = "Preparing one selection request.") -> SelectionAttempt:
        attempt = self.reserve_selection_attempt(course_serial, 99, detail)
        if attempt is None:
            raise ValueError(f"A selection attempt is already reserved for {course_serial}.")
        return attempt

    def update_selection_attempt(self, attempt_id: int, status: str, detail: str) -> SelectionAttempt:
        updated_at = datetime.now(timezone.utc).isoformat()
        try:
            self._connection.execute(
                "UPDATE selection_attempts SET updated_at = ?, status = ?, detail = ? WHERE id = ?",
                (updated_at, status, detail, attempt_id),
            )
            self._connection.commit()
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise
        row = self._connection.execute(
            "SELECT id, course_serial, attempted_at, updated_at, status, detail, attempt_count, cooldown_until, failure_code FROM selection_attempts WHERE id = ?",
            (attempt_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Selection attempt not found: {attempt_id}")
        return SelectionAttempt(*row)

    def latest_selection_attempt(self, course_serial: str) -> SelectionAttempt | None:
        row = self._connection.execute(
            """
            SELECT id, course_serial, attempted_at, updated_at, status, detail, attempt_count, cooldown_until, failure_code
            FROM selection_attempts
            WHERE course_serial = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (course_serial,),
        ).fetchone()
        return SelectionAttempt(*row) if row is not None else None

    def successful_selection_count(self, eligible_course_serials: tuple[str, ...] | None = None) -> int:
        eligible = tuple(dict.fromkeys(eligible_course_serials or ()))
        eligible_sql = ""
        params: tuple[str, ...] = ()
        if eligible_course_serials is not None:
            if not eligible:
                return 0
            eligible_sql = f" AND course_serial IN ({', '.join('?' for _ in eligible)})"
            params = eligible
        row = self._connection.execute(
            f"SELECT COUNT(DISTINCT course_serial) FROM selection_attempts "
            f"WHERE status = 'SELECTION_SUCCESS'{eligible_sql}",
            params,
        ).fetchone()
        return int(row[0] or 0)

    def recent_selection_attempts(self, limit: int = 100) -> list[dict[str, object]]:
        safe_limit = max(1, min(int(limit), 500))
        rows = self._read_connection.execute(
            """
            SELECT id, course_serial, attempted_at, updated_at, status, detail, attempt_count, cooldown_until, failure_code
            FROM selection_attempts
            ORDER BY id DESC
            LIMIT ?
            """,
            (safe_limit,),
        ).fetchall()
        return [
            {
                "id": row[0],
                "course_serial": row[1],
                "attempted_at": row[2],
                "updated_at": row[3],
                "status": row[4],
                "detail": row[5],
                "attempt_count": row[6],
                "cooldown_until": row[7],
                "failure_code": row[8],
            }
            for row in rows
        ]

    def auto_attempt_blocked(self, course_serial: str) -> bool:
        return self.auto_decision(course_serial) == "blocked"

    def auto_decision(self, course_serial: str) -> str:
        """Allow one cooled-down recovery per uninterrupted opening, even across restarts."""
        attempt = self.latest_selection_attempt(course_serial)
        if attempt is None:
            return "new"
        if attempt.status in RESERVED_SELECTION_STATUSES:
            return "blocked"
        if attempt.failure_code in {"TIME_CONFLICT", "CREDIT_LIMIT", "NOT_ELIGIBLE", "WINDOW_CLOSED"}:
            return "blocked"
        if attempt.cooldown_until and attempt.cooldown_until > datetime.now(timezone.utc).isoformat():
            return "blocked"
        observed = self._connection.execute("SELECT last_non_open_at FROM target_state WHERE course_serial=?", (course_serial,)).fetchone()
        last_closed = observed[0] if observed else self._connection.execute(
            "SELECT MAX(observed_at) FROM status_history WHERE course_serial=? AND status IN ('FULL','NOT_FOUND')",
            (course_serial,),
        ).fetchone()[0]
        if last_closed and last_closed > attempt.attempted_at:
            return "new"
        if (attempt.status == "SELECTION_FAILED" and attempt.cooldown_until
                and attempt.failure_code in {"NOT_OPEN_YET", "RATE_LIMITED", "TRANSIENT"}):
            prior = self._connection.execute(
                "SELECT attempted_at FROM selection_attempts WHERE course_serial=? AND id<? ORDER BY id DESC LIMIT 1",
                (course_serial, attempt.id),
            ).fetchone()
            if not prior or (last_closed and last_closed > prior[0]):
                return "recover"
        return "blocked"

    def reserved_serials(self) -> set[str]:
        """Include unresolved requests for timetable/credit checks regardless of quota policy."""
        placeholders = ",".join("?" for _ in RESERVED_SELECTION_STATUSES)
        return {row[0] for row in self._connection.execute(
            f"SELECT DISTINCT course_serial FROM selection_attempts WHERE status IN ({placeholders})",
            tuple(RESERVED_SELECTION_STATUSES),
        )}

    def _occupied_serials(self, eligible: tuple[str, ...] | None = None) -> set[str]:
        occupied = set()
        now = datetime.now(timezone.utc)
        placeholders = ",".join("?" for _ in RESERVED_SELECTION_STATUSES)
        rows = self._connection.execute(
            f"SELECT course_serial, status, attempted_at FROM selection_attempts WHERE status IN ({placeholders})",
            tuple(RESERVED_SELECTION_STATUSES),
        )
        for serial, status, attempted_at in rows:
            if eligible is not None and serial not in eligible:
                continue
            if status not in RESERVED_SELECTION_STATUSES:
                continue
            # Requests in flight always occupy capacity, even in optimistic mode.
            if status in {"SELECTION_UNVERIFIED", "SELECTION_OUTCOME_UNKNOWN", "VERIFICATION_REQUIRED"}:
                if self.quota_policy == "optimistic":
                    continue
                if self.quota_policy == "hybrid" and (now - datetime.fromisoformat(attempted_at)).total_seconds() >= self.quota_grace_seconds:
                    continue
            occupied.add(serial)
        return occupied

    def set_attempt_metadata(self, attempt_id: int, *, failure_code: str = "", attempt_count: int | None = None, cooldown_seconds: float = 0) -> None:
        until = (datetime.now(timezone.utc) + timedelta(seconds=cooldown_seconds)).isoformat() if cooldown_seconds else None
        try:
            self._connection.execute("UPDATE selection_attempts SET failure_code=?, attempt_count=COALESCE(?,attempt_count), cooldown_until=? WHERE id=?",
                                     (failure_code, attempt_count, until, attempt_id))
            self._connection.commit()
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise

    def abandon_attempt(self, course_serial: str) -> SelectionAttempt:
        attempt = self.latest_selection_attempt(course_serial)
        if attempt is None or attempt.status not in INCOMPLETE_SELECTION_STATUSES:
            raise ValueError("Only an unresolved selection attempt can be abandoned.")
        if attempt.status in {"SELECTION_PENDING", "SELECTION_SUBMITTING", "SELECTION_SUBMITTED"}:
            raise ValueError("Wait until the in-flight request and verification finish.")
        self.record_event(course_serial, "SELECTION_ABANDONED", "User confirmed abandoning the unresolved reservation.")
        return self.update_selection_attempt(attempt.id, "SELECTION_ABANDONED", "User released the unresolved local reservation.")

    def notification_due(self, event: str, serial: str, dedup_seconds: float) -> bool:
        now = datetime.now(timezone.utc)
        row = self._connection.execute("SELECT sent_at FROM notification_state WHERE event=? AND course_serial=?", (event, serial)).fetchone()
        if row and (now - datetime.fromisoformat(row[0])).total_seconds() < dedup_seconds:
            return False
        try:
            self._connection.execute("INSERT INTO notification_state VALUES (?, ?, ?) ON CONFLICT(event,course_serial) DO UPDATE SET sent_at=excluded.sent_at", (event, serial, now.isoformat()))
            self._connection.commit()
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise
        return True

    def recover_inflight_attempts(self) -> int:
        """Downgrade attempts left in-flight by a previous abrupt process exit so they can be verified or released."""
        now = datetime.now(timezone.utc).isoformat()
        inflight = ("SELECTION_PENDING", "SELECTION_SUBMITTING", "SELECTION_SUBMITTED")
        placeholders = ", ".join("?" for _ in inflight)
        try:
            cursor = self._connection.execute(
                f"UPDATE selection_attempts "
                f"SET updated_at = ?, status = 'SELECTION_UNVERIFIED', "
                f"failure_code = CASE WHEN failure_code = '' THEN 'OUTCOME_UNKNOWN' ELSE failure_code END, "
                f"detail = '上次程序退出时提交或核实尚未结束，请先核实再决定是否重试。' "
                f"WHERE status IN ({placeholders})",
                (now, *inflight),
            )
            self._connection.commit()
            return cursor.rowcount
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise

    def cleanup_history(self, retention_days: int) -> int:
        cutoff = datetime.now(timezone.utc).timestamp() - max(1, retention_days) * 86400
        cutoff_text = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
        try:
            cursor = self._connection.execute("DELETE FROM status_history WHERE observed_at < ?", (cutoff_text,))
            placeholders = ", ".join("?" for _ in RESERVED_SELECTION_STATUSES)
            self._connection.execute(
                f"DELETE FROM selection_attempts WHERE updated_at < ? AND status NOT IN ({placeholders})",
                (cutoff_text, *RESERVED_SELECTION_STATUSES),
            )
            self._connection.commit()
        except Exception:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise
        return cursor.rowcount

    def close(self) -> None:
        self._read_connection.close()
        self._connection.close()
