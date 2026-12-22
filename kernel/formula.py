"""Formulas: the small language a template uses for calculated fields, rule conditions and move checks.

    formula: "cost * 0.1 if cost > 5000 else 0"

A formula is read once, when the spec is checked, and turned into nested functions; the text is
never run as code. It can only work out a value from the names it is given: a record's own fields,
its rollups and the tenant's settings. It has no loops, cannot write and cannot reach outside.

What it may use
- numbers, "text", true, false, empty
- + - * /, comparisons, in (...), and, or, not, and  x if condition else y
- setting[field] for a setting with one value per choice
- FUNCTIONS, below

Kinds are checked, so an amount is never added to a count. Amounts are in major units (5000 is
5,000.00) and are stored rounded to the penny, half up.

Empty values: arithmetic and comparisons on an empty value are empty, and so is dividing by zero.
A condition that comes out empty does not hold. An empty bool counts as false.
"""
from __future__ import annotations

import ast
import datetime as dt
import decimal
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

MAX_LENGTH = 500
LIMIT = Decimal(10) ** 15          # a result this large is a mistake, and would not fit an amount
_CTX = decimal.Context(prec=40, rounding=decimal.ROUND_HALF_UP)

ORDERED = {"number", "money", "date", "datetime", "duration"}
# How each field type reads in a formula; "link" can only be tested with is_empty.
KIND_OF_FIELD = {"text": "text", "long_text": "text", "auto": "text", "choice": "text", "number": "number",
                 "money": "money", "date": "date", "datetime": "datetime", "bool": "bool",
                 "ref": "link", "file": "link", "list": "link"}


class FormulaError(ValueError):
    """The formula is wrong: found when the spec is checked."""


class FormulaFailed(ValueError):
    """The formula is sound but this record's values are out of range."""


@dataclass(frozen=True)
class Name:
    """Something a formula may name."""
    source: str                            # field, rollup, setting; clash: two things have it; unclear: no one kind
    kind: str
    choices: frozenset[str] | None = None  # the texts it can hold, if known
    per: str | None = None                 # a setting with one value per choice of this field


@dataclass(frozen=True)
class Kind:
    name: str
    literal: bool = False                  # made only of plain numbers: may stand for an amount too
    texts: frozenset[str] | None = None    # every text it can be, if known


@dataclass
class Context:
    """What a formula is worked out from: get(name) gives a value, or None if it is empty."""
    get: Callable[[str], Any]
    now: dt.datetime
    calendar: Any                          # worktime.Calendar: the tenant's clock and working hours


@dataclass(frozen=True)
class Formula:
    text: str
    kind: Kind
    names: frozenset[str]                  # every name it uses
    timed: bool                            # uses today() or now()
    _run: Callable[[Context], Any] = field(repr=False, compare=False)

    def value(self, ctx: Context):
        try:
            with decimal.localcontext(_CTX):
                v = self._run(ctx)
        except (decimal.DecimalException, OverflowError) as e:
            raise FormulaFailed(f"'{self.text}' is out of range") from e
        if isinstance(v, Decimal) and abs(v) >= LIMIT:
            raise FormulaFailed(f"'{self.text}' is out of range")
        return v

    def holds(self, ctx: Context) -> bool:
        return self.value(ctx) is True

    def stored(self, ctx: Context):
        """The value as its column keeps it: amounts in minor units, numbers to 6 places."""
        v = self.value(ctx)
        if v == "":
            return None
        if isinstance(v, Decimal):
            with decimal.localcontext(_CTX):
                return int((v * 100).to_integral_value()) if self.kind.name == "money" else v.quantize(Decimal("0.000001"))
        return v


def read(text, names: dict[str, Name], expect: str | None = None, choices: tuple[str, ...] = ()) -> Formula:
    """Check a formula and make it ready to use. `expect` is the kind it must give; for a choice
    field pass its choices too. Raises FormulaError."""
    if isinstance(text, bool):
        text = str(text).lower()
    text = " ".join(str(text).split())
    if not text:
        raise FormulaError("is empty")
    if len(text) > MAX_LENGTH:
        raise FormulaError(f"is longer than {MAX_LENGTH} characters")
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise FormulaError(f"cannot be read: {text}") from None
    r = _Reader(names)
    kind, run = r.read(tree.body)
    if expect is not None:
        if expect == "money" and kind.name == "number" and kind.literal:
            kind = Kind("money")
        if kind.name not in (expect, "empty"):
            raise FormulaError(f"gives {_a(kind)}, not {_a(Kind(expect))}")
        if choices and kind.name == "text":
            if kind.texts is None:
                raise FormulaError("must give one of the field's choices")
            if kind.texts - set(choices):
                raise FormulaError(f"can give {_list(kind.texts - set(choices))}, not among the field's choices")
        kind = Kind(expect, texts=kind.texts)
    return Formula(text, kind, frozenset(r.used), r.timed, run)


