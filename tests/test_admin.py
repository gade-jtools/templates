"""The admin pages: people, settings and the audit log, for admins only."""
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from kernel import people as people_mod
from kernel.config import settings
from kernel.keycloak import keycloak_admin, keycloak_manage
from kernel.main import ROLES, app

from .test_api import as_, new_job, world  # noqa: F401  (fixtures)
from .test_engine import db

client = TestClient(app)
REALM = "t-api-test"


def call(as_, method, path, user="admin1", **json):
    return client.request(method, f"/api/_admin{path}", headers=as_(user), json=json or None)


def sign_in(username, password):
    return httpx.post(f"{settings.keycloak_url}/realms/{REALM}/protocol/openid-connect/token", data={
        "grant_type": "password", "client_id": settings.client_id, "username": username, "password": password})


def entries(entity_id):
    with db() as c:
        return c.execute("SELECT actor, action, before, after FROM audit_log WHERE entity_id = %s ORDER BY id",
                         (entity_id,)).fetchall()


@pytest.fixture
def add(as_):
    """add(roles) adds a person through the admin pages; they are removed after the test."""
    made = []

    def _add(*roles, **more):
        name = f"new{uuid.uuid4().hex[:8]}"
        r = call(as_, "POST", "/people", **{"username": name, "email": f"{name}@example.test", "first_name": "Nia",
                                            "last_name": name, "roles": list(roles), **more})
        assert r.status_code == 201, r.text
        made.append(r.json()["id"])
        return r.json()
    yield _add
    with keycloak_admin() as kc:
        for uid in made:
            kc.delete(f"/{REALM}/users/{uid}")


@pytest.fixture
def lasting(add):
    """A new person who has chosen their own password, so tests can sign in as them."""
    def _make(*roles):
        p = add(*roles)
        with keycloak_admin() as kc:
            kc.put(f"/{REALM}/users/{p['id']}/reset-password",
                   json={"type": "password", "value": "own-Passw0rd-x", "temporary": False}).raise_for_status()
        token = sign_in(p["username"], "own-Passw0rd-x").raise_for_status().json()
        return p, token
    return _make


def test_only_admins_get_in_and_refusals_are_logged(as_, world):
    calls = [("GET", "/people"), ("GET", "/settings"), ("GET", "/audit"), ("POST", "/people"), ("PATCH", "/settings"),
             ("PATCH", f"/people/{uuid.uuid4()}"), ("POST", f"/people/{uuid.uuid4()}/password")]
    body = {"username": "sneaky", "email": "s@example.test", "first_name": "S", "last_name": "S", "roles": ["admin"]}
    for method, path in calls:
        assert client.request(method, f"/api/_admin{path}").status_code == 401, path
        r = client.request(method, f"/api/_admin{path}", headers=as_("manager1"),
                           json=body if (method, path) == ("POST", "/people") else None)
        assert r.status_code == 403, (path, r.text)
    with db() as c:
        assert c.execute("SELECT count(*) AS n FROM audit_log WHERE action = 'auth.denied' AND actor = %s "
                         "AND after->>'tried' = 'admin'", (world["uid"]("manager1"),)).fetchone()["n"] >= len(calls)


def test_an_admin_sees_no_business_records(as_, world):
    job = new_job(as_, world)
    assert client.get("/api/work_order", headers=as_("admin1")).status_code == 403
    assert client.get(f"/api/work_order/{job['id']}", headers=as_("admin1")).status_code == 404
    s = client.get("/api/_spec", headers=as_("admin1")).json()
    assert s["admin"] and s["forms"] == {} and s["entities"] == {}
    assert not client.get("/api/_spec", headers=as_("manager1")).json()["admin"]


def test_a_new_person_must_choose_their_own_password(as_, add):
    p = add("technician")
    assert p["roles"] == ["technician"] and p["enabled"]
    first = sign_in(p["username"], p["temporary_password"])
    assert first.status_code == 400 and "not fully set up" in first.text       # right password, must be changed
    assert "Invalid user credentials" in sign_in(p["username"], "wrong").text
    listed = next(x for x in call(as_, "GET", "/people").json()["items"] if x["id"] == p["id"])
    assert listed == {k: v for k, v in p.items() if k != "temporary_password"}
    log = entries(p["id"])
    assert [e["action"] for e in log] == ["person.added"] and p["temporary_password"] not in str(log)


