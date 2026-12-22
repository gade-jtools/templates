"""CSV import and export through the API: dry run first, all or nothing, natural keys, round trip."""
import csv
import io
import uuid

import psycopg
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from kernel.config import settings
from kernel.main import app

from .test_api import as_, world  # noqa: F401  (fixtures)

client = TestClient(app)


def upload(as_, entity, text, apply=False, user="manager1"):
    return client.post(f"/api/import/{entity}", headers=as_(user), params={"dry_run": str(not apply).lower()},
                       files={"file": (f"{entity}.csv", io.BytesIO(text.encode()), "text/csv")})


def count(table, where="", params=()):
    with psycopg.connect(settings.dsn("tenant_api_test"), row_factory=dict_row) as c:
        return c.execute(f"SELECT count(*) AS n FROM {table} {where}", params).fetchone()["n"]


def test_dry_run_reports_and_writes_nothing(as_, world):
    tag = uuid.uuid4().hex[:6]
    text = f"name,address\nSite A {tag},1 Road\nSite B {tag},2 Road\n"
    before = count("site")
    r = upload(as_, "site", text)
    assert r.status_code == 200, r.text
    assert r.json()["new"] == 2 and r.json()["dry_run"] is True
    assert count("site") == before


def test_real_import_writes_all_rows_and_one_audit_entry(as_, world):
    tag = uuid.uuid4().hex[:6]
    text = f"name,address\nSite A {tag},1 Road\nSite B {tag},2 Road\n"
    audits = count("audit_log", "WHERE action = 'import'")
    r = upload(as_, "site", text, apply=True)
    assert r.json()["ok"] and r.json()["new"] == 2
    assert count("site", "WHERE name LIKE %s", (f"% {tag}",)) == 2
    assert count("audit_log", "WHERE action = 'import'") == audits + 1


def test_one_bad_row_stops_the_whole_file(as_, world):
    tag = uuid.uuid4().hex[:6]
    site = world["site"]["name"]
    text = (f"serial,model,warranty_end,site\n"
            f"A-{tag},Laptop,2027-01-01,{site}\n"
            f"B-{tag},Laptop,next year,{site}\n"
            f"C-{tag},Laptop,,No such site\n"
            f"A-{tag},Laptop,,{site}\n")
    r = upload(as_, "asset", text, apply=True).json()
    assert not r["ok"]
    got = {(p["row"], p["column"]) for p in r["problems"]}
    assert got == {(3, "warranty_end"), (4, "site"), (5, "serial")}
    assert count("asset", "WHERE serial LIKE %s", (f"%-{tag}",)) == 0


def test_rerun_updates_by_natural_key(as_, world):
    tag = uuid.uuid4().hex[:6]
    upload(as_, "site", f"name,address\nDepot {tag},Old road\n", apply=True)
    r = upload(as_, "site", f"name,address\nDepot {tag},New road\n", apply=True).json()
    assert r["new"] == 0 and r["updated"] == 1
    with psycopg.connect(settings.dsn("tenant_api_test"), row_factory=dict_row) as c:
        row = c.execute("SELECT address, version FROM site WHERE name = %s", (f"Depot {tag}",)).fetchone()
    assert row == {"address": "New road", "version": 2}


def test_bad_header_is_refused(as_, world):
    r = upload(as_, "site", "nom,address\nX,Y\n").json()
    assert not r["ok"]
    assert {p["problem"] for p in r["problems"]} == {"unknown column", "required column missing"}


def test_people_are_matched_by_email(as_, world):
    r = upload(as_, "technician", "user,skills,region\nnobody@example.test,laptops,North\n").json()
    assert r["problems"] == [{"row": 2, "column": "user", "problem": "no person with email nobody@example.test"}]
    ok = upload(as_, "technician", "user,skills,region\ntechnician1@example.test,laptops; printers,North\n").json()
    assert ok["ok"] and ok["updated"] == 1          # technician1 already has a record from the fixtures


def test_work_orders_cannot_be_imported(as_, world):
    r = upload(as_, "work_order", "title\nX\n")
    assert r.status_code in (403, 422)


def test_only_roles_that_create_and_update_may_import(as_, world):
    assert upload(as_, "site", "name\nX\n", user="requester1").status_code == 403


def test_export_round_trips_through_import(as_, world):
    r = client.get("/api/export/asset", headers=as_("manager1"))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert rows and set(rows[0]) == {"serial", "model", "location", "warranty_end", "site"}
    mine = next(x for x in rows if x["serial"] == world["asset"]["serial"])
    assert mine["site"] == world["site"]["name"]
    back = upload(as_, "asset", r.text).json()
    assert back["ok"] and back["new"] == 0 and back["updated"] == len(rows)


def test_technicians_export_emails(as_, world):
    rows = list(csv.DictReader(io.StringIO(client.get("/api/export/technician", headers=as_("manager1")).text)))
    assert any(x["user"] == "technician1@example.test" for x in rows)