def _a(k: Kind) -> str:
    return {"money": "an amount", "bool": "true or false", "datetime": "a date and time", "duration": "a length of time",
            "link": "a link, file or list", "empty": "nothing"}.get(k.name, f"a {k.name}")


def _list(texts) -> str:
    return ", ".join(f"'{t}'" for t in sorted(texts))


NUMBER, MONEY, BOOL, DATE, DATETIME, EMPTY = map(Kind, ("number", "money", "bool", "date", "datetime", "empty"))


class _Reader:
    """Turns one parsed formula into (kind, function), refusing whatever it does not know."""

    def __init__(self, names: dict[str, Name]):
        self.names, self.used, self.timed = names, set(), False

    def read(self, node):
        method = getattr(self, "read_" + type(node).__name__, None)
        if method is None:
            raise FormulaError(f"uses something formulas do not have: {ast.unparse(node)}")
        return method(node)

    # -- values ----------------------------------------------------------

    def read_Constant(self, node):
        v = node.value
        if isinstance(v, bool) or v is None:
            raise FormulaError("write true, false or empty in lower case")
        if isinstance(v, str):
            return Kind("text", texts=frozenset([v])), lambda c: v
        if isinstance(v, (int, float)):
            d = Decimal(str(v))
            if not d.is_finite() or abs(d) >= LIMIT:
                raise FormulaError("has a number that is too large")
            return Kind("number", literal=True), lambda c: d
        raise FormulaError(f"uses something formulas do not have: {ast.unparse(node)}")

    def read_Name(self, node):
        n = node.id
        if n in ("true", "false"):
            return BOOL, lambda c: n == "true"
        if n == "empty":
            return EMPTY, lambda c: None
        found = self._name(n)
        if found.per is not None:
            raise FormulaError(f"'{n}' has one value per choice: write {n}[{found.per.split('.')[-1]}]")
        return self._value(n, found)

    def _name(self, n: str) -> Name:
        found = self.names.get(n)
        if found is None:
            hint = "; call it with ()" if n in FUNCTIONS else ""
            raise FormulaError(f"uses unknown name '{n}'{hint}")
        if found.source == "clash":
            raise FormulaError(f"'{n}' could mean more than one thing; rename one")
        if found.source == "unclear":
            raise FormulaError(f"'{n}' is a total of amounts multiplied together, or mixed with counts")
        self.used.add(n)
        return found

    @staticmethod
    def _value(n: str, found: Name):
        if found.kind == "bool":
            return BOOL, lambda c: bool(c.get(n))
        return Kind(found.kind, texts=found.choices), lambda c: c.get(n)

    def read_Subscript(self, node):
        if not isinstance(node.value, ast.Name) or not isinstance(node.slice, ast.Name):
            raise FormulaError("[ ] only picks a setting's value for a choice: setting[field]")
        n, key = node.value.id, node.slice.id
        found = self._name(n)
        if found.per is None:
            raise FormulaError(f"'{n}' does not have one value per choice")
        self._name(key)
        if self.names[key].source != "field" or found.per.split(".")[-1] != key:
            raise FormulaError(f"'{n}' has one value per {found.per}, not per {key}")
        return Kind(found.kind), lambda c: (c.get(n) or {}).get(c.get(key))

    # -- arithmetic ------------------------------------------------------

    def read_UnaryOp(self, node):
        k, f = self.read(node.operand)
        if isinstance(node.op, ast.Not):
            self._bool(k, "not")
            return BOOL, lambda c: None if (v := f(c)) is None else not v
        if isinstance(node.op, ast.USub) and k.name in ("number", "money"):
            return k, lambda c: None if (v := f(c)) is None else -v
        raise FormulaError(f"cannot work out {ast.unparse(node)}")

    def read_BinOp(self, node):
        (a, f), (b, g) = self.read(node.left), self.read(node.right)
        op, kinds = type(node.op), (a.name, b.name)
        literal = a.literal and b.literal
        if op in (ast.Add, ast.Sub) and set(kinds) <= {"number", "money"}:
            k = self._same(a, b, node)
            work = (lambda x, y: x + y) if op is ast.Add else (lambda x, y: x - y)
        elif op is ast.Mult and kinds in (("number", "number"), ("number", "money"), ("money", "number")):
            k = MONEY if "money" in kinds else Kind("number", literal)
            work = lambda x, y: x * y  # noqa: E731
        elif op is ast.Div and kinds in (("number", "number"), ("money", "number"), ("money", "money")):
            k = MONEY if kinds == ("money", "number") else Kind("number", literal)
            work = lambda x, y: x / y if y else None  # noqa: E731
        else:
            hint = " (for dates use add_days, days_between or hours_between)" if {"date", "datetime"} & set(kinds) else ""
            raise FormulaError(f"cannot work out {ast.unparse(node)}: {_a(a)} and {_a(b)}{hint}")
        return k, _both(f, g, work)

    def _same(self, a: Kind, b: Kind, node) -> Kind:
        """The one kind two values share; a plain number may stand for an amount, empty for anything."""
        if a.name == "empty" or b.name == "empty":
            k = b if a.name == "empty" else a
            return Kind(k.name, k.literal, k.texts)
        if a.name == b.name:
            texts = a.texts | b.texts if a.texts is not None and b.texts is not None else None
            return Kind(a.name, a.literal and b.literal, texts)
        if {a.name, b.name} == {"number", "money"} and (a.literal if a.name == "number" else b.literal):
            return MONEY
        raise FormulaError(f"mixes {_a(a)} and {_a(b)} in {ast.unparse(node)}")

    # -- conditions ------------------------------------------------------

    @staticmethod
    def _bool(k: Kind, where: str) -> None:
        if k.name != "bool":
            raise FormulaError(f"'{where}' needs true or false, not {_a(k)}")

    def read_BoolOp(self, node):
        word, stop = ("and", False) if isinstance(node.op, ast.And) else ("or", True)
        parts = [self.read(v) for v in node.values]
        for k, _ in parts:
            self._bool(k, word)

        def run(c):
            unknown = False
            for _, f in parts:
                v = f(c)
                if v is stop:
                    return stop
                unknown = unknown or v is None
            return None if unknown else not stop
        return BOOL, run

    def read_IfExp(self, node):
        t, test = self.read(node.test)
        self._bool(t, "if")
        (a, f), (b, g) = self.read(node.body), self.read(node.orelse)
        return self._same(a, b, node), lambda c: f(c) if test(c) is True else g(c)

    def read_Compare(self, node):
        steps, left = [], self.read(node.left)
        for op, right_node in zip(node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)):
                if not isinstance(right_node, (ast.Tuple, ast.List)) or not right_node.elts:
                    raise FormulaError('\'in\' takes a list in brackets, such as ("a", "b")')
                options = [self.read(e) for e in right_node.elts]
                tests = [self._comparison(ast.Eq, left, o, node) for o in options]
                steps.append(_any(tests, isinstance(op, ast.NotIn)))
                if len(node.ops) > 1:
                    raise FormulaError("'in' cannot be chained with another comparison")
                continue
            right = self.read(right_node)
            steps.append(self._comparison(type(op), left, right, node))
            left = right

        def run(c):
            unknown = False
            for s in steps:
                v = s(c)
                if v is False:
                    return False
                unknown = unknown or v is None
            return None if unknown else True
        return BOOL, run

    def _comparison(self, op, left, right, node):
        (a, f), (b, g) = left, right
        if "empty" in (a.name, b.name):
            raise FormulaError("compares with empty; use is_empty(...)")
        k = self._same(a, b, node)
        if k.name == "link":
            raise FormulaError(f"cannot compare {_a(k)}; only is_empty(...) works on it")
        if k.name == "text" and a.texts is not None and b.texts is not None and not a.texts & b.texts:
            raise FormulaError(f"can never match in {ast.unparse(node)}: {_list(a.texts)} and {_list(b.texts)}")
        work = {ast.Eq: lambda x, y: x == y, ast.NotEq: lambda x, y: x != y, ast.Lt: lambda x, y: x < y,
                ast.LtE: lambda x, y: x <= y, ast.Gt: lambda x, y: x > y, ast.GtE: lambda x, y: x >= y}.get(op)
        if work is None or (op not in (ast.Eq, ast.NotEq) and k.name not in ORDERED):
            raise FormulaError(f"cannot compare that way: {ast.unparse(node)}")
        return _both(f, g, work)

    # -- functions -------------------------------------------------------

    def read_Call(self, node):
        name = node.func.id if isinstance(node.func, ast.Name) else None
        if name not in FUNCTIONS or node.keywords:
            raise FormulaError(f"calls something formulas do not have: {ast.unparse(node)}")
        if any(isinstance(a, ast.Starred) for a in node.args):
            raise FormulaError(f"calls something formulas do not have: {ast.unparse(node)}")
        args = [self.read(a) for a in node.args]
        return FUNCTIONS[name](self, node, args)

    def _args(self, node, args, *wanted) -> list:
        """The arguments' functions, once their number and kinds are right."""
        if len(args) != len(wanted):
            raise FormulaError(f"{node.func.id} takes {len(wanted) or 'no'} value{'' if len(wanted) == 1 else 's'}")
        for (k, _), ok in zip(args, wanted):
            if k.name not in ok:
                raise FormulaError(f"{node.func.id} cannot take {_a(k)}: {ast.unparse(node)}")
        return [f for _, f in args]


