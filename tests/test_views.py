"""Views: filters, sorting and charts over what the caller may read, saved and shared with a role."""
import datetime as dt
import uuid

import pytest
from fastapi.testclient import TestClient

from kernel import views as views_mod
from kernel.main import SPEC, app

from .test_api import as_, new_job, world  # noqa: F401  (fixtures)
from .test_engine import db, scheduled_job
from .test_spec import base, refused

client = TestClient(app)
COLUMNS = ["number", "title", "status", "site", "requester"]


@pytest.fixture
def run(as_):
    def _run(user, filters=(), expect=200, **more):
        page = {k: more.pop(k) for k in ("limit", "offset") if k in more}
        d = {"entity": "work_order", "columns": COLUMNS, "filters": list(filters), **more}
        r = client.post("/api/_views/run", headers=as_(user), json={"definition": d, **page})
        assert r.status_code == expect, r.text
        return r.json()
    return _run


def save(as_, user, name=None, shared_with=None, **definition):
    return client.post("/api/_views", headers=as_(user), json={
        "name": name or f"View {uuid.uuid4().hex[:8]}", "shared_with": shared_with,
        "definition": {"entity": "work_order", "columns": COLUMNS, **definition}})


def listed(as_, user):
    return {v["id"]: v for v in client.get("/api/_views", headers=as_(user)).json()["items"]}


def test_a_view_holds_only_what_the_caller_may_read(as_, world, run):
    tag = uuid.uuid4().hex[:8]
    mine, theirs = new_job(as_, world, "requester1", f"A {tag}"), new_job(as_, world, "requester2", f"B {tag}")
    about = [{"field": "title", "contains": tag}]
    chart = {"kind": "bar", "by": "requester"}
    got = run("requester1", about, chart=chart)
    assert [i["id"] for i in got["items"]] == [mine["id"]] and got["total"] == 1
    assert [p["value"] for p in got["chart"]["points"]] == [1]                     # the chart is limited too
    boss = run("manager1", about, chart=chart, sort={"field": "title"})
    assert [i["id"] for i in boss["items"]] == [mine["id"], theirs["id"]]
    assert sorted(p["label"] for p in boss["chart"]["points"]) == ["requester1 Test", "requester2 Test"]
    assert boss["names"]["site"] == {world["site"]["id"]: world["site"]["name"]}
    assert run("admin1", about, expect=403)
    assert client.post("/api/_views/run", json={}).status_code == 401


def test_each_kind_of_condition(as_, world, run):
    tag = uuid.uuid4().hex[:8]
    job = scheduled_job(as_, world, "technician1")
    with db() as c:
        c.execute("UPDATE work_order SET title = %s, due_by = now() - interval '1 hour' WHERE id = %s", (tag, job["id"]))
        c.commit()
    about = {"field": "title", "contains": tag}
    today = dt.datetime.now(dt.UTC).date()
    yes = [{"field": "status", "in": ["scheduled", "closed"]}, {"field": "site", "in": [world["site"]["id"]]},
           {"field": "requester", "contains": "requester1"}, {"field": "cost_limit_exceeded", "is": False},
           {"field": "created_at", "last_days": 1}, {"field": "created_at", "next_days": 1}, {"field": "due_by", "past": True},
           {"field": "created_at", "from": str(today), "to": str(today)}]
    no = [{"field": "status", "in": ["closed"]}, {"field": "site", "in": [str(uuid.uuid4())]}, {"field": "requester", "me": True},
          {"field": "requester", "contains": "nobody at all"}, {"field": "cost_limit_exceeded", "is": True},
          {"field": "created_at", "to": str(today - dt.timedelta(days=1))}, {"field": "updated_at", "past": True},
          {"field": "title", "contains": "%"}]
    for f in yes:
        assert run("manager1", [about, f])["total"] == 1, f
    for f in no:
        expected = 1 if f.get("past") else 0                                      # changed just now, so already past
        assert run("manager1", [about, f])["total"] == expected, f


def test_amounts_and_sums(as_, run):
    tag = uuid.uuid4().hex[:8]
    for amount in (10000, 25050):
        r = client.post("/api/approval_request", headers=as_("requester1"),
                        json={"title": f"{tag} {amount}", "kind": "purchase", "amount": amount})
        assert r.status_code == 201, r.text
    spend = {"entity": "approval_request", "columns": ["title", "amount"], "sort": {"field": "amount", "desc": True}}
    about = {"field": "title", "contains": tag}
    got = run("requester1", [about], chart={"kind": "bar", "by": "kind", "sum": "amount"}, **spend)
    assert [i["amount"] for i in got["items"]] == [25050, 10000]
    assert got["chart"]["type"] == "money" and got["chart"]["points"] == [{"key": "purchase", "label": None, "value": 35050}]
    assert [i["amount"] for i in run("requester1", [about, {"field": "amount", "min": 10001}], **spend)["items"]] == [25050]
    assert [i["amount"] for i in run("requester1", [about, {"field": "amount", "max": 10000}], **spend)["items"]] == [10000]


