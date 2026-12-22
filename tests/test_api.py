"""Internal API: generated routes, permissions from the spec's roles, versions and the audit log."""
import uuid

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from kernel.config import settings
from kernel.main import app

from .conftest import API_TENANT

client = TestClient(app)


@pytest.fixture(scope="module")
def as_(api_tenant):
    tokens: dict[str, str] = {}

    def headers(username: str) -> dict:
        if username not in tokens:
            r = httpx.post(
                f"{settings.keycloak_url}/realms/t-{API_TENANT}/protocol/openid-connect/token",
                data={"grant_type": "password", "client_id": settings.client_id,
                      "username": username, "password": api_tenant[username]["password"]},
                timeout=10)
            r.raise_for_status()
            tokens[username] = r.json()["access_token"]
        return {"Authorization": f"Bearer {tokens[username]}"}
    return headers


@pytest.fixture(scope="module")
def world(as_):
    """A site, an asset and a technician record for technician1, made by the manager."""
    def uid(user):
        return client.get("/api/me", headers=as_(user)).json()["user_id"]

    tag = uuid.uuid4().hex[:6]
    site = client.post("/api/site", headers=as_("manager1"), json={"name": f"HQ {tag}"})
    assert site.status_code == 201, site.text
    asset = client.post("/api/asset", headers=as_("manager1"),
                        json={"serial": f"LT-{tag}", "model": "Laptop", "site": site.json()["id"]})
    assert asset.status_code == 201, asset.text
    techs = {}
    for t in ("technician1", "technician2"):
        found = client.get("/api/technician", headers=as_("manager1"), params={"user": uid(t)}).json()["items"]
        techs[t] = found[0] if found else client.post(
            "/api/technician", headers=as_("manager1"), json={"user": uid(t), "skills": ["laptops"]}).json()
    return {"site": site.json(), "asset": asset.json(), "tech": techs, "uid": uid}


def new_job(as_, world, user="requester1", title="Laptop will not boot"):
    r = client.post("/api/work_order", headers=as_(user),
                    json={"title": title, "site": world["site"]["id"], "asset": world["asset"]["id"]})
    assert r.status_code == 201, r.text
    return r.json()


def audit_actions(entity_id: str) -> list[str]:
    """Audit actions for a record, leaving out the engine's own rule entries."""
    with psycopg.connect(settings.dsn("tenant_api_test"), row_factory=dict_row) as c:
        return [r["action"] for r in c.execute(
            "SELECT action FROM audit_log WHERE entity_id = %s AND action <> 'rule.applied' ORDER BY id",
            (entity_id,))]


def test_requester_creates_a_job_for_themselves(as_, world):
    job = new_job(as_, world)
    assert job["number"].startswith("WO-")
    assert job["status"] == "requested" and job["priority"] == "normal"
    assert job["requester"] == world["uid"]("requester1")
    assert audit_actions(job["id"]) == ["work_order.created"]


def test_status_and_computed_fields_cannot_be_set(as_, world):
    for body in ({"status": "closed"}, {"due_by": "2027-01-01T00:00:00+00:00"}, {"number": "WO-1"}):
        r = client.post("/api/work_order", headers=as_("requester1"),
                        json={"title": "x", "site": world["site"]["id"], **body})
        assert r.status_code == 422, body


def test_bad_values_are_refused(as_, world):
    r = client.post("/api/work_order", headers=as_("requester1"),
                    json={"title": "x", "site": world["site"]["id"], "priority": "whenever"})
    assert r.status_code == 422 and "one of" in r.json()["detail"]
    r = client.post("/api/work_order", headers=as_("requester1"), json={"title": "x"})
    assert r.status_code == 422 and "site" in r.json()["detail"]


def test_requesters_see_only_their_own_jobs(as_, world):
    mine = new_job(as_, world, "requester1")
    other = new_job(as_, world, "requester2")
    seen = {j["id"] for j in client.get("/api/work_order", headers=as_("requester1")).json()["items"]}
    assert mine["id"] in seen and other["id"] not in seen
    assert client.get(f"/api/work_order/{other['id']}", headers=as_("requester1")).status_code == 404


def test_technician_sees_a_job_only_once_assigned(as_, world):
    job = new_job(as_, world)
    tech = world["tech"]["technician1"]
    assert client.get(f"/api/work_order/{job['id']}", headers=as_("technician1")).status_code == 404
    r = client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                     json={"technician": tech["id"], "version": job["version"]})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == job["version"] + 1
    assert client.get(f"/api/work_order/{job['id']}", headers=as_("technician1")).status_code == 200
    assert client.get(f"/api/work_order/{job['id']}", headers=as_("technician2")).status_code == 404


