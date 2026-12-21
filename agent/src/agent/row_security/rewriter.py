"""
Turns a query into one that can only read permitted rows, or refuses it. Deny by default: only constructs
this module understands get through.

Every read of a restricted table becomes (SELECT * FROM catalog.schema.table WHERE <filter>) AS <alias>.
Tables must be written catalog.schema.table; a one-part name must be a CTE in scope. CTEs are renamed to
reserved names, so no bare name the caller chose ever reaches Trino: if we and Trino disagreed about what is a
CTE, the query would fail rather than read a table through the session's default catalog and schema.
"""

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

from agent.row_security.policy import (
    AccessPolicy,
    AreaFilter,
    RowFilter,
    TableName,
    ValuesFilter,
)

_DIALECT = "trino"
_VALIDATE = re.compile(r"^\s*EXPLAIN\s*\(\s*TYPE\s+VALIDATE\s*\)\s*", re.IGNORECASE)
_DESCRIBE = re.compile(
    r"^\s*(?:DESCRIBE|SHOW\s+COLUMNS\s+(?:FROM|IN))\s+([^\s;]+)\s*;?\s*$", re.IGNORECASE
)
_TABLE_PARTS = {
    "this",
    "db",
    "catalog",
    "alias",
}  # sampling, time travel, bracketed joins… are refused
_RESERVED = "__rls"
_INNER = f"{_RESERVED}_t"  # alias of the table inside a fence
_FORBIDDEN_FUNCTIONS = {"fail", "table"}
_SOURCES = (exp.Table, exp.Subquery, exp.Unnest, exp.Lateral, exp.Values)


class Refused(Exception):
    """The query was refused. The message is safe to show the caller."""


class NoAccess(Refused):
    """The principal has no rule for a table (it may not exist: the answer is the same)."""

    def __init__(self, table: TableName) -> None:
        super().__init__(
            f"no access to {table}. This is a permission, not a query error: rewording the query will not change it"
        )
        self.table = table


@dataclass(frozen=True)
class Rewrite:
    sql: str  # what to execute
    query: (
        str | None
    )  # the rewritten query inside it, for verification; None for DESCRIBE
    tables: frozenset[TableName]  # every table the query reads
    filtered: bool  # whether any read was restricted
    restricted: frozenset[TableName] = (
        frozenset()
    )  # the tables whose rows were restricted


def rewrite(sql: str, policy: AccessPolicy) -> Rewrite:
    if match := _DESCRIBE.match(sql or ""):
        return _describe(match.group(1), policy)
    prefix = ""
    if match := _VALIDATE.match(sql or ""):
        prefix, sql = "EXPLAIN (TYPE VALIDATE) ", sql[match.end() :]
    tree = _parse(sql)
    _check_shape(tree)
    tables, restricted = _restrict(tree, policy)
    query = _generate(tree)
    return Rewrite(
        prefix + query,
        query,
        frozenset(tables),
        bool(restricted),
        frozenset(restricted),
    )


def _parse(sql: str) -> exp.Expression:
    try:
        statements = [
            s for s in sqlglot.parse(sql or "", read=_DIALECT) if s is not None
        ]
    except SqlglotError as e:
        raise Refused(
            f"the SQL could not be analysed: {str(e).splitlines()[0]}"
        ) from None
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise Refused("only a single SELECT / WITH query is allowed")
    return statements[0]


def _check_shape(tree: exp.Expression) -> None:
    for node in tree.walk():
        if isinstance(node, exp.Identifier) and node.name.lower().startswith(_RESERVED):
            raise Refused(f"names starting with {_RESERVED} are reserved")
        if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Anonymous):
            raise Refused("catalog and schema functions are not allowed")
        if isinstance(node, (exp.Command, exp.DML, exp.DDL)) and not isinstance(
            node, exp.Query
        ):
            raise Refused("only reading is allowed")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise Refused("WITH RECURSIVE is not supported")
        if (
            isinstance(node, exp.Anonymous)
            and str(node.this).lower() in _FORBIDDEN_FUNCTIONS
        ):
            raise Refused(f"the function {str(node.this).lower()}() is not allowed")
        if isinstance(node, (exp.From, exp.Join)) and not isinstance(
            node.this, _SOURCES
        ):
            raise Refused(f"unsupported source in FROM: {type(node.this).__name__}")


def _visible_ctes(node: exp.Expression) -> dict[str, exp.CTE]:
    """The CTEs a table reference at `node` can see, by Trino's scoping rules, nearest first."""
    found: dict[str, exp.CTE] = {}
    child, parent = node, node.parent
    while parent is not None:
        if isinstance(parent, exp.With):  # inside one CTE: only the ones before it
            for cte in parent.expressions:
                if cte is child:
                    break
                found.setdefault(cte.alias_or_name.lower(), cte)
        else:
            clause = parent.args.get("with_")
            if clause is not None and clause is not child:
                for cte in clause.expressions:
                    found.setdefault(cte.alias_or_name.lower(), cte)
        child, parent = parent, parent.parent
    return found