def test_a_chart_over_time_shows_empty_days_as_nothing(as_, world, run):
    tag = uuid.uuid4().hex[:8]
    jobs = [new_job(as_, world, title=f"{tag} {i}") for i in range(4)]
    days = ["2026-01-30T23:30:00+00:00", "2026-02-02T10:00:00+00:00", "2026-02-02T11:00:00+00:00", None]
    with db() as c:
        for j, d in zip(jobs, days):
            c.execute("UPDATE work_order SET due_by = %s WHERE id = %s", (d, j["id"]))
        c.commit()
    about = [{"field": "title", "contains": tag}]

    def points(each):
        chart = run("manager1", about, chart={"kind": "line", "by": "due_by", "each": each})["chart"]
        assert chart["left_out"] == 1
        return [(p["key"], p["value"]) for p in chart["points"]]
    assert points("day") == [("2026-01-30", 1), ("2026-01-31", 0), ("2026-02-01", 0), ("2026-02-02", 2)]
    assert points("week") == [("2026-01-26", 1), ("2026-02-02", 2)]
    assert points("month") == [("2026-01-01", 1), ("2026-02-01", 2)]
    with db() as c:
        c.execute("UPDATE tenant_config SET value = value || '{\"tz\": \"Asia/Tokyo\"}' WHERE key = 'working_hours'")
        c.commit()
    try:
        assert points("day")[0] == ("2026-01-31", 1)                              # already the next day there
    finally:
        with db() as c:
            c.execute("UPDATE tenant_config SET value = value || '{\"tz\": \"UTC\"}' WHERE key = 'working_hours'")
            c.commit()


def test_steps_across_a_year_end_and_too_many():
    every = views_mod._every
    assert [str(d) for d in every("month", dt.date(2025, 11, 1), dt.date(2026, 2, 1))] == [
        "2025-11-01", "2025-12-01", "2026-01-01", "2026-02-01"]
    with pytest.raises(Exception, match="more than 400 days"):
        every("day", dt.date(2020, 1, 1), dt.date(2026, 1, 1))


def test_long_charts_add_up_the_rest(as_, world, run, monkeypatch):
    monkeypatch.setattr(views_mod, "MAX_GROUPS", 1)
    tag = uuid.uuid4().hex[:8]
    for user in ("requester1", "requester1", "requester2"):
        new_job(as_, world, user, tag)
    chart = run("manager1", [{"field": "title", "contains": tag}], chart={"kind": "bar", "by": "requester"})["chart"]
    assert [p["value"] for p in chart["points"]] == [2] and chart["others"] == {"count": 1, "value": 1}


def test_a_linked_record_the_caller_may_not_read_is_not_named(as_, world, run):
    tag = uuid.uuid4().hex[:8]
    job = scheduled_job(as_, world, "technician1")
    with db() as c:
        c.execute("UPDATE work_order SET title = %s WHERE id = %s", (tag, job["id"]))
        c.commit()
    got = run("requester1", [{"field": "title", "contains": tag}], columns=["title", "technician"],
              chart={"kind": "bar", "by": "technician"})
    assert got["total"] == 1 and got["names"]["technician"] == {}
    assert got["chart"]["points"] == [{"key": "hidden", "label": None, "value": 1}]


def test_paging(as_, world, run):
    tag = uuid.uuid4().hex[:8]
    ids = [new_job(as_, world, title=tag)["id"] for _ in range(3)]
    about = [{"field": "title", "contains": tag}]
    first, second = run("manager1", about, limit=2), run("manager1", about, limit=2, offset=2)
    assert [i["id"] for i in first["items"] + second["items"]] == ids[::-1] and first["total"] == 3


@pytest.mark.parametrize("change", [
    {"entity": "nope"}, {"entity": "audit_log"}, {"columns": []}, {"columns": ["nope"]}, {"columns": ["title", "title"]},
    {"columns": ["title\"; DROP TABLE site; --"]}, {"filters": [{"field": "title"}]}, {"filters": [{"field": "nope", "contains": "x"}]},
    {"filters": [{"field": "title", "min": 1}]}, {"filters": [{"field": "title", "contains": "\x00"}]},
    {"filters": [{"field": "status", "in": ["nope"]}]}, {"filters": [{"field": "site", "in": ["nope"]}]},
    {"filters": [{"field": "due_by", "from": "2026-01-01", "past": True}]}, {"filters": [{"field": "due_by", "last_days": 0}]},
    {"sort": {"field": "site"}}, {"sort": {"field": "nope"}}, {"chart": {"kind": "pie", "by": "status"}},
    {"chart": {"kind": "line", "by": "status"}}, {"chart": {"kind": "bar", "by": "title"}}, {"chart": {"kind": "bar", "by": "due_by"}},
    {"chart": {"kind": "bar", "by": "status", "sum": "title"}}, {"extra": 1}])
