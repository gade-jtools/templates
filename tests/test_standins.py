"""Stand-ins: an approver away lends their role to someone else for a date range."""
import datetime as dt

import pytest
import yaml
from fastapi.testclient import TestClient

from kernel import spec
from kernel.main import SPEC, app
from scripts.run_scheduler import standing_in_today
from tests.specs import APPROVALS, WORK_ORDERS_PATH

from .test_api import as_, world  # noqa: F401  (fixtures)
from .test_engine import db, ok

client = TestClient(app)
TODAY = dt.datetime.now(dt.timezone.utc).date()   # the test tenant counts days in UTC


@pytest.fixture
def clean():
    """Stand-ins lend roles to test users, so none may outlive the test that made it."""
    yield
    with db() as c:
        c.execute("DELETE FROM stand_in")


def name(as_, who, starts=TODAY, ends=TODAY + dt.timedelta(days=3), by="approver1", **extra):
    return client.post("/api/stand_in", headers=as_(by), json={
        "stand_in": who, "starts": starts.isoformat(), "ends": ends.isoformat(), **extra})


def test_a_stand_in_approves_while_the_approver_is_away(as_, world, clean):
    req2 = world["uid"]("requester2")
    request = client.post("/api/approval_request", headers=as_("requester1"),
                          json={"title": "Projector", "amount": 30000}).json()
    # Before: requester2 cannot see or decide it.
    assert client.get(f"/api/approval_request/{request['id']}", headers=as_("requester2")).status_code == 404

    picks = client.get("/api/_people/choices", headers=as_("approver1"),
                       params={"entity": "stand_in", "field": "stand_in"}).json()["items"]
    assert req2 in {p["id"] for p in picks} and world["uid"]("approver1") not in {p["id"] for p in picks}
    r = name(as_, req2, note="On leave")
    assert r.status_code == 201, r.text
    assert r.json()["approver"] == world["uid"]("approver1")

    me = client.get("/api/_spec", headers=as_("requester2")).json()
    assert {"approvals", "approval_queue", "stand_ins"} <= set(me["forms"])
    assert "name_stand_in" not in me["forms"]                       # cannot pass the role on
    assert [s["until"] for s in me["standing_in_for"]] == [(TODAY + dt.timedelta(days=3)).isoformat()]

    request = client.get(f"/api/approval_request/{request['id']}", headers=as_("requester2")).json()
    assert "approve_request" in request["allowed_moves"]
    done = ok(client.post(f"/api/approval_request/{request['id']}/moves/approve_request",
                          headers=as_("requester2"), json={"version": request["version"]}))
    assert done["status"] == "approved" and done["updated_by"] == req2

    r = name(as_, world["uid"]("requester1"), by="requester2")
    assert r.status_code == 403

    with db() as c:
        assert req2 in standing_in_today(c, "approver")             # approver emails reach them too
        assert standing_in_today(c, "manager") == []


def test_a_stand_in_still_cannot_decide_their_own_request(as_, world, clean):
    assert name(as_, world["uid"]("requester1")).status_code == 201
    mine = client.post("/api/approval_request", headers=as_("requester1"), json={"title": "Bag", "amount": 4000}).json()
    mine = client.get(f"/api/approval_request/{mine['id']}", headers=as_("requester1")).json()
    assert "approve_request" not in mine["allowed_moves"]
    r = client.post(f"/api/approval_request/{mine['id']}/moves/approve_request", headers=as_("requester1"),
                    json={"version": mine["version"]})
    assert r.status_code == 403


def test_outside_its_dates_a_stand_in_has_no_rights(as_, world, clean):
    later = TODAY + dt.timedelta(days=10)
    assert name(as_, world["uid"]("requester2"), starts=later, ends=later).status_code == 201
    me = client.get("/api/_spec", headers=as_("requester2")).json()
    assert "approval_queue" not in me["forms"] and me["standing_in_for"] == []


def test_stand_in_records_are_checked(as_, world, clean):
    me = world["uid"]("approver1")
    r = name(as_, me)
    assert r.status_code == 422 and "cannot be the same as approver" in r.json()["detail"]
    r = name(as_, world["uid"]("requester2"), starts=TODAY, ends=TODAY - dt.timedelta(days=1))
    assert r.status_code == 422 and "cannot be before starts" in r.json()["detail"]
    r = name(as_, world["uid"]("requester2"), approver=world["uid"]("manager1"))
    assert r.status_code == 422 and "always you" in r.json()["detail"]


def test_stand_ins_must_lend_from_a_self_field():
    ap = yaml.safe_load(APPROVALS)
    del ap["entities"]["stand_in"]["approver"]["self"]
    with pytest.raises(spec.SpecError) as e:
        spec.parse_many([WORK_ORDERS_PATH.read_text(), yaml.safe_dump(ap)])
    assert any("must be 'self'" in p for p in e.value.problems)
    assert SPEC.stand_ins.role == "approver"
