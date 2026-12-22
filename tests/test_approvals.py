"""Approvals: its own workflow, and the link with Work orders when a job goes over its cost limit."""
import contextlib

import pytest
import yaml
from fastapi.testclient import TestClient

from kernel import spec
from kernel.engine import Engine
from kernel.main import SPEC, app
from tests.specs import APPROVALS, WORK_ORDERS_PATH

from .test_api import as_, new_job, world  # noqa: F401  (fixtures)
from .test_engine import db, move, ok, scheduled_job

client = TestClient(app)
PART = {"part": "Logic board", "quantity": 1, "unit_cost": 60000}       # 600.00 each; the limit is 1,000.00


def get(as_, user, entity, rid):
    r = client.get(f"/api/{entity}/{rid}", headers=as_(user))
    assert r.status_code == 200, r.text
    return r.json()


def decide(as_, user, req, name, **fields):
    return client.post(f"/api/approval_request/{req['id']}/moves/{name}", headers=as_(user),
                       json={"version": req["version"], **fields})


def requests_for(job) -> list[dict]:
    with db() as c:
        return c.execute("SELECT * FROM approval_request WHERE subject_id = %s ORDER BY created_at",
                         (job["id"],)).fetchall()


@contextlib.contextmanager
def level1_limit(minor: int):
    with db() as c:
        old = c.execute("SELECT value FROM tenant_config WHERE key = 'approval_level1_limit'").fetchone()
        c.execute("UPDATE tenant_config SET value = %s WHERE key = 'approval_level1_limit'", (str(minor),))
    try:
        yield
    finally:
        with db() as c:
            c.execute("UPDATE tenant_config SET value = %s WHERE key = 'approval_level1_limit'",
                      (str(old["value"]) if old else "500000",))


def overspent_job(as_, world):
    """A job in progress whose parts come to 1,200.00, with a time entry and a signature ready."""
    job = ok(move(as_, "technician1", scheduled_job(as_, world), "start"))
    for _ in range(2):
        assert client.post("/api/part_used", headers=as_("technician1"),
                           json={**PART, "work_order": job["id"]}).status_code == 201
    assert client.post("/api/time_entry", headers=as_("technician1"), json={
        "work_order": job["id"], "start": "2026-12-22T10:00:00+00:00",
        "end": "2026-12-22T10:30:00+00:00", "rate": 0}).status_code == 201
    sig = client.post("/api/attachment", headers=as_("technician1"), json={
        "work_order": job["id"], "kind": "signature", "file": "tenants/api-test/sig.png"}).json()
    return get(as_, "technician1", "work_order", job["id"]), sig


def test_overspend_raises_one_request_and_the_job_waits(as_, world):
    job, sig = overspent_job(as_, world)
    assert job["cost_limit_exceeded"] is True
    reqs = requests_for(job)
    assert len(reqs) == 1                                   # the second part did not raise another
    req = reqs[0]
    assert req["status"] == "submitted" and req["amount"] == 120000
    assert req["subject_type"] == "work_order" and req["subject_label"] == job["number"]
    assert req["requester"] == world["uid"]("technician1")  # who is spending, not who reported the fault
    assert req["kind"] == "work_order_cost"
    assert req["title"] == f"Cost over limit: {job['number']} \u201c{job['title']}\u201d"
    assert req["details"] == (f"Parts and time on {job['number']} come to 1,200.00, over the limit of 1,000.00. "
                              "The job cannot be completed until this is approved.")

    with db() as c:
        told = c.execute("SELECT to_role, message FROM notifications WHERE entity = 'approval_request' "
                         "AND entity_id = %s", (req["id"],)).fetchall()
    assert [t["to_role"] for t in told] == ["approver"]

    # The technician sees why they cannot finish, and the server refuses it too.
    assert "complete" not in job["allowed_moves"]
    assert job["blocked_moves"]["complete"].startswith(f"waiting for approval {req['number']}")
    r = move(as_, "technician1", job, "complete", customer_signoff=sig["id"])
    assert r.status_code == 409 and req["number"] in r.json()["detail"]

    # Within the level-1 limit, the approver decides alone.
    queued = client.get("/api/approval_request", headers=as_("approver1"), params={"status": "submitted"}).json()
    mine = next(i for i in queued["items"] if i["id"] == str(req["id"]))
    assert set(mine["allowed_moves"]) == {"approve_request", "return_request", "reject_request"}
    assert ok(decide(as_, "approver1", mine, "approve_request"))["status"] == "approved"

    job = get(as_, "technician1", "work_order", job["id"])
    assert "complete" in job["allowed_moves"] and job["blocked_moves"] == {}
    assert ok(move(as_, "technician1", job, "complete", customer_signoff=sig["id"]))["status"] == "completed"


