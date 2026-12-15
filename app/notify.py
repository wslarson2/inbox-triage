"""Phone notifications through ntfy (https://ntfy.sh — free Android app).

Off until a topic URL is saved on the Settings page. Notification text is kept
short (a one-line summary, never the message body), but it does pass through
whichever ntfy server the topic lives on.
"""
import datetime as dt
import os
import time

import httpx

from . import db


NTFY_INTERNAL = os.environ.get("NTFY_INTERNAL", "").rstrip("/")   # self-hosted ntfy on the ala-wai network


def target(con) -> str | None:
    """Where notifications go: the server's own ntfy (preferred) or an external topic URL."""
    topic = db.get_setting(con, "ntfy_topic")
    if topic and NTFY_INTERNAL:
        return f"{NTFY_INTERNAL}/{topic}"
    return db.get_setting(con, "ntfy_url")


_recent: list[float] = []
BURST = 6            # at most this many per 10 minutes; the rest are summarised once
_suppressed = 0


def send(con, title: str, body: str, click: str | None = None, priority: int = 3, tags: str = "",
         _bypass: bool = False) -> bool:
    global _suppressed
    url = target(con)
    if not url:
        return False
    now = time.time()
    _recent[:] = [t for t in _recent if now - t < 600]
    if not _bypass and len(_recent) >= BURST:
        _suppressed += 1
        return False
    if _suppressed and not _bypass:
        n, _suppressed = _suppressed, 0
        send(con, f"{n} more updates", "Held back to avoid a flood — open comms to see them.", tags="mailbox", _bypass=True)
    _recent.append(now)
    headers = {"Title": title.encode("utf-8"), "Priority": str(priority)}
    if tags:
        headers["Tags"] = tags
    base = db.get_setting(con, "base_url")
    if click or base:
        headers["Click"] = click or base
    tok = db.get_setting(con, "ntfy_token")
    if tok and not url.startswith(NTFY_INTERNAL or "\0"):
        headers["Authorization"] = f"Bearer {tok}"
    try:
        httpx.post(url, content=body.encode("utf-8"), headers=headers, timeout=15).raise_for_status()
        return True
    except Exception as e:
        print(f"[notify] failed: {e}", flush=True)
        return False


_seen: dict[tuple, float] = {}
REPEAT_WINDOW = 30 * 60   # same sender + subject within 30 min → one alert


def _repeat(m: dict) -> bool:
    """True if an alert for this sender + subject already went out recently.
    Senders like LinkedIn send one identical email per sign-in attempt."""
    now = time.time()
    for k in [k for k, t in _seen.items() if now - t > REPEAT_WINDOW]:
        del _seen[k]
    key = ((m.get("sender") or m.get("sender_name") or "").lower(), (m.get("subject") or "").strip().lower())
    if not key[1] or m.get("source") == "sms":   # texts: every message counts
        return False
    if key in _seen:
        return True
    _seen[key] = now
    return False


def message(con, m: dict, res: dict, new_items: list[int]):
    who = m.get("sender_name") or m.get("sender") or "?"
    if new_items:
        for iid in new_items:
            it = con.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
            when = f" — {it['due']}" if it["due"] else ""
            amt = f" {it['amount']}" if it["amount"] else ""
            icon = {"package": "package", "bill": "moneybag", "appointment": "calendar",
                    "deadline": "hourglass", "task": "memo"}.get(it["kind"], "")
            if send(con, f"{it['kind'].title()}: {it['title']}", f"{who}{amt}{when}", tags=icon):
                con.execute("UPDATE items SET notified=1 WHERE id=?", (iid,))
        con.commit()
    elif res.get("importance", 0) >= 3:
        if _repeat(m):
            return
        src = "Text" if m["source"] == "sms" else "Email"
        send(con, f"{src} from {who}", res.get("summary") or (m.get("subject") or "")[:120], priority=4)


def due_reminders(con, tz) -> int:
    """Once per item: remind the day before (or the day of) a bill/appointment/deadline."""
    today = dt.datetime.now(tz).date()
    tomorrow = today + dt.timedelta(days=1)
    rows = con.execute("SELECT * FROM items WHERE status='open' AND due IS NOT NULL AND notified < 2 "
                       "AND kind != 'package'").fetchall()
    sent = 0
    for it in rows:
        try:
            d = dt.date.fromisoformat(it["due"][:10])
        except ValueError:
            continue
        if d in (today, tomorrow):
            when = "today" if d == today else "tomorrow"
            amt = f" {it['amount']}" if it["amount"] else ""
            t = f" at {it['due'][11:16]}" if len(it["due"]) > 10 else ""
            if send(con, f"Due {when}: {it['title']}", f"{it['kind']}{amt}{t}", priority=4, tags="bell"):
                con.execute("UPDATE items SET notified=2 WHERE id=?", (it["id"],))
                sent += 1
        elif d < today:
            con.execute("UPDATE items SET notified=2 WHERE id=?", (it["id"],))
    con.commit()
    return sent
