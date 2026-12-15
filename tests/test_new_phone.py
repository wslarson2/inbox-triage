from app import db


def _m(ext, ts, body="hi", thread="+18085550100", direction="in"):
    return {"source": "sms", "ext_id": ext, "ts": ts, "body": body, "thread": thread,
            "direction": direction, "sender": "+18085550100"}


def test_new_phone_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    c = db.connect()
    db.init()
    assert db.insert_message(c, _m("gm:5", 1000.123))
    # new phone, same number, different text: kept
    assert db.insert_message(c, _m("gm:aa:5", 2000.5, "new"))
    # new phone repeats history: skipped
    assert db.insert_message(c, _m("gm:aa:1", 1000.123)) is None
    # same words later, to someone else, or sent rather than received: kept
    assert db.insert_message(c, _m("gm:aa:2", 1000.9))
    assert db.insert_message(c, _m("gm:aa:3", 1000.123, thread="+18085550199"))
    assert db.insert_message(c, _m("gm:aa:4", 1000.123, direction="out"))
    # group chats follow the new id
    assert db.insert_message(c, _m("gm:9", 3000.0, "g", thread="gm:12"))
    assert db.insert_message(c, _m("gm:aa:9", 3000.0, "g", thread="gm:aa:40")) is None
    assert c.execute("select thread from messages where ext_id='gm:9'").fetchone()[0] == "gm:aa:40"
