"""Applying a spec to a real tenant database (local stack). Uses a throwaway tenant database."""
import uuid
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg import sql
from psycopg.rows import dict_row

from tests.specs import APPROVALS_PATH, WORK_ORDERS_PATH, both  # noqa: F401
from kernel import schema, spec
from kernel.config import settings

ROOT = Path(__file__).resolve().parent.parent
WORK_ORDERS = (ROOT / "templates/work_orders/template.yaml").read_text()


@pytest.fixture
def db():
    name = f"test_{uuid.uuid4().hex[:10]}"
    try:
        admin = psycopg.connect(settings.dsn(settings.platform_db), autocommit=True)
    except psycopg.OperationalError:
        pytest.skip("local Postgres not running")
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    conn = psycopg.connect(settings.dsn(name), row_factory=dict_row)
    conn.execute((ROOT / "db/tenant.sql").read_text())
    conn.commit()
    yield conn
    conn.close()
    admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
    admin.close()


def with_change(change) -> spec.Spec:
    raw = yaml.safe_load(WORK_ORDERS)
    change(raw)
    return both(yaml.safe_dump(raw))


def add_site(conn, name="HQ"):
    return conn.execute("INSERT INTO site (name, created_by, updated_by) VALUES (%s, 't', 't') RETURNING id",
                        (name,)).fetchone()["id"]


def test_creates_every_table_and_records_the_version(db):
    s = both(WORK_ORDERS)
    steps = schema.apply(db, s)
    assert steps
    tables = {r["table_name"] for r in db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public'")}
    assert set(s.entities) <= tables
    v = db.execute("SELECT template, digest FROM spec_versions").fetchall()
    assert v == [{"template": "work_orders+approvals", "digest": s.digest}]
    assert db.execute("SELECT count(*) AS n FROM audit_log WHERE action='spec.applied'").fetchone()["n"] == 1


def test_reapplying_the_same_spec_changes_nothing_new(db):
    s = both(WORK_ORDERS)
    schema.apply(db, s)
    schema.apply(db, s)
    assert db.execute("SELECT count(*) AS n FROM spec_versions").fetchone()["n"] == 1
    steps = schema.plan(db, s)
    assert not any(st.says.startswith(("create table", "add ", "link ")) for st in steps)


def test_work_order_defaults_numbering_and_allowed_values(db):
    schema.apply(db, both(WORK_ORDERS))
    site = add_site(db)
    wo = db.execute(
        "INSERT INTO work_order (title, site, requester, created_by, updated_by) "
        "VALUES ('Laptop will not boot', %s, 'u1', 'u1', 'u1') RETURNING number, status, priority", (site,)
    ).fetchone()
    assert wo["number"].startswith("WO-")
    assert wo["status"] == "requested" and wo["priority"] == "normal"
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE work_order SET status = 'lost'")
    db.rollback()
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        db.execute("INSERT INTO asset (serial, site, created_by, updated_by) VALUES ('S1', %s, 't', 't')",
                   (uuid.uuid4(),))
    db.rollback()


def test_adding_an_optional_field_is_applied(db):
    schema.apply(db, both(WORK_ORDERS))
    add_site(db)
    db.commit()
    newer = with_change(lambda r: r["entities"]["site"].update(floor={"type": "text"}))
    steps = schema.apply(db, newer)
    assert any(st.says == "add site.floor" for st in steps)
    assert db.execute("SELECT count(*) AS n FROM spec_versions").fetchone()["n"] == 2


def test_dropping_a_field_is_refused_and_nothing_changes(db):
    schema.apply(db, both(WORK_ORDERS))
    db.commit()
    newer = with_change(lambda r: r["entities"]["site"].pop("contact"))
    with pytest.raises(schema.SchemaRefused, match="site.contact"):
        schema.apply(db, newer)
    db.rollback()
    cols = {r["column_name"] for r in db.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name='site'")}
    assert "contact" in cols
    assert db.execute("SELECT count(*) AS n FROM spec_versions").fetchone()["n"] == 1


def test_changing_a_type_is_refused(db):
    schema.apply(db, both(WORK_ORDERS))
    db.commit()
    newer = with_change(lambda r: r["entities"]["part_used"]["part"].update(type="number"))
    with pytest.raises(schema.SchemaRefused, match="change type"):
        schema.apply(db, newer)


def test_new_required_field_on_a_table_with_rows_is_refused(db):
    schema.apply(db, both(WORK_ORDERS))
    add_site(db)
    db.commit()
    newer = with_change(lambda r: r["entities"]["site"].update(code={"type": "text", "required": True}))
    with pytest.raises(schema.SchemaRefused, match="site.code"):
        schema.apply(db, newer)


def test_removing_a_choice_still_in_use_is_refused(db):
    schema.apply(db, both(WORK_ORDERS))
    site = add_site(db)
    db.execute("INSERT INTO work_order (title, site, priority, requester, created_by, updated_by) "
               "VALUES ('x', %s, 'urgent', 'u', 't', 't')", (site,))
    db.commit()

    def drop_urgent(raw):
        raw["entities"]["work_order"]["priority"]["of"].remove("urgent")
        del raw["settings"]["sla_minutes"]["default"]["urgent"]
    with pytest.raises(schema.SchemaRefused) as e:
        schema.apply(db, with_change(drop_urgent))
    assert any("no longer allow 'urgent'" in p and "ck_work_order_priority" in p for p in e.value.problems)


def test_a_changed_default_is_applied(db):
    schema.apply(db, both(WORK_ORDERS))

    def high_by_default(raw):
        raw["entities"]["work_order"]["priority"]["default"] = "high"
    steps = schema.apply(db, with_change(high_by_default))
    assert "default for work_order.priority" in [s.says for s in steps]
    site = add_site(db)
    row = db.execute("INSERT INTO work_order (title, site, requester, created_by, updated_by) "
                     "VALUES ('x', %s, 'u', 't', 't') RETURNING priority", (site,)).fetchone()
    assert row["priority"] == "high"
    assert "default for work_order.priority" not in [s.says for s in schema.apply(db, with_change(high_by_default))]


def test_an_older_tenant_gains_new_kernel_tables_on_upgrade(db):
    s = both(WORK_ORDERS)
    schema.apply(db, s)
    db.execute("INSERT INTO notifications (to_role, message) VALUES ('manager', 'kept')")
    db.execute("DROP TABLE notification_reads")           # as a tenant set up before it existed
    assert "add kernel tables: notification_reads" in [st.says for st in schema.plan(db, s)]
    schema.apply(db, s)
    assert db.execute("SELECT count(*) AS n FROM notification_reads").fetchone()["n"] == 0
    assert db.execute("SELECT message FROM notifications").fetchall() == [{"message": "kept"}]
    assert not any(st.says.startswith("add kernel tables") for st in schema.plan(db, s))
