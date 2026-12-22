"""The formula language on its own: what it works out, and what it refuses."""
import datetime as dt
from decimal import Decimal as D

import pytest

from kernel.formula import Context, FormulaError, FormulaFailed, Name, read
from kernel.worktime import Calendar

CAL = Calendar.from_config({"tz": "Europe/London"})
NOW = dt.datetime(2026, 12, 21, 23, 30, tzinfo=dt.timezone.utc)
NAMES = {
    "price": Name("field", "money"), "cost": Name("rollup", "money"), "qty": Name("field", "number"),
    "note": Name("field", "text"), "level": Name("field", "text", frozenset({"low", "high"})),
    "done": Name("field", "bool"), "day": Name("field", "date"), "at": Name("field", "datetime"),
    "site": Name("field", "link"), "limit": Name("setting", "money"),
    "within": Name("setting", "duration", per="job.level"), "wait": Name("setting", "duration"),
    "twice": Name("clash", "money"),
}
VALUES = {"price": D("19.99"), "cost": D(6000), "qty": D(3), "note": None, "level": "high", "done": None,
          "day": dt.date(2026, 12, 24), "at": dt.datetime(2026, 12, 18, 16, 0, tzinfo=dt.timezone.utc), "site": None,
          "limit": D(5000), "within": {"high": 120}, "wait": 480}


def work(text, **changed):
    return read(text, NAMES).value(Context({**VALUES, **changed}.get, NOW, CAL))


@pytest.mark.parametrize("text, value", [
    ("1 + 2 * 3 - -4 / 2", D(9)),
    ("0.1 + 0.2 == 0.3", True),
    ("cost * 0.1 if cost > 5000 else 0", D(600)),
    ("cost > limit and qty == 3", True),
    ("cost / price > 300", True),
    ("0 < qty <= 3", True),
    ("level in (\"low\", \"high\")", True), ("level not in (\"low\",)", True), ("not done", True),
    ("min(price, 5, limit)", D(5)), ("max(qty, 4)", D(4)), ("abs(1 - qty)", D(2)),
    ("round(2.5)", D(3)), ("round(price / 7, 1)", D("2.9")),
    ("today()", dt.date(2026, 12, 21)), ("now() > at", True),
    ("date_of(at)", dt.date(2026, 12, 18)), ("days_between(today(), day)", D(3)), ("days_between(at, day)", D(6)),
    ("hours_between(at, now())", D("79.5")), ("add_days(day, 8)", dt.date(2027, 1, 1)),
    ("add_working_time(at, within[level])", dt.datetime(2026, 12, 21, 10, 0, tzinfo=dt.timezone.utc)),
    ("add_working_time(at, wait)", dt.datetime(2026, 12, 21, 16, 0, tzinfo=dt.timezone.utc)),
])
def test_works_out(text, value):
    assert work(text) == value


@pytest.mark.parametrize("text, value", [
    ("price * 2", None), ("price > 1", None), ("not (price > 1)", None),
    ("price > 1 or true", True), ("price > 1 and false", False), ("price > 1 and true", None),
    ("1 if price > 1 else 2", D(2)), ("if_empty(price, 0) + 1", D(1)), ("is_empty(price)", True),
    ("max(price, 5)", D(5)), ("cost / 0", None), ("add_days(day, price / 1.0 / cost)", None),
])
def test_empty_values(text, value):
    assert work(text, price=None) == value


def test_an_empty_condition_does_not_hold():
    f = read("price > 1", NAMES, "bool")
    assert not f.holds(Context({}.get, NOW, CAL)) and f.holds(Context(VALUES.get, NOW, CAL))


def test_values_are_stored_as_their_column_keeps_them():
    def stored(text, kind):
        return read(text, NAMES, kind).stored(Context(VALUES.get, NOW, CAL))
    assert stored("price / 2", "money") == 1000                 # 9.995, half up
    assert stored("5", "money") == 500 and stored("5", "number") == 5
    assert stored("5 if qty > 1 else empty", "money") == 500
    assert stored("qty / 7", "number") == D("0.428571")
    assert stored("empty", "money") is None


def test_clock_change_keeps_the_time_of_day():
    at = dt.datetime(2026, 3, 28, 9, 0, tzinfo=dt.timezone.utc)
    assert work("add_days(at, 1)", at=at).astimezone(dt.timezone.utc).hour == 8


@pytest.mark.parametrize("text, why", [
    ("", "is empty"), ("1 +", "cannot be read"), ("1" + "+1" * 300, "longer than"),
    ("nothing + 1", "unknown name 'nothing'"), ("today", "call it with ()"), ("twice + 1", "more than one thing"),
    ("price + qty", "mixes an amount and a number"), ("price * cost", "cannot work out"), ("qty / price", "cannot work out"),
    ("day + 1", "use add_days"), ("price > qty", "mixes"), ("note > \"a\"", "cannot compare that way"),
    ("level == \"hihg\"", "can never match"), ("level in (\"low\", \"mid\")", "can never match"),
    ("site == site", "only is_empty"), ("price == empty", "use is_empty"), ("qty and done", "needs true or false"),
    ("1 if qty else 2", "needs true or false"), ("within", "write within[level]"), ("within[note]", "per job.level"),
    ("limit[level]", "does not have one value"), ("round(qty, 9)", "0 to 6"), ("days_between(day)", "takes 2 values"),
    ("True", "lower case"), ("1e999", "too large"),
])
def test_refused(text, why):
    with pytest.raises(FormulaError, match=why.replace("(", r"\(").replace(")", r"\)").replace("[", r"\[")):
        read(text, NAMES)


@pytest.mark.parametrize("text", [
    "__import__('os')", "note.upper()", "(lambda: 1)()", "[x for x in (1, 2)]", "9 ** 9 ** 9", "f'{note}'", "(x := 1)",
    "open('f')", "note[0]", "{1: 2}", "min(*(1, 2))", "round(qty, ndigits=2)", "1 if done else print(1)", "qty // 2", "~qty",
    "(" * 240 + "1" + ")" * 240,
])
def test_nothing_else_gets_in(text):
    try:
        f = read(text, NAMES)
    except FormulaError:
        return
    assert f.value(Context(VALUES.get, NOW, CAL)) == 1      # only the plain number in many brackets


def test_the_kind_must_be_the_one_wanted():
    with pytest.raises(FormulaError, match="gives a number, not an amount"):
        read("qty", NAMES, "money")
    with pytest.raises(FormulaError, match="'big', not among"):
        read('"big" if done else "low"', NAMES, "text", ("low", "high"))
    with pytest.raises(FormulaError, match="one of the field's choices"):
        read("note", NAMES, "text", ("low", "high"))


def test_values_out_of_range_fail_plainly():
    for text, changed in (("price * 1000000", {"price": D(10) ** 14}), ("add_days(day, qty)", {"qty": D(10) ** 12})):
        with pytest.raises(FormulaFailed, match="out of range"):
            work(text, **changed)