def _both(f, g, work):
    """work(x, y), or empty if either is empty."""
    def run(c):
        x, y = f(c), g(c)
        return None if x is None or y is None else work(x, y)
    return run


def _any(tests, negate):
    def run(c):
        found = [t(c) for t in tests]
        v = True if True in found else None if None in found else False
        return v if v is None or not negate else not v
    return run


def _is_empty(r, node, args):
    if len(args) != 1:
        raise FormulaError("is_empty takes 1 value")
    f = args[0][1]
    return BOOL, lambda c: f(c) in (None, [])


def _if_empty(r, node, args):
    if len(args) != 2:
        raise FormulaError("if_empty takes a value and what to use when it is empty")
    (a, f), (b, g) = args
    return r._same(a, b, node), lambda c: g(c) if (v := f(c)) is None else v


def _pick(best):
    def build(r, node, args):
        if len(args) < 2:
            raise FormulaError(f"{node.func.id} takes at least 2 values")
        k = args[0][0]
        for other, _ in args[1:]:
            k = r._same(k, other, node)
        if k.name not in ORDERED:
            raise FormulaError(f"{node.func.id} cannot take {_a(k)}")

        def run(c):   # empty values are left out
            values = [v for _, f in args if (v := f(c)) is not None]
            return best(values) if values else None
        return k, run
    return build


