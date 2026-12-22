import pytest

import yaml

from kernel import spec as spec_mod
from kernel import tenant_settings as ts
from kernel.main import SPEC

from .specs import WORK_ORDERS_PATH, both

WORK_ORDERS = WORK_ORDERS_PATH.read_text()

CURRENT = {
    "sla_minutes": {"urgent": 240, "high": 480, "normal": 1440},
    "working_hours": {"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00", "tz": "UTC"},
    "cost_limit": 100000,
    "remind_before_minutes": 60,
    "escalate_manager_after_minutes": 240,
}


def test_days():
    assert ts.parse_days("mon-fri") == [0, 1, 2, 3, 4]
    assert ts.parse_days("sat, mon,tue") == [0, 1, 5]
    for bad in ["fri-mon", "monday", "mon-xyz"]:
        with pytest.raises(ts.SettingsError):
            ts.parse_days(bad)


def test_hours():
    assert ts.parse_hours("08:30-17:00") == ("08:30", "17:00")
    for bad in ["17:00-09:00", "9-5", "09:00-24:00", "09:00"]:
        with pytest.raises(ts.SettingsError):
            ts.parse_hours(bad)


def test_durations_use_the_working_day():
    assert ts.parse_duration("90", 480) == 90
    assert ts.parse_duration("4h", 480) == 240
    assert ts.parse_duration("1d", 480) == 480
    assert ts.parse_duration("1d", 510) == 510
    for bad in ["0h", "-1h", "1w", "h", "9" * 5000]:
        with pytest.raises(ts.SettingsError):
            ts.parse_duration(bad, 480)


def test_money():
    assert ts.parse_money("1,000") == 100000
    assert ts.parse_money("1000.50") == 100050
    for bad in ["0", "abc", "10.001", "-5", "NaN", "1e999999", "9" * 30, ""]:
        with pytest.raises(ts.SettingsError):
            ts.parse_money(bad)


def test_plan_returns_only_real_changes():
    assert ts.plan(CURRENT, SPEC, tz="UTC", sets=["cost_limit=1000"]) == {}
    changes = ts.plan(CURRENT, SPEC, tz="Europe/London", hours="08:30-17:00", sets=["sla_minutes.high=1d"])
    assert changes["working_hours"] == {"days": [0, 1, 2, 3, 4], "start": "08:30", "end": "17:00", "tz": "Europe/London"}
    # 1d follows the new hours: 8.5 working hours.
    assert changes["sla_minutes"] == {"urgent": 240, "high": 510, "normal": 1440}


def test_plan_refuses_bad_values():
    for kw in [{"tz": "Mars/Base"}, {"sets": ["sla_minutes.critical=1h"]}, {"sets": ["remind_before_minutes=soon"]},
               {"sets": ["no_such_setting=1"]}, {"sets": ["sla_minutes=4h"]}, {"sets": ["cost_limit.high=5"]},
               {"sets": ["sla_minutes.urgent=default"]}, {"sets": ["cost_limit"]}]:
        with pytest.raises(ts.SettingsError):
            ts.plan(CURRENT, SPEC, **kw)


def test_a_partial_setting_can_go_back_to_the_general_value():
    current = {**CURRENT, "approval_level1_limit_by_kind": {"expense": 100000}}
    assert ts.plan(current, SPEC, sets=["approval_level1_limit_by_kind.other=50"]) == {
        "approval_level1_limit_by_kind": {"expense": 100000, "other": 5000}}
    assert ts.plan(current, SPEC, sets=["approval_level1_limit_by_kind.expense=default"]) == {
        "approval_level1_limit_by_kind": {}}
    with pytest.raises(ts.SettingsError, match="purchase, expense, other"):
        ts.plan(current, SPEC, sets=["approval_level1_limit_by_kind.work_order_cost=5"])


def test_an_after_setting_must_stay_longer():
    current = {**CURRENT, "approval_remind_after_minutes": 480, "approval_escalate_after_minutes": 960}
    with pytest.raises(ts.SettingsError, match="longer than"):
        ts.plan(current, SPEC, sets=["approval_escalate_after_minutes=4h"])
    assert ts.plan(current, SPEC, sets=["approval_remind_after_minutes=4h", "approval_escalate_after_minutes=1d"])


