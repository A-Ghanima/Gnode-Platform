"""Append-only audit trail. Everything written here is redacted first, so a secret can never end up in the audit table
even if a caller passes it by mistake.

Tamper evidence: each row written through `record()` carries `entry_hash = sha256(prev_hash || canonical fields)`
(migration 0002), forming a hash chain; `verify_chain()` recomputes it. Rows from before the migration and
legacy-imported rows have NULL hashes and are skipped. This detects edits/deletions in the middle of the chain;
it is not a signature — anyone with DB write access could recompute the whole chain, so it complements, not
replaces, file permissions and backups.

Retention: `prune()` deletes rows older than 365 days by default. That is the documented exception to
"append-only": after a prune the first remaining hashed row is the verification anchor (its own hash is still
checked against its stored prev_hash, but the deleted predecessor cannot be). Callers that must keep a longer
trail should export before pruning.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from app.core.permissions import Actor
from app.core.redaction import redact, redact_obj
from app.infrastructure.database.db import Database, Row

log = logging.getLogger("audit")
RESULTS = ("ok", "denied", "failed", "blocked", "info")
MAX_DETAILS_CHARS = 8000
GENESIS_HASH = "0" * 64


def _clip(value: str | None, limit: int = 2000) -> str | None:
    if value is None:
        return None
    value = redact(str(value))
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _pre_cap(value: Any, depth: int = 0) -> Any:
    """Bound details BEFORE redaction/serialisation: a huge string must not make redact() chew on
    megabytes (its patterns are not linear on pathological input), and nesting/items are capped."""
    if isinstance(value, str):
        return value[:4000]
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        return {str(k)[:200]: _pre_cap(v, depth + 1) for k, v in list(value.items())[:100]}
    if isinstance(value, list | tuple):
        return [_pre_cap(v, depth + 1) for v in list(value)[:100]]
    return value


def _details_json(details: dict[str, Any] | None) -> str:
    """Redacted JSON, size-capped. Oversized details are replaced by a valid-JSON truncation marker
    (never a cut string, which would corrupt the JSON)."""
    text = json.dumps(redact_obj(_pre_cap(details or {})), ensure_ascii=False, default=str)
    if len(text) <= MAX_DETAILS_CHARS:
        return text
    return json.dumps({"truncated": True, "original_chars": len(text),
                       "preview": text[: MAX_DETAILS_CHARS // 2]}, ensure_ascii=False)


def _entry_hash(prev_hash: str, fields: list[Any]) -> str:
    canonical = json.dumps([prev_hash, *fields], ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditManager:
    def __init__(self, db: Database, clock: Callable[[], float] = time.time) -> None:
        self.db = db
        self.clock = clock

    async def record(
        self,
        who: Actor | int,
        event_type: str,
        target: str = "",
        *,
        previous: str | None = None,
        requested: str | None = None,
        result: str = "ok",
        duration_ms: int | None = None,
        failure_reason: str | None = None,
        operation_id: int | None = None,
        details: dict[str, Any] | None = None,
        legacy_ref: str | None = None,
        ts: float | None = None,
    ) -> int:
        if result not in RESULTS:
            raise ValueError(f"bad audit result {result!r}")
        user_id, role = (who.user_id, who.role.value) if isinstance(who, Actor) else (int(who), "")
        when = ts if ts is not None else self.clock()
        target_c = _clip(target, 300) or ""
        previous_c, requested_c = _clip(previous), _clip(requested)
        failure_c = _clip(failure_reason, 500)
        details_json = _details_json(details)
        event_c = _clip(event_type, 200) or ""

        def fn(c: sqlite3.Connection) -> int:
            row = c.execute(
                "SELECT entry_hash FROM audit_events WHERE entry_hash IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
            prev_hash = row["entry_hash"] if row else GENESIS_HASH
            fields = [when, user_id, role, operation_id, event_c, target_c, previous_c, requested_c,
                      result, duration_ms, failure_c, details_json, legacy_ref]
            cur = c.execute(
                "INSERT INTO audit_events(ts,user_id,role,operation_id,event_type,target,previous_state,requested_state,"
                "result,duration_ms,failure_reason,details,legacy_ref,prev_hash,entry_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*fields, prev_hash, _entry_hash(prev_hash, fields)),
            )
            return int(cur.lastrowid or 0)

        row_id = await self.db.tx(fn)
        log.info(
            "audit", extra={"fields": {"event_type": event_type, "user_id": user_id, "role": role, "target": target,
                                       "result": result, "operation_id": operation_id}},
        )
        return row_id

    async def record_denied(
        self,
        who: Actor | int,
        event_type: str,
        target: str = "",
        *,
        reason: str | None = None,
        requested: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> int:
        """Audit a denied/blocked attempt (permission denied, confirmation refused, rate limited...).
        Denials are exactly the rows an incident review needs, so callers should use this in their
        PermissionDenied/ConfirmationError handlers instead of only logging. Never raises for a bad
        `who`: unknown users are recorded with their numeric id."""
        return await self.record(who, event_type, target, requested=requested, result="denied",
                                 failure_reason=reason, details=details)

    async def verify_chain(self, limit: int | None = None) -> tuple[bool, int, int | None]:
        """Recompute the hash chain. Returns (ok, hashed_rows_checked, first_bad_row_id).
        NULL-hash rows (pre-migration / legacy import) are skipped; the first hashed row is an anchor
        whose prev_hash is taken as given (it may point at a pruned row)."""
        sql = "SELECT * FROM audit_events WHERE entry_hash IS NOT NULL ORDER BY id"
        rows = await self.db.fetchall(sql + (" LIMIT ?" if limit else ""), (limit,) if limit else ())
        prev: str | None = None
        for r in rows:
            fields = [r["ts"], r["user_id"], r["role"], r["operation_id"], r["event_type"], r["target"],
                      r["previous_state"], r["requested_state"], r["result"], r["duration_ms"],
                      r["failure_reason"], r["details"], r["legacy_ref"]]
            if prev is not None and r["prev_hash"] != prev:
                return False, len(rows), int(r["id"])
            if _entry_hash(r["prev_hash"] or GENESIS_HASH, fields) != r["entry_hash"]:
                return False, len(rows), int(r["id"])
            prev = r["entry_hash"]
        return True, len(rows), None

    async def recent(
        self, limit: int = 20, offset: int = 0, user_id: int | None = None, event_type: str | None = None,
        result: str | None = None,
    ) -> list[Row]:
        where, args = self._filters(user_id, event_type, result)
        return await self.db.fetchall(
            f"SELECT * FROM audit_events {where} ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset)  # nosec B608
        )

    async def count(self, user_id: int | None = None, event_type: str | None = None, result: str | None = None) -> int:
        where, args = self._filters(user_id, event_type, result)
        row = await self.db.fetchone(f"SELECT COUNT(*) AS n FROM audit_events {where}", args)  # nosec B608
        return int(row["n"]) if row else 0

    @staticmethod
    def _filters(user_id: int | None, event_type: str | None, result: str | None) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        args: list[Any] = []
        if user_id is not None:
            clauses.append("user_id=?")
            args.append(user_id)
        if event_type:
            clauses.append("event_type LIKE ?")
            args.append(event_type.replace("%", "") + "%")
        if result:
            clauses.append("result=?")
            args.append(result)
        return ("WHERE " + " AND ".join(clauses) if clauses else ""), tuple(args)

    async def prune(self, keep_days: int = 365) -> int:
        """Delete audit rows older than `keep_days` (default 365; see module docstring for the
        append-only exception and hash-chain anchor semantics)."""
        return await self.db.execute_rowcount("DELETE FROM audit_events WHERE ts < ?", (self.clock() - keep_days * 86400,))

    async def housekeeping(self) -> dict[str, int]:
        return {"audit_events": await self.prune()}
