"""Read and change a tenant's settings (tenant_config), with every value checked first.

Settings apply to changes made from now on: due-by times already set and timers
already scheduled keep the values they were computed with.
"""
import json
import re
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
PRIORITIES = ["urgent", "high", "normal"]
_DURATION = re.compile(r"^(\d+)\s*([mhd]?)$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class SettingsError(ValueError):
    pass


def parse_days(text: str) -> list[int]:
    """'mon-fri' or 'mon,tue,thu' -> [0, 1, 2, 3, 4]. Monday is 0."""
    out: set[int] = set()
    for part in text.lower().replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            if a not in DAYS or b not in DAYS or DAYS.index(a) > DAYS.index(b):
                raise SettingsError(f"days: '{part}' is not a range like mon-fri")
            out.update(range(DAYS.index(a), DAYS.index(b) + 1))
        elif part in DAYS:
            out.add(DAYS.index(part))
        else:
            raise SettingsError(f"days: '{part}' is not a day (mon, tue, ... sun)")
    return sorted(out)


def parse_hours(text: str) -> tuple[str, str]:
    """'08:30-17:00' -> ('08:30', '17:00')."""
    parts = text.replace(" ", "").split("-")
    if len(parts) != 2 or not all(_HHMM.match(p) for p in parts):
        raise SettingsError(f"hours: '{text}' is not like 09:00-17:00")
    if parts[0] >= parts[1]:
        raise SettingsError("hours: the day must end after it starts")
    return parts[0], parts[1]


def working_day_minutes(start: str, end: str) -> int:
    (h1, m1), (h2, m2) = (map(int, s.split(":")) for s in (start, end))
    return (h2 * 60 + m2) - (h1 * 60 + m1)


def parse_duration(text: str, day_minutes: int) -> int:
    """Working time to minutes: '90' or '90m', '4h', '1d' (one working day)."""
    m = _DURATION.match(text.strip().lower())
    if not m or int(m.group(1)) <= 0:
        raise SettingsError(f"'{text}' is not a duration like 90m, 4h or 1d")
    n, unit = int(m.group(1)), m.group(2) or "m"
    return n * {"m": 1, "h": 60, "d": day_minutes}[unit]


def parse_money(text: str) -> int:
    """'1000' or '1,000.00' -> minor units (100000)."""
    try:
        v = Decimal(text.replace(",", ""))
    except InvalidOperation:
        raise SettingsError(f"cost limit: '{text}' is not an amount") from None
    if v <= 0 or v != v.quantize(Decimal("0.01")):
        raise SettingsError("cost limit: must be above 0, with at most 2 decimals")
    return int(v * 100)


def read(conn) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM tenant_config ORDER BY key")}


def plan(current: dict, *, tz: str | None = None, days: str | None = None, hours: str | None = None,
         sla: dict[str, str] | None = None, cost_limit: str | None = None,
         approval_limit: str | None = None, approval_limits_for: dict[str, str] | None = None,
         kinds: tuple[str, ...] = (), approval_remind: str | None = None,
         approval_escalate: str | None = None, remind_before: str | None = None, escalate_after: str | None = None) -> dict:
    """Return the settings that would change, checked; raise SettingsError on any bad value."""
    wh = dict(current.get("working_hours") or {})
    if tz is not None:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise SettingsError(f"time zone: '{tz}' is not a time zone like Europe/London") from None
        wh["tz"] = tz
    if days is not None:
        wh["days"] = parse_days(days)
        if not wh["days"]:
            raise SettingsError("days: at least one working day is needed")
    if hours is not None:
        wh["start"], wh["end"] = parse_hours(hours)
    day = working_day_minutes(wh.get("start", "09:00"), wh.get("end", "17:00"))

    changes: dict = {}
    if wh != (current.get("working_hours") or {}):
        changes["working_hours"] = wh
    if sla:
        unknown = set(sla) - set(PRIORITIES)
        if unknown:
            raise SettingsError(f"sla: unknown priority {', '.join(sorted(unknown))} (use {', '.join(PRIORITIES)})")
        changes["sla_minutes"] = {**(current.get("sla_minutes") or {}),
                                  **{p: parse_duration(v, day) for p, v in sla.items()}}
    if cost_limit is not None:
        changes["cost_limit"] = parse_money(cost_limit)
    if approval_limit is not None:
        changes["approval_level1_limit"] = parse_money(approval_limit)
    if approval_limits_for:
        unknown = set(approval_limits_for) - set(kinds)
        if unknown:
            raise SettingsError(f"approval limit: unknown type {', '.join(sorted(unknown))} (use {', '.join(kinds)})")
        by_kind = dict(current.get("approval_level1_limit_by_kind") or {})
        for kind, amount in approval_limits_for.items():
            if amount.strip().lower() in ("", "default", "none"):
                by_kind.pop(kind, None)          # back to the general limit
            else:
                by_kind[kind] = parse_money(amount)
        changes["approval_level1_limit_by_kind"] = by_kind
    if approval_remind is not None:
        changes["approval_remind_after_minutes"] = parse_duration(approval_remind, day)
    if approval_escalate is not None:
        changes["approval_escalate_after_minutes"] = parse_duration(approval_escalate, day)
    remind = changes.get("approval_remind_after_minutes", current.get("approval_remind_after_minutes"))
    escalate = changes.get("approval_escalate_after_minutes", current.get("approval_escalate_after_minutes"))
    if remind is not None and escalate is not None and int(escalate) <= int(remind):
        raise SettingsError("approval escalation must come after the reminder")
    if remind_before is not None:
        changes["remind_before_minutes"] = parse_duration(remind_before, day)
    if escalate_after is not None:
        changes["escalate_manager_after_minutes"] = parse_duration(escalate_after, day)
    return {k: v for k, v in changes.items() if current.get(k) != v}


def write(conn, changes: dict, actor: str = "system") -> None:
    """Store the changes and one audit entry, in the caller's transaction."""
    if not changes:
        return
    before = {k: v for k, v in read(conn).items() if k in changes}
    conn.execute("INSERT INTO audit_log (actor, action, entity, before, after) VALUES (%s, %s, %s, %s, %s)",
                 (actor, "settings.changed", "tenant_config", json.dumps(before), json.dumps(changes)))
    for k, v in changes.items():
        conn.execute("INSERT INTO tenant_config (key, value) VALUES (%s, %s) "
                     "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, json.dumps(v)))