def test_rejected_cost_puts_the_job_on_hold_and_resuming_asks_again(as_, world):
    job, _ = overspent_job(as_, world)
    req = get(as_, "approver1", "approval_request", requests_for(job)[0]["id"])
    r = decide(as_, "approver1", req, "reject_request")
    assert r.status_code == 422 and r.json()["detail"]["missing"] == ["decision_note"]
    ok(decide(as_, "approver1", req, "reject_request", decision_note="Replace the laptop instead"))

    job = get(as_, "technician1", "work_order", job["id"])
    assert job["status"] == "on_hold"
    assert job["reason"] == f"Cost approval {req['number']} was rejected: Replace the laptop instead"
    with db() as c:
        told = c.execute("SELECT to_role FROM notifications WHERE entity = 'approval_request' AND entity_id = %s "
                         "ORDER BY id", (req["id"],)).fetchall()
        held = c.execute("SELECT actor, after FROM audit_log WHERE entity = 'work_order' AND entity_id = %s "
                         "AND action = 'work_order.moved' ORDER BY id DESC LIMIT 1", (job["id"],)).fetchone()
    assert [t["to_role"] for t in told] == ["approver", "dispatcher"]
    assert held["actor"] == "system" and held["after"]["move"] == "hold"

    # Back at work while still over the limit: a fresh request, and completion waits again.
    job = ok(move(as_, "technician1", job, "resume"))
    reqs = requests_for(job)
    assert [r["status"] for r in reqs] == ["rejected", "submitted"]
    assert "complete" in job["blocked_moves"]


def test_over_the_level1_limit_a_manager_decides_too(as_, world):
    with level1_limit(50000):                               # 500.00 for this test
        req = client.post("/api/approval_request", headers=as_("requester1"),
                          json={"title": "Two monitors", "amount": 80000, "details": "For the help desk"})
        assert req.status_code == 201, req.text
        req = get(as_, "approver1", "approval_request", req.json()["id"])
        assert set(req["allowed_moves"]) == {"send_up", "return_request", "reject_request"}
        r = decide(as_, "approver1", req, "approve_request")
        assert r.status_code == 409 and "a manager must approve it too" in r.json()["detail"]

        req = ok(decide(as_, "approver1", req, "send_up"))
        assert req["status"] == "level_2"
        assert ok(decide(as_, "manager1", req, "approve_level2"))["status"] == "approved"

        small = client.post("/api/approval_request", headers=as_("requester1"),
                            json={"title": "Cables", "amount": 2000}).json()
        small = get(as_, "approver1", "approval_request", small["id"])
        r = decide(as_, "approver1", small, "send_up")
        assert r.status_code == 409 and "approve it here" in r.json()["detail"]


def test_returned_request_comes_back_with_more_details(as_, world):
    req = client.post("/api/approval_request", headers=as_("requester1"),
                      json={"title": "Desk chair", "amount": 15000}).json()
    req = get(as_, "approver1", "approval_request", req["id"])
    req = ok(decide(as_, "approver1", req, "return_request", decision_note="Which model, and why?"))
    assert req["status"] == "returned"

    mine = get(as_, "requester1", "approval_request", req["id"])
    assert mine["allowed_moves"] == ["resubmit"] and mine["decision_note"] == "Which model, and why?"
    again = ok(client.post(f"/api/approval_request/{req['id']}/moves/resubmit", headers=as_("requester1"),
                           json={"version": mine["version"], "details": "Model X, back pain"}))
    assert again["status"] == "submitted"
    # Other requesters cannot see it.
    assert client.get(f"/api/approval_request/{req['id']}", headers=as_("requester2")).status_code == 404


