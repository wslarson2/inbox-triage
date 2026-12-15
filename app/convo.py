"""Texts are judged a conversation at a time, not one message at a time.

A single text ("can you grab it?") means nothing alone, which is where most of
the junk tasks came from. Once a thread goes quiet (or has waited too long), the
model reads its recent history with the new messages marked and decides:
  - a one-line summary of what's new and how much it matters,
  - concrete items (dated plans, real requests still open at the end of the chat),
  - whether the other person is waiting on a reply from Scott.
Older unjudged history in the thread is marked read without items.
"""
import datetime as dt
import os
import time

from . import db, llm, notify, rules, triage

QUIET_MIN = float(os.environ.get("CONVO_QUIET_MIN", "15"))   # judge after the chat is quiet this long
FORCE_HOURS = 2                                              # …or once something has waited this long
WINDOW = 40                                                  # messages of context

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "importance": {"type": "integer", "minimum": 0, "maximum": 3},
        "items": {"type": "array", "maxItems": 3, "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["appointment", "deadline", "task", "package"]},
                "title": {"type": "string"},
                "due": {"type": "string"},
            },
            "required": ["kind", "title", "due"],
        }},
        "waiting": {"type": "boolean"},
        "ask": {"type": "string"},
        "ask_id": {"type": "integer"},
        "reply_worthy": {"type": "boolean"},
        "close": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["summary", "importance", "items", "waiting", "reply_worthy", "ask", "ask_id", "close"],
}

SYSTEM = """You read one text-message conversation that Scott is part of. Scott is ALWAYS a member,
even if he hasn't written anything yet; never say he isn't in it. Lines marked * are NEW; the rest
are earlier context. Reply with JSON only.

summary: one sentence (max 20 words) on what the NEW messages say, e.g. "Ann shared that baby Jade
was born Nov 4". Name who said what; don't describe Scott's role.
importance: 0 chit-chat/automated, 1 FYI, 2 worth seeing today, 3 needs Scott to act or answer soon.
items (only from NEW messages, usually []):
- appointment: a plan with a specific date or time that Scott is part of ("dinner Fri 7pm"). due = YYYY-MM-DDTHH:MM.
- deadline: something Scott must do by a specific date. due = YYYY-MM-DD.
- task: a concrete request to Scott that is STILL OPEN at the end of the conversation
  (not answered, not declined, not already done). Small talk, questions already answered, and
  things the other person will do are not tasks. due = "" unless a date is given.
- package: a delivery or pickup for Scott with a carrier or locker mentioned. due = "".
Resolve dates against the message times shown. Never invent dates.
waiting: true only if a message asks SCOTT something or needs HIS decision, and neither Scott nor
anyone else has answered it later in the conversation. In a group chat a question is for Scott only
if it names him or clearly can only be answered by him — "any pictures of the baby?" to the parents is
NOT for Scott. ask = what they need from him (max 12 words,
stick to their words: never add dates, places or details they didn't say),
ask_id = the [id] of that message. If not waiting: ask = "", ask_id = 0.
reply_worthy: true when there's no direct question but a friend would normally expect Scott to say
something: big personal news (a birth, engagement, wedding, new job, move, illness or loss, a birthday,
an achievement) or a photo/announcement shared with him. Not for chit-chat, logistics or businesses.
If reply_worthy, set ask = what the news is (max 12 words, their facts only) and ask_id = that message.
close: ids from STILL OPEN below that are no longer waiting on Scott — answered by anyone, addressed to
someone else, overtaken by later messages, or Scott already replied. [] if none / none listed."""


def _fmt(m: dict, new: bool) -> str:
    when = dt.datetime.fromtimestamp(m["ts"], triage.TZ).strftime("%a %m/%d %-I:%M%p").lower()
    who = "Scott" if m["direction"] == "out" else (m.get("sender_name") or m.get("sender") or "Them")
    body = " ".join((m.get("body") or "").split())[:300]
    return f"{'*' if new else ' '}[{m['id']}] {when} {who}: {body}"


def next_thread(con) -> tuple[str, str] | None:
    now = time.time()
    row = con.execute(
        """SELECT u.source, u.thread FROM (
             SELECT source, thread, min(COALESCE(added, ts)) AS first_added
             FROM messages WHERE source='sms' AND triaged_at IS NULL AND triage_error IS NULL GROUP BY source, thread
           ) u
           JOIN (SELECT source, thread, max(ts) AS last FROM messages WHERE source='sms' GROUP BY source, thread) t
             ON t.source=u.source AND t.thread=u.thread
           WHERE t.last < ? OR u.first_added < ?
           ORDER BY t.last DESC LIMIT 1""",
        (now - QUIET_MIN * 60, now - FORCE_HOURS * 3600)).fetchone()
    return (row["source"], row["thread"]) if row else None


