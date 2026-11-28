"""Where a query template ends a statement: a small PostgreSQL lexer (#110).

The cohort, label and history templates are each wrapped as a subquery, so each must be a
single statement. A ``;`` that ends a statement is refused. A ``;`` inside a comment, a string
literal, a quoted identifier or a dollar-quoted body ends nothing, and is accepted. Only the
check scans the template: it still runs as written, comments included.

The scan follows the PostgreSQL lexer for every construct that can hold a ``;``:

* ``--`` line comments, to the end of the line;
* ``/* */`` block comments, which nest;
* ``'...'`` string literals, where ``''`` is a quote, and ``E'...'``, where ``\\'`` is too;
* ``"..."`` quoted identifiers, where ``""`` is a quote;
* ``$$...$$`` and ``$tag$...$tag$`` dollar-quoted bodies.

It assumes ``standard_conforming_strings`` is on, the default since PostgreSQL 9.1, so a
backslash escapes a quote only in an ``E'...'`` literal. An unterminated literal or block
comment is left to the database, whose error names it: the scan reads it to the end of the
template.
"""

from __future__ import annotations

import re
from typing import NamedTuple

__all__ = ["TemplateScan", "scan_template", "subquery_template_error"]

# PostgreSQL's ident_start / ident_cont: every non-ASCII character counts as a letter, and a
# '$' after the first character is part of the identifier (so a$$b is one name, no quote).
_IDENTIFIER = re.compile(r"[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_$\u0080-\U0010ffff]*")
# PostgreSQL's dolqdelim: $$ or $tag$, where the tag cannot start with a digit ($1 is a
# positional parameter, not a quote).
_DOLLAR_QUOTE = re.compile(
    r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$"
)
_NEWLINE = re.compile(r"[\r\n]")


class TemplateScan(NamedTuple):
    """What :func:`scan_template` found. Line numbers count from 1."""

    #: The line of the first ';' outside every comment, literal and quoted body.
    separator_line: int | None
    #: The line of the '--' comment the template ends inside, with no newline after it.
    trailing_comment_line: int | None


def _line_of(sql: str, index: int) -> int:
    return sql.count("\n", 0, index) + 1


def _quoted_end(sql: str, start: int, quote: str, *, backslash: bool) -> int:
    """The index just past the literal or identifier whose opening quote is at ``start``.

    A doubled quote belongs to the body, and so does the character after a backslash when
    ``backslash`` is set. Unterminated, the body runs to the end of ``sql``.
    """
    i = start + 1
    while i < len(sql):
        if backslash and sql[i] == "\\":
            i += 2
        elif sql[i] != quote:
            i += 1
        elif sql.startswith(quote, i + 1):
            i += 2
        else:
            return i + 1
    return len(sql)


def _block_comment_end(sql: str, start: int) -> int:
    """The index just past the block comment opened at ``start``. Block comments nest."""
    depth, i = 1, start + 2
    while i < len(sql):
        if sql.startswith("/*", i):
            depth, i = depth + 1, i + 2
        elif sql.startswith("*/", i):
            depth, i = depth - 1, i + 2
            if depth == 0:
                return i
        else:
            i += 1
    return len(sql)


def scan_template(sql: str) -> TemplateScan:
    """Find the first statement separator in ``sql``, and a ``--`` comment it ends inside."""
    i = 0
    while i < len(sql):
        if sql[i] == ";":
            return TemplateScan(_line_of(sql, i), None)
        if sql.startswith("--", i):
            newline = _NEWLINE.search(sql, i)
            if newline is None:
                return TemplateScan(None, _line_of(sql, i))
            i = newline.end()
        elif sql.startswith("/*", i):
            i = _block_comment_end(sql, i)
        elif sql[i] in "'\"":
            i = _quoted_end(sql, i, sql[i], backslash=False)
        elif dollar := _DOLLAR_QUOTE.match(sql, i):
            close = sql.find(dollar.group(), dollar.end())
            i = len(sql) if close == -1 else close + len(dollar.group())
        elif identifier := _IDENTIFIER.match(sql, i):
            i = identifier.end()
            if identifier.group() in ("e", "E") and sql.startswith("'", i):
                i = _quoted_end(sql, i, "'", backslash=True)
        else:
            i += 1
    return TemplateScan(None, None)


def subquery_template_error(name: str, template: str) -> str | None:
    """Why ``template`` cannot run wrapped as a subquery, or ``None`` when it can.

    ``name`` opens the message: the parameter or the config key that holds the template.
    """
    scan = scan_template(template)
    if scan.separator_line is not None:
        return (
            f"{name} must be a single SELECT with no ';' — it is wrapped as a subquery;"
            + f" line {scan.separator_line} has a ';' outside any comment or quoted text;"
            + f" got: {template!r}"
        )
    if scan.trailing_comment_line is not None:
        return (
            f"{name} ends inside a '--' comment on line {scan.trailing_comment_line} — it is"
            + " wrapped as a subquery, and the closing parenthesis would fall inside the"
            + f" comment; end the template with a newline; got: {template!r}"
        )
    return None
