import hashlib
import json
import os
import socket
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


HOME = Path(os.environ.get("SESSION_ARCHIVE_HOME") or
            Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SessionArchive")
DB = HOME / "archive.sqlite3"
PC = socket.gethostname()


@contextmanager
def connect(readonly=False):
    url = DB.resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
    db = sqlite3.connect(url, uri=True, timeout=120)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            yield db
    finally:
        db.close()


def initialize():
    HOME.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS repos(
            id INTEGER PRIMARY KEY, pc TEXT, app TEXT, UNIQUE(pc,app));
        CREATE TABLE IF NOT EXISTS sessions(
            id INTEGER PRIMARY KEY, repo INTEGER REFERENCES repos, source TEXT,
            title TEXT DEFAULT '', updated TEXT DEFAULT '', UNIQUE(repo,source));
        CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY, sid INTEGER REFERENCES sessions,
            role TEXT, body TEXT, stamp TEXT);
        CREATE INDEX IF NOT EXISTS messages_sid ON messages(sid,id);
        CREATE TABLE IF NOT EXISTS cursors(
            sid INTEGER PRIMARY KEY REFERENCES sessions, pos INTEGER, mark BLOB, file_id TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS collection_log(
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, repo INTEGER REFERENCES repos,
            messages INTEGER NOT NULL, bytes INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS collection_log_at ON collection_log(at);
        CREATE TABLE IF NOT EXISTS thread_ids(
            sid INTEGER PRIMARY KEY REFERENCES sessions, thread TEXT NOT NULL, parent TEXT);
        CREATE VIEW IF NOT EXISTS session_records AS
        WITH RECURSIVE parents(repo, thread, parent) AS (
            SELECT s.repo,t.thread,min(t.parent) FROM thread_ids t JOIN sessions s ON s.id=t.sid
            WHERE t.parent IS NOT NULL GROUP BY s.repo,t.thread
        ), lineage(repo, thread, ancestor) AS (
            SELECT s.repo,t.thread,t.thread FROM thread_ids t JOIN sessions s ON s.id=t.sid
            UNION
            SELECT l.repo,l.thread,p.parent FROM lineage l JOIN parents p
            ON p.repo=l.repo AND p.thread=l.ancestor
        ), roots AS (
            SELECT l.* FROM lineage l WHERE NOT EXISTS
            (SELECT 1 FROM parents p WHERE p.repo=l.repo AND p.thread=l.ancestor)
        )
        SELECT s.*,coalesce('thread:'||r.ancestor,'file:'||s.source) AS family,
               coalesce(t.thread<>r.ancestor,0) AS branch
        FROM sessions s LEFT JOIN thread_ids t ON t.sid=s.id
        LEFT JOIN roots r ON r.repo=s.repo AND r.thread=t.thread;
        """)
        db.executemany("INSERT OR IGNORE INTO repos(pc,app) VALUES(?,?)",
                       [(PC, "Claude"), (PC, "GPT")])
        if "native_id" not in {r["name"] for r in db.execute("PRAGMA table_info(messages)")}:
            db.execute("ALTER TABLE messages ADD COLUMN native_id TEXT")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(sessions)")}
        if "cwd" not in columns:  # NULL: not scanned yet, '': scanned, none recorded
            db.execute("ALTER TABLE sessions ADD COLUMN cwd TEXT")
        if "path" not in columns:
            db.execute("ALTER TABLE sessions ADD COLUMN path TEXT")
        # Classification groups (see groups.py). Assignments are stored per record and apply to
        # the record's whole conversation family; proposals wait for approval in the settings page.
        db.executescript("""
        CREATE TABLE IF NOT EXISTS groups(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, description TEXT DEFAULT '',
            created TEXT NOT NULL, updated TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS group_keywords(
            id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups ON DELETE CASCADE,
            term TEXT NOT NULL, norm TEXT NOT NULL, note TEXT DEFAULT '', source TEXT NOT NULL,
            updated TEXT NOT NULL, UNIQUE(group_id, norm));
        CREATE TABLE IF NOT EXISTS session_groups(
            sid INTEGER NOT NULL REFERENCES sessions, group_id INTEGER NOT NULL REFERENCES groups ON DELETE CASCADE,
            source TEXT NOT NULL, created TEXT NOT NULL, PRIMARY KEY(sid, group_id));
        CREATE INDEX IF NOT EXISTS session_groups_group ON session_groups(group_id);
        CREATE TABLE IF NOT EXISTS group_proposals(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT DEFAULT '', keywords TEXT DEFAULT '[]',
            reason TEXT DEFAULT '', actor TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            created TEXT NOT NULL, decided TEXT, group_id INTEGER);
        CREATE TABLE IF NOT EXISTS proposal_sessions(
            proposal_id INTEGER NOT NULL REFERENCES group_proposals ON DELETE CASCADE,
            sid INTEGER NOT NULL REFERENCES sessions, PRIMARY KEY(proposal_id, sid));
        CREATE TABLE IF NOT EXISTS group_changes(
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
            group_id INTEGER, group_name TEXT, sid INTEGER, detail TEXT DEFAULT '{}', reverted TEXT);
        CREATE INDEX IF NOT EXISTS group_changes_at ON group_changes(at);
        CREATE TABLE IF NOT EXISTS peer_requests(
            id INTEGER PRIMARY KEY, code TEXT UNIQUE, created TEXT NOT NULL, updated TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued', requester_app TEXT NOT NULL, requester_native TEXT DEFAULT '',
            client_key TEXT, target_sid INTEGER REFERENCES sessions, target_app TEXT NOT NULL,
            target_native TEXT NOT NULL, target_cwd TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'review',
            request TEXT NOT NULL, reply TEXT DEFAULT '', fork_native TEXT DEFAULT '', error TEXT DEFAULT '',
            started TEXT, finished TEXT, duration_ms INTEGER, read_only_verified INTEGER);
        CREATE INDEX IF NOT EXISTS peer_requests_status ON peer_requests(status, id);
        CREATE UNIQUE INDEX IF NOT EXISTS peer_requests_key ON peer_requests(requester_app, client_key)
            WHERE client_key IS NOT NULL;
        CREATE TABLE IF NOT EXISTS projects(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, path TEXT NOT NULL UNIQUE COLLATE NOCASE,
            roles TEXT NOT NULL DEFAULT '{}', commands TEXT NOT NULL DEFAULT '{}', handoff_dir TEXT NOT NULL DEFAULT 'docs/handoff',
            auto_commit INTEGER NOT NULL DEFAULT 1, workers TEXT NOT NULL DEFAULT '{}', created TEXT NOT NULL, updated TEXT NOT NULL);
        """)
        # Work-mode fields of cross-app requests (stage 2: sequential development handoff).
        have = {r["name"] for r in db.execute("PRAGMA table_info(peer_requests)")}
        for column, kind in (("project_id", "INTEGER"), ("context_sid", "INTEGER"), ("approved", "TEXT"),
                             ("base_commit", "TEXT"), ("result_commit", "TEXT"), ("changed", "TEXT DEFAULT '[]'"),
                             ("violations", "TEXT DEFAULT '[]'"), ("handoff_path", "TEXT")):
            if column not in have:
                db.execute(f"ALTER TABLE peer_requests ADD COLUMN {column} {kind}")
    initialize_search()


def initialize_search():
    # Build and publish both indexes and their triggers in one transaction, including on upgrades.
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for name, tokenizer in (("message_terms", "unicode61"), ("message_literals", "trigram")):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone():
                continue
            db.execute(f"""CREATE VIRTUAL TABLE {name} USING fts5(
                body,content='messages',content_rowid='id',tokenize='{tokenizer}')""")
            insert = f"INSERT INTO {name}(rowid,body) VALUES(new.id,new.body);"
            delete = f"INSERT INTO {name}({name},rowid,body) VALUES('delete',old.id,old.body);"
            for suffix, event, action in (("ai", "INSERT", insert), ("ad", "DELETE", delete),
                                          ("au", "UPDATE OF id,body", delete + insert)):
                db.execute(f"CREATE TRIGGER {name}_{suffix} AFTER {event} ON messages BEGIN {action} END")
            db.execute(f"INSERT INTO {name}({name}) VALUES('rebuild')")
        # Korean morpheme index: filled from Python (sync_morphs), since SQLite cannot run the analyzer.
        # Triggers only drop stale rows; sync_morphs re-adds changed and new messages.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_morphs'").fetchone():
            db.execute("""CREATE VIRTUAL TABLE message_morphs USING fts5(
                body,content='',contentless_delete=1,tokenize='unicode61')""")
        # The index itself keeps no text, so analyzed message ids are tracked in a plain table.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_morphed'").fetchone():
            db.execute("CREATE TABLE message_morphed(id INTEGER PRIMARY KEY)")
            drop = "DELETE FROM message_morphs WHERE rowid=old.id; DELETE FROM message_morphed WHERE id=old.id;"
            db.execute(f"CREATE TRIGGER message_morphs_ad AFTER DELETE ON messages BEGIN {drop} END")
            db.execute(f"CREATE TRIGGER message_morphs_au AFTER UPDATE OF id,body ON messages BEGIN {drop} END")


# ---------------------------------------------------------------- Korean morphemes

# Content morphemes only: nouns, verb/adjective stems, roots, foreign words, hanja, numbers and
# Kiwi's special tokens (serials like 3-5, URLs, e-mails). Particles, endings and symbols are dropped.
MORPH_TAGS = ("NNG", "NNP", "NR", "VV", "VA", "XR", "SL", "SH", "SN", "W_")
MORPH_VERSION = "kiwi-1"
_kiwi = None
_kiwi_lock = threading.Lock()


def kiwi():
    """The shared Kiwi analyzer, loaded on first use; None when kiwipiepy is not installed."""
    global _kiwi
    with _kiwi_lock:
        if _kiwi is None:
            try:
                from kiwipiepy import Kiwi
                _kiwi = Kiwi()
            except Exception:  # not installed or failed to load: search falls back to the word index
                _kiwi = False
        return _kiwi or None


def morphs(text, query=False):
    """Content morphemes of a text in order, lower-cased; None without the analyzer.
    For a query, one-syllable verb/adjective stems (나 in 났어, 하 in 해) are dropped when other
    words remain: every query term must occur, and these stems would only exclude good matches."""
    analyzer = kiwi()
    if analyzer is None:
        return None
    with _kiwi_lock:  # one analyzer per process, shared by the web threads
        tokens = [t for t in analyzer.tokenize(text) if t.tag.startswith(MORPH_TAGS) and t.form.strip()]
    if query:
        strong = [t for t in tokens if not (t.tag in ("VV", "VA") and len(t.form) == 1)]
        tokens = strong or tokens
    return [t.form.casefold() for t in tokens]


def sync_morphs(batch=200):
    """Index messages missing from message_morphs. Returns how many were added (0 without Kiwi)."""
    if kiwi() is None:
        return 0
    added = 0
    with connect() as db:
        row = db.execute("SELECT value FROM settings WHERE key='morph-version'").fetchone()
        if not row or row["value"] != MORPH_VERSION:  # first run or a changed analysis: start over
            db.execute("DELETE FROM message_morphs")
            db.execute("DELETE FROM message_morphed")
            db.execute("INSERT OR REPLACE INTO settings VALUES('morph-version',?)", (MORPH_VERSION,))
    while True:
        with connect() as db:
            rows = db.execute("""SELECT id,body FROM messages m
                                 WHERE NOT EXISTS(SELECT 1 FROM message_morphed WHERE id=m.id)
                                 ORDER BY id LIMIT ?""", (batch,)).fetchall()
            if not rows:
                return added
            # An empty analysis still gets a row so the message is not analyzed again.
            db.executemany("INSERT INTO message_morphs(rowid,body) VALUES(?,?)",
                           [(r["id"], " ".join(morphs(r["body"]) or [])) for r in rows])
            db.executemany("INSERT INTO message_morphed(id) VALUES(?)", [(r["id"],) for r in rows])
            added += len(rows)


def extract(app, row):
    if not isinstance(row, dict):
        return
    if app == "Claude":
        if row.get("type") not in ("user", "assistant") or row.get("isMeta"):
            return
        msg = row.get("message")
    else:
        msg = row.get("payload")
        if row.get("type") != "response_item" or not isinstance(msg, dict) or msg.get("type") != "message":
            return
    if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
        return
    content = msg.get("content")
    if isinstance(content, list):
        content = "\n".join(x["text"] for x in content if isinstance(x, dict)
                            and x.get("type") in ("text", "input_text", "output_text")
                            and isinstance(x.get("text"), str))
    if isinstance(content, str) and content.strip():
        if msg["role"] == "user" and content.lstrip().startswith("<environment_context>"):
            return
        return msg["role"], content.strip(), str(row.get("timestamp") or "")


def marker(stream, pos):
    start = max(0, pos - 4096)
    stream.seek(start)
    return hashlib.sha256(stream.read(pos - start)).digest()


def message_key(app, row):
    value = row.get("uuid") if app == "Claude" else row["payload"].get("id")
    return value if isinstance(value, str) and value else None


def backfill_message_keys(db, sid, app, stream, pos):
    key = f"message-ids:{sid}"
    if db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
        return
    stream.seek(0)
    stored = iter(db.execute("SELECT id,role,body,stamp FROM messages WHERE sid=? ORDER BY id", (sid,)))
    while stream.tell() < pos:
        line = stream.readline()
        if not line:
            break
        try:
            row = json.loads(line)
            msg = extract(app, row)
        except (ValueError, UnicodeError):
            continue
        if msg:
            old = next(stored, None)
            if old is None or tuple(old)[1:] != msg:
                break
            db.execute("UPDATE messages SET native_id=? WHERE id=?", (message_key(app, row), old["id"]))
    db.execute("INSERT OR IGNORE INTO settings VALUES(?, '1')", (key,))


def codex_titles(root):
    names = {}
    index = root / "session_index.jsonl"
    if index.exists():
        with index.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(row, dict) and isinstance(row.get("thread_name"), str) and row["thread_name"].strip():
                    names[row.get("id")] = row["thread_name"].strip()
    return names


def import_file(db, repo, app, path, names=None):
    with path.open("rb") as stream, db:
        db.execute("BEGIN IMMEDIATE")
        stat = os.fstat(stream.fileno())
        file_id = str(stat.st_ino)
        db.execute("INSERT OR IGNORE INTO sessions(repo,source) VALUES(?,?)", (repo, path.stem))
        sid = db.execute("SELECT id FROM sessions WHERE repo=? AND source=?", (repo, path.stem)).fetchone()[0]
        known = db.execute("SELECT cwd,path FROM sessions WHERE id=?", (sid,)).fetchone()
        if known["cwd"] is None or known["path"] != str(path):
            cwd = known["cwd"] if known["cwd"] is not None else session_cwd(stream)
            db.execute("UPDATE sessions SET cwd=?,path=? WHERE id=?", (cwd, str(path), sid))
            stream.seek(0)
        cursor = db.execute("SELECT * FROM cursors WHERE sid=?", (sid,)).fetchone()
        saved = db.execute("SELECT value FROM settings WHERE key=?", (f"title-scan:{sid}",)).fetchone()
        native_title = ""
        if app == "GPT":
            try:
                meta = json.loads(stream.readline())
                if meta.get("type") == "session_meta":
                    payload = meta["payload"]
                    thread = payload["id"]
                    parent = payload.get("forked_from_id")
                    if isinstance(thread, str) and thread:
                        db.execute("""INSERT INTO thread_ids VALUES(?,?,?) ON CONFLICT(sid)
                                      DO UPDATE SET thread=excluded.thread,parent=excluded.parent
                                      WHERE thread IS NOT excluded.thread OR parent IS NOT excluded.parent""",
                                   (sid, thread, parent if isinstance(parent,str) and parent != thread else None))
                        native_title = (names or {}).get(thread, "")
            except (ValueError, KeyError, AttributeError, TypeError):
                pass
        pos = 0
        if cursor:
            pos = cursor["pos"]
            if stat.st_size < pos or cursor["file_id"] != file_id or marker(stream, pos) != cursor["mark"]:
                db.execute("DELETE FROM messages WHERE sid=?", (sid,))
                db.execute("UPDATE sessions SET title='',updated='' WHERE id=?", (sid,))
                pos = 0
            else:
                backfill_message_keys(db, sid, app, stream, pos)
            if pos and app == "Claude" and not saved:
                # Existing archives already consumed these messages. Backfill title events only.
                stream.seek(0)
                while stream.tell() < pos:
                    line = stream.readline()
                    if not line:
                        break
                    if b'"custom-title"' in line or b'"ai-title"' in line:
                        try:
                            native_title = claude_title(json.loads(line), path.stem) or native_title
                        except ValueError:
                            pass
            elif stat.st_size == pos:
                if native_title:
                    db.execute("UPDATE sessions SET title=? WHERE id=? AND title<>?", (native_title, sid, native_title))
                return 0, 0
        stream.seek(pos)
        count = malformed = 0
        title = updated = ""
        while stream.tell() < stat.st_size:
            line = stream.readline()
            if not line.endswith(b"\n"):
                break
            pos = stream.tell()
            try:
                row = json.loads(line)
                if app == "Claude":
                    native_title = claude_title(row, path.stem) or native_title
                msg = extract(app, row)
            except (UnicodeDecodeError, ValueError):
                malformed += 1
                continue
            if msg:
                role, body, stamp = msg
                db.execute("INSERT INTO messages(sid,role,body,stamp,native_id) VALUES(?,?,?,?,?)",
                           (sid, role, body, stamp, message_key(app, row)))
                if not title and role == "user":
                    title = " ".join(body[:160].split())[:90]
                updated = max(updated, stamp)
                count += 1
        db.execute("""UPDATE sessions SET title=CASE WHEN title='' THEN ? ELSE title END,
                      updated=max(updated,?) WHERE id=?""", (title, updated, sid))
        if native_title:
            db.execute("UPDATE sessions SET title=? WHERE id=? AND title<>?", (native_title, sid, native_title))
        if app == "Claude" and not saved:
            db.execute("INSERT OR IGNORE INTO settings VALUES(?, '1')", (f"title-scan:{sid}",))
        db.execute("INSERT OR IGNORE INTO settings VALUES(?, '1')", (f"message-ids:{sid}",))
        db.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?,?)", (sid, pos, marker(stream, pos), file_id))
        return count, malformed


def session_cwd(stream, lines=200):
    """Working folder the session ran in: Codex session_meta.payload.cwd or a Claude row's cwd."""
    stream.seek(0)
    for _ in range(lines):
        line = stream.readline()
        if not line:
            break
        if b'"cwd"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        for holder in (row, row.get("payload") if isinstance(row, dict) else None):
            if isinstance(holder, dict) and isinstance(holder.get("cwd"), str) and holder["cwd"]:
                return holder["cwd"]
    return ""


def claude_title(row, source):
    if isinstance(row, dict) and row.get("sessionId") == source:
        field = {"custom-title": "customTitle", "ai-title": "aiTitle"}.get(row.get("type"))
        value = row.get(field)
        if isinstance(value, str):
            return value.strip()
    return ""


def collect():
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    codex = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    sources = [("Claude", claude / "projects", "*/*.jsonl"),
               ("GPT", codex / "sessions", "**/*.jsonl"),
               ("GPT", codex / "archived_sessions", "**/*.jsonl")]
    result = dict(files=0, added=0, malformed=0, errors=0)
    names = codex_titles(codex)
    with connect() as db:
        before = db.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
        for app, root, pattern in sources:
            repo = db.execute("SELECT id FROM repos WHERE pc=? AND app=?", (PC, app)).fetchone()[0]
            if db.execute("SELECT 1 FROM settings WHERE key=? AND value='1'", (f"paused:{repo}",)).fetchone():
                continue
            created = {}
            for path in root.glob(pattern):
                try:
                    added, malformed = import_file(db, repo, app, path, names)
                    info = path.stat()
                    created[path.stem] = getattr(info, "st_birthtime", info.st_ctime)
                except OSError:
                    result["errors"] += 1
                    continue
                result["files"] += 1
                result["added"] += added
                result["malformed"] += malformed
            if app == "Claude":
                link_claude_forks(db, repo, created)
        record_collection(db, before)
    result["indexed"] = sync_morphs()
    return result


def record_collection(db, before, at=None):
    """Log how many messages and body bytes each repository gained since message id `before`."""
    at = at or datetime.now(timezone.utc)
    with db:
        db.execute("""INSERT INTO collection_log(at,repo,messages,bytes)
                      SELECT ?,s.repo,count(*),sum(length(CAST(m.body AS BLOB))) FROM messages m
                      JOIN sessions s ON s.id=m.sid WHERE m.id>? GROUP BY s.repo""",
                   (at.isoformat(timespec="seconds"), before))
        db.execute("DELETE FROM collection_log WHERE at<?", ((at - timedelta(days=30)).isoformat(timespec="seconds"),))


def dashboard(now=None, hours=3, bucket_minutes=10):
    """Storage per repository plus two volume series over the last `hours`, in fixed buckets:
    `collected` counts what each collection run added (collection_log), `talked` counts messages
    by their own timestamp, with fork copies of the same message counted once."""
    now = now or datetime.now(timezone.utc)
    step = timedelta(minutes=bucket_minutes)
    count = hours * 60 // bucket_minutes
    end = now.replace(second=0, microsecond=0)
    end -= timedelta(minutes=end.minute % bucket_minutes) - step
    start = end - step * count
    files = [DB, DB.with_name(DB.name + "-wal")]
    file_bytes = sum(p.stat().st_size for p in files if p.exists())

    def series():
        return dict(messages=0, bytes=0, buckets=[dict(start=start + step * i, messages=0, bytes=0)
                                                   for i in range(count)])

    def add(target, moment, messages, size):
        index = int((moment - start) / step)
        if 0 <= index < count:
            target["buckets"][index]["messages"] += messages
            target["buckets"][index]["bytes"] += size
            target["messages"] += messages
            target["bytes"] += size

    repos = {r["id"]: dict(r, messages=0, bytes=0, collected=series(), talked=series(), requested=series())
             for r in repositories()}
    with connect(True) as db:
        for row in db.execute("""SELECT s.repo,count(*) AS messages,sum(length(CAST(m.body AS BLOB))) AS bytes
                                 FROM messages m JOIN sessions s ON s.id=m.sid GROUP BY s.repo"""):
            if row["repo"] in repos:
                repos[row["repo"]].update(messages=row["messages"], bytes=row["bytes"] or 0)
        for row in db.execute("SELECT at,repo,messages,bytes FROM collection_log WHERE at>=? AND at<?",
                              (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))):
            if row["repo"] in repos:
                add(repos[row["repo"]]["collected"], datetime.fromisoformat(row["at"]), row["messages"], row["bytes"])
        seen = set()
        # Stamps are ISO-8601 UTC ("...Z"); the string bound only narrows the scan, parsing decides.
        for row in db.execute("""SELECT s.repo,m.native_id,m.role,m.stamp,length(CAST(m.body AS BLOB)) AS size
                                 FROM messages m JOIN sessions s ON s.id=m.sid WHERE m.stamp>=?""",
                              (start.strftime("%Y-%m-%dT%H:%M"),)):
            key = (row["repo"], row["native_id"]) if row["native_id"] else (row["repo"], row["role"], row["stamp"], row["size"])
            if row["repo"] not in repos or key in seen:
                continue
            seen.add(key)
            try:
                moment = datetime.fromisoformat(row["stamp"])
            except ValueError:
                continue
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            add(repos[row["repo"]]["talked"], moment, 1, row["size"])
        # Cross-app review requests, by the app that sent them (counted in messages and bytes alike).
        by_app = {}
        for repo in repos.values():
            if repo["pc"] == PC:
                by_app.setdefault(repo["app"], repo)
        for row in db.execute("SELECT created,requester_app FROM peer_requests WHERE created>=?",
                              (start.isoformat(timespec="seconds"),)):
            if row["requester_app"] in by_app:
                add(by_app[row["requester_app"]]["requested"], datetime.fromisoformat(row["created"]), 1, 1)
        first = db.execute("SELECT min(at) FROM collection_log").fetchone()[0]
        index_bytes = search_index_bytes(db)
    return dict(file_bytes=file_bytes, index_bytes=index_bytes, start=start, end=end, step=step, repos=list(repos.values()),
                logging_since=datetime.fromisoformat(first) if first else None)


def search_index_bytes(db):
    """Stored bytes of each full-text index (FTS5 shadow tables; page overhead not included)."""
    sizes = {}
    for name in ("message_terms", "message_literals", "message_morphs"):
        try:
            sizes[name] = sum(db.execute(f"SELECT coalesce(sum(length({column})),0) FROM {name}_{table}").fetchone()[0]
                              for table, column in (("data", "block"), ("idx", "term"), ("docsize", "sz")))
        except sqlite3.OperationalError:  # index not built yet
            sizes[name] = 0
    return sizes


def link_claude_forks(db, repo, created=None):
    """Claude copies the whole history into a new file when a chat is forked or resumed.
    Group files whose first message uuid matches; the oldest file is the root and every
    later file branches from the earlier file sharing the longest message prefix."""
    created = created or {}
    sessions = {}
    for row in db.execute("""SELECT s.id,s.source,m.native_id FROM sessions s JOIN messages m ON m.sid=s.id
                             WHERE s.repo=? AND m.native_id IS NOT NULL ORDER BY s.id,m.id""", (repo,)):
        sessions.setdefault(row["id"], (row["source"], []))[1].append(row["native_id"])
    groups = {}
    for sid, (source, keys) in sessions.items():
        groups.setdefault(keys[0], []).append(sid)
    links = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda sid: (created.get(sessions[sid][0], float("inf")), sid))
        links[members[0]] = None
        for index, sid in enumerate(members[1:], 1):
            def shared(other):
                count = 0
                for a, b in zip(sessions[sid][1], sessions[other][1]):
                    if a != b:
                        break
                    count += 1
                return count
            parent = max(members[:index], key=lambda other: (shared(other), -members.index(other)))
            links[sid] = sessions[parent][0]
    with db:
        db.execute("""DELETE FROM thread_ids WHERE sid IN (SELECT id FROM sessions WHERE repo=?)""", (repo,))
        db.executemany("INSERT INTO thread_ids VALUES(?,?,?)",
                       [(sid, sessions[sid][0], parent) for sid, parent in links.items()])


THEMES = {"paper": ("페이퍼", "따뜻한 미색과 주황 포인트, 답변은 세리프체"),
          "slate": ("슬레이트", "차가운 회색과 파랑 포인트, 중립적인 도구 느낌"),
          "forest": ("포레스트", "짙은 초록 헤더와 민트 포인트, 기존 화면과 같은 색"),
          "ink": ("잉크", "흑백 위주의 최소한의 색, 내용에 집중"),
          "tidal": ("조수", "바다색 헤더와 청록빛 말풍선"),
          "iris": ("아이리스", "연보라 바탕과 자수정색 코드 강조"),
          "ember": ("엠버", "따뜻한 모래색 바탕과 구릿빛 헤더"),
          "cherry": ("체리", "옅은 장밋빛 말풍선과 버건디색 제목줄")}
MODES = {"system": "시스템 설정 따르기", "light": "라이트", "dark": "다크"}
UI_DEFAULTS = {"theme": "forest", "mode": "system"}


def ui_preferences():
    prefs = dict(UI_DEFAULTS)
    try:
        with connect(True) as db:
            for row in db.execute("SELECT key,value FROM settings WHERE key IN ('ui-theme','ui-mode')"):
                prefs[row["key"][3:]] = row["value"]
    except sqlite3.Error:
        pass
    if prefs["theme"] not in THEMES:
        prefs["theme"] = UI_DEFAULTS["theme"]
    if prefs["mode"] not in MODES:
        prefs["mode"] = UI_DEFAULTS["mode"]
    return prefs


def save_ui_preferences(theme, mode):
    if theme not in THEMES or mode not in MODES:
        raise ValueError("알 수 없는 테마 또는 화면 모드입니다.")
    with connect() as db:
        db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", [("ui-theme", theme), ("ui-mode", mode)])


def repositories():
    with connect(True) as db:
        return [dict(r) for r in db.execute("""SELECT r.*,count(DISTINCT s.family) AS sessions,
                EXISTS(SELECT 1 FROM settings WHERE key='paused:'||r.id AND value='1') AS paused FROM repos r
                LEFT JOIN session_records s ON s.repo=r.id AND EXISTS(SELECT 1 FROM messages WHERE sid=s.id)
                GROUP BY r.id ORDER BY r.pc,r.app""")]


def sessions(repo=None, query="", offset=0, limit=30):
    with connect(True) as db:
        return [dict(r) for r in db.execute("""WITH ranked AS (
                SELECT s.*,row_number() OVER (PARTITION BY repo,family ORDER BY branch,updated DESC,id DESC) AS rn,
                       count(*) OVER family_rows AS record_count,max(updated) OVER family_rows AS last_update,
                       max(CASE WHEN ?='' OR instr(lower(title),lower(?))>0 THEN 1 ELSE EXISTS(
                         SELECT 1 FROM messages WHERE sid=s.id AND instr(lower(body),lower(?))>0
                       ) END) OVER family_rows AS matched
                FROM session_records s WHERE (? IS NULL OR repo=?) AND EXISTS(SELECT 1 FROM messages WHERE sid=s.id)
                WINDOW family_rows AS (PARTITION BY repo,family))
                SELECT s.id,s.title,s.last_update AS updated,s.record_count,r.pc,r.app
                FROM ranked s JOIN repos r ON r.id=s.repo WHERE rn=1 AND matched
                ORDER BY (lower(s.title)=lower(?)) DESC,s.last_update DESC,s.id DESC LIMIT ? OFFSET ?""",
                (query, query, query, repo, repo, query, min(100,max(1,limit)), max(0,offset)))]


def read_session(sid, offset=0, limit=20):
    with connect(True) as db:
        info = db.execute("""SELECT s.id,s.title,r.pc,r.app FROM sessions s JOIN repos r
                             ON r.id=s.repo WHERE s.id=?""", (sid,)).fetchone()
        if not info:
            raise ValueError("세션을 찾을 수 없습니다.")
        rows = db.execute("SELECT id,role,stamp,body FROM messages WHERE sid=? ORDER BY id LIMIT ? OFFSET ?",
                          (sid,min(50,max(1,limit)),max(0,offset)))
        records = db.execute("""SELECT s.id,s.branch,s.updated,s.title FROM session_records s
                JOIN session_records current ON current.repo=s.repo AND current.family=s.family
                WHERE current.id=? AND EXISTS(SELECT 1 FROM messages WHERE sid=s.id)
                ORDER BY s.branch,s.id""", (sid,))
        return dict(**dict(info), messages=[dict(r) for r in rows], records=[dict(r) for r in records])


def conversation_timeline(sid):
    with connect(True) as db:
        db.execute("BEGIN")
        records = db.execute("""SELECT s.id,s.title,s.updated,s.branch,r.pc,r.app,t.thread,t.parent
            FROM session_records current JOIN session_records s
            ON s.repo=current.repo AND s.family=current.family JOIN repos r ON r.id=s.repo
            LEFT JOIN thread_ids t ON t.sid=s.id WHERE current.id=?
            ORDER BY s.branch,s.updated DESC,s.id DESC""", (sid,)).fetchall()
        if not records:
            raise ValueError("세션을 찾을 수 없습니다.")
        info = dict(records[0])
        ids = [r["id"] for r in records]
        branches = {r["id"]: min(p["id"] for p in records if p["thread"] == r["thread"])
                    for r in records if r["branch"]}
        placeholders = ",".join("?" for _ in ids)
        # Pair equal occurrences across files, preserving repetitions within a file.
        rows = db.execute(f"""WITH occurrences AS (
            SELECT m.*, row_number() OVER (
                PARTITION BY sid,role,coalesce(native_id,''),body,
                             CASE WHEN native_id IS NULL THEN stamp END ORDER BY id
            ) AS occurrence FROM messages m WHERE sid IN ({placeholders})
        ) SELECT * FROM occurrences ORDER BY julianday(stamp),id""", ids)
        seen = {}
        timeline = []
        for row in rows:
            branch = branches.get(row["sid"])
            key = (row["native_id"], row["role"], row["body"], row["occurrence"],
                   None if row["native_id"] else row["stamp"] or row["id"])
            if key in seen:
                if branch is None:
                    seen[key]["branch"] = None
                continue
            msg = dict(row)
            msg["branch"] = branch
            msg["boundary"] = (branch is not None and msg["role"] == "user"
                               and msg["body"].startswith("Side conversation boundary.\n")
                               and "\nParent chat: " in msg["body"])
            seen[key] = msg
            timeline.append(msg)
        return dict(info, records=[dict(r, branch_id=branches.get(r["id"])) for r in records],
                    record_count=len(records), messages=timeline)
