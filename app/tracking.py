"""Live package status through the 17TRACK API (one key covers UPS, USPS, FedEx,
DHL, Amazon and ~3000 more). Free account: 100 new tracking numbers/month.

Only packages with a tracking number are sent to 17TRACK — just the number,
nothing from the message. Delivered packages close themselves.
"""
import time

import httpx

from . import db

API = "https://api.17track.net/track/v2.2"
EVERY = 2 * 3600
state = {"enabled": False, "error": None, "checked": None, "quota": None}


def _key(con):
    return db.get_setting(con, "track17_key")


def _post(con, path: str, body) -> dict:
    r = httpx.post(f"{API}/{path}", json=body, headers={"17token": _key(con), "Content-Type": "application/json"}, timeout=30)
    if r.status_code == 401:
        raise RuntimeError("17TRACK rejected the key")
    r.raise_for_status()
    j = r.json()
    if j.get("code") not in (0, None):
        raise RuntimeError(f"17TRACK error {j.get('code')}: {j.get('data')}")
    return j.get("data") or {}


def parse(acc: dict) -> dict:
    """Status / last event / ETA from one accepted entry (v2.2 shape, tolerant of older ones)."""
    ti = acc.get("track_info") or {}
    latest = ti.get("latest_status") or {}
    ev = ti.get("latest_event") or {}
    status = latest.get("status") or ""
    if not status and "track" in acc:                       # v1-style fallback
        status = {40: "Delivered", 10: "InTransit", 0: "NotFound", 50: "Exception", 60: "Expired"}.get(acc["track"].get("e"), "")
        z0 = acc["track"].get("z0") or {}
        ev = {"description": z0.get("z"), "location": z0.get("a"), "time_iso": z0.get("c")}
    eta = (((ti.get("time_metrics") or {}).get("estimated_delivery_date") or {}).get("from") or "")[:10] or None
    desc = " · ".join(x for x in (ev.get("description"), ev.get("location")) if x)
    return {"status": status, "event": desc or None, "eta": eta, "delivered": status == "Delivered"}


def check(con) -> dict:
    if not _key(con):
        state["enabled"] = False
        return {"skipped": "no key"}
    state["enabled"] = True
    rows = con.execute("SELECT id, tracking, track_registered FROM items WHERE kind='package' AND status='open' "
                       "AND tracking IS NOT NULL").fetchall()
    new = [r["tracking"] for r in rows if not r["track_registered"]][:40]
    if new:
        data = _post(con, "register", [{"number": n} for n in new])
        ok = {a.get("number") for a in data.get("accepted", [])}
        # Already-registered numbers come back rejected with a "registered" error — treat as fine.
        ok |= {r.get("number") for r in data.get("rejected", []) if "regist" in str(r.get("error", "")).lower()}
        for n in ok:
            con.execute("UPDATE items SET track_registered=1 WHERE tracking=?", (n,))
        con.commit()
    reg = [r["tracking"] for r in con.execute("SELECT tracking FROM items WHERE kind='package' AND status='open' "
                                              "AND tracking IS NOT NULL AND track_registered=1")]
    updated = 0
    for i in range(0, len(reg), 40):
        data = _post(con, "gettrackinfo", [{"number": n} for n in reg[i:i + 40]])
        for acc in data.get("accepted", []):
            p = parse(acc)
            con.execute("UPDATE items SET track_status=?, track_event=?, track_checked=?, due=COALESCE(due, ?), "
                        "status=CASE WHEN ? THEN 'delivered' ELSE status END WHERE tracking=?",
                        (p["status"], p["event"], time.time(), p["eta"], p["delivered"], acc.get("number")))
            updated += 1
    con.commit()
    state.update(checked=time.time(), error=None)
    return {"registered": len(new), "updated": updated}


def loop():
    con = db.connect()
    time.sleep(120)
    while True:
        try:
            check(con)
        except Exception as e:
            state["error"] = f"{type(e).__name__}: {e}"
        time.sleep(EVERY)
