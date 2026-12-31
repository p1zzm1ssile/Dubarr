"""Dubarr's database: what's in each file, what was changed, and what can be restored.

One SQLite file in CONFIG_DIR. Five tables:
  files      every video file seen, its tracks and what Dubarr decided about it
  history    every file Dubarr changed, and where the original went
  runs       each batch of changes, so a whole batch can be undone at once
  guesses    the language detected for untagged tracks, kept as suggestions
  auto_tags  files tagged from a guess, and whether their tracks wait for you to check them
  pending_tags  tags you saved that haven't been written yet, so a restart doesn't lose them
"""

import json
import re
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    library TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    links INTEGER NOT NULL DEFAULT 1,
    info TEXT,               -- the tracks, as JSON, so changed settings don't mean reading the file again
    status TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    plan TEXT,
    saved_bytes INTEGER NOT NULL DEFAULT 0,
    ignored INTEGER NOT NULL DEFAULT 0,   -- restored files are left alone until you say otherwise
    checked_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS files_status ON files(status);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started REAL NOT NULL,
    finished REAL,
    trigger TEXT NOT NULL,
    changed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    saved_bytes INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    path TEXT NOT NULL,
    backup_path TEXT,        -- where the original is: next to the file during the swap, then in the recycle folder
    original_size INTEGER NOT NULL DEFAULT 0,
    new_size INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    removed TEXT,
    state TEXT NOT NULL,     -- swapping, done, deleted, purged, restored, failed
    note TEXT NOT NULL DEFAULT '',
    changed_at REAL NOT NULL,
    restored_at REAL
);
CREATE INDEX IF NOT EXISTS history_run ON history(run_id);

CREATE TABLE IF NOT EXISTS guesses (
    path TEXT NOT NULL,
    idx INTEGER NOT NULL,
    size INTEGER NOT NULL,   -- the file's size and time when guessed: a changed file is guessed again
    mtime REAL NOT NULL,
    language TEXT,           -- empty when it couldn't be told, with error saying why
    confidence REAL NOT NULL DEFAULT 0,
    by TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    checked_at REAL NOT NULL,
    PRIMARY KEY (path, idx)
);

CREATE TABLE IF NOT EXISTS auto_tags (
    path TEXT PRIMARY KEY,
    message TEXT NOT NULL,
    held INTEGER NOT NULL,   -- before 0.8.7: tracks wait for you to check it (now worked out from confidence)
    tagged_at REAL NOT NULL,
    confidence REAL          -- how sure the least sure guess was, 0 to 1
);

