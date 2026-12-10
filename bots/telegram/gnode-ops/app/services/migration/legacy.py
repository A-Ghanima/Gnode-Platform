"""One-way, idempotent import of the legacy bots' data. See docs/MIGRATION.md.

Guarantees (each has a test):
  * dry-run is the default and writes nothing; `apply` first copies the three source files into a private backup folder
  * sources are opened read-only and are never modified or deleted
  * apply is atomic: all three sources import inside ONE transaction, so a failure midway leaves the database
    untouched (re-run safely). Individual malformed rows do not abort the import: each row is type-validated
    and inserted under a savepoint, bad rows are skipped and counted (`skipped_invalid`) in the report
  * sources are streamed (audit log line by line, tracker tables in batches), never loaded whole;
    state.json is the exception (JSON must be parsed whole)
  * re-running imports nothing twice (every imported row carries a unique `legacy_ref`)
  * SSH / shell history is NOT imported: not as permissions, not as commands, not as audit text (it can contain
    secrets: the real log has a `chpasswd` line). Any audit line mentioning ssh/chpasswd/password assignments/
    key material anywhere in the line (not only at the start) is only counted in the report; tracker
    summaries/logs matching the same patterns are replaced, not imported
  * every free-text field passes through `redact()`
  * legacy Dashboard "admin" users become `admin` (never super_admin: that is controlled by SUPER_ADMIN_IDS), "blocked"
    stays blocked, "pending" stays pending
  * caches (`http_cache`, cached scan results, scan settings) are not imported; the first scan regenerates them
The report contains counts only, never row contents.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from app.core.exceptions import ValidationError
from app.core.redaction import redact
from app.infrastructure.database.db import Database

_AUDIT_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+uid=(\d+)\s+(@\S*)?\s*(.*)$")
# Shell/secret material ANYWHERE in the line, not only a leading "SSH": the legacy formats embed the
# command after "SSH:", "SSH [cwd]:", or free-form prefixes, and secrets hide mid-line.
_SECRET_LINE = re.compile(
    r"(?i)(\bssh\b|chpasswd|\bpasswd\b|authorized_keys|id_(rsa|ed25519|ecdsa|dsa)\b|private[ _-]?key|"
    r"begin [a-z ]*private key|\b(password|passwd|pwd|token|secret|api[_-]?key)\s*[:=]|"
    r"\bexport\s+[a-z0-9_]*(password|token|secret|key)\b|\|\s*(sudo\s+)?(sh|bash)\b|"
    r"\b(curl|wget)\b[^\n]*(-u\s|--user\s|authorization:))"
)
_FIRST_SEEN = "%d %b %Y  %H:%M:%S"
_OP_STATUS = {"success": "success", "failed": "failed", "dry_run": "dry_run", "unhealthy": "failed"}
_USER_ROLE = {"admin": ("admin", "active"), "blocked": ("read_only", "blocked"), "pending": ("read_only", "pending")}
_BATCH = 500


@dataclass(frozen=True)
class LegacyPaths:
    tracker_db: Path | None = None
    dashboard_state: Path | None = None
    dashboard_audit: Path | None = None


@dataclass
class MigrationReport:
    applied: bool = False
    backup_dir: str | None = None
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def bump(self, category: str, key: str, n: int = 1) -> None:
        self.counts.setdefault(category, Counter())[key] += n

    def render(self) -> str:
        lines = [("APPLIED" if self.applied else "DRY RUN (nothing written)")]
        for cat, c in sorted(self.counts.items()):
            lines.append(f"  {cat}: " + ", ".join(f"{k}={v}" for k, v in sorted(c.items())))
        lines += [f"  note: {n}" for n in self.notes]
        if self.backup_dir:
            lines.append(f"  source backup: {self.backup_dir}")
        return "\n".join(lines)


def _ro(path: Path) -> sqlite3.Connection:
    # Percent-escape ?/#/% etc. in the path so they cannot be parsed as URI parameters.
    conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


@contextmanager
def _row_guard(c: sqlite3.Connection, report: MigrationReport, category: str) -> Iterator[list[bool]]:
    """Insert one row under a savepoint: a DB-level failure skips that row instead of aborting the
    whole atomic import. Yields a list-like flag via the context value being mutated by caller pattern:
    use as `with _row_guard(...) as ok: ...; if ok[0]: bump imported`."""
    ok = [True]
    c.execute("SAVEPOINT legacy_row")
    try:
        yield ok
    except sqlite3.Error:
        c.execute("ROLLBACK TO legacy_row")
        ok[0] = False
        report.bump(category, "skipped_invalid")
    finally:
        c.execute("RELEASE legacy_row")


_TRACKER_REQUIRED = {
    "operations": {"id", "unit_id", "status", "started_at"},
    "dismissed": {"group_id", "version_key", "dismissed_at"},
    "notifications": {"key", "kind", "sent_at"},
}


def _check_tracker_schema(path: Path) -> None:
    try:
        conn = _ro(path)
    except sqlite3.DatabaseError as e:
        raise ValidationError(f"tracker_db is not a readable SQLite file: {e}") from e
    try:
        try:
            tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.DatabaseError as e:
            raise ValidationError(f"tracker_db is not a readable SQLite file: {e}") from e
        known = [t for t in _TRACKER_REQUIRED if t in tables]
        if not known:
            raise ValidationError("tracker_db has none of the update-tracker tables (operations, dismissed, notifications): wrong file?")
        for t in known:
            cols = {r["name"] for r in conn.execute(f'PRAGMA table_info("{t}")')}      # t comes from the literal dict above
            missing = _TRACKER_REQUIRED[t] - cols
            if missing:
                raise ValidationError(f"tracker_db table {t!r} lacks column(s) {sorted(missing)}: not an update-tracker database")
    finally:
        conn.close()


class LegacyImporter:
    def __init__(self, db: Database, tz: ZoneInfo, clock: Any = time.time) -> None:
        self.db = db
        self.tz = tz
        self.clock = clock

    # ------------------------------------------------------------------ public
    async def run(self, paths: LegacyPaths, *, apply: bool, backup_root: Path | None = None) -> MigrationReport:
        report = MigrationReport(applied=apply)
        for label, p in (("tracker_db", paths.tracker_db), ("dashboard_state", paths.dashboard_state), ("dashboard_audit", paths.dashboard_audit)):
            if p is not None and not p.is_file():
                raise ValidationError(f"{label}: {p} does not exist")
        if paths.tracker_db:
            _check_tracker_schema(paths.tracker_db)          # refuse a foreign/damaged file before anything is copied or written
        state = self._load_state(paths.dashboard_state) if paths.dashboard_state else None
        if apply:
            if backup_root is None:
                raise ValidationError("apply requires a backup_root for the source copies")
            report.backup_dir = str(self._backup_sources(paths, backup_root))

        def fn(c: sqlite3.Connection) -> None:
            # One transaction for the whole import (apply) / one read pass (dry-run): a failure
            # anywhere rolls back everything, so the report is only ever returned for a complete run.
            if state is not None:
                self._users_and_containers(c, state, report, apply)
            if paths.dashboard_audit:
                self._audit(c, paths.dashboard_audit, report, apply)
            if paths.tracker_db:
                self._tracker(c, paths.tracker_db, report, apply)

        if apply:
            await self.db.tx(fn)
        else:
            await self.db.run(fn)
        return report

    # ------------------------------------------------------------------ source backup
    def _backup_sources(self, paths: LegacyPaths, root: Path) -> Path:
        base = f"legacy-sources-{time.strftime('%Y%m%d-%H%M%S', time.localtime(self.clock()))}"
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        root.chmod(0o700)
        for n in range(100):                                 # never overwrite an earlier source copy, even within the same second
            dest = root / (base if n == 0 else f"{base}-{n}")
            try:
                dest.mkdir(mode=0o700)
                break
            except FileExistsError:
                continue
        else:
            raise ValidationError("could not create a unique folder for the source backup")
        if paths.tracker_db:
            src = _ro(paths.tracker_db)
            out = sqlite3.connect(dest / "tracker.db")
            try:
                src.backup(out)           # consistent even though the live file has a WAL
            finally:
                out.close()
                src.close()
            (dest / "tracker.db").chmod(0o600)
        for p in (paths.dashboard_state, paths.dashboard_audit):
            if p:
                shutil.copy2(p, dest / p.name)
                (dest / p.name).chmod(0o600)
        return dest

    # ------------------------------------------------------------------ dashboard state.json
    def _parse_first_seen(self, raw: str) -> float | None:
        try:
            return datetime.strptime(raw, _FIRST_SEEN).replace(tzinfo=self.tz).timestamp()
        except ValueError:
            return None

    @staticmethod
    def _load_state(path: Path) -> dict[str, Any]:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise ValidationError(f"state.json is not valid JSON: {type(e).__name__}") from e
        return state if isinstance(state, dict) else {}

    def _users_and_containers(self, c: sqlite3.Connection, state: dict[str, Any], report: MigrationReport, apply: bool) -> None:
        users = state.get("users", {}) if isinstance(state.get("users", {}), dict) else {}
        first_seen = state.get("first_seen", {}) if isinstance(state.get("first_seen", {}), dict) else {}
        restarts = state.get("restart_counts", {}) if isinstance(state.get("restart_counts", {}), dict) else {}
        now = self.clock()
        known_roles = {r["name"] for r in c.execute("SELECT name FROM roles")}
        for key, u in users.items():
            if (not str(key).isdigit() or not isinstance(u, dict) or u.get("role") not in _USER_ROLE
                    or not isinstance(u.get("username", ""), str) or not isinstance(u.get("name", ""), str)):
                report.bump("users", "skipped_invalid")
                continue
            uid = int(key)
            role, status = _USER_ROLE[u["role"]]
            if role not in known_roles:
                report.bump("users", "skipped_invalid")       # roles not synced yet: skip, don't abort the import
                continue
            if c.execute("SELECT 1 FROM users WHERE telegram_id=?", (uid,)).fetchone():
                report.bump("users", "already_present")      # includes bootstrap super admins: never downgraded
                continue
            if not apply:
                report.bump("users", "would_import")
                continue
            with _row_guard(c, report, "users") as ok:
                c.execute(
                    "INSERT INTO users(telegram_id, username, display_name, role, status, language, created_at, legacy_ref) "
                    "VALUES (?,?,?,?,?, 'en', ?, ?)",
                    (uid, redact(u.get("username", "").lstrip("@"))[:64], redact(u.get("name", ""))[:128],
                     role, status, now, f"dashboard:user:{uid}"))
            if ok[0]:
                report.bump("users", "imported")
        for name, raw in first_seen.items():
            ts = self._parse_first_seen(raw) if isinstance(raw, str) else None
            if ts is None or not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
                report.bump("containers", "skipped_invalid")
                continue
            if c.execute("SELECT 1 FROM containers WHERE name=?", (name,)).fetchone():
                report.bump("containers", "already_present")
                continue
            if not apply:
                report.bump("containers", "would_import")
                continue
            rc = restarts.get(name, 0)
            with _row_guard(c, report, "containers") as ok:
                c.execute("INSERT INTO containers(name, first_seen, last_seen, restart_count) VALUES (?,?,?,?)",
                          (name, ts, ts, rc if _is_int(rc) and rc >= 0 else 0))
            if ok[0]:
                report.bump("containers", "imported")

    # ------------------------------------------------------------------ dashboard audit.log
    def _audit(self, c: sqlite3.Connection, path: Path, report: MigrationReport, apply: bool) -> None:
        seen: Counter[str] = Counter()
        with path.open(encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:                              # streamed, not read whole
                raw = raw_line.rstrip("\r\n")
                if not raw.strip():
                    continue
                m = _AUDIT_LINE.match(raw)
                if not m:
                    report.bump("audit", "skipped_unparsable")
                    continue
                try:
                    ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=self.tz).timestamp()
                except ValueError:
                    report.bump("audit", "skipped_unparsable")
                    continue
                uid, message = int(m.group(2)), m.group(4).strip()
                ref_base = _sha(raw)
                seen[ref_base] += 1
                ref = f"dashboard:audit:{ref_base}:{seen[ref_base]}"
                if _SECRET_LINE.search(message):
                    # Shell history / secret material anywhere in the line. Not imported at all: it can
                    # contain secrets and must never be mistaken for an allow-list. Counted only.
                    report.bump("audit", "ssh_lines_not_imported")
                    continue
                verb = (message.split(" ", 1)[0].rstrip(":") or "event").lower()[:40]
                details = {"message": redact(message)[:500], "source": "dashboard"}
                report.bump("audit", "other_lines")
                if c.execute("SELECT 1 FROM audit_events WHERE legacy_ref=?", (ref,)).fetchone():
                    report.bump("audit", "already_present")
                    continue
                if not apply:
                    report.bump("audit", "would_import")
                    continue
                with _row_guard(c, report, "audit") as ok:
                    c.execute(
                        "INSERT INTO audit_events(ts,user_id,role,event_type,target,result,details,legacy_ref) VALUES (?,?,?,?,?,?,?,?)",
                        (ts, uid, "", f"legacy.{re.sub(r'[^a-z0-9_]', '_', verb)}", "", "info",
                         json.dumps(details, ensure_ascii=False), ref))
                if ok[0]:
                    report.bump("audit", "imported")

    # ------------------------------------------------------------------ update-tracker tracker.db
    def _tracker(self, c: sqlite3.Connection, path: Path, report: MigrationReport, apply: bool) -> None:
        src = _ro(path)
        try:
            tables = {r["name"] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "operations" in tables:
                cur = src.execute("SELECT * FROM operations ORDER BY id")
                while batch := cur.fetchmany(_BATCH):
                    for row in batch:
                        self._tracker_op(c, dict(row), report, apply)
            if "dismissed" in tables:
                cur = src.execute("SELECT * FROM dismissed")
                while batch := cur.fetchmany(_BATCH):
                    for row in batch:
                        self._tracker_dismissed(c, dict(row), report, apply)
            if "notifications" in tables:
                cur = src.execute("SELECT * FROM notifications")
                while batch := cur.fetchmany(_BATCH):
                    for row in batch:
                        self._tracker_notif(c, dict(row), report, apply)
            for cache in ("http_cache", "services", "settings"):
                if cache in tables:
                    report.bump("not_imported_regenerated_by_first_scan", cache, src.execute(f'SELECT COUNT(*) FROM "{cache}"').fetchone()[0])  # nosec B608
        finally:
            src.close()

    @staticmethod
    def _clean_text(v: Any, limit: int) -> str | None:
        """Redacted optional text, or None if the value is the wrong type. Shell/secret-looking
        content is replaced wholesale rather than imported."""
        if v is None:
            return ""
        if not isinstance(v, str):
            return None
        if _SECRET_LINE.search(v):
            return "[not imported: possible shell/secret content]"
        return redact(v)[:limit]

    def _tracker_op(self, c: sqlite3.Connection, o: dict[str, Any], report: MigrationReport, apply: bool) -> None:
        if not _is_int(o.get("id")) or not isinstance(o.get("unit_id"), str) or not o["unit_id"] or not _is_num(o.get("started_at")):
            report.bump("update_operations", "skipped_invalid")
            return
        ref = f"tracker:op:{o['id']}"
        if c.execute("SELECT 1 FROM operations WHERE legacy_ref=?", (ref,)).fetchone():
            report.bump("update_operations", "already_present")
            return
        status = _OP_STATUS.get(o["status"]) if isinstance(o.get("status"), str) else None
        if status is None:
            report.bump("update_operations", "skipped_unknown_status" if isinstance(o.get("status"), str) else "skipped_invalid")
            return
        finished = o.get("finished_at")
        user_id = o.get("user_id")
        summary = self._clean_text(o.get("summary"), 1000)
        log_text = self._clean_text(o.get("log"), 20000)
        from_v = self._clean_text(o.get("from_version"), 500)
        to_v = self._clean_text(o.get("to_version"), 500)
        if (finished is not None and not _is_num(finished)) or (user_id is not None and not _is_int(user_id)) \
                or summary is None or log_text is None or from_v is None or to_v is None:
            report.bump("update_operations", "skipped_invalid")
            return
        if not apply:
            report.bump("update_operations", "would_import")
            return
        if o["status"] == "unhealthy":
            summary = ("[legacy status: unhealthy] " + summary).strip()
        with _row_guard(c, report, "update_operations") as ok:
            cur = c.execute(
                "INSERT INTO operations(kind,target,status,requested_by,role,dry_run,previous_state,requested_state,started_at,finished_at,"
                "summary,log,legacy_ref) VALUES ('update',?,?,?,?,?,?,?,?,?,?,?,?)",
                (o["unit_id"], status, user_id or 0, "", int(bool(o.get("dry_run"))),
                 from_v, to_v, float(o["started_at"]), None if finished is None else float(finished),
                 summary, log_text, ref))
            c.execute("INSERT INTO update_operations(operation_id, group_id, from_version, to_version) VALUES (?,?,?,?)",
                      (cur.lastrowid, o["unit_id"], from_v, to_v))
        if ok[0]:
            report.bump("update_operations", "imported")

    def _tracker_dismissed(self, c: sqlite3.Connection, d: dict[str, Any], report: MigrationReport, apply: bool) -> None:
        if not isinstance(d.get("group_id"), str) or not d["group_id"] \
                or not isinstance(d.get("version_key"), str) or not d["version_key"] or not _is_num(d.get("dismissed_at")):
            report.bump("dismissed_updates", "skipped_invalid")
            return
        if c.execute("SELECT 1 FROM dismissed_updates WHERE group_id=? AND version_key=?", (d["group_id"], d["version_key"])).fetchone():
            report.bump("dismissed_updates", "already_present")
            return
        if not apply:
            report.bump("dismissed_updates", "would_import")
            return
        with _row_guard(c, report, "dismissed_updates") as ok:
            c.execute("INSERT INTO dismissed_updates(group_id, version_key, dismissed_at) VALUES (?,?,?)",
                      (d["group_id"], d["version_key"], float(d["dismissed_at"])))
        if ok[0]:
            report.bump("dismissed_updates", "imported")

    def _tracker_notif(self, c: sqlite3.Connection, n: dict[str, Any], report: MigrationReport, apply: bool) -> None:
        if not isinstance(n.get("key"), str) or not n["key"] or not isinstance(n.get("kind"), str) \
                or not _is_num(n.get("sent_at")) or _SECRET_LINE.search(n["key"]):
            report.bump("notification_history", "skipped_invalid")
            return
        ref = f"tracker:notif:{n['key']}"
        if c.execute("SELECT 1 FROM notifications WHERE legacy_ref=?", (ref,)).fetchone():
            report.bump("notification_history", "already_present")
            return
        if not apply:
            report.bump("notification_history", "would_import")
            return
        sev = "error" if n["kind"] == "failure" else "info"
        with _row_guard(c, report, "notification_history") as ok:
            c.execute(
                "INSERT INTO notifications(fingerprint,category,severity,title,body,status,created_at,due_at,sent_at,legacy_ref) "
                "VALUES (?,?,?,?,?, 'sent', ?, ?, ?, ?)",
                (redact(n["key"])[:200], f"update.{n['kind']}"[:100], sev, redact(n["key"])[:200], "",
                 float(n["sent_at"]), float(n["sent_at"]), float(n["sent_at"]), ref))
        if ok[0]:
            report.bump("notification_history", "imported")