def judge(con, source: str, thread: str) -> dict:
    msgs = [dict(r) for r in con.execute(
        "SELECT * FROM messages WHERE source=? AND thread=? ORDER BY ts DESC LIMIT ?", (source, thread, WINDOW))][::-1]
    new = [m for m in msgs if m["triaged_at"] is None]
    cutoff = time.time() - triage.TRIAGE_DAYS * 86400
    other = next((m for m in msgs if m["direction"] == "in"), None)
    who_key = (other or {}).get("sender") or thread
    result = {"thread": thread, "new": len(new), "items": [], "waiting": None}

    def close_history():
        # Anything older than the window: read, no items.
        con.execute("UPDATE messages SET triaged_at=?, category=COALESCE(category,'chat'), importance=COALESCE(importance,0) "
                    "WHERE source=? AND thread=? AND triaged_at IS NULL", (time.time(), source, thread))
        con.commit()

    incoming_new = [m for m in new if m["direction"] == "in" and m["ts"] >= cutoff]
    if not incoming_new or rules.ignored(con, who_key):
        close_history()
        result["skipped"] = "ignored sender" if incoming_new else "nothing new from them"
        return result

    convo = "\n".join(_fmt(m, m["triaged_at"] is None) for m in msgs)
    group = thread.startswith("gm:")
    members = sorted({m.get("sender_name") or m.get("sender") for m in msgs if m["direction"] == "in"} - {None})
    title = (f"Group chat \"{msgs[-1].get('recipients') or ''}\" — members: Scott, {', '.join(members)}" if group
             else f"Conversation between Scott and {(other or {}).get('sender_name') or thread} ({thread})")
    today = dt.datetime.now(triage.TZ).strftime("%A %Y-%m-%d")
    hints = rules.examples(con, who_key)
    open_w = con.execute("SELECT id, message_id, who, ask FROM waiting WHERE status='open' AND source=? AND thread=?",
                         (source, thread)).fetchall()
    still = ("\n\nSTILL OPEN (waiting on Scott):\n" + "\n".join(
        f"[{w['message_id']}] {w['who']}: {w['ask']}" for w in open_w)) if open_w else ""
    out = llm.chat(SYSTEM, f"Today is {today} (Hawaii).\n{title}:\n{convo}{still}" + (f"\n\n{hints}" if hints else ""),
                   schema=SCHEMA, max_tokens=500)
    closing = {int(x) for x in (out.get("close") or []) if str(x).lstrip("-").isdigit()}
    for w in open_w:
        if w["message_id"] in closing:
            con.execute("UPDATE waiting SET status='answered' WHERE id=?", (w["id"],))
    con.commit()

    last_in = incoming_new[-1]
    imp = max(0, min(3, int(out.get("importance") or 0)))
    now = time.time()
    for m in new:
        is_last = m["id"] == last_in["id"]
        con.execute("UPDATE messages SET triaged_at=?, category='chat', importance=?, summary=? WHERE id=?",
                    (now, imp if is_last else 0, (out.get("summary") or None) if is_last else None, m["id"]))
    close_history()

    items = [i for i in out.get("items") or [] if isinstance(i, dict) and i.get("kind") in ("appointment", "deadline", "task", "package")]
    res = {"category": "chat", "importance": imp, "summary": out.get("summary"), "items": items}
    # triage.save re-applies the code rules (dates, untracked packages, …) and writes items.
    con.execute("UPDATE messages SET triaged_at=NULL WHERE id=?", (last_in["id"],))
    new_items = triage.save(con, last_in, res)
    con.execute("UPDATE messages SET category='chat' WHERE id=?", (last_in["id"],))
    con.commit()
    result["items"] = new_items

    from . import resolve
    if time.time() - new[-1]["ts"] < 3 * 86400:
        resolve.check(con, dict(new[-1]))   # e.g. "moved to Thursday" / "got it, thanks"

    if out.get("waiting") or out.get("reply_worthy"):
        kind = "ask" if out.get("waiting") else "news"
        ids = {m["id"]: m for m in msgs if m["direction"] == "in"}
        asker = ids.get(int(out.get("ask_id") or 0)) or last_in
        replied = any(m["direction"] == "out" and m["ts"] > asker["ts"] for m in msgs)
        # Only real two-way chats: Scott has written in this thread before (rules out
        # businesses, verification codes, "reply YES to confirm" bots).
        two_way = con.execute("SELECT 1 FROM messages WHERE source=? AND thread=? AND direction='out' LIMIT 1",
                              (source, thread)).fetchone() is not None
        # Group chats count as two-way for news: you're a member even if you've been quiet.
        if not replied and (two_way or (group and kind == "news")):
            con.execute("INSERT OR IGNORE INTO waiting (source, thread, message_id, who, ask, since, created, kind) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (source, thread, asker["id"], asker.get("sender_name") or asker.get("sender"),
                         (out.get("ask") or out.get("summary") or "")[:200], asker["ts"], now, kind))
            con.commit()
            result["waiting"] = out.get("ask")

    if triage.is_live(last_in) and imp >= 3:     # items are announced by verify.py once confirmed
        notify.message(con, dict(last_in, summary=out.get("summary")), res, [])
    return result


def run_once(con) -> int:
    t = next_thread(con)
    if not t:
        return 0
    try:
        judge(con, *t)
    except llm.LLMError:
        raise
    except Exception as e:
        con.execute("UPDATE messages SET triage_error=?, triaged_at=? WHERE source=? AND thread=? AND triaged_at IS NULL",
                    (f"convo: {type(e).__name__}: {e}"[:300], time.time(), t[0], t[1]))
        con.commit()
    return 1