def _restrict(
    tree: exp.Expression, policy: AccessPolicy
) -> tuple[set[TableName], set[TableName]]:
    tables: set[TableName] = set()
    restricted: list[tuple[exp.Table, TableName, tuple[RowFilter, ...]]] = []
    references: list[tuple[exp.Table, exp.CTE]] = []
    for node in list(tree.find_all(exp.Table)):
        if not isinstance(node.this, exp.Identifier):
            raise Refused("table functions are not allowed")
        if extra := {key for key, value in node.args.items() if value} - _TABLE_PARTS:
            raise Refused(f"unsupported clause on a table: {', '.join(sorted(extra))}")
        catalog, schema = node.args.get("catalog"), node.args.get("db")
        if not catalog and not schema:
            if cte := _visible_ctes(node).get(node.name.lower()):
                references.append((node, cte))
                continue
            raise Refused(f"write tables as catalog.schema.table (got {node.name!r})")
        if not (catalog and schema):
            raise Refused(
                f"write tables as catalog.schema.table (got {node.sql(_DIALECT)!r})"
            )
        name = TableName(catalog.name, schema.name, node.name)
        rule = policy.tables.get(name)
        if rule is None:  # same answer for "doesn't exist" and "not yours"
            raise NoAccess(name)
        tables.add(name)
        if rule.filters:
            restricted.append((node, name, rule.filters))
    _unqualify_columns(tree, [(node, name) for node, name, _ in restricted])
    for node, _, filters in restricted:
        _fence(node, filters)
    _rename_ctes(tree, references)
    return tables, {name for _, name, _ in restricted}


def _rename_ctes(
    tree: exp.Expression, references: list[tuple[exp.Table, exp.CTE]]
) -> None:
    """Each reference keeps the name it was written with as its alias, so qualified columns still resolve."""
    new_names = {
        id(cte): f"{_RESERVED}_cte_{i}" for i, cte in enumerate(tree.find_all(exp.CTE))
    }
    for node, cte in references:
        if not node.args.get("alias"):
            node.set("alias", exp.TableAlias(this=node.this.copy()))
        node.set("this", exp.to_identifier(new_names[id(cte)]))
    for cte in list(tree.find_all(exp.CTE)):
        cte.args["alias"].set("this", exp.to_identifier(new_names[id(cte)]))


def _unqualify_columns(
    tree: exp.Expression, restricted: list[tuple[exp.Table, TableName]]
) -> None:
    """A fenced table is known by its alias or bare name, so schema.table.column (with or without the catalog)
    no longer resolves: shorten those references."""
    names = {name for node, name in restricted if not node.args.get("alias")}
    for column in tree.find_all(exp.Column):
        catalog, schema = column.args.get("catalog"), column.args.get("db")
        if not schema:
            continue
        written = (schema.name.lower(), column.table.lower())
        if any(
            written == (name.schema, name.table)
            and (not catalog or catalog.name.lower() == name.catalog)
            for name in names
        ):
            column.set("catalog", None)
            column.set("db", None)


def _fence(table: exp.Table, filters: tuple[RowFilter, ...]) -> None:
    alias = table.args.get("alias") or exp.TableAlias(this=table.this.copy())
    inner = table.copy()
    inner.set("alias", exp.TableAlias(this=exp.to_identifier(_INNER)))
    select = (
        exp.select("*").from_(inner).where(exp.and_(*[_predicate(f) for f in filters]))
    )
    table.replace(exp.Subquery(this=select, alias=alias.copy()))


def _column(name: str) -> exp.Column:
    # qualified, so a column the table lacks is an error and is never taken from an enclosing query
    return exp.column(exp.to_identifier(name, quoted=True), table=_INNER)


def _predicate(row_filter: RowFilter) -> exp.Expression:
    """Built as a syntax tree: policy values are only ever literals."""
    if isinstance(row_filter, ValuesFilter):
        if not row_filter.values:
            return exp.false()
        literals = [
            exp.Literal.string(v) if isinstance(v, str) else exp.Literal.number(v)
            for v in row_filter.values
        ]
        return exp.In(this=_column(row_filter.column), expressions=literals)
    if isinstance(row_filter, AreaFilter):
        if not row_filter.areas:
            return exp.false()
        if row_filter.wkt_column:
            location = exp.func("ST_GeometryFromText", _column(row_filter.wkt_column))
        else:
            location = exp.func(
                "ST_Point",
                _column(row_filter.lon_column),
                _column(row_filter.lat_column),
            )
        inside = [
            exp.func(
                "ST_Contains",
                exp.func("ST_GeometryFromText", exp.Literal.string(area)),
                location.copy(),
            )
            for area in row_filter.areas
        ]
        return exp.paren(exp.or_(*inside))
    raise Refused("this kind of restriction can't be applied")


def _generate(tree: exp.Expression) -> str:
    """The SQL Trino gets is printed from the analysed tree, without comments, and must read back the same."""
    try:
        sql = tree.sql(
            dialect=_DIALECT, comments=False, unsupported_level=ErrorLevel.RAISE
        )
        if (
            sqlglot.parse_one(sql, read=_DIALECT).sql(dialect=_DIALECT, comments=False)
            != sql
        ):
            raise Refused("the SQL can't be rewritten faithfully")
    except SqlglotError as e:
        raise Refused(
            f"the SQL can't be rewritten faithfully: {str(e).splitlines()[0]}"
        ) from None
    return sql


def _describe(table: str, policy: AccessPolicy) -> Rewrite:
    try:
        parsed = sqlglot.parse_one(table, into=exp.Table, dialect=_DIALECT)
        name = TableName(
            parsed.args["catalog"].name, parsed.args["db"].name, parsed.name
        )
    except (SqlglotError, KeyError, AttributeError):
        raise Refused("write tables as catalog.schema.table") from None
    if name not in policy.tables:
        raise NoAccess(name)
    quoted = ".".join(
        '"' + part.replace('"', '""') + '"'
        for part in (name.catalog, name.schema, name.table)
    )
    return Rewrite(f"DESCRIBE {quoted}", None, frozenset({name}), False)
