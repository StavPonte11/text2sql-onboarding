"""
The enforcement point: a wrapper around every Trino connection core.trino makes.

For each statement: take the acting principal, get their policy, rewrite, ask Trino which tables the result
reads (an independent check on our parser), and only then run it. Anything missing or failing refuses.
Refusals are raised as Trino user errors, so callers handle them like any other failed query.
"""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import trino.exceptions

from agent.row_security.policy import (
    AuthorizationUnavailable,
    PolicyProvider,
    TableName,
)
from agent.row_security.catalog import LEFT_OUT, restrict_catalog
from agent.row_security.rewriter import NoAccess, Refused, rewrite
from core.connection_guard import set_connection_guard

_principal: ContextVar[str | None] = ContextVar("row_security_principal", default=None)


@dataclass
class Notes:
    """What permissions did during one request. Shared (not copied) by the threads and tasks the request starts."""

    restricted: set[str] = field(default_factory=set)  # tables whose rows were limited
    refused: set[str] = field(default_factory=set)  # tables the user has no access to
    limited: bool = False  # the catalog the model saw left tables out
    read_no_table: bool = False  # a query ran that reads no table (limited catalog only): an answer from nothing


_notes: ContextVar[Notes | None] = ContextVar("row_security_notes", default=None)

# Errors found while Trino analyses a query: they are about its text, not about the data. Any other error
# can quote values from rows, so its message is withheld.
_SAFE_ERRORS = {
    "SYNTAX_ERROR",
    "COLUMN_NOT_FOUND",
    "AMBIGUOUS_NAME",
    "TYPE_MISMATCH",
    "TABLE_NOT_FOUND",
    "SCHEMA_NOT_FOUND",
    "CATALOG_NOT_FOUND",
    "FUNCTION_NOT_FOUND",
    "EXPRESSION_NOT_AGGREGATE",
    "NESTED_AGGREGATION",
    "INVALID_COLUMN_REFERENCE",
    "DUPLICATE_COLUMN_NAME",
}


@contextmanager
def acting_as(principal: str) -> Iterator[None]:
    """Run queries for `principal`. Set this ONLY from a verified identity, never from request or model data."""
    token, notes = _principal.set(principal), _notes.set(Notes())
    try:
        yield
    finally:
        _notes.reset(notes)
        _principal.reset(token)


def _listed(tables: set[str]) -> str:
    return ", ".join(sorted(tables))


def notice() -> str | None:
    """A sentence (Hebrew, then English) for the user when permissions shaped this request's answer, else None.

    Added to the answer by code, so it does not depend on what the model writes. It names tables the user already
    named in their own query; it says nothing about how many rows were left out.
    """
    notes = _notes.get()
    if notes is None or not (notes.restricted or notes.refused or notes.read_no_table):
        return None
    lines = []
    if notes.restricted:
        lines.append(
            f"⚠️ הרשאות: התשובה מתייחסת רק לנתונים שמותר לך לראות ({_listed(notes.restricted)}). "
            'הסכומים עשויים להיות נמוכים מהסך הכולל, ו"אין" פירושו "אין נתונים שמותר לך לראות".\n'
            f"⚠️ Permissions: this answer covers only the data you are allowed to see ({_listed(notes.restricted)}). "
            'Totals can be lower than the real totals, and "none" means "none you may see".'
        )
    if notes.refused:
        lines.append(
            f"⚠️ אין לך גישה אל: {_listed(notes.refused)}. התשובה אינה כוללת אותם.\n"
            f"⚠️ You have no access to: {_listed(notes.refused)}. The answer does not include them."
        )
    if notes.read_no_table:
        lines.append(
            "⚠️ הרשאות: השאילתה שמאחורי התשובה אינה קוראת אף טבלה, ולכן זו אינה תשובה מנתונים. "
            "ייתכן שאין לך גישה לנתונים שהשאלה דורשת.\n"
            "⚠️ Permissions: the query behind this answer reads no table, so it is not an answer from data. "
            "You may have no access to the data this question needs."
        )
    return "\n\n".join(lines)


