"""Approval deadlines (remind, then escalate, in working time) and links in role emails."""

from fastapi.testclient import TestClient

from kernel.engine import Engine
from kernel.main import SPEC, app
from kernel.tenancy import tenant_by_slug
from scripts import run_scheduler

from .test_api import as_, world  # noqa: F401  (fixtures)
from .test_engine import db, ok, scheduled_job

client = TestClient(app)


def pending(req) -> list[str]:
    with db() as c:
        return sorted(r["kind"] for r in c.execute(
            "SELECT kind FROM timers WHERE entity_id = %s AND done_at IS NULL AND NOT cancelled", (req["id"],)))


def new_request(as_, amount=30000):
    r = client.post("/api/approval_request", headers=as_("requester1"), json={"title": "Monitor", "amount": amount})
    assert r.status_code == 201, r.text
    return r.json()


def fire_now(req) -> list[str]:
    with db() as c:
        c.execute("UPDATE timers SET due_at = now() - interval '1 minute' WHERE entity_id = %s "
                  "AND done_at IS NULL AND NOT cancelled", (req["id"],))
        fired = Engine(SPEC).run_due_timers(c)
        told = c.execute("SELECT to_role, message FROM notifications WHERE entity_id = %s AND message LIKE '%%decision%%' "
                         "ORDER BY id", (req["id"],)).fetchall()
    return fired, told


def test_a_new_request_gets_a_reminder_and_an_escalation(as_, world):
    req = new_request(as_)
    assert pending(req) == ["deadline:submitted:escalate:manager", "deadline:submitted:remind:approver"]
    with db() as c:
        due = {r["kind"].split(":")[2]: r["due_at"] for r in c.execute(
            "SELECT kind, due_at FROM timers WHERE entity_id = %s AND NOT cancelled", (req["id"],))}
    assert due["escalate"] > due["remind"]
    fired, told = fire_now(req)
    assert len(fired) == 2
    assert [(t["to_role"], "still waiting" in t["message"]) for t in told] == [("approver", True), ("manager", False)]
    assert all("300.00" in t["message"] for t in told)
    assert told[0]["message"].endswith("(300.00) is still waiting for a decision")
    assert told[1]["message"].endswith("(300.00) has waited too long for a decision")


def test_deciding_cancels_the_deadlines(as_, world):
    req = new_request(as_)
    req = client.get(f"/api/approval_request/{req['id']}", headers=as_("approver1")).json()
    ok(client.post(f"/api/approval_request/{req['id']}/moves/approve_request", headers=as_("approver1"),
                   json={"version": req["version"]}))
    assert pending(req) == []
    fired, told = fire_now(req)
    assert fired == [] and told == []


def test_sent_on_to_a_manager_the_clock_starts_again(as_, world):
    with db() as c:
        c.execute("UPDATE tenant_config SET value = '10000' WHERE key = 'approval_level1_limit'")
    try:
        req = new_request(as_, amount=50000)
        req = client.get(f"/api/approval_request/{req['id']}", headers=as_("approver1")).json()
        ok(client.post(f"/api/approval_request/{req['id']}/moves/send_up", headers=as_("approver1"),
                       json={"version": req["version"]}))
        assert pending(req) == ["deadline:level_2:remind:manager"]
    finally:
        with db() as c:
            c.execute("UPDATE tenant_config SET value = '500000' WHERE key = 'approval_level1_limit'")


def test_role_emails_link_to_the_record(as_, world, monkeypatch):
    req = new_request(as_)
    sent = []
    monkeypatch.setattr(run_scheduler, "recipients", lambda *a, **k: ["approver1@example.test"])
    monkeypatch.setattr(run_scheduler.httpx, "post", lambda url, **kw: (sent.append(kw["json"]), _Ok())[1])
    t = tenant_by_slug("api-test")
    with db() as c:
        c.execute("UPDATE email_outbox SET sent_at = now() WHERE sent_at IS NULL AND notification_id NOT IN "
                  "(SELECT id FROM notifications WHERE entity_id = %s)", (req["id"],))
        run_scheduler.send_outbox(c, t, "token", "pilot@example.test")
    body = next(m["TextBody"] for m in sent if req["number"] in m["TextBody"])
    assert body.endswith(f"/?tenant=api-test#/approval_queue/{req['id']}")
    assert "sign in" in body


def test_a_reminder_to_one_person_links_to_their_screen(as_, world, monkeypatch):
    job = scheduled_job(as_, world)
    with db() as c:
        c.execute("UPDATE timers SET due_at = now() - interval '1 minute' WHERE entity_id = %s "
                  "AND kind = 'remind_technician' AND NOT cancelled", (job["id"],))
        Engine(SPEC).run_due_timers(c)
        n = c.execute("SELECT to_user, link_role FROM notifications WHERE entity_id = %s AND to_user IS NOT NULL",
                      (job["id"],)).fetchone()
    assert n["to_user"] == world["uid"]("technician1") and n["link_role"] == "technician"

    sent = []
    monkeypatch.setattr(run_scheduler, "recipients", lambda *a, **k: ["technician1@example.test"])
    monkeypatch.setattr(run_scheduler.httpx, "post", lambda url, **kw: (sent.append(kw["json"]), _Ok())[1])
    with db() as c:
        c.execute("UPDATE email_outbox SET sent_at = now() WHERE sent_at IS NULL AND notification_id NOT IN "
                  "(SELECT id FROM notifications WHERE entity_id = %s)", (job["id"],))
        run_scheduler.send_outbox(c, tenant_by_slug("api-test"), "token", "pilot@example.test")
    body = next(m["TextBody"] for m in sent if "is due by" in m["TextBody"])
    assert body.endswith(f"#/my_jobs/{job['id']}")


class _Ok:
    def raise_for_status(self):
        return None
