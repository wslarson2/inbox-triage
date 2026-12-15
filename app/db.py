"""SQLite store: messages (+ FTS5 index), extracted items, accounts, settings.

One file in the /data volume. Every thread opens its own connection; WAL mode
lets the sync/triage workers write while the web handlers read.
"""
import json
import os
import re
import secrets
import sqlite3
import time

DB_PATH = os.environ.get("DB_PATH", "/data/comms.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'gmail',      -- gmail (IMAP + app password)
  address TEXT NOT NULL UNIQUE,
  secret TEXT NOT NULL,                    -- app password
  enabled INTEGER NOT NULL DEFAULT 1,
  uidvalidity INTEGER,
  last_uid INTEGER NOT NULL DEFAULT 0,
  backfill_done INTEGER NOT NULL DEFAULT 0,
  last_sync REAL,
  last_error TEXT,
  created REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,                    -- gmail | sms
  account TEXT,                            -- mailbox address, or the phone
  ext_id TEXT NOT NULL,                    -- X-GM-MSGID / SMS id
  thread TEXT,                             -- X-GM-THRID / phone number
  ts REAL NOT NULL,                        -- unix seconds
  direction TEXT NOT NULL DEFAULT 'in',    -- in | out
  sender TEXT,                             -- address or phone
  sender_name TEXT,
  recipients TEXT,
  subject TEXT,
  body TEXT,
  labels TEXT,
  bulk INTEGER NOT NULL DEFAULT 0,         -- has List-Unsubscribe / no-reply
  -- filled by triage
  category TEXT,
  importance INTEGER,                      -- 0 ignore … 3 act on it
  summary TEXT,
  triaged_at REAL,
  triage_error TEXT,
  UNIQUE (source, ext_id)
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages (ts DESC);
CREATE INDEX IF NOT EXISTS messages_untriaged ON messages (triaged_at, ts);
CREATE INDEX IF NOT EXISTS messages_thread ON messages (source, thread, ts);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5 (
  subject, body, sender, sender_name, recipients,
  content='messages', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts (rowid, subject, body, sender, sender_name, recipients)
  VALUES (new.id, new.subject, new.body, new.sender, new.sender_name, new.recipients);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts (messages_fts, rowid, subject, body, sender, sender_name, recipients)
  VALUES ('delete', old.id, old.subject, old.body, old.sender, old.sender_name, old.recipients);
END;

CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  message_id INTEGER NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
  kind TEXT NOT NULL,                      -- package | bill | appointment | deadline | task
  title TEXT NOT NULL,
  due TEXT,                                -- ISO date or datetime (local), if known
  amount TEXT,
  carrier TEXT,
  tracking TEXT,
  status TEXT NOT NULL DEFAULT 'open',     -- open | delivered | done | dismissed
  created REAL NOT NULL,
  notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS items_open ON items (status, due);
CREATE UNIQUE INDEX IF NOT EXISTS items_tracking ON items (tracking) WHERE tracking IS NOT NULL;

CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS contacts (
  number TEXT PRIMARY KEY,                 -- +1808…
  name TEXT NOT NULL,
  source TEXT,
  updated REAL
);

-- Scott's corrections. kind: ignore_sender (no items, importance 0, skip the model)
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  sender TEXT NOT NULL,                    -- exact address / phone, lowercased
  label TEXT,                              -- display name at the time
  created REAL NOT NULL,
  UNIQUE (kind, sender)
);

-- "That wasn't a bill" etc. Shown back to the model as examples for that sender.
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY,
  message_id INTEGER REFERENCES messages (id) ON DELETE SET NULL,
  sender TEXT,
  kind TEXT,                               -- item kind that was wrong
  title TEXT,
  subject TEXT,
  verdict TEXT NOT NULL,                   -- wrong
  created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_sender ON feedback (sender, created DESC);

-- Someone is waiting on a reply from Scott.
CREATE TABLE IF NOT EXISTS waiting (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  thread TEXT NOT NULL,
  message_id INTEGER REFERENCES messages (id) ON DELETE CASCADE,
  who TEXT,
  ask TEXT,                                -- what they asked, one line
  since REAL NOT NULL,                     -- ts of the message that asked
  status TEXT NOT NULL DEFAULT 'open',     -- open | answered | dismissed
  created REAL NOT NULL,
  UNIQUE (source, thread, message_id)
);
CREATE INDEX IF NOT EXISTS waiting_open ON waiting (status, since);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init(path: str | None = None) -> None:
    con = connect(path)
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}
    if "added" not in cols:   # when we stored it — tells live messages from imported history
        con.execute("ALTER TABLE messages ADD COLUMN added REAL")
    icols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
    for col, typ in (("track_registered", "INTEGER"), ("track_status", "TEXT"), ("track_event", "TEXT"), ("track_checked", "REAL"),
                     ("resolved_by", "INTEGER"), ("resolved_at", "REAL"), ("resolved_note", "TEXT")):
        if col not in icols:
            con.execute(f"ALTER TABLE items ADD COLUMN {col} {typ}")
    wcols = {r[1] for r in con.execute("PRAGMA table_info(waiting)")}
    if "kind" not in wcols:      # ask (a question to Scott) | news (worth a reply)
        con.execute("ALTER TABLE waiting ADD COLUMN kind TEXT DEFAULT 'ask'")
    ccols = {r[1] for r in con.execute("PRAGMA table_info(contacts)")}
    if "nickname" not in ccols:  # Scott's own name for someone; wins over the phone's contact name
        con.execute("ALTER TABLE contacts ADD COLUMN nickname TEXT")
    if "needs_reply" not in cols:   # the model thinks a person expects an answer
        con.execute("ALTER TABLE messages ADD COLUMN needs_reply INTEGER")
    if get_setting(con, "ingest_token") is None:
        set_setting(con, "ingest_token", secrets.token_urlsafe(24))
    if get_setting(con, "feed_token") is None:
        set_setting(con, "feed_token", secrets.token_urlsafe(16))
    con.commit()
    con.close()