UNAVAILABLE = (
    "permissions-unavailable"  # refusal_key() when there is no policy to check against
)
_UNAVAILABLE_TEXT = "permissions could not be checked"


def denied_message(key: str) -> str:
    """What to tell a user whose request was refused for good (refusal_key): nothing was run for them."""
    if key == UNAVAILABLE:
        return (
            "לא ניתן לבדוק כרגע את ההרשאות שלך, ולכן השאלה לא הורצה. נסה שוב מאוחר יותר.\n"
            "Your permissions could not be checked right now, so the question was not run. Please try again later."
        )
    names = {key}
    return (
        f"אין לך גישה לנתונים הדרושים כדי לענות על השאלה ({_listed(names)}).\n"
        f"You have no access to the data needed to answer this question ({_listed(names)})."
    )


_DENIED = re.compile(r"no access to ([^\s.,\"']+\.[^\s.,\"']+\.[^\s.,\"']+)")


def denied_table(error: str | None) -> str | None:
    """The table a row-security refusal says the user has no access to, from an error message; else None."""
    match = (
        _DENIED.search(error or "") if "ROW_SECURITY_REFUSED" in (error or "") else None
    )
    return match.group(1).lower() if match else None


def refusal_key(error: str | None) -> str | None:
    """What a row-security refusal is about: the table with no access, UNAVAILABLE, or None (not such a refusal)."""
    if table := denied_table(error):
        return table
    if "ROW_SECURITY_REFUSED" in (error or "") and _UNAVAILABLE_TEXT in (error or ""):
        return UNAVAILABLE
    return None


def _refusal(message: str) -> trino.exceptions.TrinoUserError:
    return trino.exceptions.TrinoUserError(
        {
            "errorName": "ROW_SECURITY_REFUSED",
            "errorType": "USER_ERROR",
            "message": message,
        }
    )


def _redacted(
    error: trino.exceptions.TrinoQueryError,
) -> trino.exceptions.TrinoQueryError:
    if error.error_name in _SAFE_ERRORS:
        return error
    return type(error)(
        {
            "errorName": error.error_name,
            "errorType": error.error_type,
            "errorCode": error.error_code,
            "message": "details withheld by row-level security",
        },
        error.query_id,
    )


