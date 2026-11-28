"""The template scanner behind the subquery rule (#110): where a ';' ends a statement.

A ';' inside a comment, a string literal, a quoted identifier or a dollar-quoted body ends
nothing. The cases follow the PostgreSQL lexer, construct by construct.
"""

from __future__ import annotations

import pytest

from triage.util.sql import TemplateScan, scan_template, subquery_template_error


@pytest.mark.parametrize(
    "sql",
    [
        "select 1 -- a; b\nfrom t",
        "select 1 -- a; b\r\nfrom t",
        "select 1 /* a; b */ from t",
        "select 1 /* outer /* inner; */ still a comment; */ from t",
        "select 1 /* -- not a line comment; */ from t",
        "select 1 -- /* not a block comment; \nfrom t",
        "select 'a;b' from t",
        "select 'it''s; fine' from t",
        "select 'a -- b; c' from t",
        "select 'a /* b; c' from t",
        "select E'it\\'s; fine' from t",
        "select e'a\\\\' as x, 'b;c' from t",
        'select "a;b" from t',
        'select "a "";b" from t',
        "select $$a;b$$ from t",
        "select $fn$a; $$ ; b$fn$ from t",
        "select $_x1$a;b$_x1$ from t",
        "select U&'a;b', N'c;d' from t",
        "select 1 from t where x = '{as_of_date}' and y = 'p;q'",
    ],
)
def test_a_semicolon_that_ends_no_statement_is_not_a_separator(sql: str) -> None:
    assert scan_template(sql) == TemplateScan(None, None)


@pytest.mark.parametrize(
    ("sql", "line"),
    [
        ("select 1; select 2", 1),
        ("select 1\nfrom t\n;", 3),
        ("select 1 from t;  \n", 1),
        ("select 'a' ; select 'b;'", 1),
        ("select 1 /* closed */ ; x", 1),
        ("select 1 -- note\n; drop table t", 2),
        # An identifier may hold '$', so a$$b is a name and the ';' after it is real.
        ("select a$$b from t; $$", 1),
        # $1 is a positional parameter, not the start of a dollar quote.
        ("select $1 from t; $1$", 1),
        # 'e' inside a longer name does not make an E'' literal: the backslash is plain text.
        ("select name'\\' from t; x", 1),
    ],
)
def test_a_statement_separator_is_found_on_its_line(sql: str, line: int) -> None:
    assert scan_template(sql).separator_line == line


@pytest.mark.parametrize(
    ("sql", "line"),
    [
        ("select 1 from t -- the roster", 1),
        ("select 1\nfrom t\n-- a; b", 3),
    ],
)
def test_a_template_that_ends_inside_a_line_comment_is_found(
    sql: str, line: int
) -> None:
    assert scan_template(sql) == TemplateScan(None, line)


@pytest.mark.parametrize(
    "sql",
    ["select 1 -- note\n", "select 1 -- note\r", "select 1 /* note */"],
)
def test_a_comment_closed_before_the_end_is_fine(sql: str) -> None:
    assert scan_template(sql) == TemplateScan(None, None)


@pytest.mark.parametrize(
    "sql",
    [
        "select 'a; b",
        'select "a; b',
        "select $$a; b",
        "select /* a; b",
        "select /* /* */ ;",
    ],
)
def test_an_unterminated_body_runs_to_the_end_and_is_left_to_the_database(
    sql: str,
) -> None:
    assert scan_template(sql) == TemplateScan(None, None)


def test_the_message_names_the_template_its_line_and_the_rule() -> None:
    message = subquery_template_error("history_query", "select 1\nfrom t; drop table t")

    assert message is not None
    assert message.startswith(
        "history_query must be a single SELECT with no ';' — it is wrapped as a subquery;"
    )
    assert "line 2 has a ';' outside any comment or quoted text" in message
    assert message.endswith("got: 'select 1\\nfrom t; drop table t'")


def test_a_template_that_runs_as_a_subquery_has_no_message() -> None:
    assert subquery_template_error("q", "select 1 -- a; b\nfrom t\n") is None
