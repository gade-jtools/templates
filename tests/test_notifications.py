"""In-app notifications: who sees them, and that each person's read marks are their own."""
import uuid

import pytest
from fastapi.testclient import TestClient

from kernel.engine import Engine
from kernel.main import SPEC, app

from .test_api import as_, world  # noqa: F401  (fixtures)
from .test_engine import db
from .test_standins import clean, name  # noqa: F401  (clean: a fixture)

client = TestClient(app)


@pytest.fixture
def tell():
    """tell(role=..., user=..., ...) adds a notification as the engine does, and returns its id."""
    def add(message="Something happened", entity="work_order", rid=None, **to):
        with db() as c:
            Engine(SPEC).notify(c, entity, message, rid=rid or uuid.uuid4(), **to)
            return c.execute("SELECT max(id) AS id FROM notifications").fetchone()["id"]
    return add


def get(as_, user, **params):
    r = client.get("/api/notifications", headers=as_(user), params=params)
    assert r.status_code == 200, r.text
    return r.json()


def read(as_, user, **body):
    return client.post("/api/notifications/read", headers=as_(user), json=body)


def ids(page):
    return [n["id"] for n in page["items"]]


def test_a_role_notification_read_by_one_person_stays_unread_for_the_others(as_, world, tell):
    n = tell(role="requester")
    before = get(as_, "requester1")["unread"]
    r = read(as_, "requester1", ids=[n])
    assert r.status_code == 200 and r.json() == {"unread": before - 1}
    assert n not in ids(get(as_, "requester1")) and n in ids(get(as_, "requester2"))
    seen = next(i for i in get(as_, "requester1", unread=False)["items"] if i["id"] == n)
    assert seen["read_at"]
    assert read(as_, "requester1", ids=[n]).json() == {"unread": before - 1}       # again: no change


def test_nobody_sees_or_marks_what_was_not_sent_to_them(as_, world, tell):
    n = tell(user=world["uid"]("technician1"), as_role="technician")
    for other in ("technician2", "manager1"):
        assert n not in ids(get(as_, other, unread=False))
        assert read(as_, other, ids=[n]).status_code == 200                        # ignored
    with db() as c:
        assert c.execute("SELECT count(*) AS n FROM notification_reads WHERE notification_id = %s",
                         (n,)).fetchone()["n"] == 0
    assert n in ids(get(as_, "technician1"))


def test_marking_all_read_leaves_what_arrived_since(as_, world, tell):
    tell(role="manager")
    seen = tell(role="manager")
    later = tell(role="manager")
    assert read(as_, "manager1", up_to=seen).json() == {"unread": 1}
    assert ids(get(as_, "manager1")) == [later]


def test_older_notifications_come_a_page_at_a_time(as_, world, tell):
    made = [tell(role="dispatcher") for _ in range(3)]
    first = get(as_, "dispatcher1", unread=False, limit=2)
    assert ids(first) == [made[2], made[1]] and first["more"] and first["unread"] >= 3
    assert ids(get(as_, "dispatcher1", unread=False, limit=2, before=made[1]))[0] == made[0]


def test_it_opens_on_a_screen_the_person_has(as_, world, tell):
    a, b = tell(role="approver", entity="approval_request"), tell(role="requester", entity="site")
    screens = {n["id"]: n["screen"] for n in get(as_, "approver1")["items"]}
    assert screens[a] == "approval_queue"
    assert {n["id"]: n["screen"] for n in get(as_, "requester1")["items"]}[b] is None


def test_a_stand_in_sees_the_notifications_of_the_role_they_cover(as_, world, tell, clean):
    n = tell(role="approver", entity="approval_request")
    assert n not in ids(get(as_, "requester2"))
    assert name(as_, world["uid"]("requester2")).status_code == 201
    mine = next(i for i in get(as_, "requester2")["items"] if i["id"] == n)
    assert mine["screen"] == "approval_queue"
    read(as_, "requester2", ids=[n])
    assert n in ids(get(as_, "approver1"))                                         # still unread for them


def test_bad_requests_are_refused(as_, world):
    for body in ({}, {"ids": [1], "up_to": 1}, {"ids": ["x"]}, {"ids": [0]}, {"ids": [2**63]}, {"up_to": 0},
                 {"ids": list(range(1, 102))}):
        assert read(as_, "manager1", **body).status_code == 422, body
    assert client.get("/api/notifications").status_code == 401
