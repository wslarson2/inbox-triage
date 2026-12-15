from app import notify


def test_repeat_emails_alert_once(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda con, title, body, **k: sent.append(title) or True)
    notify._seen.clear()
    m = {"source": "gmail", "sender": "security-noreply@linkedin.com", "sender_name": "LinkedIn",
         "subject": "William, please verify your new device"}
    for _ in range(6):
        notify.message(None, m, {"importance": 3, "summary": "verify new device"}, [])
    assert sent == ["Email from LinkedIn"]
    notify.message(None, dict(m, subject="Something else"), {"importance": 3}, [])
    assert len(sent) == 2
    t = {"source": "sms", "sender": "+18085550000", "subject": None}
    notify.message(None, t, {"importance": 3, "summary": "hi"}, [])
    notify.message(None, t, {"importance": 3, "summary": "hi"}, [])
    assert len(sent) == 4
