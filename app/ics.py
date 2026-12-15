"""iCalendar feed of open items with dates — subscribe from the phone (ICSx⁵ on
Android) to get real calendar alarms for bills, appointments and deadlines."""
import datetime as dt

from . import triage


def _esc(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    out, b = [], line.encode("utf-8")
    while len(b) > 74:
        cut = 74
        while (b[cut] & 0xC0) == 0x80:
            cut -= 1
        out.append(b[:cut].decode()); b = b" " + b[cut:]
    out.append(b.decode())
    return "\r\n".join(out)


def feed(items: list[dict]) -> str:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    L = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//ala-wai//comms//EN", "CALSCALE:GREGORIAN",
         "X-WR-CALNAME:Comms reminders", "REFRESH-INTERVAL;VALUE=DURATION:PT30M"]
    for it in items:
        if not it.get("due"):
            continue
        due = it["due"]
        title = {"package": "📦", "bill": "💵", "appointment": "📅", "deadline": "⏳", "task": "📝"}.get(it["kind"], "") \
            + " " + it["title"] + (f" ({it['amount']})" if it.get("amount") else "")
        desc = f"{it['kind']} from {it.get('sender_name') or it.get('sender') or ''}\n{it.get('subject') or ''}"
        if it.get("tracking"):
            desc += f"\nTracking: {it['tracking']} {triage.tracking_url(it.get('carrier'), it['tracking'])}"
        L += ["BEGIN:VEVENT", f"UID:comms-item-{it['id']}@ala-wai", f"DTSTAMP:{now}"]
        if len(due) > 10:
            start = dt.datetime.fromisoformat(due).replace(tzinfo=triage.TZ).astimezone(dt.timezone.utc)
            end = start + dt.timedelta(hours=1)
            L += [f"DTSTART:{start:%Y%m%dT%H%M%SZ}", f"DTEND:{end:%Y%m%dT%H%M%SZ}"]
            trigger = "-PT1H"
        else:
            d = dt.date.fromisoformat(due)
            L += [f"DTSTART;VALUE=DATE:{d:%Y%m%d}", f"DTEND;VALUE=DATE:{d + dt.timedelta(days=1):%Y%m%d}"]
            trigger = "-PT15H"          # 9 am the day before
        L += [_fold(f"SUMMARY:{_esc(title.strip())}"), _fold(f"DESCRIPTION:{_esc(desc)}")]
        if it["kind"] != "package":
            L += ["BEGIN:VALARM", "ACTION:DISPLAY", f"TRIGGER:{trigger}", _fold(f"DESCRIPTION:{_esc(title.strip())}"), "END:VALARM"]
        L.append("END:VEVENT")
    L.append("END:VCALENDAR")
    return "\r\n".join(L) + "\r\n"