# --- settings -----------------------------------------------------------------
def get_setting(con, key, default=None):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(con, key, value):
    con.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value=excluded.value", (key, value))
    con.commit()


# --- messages -----------------------------------------------------------------
def _same_text(con, m: dict) -> bool:
    """Is this text already stored under another id? A new phone numbers every message
    again, so after re-pairing the import repeats history: same words, direction and
    millisecond. Group chats get a new id too; move the stored copy to the current one."""
    if m.get("source") != "sms" or not m.get("body") or not m.get("ts"):
        return False
    thread = m.get("thread") or ""
    group = thread.startswith("gm:")
    rows = [r for r in con.execute(
        "SELECT id, thread FROM messages WHERE source='sms' AND ts BETWEEN ? AND ? AND direction=? AND body=?",
        (m["ts"] - 0.0015, m["ts"] + 0.0015, m["direction"], m["body"])).fetchall()
        if (r[1] or "").startswith("gm:") == group and (group or r[1] == thread)]
    if group:
        for r in rows:
            if r[1] != thread:
                con.execute("UPDATE messages SET thread=? WHERE id=?", (thread, r[0]))
    return bool(rows)


def insert_message(con, m: dict) -> int | None:
    """Insert one message; returns its id, or None if it was already stored."""
    cols = ["source", "account", "ext_id", "thread", "ts", "direction", "sender",
            "sender_name", "recipients", "subject", "body", "labels", "bulk", "added"]
    m = {"direction": "in", "ts": time.time()} | {k: v for k, v in m.items() if v is not None} | {"added": time.time()}
    if m["direction"] == "in" and m.get("sender"):
        key = m["sender"] if m.get("source") == "sms" else m["sender"].lower()
        if _has_nick(con, key):
            m["sender_name"] = contact_name(con, key)            # Scott's nickname always wins
        elif m.get("source") == "sms" and not m.get("sender_name"):
            m["sender_name"] = contact_name(con, key)            # phone's contact name
    if not m.get("source") or not m.get("ext_id"):
        raise ValueError("message needs source and ext_id")
    if _same_text(con, m):
        return None
    vals = [m.get(c) for c in cols]
    if isinstance(m.get("labels"), (list, tuple)):
        vals[cols.index("labels")] = json.dumps(list(m["labels"]))
    vals[cols.index("bulk")] = int(bool(m.get("bulk")))
    cur = con.execute(
        f"INSERT OR IGNORE INTO messages ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
    return cur.lastrowid if cur.rowcount else None


def fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 query: every word must match (prefix ok).
    Quoted phrases are kept; OR between words is honoured."""
    import re
    out = []
    for phrase, word in re.findall(r'"([^"]+)"|(\S+)', text):
        if phrase:
            out.append('"' + phrase.replace('"', "") + '"')
        elif word.upper() == "OR":
            out.append("OR")
        else:
            w = re.sub(r"[^\w@.+-]", "", word)
            if w:
                out.append('"' + w + '"*')
    while out and out[0] == "OR":
        out.pop(0)
    while out and out[-1] == "OR":
        out.pop()
    return " ".join(out)


def search(con, q: str = "", source: str | None = None, sender: str | None = None,
           days: float | None = None, category: str | None = None,
           min_importance: int | None = None, limit: int = 25, offset: int = 0,
           smart: bool = False) -> list[dict]:
    """Keyword search (FTS5). smart=True blends in meaning-based matches (semantic.py)."""
    if smart and q.strip():
        from . import semantic
        try:
            near = semantic.nearest(q, 200) if semantic.state["ready"] else []
        except Exception:
            near = []
        if near:
            exact = _search(con, q, source, sender, days, category, min_importance, limit=200)
            # Same filters applied to the meaning-based candidates.
            pool = {r["id"]: r for r in _search(con, "", source, sender, days, category, min_importance,
                                                limit=len(near), ids=near)}
            score = {}
            for rank, r in enumerate(exact):
                score[r["id"]] = score.get(r["id"], 0) + 1 / (30 + rank)
                pool.setdefault(r["id"], r)
            for rank, mid in enumerate(near):
                if mid in pool:
                    score[mid] = score.get(mid, 0) + 1 / (30 + rank)
            for mid in score:                     # marketing/newsletters sink below real mail
                if pool[mid].get("bulk") or pool[mid].get("category") in ("promo", "newsletter"):
                    score[mid] *= 0.4
            ranked = sorted(score, key=lambda i: -score[i])
            return [pool[i] for i in ranked[offset:offset + limit]]
    return _search(con, q, source, sender, days, category, min_importance, limit, offset)


def _search(con, q="", source=None, sender=None, days=None, category=None, min_importance=None,
            limit=25, offset=0, ids=None) -> list[dict]:
    where, args = [], []
    if ids is not None:
        where.append(f"m.id IN ({','.join('?' * len(ids))})"); args += list(ids)
    if q and fts_query(q):
        where.append("m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)")
        args.append(fts_query(q))
    if source:
        where.append("m.source = ?"); args.append(source)
    if sender:
        where.append("(m.sender LIKE ? OR m.sender_name LIKE ?)")
        args += [f"%{sender}%", f"%{sender}%"]
    if days:
        where.append("m.ts >= ?"); args.append(time.time() - days * 86400)
    if category:
        where.append("m.category = ?"); args.append(category)
    if min_importance is not None:
        where.append("m.importance >= ?"); args.append(min_importance)
    sql = ("SELECT m.id, m.source, m.account, m.thread, m.ts, m.direction, m.sender, m.sender_name, m.bulk, "
           "m.subject, substr(m.body, 1, 280) AS snippet, m.category, m.importance, m.summary "
           "FROM messages m" + (" WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY m.ts DESC LIMIT ? OFFSET ?")
    return [dict(r) for r in con.execute(sql, args + [limit, offset])]


def upsert_contacts(con, rows: list[dict], source: str = "gmessages") -> int:
    """Learn names for numbers and fill them into stored texts that lack one."""
    from .sms import norm_phone
    n = 0
    for r in rows:
        num, name = norm_phone(r.get("number")), (r.get("name") or "").strip()
        if not num or not name or name == num or re.fullmatch(r"[+\d\s().-]+", name):
            continue
        con.execute("INSERT INTO contacts (number, name, source, updated) VALUES (?,?,?,?) "
                    "ON CONFLICT (number) DO UPDATE SET name=excluded.name, updated=excluded.updated",
                    (num, name, source, time.time()))
        shown = contact_name(con, num) or name
        con.execute("UPDATE messages SET sender_name=? WHERE source='sms' AND direction='in' AND sender=? "
                    "AND (sender_name IS NULL OR sender_name=sender OR sender_name=?)", (shown, num, name))
        con.execute("UPDATE waiting SET who=? WHERE source='sms' AND thread=? AND (who IS NULL OR who=thread)", (shown, num))
        n += 1
    con.commit()
    return n


def contact_name(con, number: str | None) -> str | None:
    if not number:
        return None
    row = con.execute("SELECT COALESCE(nickname, name) AS n FROM contacts WHERE number=?", (number,)).fetchone()
    return row["n"] if row else None


def _has_nick(con, key) -> bool:
    row = con.execute("SELECT nickname FROM contacts WHERE number=?", (key,)).fetchone()
    return bool(row and row["nickname"])


def set_nickname(con, key: str, nickname: str | None) -> int:
    """Scott's name for a phone number or email address, used everywhere comms shows them."""
    from .sms import norm_phone
    key = (norm_phone(key) if "@" not in key else key.lower()).strip()
    nickname = (nickname or "").strip() or None
    row = con.execute("SELECT name FROM contacts WHERE number=?", (key,)).fetchone()
    if row:
        con.execute("UPDATE contacts SET nickname=?, updated=? WHERE number=?", (nickname, time.time(), key))
    else:
        con.execute("INSERT INTO contacts (number, name, nickname, source, updated) VALUES (?,?,?, 'manual', ?)",
                    (key, nickname or key, nickname, time.time()))
    show = nickname or (row["name"] if row else None)
    cur = con.execute("UPDATE messages SET sender_name=? WHERE direction='in' AND lower(sender)=lower(?)", (show, key))
    con.execute("UPDATE waiting SET who=? WHERE message_id IN (SELECT id FROM messages WHERE lower(sender)=lower(?))", (show, key))
    con.commit()
    return cur.rowcount


def get_message(con, mid: int) -> dict | None:
    row = con.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
    if not row:
        return None
    d = dict(row)
    if d["source"] == "sms" and not d.get("sender_name"):
        d["sender_name"] = contact_name(con, d.get("thread"))
    d["labels"] = json.loads(d["labels"]) if d.get("labels") else []
    d["items"] = [dict(r) for r in con.execute("SELECT * FROM items WHERE message_id=?", (mid,))]
    return d


def thread(con, mid: int, limit: int = 50) -> list[dict]:
    row = con.execute("SELECT source, thread FROM messages WHERE id=?", (mid,)).fetchone()
    if not row or not row["thread"]:
        return []
    return [dict(r) for r in con.execute(
        "SELECT id, ts, direction, sender, sender_name, subject, body FROM messages "
        "WHERE source=? AND thread=? ORDER BY ts DESC LIMIT ?", (row["source"], row["thread"], limit))][::-1]


# --- items --------------------------------------------------------------------
def list_items(con, status: str | None = "open", kind: str | None = None, limit: int = 200) -> list[dict]:
    where, args = [], []
    if status:
        where.append("i.status = ?"); args.append(status)
    if kind:
        where.append("i.kind = ?"); args.append(kind)
    sql = ("SELECT i.*, m.subject, m.sender, m.sender_name, m.ts AS message_ts, m.source "
           "FROM items i JOIN messages m ON m.id = i.message_id"
           + (" WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY (i.due IS NULL), i.due, i.created DESC LIMIT ?")
    return [dict(r) for r in con.execute(sql, args + [limit])]


def status(con) -> dict:
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    return {
        "messages": one("SELECT count(*) FROM messages"),
        "gmail": one("SELECT count(*) FROM messages WHERE source='gmail'"),
        "sms": one("SELECT count(*) FROM messages WHERE source='sms'"),
        "untriaged": one("SELECT count(*) FROM messages WHERE triaged_at IS NULL"),
        "open_items": one("SELECT count(*) FROM items WHERE status='open'"),
        "newest": one("SELECT max(ts) FROM messages"),
        "accounts": [dict(r) for r in con.execute(
            "SELECT id, address, enabled, last_uid, backfill_done, last_sync, last_error FROM accounts")],
    }
