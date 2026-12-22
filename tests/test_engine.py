"""Workflow engine through the API: moves and their checks, rules, the due-by clock and timers."""
import datetime as dt

import psycopg
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from kernel.config import settings
from kernel.engine import Engine
from kernel.main import SPEC, app

from .test_api import as_, new_job, world  # noqa: F401  (fixtures)

client = TestClient(app)
DB = "tenant_api_test"


def db():
    return psycopg.connect(settings.dsn(DB), row_factory=dict_row)


def move(as_, user, job, name, **fields):
    return client.post(f"/api/work_order/{job['id']}/moves/{name}", headers=as_(user),
                       json={"version": job["version"], **fields})


def ok(r):
    assert r.status_code == 200, r.text
    return r.json()


def timers(job) -> list[str]:
    with db() as c:
        return [r["kind"] for r in c.execute(
            "SELECT kind FROM timers WHERE entity_id = %s AND done_at IS NULL AND NOT cancelled ORDER BY due_at",
            (job["id"],))]


def scheduled_job(as_, world, tech="technician1"):
    job = new_job(as_, world)
    job = ok(move(as_, "approver1", job, "approve"))
    return ok(move(as_, "dispatcher1", job, "schedule", technician=world["tech"][tech]["id"],
                   slot_start="2026-12-22T10:00:00+00:00"))


def test_new_job_gets_a_due_by_and_timers(as_, world):
    job = new_job(as_, world)
    assert job["due_by"] is not None
    assert timers(job) == ["remind_technician", "overdue_dispatcher", "escalate_manager"]


def test_a_job_runs_end_to_end(as_, world):
    job = new_job(as_, world)
    job = ok(move(as_, "approver1", job, "approve"))
    assert job["status"] == "approved" and job["allowed_moves"] == []

    r = move(as_, "dispatcher1", job, "schedule")
    assert r.status_code == 422 and r.json()["detail"]["missing"] == ["technician", "slot_start"]
    job = ok(move(as_, "dispatcher1", job, "schedule", technician=world["tech"]["technician1"]["id"],
                  slot_start="2026-12-22T10:00:00+00:00"))
    assert job["status"] == "scheduled"

    job = ok(move(as_, "technician1", job, "start"))
    r = move(as_, "technician1", job, "complete")
    assert r.status_code == 422 and r.json()["detail"]["missing"] == ["time_entries", "customer_signoff"]

    t = client.post("/api/time_entry", headers=as_("technician1"), json={
        "work_order": job["id"], "technician": world["tech"]["technician1"]["id"],
        "start": "2026-12-22T10:00:00+00:00", "end": "2026-12-22T11:30:00+00:00", "rate": 4000})
    assert t.status_code == 201, t.text
    sig = client.post("/api/attachment", headers=as_("technician1"), json={
        "work_order": job["id"], "kind": "signature", "file": "tenants/api-test/sig-1.png"})
    assert sig.status_code == 201, sig.text
    job = client.get(f"/api/work_order/{job['id']}", headers=as_("technician1")).json()

    job = ok(move(as_, "technician1", job, "complete", customer_signoff=sig.json()["id"]))
    assert job["status"] == "completed"
    assert timers(job) == []
    job = ok(move(as_, "manager1", job, "close"))
    assert job["status"] == "closed"

    history = client.get(f"/api/work_order/{job['id']}/history", headers=as_("manager1")).json()["items"]
    moves = [h["after"]["move"] for h in history if h["action"] == "work_order.moved"]
    assert moves == ["approve", "schedule", "start", "complete", "close"]


def test_wrong_role_is_refused_and_logged(as_, world):
    job = new_job(as_, world)
    r = move(as_, "dispatcher1", job, "approve")
    assert r.status_code == 403
    with db() as c:
        assert c.execute("SELECT count(*) AS n FROM audit_log WHERE entity_id = %s AND action = 'auth.denied'",
                         (job["id"],)).fetchone()["n"] == 1


def test_wrong_state_and_stale_version_are_refused(as_, world):
    job = new_job(as_, world)
    assert move(as_, "technician1", job, "start").status_code in (404, 409)   # not theirs, and not scheduled
    approved = ok(move(as_, "approver1", job, "approve"))
    assert move(as_, "approver1", approved, "approve").status_code == 409     # already approved
    assert move(as_, "approver1", job, "reject", reason="dup").status_code == 409  # old version


def test_moves_take_only_their_own_fields(as_, world):
    job = new_job(as_, world)
    r = move(as_, "approver1", job, "approve", title="sneaky")
    assert r.status_code == 422


def test_priority_change_moves_the_due_by(as_, world):
    job = new_job(as_, world)
    before = dt.datetime.fromisoformat(job["due_by"])
    r = client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                     json={"priority": "urgent", "version": job["version"]})
    after = dt.datetime.fromisoformat(ok(r)["due_by"])
    assert after < before
    assert timers(job) == ["remind_technician", "overdue_dispatcher", "escalate_manager"]