def test_roles_details_and_blocking(as_, lasting):
    p, token = lasting("requester")
    r = call(as_, "PATCH", f"/people/{p['id']}", first_name="Ada", roles=["dispatcher", "manager"])
    assert r.status_code == 200 and r.json()["name"].startswith("Ada ") and r.json()["roles"] == ["dispatcher", "manager"]
    fresh = sign_in(p["username"], "own-Passw0rd-x").json()
    me = client.get("/api/me", headers={"Authorization": f"Bearer {fresh['access_token']}"}).json()
    assert me["roles"] == ["dispatcher", "manager"]

    assert call(as_, "PATCH", f"/people/{p['id']}", enabled=False).json()["enabled"] is False
    assert "disabled" in sign_in(p["username"], "own-Passw0rd-x").text.lower()
    renew = httpx.post(f"{settings.keycloak_url}/realms/{REALM}/protocol/openid-connect/token", data={
        "grant_type": "refresh_token", "client_id": settings.client_id, "refresh_token": token["refresh_token"]})
    assert renew.status_code == 400                                             # open sessions end too
    last = entries(p["id"])[-2:]
    assert last[0]["after"]["roles"] == ["dispatcher", "manager"] and last[1]["after"] == {"enabled": False}


def test_a_new_password_replaces_the_old_one(as_, lasting):
    p, _ = lasting("requester")
    r = call(as_, "POST", f"/people/{p['id']}/password")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "Invalid user credentials" in sign_in(p["username"], "own-Passw0rd-x").text
    assert "not fully set up" in sign_in(p["username"], r.json()["temporary_password"]).text
    assert entries(p["id"])[-1]["action"] == "person.password_reset" and entries(p["id"])[-1]["after"] is None


def test_the_last_admin_stays(as_, world, add):
    me = world["uid"]("admin1")
    for change in ({"roles": []}, {"enabled": False}):
        r = call(as_, "PATCH", f"/people/{me}", **change)
        assert r.status_code == 409 and "only admin" in r.json()["detail"], r.text
    other = add("admin")
    call(as_, "PATCH", f"/people/{other['id']}", enabled=False).raise_for_status()
    assert call(as_, "PATCH", f"/people/{me}", roles=[]).status_code == 409     # one who is blocked does not count


def test_someone_no_longer_an_admin_cannot_act_on_an_old_token(as_, lasting):
    p, token = lasting("admin")
    old = {"Authorization": f"Bearer {token['access_token']}"}
    call(as_, "PATCH", f"/people/{p['id']}", roles=["requester"]).raise_for_status()
    r = client.patch(f"/api/_admin/people/{p['id']}", headers=old, json={"roles": ["admin"]})
    assert r.status_code == 403 and "no longer" in r.json()["detail"]
    assert client.patch("/api/_admin/settings", headers=old, json={"tz": "Europe/Paris"}).status_code == 403


def test_bad_people_are_refused(as_, world, add):
    p = add("requester")
    ok = {"username": "someone", "email": "someone@example.test", "first_name": "A", "last_name": "B", "roles": []}
    for change, status in (({"username": p["username"]}, 409), ({"email": p["email"]}, 409), ({"email": "nope"}, 422),
                           ({"username": "a"}, 422), ({"username": "a/../b"}, 422), ({"first_name": " "}, 422),
                           ({"first_name": "<b>"}, 422), ({"roles": ["offline_access"]}, 422), ({"extra": 1}, 422)):
        r = call(as_, "POST", "/people", **{**ok, **change})
        assert r.status_code == status, (change, r.text)
    with keycloak_admin() as kc:
        assert kc.get(f"/{REALM}/users", params={"username": "someone", "exact": "true"}).json() == []
    for uid in (str(uuid.uuid4()), "not-an-id"):
        assert call(as_, "PATCH", f"/people/{uid}", first_name="X").status_code == 404
    assert call(as_, "PATCH", f"/people/{p['id']}").status_code == 422


def test_a_person_half_made_is_removed(monkeypatch):
    name = f"half{uuid.uuid4().hex[:8]}"

    def fail(*a):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(people_mod.People, "_set_roles", fail)
    with keycloak_manage() as kc, pytest.raises(httpx.ConnectError):
        people_mod.People(kc, REALM, ROLES).add(name, f"{name}@example.test", "H", "H", ["requester"])
    with keycloak_admin() as kc:
        assert kc.get(f"/{REALM}/users", params={"username": name, "exact": "true"}).json() == []


def test_the_manage_account_can_do_nothing_but_people():
    with keycloak_manage() as kc:
        assert kc.get(f"/{REALM}/users", params={"max": 1}).status_code == 200
        assert kc.get("/master/users").status_code == 403
        assert kc.get(f"/{REALM}/clients").status_code == 403
        assert kc.put(f"/{REALM}", json={"enabled": False}).status_code == 403
        assert kc.post("", json={"realm": "t-made-up"}).status_code == 403


