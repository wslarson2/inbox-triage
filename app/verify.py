"""Second opinion from the bigger local model (Qwen3 8B on :8081) before anything
lands on Today. The fast 4B proposes items; this checks each one, fixes the title /
date / amount, and merges duplicates of things already open.

Items wait in status 'pending'. If the 8B is down for a while they go through
unchecked rather than getting stuck.
"""
import datetime as dt
import os
import time

from . import db, llm, notify, triage

URL = os.environ.get("VERIFY_LLM_URL", "")          # empty = verification off, items open directly
FALLBACK_MIN = float(os.environ.get("VERIFY_FALLBACK_MIN", "45"))
state = {"checked": 0, "kept": 0, "rejected": 0, "merged": 0, "error": None}

SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["keep", "reject", "duplicate"]},
        "duplicate_of": {"type": "integer"},
        "title": {"type": "string"},
        "due": {"type": "string"},
        "amount": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "duplicate_of", "title", "due", "amount", "reason"],
}

SYSTEM = """You double-check one item that a smaller model pulled out of Scott's email or texts
for his to-do list. Reply with JSON only.

verdict:
- keep: it's real and still relevant to Scott (a bill he must pay, an appointment he attends,
  a deadline he must meet, a package coming to him, or a real request still waiting on him).
- reject: not real — marketing, receipts/payments already made, autopay, someone else's task,
  vague chit-chat, an "offer ends" date, a date that's already past, or a misread.
- duplicate: the same thing as one of the OPEN ITEMS listed (same event/bill/package) —
  give its id in duplicate_of.
When keeping, fix the fields from the message: title (short, specific, max 8 words), due
(YYYY-MM-DD or YYYY-MM-DDTHH:MM, "" if none stated), amount ("$12.34" or ""). Never invent.
reason: max 12 words. duplicate_of = 0 unless verdict is duplicate."""


def enabled() -> bool:
    return bool(URL)


def check(con, it: dict) -> dict:
    m = dict(con.execute("SELECT * FROM messages WHERE id=?", (it["message_id"],)).fetchone())
    others = con.execute("SELECT id, title, due, amount FROM items WHERE status='open' AND kind=? AND id != ? "
                         "ORDER BY created DESC LIMIT 25", (it["kind"], it["id"])).fetchall()
    when = dt.datetime.fromtimestamp(m["ts"], triage.TZ).strftime("%a %Y-%m-%d %H:%M")
    today = dt.datetime.now(triage.TZ).strftime("%A %Y-%m-%d")
    src = "Text" if m["source"] == "sms" else "Email"
    prompt = (f"Today is {today} (Hawaii).\n\nCANDIDATE: {it['kind']} — \"{it['title']}\""
              f" due={it.get('due') or '-'} amount={it.get('amount') or '-'}\n\n"
              f"{src} from {m.get('sender_name') or m.get('sender')} on {when}"
              + (f"\nSubject: {m['subject']}" if m.get("subject") else "")
              + f"\n{(m.get('summary') or '')}\n---\n{(m.get('body') or '')[:1800]}\n---\n\nOPEN ITEMS ({it['kind']}):\n"
              + ("\n".join(f"[{o['id']}] {o['title']} due={o['due'] or '-'} {o['amount'] or ''}" for o in others) or "(none)"))
    try:
        out = llm.chat(SYSTEM, prompt, schema=SCHEMA, max_tokens=200, url=URL)
        state["model"] = "8B"
        return out
    except llm.LLMError as e:
        if "cannot reach" not in str(e):
            raise
        # 8B server not reachable: a focused second look by the 4B still beats none.
        state["model"] = "4B (8B unreachable)"
        return llm.chat(SYSTEM, prompt, schema=SCHEMA, max_tokens=200)


def apply(con, it: dict, v: dict) -> str:
    verdict = v.get("verdict")
    m = dict(con.execute("SELECT * FROM messages WHERE id=?", (it["message_id"],)).fetchone())
    if verdict == "duplicate":
        dup = con.execute("SELECT id FROM items WHERE id=? AND status='open'", (int(v.get("duplicate_of") or 0),)).fetchone()
        if dup:
            con.execute("UPDATE items SET status='merged' WHERE id=?", (it["id"],))
            con.execute("UPDATE items SET due=COALESCE(due, ?), amount=COALESCE(amount, ?) WHERE id=?",
                        (it.get("due"), it.get("amount"), dup["id"]))
            con.commit()
            state["merged"] += 1
            return "merged"
        verdict = "keep"
    if verdict == "reject":
        con.execute("UPDATE items SET status='rejected' WHERE id=?", (it["id"],))
        con.commit()
        state["rejected"] += 1
        return "rejected"
    title = (v.get("title") or "").strip()[:200] or it["title"]
    due = triage._clean_due(v.get("due")) if v.get("due") else it.get("due")
    amount = (v.get("amount") or "").strip() or it.get("amount")
    fixed = dict(it, title=title, amount=amount)
    if not triage.keep_item(m, fixed, due, m.get("category")):
        con.execute("UPDATE items SET status='rejected' WHERE id=?", (it["id"],))
        con.commit()
        state["rejected"] += 1
        return "rejected"
    con.execute("UPDATE items SET status='open', title=?, due=?, amount=? WHERE id=?", (title, due, amount, it["id"]))
    con.commit()
    state["kept"] += 1
    if triage.is_live(m):
        notify.message(con, m, {"importance": m.get("importance") or 1}, [it["id"]])
    return "kept"


def run_once(con) -> int:
    row = con.execute("SELECT * FROM items WHERE status='pending' ORDER BY created LIMIT 1").fetchone()
    if not row:
        return 0
    it = dict(row)
    if not enabled():
        con.execute("UPDATE items SET status='open' WHERE id=?", (it["id"],))
        con.commit()
        return 1
    try:
        v = check(con, it)
        state["error"] = None
    except llm.LLMError as e:
        state["error"] = str(e)
        # 8B down: let anything that's waited too long through unchecked.
        con.execute("UPDATE items SET status='open' WHERE status='pending' AND created < ?",
                    (time.time() - FALLBACK_MIN * 60,))
        con.commit()
        return 0
    state["checked"] += 1
    apply(con, it, v)
    return 1
