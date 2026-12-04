"""Small SQLite store so buttons, counters and limits survive restarts."""
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path


class Store:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS pending(
                id TEXT PRIMARY KEY, kind TEXT, payload TEXT, expires REAL);
            CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, value INTEGER);
            CREATE TABLE IF NOT EXISTS audit(ts REAL, event TEXT, detail TEXT);
            """
        )

    def _run(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    # Pending actions: a button carries only a random id; the real payload stays here.
    def add(self, kind: str, payload: dict, ttl: float) -> str:
        key = secrets.token_urlsafe(12)
        self._run(
            "INSERT INTO pending VALUES(?,?,?,?)",
            (key, kind, json.dumps(payload), time.time() + ttl),
        )
        return key

    def get(self, key: str, kind: str) -> dict | None:
        rows = self._run(
            "SELECT payload FROM pending WHERE id=? AND kind=? AND expires>?",
            (key, kind, time.time()),
        )
        return json.loads(rows[0][0]) if rows else None

    def take(self, key: str, kind: str) -> dict | None:
        """Atomically consume an action so a double tap can never run it twice."""
        rows = self._run(
            "DELETE FROM pending WHERE id=? AND kind=? AND expires>? RETURNING payload",
            (key, kind, time.time()),
        )
        return json.loads(rows[0][0]) if rows else None

    def update(self, key: str, payload: dict) -> None:
        self._run("UPDATE pending SET payload=? WHERE id=?", (json.dumps(payload), key))

    def drop_from_bulk(self, message_id: str) -> None:
        """An email you handled yourself leaves every pending 'trash these' list."""
        for key, payload in self._run("SELECT id,payload FROM pending WHERE kind='bulk'"):
            data = json.loads(payload)
            if message_id in data["ids"]:
                data["ids"].remove(message_id)
                self.update(key, data)

    def bump(self, name: str) -> int:
        return self._run(
            "INSERT INTO counters VALUES(?,1) ON CONFLICT(name) DO UPDATE SET value=value+1 "
            "RETURNING value",
            (name,),
        )[0][0]

    def use_quota(self, name: str, day: str, limit: int) -> bool:
        key = f"quota:{name}:{day}"
        rows = self._run("SELECT value FROM counters WHERE name=?", (key,))
        if (rows[0][0] if rows else 0) >= limit:
            return False
        self.bump(key)
        return True

    def audit(self, event: str, detail: str = "") -> None:
        self._run("INSERT INTO audit VALUES(?,?,?)", (time.time(), event, detail[:500]))

    def recent_audit(self, limit: int = 15):
        return self._run("SELECT ts,event,detail FROM audit ORDER BY ts DESC LIMIT ?", (limit,))

    def purge(self) -> None:
        self._run("DELETE FROM pending WHERE expires<=?", (time.time(),))
        self._run("DELETE FROM audit WHERE ts<?", (time.time() - 90 * 86400,))