def test_nobody_decides_their_own_request():
    engine = Engine(SPEC)
    m = SPEC.moves["approve_request"]
    row = {"id": "x", "status": "submitted", "requester": "u-1", "amount": 100}
    cfg = {"approval_level1_limit": 500000}
    assert engine.check_move(m, row, "u-1", cfg)[0] == 403
    assert engine.check_move(m, row, "u-2", cfg) is None


# -- spec checks for what links the two templates ---------------------------

def wo_raw() -> dict:
    return yaml.safe_load(WORK_ORDERS_PATH.read_text())


def problems_with(wo: dict, ap: dict | None = None) -> list[str]:
    with pytest.raises(spec.SpecError) as e:
        spec.parse_many([yaml.safe_dump(wo), yaml.safe_dump(ap) if ap else APPROVALS])
    return e.value.problems


def test_waiting_on_an_unknown_state_is_refused():
    wo = wo_raw()
    complete = next(m for m in wo["workflow"]["moves"] if m["name"] == "complete")
    complete["unless_open"]["states"].append("pondering")
    assert any("unknown state 'pondering'" in p for p in problems_with(wo))


def test_move_names_must_be_unique_across_templates():
    ap = yaml.safe_load(APPROVALS)
    ap["workflow"]["moves"][0]["name"] = "approve"           # Work orders has an 'approve' already
    ap["roles"]["approver"]["move"][0] = "approve"
    assert any("move name 'approve' is used twice" in p for p in problems_with(wo_raw(), ap))


def test_an_entity_defined_in_two_templates_is_refused():
    ap = yaml.safe_load(APPROVALS)
    ap["entities"]["site"] = {"name": {"type": "text"}}
    assert any("entity 'site' is defined in two templates" in p for p in problems_with(wo_raw(), ap))


def test_guard_must_name_a_setting_field_that_is_money():
    ap = yaml.safe_load(APPROVALS)
    ap["workflow"]["moves"][0]["guard"] = {"field": "title", "at_most": "approval_level1_limit"}
    assert any("must be money or a number" in p for p in problems_with(wo_raw(), ap))


# -- request types -----------------------------------------------------------

@contextlib.contextmanager
def limit_for(kind: str, minor: int):
    with db() as c:
        c.execute("INSERT INTO tenant_config (key, value) VALUES ('approval_level1_limit_by_kind', %s) "
                  "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (f'{{"{kind}": {minor}}}',))
    try:
        yield
    finally:
        with db() as c:
            c.execute("UPDATE tenant_config SET value = '{}' WHERE key = 'approval_level1_limit_by_kind'")


def test_each_type_can_have_its_own_level1_limit(as_, world):
    with limit_for("expense", 10000):                       # expenses: 100.00; others keep 5,000.00
        expense = client.post("/api/approval_request", headers=as_("requester1"),
                              json={"title": "Taxi", "kind": "expense", "amount": 15000}).json()
        purchase = client.post("/api/approval_request", headers=as_("requester1"),
                               json={"title": "Keyboard", "kind": "purchase", "amount": 15000}).json()
        expense = get(as_, "approver1", "approval_request", expense["id"])
        purchase = get(as_, "approver1", "approval_request", purchase["id"])
        assert "send_up" in expense["allowed_moves"] and "approve_request" not in expense["allowed_moves"]
        assert "approve_request" in purchase["allowed_moves"] and "send_up" not in purchase["allowed_moves"]
        r = decide(as_, "approver1", expense, "approve_request")
        assert r.status_code == 409 and "100.00" in r.json()["detail"]


def test_the_work_order_cost_type_is_for_the_system_only(as_, world):
    r = client.post("/api/approval_request", headers=as_("requester1"),
                    json={"title": "Sneaky", "kind": "work_order_cost", "amount": 100})
    assert r.status_code == 422 and "set by the system only" in r.json()["detail"]
    me = client.get("/api/_spec", headers=as_("requester1")).json()
    assert me["entities"]["approval_request"]["fields"]["kind"]["of"] == ["purchase", "expense", "other"]
    plain = client.post("/api/approval_request", headers=as_("requester1"), json={"title": "Pens", "amount": 500})
    assert plain.json()["kind"] == "purchase"                 # the default
