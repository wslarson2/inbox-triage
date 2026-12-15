"""Close items when a later message shows they're finished.

"Thank you for your payment" from the same biller → the bill is done. A reschedule
→ new date. Scott's own reply "done, sent it" in the thread → the task is done.
Only items from the same sender/organisation (or the same conversation) are
considered, and the model has to point at a specific item. Everything it clears is
shown under "Recently cleared" on Today with an Undo.
"""
import re
import time

from . import llm, triage

FREE_MAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "aol.com", "me.com", "live.com", "msn.com"}

SCHEMA = {
    "type": "object",
    "properties": {
        "resolved": {"type": "array", "maxItems": 4, "items": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "how": {"type": "string", "enum": ["paid", "done", "cancelled", "delivered", "rescheduled"]},
                "new_due": {"type": "string"},
                "why": {"type": "string"},
            },
            "required": ["id", "how", "new_due", "why"],
        }},
    },
    "required": ["resolved"],
}

SYSTEM = """Scott has OPEN ITEMS on his to-do list. A NEW MESSAGE just arrived (or Scott sent it).
Decide which open items, if any, the new message shows are finished or changed. Reply with JSON only.

- paid: a payment confirmation / receipt for that bill (amount or account matches).
- done: the task or deadline is clearly completed (e.g. "registration complete", Scott says he did it).
- cancelled: the appointment/event was cancelled.
- delivered: that package was delivered or picked up.
- rescheduled: same appointment, new date/time → new_due (YYYY-MM-DD or YYYY-MM-DDTHH:MM).
Only list an item when the message is clearly about THAT item. Reminders, statements and
"your bill is ready" do NOT finish a bill. If unsure, leave it out. new_due = "" unless rescheduled.
why: max 10 words."""


def _domain(addr: str | None) -> str:
    m = re.search(r"@([\w.-]+)$", (addr or "").lower())
    if not m:
        return ""
    parts = m.group(1).split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else m.group(1)


def candidates(con, m: dict) -> list[dict]:
    """Open items plausibly about the same thing: same conversation, same sender,
    or same organisation (email domain, except free-mail providers)."""
    rows = con.execute(
        "SELECT i.*, mm.sender AS i_sender, mm.thread AS i_thread, mm.source AS i_source, mm.subject AS i_subject "
        "FROM items i JOIN messages mm ON mm.id=i.message_id "
        "WHERE i.status='open' AND i.message_id != ? ORDER BY i.created DESC LIMIT 400", (m["id"],)).fetchall()
    dom = _domain(m.get("sender"))
    party = (m.get("thread") if m["source"] == "sms" else m.get("sender") or "").lower()
    body = f"{m.get('subject') or ''} {m.get('body') or ''}"
    amounts = {a.replace(",", "") for a in re.findall(r"\$\s?([\d,]+\.\d{2})", body)}
    out = []
    for r in rows:
        r = dict(r)
        same_thread = r["i_source"] == m["source"] and r["i_thread"] and r["i_thread"] == m.get("thread")
        same_sender = (r["i_sender"] or "").lower() == party and party not in ("", "phone")
        same_org = m["source"] == "gmail" and dom and dom not in FREE_MAIL and _domain(r["i_sender"]) == dom
        # Paid through a processor/bank: same exact dollar amount as an open bill.
        amt = re.sub(r"[^\d.]", "", r.get("amount") or "")
        same_amount = r["kind"] == "bill" and amt and "." in amt and amt in amounts
        if same_thread or same_sender or same_org or same_amount:
            out.append(r)
    return out[:8]


def check(con, m: dict) -> list[dict]:
    cands = candidates(con, m)
    if not cands:
        return []
    who = "Scott" if m.get("direction") == "out" else (m.get("sender_name") or m.get("sender"))
    items = "\n".join(f"[{c['id']}] {c['kind']}: {c['title']}" + (f" due {c['due']}" if c.get("due") else "")
                      + (f" {c['amount']}" if c.get("amount") else "") + (f" (from: {c['i_subject']})" if c.get("i_subject") else "")
                      for c in cands)
    prompt = (f"OPEN ITEMS:\n{items}\n\nNEW MESSAGE from {who}"
              + (f"\nSubject: {m['subject']}" if m.get("subject") else "")
              + f"\n{(m.get('body') or '')[:2000]}")
    try:
        out = llm.chat(SYSTEM, prompt, schema=SCHEMA, max_tokens=250)
    except llm.LLMError:
        return []
    valid = {c["id"]: c for c in cands}
    done = []
    for r in out.get("resolved") or []:
        try:
            iid = int(r.get("id"))
        except (TypeError, ValueError):
            continue
        if iid not in valid:
            continue                     # the model may only touch the candidates it was shown
        how = r.get("how")
        if how == "rescheduled":
            due = triage._clean_due(r.get("new_due"))
            if not due:
                continue
            con.execute("UPDATE items SET due=?, notified=0, resolved_note=? WHERE id=?",
                        (due, f"rescheduled: {r.get('why') or ''}"[:200], iid))
        elif how in ("paid", "done", "cancelled", "delivered"):
            con.execute("UPDATE items SET status=?, resolved_by=?, resolved_at=?, resolved_note=? WHERE id=?",
                        ("delivered" if how == "delivered" else "done", m["id"], time.time(),
                         f"{how}: {r.get('why') or ''}"[:200], iid))
        else:
            continue
        done.append({"id": iid, "how": how, "title": valid[iid]["title"]})
    con.commit()
    return done


def recent(con, hours: float = 48) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT i.id, i.kind, i.title, i.status, i.resolved_note, i.resolved_at, i.resolved_by, "
        "m.sender_name, m.sender, m.subject FROM items i LEFT JOIN messages m ON m.id=i.resolved_by "
        "WHERE i.resolved_by IS NOT NULL AND i.resolved_at > ? ORDER BY i.resolved_at DESC",
        (time.time() - hours * 3600,))]


def undo(con, iid: int):
    con.execute("UPDATE items SET status='open', resolved_by=NULL, resolved_at=NULL, resolved_note=NULL WHERE id=?", (iid,))
    con.commit()