def test_on_hold_pauses_the_clock_and_resume_restarts_it(as_, world):
    job = ok(move(as_, "technician1", scheduled_job(as_, world), "start"))
    job = ok(move(as_, "technician1", job, "hold", reason="waiting for a part"))
    assert timers(job) == []
    with db() as c:
        left = c.execute("SELECT remaining_minutes FROM sla_pauses WHERE entity_id = %s", (job["id"],)).fetchone()
    assert left is not None and left["remaining_minutes"] >= 0
    job = ok(move(as_, "technician1", job, "resume"))
    assert job["status"] == "in_progress"
    assert timers(job) == ["remind_technician", "overdue_dispatcher", "escalate_manager"]


def test_cost_over_the_limit_flags_the_job(as_, world):
    job = scheduled_job(as_, world)
    assert job["cost_limit_exceeded"] is False
    part = {"work_order": job["id"], "part": "Docking station", "quantity": 2, "unit_cost": 30000}
    assert client.post("/api/part_used", headers=as_("technician1"), json=part).status_code == 201
    job = client.get(f"/api/work_order/{job['id']}", headers=as_("technician1")).json()
    assert job["cost_limit_exceeded"] is False                  # 600.00, under 1,000.00
    assert client.post("/api/part_used", headers=as_("technician1"), json=part).status_code == 201
    job = client.get(f"/api/work_order/{job['id']}", headers=as_("technician1")).json()
    assert job["cost_limit_exceeded"] is True                   # 1,200.00


def test_due_timers_notify_the_right_people(as_, world):
    job = scheduled_job(as_, world)
    engine = Engine(SPEC)
    with db() as c:
        far = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=60)
        fired = engine.run_due_timers(c, at=far)
        c.commit()
        notes = c.execute("SELECT to_user, to_role FROM notifications WHERE entity_id = %s ORDER BY id",
                          (job["id"],)).fetchall()
        assert c.execute("SELECT count(*) AS n FROM email_outbox o JOIN notifications n ON n.id = o.notification_id "
                         "WHERE n.entity_id = %s", (job["id"],)).fetchone()["n"] == 3
    assert any(job["number"] in f for f in fired)
    tech_user = world["uid"]("technician1")
    assert notes == [{"to_user": tech_user, "to_role": None},
                     {"to_user": None, "to_role": "dispatcher"},
                     {"to_user": None, "to_role": "manager"}]
    assert timers(job) == []
    mine = client.get("/api/notifications", headers=as_("dispatcher1")).json()["items"]
    due = dt.datetime.fromisoformat(job["due_by"])                # the test tenant's clock is UTC
    late = next(n["message"] for n in mine if job["number"] in n["message"] and "past its due-by" in n["message"])
    assert f"({due:%a} {due.day} {due:%b %Y, %H:%M} UTC)" in late
    assert any(job["number"] in n["message"] for n in mine)


def test_technician_logs_time_only_as_themselves(as_, world):
    job = new_job(as_, world)
    job = ok(move(as_, "approver1", job, "approve"))
    job = ok(move(as_, "dispatcher1", job, "schedule", technician=world["tech"]["technician1"]["id"],
                  slot_start="2026-12-22T10:00:00+00:00"))
    entry = {"work_order": job["id"], "start": "2026-12-22T10:00:00+00:00",
             "end": "2026-12-22T11:00:00+00:00", "rate": 4000}

    # Naming a colleague is refused; leaving it out means "me".
    r = client.post("/api/time_entry", headers=as_("technician1"),
                    json={**entry, "technician": world["tech"]["technician2"]["id"]})
    assert r.status_code == 403 and "only name yourself" in r.text
    r = client.post("/api/time_entry", headers=as_("technician1"), json=entry)
    assert r.status_code == 201 and r.json()["technician"] == world["tech"]["technician1"]["id"]


def test_job_cost_adds_parts_and_time_from_the_spec_rollup(as_, world):
    job = scheduled_job(as_, world)
    r = client.post("/api/part_used", headers=as_("technician1"),
                    json={"work_order": job["id"], "part": "Cable", "quantity": 3, "unit_cost": 1250})
    assert r.status_code == 201, r.text
    r = client.post("/api/time_entry", headers=as_("technician1"),     # technician: filled in as themselves
                    json={"work_order": job["id"], "start": "2026-12-22T10:00:00+00:00",
                          "end": "2026-12-22T11:30:00+00:00", "rate": 4000})
    assert r.status_code == 201, r.text
    with db() as c:
        # 3 x 12.50 + 1.5 h x 40.00 = 37.50 + 60.00 = 97.50
        assert Engine(SPEC).cost(c, "work_order", job["id"]) == 9750
