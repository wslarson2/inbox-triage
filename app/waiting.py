"""Who's waiting on a reply from Scott (texts via convo.py, email via triage needs_reply)."""
import time

MAX_DAYS = 5             # after this it's not "waiting", it's gone


def refresh(con) -> int:
    """Close anything Scott has since answered (any outgoing message later in the thread),
    anything too old, and anything from a thread Scott has never written in."""
    con.execute("""UPDATE waiting SET status='dismissed' WHERE status='open' AND source='sms'
                     AND NOT (COALESCE(kind,'ask')='news' AND thread LIKE 'gm:%') AND NOT EXISTS (
                     SELECT 1 FROM messages m WHERE m.source='sms' AND m.thread=waiting.thread AND m.direction='out')""")
    cur = con.execute(
        """UPDATE waiting SET status='answered' WHERE status='open' AND EXISTS (
             SELECT 1 FROM messages m WHERE m.source=waiting.source AND m.thread=waiting.thread
             AND m.direction='out' AND m.ts > waiting.since)""")
    con.execute("UPDATE waiting SET status='expired' WHERE status='open' AND since < ?", (time.time() - MAX_DAYS * 86400,))
    con.commit()
    return cur.rowcount


def list_open(con, min_hours: float = 0) -> list[dict]:
    refresh(con)
    rows = con.execute(
        """SELECT w.id, w.source, w.thread, w.message_id, w.who, w.ask, w.since, COALESCE(w.kind,'ask') AS kind,
                  m.subject, substr(m.body, 1, 300) AS snippet
           FROM waiting w LEFT JOIN messages m ON m.id = w.message_id
           WHERE w.status='open' AND w.since <= ? ORDER BY w.since""",
        (time.time() - min_hours * 3600,)).fetchall()
    # One entry per conversation: the oldest open ask.
    seen, out = set(), []
    for r in rows:
        key = (r["source"], r["thread"])
        if key not in seen:
            seen.add(key)
            out.append(dict(r))
    return out


def dismiss(con, wid: int):
    con.execute("UPDATE waiting SET status='dismissed' WHERE id=?", (wid,))
    con.commit()