def _abs(r, node, args):
    f, = r._args(node, args, ("number", "money"))
    return args[0][0], lambda c: None if (v := f(c)) is None else abs(v)


def _round(r, node, args):
    if not 1 <= len(args) <= 2:
        raise FormulaError("round takes a value and, optionally, how many decimal places")
    places = 0
    if len(args) == 2:
        p = node.args[1]
        if not isinstance(p, ast.Constant) or type(p.value) is not int or not 0 <= p.value <= 6:
            raise FormulaError("round: the decimal places must be a whole number from 0 to 6")
        places = p.value
    f, = r._args(node, args[:1], ("number", "money"))
    unit = Decimal(1).scaleb(-places)
    return args[0][0], lambda c: None if (v := f(c)) is None else v.quantize(unit)


def _today(r, node, args):
    r._args(node, args)
    r.timed = True
    return DATE, lambda c: c.now.astimezone(c.calendar.tz).date()


def _now(r, node, args):
    r._args(node, args)
    r.timed = True
    return DATETIME, lambda c: c.now


def _day(v, c) -> dt.date:
    return v.astimezone(c.calendar.tz).date() if isinstance(v, dt.datetime) else v


def _date_of(r, node, args):
    f, = r._args(node, args, ("datetime",))
    return DATE, lambda c: None if (v := f(c)) is None else _day(v, c)


def _days_between(r, node, args):
    f, g = r._args(node, args, ("date", "datetime"), ("date", "datetime"))
    return NUMBER, lambda c: None if (a := f(c)) is None or (b := g(c)) is None else Decimal((_day(b, c) - _day(a, c)).days)


def _hours_between(r, node, args):
    f, g = r._args(node, args, ("datetime",), ("datetime",))
    return NUMBER, _both(f, g, lambda a, b: Decimal(str((b - a).total_seconds())) / 3600)


def _add_days(r, node, args):
    f, g = r._args(node, args, ("date", "datetime"), ("number",))

    def run(c):
        at, n = f(c), g(c)
        if at is None or n is None:
            return None
        step = dt.timedelta(days=int(n))
        # On the tenant's clock, so 09:00 stays 09:00 when the clocks change.
        return at.astimezone(c.calendar.tz) + step if isinstance(at, dt.datetime) else at + step
    return Kind(args[0][0].name), run


def _add_working_time(r, node, args):
    f, g = r._args(node, args, ("datetime",), ("duration",))

    def run(c):
        at, minutes = f(c), g(c)
        if at is None or minutes is None:
            return None
        try:
            return c.calendar.add(at, int(minutes))
        except ValueError as e:
            raise FormulaFailed(f"add_working_time: {e}") from e
    return DATETIME, run


FUNCTIONS = {
    "is_empty": _is_empty,                   # is_empty(x)
    "if_empty": _if_empty,                   # if_empty(x, y): x, or y when x is empty
    "min": _pick(min), "max": _pick(max),    # of two or more; empty ones are left out
    "abs": _abs,
    "round": _round,                         # round(x) or round(x, 2); half up
    "today": _today, "now": _now,            # not in calculated fields, which are stored
    "date_of": _date_of,                     # the day of a date and time, on the tenant's clock
    "days_between": _days_between,           # calendar days from a to b
    "hours_between": _hours_between,         # hours from a to b
    "add_days": _add_days,                   # whole calendar days
    "add_working_time": _add_working_time,   # add_working_time(at, a duration setting)
}