CREATE TABLE IF NOT EXISTS pending_tags (
    path TEXT PRIMARY KEY,
    tags TEXT NOT NULL,      -- {track index: language}, as JSON
    files TEXT NOT NULL,     -- {subtitle file beside it: language}, as JSON
    asked_at REAL NOT NULL
);
"""

RESTORABLE = "done"
TAGGED = "tagged"  # a language tag set in place: nothing to restore
REPLACED = "replaced"  # deleted through Radarr or Sonarr, which search for another copy
SAVED_STATES = (RESTORABLE, "deleted", "purged")  # changes whose space stays saved


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
            # Added in 0.4: the video a removed subtitle file belonged to
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(history)").fetchall()}
            if "video" not in columns:
                self._db.execute("ALTER TABLE history ADD COLUMN video TEXT")
            # Added in 0.8.7: whether a file waits is decided against the trust level as it is now
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(auto_tags)").fetchall()}
            if "confidence" not in columns:
                self._db.execute("ALTER TABLE auto_tags ADD COLUMN confidence REAL")
                # Those already let go after the old 7-day wait count as checked
                self._db.execute("DELETE FROM auto_tags WHERE tagged_at < ?", (time.time() - 7 * 86400,))
                for row in self._db.execute("SELECT path, message, held FROM auto_tags").fetchall():
                    sure = [int(n) for n in re.findall(r"(\d+)% sure", row["message"])]
                    confidence = min(sure) / 100 if sure else (0 if row["held"] else 1)
                    self._db.execute("UPDATE auto_tags SET confidence = ? WHERE path = ?", (confidence, row["path"]))
            # Added in 0.10.1: how many times Detect again has asked about a track, so each try hears another part
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(guesses)").fetchall()}
            if "attempts" not in columns:
                self._db.execute("ALTER TABLE guesses ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")

    def _all(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _one(self, sql, args=()):
        rows = self._all(sql, args)
        return rows[0] if rows else None

    def _run(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args)

    # Files

    def file(self, path):
        row = self._one("SELECT * FROM files WHERE path = ?", (path,))
        return _decode_file(row) if row else None

    def save_file(self, path, library, size, mtime, links, info, status, message, plan=None, saved_bytes=0):
        self._run(
            """INSERT INTO files (path, library, size, mtime, links, info, status, message, plan, saved_bytes, checked_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(path) DO UPDATE SET library=excluded.library, size=excluded.size, mtime=excluded.mtime,
                 links=excluded.links, info=excluded.info, status=excluded.status, message=excluded.message,
                 plan=excluded.plan, saved_bytes=excluded.saved_bytes, checked_at=excluded.checked_at""",
            (path, library, size, mtime, links, json.dumps(info) if info is not None else None, status, message,
             json.dumps(plan) if plan is not None else None, saved_bytes, time.time()),
        )

    def set_ignored(self, path, ignored: bool):
        self._run("UPDATE files SET ignored = ? WHERE path = ?", (1 if ignored else 0, path))

    def forget(self, path):
        """Drop one file. Returns whether it was known."""
        self._run("DELETE FROM guesses WHERE path = ?", (path,))
        return self._run("DELETE FROM files WHERE path = ?", (path,)).rowcount > 0

    def forget_missing(self, library, present: set):
        """Drop files under a library that weren't found in the latest scan."""
        known = [r["path"] for r in self._all("SELECT path FROM files WHERE library = ?", (library,))]
        gone = [p for p in known if p not in present]
        with self._lock:
            self._db.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in gone])
        return len(gone)

    def forget_libraries(self, keep: list):
        marks = ",".join("?" * len(keep)) or "''"
        self._run(f"DELETE FROM files WHERE library NOT IN ({marks})", tuple(keep))

    def files(self, statuses=None, ignored=None, search="", limit=500, offset=0, library=None):
        sql, args = "SELECT * FROM files WHERE 1=1", []
        if library:
            sql += " AND library = ?"
            args.append(library)
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args += list(statuses)
        if ignored is not None:
            sql += " AND ignored = ?"
            args.append(1 if ignored else 0)
        if search:
            sql += " AND path LIKE ? ESCAPE '\\'"
            args.append("%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        count = self._one(sql.replace("SELECT *", "SELECT COUNT(*) AS n", 1), args)["n"]
        sql += " ORDER BY path LIMIT ? OFFSET ?"
        return count, [_decode_file(r) for r in self._all(sql, args + [limit, offset])]

    def counts(self):
        rows = self._all("""SELECT CASE WHEN ignored = 1 THEN 'ignored' ELSE status END AS status,
                                   COUNT(*) AS n, SUM(saved_bytes) AS saved
                            FROM files GROUP BY 1""")
        return {r["status"]: {"files": r["n"], "saved_bytes": r["saved"] or 0} for r in rows}

    # Runs

    def start_run(self, trigger):
        return self._run("INSERT INTO runs (started, trigger) VALUES (?, ?)", (time.time(), trigger)).lastrowid

    def finish_run(self, run_id, changed, failed, saved_bytes):
        self._run("UPDATE runs SET finished = ?, changed = ?, failed = ?, saved_bytes = ? WHERE id = ?",
                  (time.time(), changed, failed, saved_bytes, run_id))

    def runs(self, limit=20):
        return self._all("SELECT * FROM runs WHERE changed > 0 OR failed > 0 ORDER BY id DESC LIMIT ?", (limit,))

    def runs_since(self, since):
        """Changed, failed and saved, added up over the runs finished since then."""
        row = self._one("SELECT COALESCE(SUM(changed), 0) AS changed, COALESCE(SUM(failed), 0) AS failed, "
                        "COALESCE(SUM(saved_bytes), 0) AS saved_bytes FROM runs WHERE finished >= ?", (since,))
        return dict(row)

    def last_run_with_restorable(self):
        row = self._one("SELECT run_id FROM history WHERE state = ? AND run_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (RESTORABLE,))
        return row["run_id"] if row else None

    # History

    def add_history(self, run_id, path, backup_path, original_size, message, removed, video=None):
        return self._run(
            """INSERT INTO history (run_id, path, backup_path, original_size, message, removed, state, changed_at, video)
               VALUES (?, ?, ?, ?, ?, ?, 'swapping', ?, ?)""",
            (run_id, path, backup_path, original_size, message, json.dumps(removed), time.time(), video),
        ).lastrowid

    def update_history(self, history_id, **fields):
        if not fields:
            return
        keys = ", ".join(f"{k} = ?" for k in fields)
        self._run(f"UPDATE history SET {keys} WHERE id = ?", (*fields.values(), history_id))

    def history_entry(self, history_id):
        row = self._one("SELECT * FROM history WHERE id = ?", (history_id,))
        return _decode_history(row) if row else None

    def history(self, limit=200, offset=0, search="", run_id=None):
        sql, args = "SELECT * FROM history WHERE 1=1", []
        if search:
            sql += " AND path LIKE ? ESCAPE '\\'"
            args.append("%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        if run_id is not None:
            sql += " AND run_id = ?"
            args.append(run_id)
        count = self._one(sql.replace("SELECT *", "SELECT COUNT(*) AS n", 1), args)["n"]
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        return count, [_decode_history(r) for r in self._all(sql, args + [limit, offset])]

    def history_in_state(self, *states):
        marks = ",".join("?" * len(states))
        return [_decode_history(r) for r in self._all(f"SELECT * FROM history WHERE state IN ({marks}) ORDER BY id", states)]

    def add_tag_history(self, path, message):
        """An entry for tags written in place, so automatic tagging shows in History."""
        return self._run("INSERT INTO history (path, message, state, changed_at) VALUES (?, ?, ?, ?)",
                         (path, message, TAGGED, time.time())).lastrowid

    def add_replaced_history(self, path, original_size, message):
        """An entry for a file Radarr or Sonarr deleted to replace. There's no original to restore."""
        return self._run("INSERT INTO history (path, original_size, message, state, changed_at) VALUES (?, ?, ?, ?, ?)",
                         (path, original_size, message, REPLACED, time.time())).lastrowid

    # Guesses and automatic tags

    def save_guess(self, path, idx, size, mtime, language="", confidence=0.0, by="", error="", attempts=0):
        self._run(
            """INSERT INTO guesses (path, idx, size, mtime, language, confidence, by, error, checked_at, attempts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(path, idx) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                 language=excluded.language, confidence=excluded.confidence, by=excluded.by,
                 error=excluded.error, checked_at=excluded.checked_at, attempts=excluded.attempts""",
            (path, idx, size, mtime, language, confidence, by, error, time.time(), attempts))

    # Tags you saved, waiting to be written

    def add_pending_tags(self, path, tags, files):
        """Saved for a file, on top of any still waiting for it (a later choice for the same track wins)."""
        with self._lock:
            row = self._one("SELECT * FROM pending_tags WHERE path = ?", (path,))
            if row:
                tags = {**json.loads(row["tags"]), **{str(k): v for k, v in tags.items()}}
                files = {**json.loads(row["files"]), **files}
            self._run("""INSERT INTO pending_tags (path, tags, files, asked_at) VALUES (?, ?, ?, ?)
                         ON CONFLICT(path) DO UPDATE SET tags=excluded.tags, files=excluded.files""",
                      (path, json.dumps({str(k): v for k, v in tags.items()}), json.dumps(files), time.time()))

    def pending_tags(self):
        """[(path, {index: language}, {file: language})], oldest first."""
        return [(r["path"], json.loads(r["tags"]), json.loads(r["files"]))
                for r in self._all("SELECT * FROM pending_tags ORDER BY asked_at, rowid")]

    def drop_pending_tags(self, path):
        self._run("DELETE FROM pending_tags WHERE path = ?", (path,))

    def guesses(self, path, size, mtime):
        """{track index: guess} made for the file as it is now, failed ones included (with an error)."""
        rows = self._all("SELECT * FROM guesses WHERE path = ? AND size = ? AND mtime = ?", (path, size, mtime))
        return {r["idx"]: r for r in rows}

    def set_auto_tags(self, path, message, confidence):
        """A file tagged from guesses; confidence is how sure the least sure one was."""
        self._run("""INSERT INTO auto_tags (path, message, held, tagged_at, confidence) VALUES (?, ?, 0, ?, ?)
                     ON CONFLICT(path) DO UPDATE SET message=excluded.message, tagged_at=excluded.tagged_at,
                       confidence=excluded.confidence""", (path, message, time.time(), confidence))

    def held(self, path, trust):
        """The automatic tagging a file waits on you to check, or None. It waits until you press Looks right,
        unless every guess was at least trust (%) sure. 100 means always wait."""
        row = self._one("SELECT * FROM auto_tags WHERE path = ?", (path,))
        if row and (trust >= 100 or (row["confidence"] or 0) * 100 < trust):
            return row
        return None

    def auto_tagged_paths(self):
        return [r["path"] for r in self._all("SELECT path FROM auto_tags")]

    def release(self, path):
        """You've checked it, or tagged it yourself: its tracks can be changed as usual."""
        return self._run("DELETE FROM auto_tags WHERE path = ?", (path,)).rowcount > 0

    def total_saved(self, since=None):
        """Space saved by every change Dubarr has made, from every scan, batch and button, added up.
        Restored files don't count, as their space came back. With since, only changes made from then on."""
        sql = ("SELECT COALESCE(SUM(original_size - new_size), 0) AS saved, COUNT(*) AS n FROM history "
               f"WHERE state IN ({','.join('?' * len(SAVED_STATES))})")
        args = list(SAVED_STATES)
        if since is not None:
            sql += " AND changed_at >= ?"
            args.append(since)
        row = self._one(sql, args)
        return {"files": row["n"] or 0, "saved_bytes": row["saved"] or 0}


def _decode_file(row):
    row = dict(row)
    row["info"] = json.loads(row["info"]) if row.get("info") else None
    row["plan"] = json.loads(row["plan"]) if row.get("plan") else None
    row["ignored"] = bool(row["ignored"])
    return row


def _decode_history(row):
    row = dict(row)
    # What this change saved, counted the same way as total_saved()
    row["saved"] = (row["original_size"] or 0) - (row["new_size"] or 0) if row["state"] in SAVED_STATES else 0
    row["removed"] = json.loads(row["removed"]) if row.get("removed") else []
    return row