def test_bad_views_are_refused(as_, change):
    d = {"entity": "work_order", "columns": COLUMNS, **change}
    assert client.post("/api/_views/run", headers=as_("manager1"), json={"definition": d}).status_code == 422
    assert client.post("/api/_views", headers=as_("manager1"), json={"name": "Bad", "definition": d}).status_code == 422


def test_a_view_is_private_until_shared(as_, world):
    r = save(as_, "manager1", filters=[{"field": "requester", "me": True}])
    assert r.status_code == 201, r.text
    v = r.json()
    path = f"/api/_views/{v['id']}"
    assert v["mine"] and v["id"] in listed(as_, "manager1") and v["id"] not in listed(as_, "requester1")
    body = {"name": v["name"], "definition": v["definition"]}
    for user in ("requester1", "dispatcher1"):
        assert client.put(path, headers=as_(user), json=body).status_code == 404
        assert client.delete(path, headers=as_(user)).status_code == 404

    assert client.put(path, headers=as_("manager1"), json={**body, "shared_with": "requester"}).status_code == 200
    seen = listed(as_, "requester1")[v["id"]]
    assert not seen["mine"] and not seen["can_delete"] and seen["owner"] == "manager1 Test"
    assert v["id"] not in listed(as_, "dispatcher1")
    assert client.put(path, headers=as_("requester1"), json=body).status_code == 403
    assert client.delete(path, headers=as_("requester1")).status_code == 403

    assert client.put(path, headers=as_("manager1"), json=body).status_code == 200          # private again
    assert v["id"] not in listed(as_, "requester1")
    assert client.delete(path, headers=as_("manager1")).status_code == 204
    with db() as c:
        log = c.execute("SELECT action, after FROM audit_log WHERE entity_id = %s ORDER BY id", (v["id"],)).fetchall()
    assert [e["action"] for e in log] == ["view.shared", "view.unshared"]                    # private ones are not logged
    assert log[0]["after"] == {"name": v["name"], "entity": "work_order", "shared_with": "requester"}


def test_who_may_share_with_whom(as_):
    def offers(user):
        return client.get("/api/_views", headers=as_(user)).json()["share_with"]
    assert offers("requester1") == {} and set(offers("manager1")["work_order"]) == {
        "requester", "approver", "dispatcher", "technician", "manager"}
    assert "dispatcher" not in offers("manager1")["approval_request"]                         # they cannot read those
    assert save(as_, "requester1", shared_with="requester").status_code == 403
    assert save(as_, "manager1", shared_with="nobody").status_code == 403
    assert save(as_, "manager1", shared_with="dispatcher", entity="approval_request", columns=["title"]).status_code == 403
    assert save(as_, "requester1", entity="part_used", columns=["quantity"]).status_code == 201   # through their own jobs
    assert save(as_, "requester1", entity="technician", columns=["user"]).status_code == 403


def test_a_name_is_used_once_per_person(as_):
    name = f"Mine {uuid.uuid4().hex[:6]}"
    assert save(as_, "manager1", name).status_code == 201
    assert save(as_, "manager1", name).status_code == 409
    assert save(as_, "requester1", name).status_code == 201


def test_the_spec_checks_sharing_and_report_charts():
    raw = base()
    raw["roles"]["manager"]["share"] = ["nobody"]
    assert any("share names unknown 'nobody'" in p for p in refused(raw))
    for chart, why in (({"kind": "pie", "by": "site", "value": "total"}, "chart takes kind"),
                       ({"kind": "bar", "by": "site", "value": "site"}, "its value is a number"),
                       ({"kind": "bar", "by": "nope", "value": "total"}, "goes by one of its columns"),
                       ({"kind": "line", "by": "site", "value": "total"}, "a line chart goes by a date")):
        raw = base()
        raw["reports"]["cost_per_site"]["chart"] = chart
        assert any(why in p for p in refused(raw)), chart
    assert SPEC.charts == {"cost_per_site": {"kind": "bar", "by": "site", "value": "total"}}


def test_a_report_says_how_it_is_drawn(as_):
    assert client.get("/api/reports/cost_per_site", headers=as_("manager1")).json()["chart"]["by"] == "site"
    assert client.get("/api/reports/overdue", headers=as_("manager1")).json()["chart"] is None
