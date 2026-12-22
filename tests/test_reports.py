"""Reports shipped by a template: limited to the caller's records, read-only, and checked at start-up."""
import psycopg
import pytest

from app import reports, spec
from app.auth import Caller
from app.main import REPORTS, SPEC
from app.permissions import Permissions
from app.tenancy import tenant_by_slug

from .specs import WORK_ORDERS_PATH
from .test_api import as_, world  # noqa: F401  (fixtures)
from .test_engine import scheduled_job
from .test_spec import base, refused


def run_as(world, user: str, role: str, code, columns=("id",)):
    caller = Caller(tenant_by_slug("api-test"), world["uid"](user), user, frozenset({role}))
    s = spec.load_all([WORK_ORDERS_PATH, WORK_ORDERS_PATH.with_name("approvals.yaml")])
    s.reports["r"] = {c: "text" for c in columns}
    return reports.run(s, Permissions(s), caller, "r", code)


def test_a_report_sees_only_what_the_caller_may_read(as_, world):
    theirs, other = scheduled_job(as_, world, "technician1"), scheduled_job(as_, world, "technician2")

    def jobs(report):
        return report.query("SELECT w.id FROM {work_order} w WHERE w.title LIKE %(t)s", {"t": "Laptop%"})

    def ids(user, role):
        return {str(r["id"]) for r in run_as(world, user, role, jobs)}

    assert {theirs["id"], other["id"]} <= ids("manager1", "manager")
    assert theirs["id"] in ids("technician1", "technician") and other["id"] not in ids("technician1", "technician")
    assert ids("manager1", "no_such_role") == set()


def test_child_records_are_limited_through_their_parent(as_, world):
    def parts(report):
        return report.query("SELECT p.id FROM {part_used} p JOIN {work_order} w ON w.id = p.work_order")
    assert run_as(world, "requester2", "requester", parts) == []


def test_a_report_cannot_write(as_, world):
    def sneaky(report):
        return report.query("UPDATE site SET name = name RETURNING id")
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        run_as(world, "manager1", "manager", sneaky)


def test_only_declared_columns_leave_the_report(as_, world):
    rows = run_as(world, "manager1", "manager",
                  lambda r: [{"id": 1, "name": "x", "secret": "y"}], columns=("name",))
    assert rows == [{"id": 1, "name": "x"}]


def test_every_declared_report_needs_code(tmp_path):
    assert set(REPORTS) == set(SPEC.reports) == {"overdue", "cost_per_site"}
    lonely = tmp_path / "work_orders.yaml"          # no work_orders/reports.py beside it
    with pytest.raises(spec.SpecError, match="has no function"):
        reports.load(SPEC, [lonely])


def test_report_columns_are_checked():
    for like in ("colour", "work_order.colour", "nothing.title"):
        raw = base()
        raw["reports"]["overdue"]["columns"]["title"] = like
        assert any("neither a type" in p for p in refused(raw)), like


def test_signatures_are_checked():
    cases = [
        (lambda f: f.pop("signature"), "signature takes field"),
        (lambda f: f["signature"].update(field="reason"), "is not a field move 'complete' needs"),
        (lambda f: f["signature"]["set"].update(kind="scribble"), "cannot set attachment.kind"),
        (lambda f: f["signature"].update(at="file"), "is not a datetime field"),
        (lambda f: f["signature"].pop("set"), "leaves required attachment.kind empty"),
    ]
    for change, says in cases:
        raw = base()
        change(raw["forms"]["signoff"])
        assert any(says in p for p in refused(raw)), says


def test_a_signature_may_be_a_file_on_the_record_itself():
    raw = base()
    raw["entities"]["work_order"]["customer_signoff"] = {"type": "file"}
    raw["forms"]["signoff"]["signature"] = {"field": "customer_signoff"}
    from .specs import both
    import yaml
    assert both(yaml.safe_dump(raw)).entities["work_order"]["customer_signoff"].type == "file"
