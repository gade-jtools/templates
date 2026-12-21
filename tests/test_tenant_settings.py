import pytest

from app import tenant_settings as ts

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
    for bad in ["0h", "-1h", "1w", "h"]:
        with pytest.raises(ts.SettingsError):
            ts.parse_duration(bad, 480)


def test_money():
    assert ts.parse_money("1,000") == 100000
    assert ts.parse_money("1000.50") == 100050
    for bad in ["0", "abc", "10.001"]:
        with pytest.raises(ts.SettingsError):
            ts.parse_money(bad)


def test_plan_returns_only_real_changes():
    assert ts.plan(CURRENT, tz="UTC", cost_limit="1000") == {}
    changes = ts.plan(CURRENT, tz="Europe/London", hours="08:30-17:00", sla={"high": "1d"})
    assert changes["working_hours"] == {"days": [0, 1, 2, 3, 4], "start": "08:30", "end": "17:00", "tz": "Europe/London"}
    # 1d follows the new hours: 8.5 working hours.
    assert changes["sla_minutes"] == {"urgent": 240, "high": 510, "normal": 1440}


def test_plan_refuses_bad_values():
    for kw in [{"tz": "Mars/Base"}, {"sla": {"critical": "1h"}}, {"remind_before": "soon"}]:
        with pytest.raises(ts.SettingsError):
            ts.plan(CURRENT, **kw)


def test_write_is_audited(api_tenant):
    import psycopg
    from psycopg.rows import dict_row
    from app.config import settings
    from app.tenancy import tenant_by_slug

    t = tenant_by_slug("api-test")
    with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
        before = ts.read(conn)
        changes = ts.plan(before, remind_before="45m")
        ts.write(conn, changes)
        assert ts.read(conn)["remind_before_minutes"] == 45
        entry = conn.execute("SELECT * FROM audit_log WHERE action = 'settings.changed' ORDER BY id DESC LIMIT 1").fetchone()
        assert entry["after"] == {"remind_before_minutes": 45}
        conn.rollback()