def test_allowed_moves_follow_state_and_role(as_, world):
    job = new_job(as_, world)
    assert client.get(f"/api/work_order/{job['id']}", headers=as_("approver1")).json()["allowed_moves"] == ["approve", "reject"]
    assert client.get(f"/api/work_order/{job['id']}", headers=as_("requester1")).json()["allowed_moves"] == []


def test_technician_adds_parts_only_to_their_own_jobs(as_, world):
    job = new_job(as_, world)
    tech = world["tech"]["technician1"]
    client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                 json={"technician": tech["id"], "version": job["version"]})
    ok = client.post("/api/part_used", headers=as_("technician1"),
                     json={"work_order": job["id"], "part": "SSD 512 GB", "quantity": 1, "unit_cost": 6500})
    assert ok.status_code == 201, ok.text
    refused = client.post("/api/part_used", headers=as_("technician2"),
                          json={"work_order": job["id"], "part": "SSD", "quantity": 1, "unit_cost": 1})
    assert refused.status_code == 403
    parts = client.get("/api/part_used", headers=as_("technician1"), params={"work_order": job["id"]}).json()["items"]
    assert [p["part"] for p in parts] == ["SSD 512 GB"]
    assert client.get("/api/part_used", headers=as_("technician2"), params={"work_order": job["id"]}).json()["items"] == []


def test_money_must_be_minor_units(as_, world):
    job = new_job(as_, world)
    client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                 json={"technician": world["tech"]["technician1"]["id"], "version": job["version"]})
    r = client.post("/api/part_used", headers=as_("technician1"),
                    json={"work_order": job["id"], "part": "Cable", "quantity": 1, "unit_cost": 12.5})
    assert r.status_code == 422 and "minor units" in r.json()["detail"]


def test_stale_version_is_refused(as_, world):
    job = new_job(as_, world)
    first = client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                         json={"priority": "high", "version": job["version"]})
    assert first.status_code == 200
    stale = client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                         json={"priority": "urgent", "version": job["version"]})
    assert stale.status_code == 409


def test_refused_change_is_logged(as_, world):
    job = new_job(as_, world)
    r = client.patch(f"/api/work_order/{job['id']}", headers=as_("requester1"),
                     json={"title": "changed", "version": job["version"]})
    assert r.status_code == 403
    assert audit_actions(job["id"]) == ["work_order.created", "auth.denied"]


def test_history_shows_changes_with_before_and_after(as_, world):
    job = new_job(as_, world)
    client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                 json={"priority": "urgent", "version": job["version"]})
    items = client.get(f"/api/work_order/{job['id']}/history", headers=as_("manager1")).json()["items"]
    items = [i for i in items if i["action"] != "rule.applied"]
    assert [i["action"] for i in items] == ["work_order.created", "work_order.updated"]
    assert items[1]["before"] == {"priority": "normal"} and items[1]["after"] == {"priority": "urgent"}


def test_paging_with_a_cursor(as_, world):
    for i in range(3):
        new_job(as_, world, "requester2", title=f"page {i}")
    page1 = client.get("/api/work_order", headers=as_("requester2"), params={"limit": 2}).json()
    assert len(page1["items"]) == 2 and page1["next_cursor"]
    page2 = client.get("/api/work_order", headers=as_("requester2"),
                       params={"limit": 2, "cursor": page1["next_cursor"]}).json()
    assert not {j["id"] for j in page1["items"]} & {j["id"] for j in page2["items"]}


def test_unknown_entity_and_filter(as_, world):
    assert client.get("/api/invoice", headers=as_("manager1")).status_code == 404
    assert client.get("/api/work_order", headers=as_("manager1"), params={"colour": "red"}).status_code == 422


def test_status_filter_takes_several_statuses(as_, world):
    r = client.get("/api/work_order", headers=as_("manager1"), params={"status": "scheduled,on_hold", "limit": 200})
    assert r.status_code == 200
    assert {j["status"] for j in r.json()["items"]} <= {"scheduled", "on_hold"}
    assert client.get("/api/work_order", headers=as_("manager1"), params={"status": "scheduled,lost"}).status_code == 422


def test_requester_may_not_read_technicians(as_, world):
    assert client.get("/api/technician", headers=as_("requester1")).status_code == 403
