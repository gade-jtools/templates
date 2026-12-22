"""Read and change a tenant's settings (tenant_config), with every value checked first.

The working calendar (`working_hours`) is the kernel's own. Every other setting is
declared by a template in its spec (`settings:`), with its type and default; this module
knows only the types. Settings apply to changes made from now on: due-by times already
set and timers already scheduled keep the values they were computed with.
"""
import json
import re
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_DURATION = re.compile(r"^([0-9]{1,6})\s*([mhd]?)$")
_MONEY = re.compile(r"^-?[0-9]{1,13}(\.[0-9]+)?$")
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


def parse_money(text: str, what: str = "amount") -> int:
    """'1000' or '1,000.00' -> minor units (100000)."""
    if not _MONEY.match(text.replace(",", "")):
        raise SettingsError(f"{what}: '{text}' is not an amount")
    v = Decimal(text.replace(",", ""))
    if v <= 0 or v != v.quantize(Decimal("0.01")):
        raise SettingsError(f"{what}: must be above 0, with at most 2 decimals")
    return int(v * 100)


def show_money(value: int | None) -> str:
    return "" if value is None else f"{value / 100:.2f}"


def show_duration(minutes: int | None) -> str:
    """Working minutes as parse_duration reads them back. Never in days: a day's length can change."""
    if minutes is None:
        return ""
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def show_days(days: list[int]) -> str:
    return ",".join(DAYS[d] for d in days)


def read(conn) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM tenant_config ORDER BY key")}


def parse_assignments(items: list[str]) -> list[tuple[str, str | None, str]]:
    """['cost_limit=1000', 'sla_minutes.urgent=4h'] -> [(name, choice or None, value)]."""
    out = []
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise SettingsError(f"'{item}' is not NAME=VALUE or NAME.CHOICE=VALUE")
        name, _, choice = key.strip().partition(".")
        out.append((name, choice or None, value.strip()))
    return out


def plan(current: dict, spec, *, tz: str | None = None, days: str | None = None, hours: str | None = None,
         sets: list[str] = ()) -> dict:
    """Return the settings that would change, checked; raise SettingsError on any bad value."""
    from .spec import per_choices

    wh = dict(current.get("working_hours") or {})
    if tz is not None:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, OSError):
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
    for name, choice, value in parse_assignments(list(sets)):
        s = spec.settings.get(name)
        if s is None:
            known = ", ".join(sorted(spec.settings)) or "none"
            raise SettingsError(f"no setting '{name}' (settings: {known})")
        parse = (lambda v: parse_money(v, name)) if s.type == "money" else (lambda v: parse_duration(v, day))
        if s.per is None:
            if choice is not None:
                raise SettingsError(f"{name} has one value; set it as {name}=VALUE")
            changes[name] = parse(value)
            continue
        choices = per_choices(spec, s) or []
        if choice not in choices:
            raise SettingsError(f"{name}: set one value at a time as {name}.CHOICE=VALUE, "
                                f"CHOICE one of {', '.join(choices)}")
        merged = dict(changes.get(name, current.get(name) or {}))
        if value.lower() in ("", "default", "none"):
            if not s.partial:
                raise SettingsError(f"{name}.{choice}: needs a value")
            merged.pop(choice, None)
        else:
            merged[choice] = parse(value)
        changes[name] = merged

    for name, s in spec.settings.items():
        if s.after is not None:
            mine = changes.get(name, current.get(name))
            first = changes.get(s.after, current.get(s.after))
            if mine is not None and first is not None and int(mine) <= int(first):
                raise SettingsError(f"{name} must be longer than {s.after}")
    return {k: v for k, v in changes.items() if current.get(k) != v}


def describe(spec, current: dict) -> list[str]:
    """One line per setting, for showing a tenant's settings."""
    lines = [f"  working_hours: {json.dumps(current.get('working_hours'))}  (the working calendar)"]
    for name, s in spec.settings.items():
        lines.append(f"  {name}: {json.dumps(current.get(name))}  ({s.about}; "
                     f"{'minor units' if s.type == 'money' else 'working minutes'})")
    return lines


def write_defaults(conn, spec, day_minutes: int | None = None) -> list[str]:
    """Add each declared setting the tenant doesn't have yet, at its default. Returns their names."""
    from .spec import setting_defaults

    have = read(conn)
    if day_minutes is None:
        wh = have.get("working_hours") or {}
        day_minutes = working_day_minutes(wh.get("start", "09:00"), wh.get("end", "17:00"))
    added = []
    for name, value in setting_defaults(spec, day_minutes).items():
        if name not in have:
            conn.execute("INSERT INTO tenant_config (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                         (name, json.dumps(value)))
            added.append(name)
    return added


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