def test_defaults_come_from_the_specs():
    d = spec_mod.setting_defaults(SPEC)
    assert d["cost_limit"] == 100000 and d["approval_level1_limit"] == 500000
    assert d["sla_minutes"] == {"urgent": 240, "high": 480, "normal": 1440}
    assert d["approval_remind_after_minutes"] == 480 and d["approval_escalate_after_minutes"] == 960
    assert spec_mod.setting_defaults(SPEC, day_minutes=510)["sla_minutes"]["high"] == 510   # 1d follows the day


def _with_settings(change):
    raw = yaml.safe_load(WORK_ORDERS)
    change(raw["settings"])
    return yaml.safe_dump(raw)


def test_the_spec_checks_settings():
    bad = [
        (lambda s: s["cost_limit"].update(type="colour"), "type must be one of"),
        (lambda s: s["cost_limit"].pop("default"), "needs a default"),
        (lambda s: s["cost_limit"].update(default="lots"), "not an amount"),
        (lambda s: s["sla_minutes"]["default"].pop("normal"), "a value for each of"),
        (lambda s: s["sla_minutes"].update(per="work_order.title"), "naming a choice field"),
        (lambda s: s.update(working_hours={"type": "duration", "default": "1d", "about": "x"}), "not a usable name"),
        (lambda s: s.pop("cost_limit"), "not a declared money setting"),
    ]
    for change, says in bad:
        with pytest.raises(spec_mod.SpecError) as e:
            both(_with_settings(change))
        assert any(says in p for p in e.value.problems), (says, e.value.problems)


def test_a_setting_declared_twice_is_refused():
    raw = yaml.safe_load(WORK_ORDERS)
    raw["settings"]["approval_level1_limit"] = {"type": "money", "default": "1", "about": "x"}
    with pytest.raises(spec_mod.SpecError) as e:
        both(yaml.safe_dump(raw))
    assert any("setting 'approval_level1_limit' is defined in two templates" in p for p in e.value.problems)


def test_write_is_audited(api_tenant):
    import psycopg
    from psycopg.rows import dict_row
    from kernel.config import settings
    from kernel.tenancy import tenant_by_slug

    t = tenant_by_slug("api-test")
    with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
        before = ts.read(conn)
        changes = ts.plan(before, SPEC, sets=["remind_before_minutes=45m"])
        ts.write(conn, changes)
        assert ts.read(conn)["remind_before_minutes"] == 45
        entry = conn.execute("SELECT * FROM audit_log WHERE action = 'settings.changed' ORDER BY id DESC LIMIT 1").fetchone()
        assert entry["after"] == {"remind_before_minutes": 45}
        conn.rollback()


def test_applying_the_spec_adds_missing_settings_only(api_tenant):
    import psycopg
    from psycopg.rows import dict_row
    from kernel import schema
    from kernel.config import settings
    from kernel.tenancy import tenant_by_slug

    t = tenant_by_slug("api-test")
    with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
        conn.execute("DELETE FROM tenant_config WHERE key = 'approval_remind_after_minutes'")
        conn.execute("UPDATE tenant_config SET value = '12345' WHERE key = 'cost_limit'")
        says = [s.says for s in schema.plan(conn, SPEC)]
        assert "add setting approval_remind_after_minutes = 480 (default)" in says
        assert not any("cost_limit" in s for s in says)          # a tenant's own value is kept
        conn.rollback()


def test_values_are_shown_as_they_can_be_typed():
    for minutes in (1, 90, 60, 480):
        assert ts.parse_duration(ts.show_duration(minutes), 480) == minutes
    assert ts.parse_money(ts.show_money(100050)) == 100050
    assert ts.parse_days(ts.show_days([0, 2, 6])) == [0, 2, 6]
    assert ts.show_money(None) == ts.show_duration(None) == ""
    for tz in ("Europe", "../etc/passwd", "", "Mars/Base"):
        with pytest.raises(ts.SettingsError):
            ts.plan(CURRENT, SPEC, tz=tz)
