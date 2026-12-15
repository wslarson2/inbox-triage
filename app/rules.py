"""Scott's corrections → rules the triage obeys and examples the model sees."""
import time

from . import db


def sender_key(m: dict) -> str:
    return (m.get("sender") if m.get("direction") != "out" else m.get("thread") or "") .lower().strip()


def ignored(con, sender: str) -> bool:
    return bool(sender) and con.execute(
        "SELECT 1 FROM rules WHERE kind='ignore_sender' AND sender=?", (sender.lower(),)).fetchone() is not None


def ignore_sender(con, sender: str, label: str | None = None) -> int:
    con.execute("INSERT OR IGNORE INTO rules (kind, sender, label, created) VALUES ('ignore_sender', ?, ?, ?)",
                (sender.lower(), label, time.time()))
    # Close everything already open from them.
    cur = con.execute("UPDATE items SET status='dismissed' WHERE status='open' AND message_id IN "
                      "(SELECT id FROM messages WHERE lower(sender)=?)", (sender.lower(),))
    con.execute("UPDATE waiting SET status='dismissed' WHERE status='open' AND message_id IN "
                "(SELECT id FROM messages WHERE lower(sender)=?)", (sender.lower(),))
    con.commit()
    return cur.rowcount


def wrong_item(con, item_id: int) -> dict | None:
    it = con.execute("SELECT i.*, m.sender, m.subject FROM items i JOIN messages m ON m.id=i.message_id "
                     "WHERE i.id=?", (item_id,)).fetchone()
    if not it:
        return None
    con.execute("UPDATE items SET status='dismissed' WHERE id=?", (item_id,))
    con.execute("INSERT INTO feedback (message_id, sender, kind, title, subject, verdict, created) "
                "VALUES (?,?,?,?,?, 'wrong', ?)",
                (it["message_id"], (it["sender"] or "").lower(), it["kind"], it["title"], it["subject"], time.time()))
    con.commit()
    return dict(it)


def examples(con, sender: str, limit: int = 4) -> str:
    """Prompt text: past mistakes for this sender, then a few recent ones overall."""
    rows = con.execute("SELECT kind, title, subject FROM feedback WHERE sender=? ORDER BY created DESC LIMIT ?",
                       ((sender or "").lower(), limit)).fetchall()
    other = con.execute("SELECT kind, title, subject FROM feedback WHERE sender != ? ORDER BY created DESC LIMIT 3",
                        ((sender or "").lower(),)).fetchall()
    if not rows and not other:
        return ""
    lines = ["Mistakes the user corrected — do not repeat them:"]
    for r in rows:
        lines.append(f'- From this same sender: "{r["subject"] or r["title"]}" is NOT a {r["kind"]}.')
    for r in other:
        lines.append(f'- "{r["subject"] or r["title"]}" was NOT a {r["kind"]}.')
    return "\n".join(lines)


def list_rules(con) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM rules ORDER BY created DESC")]


def delete_rule(con, rid: int):
    con.execute("DELETE FROM rules WHERE id=?", (rid,))
    con.commit()