def test_settings_are_read_and_changed(as_, world):
    before = call(as_, "GET", "/settings").json()
    assert before["calendar"] == {"tz": "UTC", "days": "mon,tue,wed,thu,fri", "hours": "09:00-17:00"}
    was = {s["name"]: s["value"] for s in before["settings"]}
    assert was["cost_limit"] == "1000.00" and was["sla_minutes"]["urgent"] == "4h"
    try:
        after = call(as_, "PATCH", "/settings", sets={"cost_limit": "1,250.50", "sla_minutes.urgent": "90m"}).json()
        now = {s["name"]: s["value"] for s in after["settings"]}
        assert now["cost_limit"] == "1250.50" and now["sla_minutes"] == {**was["sla_minutes"], "urgent": "90m"}
        with db() as c:
            e = c.execute("SELECT actor, before, after FROM audit_log WHERE action = 'settings.changed' ORDER BY id DESC LIMIT 1").fetchone()
        assert e["actor"] == world["uid"]("admin1") and e["before"]["cost_limit"] == 100000 and e["after"]["cost_limit"] == 125050
        log = client.get("/api/_admin/audit", headers=as_("admin1"), params={"action": "settings.changed"}).json()["items"][0]
        assert log["before"]["cost_limit"] == "1000.00" and log["after"]["cost_limit"] == "1250.50"    # as typed
        assert log["after"]["sla_minutes"]["urgent"] == "90m"
    finally:
        call(as_, "PATCH", "/settings", sets={"cost_limit": was["cost_limit"], "sla_minutes.urgent": "4h"}).raise_for_status()
    assert call(as_, "GET", "/settings").json() == before


def test_bad_settings_change_nothing(as_):
    before = call(as_, "GET", "/settings").json()
    for bad in ({"tz": "Mars/Base"}, {"hours": "17:00-09:00"}, {"days": "someday"}, {"sets": {"cost_limit": "lots"}},
                {"sets": {"made_up": "1"}}, {"sets": {"cost_limit": "5", "sla_minutes.urgent": "never"}}, {"workflow": "x"}):
        assert call(as_, "PATCH", "/settings", **bad).status_code == 422, bad
    assert call(as_, "GET", "/settings").json() == before


def test_the_audit_log_hides_what_an_admin_may_not_read(as_, world, lasting):
    secret = f"Private {uuid.uuid4().hex[:8]}"
    job = new_job(as_, world, title=secret)
    r = client.get("/api/_admin/audit", headers=as_("admin1"), params={"entity_id": job["id"]})
    made = next(i for i in r.json()["items"] if i["action"] == "work_order.created")
    assert made["hidden"] and "title" in made["fields"] and made["actor"] == "requester1 Test"
    assert secret not in r.text
    p, token = lasting("admin", "manager")                                       # may read work orders as a manager
    r = client.get("/api/_admin/audit", headers={"Authorization": f"Bearer {token['access_token']}"},
                   params={"entity_id": job["id"], "action": "work_order.created"})
    assert [i["after"]["title"] for i in r.json()["items"]] == [secret]


def test_the_audit_log_is_filtered_and_paged(as_, add):
    p = add("requester")
    get = lambda **q: client.get("/api/_admin/audit", headers=as_("admin1"), params=q).json()   # noqa: E731
    mine = get(entity_id=p["id"])["items"]
    assert [i["subject"] for i in mine] == [p["name"]]
    one = get(limit=1)
    two = get(limit=1, before=one["items"][0]["id"])
    assert one["more"] and two["items"][0]["id"] < one["items"][0]["id"]
    assert {i["action"] for i in get(action="person.added")["items"]} == {"person.added"}
    day = mine[0]["at"][:10]
    assert get(entity_id=p["id"], since=day, until=day)["items"] == mine         # the test tenant's clock is UTC
    assert get(entity_id=p["id"], until="2020-01-01")["items"] == []
    assert "person.added" in one["actions"]


def test_the_first_admin_script(add, capsys, monkeypatch, as_):
    from scripts import add_admin
    p = add("requester")
    monkeypatch.setattr("sys.argv", ["add_admin", "api-test", p["username"], p["email"], "A", "B"])
    assert add_admin.main() == 0 and "now an admin" in capsys.readouterr().out
    assert add_admin.main() == 0 and "already an admin" in capsys.readouterr().out
    with keycloak_manage() as kc:
        assert people_mod.People(kc, REALM, ROLES).one(p["id"])["roles"] == ["admin", "requester"]

    name = f"boss{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr("sys.argv", ["add_admin", "api-test", name, f"{name}@example.test", "Bo", "Ss"])
    try:
        assert add_admin.main() == 0
        out = capsys.readouterr().out                                            # not a terminal: it may be kept
        assert "No password was made" in out and "Temporary password" not in out
    finally:
        with keycloak_admin() as kc:
            for u in kc.get(f"/{REALM}/users", params={"username": name, "exact": "true"}).json():
                kc.delete(f"/{REALM}/users/{u['id']}")
