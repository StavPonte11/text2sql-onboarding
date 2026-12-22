"""
The part of the catalog a restricted user may be shown.

The catalog is text the model reads before it writes any SQL. Execution-level enforcement already keeps hidden rows
from coming back, but the catalog would still hand the model (and the user, through its answers) the names of tables
the user has no access to, and — worse — lists of every value of a column, taken from rows the user may not see.

restrict_catalog keeps the tables the policy names, drops the others with their columns, drops lines outside the table
sections (relationships and the like) that name any other table, and removes the value lists of tables that have a
row filter. It reads the Jeen catalog format (`"catalog"."schema"."table": description`, columns as `  - "name" (type)`).
A catalog it cannot read is refused, never passed through: this is defence in depth, but it must not fail open.
"""

import re

from agent.row_security.policy import AccessPolicy, TableName

# Same shape as agent.nodes.refiner.parse_jeen_catalog_tables
_TABLE_LINE = re.compile(r'^"?([^".\s]+)"?\."?([^".\s]+)"?\."?([^":\s]+)"?:?(?:\s.*)?$')
_QUALIFIED = re.compile(r'"?([^".\s]+)"?\."?([^".\s]+)"?\."?([^".\s]+)"?')
_VALUES = re.compile(
    r"\s*— values\b.*$"
)  # `— values (all): 'a', 'b'` / `— values (examples): ...`

NO_TABLES = "(You have no access to any table of this connection.)"
# Without it a hidden table reads as a table that does not exist, and the model answers "0" or "there is no such data".
# It names no table: what exists beyond the user's own tables is not theirs to learn from the catalog.
LEFT_OUT = (
    "Note: this catalog lists only the tables this user may query; other tables may exist. If the question needs data "
    "that is not listed here, do not answer 0 or an empty result and do not say the data does not exist: answer that "
    "the user has no access to it."
)


def _header(line: str) -> TableName | None:
    if line[:1].isspace() or line.lstrip().startswith(("-", "#")):
        return None
    match = _TABLE_LINE.match(line.strip())
    return TableName(*match.groups()) if match else None


def restrict_catalog(catalog: str, policy: AccessPolicy) -> str:
    """The catalog as `policy`'s principal may see it. Raises ValueError when no table can be recognised in it."""
    lines = catalog.splitlines()
    if not any(_header(line) for line in lines):
        raise ValueError("the catalog has no table sections this filter can read")
    allowed = set(policy.tables)
    out: list[str] = []
    section: TableName | None = None  # the table section the current line belongs to
    for line in lines:
        if (name := _header(line)) is not None:
            section = name
        elif line.lstrip().startswith("#") or not line.strip():
            section = None  # a heading or a blank line ends the table section
        if section is not None:
            if section not in allowed:
                continue
            if (
                policy.tables[section].filters
            ):  # rows are limited: a list of the column's values would show the rest
                line = _VALUES.sub("", line)
            out.append(line)
        elif any(
            TableName(*m.groups()) not in allowed for m in _QUALIFIED.finditer(line)
        ):
            continue  # outside the table sections, any line naming a table the user may not see
        else:
            out.append(line)
    listed = {n for n in (_header(line) for line in lines) if n}
    if not allowed & listed:
        out.append(NO_TABLES)
    if listed - allowed:
        out.append(LEFT_OUT)
    return "\n".join(out)