class GuardedCursor:
    """Only these members: nothing reaches the real cursor without passing execute()."""

    def __init__(self, connection: Any, provider: PolicyProvider) -> None:
        self._connection, self._provider = connection, provider
        self._cursor = connection.cursor()

    def execute(self, sql: str, params: Any = None) -> "GuardedCursor":
        principal = _principal.get()
        if not principal:
            raise _refusal("no verified user for this query")
        if params is not None:
            raise _refusal("query parameters are not supported")
        try:
            plan = rewrite(sql, self._provider.policy_for(principal))
        except AuthorizationUnavailable:
            raise _refusal(f"{_UNAVAILABLE_TEXT}; try again later") from None
        except Refused as e:
            if isinstance(e, NoAccess) and (notes := _notes.get()):
                notes.refused.add(str(e.table))
            raise _refusal(str(e)) from None
        except Exception:  # a bug here must not become a way through
            raise _refusal("the query could not be checked") from None
        if plan.query is not None:
            self._check_tables(plan.query, plan.tables)
        self._check_no_views(plan.tables)
        if plan.restricted and (notes := _notes.get()):
            notes.restricted.update(map(str, plan.restricted))
        if not plan.tables and (notes := _notes.get()) and notes.limited:
            notes.read_no_table = True
        self._call(self._cursor.execute, plan.sql)
        return self

    def _check_tables(self, query: str, expected: frozenset[TableName]) -> None:
        check = self._connection.cursor()
        self._call(check.execute, f"EXPLAIN (TYPE IO, FORMAT JSON) {query}")
        try:
            report = json.loads(self._call(check.fetchall)[0][0])
            read = {
                TableName(
                    t["table"]["catalog"],
                    t["table"]["schemaTable"]["schema"],
                    t["table"]["schemaTable"]["table"],
                )
                for t in report["inputTableColumnInfos"]
            }
        except (KeyError, IndexError, TypeError, ValueError):
            raise _refusal(
                "the tables this query reads could not be verified"
            ) from None
        if unexpected := read - expected:
            raise _refusal(
                f"the query reads {', '.join(sorted(map(str, unexpected)))}, which was not checked "
                "(views are not supported)"
            )

    def _check_no_views(self, tables: frozenset[TableName]) -> None:
        """A view reads tables of its own, unfiltered, so a rule naming one can't be enforced."""

        def literal(text: str) -> str:
            return "'" + text.replace("'", "''") + "'"

        check = self._connection.cursor()
        for name in tables:
            catalog = '"' + name.catalog.replace('"', '""') + '"'
            self._call(
                check.execute,
                f"SELECT table_type FROM {catalog}.information_schema.tables "
                f"WHERE table_schema = {literal(name.schema)} AND table_name = {literal(name.table)}",
            )
            if [row[0] for row in self._call(check.fetchall)] != ["BASE TABLE"]:
                raise _refusal(
                    f"{name} is not a plain table (a view can't be filtered)"
                )

    @staticmethod
    def _call(method, *args):
        try:
            return method(*args)
        except trino.exceptions.TrinoQueryError as e:
            raise _redacted(e) from None

    def fetchall(self):
        return self._call(self._cursor.fetchall)

    def fetchmany(self, size=None):
        return self._call(self._cursor.fetchmany, size)

    def fetchone(self):
        return self._call(self._cursor.fetchone)

    def cancel(self):
        return self._call(self._cursor.cancel)

    def close(self):
        return self._cursor.close()

    @property
    def description(self):
        return self._cursor.description

    @property
    def query_id(self):
        return self._cursor.query_id


class GuardedConnection:
    def __init__(self, connection: Any, provider: PolicyProvider) -> None:
        self._connection, self._provider = connection, provider

    def cursor(self) -> GuardedCursor:
        return GuardedCursor(self._connection, self._provider)

    def close(self) -> None:
        self._connection.close()


class RowSecurity:
    def __init__(self, provider: PolicyProvider) -> None:
        self.provider = provider

    def wrap(self, connection: Any) -> GuardedConnection:
        return GuardedConnection(connection, self.provider)


_active: RowSecurity | None = None


def enable(row_security: RowSecurity) -> None:
    """Call at start-up, before the first query. From then on, queries without acting_as() are refused."""
    global _active
    _active = row_security
    set_connection_guard(row_security.wrap)


def is_enabled() -> bool:
    return _active is not None


def disable() -> None:
    global _active
    _active = None
    set_connection_guard(None)


def visible_catalog(catalog: str) -> str:
    """The catalog text as the acting user may see it (agent.row_security.catalog); unchanged while row security is off.

    Fails closed like the guard: no verified user, no policy, or a catalog it cannot read raise `Refused`-style
    errors instead of returning the whole catalog. The model never sees what the user may not.
    """
    if _active is None:
        return catalog
    principal = _principal.get()
    if not principal:
        raise CatalogRefused("no verified user for this catalog")
    try:
        shown = restrict_catalog(catalog, _active.provider.policy_for(principal))
        if notes := _notes.get():
            notes.limited = LEFT_OUT in shown
        return shown
    except AuthorizationUnavailable:
        raise CatalogRefused(f"{_UNAVAILABLE_TEXT}; try again later") from None
    except Exception:
        raise CatalogRefused("the catalog could not be checked") from None


class CatalogRefused(RuntimeError):
    """The catalog can't be shown to this user; the question can't be answered without it."""
