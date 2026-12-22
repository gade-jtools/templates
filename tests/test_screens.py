"""Routes the screens use: each role's screens, file upload and download, and the manager reports."""
import io

import yaml
from fastapi.testclient import TestClient

from tests.specs import APPROVALS_PATH, WORK_ORDERS_PATH, both  # noqa: F401
from kernel import spec
from kernel.main import app

from .test_api import as_, new_job, world  # noqa: F401  (fixtures)
from .test_spec import base, refused

client = TestClient(app)
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def test_each_role_gets_only_its_own_screens(as_, world):
    expect = {
        "requester1": {"request_form", "my_requests", "request_spend", "my_spend_requests"},
        "approver1": {"approvals", "approval_queue", "name_stand_in", "stand_ins"},
        "dispatcher1": {"schedule_board"},
        "technician1": {"my_jobs", "signoff"},
        "manager1": {"reports", "level2_queue"},
    }
    for user, screens in expect.items():
        s = client.get("/api/_spec", headers=as_(user)).json()
        assert set(s["forms"]) == screens, user
    tech = client.get("/api/_spec", headers=as_("technician1")).json()
    assert {m["name"] for m in tech["moves"]} == {"start", "hold", "resume", "complete"}
    assert "part_used" in tech["entities"] and tech["entities"]["part_used"]["can_create"]


def test_every_screen_is_in_the_specs():
    s = spec.load_all([WORK_ORDERS_PATH, APPROVALS_PATH])
    assert len(s.forms) == 13            # 7 for work orders, 6 for approvals


def test_screen_checks_refuse_broken_screens():
    raw = base()
    raw["forms"]["approvals"]["actions"] = ["approve", "teleport"]
    raw["forms"]["my_requests"]["columns"].append("colour")
    raw["forms"]["request_form"]["fields"].remove("site")
    raw["forms"]["reports"]["reports"] = ["profit"]
    problems = refused(raw)
    assert any("'teleport' is not a move" in p for p in problems)
    assert any("work_order.colour" in p for p in problems)
    assert any("required field 'site' is not on the form" in p for p in problems)
    assert any("unknown report 'profit'" in p for p in problems)


def test_upload_and_download_a_signature(as_, world):
    up = client.post("/api/files", headers=as_("technician1"), files={"file": ("sig.png", io.BytesIO(PNG), "image/png")})
    assert up.status_code == 201, up.text
    key = up.json()["file"]
    assert key.startswith("tenants/api-test/uploads/") and key.endswith(".png")

    job = new_job(as_, world)
    client.patch(f"/api/work_order/{job['id']}", headers=as_("dispatcher1"),
                 json={"technician": world["tech"]["technician1"]["id"], "version": job["version"]})
    att = client.post("/api/attachment", headers=as_("technician1"),
                      json={"work_order": job["id"], "kind": "signature", "file": key})
    assert att.status_code == 201, att.text
    got = client.get(f"/api/attachment/{att.json()['id']}/file", headers=as_("technician1"))
    assert got.status_code == 200 and got.content == PNG
    assert client.get(f"/api/attachment/{att.json()['id']}/file", headers=as_("technician2")).status_code == 404


def test_uploads_are_limited_by_type_and_role(as_, world):
    bad = client.post("/api/files", headers=as_("technician1"), files={"file": ("x.exe", io.BytesIO(b"MZ"), "application/octet-stream")})
    assert bad.status_code == 415
    nobody = client.post("/api/files", headers=as_("approver1"), files={"file": ("sig.png", io.BytesIO(PNG), "image/png")})
    assert nobody.status_code == 403


def test_reports_are_for_managers_only(as_, world):
    for name in ("overdue", "cost_per_site"):
        r = client.get(f"/api/reports/{name}", headers=as_("manager1"))
        assert r.status_code == 200, r.text
    sites = client.get("/api/reports/cost_per_site", headers=as_("manager1")).json()["items"]
    assert any(s["site"] == world["site"]["name"] for s in sites)
    assert client.get("/api/reports/overdue", headers=as_("technician1")).status_code == 404


def test_the_screens_page_is_served():
    r = client.get("/")
    assert r.status_code == 200 and "app.js" in r.text


def test_people_names_come_from_the_callers_own_realm(as_, world):
    me = client.get("/api/me", headers=as_("approver1")).json()["user_id"]
    r = client.get(f"/api/_people?ids={me}", headers=as_("requester1"))
    assert r.status_code == 200 and r.json()["names"][me]
    assert client.get("/api/_people?ids=not-an-id", headers=as_("requester1")).status_code == 422
    unknown = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/_people?ids={unknown}", headers=as_("requester1")).json() == {"names": {}}


def test_screens_learn_the_clock_field_from_the_spec(as_, world):
    entities = client.get("/api/_spec", headers=as_("manager1")).json()["entities"]
    assert entities["work_order"]["clock"] == "due_by"
    assert entities["approval_request"]["clock"] is None


def test_only_file_fields_are_downloads(as_, world):
    job = new_job(as_, world)
    for field in ("title", "customer_signoff", "nothing"):
        assert client.get(f"/api/work_order/{job['id']}/{field}", headers=as_("manager1")).status_code == 404
    assert client.get(f"/api/work_order/{job['id']}/history", headers=as_("manager1")).status_code == 200


def test_a_file_outside_the_tenants_storage_is_not_served(as_, world):
    job = new_job(as_, world)
    att = client.post("/api/attachment", headers=as_("requester1"),
                      json={"work_order": job["id"], "kind": "document", "file": "tenants/other-co/uploads/x.pdf"})
    assert att.status_code == 201, att.text
    assert client.get(f"/api/attachment/{att.json()['id']}/file", headers=as_("requester1")).status_code == 404
