"""SQLite persistence (stdlib sqlite3; queries are tiny so they run inline)."""
import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS services(item_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, checked_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dismissed(group_id TEXT NOT NULL, version_key TEXT NOT NULL, dismissed_at REAL NOT NULL, PRIMARY KEY(group_id, version_key));
CREATE TABLE IF NOT EXISTS notifications(key TEXT PRIMARY KEY, kind TEXT NOT NULL, group_id TEXT, version_key TEXT, sent_at REAL NOT NULL, message_id INTEGER);
CREATE TABLE IF NOT EXISTS operations(id INTEGER PRIMARY KEY AUTOINCREMENT, unit_id TEXT NOT NULL, name TEXT NOT NULL, from_version TEXT, to_version TEXT, started_at REAL NOT NULL, finished_at REAL, status TEXT NOT NULL, dry_run INTEGER NOT NULL DEFAULT 0, user_id INTEGER, summary TEXT, log TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS http_cache(key TEXT PRIMARY KEY, etag TEXT, body TEXT NOT NULL, fetched_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


class DB:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.executescript(SCHEMA)

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    # settings
    def get_setting(self, k, default=None):
        r = self.q("SELECT v FROM settings WHERE k=?", (k,))
        return r[0]["v"] if r else default

    def set_setting(self, k, v):
        self.x("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    # http cache
    def cache_get(self, key):
        r = self.q("SELECT etag, body, fetched_at FROM http_cache WHERE key=?", (key,))
        if not r:
            return None
        r = r[0]
        r["body"] = json.loads(r["body"])
        return r

    def cache_put(self, key, etag, body):
        self.x("INSERT INTO http_cache(key,etag,body,fetched_at) VALUES(?,?,?,?) "
               "ON CONFLICT(key) DO UPDATE SET etag=excluded.etag, body=excluded.body, fetched_at=excluded.fetched_at",
               (key, etag, json.dumps(body), time.time()))

    def cache_touch(self, key):
        self.x("UPDATE http_cache SET fetched_at=? WHERE key=?", (time.time(), key))

    # services
    def upsert_service(self, row):
        self.x("INSERT INTO services(item_id,group_id,status,data,checked_at) VALUES(?,?,?,?,?) "
               "ON CONFLICT(item_id) DO UPDATE SET group_id=excluded.group_id, status=excluded.status, "
               "data=excluded.data, checked_at=excluded.checked_at",
               (row["item_id"], row["group"], row["status"], json.dumps(row, default=str), row["checked_at"]))

    def services(self):
        return [json.loads(r["data"]) for r in self.q("SELECT data FROM services")]

    # dismissals
    def dismiss(self, group_id, version_key):
        self.x("INSERT OR REPLACE INTO dismissed(group_id,version_key,dismissed_at) VALUES(?,?,?)",
               (group_id, version_key, time.time()))

    def dismissed_set(self):
        return {(r["group_id"], r["version_key"]) for r in self.q("SELECT group_id, version_key FROM dismissed")}

    def clear_dismissed(self):
        self.x("DELETE FROM dismissed")

    # notifications
    def notif_seen(self, key, within=None):
        r = self.q("SELECT sent_at FROM notifications WHERE key=?", (key,))
        if not r:
            return False
        return True if within is None else (time.time() - r[0]["sent_at"] < within)

    def notif_mark(self, key, kind, group_id=None, version_key=None, message_id=None):
        self.x("INSERT OR REPLACE INTO notifications(key,kind,group_id,version_key,sent_at,message_id) VALUES(?,?,?,?,?,?)",
               (key, kind, group_id, version_key, time.time(), message_id))

    # operations
    def op_start(self, unit_id, name, from_v, to_v, dry, user_id):
        return self.x("INSERT INTO operations(unit_id,name,from_version,to_version,started_at,status,dry_run,user_id) "
                      "VALUES(?,?,?,?,?,'running',?,?)", (unit_id, name, from_v, to_v, time.time(), int(dry), user_id))

    def op_log(self, op_id, line):
        stamp = time.strftime("%H:%M:%S", time.gmtime())
        self.x("UPDATE operations SET log = substr(log || ? || char(10), -20000) WHERE id=?", (f"{stamp} {line}", op_id))

    def op_finish(self, op_id, status, summary):
        self.x("UPDATE operations SET status=?, summary=?, finished_at=? WHERE id=?", (status, summary, time.time(), op_id))

    def ops_recent(self, n=10):
        return self.q("SELECT id,unit_id,name,from_version,to_version,started_at,status,dry_run,summary FROM operations ORDER BY id DESC LIMIT ?", (n,))

    def op_get(self, op_id):
        r = self.q("SELECT * FROM operations WHERE id=?", (op_id,))
        return r[0] if r else None

    def mark_stale_ops(self):
        self.x("UPDATE operations SET status='interrupted', finished_at=?, summary='Bot restarted while this operation was running; verify the container state manually.' WHERE status='running'", (time.time(),))
