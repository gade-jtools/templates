"""Reports a template ships as Python: reports.py beside its template.yaml, one function per report.

The spec's `reports:` names each report and its columns; the function of the same name returns
the rows, as dicts. It gets a Report, whose query() runs SQL in one read-only transaction on the
caller's tenant. In that SQL, {entity} stands for the records of that entity the caller may read,
so permissions hold without the report knowing them. A table named without braces is not limited:
report code belongs to the template, which only your team edits.
"""
from __future__ import annotations

import importlib.util
import string
from collections.abc import Callable, Iterable
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .auth import Caller
from .config import settings
from .permissions import Permissions
from .spec import Spec, SpecError


class Report:
    def __init__(self, conn: psycopg.Connection, perms: Permissions, caller: Caller):
        self._conn, self._perms, self.caller = conn, perms, caller

    def _readable(self, entity: str) -> sql.Composable:
        """A subquery of the entity's records this caller may read; none if they may read none."""
        if entity not in self._perms.spec.entities:
            raise ValueError(f"no entity '{entity}'")
        flt = self._perms.read_filter(self.caller, entity)
        clause = flt.clause if flt.clause is not None else sql.SQL("FALSE")
        q = sql.SQL("(SELECT t.* FROM {} t WHERE {})").format(sql.Identifier(entity), clause)
        # The filter's own values are bound here, so the report's parameters stay its own.
        text = psycopg.ClientCursor(self._conn).mogrify(q, flt.params)
        return sql.SQL(text.replace("%", "%%"))

    def query(self, text: str, params: dict | None = None) -> list[dict]:
        """Rows of a SELECT. {entity} is what the caller may read of it; values go in as %(name)s."""
        names = {name for _, name, _, _ in string.Formatter().parse(text) if name is not None}
        q = sql.SQL(text).format(**{n: self._readable(n) for n in names})
        return self._conn.execute(q, params or {}).fetchall()


def load(spec: Spec, paths: Iterable[Path]) -> dict[str, Callable[[Report], list[dict]]]:
    """The function for each report the specs declare. One missing stops the app starting."""
    found: dict[str, Callable] = {}
    for path in map(Path, paths):
        code = path.with_name("reports.py")   # beside its template.yaml
        if not code.exists():
            continue
        module_spec = importlib.util.spec_from_file_location(f"template_reports_{path.parent.name}", code)
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        for name in spec.reports:
            if callable(getattr(module, name, None)):
                if name in found:
                    raise SpecError([f"report '{name}' has code in two templates"])
                found[name] = getattr(module, name)
    missing = sorted(set(spec.reports) - set(found))
    if missing:
        raise SpecError([f"report '{n}' has no function in its template's reports.py" for n in missing])
    return found


def run(spec: Spec, perms: Permissions, caller: Caller, name: str, code: Callable[[Report], list[dict]]) -> list[dict]:
    """The report's rows for this caller: its declared columns, plus the record's id if it gives one."""
    with psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row) as conn:
        conn.read_only = True
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ   # every query sees the same moment
        rows = code(Report(conn, perms, caller))
    return [{**({"id": r["id"]} if "id" in r else {}), **{c: r[c] for c in spec.reports[name]}} for r in rows]
